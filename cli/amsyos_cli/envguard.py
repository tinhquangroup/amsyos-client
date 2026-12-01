"""PreToolUse in Claude Code (spec v3 §20, S2, the owner, 2026-12-01): the agent never reads or
writes a `.env` itself. Its values are the person's secrets, AMSYOS keeps none, and whatever
an agent reads goes to its model's provider; `amsyos secret run` gives them to a command and
masks them instead.

The plugin's hook (adapters/claude/hooks/hooks.json) calls this only when the tool's input
names `.env`; it answers the host's own deny, with what to do, for:
- Read, Edit, Write, MultiEdit, NotebookEdit of a `.env` or `.env.<something>` file;
- Grep in one;
- a Bash or PowerShell command that names one in a part that is not an `amsyos` command
  (`amsyos secret run …`, `amsyos secret check .env` read it themselves and print no value).
`.env.example`, `.env.sample`, `.env.template` and `.env.dist` are names only: allowed.
Anything else, or an input it cannot read: nothing (the host decides as it would).

The limit, plainly: it stops an accident, not an agent that means to read the file another
way (a script that opens it, another name). The standard library only.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any, cast

SAFE = frozenset({".env.example", ".env.sample", ".env.template", ".env.dist"})
FILE_TOOLS = frozenset({"Read", "Edit", "Write", "MultiEdit", "NotebookEdit"})
SHELLS = frozenset({"Bash", "PowerShell"})
_NAMED = re.compile(r"(?<![\w.-])\.env(?:\.[A-Za-z0-9_-]+)?(?![\w.-])")
_PARTS = re.compile(r"&&|\|\||[;|&\n]")
_AMSYOS = re.compile(r"^\s*(?:[\w./\\:-]*[\\/])?amsyos(?:\.cmd|\.exe)?(?:\s|$)")
REASON = (
    "AMSYOS: never read or write a .env yourself; its values are your person's secrets, and "
    "what you read goes to your model's provider. Run what needs them with `amsyos secret run "
    "--env NAME -- <command>` (values given and masked); `amsyos secret check` says which are "
    "there; `amsyos secret set NAME` says what to ask your person to add."
)


def is_env(path: object) -> bool:
    """A path whose file is a `.env` or `.env.<something>` other than a template of names."""
    name = re.split(r"[\\/]", str(path or ""))[-1]
    return bool(_NAMED.fullmatch(name)) and name not in SAFE


def names_env(command: str) -> bool:
    """A command that names a `.env` in a part that is not an `amsyos` command."""
    for part in _PARTS.split(command):
        if _AMSYOS.match(part):
            continue
        if any(m.group(0) not in SAFE for m in _NAMED.finditer(part)):
            return True
    return False


def denied(tool: str, given: dict[str, Any]) -> bool:
    if tool in FILE_TOOLS:
        return is_env(given.get("file_path") or given.get("notebook_path"))
    if tool == "Grep":
        return is_env(given.get("path")) or is_env(given.get("glob"))
    if tool in SHELLS:
        return names_env(str(given.get("command") or ""))
    return False


def pre_tool_use() -> int:
    try:
        event: Any = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return 0
    fields = cast("dict[str, Any]", event) if isinstance(event, dict) else {}
    given: Any = fields.get("tool_input")
    if not isinstance(given, dict) or not denied(str(fields.get("tool_name") or ""), given):
        return 0
    decision = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": REASON,
        }
    }
    sys.stdout.write(json.dumps(decision) + "\n")
    return 0


__all__ = ["REASON", "denied", "is_env", "names_env", "pre_tool_use"]
