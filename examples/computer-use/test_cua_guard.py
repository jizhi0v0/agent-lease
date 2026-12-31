import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
import cua_guard as g


def call(code, name="js", key="c", result=None):
    if result is None:
        result = g.RESET if name == "js_reset" else "Wall time: 0.2 seconds"
    return raw_call(code, name, key) + json.dumps(dict(type="response_item",payload=dict(
        type="function_call_output",call_id=key,output=[dict(type="input_text",text=result)]))).encode()+b"\n"


def raw_call(code, name="js", key="c"):
    return json.dumps(dict(type="response_item", payload=dict(type="function_call",
        namespace="mcp__cua_repl", name=name, call_id=key,
        arguments=json.dumps({"code": code})))).encode() + b"\n"


class TestGuard(unittest.TestCase):
    def setUp(self):
        self.tail = call("const calc = await cua.getApp('Calculator')")
        self.event = dict(tool_name="mcp__cua_repl__js", agent_id="child", session_id="parent",
                          tool_input=dict(code="await cua.getApp('Calculator')"))

    def test_native_and_followups(self):
        for code in ("await cua.getApp('Calculator')", "cua.computer.launch_app({app:'Calculator'})",
                     "await calc.getAXState()", "calc?.getScreenshot()", "calc.click(1)"):
            self.assertTrue(g.native_call(code, self.tail), code)

    def test_browser(self):
        for code in ("await cua.getBrowser({id:'iab'})", "await tab.getScreenshot()", "tab.click(3)",
                     "await tab.goto('https://example.org/calc')", "await cua.listTabs()",
                     "await cua.rewriteDocumentation()"):
            self.assertFalse(g.native_call(code, self.tail), code)
        for after in (call("", "js_reset"), call("calc = await cua.getTab('a')")):
            self.assertFalse(g.native_call("calc.getScreenshot()", self.tail + after))

    def run_guard(self, owner, agent="codex"):
        out = io.StringIO()
        with patch.object(g,"screen_holder") as proc, contextlib.redirect_stdout(out):
            proc.return_value = dict(agent=agent,session_id=owner) if owner else None
            g.main(self.event)
        return json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] if out.getvalue() else None

    def test_ownership(self):
        self.assertIsNone(self.run_guard("child"))
        for owner in ("parent", "sibling", None):
            self.assertEqual(self.run_guard(owner), "deny")
        self.assertEqual(self.run_guard("child", "claude"), "deny")

    def test_unknown(self):
        del self.event["agent_id"]
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.run_guard("parent"), "deny")
        self.event["tool_input"]["code"] = "await cua.getTab('x')"
        self.assertIsNone(self.run_guard(None))

    def test_bound_app(self):
        with tempfile.NamedTemporaryFile() as f:
            f.write(self.tail)
            f.flush()
            self.event.update(transcript_path=f.name, tool_input=dict(code="await calc.getScreenshot()"))
            self.assertEqual(self.run_guard(None), "deny")
            self.assertIsNone(self.run_guard("child"))

    def test_recovery(self):
        def output(text,key):
            return json.dumps(dict(type="response_item",timestamp=datetime.now(timezone.utc).isoformat(),
                payload=dict(type="function_call_output",call_id=key,output=[dict(type="input_text",text=text)]))).encode()+b"\n"
        history = raw_call("test") + output(g.FAILURE, "c")
        self.assertTrue(g.needs_reset(history,time.time()))
        self.assertFalse(g.needs_reset(history+raw_call("", "js_reset", "r")+output(g.RESET,"r"),time.time()))

    def test_literals_and_rebinding(self):
        history = call("let app = await cua.getApp('Calculator')")
        for code in ("tab.goto('https://app.example.org/')", "tab.typeText(1, 'cua.getApp(1)')",
                     "// app.click(1)\nawait tab.getScreenshot()"):
            self.assertFalse(g.native_call(code, history))
        change = "app = await cua.getTab('x')"
        self.assertTrue(g.native_call("app.click(1); " + change, history))
        self.assertFalse(g.native_call(change + "; app.click(1)", history))
        for failed in (call(change, result="js execution error: failed"),call("", "js_reset", result="failure"),
                       raw_call(change),call(change, result="tool call error: timeout")):
            self.assertTrue(g.native_call("app.getScreenshot()", history + failed))

    def test_long_input_and_properties(self):
        data = call("let app = await cua.getApp('Calculator')")
        data = data.replace(b'"namespace"', b'"padding":"' + b"c" * 700 + b'", "namespace"')
        self.assertTrue(g.native_call("app.click(2)", data))
        for code in ("window.app.title", "res?.app.name", "result.app[0]", "obj.cua.getApp(1)"):
            self.assertFalse(g.native_call(code, data), code)

    def test_identity_fallback(self):
        del self.event["agent_id"]
        with patch.dict(os.environ, {"CODEX_THREAD_ID":"own"}):
            self.assertIsNone(self.run_guard("own"))
            thread = "12345678-1234-1234-1234-123456789abc"
            self.event["transcript_path"] = "/tmp/rollout-2026-12-31T10-00-00-" + thread + ".jsonl"
            self.assertIsNone(self.run_guard(thread))
            self.assertEqual(self.run_guard("own"), "deny")

    def test_rollout_suffix_is_not_a_thread(self):
        owner = "00000000-0000-0000-0000-000000000001"
        suffix = "00000000-0000-0000-0000-000000000002"
        path = f"/tmp/rollout-2026-12-31T10-00-00-{owner}_{suffix}.jsonl"
        self.event.update(transcript_path=path, session_id=owner)
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(self.run_guard(owner), "deny")
            self.assertIsNone(self.run_guard("child"))
            del self.event["agent_id"]
            self.assertIsNone(self.run_guard(owner))
            self.assertEqual(self.run_guard(suffix), "deny")
            self.event["transcript_path"] = path.replace(suffix, "invalid")
            self.assertEqual(self.run_guard(owner), "deny")

    def test_template_and_member_access(self):
        history = call("let app = await cua.getApp('Calculator')")
        for code in ("result. app.name", "obj. cua.getApp('Calculator')",
                     "tab.goto(`https://app.example.org/${id}`)"):
            self.assertFalse(g.native_call(code,history), code)
        for code in ("tab.goto(`https://example.org/${id}`); await app.getScreenshot()",
                     "app = await cua.getTab((await app.getAXState()).value)",
                     "nodeRepl.write(`value ${await app.getAXState()}`)"):
            self.assertTrue(g.native_call(code,history), code)

    @staticmethod
    def result(source, text):
        return call(source).replace(b'"text": "Wall time:', b'"text": "' + text + b'"}, {"type":"input_text","text": "Wall time:')

    def test_outcome_markers(self):
        result = self.result
        bind = "let app = await cua.getApp('Calculator')"
        use = "await app.click(1)"
        tab = "app = await cua.getTab('a')"
        for text in (b"Error: ordinary output", b"Permission denied", b"Failed to load"):
            self.assertTrue(g.native_call(use, result(bind,text)))
        self.assertTrue(g.native_call(use, call(bind) + call(tab,result="cancelled")))
        self.assertTrue(g.native_call(use, call(bind) + result(tab,b"js execution failed")))
        self.assertFalse(g.native_call(use, call(bind) + result(tab,b"Error: ordinary output")))

    def test_optional_chain_handles(self):
        for expression in ("cua.getApp?.('Calculator')", "cua?.getApp('Calculator')",
                           "cua?.['getApp']?.('Calculator')", "(cua?.getApp)('Calculator')"):
            code = "let view = await " + expression
            self.assertTrue(g.native_call(code, b""), expression)
            history = call(code)
            self.assertTrue(g.native_call("await view?.getScreenshot()", history), expression)
            self.assertFalse(g.native_call("view.getScreenshot()", history + call("view = await cua.getTab?.('a')")))

    def test_failed_native_rebinding(self):
        use = "await view.getScreenshot()"
        browser = call("let view = await cua.getTab('a')")
        for assignment in ("view = await cua.getApp('MissingApp')", "view = await cua.getApp?.('MissingApp');;",
                           "var view = await cua?.getApp('MissingApp')"):
            failure = self.result(assignment, b"js execution failed")
            self.assertFalse(g.native_call(use, browser + failure), assignment)
            self.assertTrue(g.native_call(use, call("var view = await cua.getApp('Calculator')") + failure))
        partial = self.result("view = await cua.getApp('Calculator'); throw Error()", b"js execution failed")
        self.assertTrue(g.native_call(use, browser + partial))

    def test_normal_diagnostic_words(self):
        for text in (b'JS execution timing', b'js execution metrics', b'tool call error count'):
            tail = self.result("view = await cua.getApp('Calculator')", text)
            self.assertTrue(g.native_call("view.getScreenshot()", tail))

    @staticmethod
    def event_row(source, key, status="completed", error=False, tool="js"):
        item = dict(type="McpToolCall", id=key, server="cua_repl", tool=tool,
                    arguments={"code": source}, status=status, result={"isError": error})
        return json.dumps(dict(type="event_msg",payload=dict(type="item_completed",item=item))).encode()+b"\n"

    def test_machine_outcome_overrides_text_in_either_order(self):
        code = "view = await cua.getApp('Calculator')"
        for status, error, expected in (("completed",False,True),("failed",True,False),
                                        ("completed",True,False),("failed",False,False)):
            event = self.event_row(code,"c",status,error)
            replica = self.result(code,b"js execution failed" if expected else b"ordinary")
            first, last = replica.splitlines(keepends=True)
            for tail in (first+event+last, replica+event, event, event+replica):
                self.assertEqual(g.binding_history(tail),[(code,expected)])

    def test_structured_rebind_and_reset(self):
        app = "v = await cua.getApp('Calculator')"
        tab = "v = await cua.getTab('a')"
        history = self.event_row(app,"a")
        failed = self.event_row(tab,"b","failed",True)
        self.assertTrue(g.native_call("v.click(1)", history+failed))
        self.assertFalse(g.native_call("v.click(1)", history+self.event_row(tab,"b")))
        self.assertTrue(g.native_call("v.click(1)", history+self.event_row("","c","failed",True,"js_reset")))
        self.assertFalse(g.native_call("v.click(1)", history+self.event_row("","d",tool="js_reset")))
        self.assertFalse(g.native_call("v.click(1)", self.event_row(tab,"b")+self.event_row(app,"a","failed",True)))

    def test_failed_rebind_with_nonthrowing_tail(self):
        view = "await view.getScreenshot()"
        tab = self.event_row("let view = await cua.getTab('a')", "tab")
        app = self.event_row("let view = await cua.getApp('Calculator')", "app")
        for suffix in ("; view;", "; 'ok'; view; 1; ;", ";\n(view);"):
            failed = self.event_row("view = await cua.getApp('MissingApp')" + suffix, "f", "failed", True)
            self.assertFalse(g.native_call(view, tab + failed))
            self.assertTrue(g.native_call(view, app + failed))

    def test_ambiguous_native_access_resolves_on_rebind(self):
        tab = self.event_row("let view = await cua.getTab('a')", "tab")
        use = "await view.getScreenshot()"
        for suffix in ("; throw Error()", "; view; await view.getAXState()", "; unknownName;"):
            late = self.event_row("view = await cua.getApp('Calculator')" + suffix, "late","failed",True)
            self.assertTrue(g.native_call(use, tab + late))
            rebound = self.event_row("view = await cua.getTab('a')", "new")
            self.assertFalse(g.native_call(use, tab + late + rebound))

    def test_failed_rebind_then_pure_observation(self):
        tab = self.event_row("let view = await cua.getTab('a')", "tab")
        for tail in ("typeof view", "void view", "!view", "void (view, typeof view)",
                     "view === null", "view && !view", "view ? 1 : 0", "const label = typeof view",
                     "({view})", "[view, !view]", "void (() => view.click())"):
            with self.subTest(tail=tail):
                failed = self.event_row("view = await cua.getApp('MissingApp'); " + tail, "f", "failed", True)
                self.assertFalse(g.native_call("await view.getScreenshot()", tab + failed))

    def test_possible_failure_inside_observation(self):
        for tail in ("typeof view.name", "void view.click(1)", "!unknown", "view === fail()", "view && fail()"):
            with self.subTest(tail=tail):
                late = self.event_row("view = await cua.getApp('Calculator'); " + tail, "f", "failed", True)
                self.assertTrue(g.native_call("view.getScreenshot()", late))

    def test_declaration_groups_match_separate_statements(self):
        tab = self.event_row("var view = await cua.getTab('a')", "t")
        for join in (", ", "; var "):
            for rhs, needs_lease in (("typeof view", False), ("void view", False), ("!view", False),
                                     ("view.name", True), ("view.click(1)", True), ("unknown", True)):
                with self.subTest(join=join, rhs=rhs):
                    code = "var view = await cua.getApp('MissingApp')" + join + "label = " + rhs + ";"
                    failed = self.event_row(code, "f", "failed", True)
                    self.assertEqual(g.native_call("view.getScreenshot()", tab + failed), needs_lease)
        multi = "var first = 1, view = await cua.getApp('Calculator'), v = typeof view, last = void view;"
        self.assertTrue(g.native_call("view.click(1)", tab + self.event_row(multi, "good")))
        self.assertFalse(g.native_call("view.click(1)", tab + self.event_row(multi, "bad", "failed", True)))
