"""What a coding agent is told of AMSYOS without asking (the owner, 2026-12-01: "CLI tự ghi
brief toàn cục ngay sau lần đăng nhập đầu và mỗi phiên mới của client AI nếu gọi đến nó, nó tự
động cấy vào một lời nhắc trong memory của phiên").

- After a login (`amsyos login`, `amsyos setup`): AMSYOS's brief where the agent's host reads
  it in every project, as `amsyos init --global` writes it (amsyos_cli/adapters.py
  `write_global`: Claude Code's personal skill, Codex's `AGENTS.md`, Antigravity's
  `GEMINI.md`; Cursor has no such place), when it is not there yet or differs from this CLI's:
  one line says where. Only after a login, never on another command, so that no machine gets
  it merely for running `amsyos`.
- At the first `amsyos` command of each run of a coding agent (`instance_of()`: Claude Code's
  session, Codex's, Cursor's, else the agent's process): a short reminder (adapters/
  session.md, five lines) on stderr before the command's output, and under `session` in
  `--json`. It lands in the session's context with the command's output, whatever the host.
  Said once a run; the runs told are kept in `<config>/sessions-told.json` (their hashes
  only, at most 300, a week).

A person's terminal (no coding agent found) gets neither. `AMSYOS_NO_PRIMER=1` turns both off.
The hooks (`amsyos sync --quiet`, `around --hook`, …) answer before this (entry.py) and never
say it. Standard library and the CLI's light modules only.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any

from amsyos_cli import adapters
from amsyos_cli.common import CliError, config_dir
from amsyos_cli.instance import host_of, instance_of

OFF = "AMSYOS_NO_PRIMER"
TOLD_FILE = "sessions-told.json"
SESSION = "session.md"  # adapters/session.md
KEPT_S = 7 * 24 * 3600
KEPT_MOST = 300
QUIET = frozenset({"version", "logout", "self-update", "install", "help"})


def off() -> bool:
    return os.environ.get(OFF, "").strip().lower() in {"1", "true", "yes", "on"}


def host() -> str | None:
    """The host as `init` names it (claude, codex, cursor, antigravity); None in a terminal."""
    return adapters.HOST_NAMES.get(host_of()[0])


# ---------------------------------------------------------------- after a login
def _current(name: str, gateway: str) -> bool:
    """Whether the brief `write_global` would write for `name` is there as it is now."""
    render = adapters.Render(gateway)
    root = adapters.global_homes()[name]
    if name == "claude":
        path, expected = (
            root / "skills" / "amsyos" / "SKILL.md",
            render.text("claude/skills/amsyos/SKILL.md"),
        )
        try:
            return path.read_text(encoding="utf-8") == expected
        except OSError:
            return False
    rel = "AGENTS.md" if name == "codex" else "GEMINI.md"
    template = "codex/AGENTS.section.md" if name == "codex" else "antigravity/GEMINI.section.md"
    try:
        return render.text(template).strip() in (root / rel).read_text(encoding="utf-8")
    except OSError:
        return False


def after_login(gateway: str) -> tuple[list[str], list[str]]:
    """AMSYOS's brief for every project of this host, written when missing or changed:
    (the files written, the lines to say). Nothing in a terminal, for Cursor, or when off;
    a brief that cannot be written is said, never an error of the login."""
    name = host()
    if off() or name is None or name == "cursor":
        return [], []
    try:
        if _current(name, gateway):
            return [], []
        done = adapters.write_global(name, gateway)
    except (OSError, ValueError, CliError) as exc:
        return [], [
            f"AMSYOS's brief for every project not written ({type(exc).__name__}): "
            "amsyos init --global"
        ]
    files = list(done.files)
    if not files:
        return [], []
    return files, [
        f"AMSYOS's brief written where {host_of()[0]} reads it in every project: "
        f"{', '.join(files)} ({OFF}=1 turns this off)"
    ]


# ---------------------------------------------------------------- each run's first call
def _told() -> tuple[Path, dict[str, float]]:
    path = config_dir() / TOLD_FILE
    try:
        raw: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    now = time.time()
    kept = {
        str(k): float(v)
        for k, v in (raw.items() if isinstance(raw, dict) else [])
        if isinstance(v, int | float) and now - v < KEPT_S
    }
    return path, kept


def first_call(command: str | None, cwd: Path | None = None) -> list[str] | None:
    """The reminder for this run of a coding agent, the first time it calls `amsyos`; None
    after that, in a terminal, for a quiet command, or when off. Never fails a command."""
    if off() or not command or command in QUIET or host() is None:
        return None
    run = instance_of()
    if run is None:
        return None
    try:
        path, told = _told()
        if run in told:
            return None
        told[run] = time.time()
        kept = dict(sorted(told.items(), key=lambda kv: kv[1])[-KEPT_MOST:])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(kept), encoding="utf-8")
        tmp.replace(path)
        lines = [
            ln
            for ln in (adapters.templates() / SESSION).read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
    except (OSError, CliError):
        return None
    from amsyos_cli import brief  # noqa: PLC0415 - light, the hooks' path loads it too

    with contextlib.suppress(OSError):
        if brief.root_of((cwd or Path.cwd()).resolve()) is None:
            lines.append(
                "- This folder is no AMSYOS project yet: `amsyos init` tells your client here"
            )
    return lines


__all__ = ["OFF", "after_login", "first_call", "host", "off"]
