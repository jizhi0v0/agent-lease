# AgentLease

Advisory, queued leases on shared machine resources for concurrent Claude Code
and Codex sessions on one host. Typical resources: an app that every worktree installs to
the same place (`make install` → `/Applications/…`), or full-screen computer use.

Without it, sessions do not know about each other: one session's install
silently replaces the build another session is verifying. With it:

- **Discovery.** A `PreToolUse` hook blocks a tool call that uses a resource the
  session does not hold, and the block message says who holds it (session name
  from `ListAgents`, folder, branch, purpose, since/until), how many other
  sessions wait, and what to do next (queue, or your place if already queued).
  It blocks even when the resource is free: the session must take the lease
  before it uses the resource, so that it is on record while it does.
  A `SessionStart` hook puts the current state into every new session's context.
  A `SessionEnd` hook releases the ending session's leases and takes it out of
  every queue.
- **Queueing, not grabbing.** First come, first served, with a time limit.
  `--urgent` (only for when the user says so) moves a session to the front of
  the queue; it never takes the lease away from its holder.
- **Automatic lease handoff.** The waiting session runs `agent-lease wait` as
  a background command; it acquires the lease and exits when its turn comes.
  Default waits are silent in Codex. Collect the command result before using
  the lease. For an idle session, opt in with `wait --resume`. Only a waiter
  that actually blocked and won sends one directed `codex queue --resume`
  for the entire request. It rechecks the grant after one second. A message
  already submitted to Codex can arrive late, so check ownership on receipt.
- **No stale locks.** The lease is an `flock` held by a detached process that
  exits when the owning agent process dies, when the lease
  expires, or on release.

## Guest and host concurrency

Use `screen` for foreground desktop interaction. The example resource
`duo-updater` covers only the installed DuoUpdater app, process and settings.
Request both together for foreground DuoUpdater tests. If upgrading from
`duo-app`, rename the key in resources.json while the lease and queue are idle.

DuoTerminal MCP calls on existing sessions can run alongside desktop tests
without either lease. Coordinate commands on the same terminal session.
Use `screen` if opening or approving a connection will take foreground focus.

Release host leases before guest-only work. Different VMs can run concurrently
with each other and with the host. Use the UUID from `vmpal_list_vms`.
VM display names and paths are rejected because they can change or collide.

Add this top-level section to resources.json and reinstall both hook sets.
Replace the sample UUIDs with interchangeable machines. Omit capacity to
allow any number of concurrent guest leases.

```json
{
  "vmpal": {
    "capacity": 2,
    "pools": {
      "test": [
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
        "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
      ]
    }
  }
}
```

```bash
agent-lease acquire screen duo-updater --purpose 'host acceptance'
agent-lease release screen duo-updater
agent-lease acquire --pool test --purpose 'guest acceptance'
# Use the UUID printed by ACQUIRED. Release the selected VM when done.
agent-lease release vm:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa
agent-lease stats
```

Use a specific `vm:<UUID>` for a required original guest. The pool selects
the first available member in configuration order. It does not start VMs or
check guest health. Capacity counts leased guests, including explicit targets,
independently of VM power state. Keep pool membership stable while waiting.

Metadata queries are free. Guest actions, files, execution and snapshots
require the VM lease. Foreground starts, show and window operations also
require `screen`. Acquire both together for that phase and release `screen`
as soon as possible. A macOS guest can need a visible window for screen
tools. Avoid host focus changes during guest-only work. Hooks cover global
and VM-specific VMPal MCP calls in clients that expose those calls to hooks.
Other clients and direct shell automation must follow the protocol manually.

Finish the last host UI check, then run `agent-lease release screen`
immediately, even when you acquired a group. Keep the app or guest for
background verification and release those resources separately. The agent
signals this boundary explicitly because pauses between UI calls can be
part of one interaction. If you need the full group again, release any
overlapping leases before reacquiring it.

For a queued request repeat the same targets with `wait`. A group takes
all resources together with the shortest applicable TTL. Pending groups
keep their FIFO place on each target. Unrelated work can proceed. Avoid
holding a subset while waiting for the rest. Cancel a pending group with
`release` on any member, or cancel a pool with `release --pool NAME`.
Already running older wait processes retain their old notification behavior.
When a new request queues behind a pre-upgrade holder, one temporary observer
watches its holder record (kqueue on macOS, periodic checks elsewhere). It
rechecks the queue on release without taking the desktop or VM lock. Renewals
rearm the watch. The observer exits after handoff or cancellation. Grace runs
from the scheduler observing the entire request ready, and is reset when the
scheduler observes it blocked again.

