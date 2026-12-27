#!/usr/bin/env python3
"""Install AgentLease for this user on this host.

  ./install.py                     install the CLI (a copy, so editing this checkout
                                   changes nothing until the next install), create an
                                   empty resources.json
  ./install.py --hooks             also register the hooks in ~/.claude/settings.json
  ./install.py --codex-hooks       register hooks in $CODEX_HOME/hooks.json (~/.codex)
  ./install.py --hooks --codex-hooks  register both, sharing the same lease state
  ./install.py --hooks --dry-run   print what --hooks would write, change nothing
  ./install.py --settings PATH     register the hooks in another settings file
  ./install.py --remove-hooks      take the hooks out again
  ./install.py --remove-codex-hooks take only Codex's hooks out again

Re-run with --hooks after changing the "tool" patterns in resources.json: the
PreToolUse matcher is built from them so other tools never start the hook.
"""

import json
from pathlib import Path
import os
import shutil
import sys
import time
import tempfile

REPO = os.path.dirname(os.path.abspath(__file__))
BIN = os.path.join(REPO, "bin", "agent-lease")
LINK = os.path.expanduser("~/.local/bin/agent-lease")
OLD_LINK = os.path.expanduser("~/.local/bin/claude-lease")
OLD_HOME = os.path.expanduser("~/.claude/lease")
OVERRIDE = os.environ.get("AGENT_LEASE_HOME") or os.environ.get("CLAUDE_LEASE_HOME")
HOME = os.path.realpath(os.path.expanduser(OVERRIDE)) if OVERRIDE else os.path.expanduser("~/.agent-lease")
UPGRADE = not OVERRIDE and os.path.isdir(OLD_HOME) and not os.path.lexists(HOME)
CONFIG = os.path.join(OLD_HOME if UPGRADE else HOME, "resources.json")
INSTALLED = os.path.join(HOME, "bin", "agent-lease")
OLD_INSTALLED = os.path.join(HOME, "bin", "claude-lease")


def lease_executable(path):
    # A missing installed binary can leave both managed aliases dangling.
    if os.path.islink(path) and not os.path.exists(path):
        return os.path.realpath(path) == os.path.realpath(INSTALLED) and not os.path.lexists(INSTALLED)

    # Both released names used this module header. Recognize old checkout
    # links without executing the target or assuming a checkout directory.
    if not os.path.isfile(path):
        return False
    with open(path, "rb") as f:
        f.readline(128)
        return f.readline(128).startswith((
            b'"""claude-lease: advisory, queued leases on shared machine resources',
            b'"""AgentLease: advisory, queued leases on shared machine resources',
        ))


def link_cli(path, target):
    if os.path.exists(path) and os.path.samefile(path, target):
        return
    with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as tmp:
        link = os.path.join(tmp, "link")
        os.symlink(target, link)
        os.replace(link, path)
    print("Linked %s -> %s" % (path, target))


def install_cli():
    source = Path(BIN).read_text()
    compile(source, BIN, "exec")
    if not OVERRIDE and os.path.isdir(OLD_HOME) and not UPGRADE:
        if not os.path.isdir(HOME) or not os.path.samefile(HOME, OLD_HOME):
            sys.exit("Two separate lease directories exist. Select AGENT_LEASE_HOME explicitly.")
    # Validate the public links and both destination files before writing.
    for link, name in ((LINK, "agent-lease"), (OLD_LINK, "claude-lease")):
        destination = os.path.join(OLD_HOME if UPGRADE else HOME, "bin", name)
        if os.path.lexists(destination) and not lease_executable(destination):
            sys.exit("Refusing to replace unrelated file: %s" % destination)
        public_dir = os.path.realpath(os.path.dirname(link))
        if public_dir != os.path.realpath(os.path.dirname(destination)) and os.path.lexists(link):
            if not os.path.islink(link) or not lease_executable(link):
                sys.exit("%s is not an AgentLease link. Move it away first." % link)
    if os.path.exists(CONFIG):
        json.loads(Path(CONFIG).read_text())
    if UPGRADE:
        # Never move a directory in use by detached holders.
        os.symlink(OLD_HOME, HOME)
    os.makedirs(HOME, mode=0o700, exist_ok=True)
    os.makedirs(os.path.dirname(INSTALLED), exist_ok=True)
    os.makedirs(os.path.dirname(LINK), exist_ok=True)
    with tempfile.TemporaryDirectory(dir=os.path.dirname(INSTALLED)) as tmp:
        exe = Path(tmp, "agent-lease")
        exe.write_text(source)
        exe.chmod(0o755)
        os.replace(exe, INSTALLED)
    print("Installed %s" % INSTALLED)
    link_cli(OLD_INSTALLED, INSTALLED)
    link_cli(LINK, INSTALLED)
    link_cli(OLD_LINK, INSTALLED)


