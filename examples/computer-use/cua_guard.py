"""Check native Computer Use screen leases and the MRTR recovery window."""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

ERROR = "input_required did not complete within 10 MRTR rounds"
FAILURE = "tool call error: tool call failed for `cua_repl/js`\n\nCaused by:\n    " + ERROR
RESET = "js kernel reset"
LIMIT = 8 * 1024 * 1024


def needs_reset(tail, now):
    if ERROR.encode() not in tail:
        return False
    calls = {}
    blocked = False
    for line in tail.split(b"\n"):
        if b'"function_call' not in line[:256]:
            continue
        if not any(s in line for s in (b'mcp__cua_repl', ERROR.encode(), RESET.encode())):
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict) or row.get("type") != "response_item":
            continue
        p = row.get("payload")
        if not isinstance(p, dict) or not isinstance(p.get("call_id"), str):
            continue
        key = p["call_id"]
        if p.get("type") == "function_call" and p.get("namespace") == "mcp__cua_repl":
            calls[key] = p.get("name")
        elif p.get("type") == "function_call_output" and key in calls:
            result = p.get("output")
            if not isinstance(result, list):
                continue
            texts = [part.get("text") for part in result
                     if isinstance(part, dict) and part.get("type") == "input_text"]
            if calls[key] == "js_reset" and RESET in texts:
                blocked = False
            elif calls[key] == "js" and FAILURE in texts:
                try:
                    stamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
                    blocked = 0 <= now - stamp.timestamp() < 300
                except (KeyError, ValueError, AttributeError):
                    continue
    return blocked


# A resumed rollout may append a second UUID. Only the first identifies the thread.
UUID_PATTERN = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
ROLLOUT = re.compile(
    r"rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-"
    rf"({UUID_PATTERN})(?:_{UUID_PATTERN})?\.jsonl"
)


# Native app handles persist across calls in the Computer Use REPL. Keep tab
# bindings independent, including methods such as getScreenshot shared by both.
def binding_history(tail):
    # Current Codex records a completed MCP item with the source and status.
    # Use the matching ID to ignore its text replica, regardless of row order.
    if b"getApp" not in tail:
        return []
    records, completed, pending = [], set(), {}
    for line in tail.split(b"\n"):
        header = line[:512]
        is_call = b'"function_call"' in header and b'mcp__cua_repl' in line
        is_event = b'"item_completed"' in header and b'"McpToolCall"' in line and b'"cua_repl"' in line
        if not (is_event or is_call or (pending and b'"function_call_output"' in header)):
            continue
        try:
            row = json.loads(line)
            item = row["payload"]
            if row.get("type") == "event_msg" and item.get("type") == "item_completed":
                event = item["item"]
                if event.get("type") != "McpToolCall" or event.get("server") != "cua_repl":
                    continue
                key = event["id"]
                if not isinstance(key, str) or key in completed:
                    continue
                completed.add(key)
                pending.pop(key, None)
                status = event.get("status")
                ok = status == "completed" and not (event.get("result") or {}).get("isError")
                if event.get("tool") == "js_reset" and ok:
                    records.append((None, None, True))
                elif event.get("tool") == "js" and status in ("completed", "failed"):
                    source = event["arguments"]["code"]
                    if isinstance(source, str):
                        records.append((None, source, ok))
                continue
            if row.get("type") != "response_item":
                continue
            key = item["call_id"]
            if not isinstance(key, str) or key in completed:
                continue
            if item["type"] == "function_call" and item.get("namespace") == "mcp__cua_repl":
                if item.get("name") == "js_reset":
                    pending[key] = None
                elif item.get("name") == "js":
                    pending[key] = json.loads(item["arguments"])["code"]
            elif item["type"] == "function_call_output" and key in pending:
                # Compatibility for older transcripts without structured outcomes.
                source = pending.pop(key)
                texts = [part["text"] for part in item.get("output", [])
                         if isinstance(part, dict) and part.get("type") == "input_text"]
                if source is None:
                    if RESET in texts:
                        records.append((key, None, True))
                elif isinstance(source, str) and any(t.startswith("Wall time:") for t in texts):
                    failed = any(t == "js execution failed" or t.startswith((
                        "js execution failed:", "js execution error:", "js execution timed out;",
                        "tool call error: tool call failed for `cua_repl/js`")) for t in texts)
                    records.append((key, source, not failed))
        except (ValueError, RecursionError, KeyError, TypeError, AttributeError):
            continue
    history = []
    for fallback_key, source, success in records:
        if fallback_key in completed:
            continue
        if source is None:
            history.clear()
        elif any(method in source for method in ("getApp", "getTab", "createBrowserTab", "getBrowser")):
            history.append((source, success))
    return history


def native_call(code, tail):
    # Parse standard direct calls and named bindings, not dynamic aliases.
    parser = os.path.join(os.path.dirname(__file__), "cua_screen", "classify.cjs")
    try:
        result = subprocess.run(["/opt/homebrew/bin/node", parser],
                                input=json.dumps(dict(code=code, history=binding_history(tail))),
                                text=True, capture_output=True, check=True, timeout=0.8,
                                env={"PATH": "/usr/bin:/bin"})
        return result.stdout != "other"
    except (OSError, subprocess.SubprocessError):
        return True


def screen_holder():
    result = subprocess.run([os.path.expanduser("~/.local/bin/agent-lease"), "status", "screen", "--json"],
                            capture_output=True, timeout=1.2, check=True)
    return json.loads(result.stdout)["screen"]["holder"]


def holds_screen(event):
    # Never authorize a child from the parent session_id.
    match = ROLLOUT.fullmatch(os.path.basename(event.get("transcript_path") or ""))
    thread = event.get("agent_id") or (match.group(1) if match else os.environ.get("CODEX_THREAD_ID"))
    if not thread:
        return False
    try:
        holder = screen_holder()
        return bool(holder and holder.get("agent") == "codex" and holder.get("session_id") == thread)
    except (OSError, ValueError, KeyError, AttributeError, TypeError, subprocess.SubprocessError):
        return False


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": reason
    }}, ensure_ascii=False))


def main(event):
    if event.get("tool_name") != "mcp__cua_repl__js":
        return
    tail = b""
    path = event.get("transcript_path")
    if path:
        try:
            with open(path, "rb") as stream:
                stream.seek(max(0, stream.seek(0, os.SEEK_END) - LIMIT))
                tail = stream.read(LIMIT)
        except OSError:
            pass
    if needs_reset(tail, time.time()):
        deny("Computer Use 上次交互达到 MRTR 上限。请先调用 mcp__cua_repl__js_reset，"
             "再重新连接目标并只读核对当前状态。之前的操作可能已生效，勿直接重复提交。")
        return
    code = (event.get("tool_input") or {}).get("code") or ""
    if native_call(code, tail) and not holds_screen(event):
        deny("原生 Computer Use 需要当前线程持有 screen。先运行 agent-lease acquire screen --purpose '<用途>'，"
             "若排队则用 agent-lease wait screen 等待。完成后立即 agent-lease release screen。"
             "如已获授权使用子 Agent，可让它只做界面操作并立即结束该轮，以停止持续采集。")


if __name__ == "__main__":
    main(json.load(sys.stdin))
