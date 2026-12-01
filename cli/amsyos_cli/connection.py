"""`amsyos connection`: an organisation's MCP servers, called from the machine whose `.env`
holds the key (spec v3 §20, the owner, 2026-12-01: credentials live on the organisation's
own node and on the machine its AI client runs on; AMSYOS keeps none).

- `amsyos connection add NAME URL --secret KEY_NAME [--workspaces a,b]` (an admin):
  `connection.add` keeps the server's address and the key's *name*; the name is declared in
  the workspace too (`secret.declare`), so `amsyos secret check` sees it.
- `amsyos connection ls`: the organisation's connections, and whether this machine's `.env`
  holds each one's key.
- `amsyos connection sync NAME` (an admin): reads the server's tools here, with the key from
  the `.env` (`Authorization: Bearer`), and sends their names, descriptions and arguments
  (`connection.tools`, in parts that fit): each becomes a service `<org>.ext.<name>.<tool>`.
- `amsyos connection rm NAME` (an admin).
- `amsyos run <org>.ext.<name>.<tool> k=v …`: AMSYOS refuses to run it itself (it has no
  key) and says `runs: local`; main.py then calls `run_tool`, which calls the tool here and
  prints its answer; a file it returns (an image, an embedded file) is saved under `--out`.

The key is read from the `.env` (amsyos_cli/secret.py), sent only to the server's own
address, never printed and never to AMSYOS; each use is reported (the name only). MCP over
Streamable HTTP with the handshake (`initialize`, a session id when the server gives one);
the older HTTP+SSE transport is not spoken.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import mimetypes
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from amsyos_cli.common import CliError, Out, credentials, obj, seq, short
from amsyos_cli.secret import env_path, fetch, name_of

ADD, LIST, TOOLS, REMOVE = (
    "connection.add",
    "connection.list",
    "connection.tools",
    "connection.remove",
)
DECLARE = "secret.declare"
PROTOCOL = "2025-06-18"  # asked for; the server's answer is what is spoken
PART_CHARS = 11_000  # `connection.tools`'s `tools` is at most 12,000 characters
KEEP_CHARS = 12_000
TIMEOUT_S = 120.0
LIST_PAGES = 20
TOOL_ID = re.compile(r"^(t_[a-z0-9_]+)\.ext\.([a-z][a-z0-9_]{0,31})\.([a-z][a-z0-9_]*)$")


def tool_of(service: str) -> tuple[str, str] | None:
    """(connection, tool) of a service id that is a tool of a connection, else None."""
    found = TOOL_ID.match(service or "")
    return (found[2], found[3]) if found else None


async def _ask(service: str, params: dict[str, Any], out: Out) -> dict[str, Any]:
    from amsyos_cli.api import Api  # noqa: PLC0415 - loaded only to call

    async with Api(credentials(), out) as api:
        return await api.instant(service, params)


async def connection_of(name: str, out: Out) -> dict[str, Any]:
    """The connection named, as `connection.list` shows it (its url and its key's name)."""
    told = await _ask(LIST, {}, out)
    for entry in (obj(c) for c in seq(told.get("connections"))):
        if entry.get("name") == name:
            if not entry.get("secret"):
                raise CliError(
                    "NO_SECRET_NAME",
                    f"the connection '{name}' names no key yet: an admin runs amsyos connection "
                    f"add {name} {entry.get('url') or 'URL'} --secret KEY_NAME",
                )
            return entry
    raise CliError(
        "INVALID_INPUT",
        f"no connection '{short(name, 40)}' open to this workspace: amsyos connection ls",
    )


# ---------------------------------------------------------------- the server, over MCP
class Server:
    """One MCP server over Streamable HTTP, with the key from this machine's `.env`.
    TODO(review): credentials — the key goes to `url` alone, in one header."""

    def __init__(self, url: str, key: str, secret: str) -> None:
        self.url = url
        self.host = urlsplit(url).hostname or url
        self._key = key
        self._secret = secret
        self._session: str | None = None
        self._version: str | None = None
        self._id = 0
        self._http: Any = None

    async def __aenter__(self) -> Server:
        import httpx  # noqa: PLC0415 - loaded only to call

        from amsyos_cli import __version__  # noqa: PLC0415

        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(TIMEOUT_S, connect=15.0),
            headers={"User-Agent": f"amsyos-cli/{__version__}"},
            follow_redirects=False,
        )
        info = {"name": "amsyos-cli", "version": __version__}
        told = await self._post(
            "initialize", {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": info}
        )
        self._version = str(told.get("protocolVersion") or PROTOCOL)
        await self._post("notifications/initialized", None, notify=True)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._http is None:
            return
        if self._session:
            with contextlib.suppress(Exception):
                await self._http.delete(self.url, headers=self._headers())
        await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {self._key}",
        }
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        if self._version:
            headers["MCP-Protocol-Version"] = self._version
        return headers

    async def _post(
        self, method: str, params: dict[str, Any] | None, *, notify: bool = False
    ) -> dict[str, Any]:
        import httpx  # noqa: PLC0415 - loaded only to call

        body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notify:
            self._id += 1
            body["id"] = self._id
        try:
            response = await self._http.post(self.url, json=body, headers=self._headers())
        except httpx.HTTPError as exc:
            raise CliError(
                "UNREACHABLE", f"cannot reach {self.host} ({type(exc).__name__}) from this machine"
            ) from None
        if response.status_code in {401, 403}:
            raise CliError(
                "REFUSED_BY_SERVER",
                f"{self.host} refused the key {self._secret} (HTTP {response.status_code}): "
                "your person checks its value in the .env",
            )
        if notify:
            return {}
        if response.status_code >= 400:
            raise CliError(
                "SERVER_ERROR", f"{self.host} answered {method} with HTTP {response.status_code}"
            )
        if sid := response.headers.get("mcp-session-id"):
            self._session = sid
        said = _message(response, self._id, self.host)
        if isinstance(said.get("error"), dict):
            raise CliError(
                "SERVER_ERROR", f"{self.host}: {short(obj(said['error']).get('message'), 300)}"
            )
        return obj(said.get("result"))

    async def tools(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(LIST_PAGES):
            told = await self._post("tools/list", {"cursor": cursor} if cursor else {})
            found += [obj(t) for t in seq(told.get("tools")) if isinstance(t, dict)]
            cursor = told.get("nextCursor") if isinstance(told.get("nextCursor"), str) else None
            if not cursor:
                break
        return found

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._post("tools/call", {"name": tool, "arguments": arguments})


def _message(response: Any, wanted: int, host: str) -> dict[str, Any]:
    """The JSON-RPC answer to request `wanted`: the body, or the event that carries it."""
    kind = response.headers.get("content-type", "")
    if "text/event-stream" in kind:
        for event in response.text.split("\n\n"):
            data = "\n".join(
                line[5:].lstrip() for line in event.splitlines() if line.startswith("data:")
            )
            with contextlib.suppress(ValueError):
                said = json.loads(data) if data else None
                if isinstance(said, dict) and said.get("id") == wanted:
                    return obj(said)
        raise CliError("SERVER_ERROR", f"{host} sent no answer in its event stream")
    try:
        return obj(response.json())
    except ValueError:
        raise CliError("SERVER_ERROR", f"{host} answered with no JSON") from None


async def _server(entry: dict[str, Any]) -> Server:
    secret = name_of(str(entry.get("secret")))
    values = await fetch([secret], env_path())  # declared? in the .env? its use reported
    return Server(str(entry.get("url")), values[secret], secret)


# ---------------------------------------------------------------- run a tool here
async def run_tool(service: str, params: dict[str, Any], out: Out, out_dir: Path) -> int:
    """A connection's tool called from this machine (AMSYOS said `runs: local`)."""
    found = tool_of(service)
    if found is None:
        raise CliError("INVALID_INPUT", f"{service} is not a tool of a connection")
    name, tool = found
    entry = await connection_of(name, out)
    out.note(
        f"{service}: called from this machine ({entry.get('host') or name}), the key from its .env"
    )
    async with await _server(entry) as server:
        told = await server.call(tool, params)
    lines: list[str] = []
    saved: list[str] = []
    shown: list[Any] = []
    for i, item in enumerate(obj(c) for c in seq(told.get("content"))):
        kind = item.get("type")
        if kind == "text":
            lines.append(str(item.get("text") or ""))
            shown.append(item)
            continue
        blob = (
            item.get("data")
            if kind in {"image", "audio"}
            else obj(item.get("resource")).get("blob")
        )
        text = obj(item.get("resource")).get("text") if kind == "resource" else None
        if isinstance(blob, str):
            mime = str(item.get("mimeType") or obj(item.get("resource")).get("mimeType") or "")
            path = out_dir / f"{tool}-{i + 1}{mimetypes.guess_extension(mime) or '.bin'}"
            out_dir.mkdir(parents=True, exist_ok=True)
            path.write_bytes(base64.b64decode(blob))
            saved.append(str(path))
            shown.append({"type": kind, "saved": str(path), "mimeType": mime})
        elif isinstance(text, str):
            lines.append(text)
            shown.append({"type": kind, "text": text})
        else:
            uri = item.get("uri") or obj(item.get("resource")).get("uri")
            lines.append(f"{kind}: {uri}" if uri else f"({kind})")
            shown.append(item)
    lines += [f"saved: {p}" for p in saved]
    answer = {
        "service": service,
        "ran": "here",
        "content": shown,
        "isError": bool(told.get("isError")),
    }
    if told.get("structuredContent") is not None:
        answer["structuredContent"] = told["structuredContent"]
    out.emit(answer, *(lines or ["(the tool answered nothing)"]))
    return 1 if told.get("isError") else 0


# ---------------------------------------------------------------- the commands
async def cmd_connection(args: argparse.Namespace, out: Out) -> int:
    verb = args.connection_cmd
    if verb == "add":
        return await _add(args, out)
    if verb == "sync":
        return await _sync(args, out)
    if verb == "rm":
        told = await _ask(REMOVE, {"name": args.name}, out)
        out.emit(told, f"removed {args.name} ({told.get('services_removed', 0)} services)")
        return 0
    told = await _ask(LIST, {}, out)
    rows = [obj(c) for c in seq(told.get("connections"))]
    from amsyos_cli.secret import local_values  # noqa: PLC0415

    here = local_values(env_path())
    lines = [
        f"{c.get('name')}  {c.get('status')}  {c.get('url')}  key "
        f"{c.get('secret') or '(none named)'}"
        f" ({'here' if c.get('secret') in here else 'not in this .env'})  {c.get('tools', 0)} tools"
        for c in rows
    ]
    out.emit(told, *(lines or ["no connection: amsyos connection add NAME URL --secret KEY_NAME"]))
    return 0


async def _add(args: argparse.Namespace, out: Out) -> int:
    secret = name_of(args.secret)
    params: dict[str, Any] = {"name": args.name, "url": args.url, "secret": secret}
    if args.workspaces:
        params["workspaces"] = args.workspaces
    told = await _ask(ADD, params, out)
    await _ask(DECLARE, {"name": secret, "about": f"the key of the connection {args.name}"}, out)
    out.emit(
        told,
        f"{args.name}: {args.url}, its key {secret} read from the .env of the machine that calls "
        "(AMSYOS keeps no key)",
        f"  your person puts {secret}=<the key> into {env_path()} (never in the chat)",
        f"then: amsyos connection sync {args.name}",
    )
    return 0


async def _sync(args: argparse.Namespace, out: Out) -> int:
    entry = await connection_of(args.name, out)
    async with await _server(entry) as server:
        tools = await server.tools()
    if not tools:
        out.emit({"connection": args.name, "tools": 0}, f"{server.host} lists no tool")
        return 0
    kept = [
        {"name": t.get("name"), "description": short(t.get("description") or "", 600),
         "inputSchema": obj(t.get("inputSchema")), "annotations": obj(t.get("annotations"))}
        for t in tools if isinstance(t.get("name"), str)
    ]  # fmt: skip
    names = ",".join(str(t["name"]) for t in kept)
    if len(names) > KEEP_CHARS:
        raise CliError(
            "TOO_MANY_TOOLS", f"{server.host} lists more tools than one connection holds"
        )
    parts: list[list[dict[str, Any]]] = [[]]
    for tool in kept:
        if len(json.dumps(tool)) > PART_CHARS:
            out.note(f"skipped {tool['name']}: its arguments are too long to send")
            continue
        if len(json.dumps([*parts[-1], tool])) > PART_CHARS:
            parts.append([])
        parts[-1].append(tool)
    totals = {"added": [], "changed": [], "removed": [], "skipped": []}
    for part in parts:
        params: dict[str, Any] = {"name": args.name, "tools": json.dumps(part)}
        if len(parts) > 1:
            params["keep"] = names
        told = await _ask(TOOLS, params, out)
        for key, got in totals.items():
            got += [
                f"{obj(x).get('tool')} ({short(obj(x).get('why'), 80)})"
                if isinstance(x, dict)
                else str(x)
                for x in seq(told.get(key))
            ]
    lines = [
        f"{args.name}: {len(kept)} tools read here from {server.host}, sent by name and arguments"
    ]
    for key, got in totals.items():
        if got:
            lines.append(f"  {key}: {', '.join(sorted(set(got)))[:300]}")
    lines.append(
        f"run one here: amsyos run <organisation>.ext.{args.name}.<tool> k=v … (amsyos discover "
        f"{args.name} lists them)"
    )
    out.emit({"connection": args.name, "tools": len(kept), **totals}, *lines)
    return 0


def add_parsers(add: Any, common: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    """`amsyos connection …` (main.py's `add`)."""
    p = add(
        "connection", cmd_connection,
        "your organisation's MCP servers, called from the machine whose .env holds the key",
        "an MCP server of your organisation: AMSYOS keeps its address and the *name* of its key; "
        "the key stays in the .env of the machine that calls (this one, through the CLI). "
        "connection add (an admin) names it; connection sync reads its tools here and makes each "
        "a service; amsyos run <org>.ext.<name>.<tool> calls one from here",
        epilog="examples:\n"
        "  amsyos connection add crm https://crm.example.com/mcp --secret CRM_TOKEN\n"
        "  amsyos connection sync crm\n  amsyos run <org>.ext.crm.find_customer email=a@b.c\n"
        "  amsyos connection ls\n  amsyos connection rm crm",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )  # fmt: skip
    verbs = p.add_subparsers(dest="connection_cmd", metavar="add|ls|sync|rm", required=True)
    pa = verbs.add_parser(
        "add", parents=[common], help="name a server and its key's name (an admin)"
    )
    pa.add_argument("name", help="short: lower case letters, digits, _ (e.g. crm)")
    pa.add_argument("url", help="the server's http(s) address (Streamable HTTP); no key in it")
    pa.add_argument(
        "--secret", required=True, metavar="KEY_NAME", help="the key's name in the .env"
    )
    pa.add_argument("--workspaces", help="workspaces that may use it, by commas (default: all)")
    pl = verbs.add_parser(
        "ls", parents=[common], help="the connections, and whether this .env has each key"
    )
    ps = verbs.add_parser(
        "sync", parents=[common], help="read its tools here and make them services"
    )
    ps.add_argument("name")
    pr = verbs.add_parser("rm", parents=[common], help="remove it and its services (an admin)")
    pr.add_argument("name")
    return {"connection": p, "connection add": pa, "connection ls": pl,
            "connection sync": ps, "connection rm": pr}  # fmt: skip
