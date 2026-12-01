"""`amsyos secret`: keys your scripts use, their values in this machine's `.env`, their
names in AMSYOS (spec v3 §20, the owner, 2026-12-01: AMSYOS keeps no customer's secret value).

AI clients read `.env` files and print tokens into logs and chats, and everything in their
context goes to the model's provider. So the agent never reads `.env` itself: the CLI reads
it and gives the values to a command, masked in its output. AMSYOS keeps the workspace's list
of names (what each is for, who declared it, uses, which machines have it), never a value:

- `amsyos secret set NAME [--about "..."]` declares the name (`secret.declare`) and says what
  to tell the person: put `NAME=<value>` into the project's `.env` on each machine that runs
  what needs it. With `--prompt`, a person at a terminal types the value here (`getpass`,
  only when stdin is a terminal, so an agent's shell cannot) and the CLI writes it into the
  `.env` (mode 600, git-ignored); it is sent nowhere.
- `amsyos secret ls`: the names, who declared each, uses, which machines have it, and
  whether this machine's `.env` does.
- `amsyos secret rm NAME`: a manager of the workspace or an admin; the value stays in each
  `.env` until the person deletes the line.
- `amsyos secret run --env NAME [--env NAME=VAR …] -- <command>`: the values read from the
  project's `.env` (or `--env-file`), added to the command's environment (as NAME, or as
  VAR), its stdout and stderr passed through a masker that replaces each value of 6
  characters or more with `[secret NAME]`, also across chunks; it ends with the command's
  exit code. The use is reported to AMSYOS (names only, `secret.report`); a name the
  workspace has not declared is refused, so the list stays the truth.
- `amsyos bg start --env NAME -- <command>` does the same for a watched task (bg.py).
- `amsyos secret import [.env]`: declares the file's names; the values stay in the file.
- `amsyos secret check [.env]` (`diff` too): the declared names present and missing in this
  machine's `.env`, reported to AMSYOS (names only).
- `amsyos secret env`: `.env.example` with the declared names.
- `amsyos secret bind NAME[=VAR] … [--rm]`: the project's secrets in `.amsyos/secrets`
  (names only): `secret run` and `bg start` without `--env` load them.

The limit, plainly: this protects against accidents (a printed log, a pasted output, an
environment dump), not against an agent that means to print a value (it could read the file,
encode it, or write it elsewhere). Standard library only at import (bg's supervisor loads
it); the HTTP client is loaded only to call.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import os
import re
import socket
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from amsyos_cli.common import CliError, Out, credentials, obj, seq, short

DECLARE, LIST, REMOVE, REPORT = "secret.declare", "secret.list", "secret.remove", "secret.report"
NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
VAR = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
MASK_MIN = 6  # shorter values are not masked: too many innocent words would be
MOST_NAMES = 20
CHUNK = 65536
JOIN_S = 5.0
LIMIT = (
    "This protects against accidents (a printed log, a pasted output, an environment dump), "
    "not against an agent that means to print a value. Never read the .env yourself. Values "
    "shorter than 6 characters are not masked."
)
RUN_USAGE = (
    "amsyos secret run [--env NAME [--env NAME=VAR ...]] -- <command...> (no --env: the "
    "project's bound secrets, amsyos secret bind NAME)"
)
ENV_FILE = ".env"
BOUND_FILE = Path(".amsyos") / "secrets"
MOST_IMPORT = 50
MOST_REPORTED = 100
_MACHINE_BAD = re.compile(r"[^A-Za-z0-9._-]+")
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


# ---------------------------------------------------------------- names
def name_of(given: str) -> str:
    if not NAME.match(given or ""):
        raise CliError(
            "INVALID_INPUT",
            "a secret's name is an environment variable's: A-Z first, then A-Z, 0-9 or _, 2 to "
            f"64 characters (e.g. STRIPE_KEY), not {short(given, 40)!r}",
        )
    return given


def env_specs(given: list[str]) -> list[tuple[str, str]]:
    """`--env NAME` and `--env NAME=VAR`: (the secret's name, the variable it is given as)."""
    pairs: list[tuple[str, str]] = []
    for item in given:
        name, _, var = item.partition("=")
        name_of(name)
        var = var or name
        if not VAR.match(var):
            raise CliError(
                "INVALID_INPUT",
                f"--env {short(item, 40)}: VAR is an environment variable's name (letters, "
                "digits and _, a letter or _ first)",
            )
        if any(v == var for _, v in pairs):
            raise CliError("INVALID_INPUT", f"--env gives {var} twice")
        pairs.append((name, var))
    if len({n for n, _ in pairs}) > MOST_NAMES:
        raise CliError("INVALID_INPUT", f"at most {MOST_NAMES} secrets a command")
    return pairs


# ---------------------------------------------------------------- the masker
class Masker:
    """Each value (of `MASK_MIN` characters or more) replaced with `[secret NAME]` in a
    stream of bytes, also when a value is split across chunks: the end of a chunk that could
    begin a value is held, unmasked, until the next one shows whether it does (a value that
    begins another, longer one included); the rest goes on at once."""

    def __init__(self, values: dict[str, str]) -> None:
        by: dict[bytes, bytes] = {}
        for name, value in values.items():
            raw = value.encode()
            if len(value) >= MASK_MIN and raw not in by:
                by[raw] = f"[secret {name}]".encode()
        self._by = by
        ordered = sorted(by, key=len, reverse=True)  # the longest first, where two overlap
        self._re = re.compile(b"|".join(re.escape(v) for v in ordered)) if ordered else None
        self._longest = max((len(v) for v in ordered), default=0)
        self._firsts = {v[0] for v in ordered}
        self._held = b""

    def _masked(self, raw: bytes) -> bytes:
        return self._re.sub(lambda m: self._by[m.group(0)], raw) if self._re else raw

    def _tail(self, buf: bytes) -> int:
        """Where the longest end of `buf` that could begin a longer value starts (len: none)."""
        for i in range(max(0, len(buf) - self._longest + 1), len(buf)):
            rest = buf[i:]
            if buf[i] in self._firsts and any(
                len(v) > len(rest) and v.startswith(rest) for v in self._by
            ):
                return i
        return len(buf)

    def feed(self, data: bytes) -> bytes:
        if self._re is None:
            return data
        buf = self._held + data
        cut = self._tail(buf)
        for m in self._re.finditer(buf):
            if m.start() >= cut:
                break
            if m.end() > cut:  # a whole value runs across the cut: held whole, masked later
                cut = m.start()
                break
        self._held = buf[cut:]
        return self._masked(buf[:cut])

    def end(self) -> bytes:
        """What is held at the end of the stream, masked."""
        rest, self._held = self._held, b""
        return self._masked(rest)


def pump(
    source: Any, write: Callable[[bytes], Any], masker: Masker, flush: Callable[[], Any]
) -> None:
    """A pipe through the masker into `write`, until its end. A destination that fails is
    no longer written to, and the pipe is still read (the command would block on it)."""
    broken = False

    def put(data: bytes) -> None:
        nonlocal broken
        if data and not broken:
            try:
                write(data)
                flush()
            except (OSError, ValueError):
                broken = True

    try:
        while True:
            chunk = source.read1(CHUNK)
            if not chunk:
                break
            put(masker.feed(chunk))
    except (OSError, ValueError):
        pass
    finally:
        put(masker.end())


def masked_pipe(
    source: Any, write: Callable[[bytes], Any], values: dict[str, str], flush: Callable[[], Any]
) -> threading.Thread:
    """A thread that pumps `source` through a masker of `values` (bg.py's supervisor too)."""
    thread = threading.Thread(target=pump, args=(source, write, Masker(values), flush), daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------- this machine's .env
def machine_name() -> str:
    """This machine's name as AMSYOS records it (its host name, 40 characters at most)."""
    name = _MACHINE_BAD.sub("-", socket.gethostname()).strip(".-_")[:40]
    return name if name and name[0].isalnum() else "machine"


def env_path(start: Path | None = None, given: str | None = None) -> Path:
    """The `.env` the values are read from (S1): `--env-file`, else `AMSYOS_ENV_FILE`, else
    the project's (the repository's root around `start`, else `start`)."""
    chosen = given or os.environ.get("AMSYOS_ENV_FILE")
    if chosen:
        return Path(chosen).expanduser().resolve()
    return project_root(start) / ENV_FILE


def local_values(path: Path) -> dict[str, str]:
    """The NAME=value lines of `path` with a value; nothing when there is no file."""
    if not path.is_file():
        return {}
    return {n: v for n, v in read_env(path) if NAME.match(n) and v}


async def report(
    present: list[str], missing: list[str], used: list[str], out: Out | None = None
) -> dict[str, Any]:
    """This machine's word to AMSYOS (`secret.report`): names only, never a value."""
    params: dict[str, Any] = {"machine": machine_name()}
    for key, names in (("present", present), ("missing", missing), ("used", used)):
        if names:
            params[key] = ",".join(names[:MOST_REPORTED])
    return await _ask(REPORT, params, out or Out(json=True))


async def fetch(names: list[str], env_file: Path | None = None) -> dict[str, str]:
    """The values of `names` from this machine's `.env` (`env_path()` unless given), their
    use reported to AMSYOS; refused when one is not declared in the workspace or not in the
    file. Never printed, never logged, never sent. TODO(review): credentials."""
    path = env_file or env_path()
    local = local_values(path)
    have = [n for n in names if n in local]
    lack = [n for n in names if n not in local]
    told = await report(have, lack, [] if lack else have)
    undeclared = [str(n) for n in seq(told.get("undeclared"))]
    if undeclared:
        raise CliError(
            "NOT_DECLARED",
            f"not declared in the workspace: {', '.join(undeclared)}. Declare each first: "
            "amsyos secret set NAME --about '...' (the value stays in your .env)",
        )
    if lack:
        raise CliError(
            "SECRET_MISSING",
            f"{', '.join(lack)} not in {path}: ask your person to add a line NAME=<value> there "
            "(or amsyos secret set NAME --prompt at their terminal); never paste it in the chat",
            {"missing": lack, "file": str(path)},
        )
    return {n: local[n] for n in names}


# ---------------------------------------------------------------- running a command
def run_masked(argv: list[str], env: dict[str, str], values: dict[str, str]) -> int:
    """The command with `env` added, its stdout and stderr masked; its exit code."""
    try:
        proc = subprocess.Popen(  # noqa: S603 - the agent's own command, on its own machine
            argv, env={**os.environ, **env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
    except OSError as exc:
        sys.stderr.write(f"amsyos secret run: could not start {argv[0]}: {exc.strerror or exc}\n")
        return 127
    threads = [
        masked_pipe(proc.stdout, sys.stdout.buffer.write, values, sys.stdout.buffer.flush),
        masked_pipe(proc.stderr, sys.stderr.buffer.write, values, sys.stderr.buffer.flush),
    ]
    interrupted = 0
    while True:
        try:
            code = proc.wait()
            break
        except KeyboardInterrupt:  # the command got the same Ctrl-C; a second one kills it
            interrupted += 1
            if interrupted > 1:
                with contextlib.suppress(OSError):
                    proc.kill()
    for thread in threads:
        thread.join(JOIN_S)
    return code if code >= 0 else 128 - code


# ---------------------------------------------------------------- .env files and the project
def read_env(path: Path) -> list[tuple[str, str]]:
    """The NAME=value lines of a `.env`: `export ` allowed, `#` lines skipped, quotes taken
    off (in "...", \\n, \\" and \\\\ read), an unquoted value ends before ` #`."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise CliError("INVALID_INPUT", f"cannot read {path}: {exc.strerror or exc}") from None
    pairs: list[tuple[str, str]] = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        found = _ENV_LINE.match(line)
        if found is None:
            continue
        name, raw = found.group(1), found.group(2).strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            value = raw[1:-1]
            if raw[0] == '"':
                value = value.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")
        else:
            value = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
        pairs.append((name, value))
    return pairs


def project_root(start: Path | None = None) -> Path:
    """The repository around `start` (here by default): git's top, or a bound project's
    folder; else `start` itself."""
    from amsyos_cli import repo  # noqa: PLC0415 - git, only when a command needs it

    where = (start or Path.cwd()).resolve()
    found = repo.find(str(where))
    return found.root if found is not None else where


def bound() -> tuple[Path, list[str]]:
    """The project's bound secrets (`.amsyos/secrets`): NAME or NAME=VAR, one a line."""
    path = project_root() / BOUND_FILE
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return path, []
    return path, [x.strip() for x in lines if x.strip() and not x.lstrip().startswith("#")]


def specs_or_bound(given: list[str]) -> list[tuple[str, str]]:
    """`--env` as given; none given: the project's bound secrets (`amsyos secret bind`)."""
    if given:
        return env_specs(given)
    _, items = bound()
    return env_specs(items) if items else []


def _write_bound(path: Path, items: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "# The secrets `amsyos secret run` and `amsyos bg start` load here without --env: names\n"
        "# only, never a value (amsyos secret bind NAME[=VAR] / --rm).\n"
        + "".join(f"{x}\n" for x in items),
        encoding="utf-8",
    )


async def _declared(out: Out) -> list[str]:
    told = await _ask(LIST, {}, out)
    return [str(obj(r).get("name")) for r in seq(told.get("secrets"))]


def write_value(path: Path, name: str, value: str) -> None:
    """`NAME=value` into the `.env` at `path`: the line replaced, or added; mode 600."""
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else []
    kept = [ln for ln in lines if (m := _ENV_LINE.match(ln)) is None or m.group(1) != name]
    kept.append(f"{name}={_quoted(value)}")
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w", encoding="utf-8") as file:
        file.write("".join(f"{ln}\n" for ln in kept))
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def keep_out_of_git(path: Path) -> str | None:
    """`.env` added to the repository's .gitignore when git would track it; what was done."""
    from amsyos_cli import repo  # noqa: PLC0415 - git, only when a command needs it

    found = repo.find(str(path.parent))
    if found is None:
        return None
    ignored = subprocess.run(  # noqa: S603 - git, on the person's own repository
        ["git", "-C", str(found.root), "check-ignore", "-q", str(path)],  # noqa: S607
        capture_output=True, check=False,
    )  # fmt: skip
    if ignored.returncode == 0:
        return None
    gitignore = found.root / ".gitignore"
    rel = path.relative_to(found.root).as_posix() if path.is_relative_to(found.root) else path.name
    with gitignore.open("a", encoding="utf-8") as file:
        file.write(f"\n# secrets' values (amsyos secret): never in git\n/{rel}\n")
    return f"added /{rel} to {gitignore}"


async def cmd_import(args: argparse.Namespace, out: Out) -> int:
    """The file's names declared in the workspace; the values stay in the file."""
    path = Path(args.file)
    pairs = read_env(path)
    if args.only:
        wanted = set(args.only)
        pairs = [(n, v) for n, v in pairs if n in wanted]
    names = list(dict.fromkeys(n for n, v in pairs if NAME.match(n) and v))
    skipped = sorted({n for n, v in pairs if not (NAME.match(n) and v)})
    if not names:
        raise CliError(
            "INVALID_INPUT",
            f"no NAME=value in {path} to declare (a name: A-Z first, then A-Z, 0-9 or _)",
        )
    if len(names) > MOST_IMPORT:
        raise CliError("INVALID_INPUT", f"at most {MOST_IMPORT} names an import: use --only")
    declared: list[str] = []
    failed: list[str] = []
    for name in names:
        try:
            await _ask(DECLARE, {"name": name, "about": f"from {path.name}"}, out)
        except CliError as exc:
            failed.append(f"{name} ({exc.code})")
            continue
        declared.append(name)
    if args.bind and declared:
        path_bound, items = bound()
        kept = [x for x in items if x.partition("=")[0] not in declared] + declared
        _write_bound(path_bound, kept[:MOST_NAMES])
    lines = [f"declared {len(declared)} of {len(names)} from {path}: {', '.join(declared) or '-'}"]
    lines.append("  the values stay in the file; AMSYOS keeps the names only")
    if path.resolve() != env_path().resolve():
        lines.append(f"  secret run reads {env_path()}: move them there, or --env-file {path}")
    if failed:
        lines.append(f"  not declared: {', '.join(failed)}")
    if skipped:
        lines.append(f"  skipped (not a secret's name, or empty): {', '.join(skipped)}")
    if declared:
        lines.append(
            "  use: amsyos secret run -- <command>"
            + (
                "  (bound here)"
                if args.bind
                else f"  (bind them: amsyos secret bind {declared[0]} ...)"
            )
        )
    out.emit({"declared": declared, "failed": failed, "skipped": skipped}, *lines)
    return 1 if failed else 0


async def cmd_env(args: argparse.Namespace, out: Out) -> int:
    if args.plaintext:
        raise CliError(
            "INVALID_INPUT",
            "AMSYOS keeps no values to write out (spec v3 §20): they are in your .env already",
        )
    if args.env:
        names = list(dict.fromkeys(n for n, _ in env_specs(list(args.env))))
    else:
        _, items = bound()
        names = [x.partition("=")[0] for x in items] or await _declared(out)
    if not names:
        raise CliError("INVALID_INPUT", "no secrets yet: amsyos secret set NAME, or secret import")
    target = Path(args.out or ".env.example")
    if target.exists() and not args.force:
        raise CliError("EXISTS", f"{target} exists: --force to write over it")
    target.write_text(
        "# This workspace's secrets, names only (amsyos secret env). Copy to .env and fill in\n"
        "# the values there; AMSYOS never keeps them. amsyos secret run -- <command> uses them.\n"
        + "".join(f"{n}=\n" for n in names),
        encoding="utf-8",
    )
    out.emit({"file": str(target), "names": names}, f"wrote {target}: {len(names)} names")
    return 0


def _quoted(value: str) -> str:
    """A value as a .env reads it back: in "...", with \\, " and new lines escaped."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


async def cmd_bind(args: argparse.Namespace, out: Out) -> int:
    path, items = bound()
    given = [str(x) for x in seq(args.names)]
    env_specs(given)  # each NAME or NAME=VAR, checked
    if given:
        drop = {x.partition("=")[0] for x in given}
        kept = [x for x in items if x.partition("=")[0] not in drop]
        if not args.rm:
            kept += given
        if len(kept) > MOST_NAMES:
            raise CliError("INVALID_INPUT", f"at most {MOST_NAMES} secrets bound to a project")
        _write_bound(path, kept)
        items = kept
    shown = ", ".join(items) if items else "nothing (amsyos secret bind NAME [NAME=VAR ...])"
    out.emit({"bound": items, "file": str(path)}, f"bound here ({path}): {shown}")
    return 0


async def cmd_check(args: argparse.Namespace, out: Out) -> int:
    """The declared names present and missing in this machine's `.env`, reported."""
    path = Path(args.file).resolve() if args.file else env_path(given=args.env_file)
    local = local_values(path)
    declared = await _declared(out)
    present = [n for n in declared if n in local]
    missing = [n for n in declared if n not in local]
    if declared:
        await report(present, missing, [], out)
    others = sorted(set(local) - set(declared))
    answer = {
        "file": str(path), "machine": machine_name(), "present": present, "missing": missing,
        "not_declared": others,
    }  # fmt: skip
    lines = [
        f"{path} on {machine_name()} against the workspace's secrets (names only):",
        f"  present: {', '.join(present) or '-'}",
        f"  missing: {', '.join(missing) or '-'}"
        + ("  (the person adds NAME=<value> there)" if missing else ""),
    ]
    if others:
        lines.append(
            f"  in the file, not declared: {', '.join(others)}  (amsyos secret import to declare)"
        )
    out.emit(answer, *lines)
    return 0


# ---------------------------------------------------------------- running a command
async def cmd_secret(args: argparse.Namespace, out: Out) -> int:
    verb = args.secret_cmd
    command = {
        "set": cmd_set, "ls": cmd_ls, "rm": cmd_rm, "import": cmd_import, "env": cmd_env,
        "bind": cmd_bind, "check": cmd_check, "diff": cmd_check,
    }  # fmt: skip
    return await command.get(verb, cmd_run)(args, out)


async def _ask(service: str, params: dict[str, Any], out: Out) -> dict[str, Any]:
    from amsyos_cli.api import Api  # noqa: PLC0415 - loaded only to call

    async with Api(credentials(), out) as api:
        return await api.instant(service, params)


def _terminal() -> bool:
    """A person at a console: on Windows the NUL device says it is a terminal too (an
    agent's shell with stdin from /dev/null), so there the console itself must answer."""
    try:
        if not sys.stdin.isatty():
            return False
    except (AttributeError, ValueError):
        return False
    if sys.platform != "win32":
        return True
    try:
        import ctypes  # noqa: PLC0415 - Windows only
        import msvcrt  # noqa: PLC0415 - Windows only

        handle = msvcrt.get_osfhandle(sys.stdin.fileno())  # pyright: ignore[reportAttributeAccessIssue,reportUnknownVariableType,reportUnknownMemberType]
        mode = ctypes.c_uint32()
        kernel32 = ctypes.windll.kernel32  # pyright: ignore[reportAttributeAccessIssue,reportUnknownVariableType,reportUnknownMemberType]
        return bool(kernel32.GetConsoleMode(handle, ctypes.byref(mode)))  # pyright: ignore[reportUnknownMemberType,reportUnknownArgumentType]
    except (OSError, ValueError, AttributeError):
        return False


async def cmd_set(args: argparse.Namespace, out: Out) -> int:
    name = name_of(args.name)
    params: dict[str, Any] = {"name": name}
    if args.about:
        params["about"] = " ".join(str(args.about).split())
    path = env_path(given=args.env_file)
    if args.prompt and not _terminal():
        raise CliError(
            "NO_TERMINAL",
            "--prompt asks a person at a terminal, and stdin is not one (an agent's shell "
            f"cannot type a secret): the person adds {name}=<value> to {path} themselves",
        )
    told = await _ask(DECLARE, params, out)
    workspace = str(told.get("workspace") or "the workspace")
    if args.prompt:
        value = getpass.getpass(f"Value of {name} (not shown; written to {path} only): ").strip()
        if not value:
            raise CliError("INVALID_INPUT", f"nothing typed: {name} is declared, no value written")
        write_value(path, name, value)
        ignored = keep_out_of_git(path)
        out.emit(
            {"secret": name, "workspace": workspace, "file": str(path), "written": True},
            f"{name} declared in {workspace}; its value written to {path} (mode 600), sent "
            "nowhere." + (f" {ignored}." if ignored else ""),
            f"  use: amsyos secret run --env {name} -- <command>",
        )
        return 0
    out.emit(
        {k: told.get(k) for k in ("secret", "workspace", "new", "tell")} | {"file": str(path)},
        f"{name} declared in {workspace}. Tell your person: {told.get('tell') or ''}",
        f"  here: {path} (on each machine that runs it; never read it yourself)",
        f"then: amsyos secret run --env {name} -- <command>  (amsyos secret check: is it there?)",
    )
    return 0


def _when(value: Any) -> str:
    return str(value or "?").replace("T", " ").removesuffix("Z")[:16]


async def cmd_ls(args: argparse.Namespace, out: Out) -> int:
    told = await _ask(LIST, {}, out)
    rows = [obj(r) for r in seq(told.get("secrets"))]
    path = env_path(given=args.env_file)
    local = local_values(path)
    lines: list[str] = []
    for r in rows:
        name = str(r.get("name"))
        state = f"declared by {r.get('declared_by')} {_when(r.get('declared_at'))}"
        here = "here: yes" if name in local else "here: no"
        on = [str(m) for m in seq(r.get("present_on"))]
        off = [str(m) for m in seq(r.get("missing_on"))]
        machines = (f"; on {', '.join(on)}" if on else "") + (
            f"; not on {', '.join(off)}" if off else ""
        )
        used = f"used {r.get('uses') or 0}x"
        if r.get("used_at"):
            used += f", last by {r.get('used_by')} {_when(r.get('used_at'))}"
        about = f"  ({short(r.get('about'), 60)})" if r.get("about") else ""
        lines.append(f"{name}  {state}; {here}{machines}; {used}{about}")
    workspace = told.get("workspace") or "this workspace"
    told["here"] = {
        "file": str(path),
        "present": sorted(n for n in local if any(obj(r).get("name") == n for r in rows)),
    }
    out.emit(told, *(lines or [f"no secrets in {workspace}: amsyos secret set NAME"]))
    return 0


async def cmd_rm(args: argparse.Namespace, out: Out) -> int:
    name = name_of(args.name)
    told = await _ask(REMOVE, {"name": name}, out)
    out.emit(told, f"removed {name}; its value stays in each .env until the person deletes it")
    return 0


async def cmd_run(args: argparse.Namespace, _out: Out) -> int:
    argv = [str(a) for a in seq(args.argv)]
    if argv[:1] == ["--"]:
        argv = argv[1:]
    pairs = specs_or_bound(list(args.env or []))
    if not argv or not pairs:
        raise CliError("INVALID_INPUT", RUN_USAGE)
    names = list(dict.fromkeys(n for n, _ in pairs))
    values = await fetch(names, env_path(given=args.env_file))
    env = {var: values[name] for name, var in pairs}
    return run_masked(argv, env, values)


def add_parsers(add: Any, common: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    """`amsyos secret …` (main.py's `add`)."""
    p = add(
        "secret", cmd_secret,
        "secrets: values in this machine's .env, names in AMSYOS: set, ls, rm, run, check",
        "keys your scripts use: their values live only in the project's .env on each machine "
        "(AMSYOS keeps none), their names in the workspace. secret set declares a name and says "
        "what to tell your person (never ask for a value in the chat, never read the .env "
        "yourself); secret run gives the values to a command's environment and masks them in "
        "its output. " + LIMIT,
        epilog="examples:\n  amsyos secret set STRIPE_KEY --about 'Stripe test key'\n"
        "  amsyos secret ls\n  amsyos secret run --env STRIPE_KEY -- python charge.py\n"
        "  amsyos secret run --env PROD_DB=DATABASE_URL -- ./migrate.sh\n"
        "  amsyos bg start --env STRIPE_KEY -- python nightly.py\n  amsyos secret rm STRIPE_KEY\n"
        "  amsyos secret set STRIPE_KEY --prompt   (a person, at their terminal: writes .env)\n"
        "  amsyos secret import .env --bind        (declares the file's names)\n"
        "  amsyos secret run -- npm start          (the bound secrets)\n"
        "  amsyos secret env                       (.env.example: names only)\n"
        "  amsyos secret check                     (which declared names this .env has)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )  # fmt: skip
    verbs = p.add_subparsers(
        dest="secret_cmd", metavar="set|ls|rm|run|import|env|bind|check", required=True
    )

    def env_file(parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--env-file", metavar="PATH",
            help="the .env to read (default: AMSYOS_ENV_FILE, else the project's .env)",
        )  # fmt: skip

    ps = verbs.add_parser(
        "set", parents=[common], help="declare a name; its value goes in your .env",
        description="declares the name in the workspace (AMSYOS keeps the name, never the "
        "value) and prints what to tell your person: put NAME=<value> into the project's .env "
        "on each machine that runs it. --prompt: a person at this terminal types the value and "
        "the CLI writes it into the .env (mode 600, git-ignored)",
    )  # fmt: skip
    ps.add_argument("name", metavar="NAME", help="e.g. STRIPE_KEY: A-Z, 0-9 and _")
    ps.add_argument("--about", help="what it is for (200 characters)")
    ps.add_argument(
        "--prompt", action="store_true",
        help="a person at this terminal types the value (not shown), written to the .env; "
        "refused without a terminal",
    )  # fmt: skip
    env_file(ps)
    pl = verbs.add_parser(
        "ls", parents=[common], help="names, who declared each, uses, where; never a value"
    )
    env_file(pl)
    pr = verbs.add_parser(
        "rm", parents=[common], help="remove a name (a manager of the workspace or an admin)"
    )
    pr.add_argument("name", metavar="NAME")
    pn = verbs.add_parser(
        "run", parents=[common], help="run a command with secrets in its environment, masked",
        description=f"{RUN_USAGE}. The values are read from this machine's .env, added to the "
        "command's environment (as NAME, or as VAR), and each is replaced with [secret NAME] "
        "in its output; the use is reported to AMSYOS (names only). It ends with the "
        f"command's exit code. {LIMIT}",
    )  # fmt: skip
    pn.add_argument(
        "--env", action="append", metavar="NAME[=VAR]",
        help="a secret, given as NAME or as VAR; repeat for more (none: the project's bound)",
    )  # fmt: skip
    env_file(pn)
    pn.add_argument(  # not `command`: the top parser names the subcommand so (main.py)
        "argv", metavar="command", nargs=argparse.REMAINDER, help="-- then the command"
    )
    pi = verbs.add_parser(
        "import", parents=[common], help="declare a .env's names (the values stay in it)",
        description="each NAME of the file's NAME=value lines declared in the workspace; the "
        "values stay in the file, sent nowhere",
    )  # fmt: skip
    pi.add_argument("file", nargs="?", default=ENV_FILE, help="default .env")
    pi.add_argument("--only", action="append", metavar="NAME", help="only these; repeat")
    pi.add_argument("--bind", action="store_true", help="bind what was declared to this project")
    pe = verbs.add_parser(
        "env", parents=[common], help=".env.example: the declared names",
        description="the bound secrets' names (else every declared one) into .env.example",
    )  # fmt: skip
    pe.add_argument("--env", action="append", metavar="NAME", help="these names; repeat")
    pe.add_argument("--plaintext", action="store_true", help=argparse.SUPPRESS)
    pe.add_argument("--out", metavar="PATH", help="default .env.example")
    pe.add_argument("--force", action="store_true", help="write over the file")
    pb = verbs.add_parser(
        "bind", parents=[common], help="the project's secrets: secret run and bg start load them",
        description="NAME or NAME=VAR into .amsyos/secrets at the project's root (names only): "
        "secret run and bg start without --env load them. No name: what is bound",
    )  # fmt: skip
    pb.add_argument("names", nargs="*", metavar="NAME[=VAR]")
    pb.add_argument("--rm", action="store_true", help="unbind these")
    found: dict[str, argparse.ArgumentParser] = {}
    for verb in ("check", "diff"):
        pc = verbs.add_parser(
            verb, parents=[common],
            help="which declared names this machine's .env has (names only)"
            if verb == "check" else argparse.SUPPRESS,
            description="the workspace's declared names present and missing in the .env, "
            "reported to AMSYOS (names only, never a value)",
        )  # fmt: skip
        pc.add_argument("file", nargs="?", help="default: the project's .env")
        env_file(pc)
        found[f"secret {verb}"] = pc
    return {"secret": p, "secret set": ps, "secret ls": pl, "secret rm": pr,
            "secret run": pn, "secret import": pi, "secret env": pe, "secret bind": pb,
            **found}  # fmt: skip
