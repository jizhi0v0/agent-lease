"""Exercise the installer and both CLI names under a private fake HOME."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class InstallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(HOME=tmp.name, PATH=os.environ["PATH"], CLAUDE_PID=str(os.getpid()),
                        CLAUDE_CODE_SESSION_ID="owner")
        self.home = self.root / ".agent-lease"
        self.old = self.root / ".claude/lease"
        self.cli = self.root / ".local/bin/agent-lease"
        self.alias = self.cli.with_name("claude-lease")

    def install(self, *args, ok=True):
        result = subprocess.run([sys.executable, ROOT / "install.py", *args],
                                env=self.env, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        return result.stdout

    def run_cli(self, cli, *args, sid="owner", rc=0):
        result = subprocess.run([cli, *args], env=dict(self.env, CLAUDE_CODE_SESSION_ID=sid),
                                capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
        self.assertEqual(result.returncode, rc, result.stderr)
        return result.stdout

    def test_fresh_install_and_reinstall(self):
        self.install()
        self.install()
        self.assertTrue((self.home / "resources.json").exists())
        self.assertTrue(self.cli.samefile(self.alias))
        self.assertIn("agent-lease acquire", self.run_cli(self.alias, "--help"))
        self.assertFalse(self.old.exists())

    def test_live_upgrade_and_both_hook_sets(self):
        installed = self.old / "bin/claude-lease"
        installed.parent.mkdir(parents=True)
        shutil.copy2(ROOT / "bin/agent-lease", installed)
        self.alias.parent.mkdir(parents=True)
        self.alias.symlink_to(installed)
        config = self.old / "resources.json"
        config.write_text(json.dumps({"resources": {"screen": {}}, "vmpal": {}}))
        settings = [self.root / ".claude/settings.json", self.root / ".codex/hooks.json"]
        extra = {"type": "command", "command": "echo claude-lease hook sessionstart"}
        for path in settings:
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps({"hooks": {"SessionStart": [{"hooks": [
                {"type": "command", "command": f"{self.alias} hook sessionstart"}, extra]}]}}))
        flags = ("--hooks", "--codex-hooks")
        self.assertIn("vmpal", self.install(*flags, "--dry-run"))
        self.assertFalse(self.home.exists())
        self.run_cli(self.alias, "acquire", "screen", "--purpose", "before")
        try:
            self.run_cli(self.alias, "acquire", "screen", "--purpose", "after", sid="next", rc=3)
            before = self.run_cli(self.alias, "status", "--json")
            self.install(*flags)
            self.install(*flags)
            self.assertTrue(self.home.samefile(self.old))
            self.assertTrue(installed.samefile(self.cli))
            self.assertEqual(self.run_cli(self.cli, "status", "--json"), before)
            for path in settings:
                hooks = json.loads(path.read_text())["hooks"]
                start = [h for group in hooks["SessionStart"] for h in group["hooks"]]
                self.assertIn(extra, start)
                self.assertEqual([h["command"] for h in start if h != extra],
                                 [f"{self.cli} hook sessionstart"])
                self.assertEqual(len(hooks["PreToolUse"]), 1)
            self.run_cli(self.cli, "release", "screen")
            self.run_cli(self.alias, "acquire", "screen", "--purpose", "after", sid="next")
            self.run_cli(self.cli, "release", "screen", sid="next")
        finally:
            self.run_cli(self.alias, "hook", "sessionend")

    def test_legacy_home_and_override_precedence(self):
        first, second = self.root / "first", self.root / "second"
        self.env["CLAUDE_LEASE_HOME"] = str(first)
        self.install()
        (first / "resources.json").write_text('{"resources":{"old":{}}}')
        self.assertIn("old", json.loads(self.run_cli(self.cli, "status", "--json")))
        self.env["AGENT_LEASE_HOME"] = str(second)
        second.mkdir()
        (second / "resources.json").write_text('{"resources":{"new":{}}}')
        self.assertEqual(list(json.loads(self.run_cli(self.alias, "status", "--json"))), ["new"])

    def test_foreign_link_and_split_home_refused(self):
        self.cli.parent.mkdir(parents=True)
        self.alias.symlink_to(sys.executable)
        self.install(ok=False)
        self.assertTrue(self.alias.samefile(sys.executable))
        self.assertFalse(self.cli.exists())
        self.alias.unlink()
        self.home.mkdir()
        self.old.mkdir(parents=True)
        self.install(ok=False)
        self.assertFalse(self.cli.exists())

    def test_unrelated_executables_in_custom_home_are_untouched(self):
        self.env["CLAUDE_LEASE_HOME"] = str(self.root)
        (self.root / "bin").mkdir()
        for name in ("agent-lease", "claude-lease"):
            existing = self.root / "bin" / name
            existing.write_bytes(b"foreign program")
            self.install(ok=False)
            self.assertEqual(existing.read_bytes(), b"foreign program")
            existing.unlink()
            self.assertFalse(self.cli.exists())

    def test_alias_can_point_to_a_different_legacy_checkout(self):
        checkout = self.root / "previous" / "bin" / "claude-lease"
        checkout.parent.mkdir(parents=True)
        source = (ROOT / "bin/agent-lease").read_text().replace("AgentLease:", "claude-lease:", 1)
        checkout.write_text(source)
        self.alias.parent.mkdir(parents=True)
        self.alias.symlink_to(checkout)
        self.install()
        self.assertEqual(checkout.read_text(), source)
        self.assertTrue(self.cli.samefile(self.alias))
        self.assertFalse(self.alias.samefile(checkout))

    def test_reinstall_repairs_missing_executable(self):
        self.install()
        (self.home / "bin/agent-lease").unlink()
        self.install()
        self.assertTrue(self.cli.samefile(self.alias))

    def test_symlink_parent_does_not_hide_unrelated_public_file(self):
        child = self.root / "other/child"
        child.mkdir(parents=True)
        redirect = self.root / "redirect"
        redirect.symlink_to(child)
        self.env["AGENT_LEASE_HOME"] = str(redirect / "../.local")
        self.cli.parent.mkdir(parents=True)
        self.cli.write_text("unrelated")
        self.install(ok=False)
        self.assertEqual(self.cli.read_text(), "unrelated")

    def test_override_with_missing_parent_reads_installed_config(self):
        self.env["AGENT_LEASE_HOME"] = str(self.root / "missing/../leases")
        self.install()
        config = self.root / "leases/resources.json"
        config.write_text('{"resources":{"example":{}}}')
        self.assertIn("example", json.loads(self.run_cli(self.cli, "status", "--json")))

    def test_reinstall_repairs_aliases_through_removed_parent(self):
        self.install()
        for command in (self.cli, self.alias):
            command.unlink()
            command.symlink_to(self.root / "staging/../.agent-lease/bin/agent-lease")
        (self.home / "bin/agent-lease").unlink()
        self.install()
        self.assertTrue(self.cli.samefile(self.alias))
        self.assertTrue(self.cli.samefile(self.home / "bin/agent-lease"))
