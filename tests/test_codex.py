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

    def run(self, *args, stdin=None):
        command = shlex.join([sys.executable, BIN, *args])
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

    def test_codex_owner_exit_releases_and_dead_waiter_is_pruned(self):
        a, b = CodexSession(self, "codex-a"), CodexSession(self, "codex-b")
        self.assertEqual(self.acquire(a).returncode, 0)
        self.assertEqual(self.acquire(b).returncode, 3)
        b.die()
        a.die()
        self.assertTrue(wait_until(lambda: self.holder() is None))
        c = CodexSession(self, "codex-c")
        self.assertEqual(self.acquire(c).returncode, 0)

    def test_codex_subagent_cli_and_hook_share_parent_lease(self):
        child = CodexSession(self, "codex-child")
        child.hook("pretooluse", {"session_id": "codex-parent", "tool_name": "Bash",
                                  "tool_input": {"command": "agent-lease acquire app --purpose test"}})
        self.assertEqual(self.acquire(child).returncode, 0)
        self.assertEqual(self.holder()["session_id"], "codex-parent")
        self.assertIsNone(child.hook("pretooluse", {"session_id": "codex-parent", "tool_name": "Bash",
                                                    "tool_input": {"command": "make install"}}))
        self.assertEqual(child.run("release", "app").returncode, 0)

    def test_missing_hook_sid_retains_registered_parent(self):
        child = CodexSession(self, "child")
        child.hook("pretooluse", {"session_id": "parent", "tool_name": "Bash"})
        self.assertEqual(self.acquire(child).returncode, 0)
        result = child.run("hook", "pretooluse", stdin=json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "make install"}}))
        self.assertFalse(result.stdout.strip())
        child.run("hook", "sessionend", stdin="{}")
        self.assertIsNone(self.holder())

    def test_codex_native_parent_session_before_first_hook(self):
        child = CodexSession(self, "codex-child", parent="codex-parent")
        child.run("hook", "pretooluse", stdin=json.dumps({"tool_name": "Bash"}))
        self.assertEqual(self.acquire(child).returncode, 0)
        self.assertEqual(self.holder()["session_id"], "codex-parent")
        self.assertEqual(child.run("release", "app").returncode, 0)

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
        self.assertEqual(self.holder()["session_id"], "codex-parent")
        notices = [json.loads(line) for line in self.notify_log.read_text().splitlines()]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0][:3], ["queue", "--thread", "codex-parent"])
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
        other = CodexSession(self, "same", parent="codex-a")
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
