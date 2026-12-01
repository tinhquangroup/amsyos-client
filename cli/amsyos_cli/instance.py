"""Which coding agent runs this command, and which run of it: standard library only, so the
prompt hook (`amsyos around --hook`) loads it in a few milliseconds."""

from __future__ import annotations

import hashlib
import os
import platform
from pathlib import Path

from amsyos_cli import __version__

# What Codex itself sets for the commands it runs (its sandbox: `CODEX_SANDBOX=seatbelt` on
# macOS, `CODEX_SANDBOX_NETWORK_DISABLED` without network), and its session's ids where a
# version sets them. Never a variable a person sets for Codex in their own shell
# (`CODEX_HOME`, its config folder: taken for Codex before 0.5.45, the owner, 2026-12-01).
CODEX_MARKERS = (
    "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED", "CODEX_SESSION_ID", "CODEX_THREAD_ID",
)  # fmt: skip


def host_of() -> tuple[str, str]:
    """The coding agent that runs this command, as its environment says, else (Codex run
    with no sandbox sets nothing) as a process above this one is named (shown to the
    person on the device page; never used to decide anything, spec v3 §4.1)."""
    env = os.environ
    if env.get("CLAUDECODE") or env.get("CLAUDE_CODE_ENTRYPOINT"):
        return "claude-code", env.get("CLAUDE_CODE_VERSION", "")
    if any(env.get(k) for k in CODEX_MARKERS) or _under("codex"):
        return "codex", env.get("CODEX_VERSION", "")
    if env.get("CURSOR_TRACE_ID") or env.get("CURSOR_AGENT"):
        return "cursor", ""
    if env.get("ANTIGRAVITY_AGENT") or env.get("ANTIGRAVITY"):
        return "antigravity", ""
    return "terminal", f"amsyos-cli {__version__} on {platform.system().lower()}"


# Shells and launchers between a coding agent and this command: skipped when looking for
# the agent's own process.
_LAUNCHERS = frozenset(
    {"sh", "bash", "zsh", "dash", "fish", "ksh", "env", "uv", "uvx", "python", "python3",
     "amsyos", "timeout", "nice", "sudo", "su", "script", "tmux", "screen"}
)  # fmt: skip


def _ancestors(most: int = 8) -> list[tuple[int, str, str]]:
    """The processes above this one, nearest first: (pid, name, start). Linux's /proc;
    macOS's `ps` once; elsewhere none."""
    if Path("/proc/self/stat").exists():
        found: list[tuple[int, str, str]] = []
        pid = os.getppid()
        for _ in range(most):
            try:
                stat = Path(f"/proc/{pid}/stat").read_text()
            except OSError:
                break
            name = stat[stat.index("(") + 1 : stat.rindex(")")]
            rest = stat[stat.rindex(")") + 2 :].split()
            found.append((pid, name, rest[19]))  # starttime: a reused pid is another process
            pid = int(rest[1])
            if pid <= 1:
                break
        return found
    if platform.system() != "Darwin":
        return []
    import subprocess  # noqa: PLC0415 - macOS only, once

    try:
        listed = subprocess.run(
            ["/bin/ps", "-A", "-o", "pid=,ppid=,lstart=,comm="],
            capture_output=True, text=True, timeout=2, check=False,
        ).stdout  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return []
    table: dict[int, tuple[int, str, str]] = {}
    for line in listed.splitlines():
        parts = line.split(None, 7)  # pid, ppid, 5 words of lstart, the command
        if len(parts) == 8 and parts[0].isdigit() and parts[1].isdigit():
            table[int(parts[0])] = (int(parts[1]), Path(parts[7]).name, " ".join(parts[2:7]))
    found = []
    pid = os.getppid()
    for _ in range(most):
        if pid not in table:
            break
        parent, name, start = table[pid]
        found.append((pid, name, start))
        if parent <= 1:
            break
        pid = parent
    return found


def _under(agent: str) -> bool:
    """A process above this one is `agent` itself: its name, `.exe` aside, or `agent-…` (the
    native program an npm package of it starts, e.g. codex-x86_64-unknown-linux-musl)."""
    for _, name, _ in _ancestors():
        base = Path(name).name.lower().removesuffix(".exe")
        if base == agent or base.startswith(agent + "-"):
            return True
    return False


def _agent_process() -> str | None:
    """The first process above this one that is not a shell or a launcher, as "pid:start"
    (Linux's /proc, macOS's ps; elsewhere None)."""
    for pid, name, start in _ancestors():
        if Path(name).name.lower() not in _LAUNCHERS:
            return f"{pid}:{start}"
    return None


def instance_of() -> str | None:
    """Which run of a coding agent this command belongs to, for presence only (the owner,
    2026-11-25: who else works in the workspace). Several runs on one login, such as two
    Claude Code sessions and a Codex on one machine, are told apart by it. It is a short
    hash of the host's own session id (Claude Code's), else of the agent's process. It never
    decides anything."""
    env = os.environ
    host, _ = host_of()
    raw = (
        env.get("CLAUDE_CODE_SESSION_ID")
        or env.get("CODEX_SESSION_ID")
        or env.get("CODEX_THREAD_ID")
        or env.get("CURSOR_TRACE_ID")
        or _agent_process()
    )
    if not raw:
        return None
    digest = hashlib.sha256(f"{host}:{raw}".encode()).hexdigest()[:12]
    return f"{host[:2]}-{digest}"
