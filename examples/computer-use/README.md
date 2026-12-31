# Codex Computer Use on macOS

This optional example checks the current Codex thread's `screen` lease before
native Computer Use calls. Browser tabs can run in parallel. The default
AgentLease installer leaves this example disabled.

## Setup

Install AgentLease and configure the `screen` resource first. The example
expects Python 3.9+ at `/usr/bin/python3`, AgentLease at `~/.local/bin/agent-lease`
and Node.js at `/opt/homebrew/bin/node` (tested with Node 26). Adjust the
paths in the hook and matcher if your installation differs.

From this directory, install the pinned parser and run the tests.

```sh
(cd cua_screen && npm ci --ignore-scripts)
/usr/bin/python3 -m unittest -v test_cua_guard
```

Copy `cua_guard.py` and the entire `cua_screen` directory, including
`node_modules`, into `~/.codex/hooks/`. Back up any existing files first.
Add the following group to the `hooks.PreToolUse` array in
`~/.codex/hooks.json`, preserving existing entries. Register it only once.

```json
{
  "matcher": "^mcp__cua_repl__js$",
  "hooks": [
    {
      "type": "command",
      "command": "/usr/bin/python3 -I \"$HOME/.codex/hooks/cua_guard.py\"",
      "timeout": 3
    }
  ]
}
```

Review and trust the command in Codex. To remove the example, remove this
group and restore any files you replaced.

## Behavior and limits

- Acquire `screen` in the thread doing the native work. If queued, wait for
  acquisition. Release immediately after the final UI check. Releasing a
  lease does not stop screen capture. Ending a short GUI task lets the
  client clean up its own capture streams.
- The hook reads up to 8 MiB from the local transcript tail. It sends recent
  binding code and the current snippet to a local Acorn parser over stdin.
  The parser does not execute snippets or store a binding database.
- This advisory check covers direct `cua.getApp`, desktop `launch_app` and
  recent named top-level app bindings. Dynamic aliases, nested scopes and
  bindings outside the history window may be missed. If an assignment
  might have succeeded before a later error, the hook can require a lease
  until a successful rebind or REPL reset. Parser failures also require a
  lease. Denial messages are in Chinese.
- After the specific 10-round MRTR recovery error, the hook asks for a
  REPL reset before retrying within five minutes. Recheck the UI before
  repeating an action that might already have taken effect.