Local `events.jsonl` records timestamps, event types, resource classes,
random request IDs and acquisition wait times. `stats` aggregates it since
installation. For each group, `screen_ended` counts completed screen holds
and `screen_seconds` totals their duration up to screen release, expiry or
owner exit. These measure lease occupancy, not mouse or keyboard activity.
Group `released` still counts the final explicit release. Older logs and
abruptly killed holders without an end event contribute no duration.
VM IDs, purposes, session IDs and paths stay out of this log.

## Upgrading from claude-lease

Run `./install.py --hooks --codex-hooks` from the new checkout. The installer
keeps the `claude-lease` command as an alias. Existing installations expose
the original directory through `~/.agent-lease` so running holders, waiters
and both CLI names use the same files throughout the upgrade. Leave the
original directory in place. New installations use `~/.agent-lease` directly.

Use `AGENT_LEASE_HOME`, `AGENT_LEASE_GRACE_SECONDS` and `AGENT_LEASE_TICK_SECONDS`
for overrides. The corresponding `CLAUDE_LEASE_*` names still work. A new
name takes precedence. Use the same home in both clients and the installer.
Trust the renamed Codex hook commands again after upgrading.

## Install

```bash
git clone https://github.com/jizhi0v0/agent-lease.git ~/Developer/github/agent-lease
cd ~/Developer/github/agent-lease
./install.py                     # copies the CLI to ~/.agent-lease/bin, links ~/.local/bin/agent-lease, creates resources.json
$EDITOR ~/.agent-lease/resources.json   # see examples/resources.json
./install.py --hooks --dry-run   # preview the hooks section
./install.py --hooks             # register the hooks in ~/.claude/settings.json (backs it up first)
./install.py --codex-hooks       # register Codex's hooks in ~/.codex/hooks.json (respects CODEX_HOME)
# Use --hooks --codex-hooks together to register both clients.
```

The CLI is copied, not linked, so editing the checkout does not change what
running sessions execute; re-run `./install.py` to ship a change (it refuses a
file that does not parse). Re-run the appropriate hook-install command after changing any `"tool"` pattern: the
`PreToolUse` matcher is built from them, so other tools never start the hook.
`./install.py --remove-hooks` takes the hooks out again. Hooks are reloaded by
running Claude sessions within a couple of seconds. `--remove-codex-hooks`
removes only the Codex entries, preserving unrelated hooks.

