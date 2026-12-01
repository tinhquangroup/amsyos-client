"""AMSYOS through its six MCP tools, and nothing else (spec v3 §3.2, principle 1).

MCP 2026-07-28 over Streamable HTTP, stateless: one `tools/call` POST a call, with the
session's bearer token, the protocol's headers and `_meta` as the MCP Python SDK's client
(`mcp==2.3.0`) sends them, and no handshake, no `tools/list`: the CLI talks to AMSYOS only,
and importing the SDK cost every command about 1.5 s (bench T4). Each tool answers one JSON
text block; an answer with `error` raises a `CliError` with the kernel's code and hint.
An answer's `around` (what others in the workspace did) is taken out of it and said after the
command's own output (amsyos_cli/around.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from typing import Any

import httpx

from amsyos_cli import __version__, around, repo
from amsyos_cli import update as updates
from amsyos_cli.common import CliError, Credentials, Out, short
from amsyos_cli.instance import instance_of

# The SDK logs what it falls back from; the reader wants answers, not that.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.ERROR)

PROTOCOL = "2026-07-28"
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
WAIT_MAX_S = 50  # `wait_s` of run and status: at most 50 s (the owner, 2026-11-17)
# A call refused with RATE_LIMITED (nothing was started) that may ask again this soon is
# asked again, a few times and about a minute in all (a customer, 2026-11-25: every
# service.define of a deploy refused "Ask again in 4 s", the image built, nothing defined).
RATE_WAIT_MOST_S = 15
RATE_WAIT_ALL_S = 60
RATE_TRIES = 4
_ASK_AGAIN = re.compile(r"Ask again in (\d+(?:\.\d+)?) s")
# A restart of AMSYOS (its Gateway away some 10-20 s; a customer, 2026-11-26: a script's
# amsyos.status got an MCP error and the script stopped) is waited out: a call that cannot
# run twice is asked again while AMSYOS cannot be reached, answers 502/503/504 or ends the
# call's MCP session, for about a minute in all. `run` only with its idempotency key.
AWAY_WAIT_ALL_S = 60
AWAY_PAUSE_MOST_S = 15
AWAY_STATUSES = frozenset({502, 503, 504})
ONCE_ONLY = frozenset(
    {"amsyos.discover", "amsyos.describe", "amsyos.status", "amsyos.result", "amsyos.cancel"}
)
_SESSION_ENDED = re.compile(r"session (terminated|not found)|shutting down", re.IGNORECASE)
_AWAY_ERRORS = (
    httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError,
    httpx.TimeoutException,
)  # fmt: skip


class _NotAnsweredError(CliError):
    """AMSYOS did not answer this call (restarting, or the network): it may be asked again."""

    def __init__(self, code: str, hint: str, reason: str) -> None:
        super().__init__(code, hint)
        self.reason = reason


class _AwayError(Exception):
    """A sign that AMSYOS is away, raised and caught inside `Api._call`."""


def held_up(status: dict[str, Any]) -> bool:
    """A rented node's hold (`node.rent`'s job) whose node is up: it runs until the node is
    given back, so a client stops waiting for it here, not at its end."""
    space: Any = status.get("space")
    if status.get("state") != "running" or not isinstance(space, dict):
        return False
    job: Any = space.get("job")  # pyright: ignore[reportUnknownMemberType]
    up: Any = space.get("state")  # pyright: ignore[reportUnknownMemberType]
    return up == "open" and bool(job) and job == status.get("job_id", job)


def done(status: dict[str, Any]) -> bool:
    """A job a client stops waiting for: it has ended, or it waits for a person or an agent
    to act (as the kernel's `_somebody_acts`: an order that runs to its end by itself is
    still work being done), or it holds a rented node that is up (`held_up`)."""
    state = status.get("state")
    if state in TERMINAL or held_up(status):
        return True
    if state != "waiting":
        return False
    waiting: Any = status.get("waiting_on")
    entries = [e for e in waiting if isinstance(e, dict)] if isinstance(waiting, list) else []  # pyright: ignore[reportUnknownVariableType]
    return any("order" not in e or "assignee" in e for e in entries)  # pyright: ignore[reportUnknownVariableType]


# When a waiter stops: `done` by default; `amsyos wait` goes on through a person's decision.
Stop = Callable[[dict[str, Any]], Awaitable[bool]]


async def until_done(status: dict[str, Any]) -> bool:
    return done(status)


class Api:
    """One connection for one command: `async with Api(creds) as api: await api.call(...)`."""

    def __init__(self, creds: Credentials, out: Out | None = None) -> None:
        self.creds = creds
        self.out = out or Out()
        self._stack: AsyncExitStack | None = None
        self._client: httpx.AsyncClient | None = None
        self._ids = 0
        self._status: int | None = None  # the last HTTP status a request was answered
        # Spec v3 §8.1: where the call comes from, read from git once a command; None
        # outside a repository. False once the Gateway said it takes no `source` yet.
        self._source: dict[str, Any] | bool | None = True
        self.missing: set[str] = set()  # services this Gateway does not have yet
        self._told_away = False  # "waiting for AMSYOS to come back" was said

    async def __aenter__(self) -> Api:
        stack = AsyncExitStack()
        await stack.__aenter__()
        try:
            http = httpx.AsyncClient(
                headers={
                    "Authorization": f"Bearer {self.creds.token}",
                    "User-Agent": f"amsyos-cli/{__version__}",
                    # Presence only: which run of a coding agent calls (login.instance_of).
                    **({"X-Amsyos-Instance": inst} if (inst := instance_of()) else {}),
                },
                # A call may hold for `wait_s` (50 s) before it answers.
                timeout=httpx.Timeout(30.0, read=WAIT_MAX_S + 40.0),
                event_hooks={"response": [self._seen]},
            )
            client = await stack.enter_async_context(http)
        except BaseException as exc:
            with contextlib.suppress(Exception):
                await stack.__aexit__(None, None, None)
            raise self._unreachable(exc) from None
        self._stack, self._client = stack, client
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._stack is not None:
            # Closing a finished connection: nothing in it is worth telling.
            with contextlib.suppress(Exception):
                await self._stack.__aexit__(None, None, None)
        self._stack = self._client = None

    async def _seen(self, response: httpx.Response) -> None:
        self._status = response.status_code
        updates.learn(response.headers)  # a newer amsyos, told in the answer (spec v3 §3.2.1)

    def _away(self, exc: BaseException) -> _NotAnsweredError:
        """AMSYOS did not answer: unreachable, its proxy's 502/503/504, or the call's MCP
        session ended with it in flight; `call` may ask again."""
        reason = short(str(exc) if isinstance(exc, _AwayError) else _first_cause(exc), 160)
        return _NotAnsweredError(
            "UNREACHABLE",
            f"cannot reach AMSYOS at {self.creds.gateway} ({reason}); it may be restarting: "
            "try again in a minute, else check the network or AMSYOS_GATEWAY",
            reason,
        )

    def _unreachable(self, exc: BaseException) -> CliError:
        if isinstance(exc, CliError):
            return exc
        if isinstance(exc, KeyboardInterrupt):
            raise exc
        if self._status in {401, 403}:
            how = (
                "AMSYOS_TOKEN is refused: set a valid one, or unset it and amsyos login"
                if self.creds.from_env
                else "the token is refused (the session was ended or revoked); only the person "
                f"can start a new one: a setup file from {self.creds.gateway}/start (up to 30 "
                "days), then amsyos setup <file>; or amsyos login. Tell the person; do not retry"
            )
            return CliError("NOT_LOGGED_IN", how)
        reason = _first_cause(exc)
        return CliError(
            "UNREACHABLE",
            f"cannot reach AMSYOS at {self.creds.gateway} ({short(reason, 160)}); "
            "check the network or AMSYOS_GATEWAY, then try again",
        )

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """One of the six tools; the answer's JSON, or a `CliError` with its code and hint.
        A refusal for the rate with a short wait is waited out and asked again (bounded), and
        so is AMSYOS away, for a call that cannot run twice (`AWAY_WAIT_ALL_S`)."""
        waited = 0.0
        tries = 0
        away_s = 0.0
        away_tries = 0
        keyed = tool == "amsyos.run" and bool(arguments.get("idempotency_key"))
        once = tool in ONCE_ONLY or keyed
        while True:
            try:
                return await self._call(tool, arguments)
            except _NotAnsweredError as exc:
                if not once or away_s >= AWAY_WAIT_ALL_S:
                    raise
                pause = min(AWAY_PAUSE_MOST_S, 2.0**away_tries, AWAY_WAIT_ALL_S - away_s)
                away_tries += 1
                if not self._told_away:
                    self._told_away = True
                    self.out.note(
                        f"AMSYOS does not answer ({exc.reason}): it may be restarting; "
                        f"waiting up to {AWAY_WAIT_ALL_S} s for it to come back"
                    )
                await asyncio.sleep(pause)
                away_s += pause
                continue
            except CliError as exc:
                wait = _rate_wait(exc)
                tries += 1
                if (
                    wait is None
                    or wait > RATE_WAIT_MOST_S
                    or tries > RATE_TRIES
                    or waited + wait > RATE_WAIT_ALL_S
                ):
                    raise
            what = arguments.get("service_id") or tool
            self.out.note(f"{what}: RATE_LIMITED by AMSYOS: asking again in {wait:g} s")
            await asyncio.sleep(wait + 0.5)  # the Gateway rounds its wait to whole seconds
            waited += wait

    async def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._client is None:
            raise RuntimeError("Api is used outside `async with`")
        self._ids += 1
        meta = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOL,
            "io.modelcontextprotocol/clientInfo": {"name": "amsyos-cli", "version": __version__},
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        body = {
            "jsonrpc": "2.0", "id": self._ids, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments, "_meta": meta},
        }  # fmt: skip
        headers = {
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": "tools/call", "Mcp-Name": tool,
        }  # fmt: skip
        try:
            response = await self._client.post(self.creds.mcp_url, json=body, headers=headers)
            if response.status_code in {401, 403}:
                raise RuntimeError(f"HTTP {response.status_code}")
            if response.status_code in AWAY_STATUSES:
                raise _AwayError(f"HTTP {response.status_code}")
            message = _message(response, self._ids)
        except CliError:
            raise
        except (_AwayError, *_AWAY_ERRORS) as exc:
            raise self._away(exc) from None
        except Exception as exc:
            raise self._unreachable(exc) from None
        if "error" in message:
            said: Any = message["error"]
            data: Any = said.get("data") if isinstance(said, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(data, dict) and data.get("error") == "RATE_LIMITED":  # pyright: ignore[reportUnknownMemberType]
                # The Gateway's limit on requests (HTTP 429), said as a JSON-RPC error.
                after: Any = data.get("retry_after_s")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
                hint = str(data.get("hint") or "")  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
                raise CliError("RATE_LIMITED", hint, {"retry_after_s": after})
            what = short(str(said.get("message") if isinstance(said, dict) else said), 300)  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            if _SESSION_ENDED.search(what):
                # The Gateway stopped with the call in flight (a restart).
                raise self._away(_AwayError(what))
            raise CliError("PROTOCOL", f"AMSYOS refused the call ({what}); amsyos is up to date?")
        result: Any = message.get("result") or {}
        blocks: Any = result.get("content") if isinstance(result, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        text = "".join(
            str(b.get("text", ""))  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]
            for b in (blocks if isinstance(blocks, list) else [])  # pyright: ignore[reportUnknownVariableType]
            if isinstance(b, dict) and b.get("type") == "text"  # pyright: ignore[reportUnknownMemberType]
        )
        try:
            answer: Any = json.loads(text) if text else {}
        except ValueError:
            raise CliError("BAD_ANSWER", f"AMSYOS answered {tool} with no JSON") from None
        if not isinstance(answer, dict):
            raise CliError("BAD_ANSWER", f"AMSYOS answered {tool} with no JSON object")
        told: dict[str, Any] = answer  # pyright: ignore[reportUnknownVariableType]
        around.take(self.out, told)  # said after the command's own output, or in --json
        if "error" in told:
            extra = {k: v for k, v in told.items() if k not in {"error", "hint"}}
            raise CliError(str(told["error"]), str(told.get("hint") or ""), extra)
        return told

    # ------------------------------------------------------------ the six tools
    async def discover(self, query: str, **more: Any) -> dict[str, Any]:
        return await self.call("amsyos.discover", {"query": query, **more})

    async def describe(self, service_id: str) -> dict[str, Any]:
        return await self.call("amsyos.describe", {"service_id": service_id})

    def source(self) -> dict[str, Any] | None:
        """`source: {project, branch, commit, dirty}` of this command (spec v3 §8.1)."""
        if self._source is True:
            self._source = repo.source(self.creds.gateway)
        return self._source if isinstance(self._source, dict) else None

    async def run(
        self,
        service_id: str,
        params: dict[str, Any] | None = None,
        *,
        key: str | None = None,
        wait_s: int = 0,
        workspace: str | None = None,
        limit_s: int | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"service_id": service_id, "params": params or {}}
        if limit_s:
            args["max_runtime_s"] = limit_s
        if key:
            args["idempotency_key"] = key
        if wait_s:
            args["wait_s"] = min(wait_s, WAIT_MAX_S)
        if workspace:
            args["workspace"] = workspace
        source = self.source()
        if source:
            args["source"] = source
        try:
            return await self.call("amsyos.run", args)
        except CliError as exc:
            if "source" not in args or not refused_field(exc, "source"):
                raise
        # A Gateway before stage B takes no `source`: the call goes without it (C5).
        self._source = False
        self.out.debug("this Gateway takes no `source` on amsyos.run yet: sent without it")
        del args["source"]
        return await self.call("amsyos.run", args)

    async def maybe(
        self, service_id: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """`instant`, or None when this Gateway does not have the service yet (a stage-B
        service on an older Gateway) or the session's grant leaves it out: the caller
        falls back and says so with --verbose."""
        if service_id in self.missing:
            return None
        try:
            return await self.instant(service_id, params)
        except CliError as exc:
            if exc.code not in {"SERVICE_NOT_FOUND", "FORBIDDEN"}:
                raise
            why = "has no" if exc.code == "SERVICE_NOT_FOUND" else "refuses this session"
            self.out.debug(f"this Gateway {why} {service_id} ({short(exc.hint, 160)})")
        self.missing.add(service_id)
        return None

    async def status(self, job_id: str, wait_s: int = 0) -> dict[str, Any]:
        args: dict[str, Any] = {"job_id": job_id}
        if wait_s:
            args["wait_s"] = min(wait_s, WAIT_MAX_S)
        return await self.call("amsyos.status", args)

    async def result(self, job_id: str) -> dict[str, Any]:
        return await self.call("amsyos.result", {"job_id": job_id})

    async def cancel(self, job_id: str) -> dict[str, Any]:
        return await self.call("amsyos.cancel", {"job_id": job_id})

    async def instant(
        self, service_id: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """A service the kernel answers at once (workspace.list, asset.upload, service.check,
        session.show…): its `data` with its `outputs` beside them."""
        answer = await self.run(service_id, params)
        data: dict[str, Any] = dict(answer.get("data") or {})
        if answer.get("outputs"):
            data.setdefault("outputs", answer["outputs"])
        if "status" in answer or (not data and answer.get("job_id")):
            data.setdefault("job_id", answer.get("job_id"))
        return data


def _message(response: httpx.Response, wanted: int) -> dict[str, Any]:
    """The JSON-RPC answer to request `wanted`: the body (application/json), or the `data:`
    of the event that carries it (text/event-stream)."""
    if response.status_code >= 400 and not response.content:
        raise RuntimeError(f"HTTP {response.status_code}")
    kind = response.headers.get("content-type", "")
    if "text/event-stream" in kind:
        for event in response.text.split("\n\n"):
            data = "\n".join(
                line[5:].lstrip() for line in event.splitlines() if line.startswith("data:")
            )
            if not data:
                continue
            with contextlib.suppress(ValueError):
                said: Any = json.loads(data)
                if isinstance(said, dict) and said.get("id") == wanted:  # pyright: ignore[reportUnknownMemberType]
                    return said  # pyright: ignore[reportUnknownVariableType]
        raise _AwayError("no answer in the event stream")  # the stream ended: a restart
    try:
        told: Any = response.json()
    except ValueError:
        raise RuntimeError(f"HTTP {response.status_code}, not JSON") from None
    if not isinstance(told, dict):
        raise RuntimeError("an answer that is not a JSON object")
    return told  # pyright: ignore[reportUnknownVariableType]


def _rate_wait(exc: CliError) -> float | None:
    """The seconds a refusal for the rate asks to wait (`retry_after_s`, else its hint's
    "Ask again in N s"); None for any other error."""
    if exc.code != "RATE_LIMITED":
        return None
    after = exc.extra.get("retry_after_s")
    if isinstance(after, int | float) and not isinstance(after, bool) and after >= 0:
        return float(after)
    found = _ASK_AGAIN.search(exc.hint)
    return float(found[1]) if found else None


def refused_field(exc: CliError, field: str) -> bool:
    """The Gateway does not take this field at all (yet): `source: Extra inputs are not
    permitted`, or a service's `unknown params [source]`. A problem inside a field it takes
    (`need: constraints.what: unknown`) is no such refusal: it is said as it came (v3 T5:
    `discover --need` called a need's own problems "no typed need on this Gateway")."""
    if exc.code not in {"INVALID_INPUT", "INVALID_PARAMS"}:
        return False
    name = re.escape(field)
    if re.search(rf"(?<![\w.]){name}: Extra inputs are not permitted", exc.hint):
        return True
    for listed in re.findall(r"unknown params? \[([^\]]*)\]", exc.hint):
        if field in {part.strip() for part in listed.split(",")}:
            return True
    return False


def _first_cause(exc: BaseException) -> str:
    """The innermost reason of an error the SDK wrapped (task groups wrap theirs)."""
    inner = exc
    for _ in range(10):
        wrapped: Any = getattr(inner, "exceptions", None)
        first: object = wrapped[0] if isinstance(wrapped, tuple | list) and wrapped else None  # pyright: ignore[reportUnknownVariableType]
        deeper = first if isinstance(first, BaseException) else inner.__cause__
        if deeper is None:
            break
        inner = deeper
    return f"{type(inner).__name__}: {inner}" if str(inner) else type(inner).__name__


# One invocation of the command line: a call it sends again after a lost answer keeps its key
# and runs once; the same command typed again later is a new call (v3 T2: `node.show` run
# twice answered the first, stale job).
_INVOCATION = time.time_ns()


def idempotency_key(service: str, params: Any, creds: Credentials, *, fresh: bool = False) -> str:
    """`amsyos.run`'s key from the command, its params, the session and this invocation
    (spec v3 §5, point 5): a call repeated after a lost answer runs once. `fresh` makes a new
    job on purpose."""
    holder = creds.session or "t:" + hashlib.sha256(creds.token.encode()).hexdigest()[:16]
    material = json.dumps(
        [service, params, holder, time.time_ns() if fresh else _INVOCATION],
        sort_keys=True, default=str,
    )  # fmt: skip
    return "cli:" + hashlib.sha256(material.encode()).hexdigest()[:40]
