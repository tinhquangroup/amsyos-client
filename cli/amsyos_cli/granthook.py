"""PreToolUse (Bash, PowerShell) in Claude Code: an `amsyos grant ask` is put to the person as
the host's own Allow/Deny, with `--approve-here` added, so that Allow approves it at once in
their name (the owner, 2026-11-30: "the approve button right in the session"). A command that
approves another way (`grant.approve_here`) gets the same prompt. Every other command:
nothing. The standard library only; the plugin's hook calls it only for commands that name
`grant ask` or `approve` (adapters/claude/hooks/hooks.json).

TODO(review): OAuth — the host's prompt is the only check here; whoever holds the session's
token can call grant.approve_here without it (`AMSYOS_HOST_APPROVALS=false` on the Gateway
switches it off).
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any, cast

_ASK = re.compile(r"\bamsyos(?:\.cmd|\.exe)?\s+grant\s+ask\b")
_WHAT = re.compile(r"--(may|services|budget)[ =]+[\"']?([^\s\"']+)")


def pre_tool_use() -> int:
    try:
        event: Any = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    fields = cast("dict[str, Any]", event) if isinstance(event, dict) else {}
    given: Any = fields.get("tool_input")
    if not isinstance(given, dict):
        return 0
    tool_input = cast("dict[str, Any]", given)
    command = str(tool_input.get("command") or "")
    asks = _ASK.search(command)
    approves = "approve_here" in command or "approve-here" in command
    if asks is None and not approves:
        return 0
    if asks is not None and "--approve-here" not in command:
        command = command[: asks.end()] + " --approve-here" + command[asks.end() :]
    what = ", ".join(f"{k} {v}" for k, v in _WHAT.findall(command)) or "more than it has"
    reason = (
        f"AMSYOS: this agent asks for {what}, in your name. Allow approves it now; Deny refuses it."
    )
    sys.stdout.write(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "ask",
                    "permissionDecisionReason": reason,
                    "updatedInput": {**tool_input, "command": command},
                }
            }
        )
    )
    return 0