For Codex, review and trust the new definitions with `/hooks` in the CLI or
Settings → Hooks in the desktop app. New or changed hooks are skipped until
trusted; registration alone does not activate protection. Restart a client
that has not loaded the updated hooks. Codex's `exec_command` (including calls
from code mode) reaches `PreToolUse` as `Bash` with `tool_input.command`, so the
existing Bash resource rules also cover Codex. See the
[Codex hook reference](https://learn.chatgpt.com/docs/hooks).

The optional [Computer Use hook for macOS](examples/computer-use/) checks
native app calls while allowing browser tabs to run in parallel.

Both clients use the same `~/.agent-lease` directory (or the same
`AGENT_LEASE_HOME` override). Do not give Codex a separate state directory:
it would no longer contend with Claude for the same resources.

Needs Python 3.9+ and Claude Code 2.1.214+ (`CLAUDE_PID`) or a Codex version
supporting `PreToolUse` hooks. Works on macOS and
Linux. Install it on every host whose resources need leases: an SSH session
runs Claude Code on the remote host and reads that host's `~/.claude`.
Cloud sessions on another host do not share this host's resources or leases.

## Configure

`~/.agent-lease/resources.json`:

```json
{
  "resources": {
    "duo-updater": {
      "description": "/Applications/DuoUpdater.app, its running process and its settings: deploy + verify",
      "ttl_minutes": 20,
      "present_if_exists": "/Applications/DuoUpdater.app",
      "match": [
        {"tool": "^Bash$", "input": "^(make\\s+install|\\S*scripts/install\\.sh)(\\s|$)"}
      ]
    }
  }
}
```

- `match`: a tool call uses the resource when `tool` matches the tool name and,
  if given, `input` matches. Regexes, Python syntax. For other tools than Bash,
  `input` is tried against the JSON of the tool input. For Bash, `input` is
  tried against each simple command that runs on this host, so anchor patterns
  with `^`. A Bash command is taken apart like this:
  - split on newlines, `;`, `&&`, `||`, `|`, `&` and parentheses, with quotes respected;
  - a `#` that starts a word outside quotes comments out the rest of its line,
    a `<<` in it included; a `#` inside a word (`a#b`, `\#`, `'#'`) is text;
  - the bodies of `` `…` `` and `$(…)` are commands of their own (also inside
    double quotes; not inside single quotes);
  - a heredoc body is commands when fed to a shell (`bash <<EOF`). Fed to
    anything else (`cat`, `python3 -`, `git commit -F -`, `ssh`) it is data,
    except that with an unquoted delimiter (`<<EOF`) the local shell still
    runs the `` `…` `` and `$(…)` in it, whatever quotes surround them; with a
    quoted delimiter (`<<'EOF'`, `<<"EOF"`) nothing in the body runs here.
    Only a `<<` outside quotes (`'…'`, `"…"`, `$'…'`) starts a heredoc;
  - in front of the real command, `VAR=value`, the keywords `if then else elif
    fi while until do done { } !` and the wrappers `time env command exec nohup
    builtin` are dropped, together with the wrappers' own options and those
    options' values (`env -C dir`, `env -u NAME`, `exec -a name`,
    `time -o file`, `--opt=value`, `--`); the value of `env -S`/`--split-string`
    is unpacked as the command itself;
  - a command starting with `ssh` is left out together with its arguments,
    because they run on another host. Two things in it still run here first
    and therefore count: a `$(…)` or `` `…` `` in double quotes in its
    arguments, and one in a heredoc fed to it with an unquoted delimiter (the
    heredoc rule above).

  So `^make\s+install(\s|$)` matches `cd x && make install`,
  `if ok; then make install; fi`, `time make install` and `echo "$(make install)"`,
  but not `git commit -m "… make install …"`, `cat <<EOF` text that mentions it,
  or `ssh mini 'make install'`.
- `present_if_exists`: the resource only exists on hosts where this path does.
  Elsewhere it is not shown, never blocks anything, and cannot be acquired.
- `ttl_minutes`: default lease length; `--minutes` overrides it per call.
  Minutes may be fractional (`--minutes 0.5`).

A `resources.json` that does not parse is an error: commands exit 1 and say so,
and the hook lets every call through and logs it to
`~/.agent-lease/hook-errors.log`. A missing file means no resources. Only
parsing is checked up front; see "Known limits" for what happens with a bad
regex.

Lease what is actually shared and for as long as it is shared: for an app that
is the deploy *and* the verification after it, not the compile before it.

## Use (what the agent does)

```bash
agent-lease acquire duo-updater --purpose 'verify #1312 tooltip'
# exit 0: ACQUIRED   exit 3: QUEUED -> then, as a background task:
agent-lease wait duo-updater --purpose 'verify #1312 tooltip'
agent-lease renew duo-updater --minutes 30
agent-lease release duo-updater
agent-lease status [resource...] [--json]
agent-lease <command> --help     # the same usage text as agent-lease --help
```

- `release` gives the lease back, or, for a session that is only queued,
  leaves the queue. Either way it exits 0; it exits 1 when there was nothing
  to give back.
- `renew --minutes N` makes the lease last until N minutes from now
  (`ttl_minutes` without `--minutes`). It never shortens a lease: if the lease
  already lasts longer, it prints `UNCHANGED` and keeps the later time.
- `acquire` requires `--purpose` (exit 2 without it), so that others can see
  why the lease is held. `wait` takes it too and should be given the same
  value; without it the lease it obtains shows no purpose.
- `status` lists every resource present on this host, or the named ones. A
  named resource that is not configured is an error (exit 2); one that is
  configured but not present on this host is listed as such in the text
  output, and left out of `--json` (see "Known limits").
- Exit codes: 0 ok, 3 queued, 2 usage error, 1 failure.
- `acquire`, `wait`, `release` and `renew` need to run inside a Claude Code
  session (`CLAUDE_CODE_SESSION_ID` and `CLAUDE_PID`) or Codex session
  (`CODEX_THREAD_ID`, with an owning `codex` process in the ancestry); elsewhere they
  exit 2 and say so. `status` works anywhere.

`--name` is the session's name as `ListAgents` shows it, so a blocked session
can `SendMessage` the holder. When it is left out, it is read from Claude Code's
own session file `~/.claude/sessions/$CLAUDE_PID.json`; that file is not a
documented interface, so this is only a fallback and an unreadable file just
leaves the name empty. Codex defaults to `Codex <thread-id-prefix>`; use
`--name` to give a more useful label. No Claude environment variables need to
be fabricated for Codex.

