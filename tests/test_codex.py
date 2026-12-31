"""Codex CLI/hook compatibility, sharing the real flock with Claude sessions.

A persistent shell named codex stands in for the owning agent process, so
the executable discovers its parent naturally rather than faking CLAUDE_PID.
"""

import importlib.util
import json
import os
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.test_lease import BIN, CONFIG, Session, wait_until


class CodexSession:
    def __init__(self, test, sid, parent=None):
        self.test, self.sid = test, sid
        executable = Path(test.directory, "codex")
        if not executable.exists():
            executable.symlink_to("/bin/sh")
        env = dict(test.env, CODEX_THREAD_ID=sid)
        if parent:
            env["CODEX_SESSION_ID"] = parent
        self.proc = subprocess.Popen([str(executable)], env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        test.addCleanup(self.die)

    @property
    def pid(self):
        return self.proc.pid

    def run(self, *args, stdin=None, thread=None):
        command = shlex.join([sys.executable, BIN, *args])
        if thread == "":
            command = "env -u CODEX_THREAD_ID -u CODEX_SESSION_ID " + command
        elif thread:
            command = "CODEX_THREAD_ID=" + shlex.quote(thread) + " " + command
        if stdin is not None:
            command = "printf %s " + shlex.quote(stdin) + " | " + command
        marker = b"__LEASE_TEST_EXIT__:"
        self.proc.stdin.write((command + "; printf '\\n__LEASE_TEST_EXIT__:%s\\n' \"$?\"\n").encode())
        self.proc.stdin.flush()
        output = b""
        deadline = time.monotonic() + 10
        while marker not in output:
            ready, _, _ = select.select([self.proc.stdout], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                raise AssertionError("Codex stand-in command timed out: " + command)
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                raise AssertionError("Codex stand-in exited: " + output.decode())
            output += chunk
        before, code = output.split(marker, 1)
        return subprocess.CompletedProcess(args, int(code.strip()), before.decode().rstrip("\n") + "\n", "")

    def hook(self, event, payload=None):
        data = dict(payload or {}, session_id=(payload or {}).get("session_id", self.sid))
        result = self.run("hook", event, stdin=json.dumps(data))
        self.test.assertEqual(result.returncode, 0, result.stdout)
        return json.loads(result.stdout) if result.stdout.strip() else None

    def bash(self, command):
        return self.hook("pretooluse", {"tool_name": "Bash", "tool_input": {"command": command}})

    def die(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()


class CodexLeaseTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="agent-lease-codex-test-")
        self.addCleanup(shutil.rmtree, self.directory, True)
        self.home = str(Path(self.directory, "lease"))
        Path(self.home).mkdir()
        Path(self.home, "resources.json").write_text(json.dumps(CONFIG))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "AGENT_LEASE_"))}
        self.env.update(AGENT_LEASE_HOME=self.home, AGENT_LEASE_TICK_SECONDS="0.05")
        self.notify_log = Path(self.directory, "codex-notices.jsonl")
        notify_bin = Path(self.directory, "notify-bin")
        notify_bin.mkdir()
        notify = notify_bin / "codex"
        notify.write_text(
            "#!/usr/bin/env python3\n"
            "import json,os,sys\n"
            "with open(os.environ['LEASE_TEST_NOTIFY_LOG'],'a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')\n"
            "if os.environ.get('LEASE_TEST_NOTIFY_FAIL'): sys.stderr.write('test resume failure\\n'); sys.exit(1)\n"
        )
        notify.chmod(0o755)
        self.env.update(PATH=str(notify_bin) + os.pathsep + self.env.get("PATH", ""),
                        LEASE_TEST_NOTIFY_LOG=str(self.notify_log))
        self.addCleanup(self.kill_holders)

    def holder(self):
        try:
            return json.loads(Path(self.home, "state/app/holder.json").read_text())
        except (OSError, ValueError):
            return None

    def kill_holders(self):
        holder = self.holder()
        if holder:
            try:
                os.kill(holder["holder_pid"], 9)
            except OSError:
                pass

    def acquire(self, session):
        return session.run("acquire", "app", "--purpose", "verify Codex compatibility")

    def test_native_codex_identity_renew_release_and_hook_guard(self):
        a = CodexSession(self, "codex-a")
        self.assertEqual(a.bash("make install")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.acquire(a).returncode, 0)
        self.assertEqual(self.holder()["owner_pid"], a.pid)
        self.assertEqual(self.holder()["agent"], "codex")
        self.assertEqual(self.holder()["session_id"], "codex-a")
        self.assertIsNone(a.bash("make install"))
        self.assertEqual(a.run("renew", "app", "--minutes", "30").returncode, 0)
        self.assertEqual(a.run("release", "app").returncode, 0)
        self.assertIsNone(self.holder())

    def test_claude_and_codex_contend_for_the_same_resource(self):
        claude, codex = Session(self, "claude-a"), CodexSession(self, "codex-b")
        self.assertEqual(self.acquire(claude).returncode, 0)
        self.assertEqual(self.acquire(codex).returncode, 3)
        self.assertEqual(codex.bash("make install")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(claude.run("release", "app").returncode, 0)
        self.assertEqual(self.acquire(codex).returncode, 0)
        self.assertEqual(self.acquire(claude).returncode, 3)
        self.assertEqual(claude.bash("make install")["hookSpecificOutput"]["permissionDecision"], "deny")
        codex.hook("sessionend")
        self.assertIsNone(self.holder())
        self.assertEqual(self.acquire(claude).returncode, 0)

    def test_same_id_clients_wait_for_handoff_and_cannot_renew_each_other(self):
        claude, codex = Session(self, "shared"), CodexSession(self, "shared")
        self.assertEqual(self.acquire(claude).returncode, 0)
        self.assertEqual(self.acquire(codex).returncode, 3)
        self.assertEqual(codex.run("renew", "app", "--minutes", "60").returncode, 1)
        self.assertEqual(codex.bash("make install")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(claude.run("release", "app").returncode, 0)
        self.assertEqual(codex.run("wait", "app").returncode, 0)
        self.assertEqual(self.holder()["agent"], "codex")
        self.assertEqual(claude.run("renew", "app").returncode, 1)
        self.assertEqual(claude.run("release", "app").returncode, 1)
        self.assertEqual(self.acquire(claude).returncode, 3)
        codex.hook("sessionend")
        self.assertEqual(claude.run("wait", "app").returncode, 0)
        self.assertEqual(self.holder()["agent"], "claude")

    def test_same_id_urgent_queues_survive_retry_and_scoped_cleanup(self):
        holder = Session(self, "holder")
        claude, codex = Session(self, "shared"), CodexSession(self, "shared")
        self.assertEqual(self.acquire(holder).returncode, 0)
        queue = Path(self.home, "state/app/queue")
        urgent = ("acquire", "app", "--urgent", "--purpose", "urgent")
        self.assertEqual(claude.run(*urgent).returncode, 3)
        self.assertEqual(codex.run(*urgent).returncode, 3)
        records = {json.loads(p.read_text())["agent"]: p for p in queue.glob("*.json")}
        self.assertEqual(set(records), {"codex", "claude"})
        # A pre-upgrade Claude entry retains its filename, timestamp and ticket.
        legacy = queue / ("0" * 20 + "-shared.json")
        records["claude"].rename(legacy)
        entry = json.loads(legacy.read_text())
        entry.pop("agent")
        legacy.write_text(json.dumps(entry))
        self.assertEqual(self.acquire(codex).returncode, 3)
        self.assertEqual(json.loads(legacy.read_text()), entry)
        self.assertEqual(self.acquire(claude).returncode, 3)
        self.assertEqual(json.loads(legacy.read_text())["ticket"], entry["ticket"])
        codex.hook("sessionend")
        self.assertEqual(list(queue.glob("*.json")), [legacy])
        self.assertEqual(holder.run("release", "app").returncode, 0)
        self.assertEqual(claude.run("wait", "app").returncode, 0)
        self.assertEqual(self.holder()["ticket"], entry["ticket"])

    def test_same_id_pool_requests_only_select_owned_leases(self):
        pool = ["aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"]
        config = dict(CONFIG, vmpal=dict(capacity=2, pools={"test": pool}))
        Path(self.home, "resources.json").write_text(json.dumps(config))
        claude, codex = Session(self, "shared"), CodexSession(self, "shared")
        for owner in (claude, codex):
            self.assertEqual(owner.run("acquire", "--pool", "test", "--purpose", "pool").returncode, 0)
        self.assertEqual(codex.run("renew", "--pool", "test").returncode, 0)
        self.assertEqual(codex.run("release", "--pool", "test").returncode, 0)
        state = json.loads(claude.run("status", "--json").stdout)
        self.assertEqual(state["vm:" + pool[0]]["holder"]["agent"], "claude")
        self.assertIsNone(state["vm:" + pool[1]]["holder"])
        self.assertEqual(claude.run("release", "--pool", "test").returncode, 0)

    def test_codex_owner_exit_releases_and_dead_waiter_is_pruned(self):
        a, b = CodexSession(self, "codex-a"), CodexSession(self, "codex-b")
        self.assertEqual(self.acquire(a).returncode, 0)
        self.assertEqual(self.acquire(b).returncode, 3)
        b.die()
        a.die()
        self.assertTrue(wait_until(lambda: self.holder() is None))
        c = CodexSession(self, "codex-c")
        self.assertEqual(self.acquire(c).returncode, 0)

    def test_same_process_parent_and_siblings_have_separate_leases_and_queue_entries(self):
        agent = CodexSession(self, "child-a", parent="parent")
        guard = json.dumps({"session_id": "parent", "tool_name": "Bash",
                            "tool_input": {"command": "make install"}})
        end = json.dumps({"session_id": "parent"})
        self.assertEqual(self.acquire(agent).returncode, 0)
        self.assertEqual(self.holder()["session_id"], "child-a")
        self.assertFalse(agent.run("hook", "pretooluse", stdin=guard).stdout.strip())
        for thread in ("parent", "child-b"):
            result = agent.run("hook", "pretooluse", stdin=guard, thread=thread)
            self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertEqual(agent.run("renew", "app", thread=thread).returncode, 1)
            self.assertEqual(agent.run("release", "app", thread=thread).returncode, 1)
            self.assertEqual(agent.run("acquire", "app", "--purpose", "queued", thread=thread).returncode, 3)
        queue = Path(self.home, "state/app/queue")
        self.assertEqual([json.loads(p.read_text())["session_id"] for p in sorted(queue.glob("*.json"))],
                         ["parent", "child-b"])
        agent.run("hook", "sessionend", stdin=end, thread="child-b")
        self.assertEqual(self.holder()["session_id"], "child-a")
        self.assertEqual([json.loads(p.read_text())["session_id"] for p in queue.glob("*.json")], ["parent"])
        agent.run("hook", "sessionend", stdin=end)
        self.assertIsNone(self.holder())
        self.assertEqual(agent.run("acquire", "app", "--purpose", "next", thread="parent").returncode, 0)
        self.assertEqual(self.holder()["session_id"], "parent")
        agent.run("hook", "sessionend", stdin=end, thread="child-b")
        self.assertEqual(self.holder()["session_id"], "parent")

    def test_codex_hook_agent_id_without_shell_environment(self):
        child = CodexSession(self, "child", parent="parent")
        self.assertEqual(self.acquire(child).returncode, 0)
        payload = {"session_id": "parent", "agent_id": "child", "tool_name": "Bash",
                   "tool_input": {"command": "make install"}}
        allowed = child.run("hook", "pretooluse", stdin=json.dumps(payload), thread="")
        self.assertFalse(allowed.stdout.strip())
        sibling = dict(payload, agent_id="sibling")
        denied = child.run("hook", "pretooluse", stdin=json.dumps(sibling), thread="")
        self.assertEqual(json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        child.run("hook", "sessionend", stdin=json.dumps(sibling), thread="")
        self.assertEqual(self.holder()["session_id"], "child")
        child.run("hook", "sessionend", stdin=json.dumps(payload), thread="")
        self.assertIsNone(self.holder())

    def test_codex_session_id_alone_cannot_authorize_or_release_parent(self):
        parent = CodexSession(self, "parent")
        self.assertEqual(self.acquire(parent).returncode, 0)
        for path in (None, "/tmp/other-00000000-0000-0000-0000-000000000001.jsonl"):
            payload = json.dumps({"session_id": "parent", "transcript_path": path,
                                  "tool_name": "Bash", "tool_input": {"command": "make install"}})
            denied = parent.run("hook", "pretooluse", stdin=payload, thread="")
            self.assertEqual(json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
            parent.run("hook", "sessionend", stdin=payload, thread="")
            self.assertEqual(self.holder()["session_id"], "parent")

    def test_unknown_hook_cannot_use_or_clean_up_same_id_clients(self):
        ps = Path(self.directory, "ps")
        env = dict(self.env, PATH=self.directory + os.pathsep + self.env["PATH"])

        def hook(event, payload):
            result = subprocess.run([sys.executable, BIN, "hook", event], env=env,
                                    input=json.dumps(payload), capture_output=True, text=True, check=True)
            return json.loads(result.stdout) if result.stdout.strip() else None

        codex = CodexSession(self, "shared")
        claude = Session(self, "shared")
        queue = Path(self.home, "state/app/queue")
        for owner, waiter in ((claude, codex), (codex, claude)):
            self.assertEqual(self.acquire(owner).returncode, 0)
            self.assertEqual(self.acquire(waiter).returncode, 3)
            held = self.holder()
            queued = next(queue.glob("*.json"))
            before = queued.read_bytes()
            for probe in ("exit 1", "echo '1 /bin/sh'"):
                ps.write_text("#!/bin/sh\n" + probe + "\n")
                ps.chmod(0o755)
                for extra in ({}, {"agent_id": "child"}, {"agent_id": "shared"}):
                    payload = dict(extra, session_id="shared")
                    guard = hook("pretooluse", dict(payload, tool_name="Bash",
                                                   tool_input={"command": "make install"}))
                    self.assertEqual(guard["hookSpecificOutput"]["permissionDecision"], "deny")
                    hook("sessionend", payload)
                    self.assertEqual(self.holder(), held)
                    self.assertEqual(queued.read_bytes(), before)
            self.assertEqual(waiter.run("release", "app").returncode, 0)
            self.assertEqual(owner.run("release", "app").returncode, 0)

    def test_cli_finds_codex_owner_across_nested_claude_process(self):
        for client in ("codex", "claude"):
            Path(self.directory, client).symlink_to("/bin/sh")
        command = shlex.join([sys.executable, BIN, "acquire", "app", "--purpose", "nested"])
        nested = shlex.join([str(Path(self.directory, "claude")), "-c", command + "; exit $?"])
        env = dict(self.env, CODEX_THREAD_ID="nested")
        with subprocess.Popen([Path(self.directory, "codex")], env=env, text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            proc.stdin.write(nested + "; echo done\n")
            proc.stdin.flush()
            try:
                self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
                self.assertIn("ACQUIRED", proc.stdout.readline())
                self.assertEqual(self.holder()["owner_pid"], proc.pid)
            finally:
                proc.stdin.close()
        self.assertTrue(wait_until(lambda: self.holder() is None))

    def test_legacy_claude_hook_uses_nearest_ancestor_without_environment(self):
        executable = Path(self.directory, "claude")
        executable.symlink_to("/bin/sh")

        def hook(event, **payload):
            command = shlex.join([sys.executable, BIN, "hook", event])
            result = subprocess.run([executable, "-c", command + "; exit $?"], env=self.env,
                                    input=json.dumps(dict(payload, session_id="shared")),
                                    capture_output=True, text=True, check=True)
            return json.loads(result.stdout) if result.stdout.strip() else None

        claude, codex = Session(self, "shared"), CodexSession(self, "shared")
        self.assertEqual(self.acquire(claude).returncode, 0)
        self.assertEqual(self.acquire(codex).returncode, 3)
        self.assertIsNone(hook("pretooluse", agent_id="child", tool_name="Bash",
                               tool_input={"command": "make install"}))
        hook("sessionend")
        self.assertIsNone(self.holder())
        self.assertEqual(self.acquire(codex).returncode, 0)
        self.assertEqual(self.acquire(claude).returncode, 3)
        hook("sessionend", agent_id="child")
        self.assertFalse(list(Path(self.home, "state/app/queue").glob("*.json")))
        self.assertEqual(self.holder()["agent"], "codex")

    def test_rollout_filename_identifies_main_and_child_without_hook_environment(self):
        parent = "00000000-0000-0000-0000-000000000001"
        child = "00000000-0000-0000-0000-000000000002"
        agent = CodexSession(self, parent, parent=parent)
        for owner, sibling, suffix in ((parent, child, ""), (child, parent, ""),
                                       (parent, child, "_" + child), (child, parent, "_" + parent)):
            self.assertEqual(agent.run("acquire", "app", "--purpose", "guard", thread=owner).returncode, 0)
            payload = {"session_id": parent, "tool_name": "Bash", "tool_input": {"command": "make install"}}
            for thread in (sibling, owner):
                payload["transcript_path"] = f"/tmp/rollout-2026-12-31T11-22-33-{thread}{suffix}.jsonl"
                guard = agent.run("hook", "pretooluse", stdin=json.dumps(payload), thread="")
                agent.run("hook", "sessionend", stdin=json.dumps(payload), thread="")
                if thread == sibling:
                    self.assertEqual(json.loads(guard.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
                    self.assertEqual(self.holder()["session_id"], owner)
                else:
                    self.assertFalse(guard.stdout.strip())
                    self.assertIsNone(self.holder())

    def test_claude_hook_agent_id_keeps_session_identity(self):
        claude = Session(self, "claude")
        self.assertEqual(self.acquire(claude).returncode, 0)
        self.assertIsNone(claude.hook("pretooluse", {"agent_id": "subagent", "tool_name": "Bash",
                                                    "tool_input": {"command": "make install"}}))
        claude.hook("sessionend", {"agent_id": "subagent"})
        self.assertIsNone(self.holder())

    def test_missing_hook_sid_uses_thread(self):
        child = CodexSession(self, "child")
        child.hook("pretooluse", {"session_id": "parent", "tool_name": "Bash"})
        self.assertEqual(self.acquire(child).returncode, 0)
        result = child.run("hook", "pretooluse", stdin=json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "make install"}}))
        self.assertFalse(result.stdout.strip())
        child.run("hook", "sessionend", stdin="{}")
        self.assertIsNone(self.holder())

    def test_queued_codex_wait_notifies_owner_once_after_acquiring(self):
        claude = Session(self, "claude-holder")
        child = CodexSession(self, "codex-child", parent="codex-parent")
        self.assertEqual(self.acquire(claude).returncode, 0)
        self.assertEqual(self.acquire(child).returncode, 3)
        queued = next(Path(self.home, "state/app/queue").glob("*.json"))
        self.assertEqual(json.loads(queued.read_text())["claude_pid"], child.pid)
        with ThreadPoolExecutor(max_workers=1) as executor:
            waiting = executor.submit(child.run, "wait", "app", "--resume", "--purpose", "notification test")
            time.sleep(0.15)
            self.assertFalse(waiting.done())
            self.assertFalse(self.notify_log.exists())
            self.assertEqual(claude.run("release", "app").returncode, 0)
            result = waiting.result(timeout=5)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.holder()["session_id"], "codex-child")
        notices = [json.loads(line) for line in self.notify_log.read_text().splitlines()]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0][:3], ["queue", "--thread", "codex-child"])
        self.assertIn("ACQUIRED", notices[0][4])
        self.assertEqual(notices[0][-1], "--resume")
        self.assertEqual(child.run("wait", "app").returncode, 0)
        self.assertEqual(len(self.notify_log.read_text().splitlines()), 1)

    def test_codex_notification_failure_keeps_successful_lease(self):
        self.env["LEASE_TEST_NOTIFY_FAIL"] = "1"
        codex = CodexSession(self, "codex-a")
        claude = Session(self, "owner")
        self.acquire(claude)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(codex.run, "wait", "app", "--resume")
            self.assertTrue(wait_until(lambda: list(Path(self.home, "state/app/queue").glob("*.json"))))
            claude.run("release", "app")
            result = future.result(timeout=5)
        self.assertEqual(result.returncode, 0)
        self.assertIn("ACQUIRED app", result.stdout)
        self.assertIn("Codex resume notice: test resume failure", result.stdout)
        self.assertEqual(self.holder()["session_id"], "codex-a")

    def test_no_notice_for_default_wait_or_immediate_resume(self):
        a, b = Session(self, "owner"), CodexSession(self, "codex-a")
        self.acquire(a)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(b.run, "wait", "app")
            self.assertTrue(wait_until(lambda: list(Path(self.home, "state/app/queue").glob("*.json"))))
            a.run("release", "app")
            self.assertEqual(future.result(timeout=5).returncode, 0)
        b.run("release", "app")
        self.assertEqual(b.run("wait", "app", "--resume").returncode, 0)
        self.assertFalse(self.notify_log.exists())

    def test_released_before_dispatch_suppresses_resume(self):
        owner = Session(self, "owner")
        b = CodexSession(self, "codex-a")
        other = CodexSession(self, "codex-a")
        self.acquire(owner)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(b.run, "wait", "app", "--resume")
            self.assertTrue(wait_until(lambda: list(Path(self.home, "state/app/queue").glob("*.json"))))
            owner.run("release", "app")
            self.assertTrue(wait_until(lambda: (self.holder() or {}).get("session_id") == "codex-a"))
            other.run("release", "app")
            self.acquire(other)
            self.assertEqual(future.result(timeout=5).returncode, 0)
        self.assertFalse(self.notify_log.exists())

    def test_claude_wait_does_not_queue_codex_message(self):
        claude = Session(self, "claude-holder")
        self.assertEqual(claude.run("wait", "app").returncode, 0)
        self.assertEqual(self.holder()["session_id"], "claude-holder")
        self.assertFalse(self.notify_log.exists())

    def test_missing_codex_owner_is_rejected(self):
        env = dict(self.env, CODEX_THREAD_ID="not-a-live-codex-session")
        # The test runner may itself run beneath a real Codex; isolate the parent
        # lookup so this failure case is independent of the developer's runner.
        spec = importlib.util.spec_from_loader("lease", loader=None)
        module = importlib.util.module_from_spec(spec)
        exec(compile(Path(BIN).read_text(), BIN, "exec"), module.__dict__)
        from unittest.mock import patch
        with patch.dict(os.environ, env, clear=True), patch.object(module, "codex_pid", return_value=None):
            with self.assertRaises(SystemExit) as error:
                module.session_identity()
        self.assertEqual(error.exception.code, 2)


class CodexInstallerTest(unittest.TestCase):
    def test_registration_preserves_unrelated_hooks_and_removal_is_scoped(self):
        spec = importlib.util.spec_from_file_location("lease_install", Path(BIN).resolve().parents[1] / "install.py")
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with tempfile.TemporaryDirectory(prefix="lease-install-test-") as directory:
            config = Path(directory, "resources.json")
            config.write_text(json.dumps(CONFIG))
            hooks = Path(directory, "hooks.json")
            unrelated = {"type": "command", "command": "echo existing"}
            hooks.write_text(json.dumps({"description": "keep me", "hooks": {
                "PostToolUse": [{"hooks": [unrelated]}]}}))
            installer.CONFIG = str(config)
            installer.write_settings(str(hooks), False, False, codex=True)
            first = json.loads(hooks.read_text())
            installer.write_settings(str(hooks), False, False, codex=True)
            self.assertEqual(first, json.loads(hooks.read_text()))
            self.assertEqual(first["description"], "keep me")
            self.assertEqual(first["hooks"]["SessionEnd"][0]["hooks"][0]["timeout"], 3)
            self.assertIn("^Bash$", first["hooks"]["PreToolUse"][0]["matcher"])
            self.assertEqual(first["hooks"]["PostToolUse"][0]["hooks"], [unrelated])
            config.write_text(json.dumps(dict(CONFIG, vmpal={})))
            installer.write_settings(str(hooks), False, False, codex=True)
            groups = json.loads(hooks.read_text())["hooks"]["PreToolUse"]
            self.assertEqual(groups[0], first["hooks"]["PreToolUse"][0])
            self.assertRegex("mcp__vmpal__vmpal_exec", groups[1]["matcher"])
            installer.write_settings(str(hooks), True, False, codex=True)
            self.assertEqual(json.loads(hooks.read_text()), {"description": "keep me", "hooks": {
                "PostToolUse": [{"hooks": [unrelated]}]}})


if __name__ == "__main__":
    unittest.main()