def ensure_config():
    os.makedirs(HOME, exist_ok=True)
    if os.path.exists(CONFIG):
        json.loads(Path(CONFIG).read_text())  # fail loudly on a broken file
        print("Config kept: %s" % CONFIG)
        return
    with open(CONFIG, "w") as f:
        json.dump({"resources": {}}, f, indent=2)
        f.write("\n")
    print("Created empty %s (see examples/resources.json)" % CONFIG)


def matcher():
    resources = (json.loads(Path(CONFIG).read_text()).get("resources") or {}) if os.path.exists(CONFIG) else {}
    tools = []
    for spec in resources.values():
        for rule in spec.get("match") or []:
            if rule.get("tool") and rule["tool"] not in tools:
                tools.append(rule["tool"])
    return "|".join(tools)


def without_ours(hooks):
    managed = {f"{link} hook {event}" for link in (LINK, OLD_LINK)
               for event in ("pretooluse", "sessionstart", "sessionend")}
    out = {}
    for event, groups in hooks.items():
        kept = []
        for g in groups:
            hs = [h for h in g.get("hooks", []) if h.get("command") not in managed]
            if hs:
                kept.append(dict(g, hooks=hs))
        if kept:
            out[event] = kept
    return out


def ours(match, codex=False):
    cmd = lambda ev: {"type": "command", "command": "%s hook %s" % (LINK, ev),
                      "timeout": 3 if codex and ev == "sessionend" else 10}
    h = {"SessionStart": [{"hooks": [cmd("sessionstart")]}],
         "SessionEnd": [{"hooks": [cmd("sessionend")]}]}
    if match:
        h["PreToolUse"] = [{"matcher": match, "hooks": [cmd("pretooluse")]}]
    # A separate group preserves the trusted matcher for existing host rules.
    if os.path.exists(CONFIG) and "vmpal" in json.loads(Path(CONFIG).read_text()):
        h.setdefault("PreToolUse", []).append({
            "matcher": r"^mcp__vmpal(_[a-zA-Z0-9._-]+)?__vmpal_.*$",
            "hooks": [cmd("pretooluse")]})
    return h


def write_settings(path, remove, dry_run, codex=False):
    settings = json.loads(Path(path).read_text()) if os.path.exists(path) else {}
    hooks = without_ours(settings.get("hooks") or {})
    if not remove:
        for event, groups in ours(matcher(), codex=codex).items():
            hooks.setdefault(event, []).extend(groups)
    new = dict(settings)
    if hooks:
        new["hooks"] = hooks
    else:
        new.pop("hooks", None)
    text = json.dumps(new, indent=2, ensure_ascii=False) + "\n"
    json.loads(text)
    if dry_run:
        print(json.dumps({"hooks": hooks}, indent=2, ensure_ascii=False))
        return
    if os.path.exists(path):
        backup = "%s.bak-agent-lease-%s-%09d" % (path, time.strftime("%Y%m%d-%H%M%S"), time.time_ns() % 10**9)
        if os.path.exists(backup):
            sys.exit("backup %s already exists; not overwriting it" % backup)
        shutil.copy2(path, backup)
        print("Backed up %s -> %s" % (path, backup))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".agent-lease.tmp"
    with open(tmp, "w") as f:
        f.write(text)
    json.loads(Path(tmp).read_text())
    os.replace(tmp, path)
    print("%s agent-lease hooks in %s" % ("Removed" if remove else "Registered", path))


def main(argv):
    if "-h" in argv or "--help" in argv:
        print(__doc__)
        return
    settings = os.path.expanduser("~/.claude/settings.json")
    if "--settings" in argv:
        settings = os.path.abspath(argv[argv.index("--settings") + 1])
    dry = "--dry-run" in argv
    if not dry:
        install_cli()
        ensure_config()
    if "--hooks" in argv or "--remove-hooks" in argv or "--settings" in argv:
        write_settings(settings, "--remove-hooks" in argv, dry)
    if "--codex-hooks" in argv or "--remove-codex-hooks" in argv:
        codex_settings = os.path.join(os.path.expanduser(os.environ.get("CODEX_HOME", "~/.codex")), "hooks.json")
        remove = "--remove-codex-hooks" in argv
        write_settings(codex_settings, remove, dry, codex=True)
        if not remove and not dry:
            print("Codex: review and trust the new hooks with /hooks (or Settings > Hooks) before use.")


if __name__ == "__main__":
    main(sys.argv[1:])