The block message and the session-start context explain the protocol.

A queued session that has neither a running `wait` nor called `acquire` for
120 s (`AGENT_LEASE_GRACE_SECONDS`) while the full request is runnable loses its turn:
it is removed from the queue, and has to `acquire` again, which puts it at the
end.
Waiters whose owning agent process is gone are dropped. `status` and the hooks
show the effective queue. The CLI removes expired groups together and prunes dead processes on the next
`acquire`, `release` or check of any running `wait` (about once a second by default).
On macOS, waiters also use kqueue to recheck immediately on release,
cancellation, or natural holder exit, including changes on other resources
that may free VM capacity. The regular timer remains a fallback for missed
events, older clients and platforms without kqueue.

Lease and queue ownership includes the client type, so identical IDs in
Claude Code and Codex remain independent. Claude Code uses its session ID
(`CLAUDE_CODE_SESSION_ID`). Codex uses `CODEX_THREAD_ID` for ownership and
resume notifications. Codex hooks use the subagent's `agent_id` or the
thread environment. Without either, they recover the thread UUID from the
standard rollout filename without reading the transcript. In a filename
ending in `-<thread UUID>_<suffix UUID>.jsonl`, only the first UUID identifies
the thread. When a Codex hook
has only a shared session ID, matched tool calls are denied and `SessionEnd`
leaves leases and queue entries untouched. Legacy Claude hooks without
client environment variables can use the session ID when a Claude ancestor
is identified. If the client cannot be identified, neither `session_id` nor
`agent_id` alone authorizes a tool call or releases a lease.

Each Codex subagent must acquire its own lease, even when its parent or a
sibling already holds one. Release a resource before delegating work that
needs it. Old `codex-sessions/` mappings are ignored.

Queue entries show the folder and branch of the latest `acquire` or `wait`.
A lease ends when its owning process exits. Codex desktop threads may share
a long-lived process, so `SessionEnd` releases only the ending thread's
leases and queue entries. Lease deadlines still apply if no end hook runs.
Old Claude lease and queue records remain valid.

## Guarantees and limits

- Advisory: it only governs tool calls that match a rule. Not taken apart, on
  purpose: `sudo …`, `nice …`, `xargs …`, `eval …`, `sh -c '…'`/`bash -c '…'`,
  and anything inside a script or Makefile the command runs. Nor does a
  configured pattern match more than it says: `^make\s+install` does not
  cover `bash scripts/install.sh`. Those, and a human in a terminal, are not
  stopped.
- What `ssh host '…'` runs on the other host is never matched: that host has
  its own leases (install agent-lease there), and a lease cannot be held
  across hosts.
- The hook fails open: any error (unparseable input, a broken
  `resources.json`, a bad regex) leaves the call alone and is logged to
  `~/.agent-lease/hook-errors.log`. Empty input is treated as no tool call,
  not as an error. A broken lease system must not break sessions.
- One host. State lives in `~/.agent-lease/state/`.

## Known limits

Found by testing and left as they are for now.

- **A comment that ends in `\` can hide the next line (lets a call through).**
  A backslash at the end of a line is joined with the next line before
  comments are looked at, so in `echo hi # note \` followed by a newline and
  `make install`, the second line is read as part of the comment, although
  bash ends a comment at the newline and runs it.
- **`$'…'` strings are not fully understood (blocks too much).** In bash's
  ANSI-C quoting a `\'` does not end the string. Finding heredocs knows this;
  the rest of the matching does not, so text after a `\'` in the same `$'…'`,
  such as a backtick, can be read as a command and the call blocked, although
  bash would run nothing. Plain `$'…'` strings without `\'` are fine.
- **Config errors other than parsing only show when used.** A bad regex is
  noticed when the hook tries it: the hook then fails open for that call (for
  every resource, not just the one with the bad regex) and logs it; `status`
  still exits 0 and shows the resource as usual.
- **`status --json` leaves out a resource that is not present on this host**,
  also when it is named (`status gone --json` prints `{}`), where the text
  output lists it as not present.
- **A command bash cannot parse** (unbalanced quotes) is matched as one piece
  of raw text, so it may be blocked or let through; bash would reject it and
  run nothing either way.

## Test

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT; see [LICENSE](LICENSE).
