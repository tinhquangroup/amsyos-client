"""Episodes and chains (spec v3 §19): learn from what was done before, and see what happened.

- `amsyos goal "<one line>" [--want TYPE] [--have TYPES]`: `episode.begin`. Say, at the start
  of each request of your person, what you are after, in your own words (never their
  message itself). AMSYOS answers what worked before for goals alike (the cheapest first:
  its path, what it cost in all and on the path, how long), what to avoid (dead ends met
  more than once, paths that failed), and skills that fit.
- `amsyos goal done worked|failed|abandoned [--note "…"]`: `episode.end`, when the request
  is done, so that the next one alike starts from it.
- `amsyos goal ls [--goal "words"] [--days N]`: the workspace's episodes (`graph.query`).
- `amsyos trace <j_…|ep_…|a_…|sk_…|oc_…>`: `graph.trace`. A job's chain in order (its
  calls, states, refused steps, loops), an episode's goal, path, dead ends and costs.
"""

from __future__ import annotations

import argparse
from typing import Any

from amsyos_cli.common import CliError, Out, credentials, obj, seq, short

BEGIN, END, QUERY, TRACE = "episode.begin", "episode.end", "graph.query", "graph.trace"
VERDICTS = ("worked", "failed", "abandoned")
GOAL_MOST = 200
USAGE = (
    'amsyos goal "<what you are after, one line>" | amsyos goal done worked|failed|abandoned '
    "| amsyos goal ls"
)


async def _ask(service: str, params: dict[str, Any], out: Out) -> dict[str, Any]:
    from amsyos_cli.api import Api  # noqa: PLC0415 - loaded only to call

    async with Api(credentials(), out) as api:
        return await api.instant(service, params)


def _money(value: Any) -> str:
    return f"{float(value):.4f}" if isinstance(value, int | float) else "?"


def episode_lines(e: dict[str, Any]) -> list[str]:
    """One past episode in two lines: its goal and verdict, then its path and figures."""
    path = " -> ".join(str(s) for s in seq(e.get("path"))) or "(no path)"
    lines = [
        f"  {e.get('episode')}  {e.get('verdict', '?')}"
        + (f" ({e.get('by')})" if e.get("by") else "")
        + f"  {e.get('at', '')}  {short(e.get('goal') or '(unnamed)', 80)}",
        f"     {path}  cost {_money(e.get('cost_total'))} in all, "
        f"{_money(e.get('cost_path'))} on the path, {e.get('minutes', '?')} min",
    ]
    for d in seq(e.get("dead_ends"))[:3]:
        lines.append(f"     dead end: {d}")
    return lines


def recall_lines(told: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    worked = [obj(w) for w in seq(told.get("worked"))]
    if worked:
        lines.append("worked before (cheapest first):")
        for w in worked:
            lines += episode_lines(w)
    avoid = [str(a) for a in seq(told.get("avoid"))]
    if avoid:
        lines.append("avoid:")
        lines += [f"  {a}" for a in avoid]
    if told.get("costly"):
        lines.append(f"costly: {told['costly']}")
    skills = [obj(s) for s in seq(told.get("skills"))]
    if skills:
        lines.append("skills that fit:")
        for s in skills:
            name = short(s.get("name") or s.get("summary") or "", 80)
            lines.append(f"  {s.get('id')}  {s.get('state', '')}  {name}")
    if told.get("past"):
        lines.append(str(told["past"]))
    return lines


async def cmd_goal(args: argparse.Namespace, out: Out) -> int:
    words = [str(w) for w in (args.words or [])]
    if words[:1] == ["done"]:
        verdict = words[1] if len(words) > 1 else ""
        if verdict not in VERDICTS or len(words) > 2:
            raise CliError("INVALID_INPUT", f"amsyos goal done {'|'.join(VERDICTS)} [--note ...]")
        params: dict[str, Any] = {"verdict": verdict}
        note = " ".join(str(args.note or "").split())
        if note:
            params["note"] = note[:200]
        told = await _ask(END, params, out)
        out.emit(told, f"{told.get('ended')}  ended: {verdict}", f"  {told.get('next', '')}")
        return 0
    if words == ["ls"]:
        asked: dict[str, Any] = {"ask": "episodes", "days": args.days}
        if args.goal:
            asked["goal"] = args.goal
        told = await _ask(QUERY, asked, out)
        rows = [obj(e) for e in seq(told.get("episodes"))]
        lines = [line for e in rows for line in episode_lines(e)]
        by = obj(told.get("by_verdict"))
        head = ", ".join(f"{k} {v}" for k, v in by.items())
        out.emit(
            told,
            *(
                [f"{told.get('total', 0)} episodes ({head})", *lines]
                if rows
                else ["no episode yet"]
            ),
        )
        return 0
    goal = " ".join(" ".join(words).split())
    if not goal or len(goal) > GOAL_MOST:
        raise CliError("INVALID_INPUT", f"the goal: 1 to {GOAL_MOST} characters: {USAGE}")
    params = {"goal": goal}
    if args.want:
        params["want"] = args.want
    if args.have:
        params["have"] = args.have
    told = await _ask(BEGIN, params, out)
    lines = [f"{told.get('episode')}  begun: {goal}"]
    if told.get("ended"):
        lines.append(f"  ({told['ended']} ended: one episode at a time per run)")
    lines += recall_lines(told)
    lines.append("done: amsyos goal done worked|failed|abandoned")
    out.emit(told, *lines)
    return 0


def _event_line(e: dict[str, Any]) -> str:
    what = e.get("state") or (e.get("tool") or e.get("kind"))
    parts = [
        str(e.get("at", "")),
        f"{e.get('kind', '')!s:<7}",
        str(e.get("service") or ""),
        str(what or ""),
    ]
    if e.get("step"):
        parts.insert(2, f"[{e['step']}]")
    if e.get("ok") is False and not e.get("error"):
        parts.append("refused")
    if e.get("error"):
        parts.append(str(e["error"]))
    if e.get("attempt"):
        parts.append(f"try {e['attempt']}")
    if e.get("ms"):
        parts.append(f"{float(e['ms']):.0f} ms")
    if e.get("cost"):
        parts.append(f"cost {_money(e['cost'])}")
    if e.get("job"):
        parts.append(str(e["job"]))
    return "  " + "  ".join(p for p in parts if p)


async def cmd_trace(args: argparse.Namespace, out: Out) -> int:
    of = str(args.of or "").strip()
    if not of:
        raise CliError("INVALID_INPUT", "amsyos trace <j_…|ep_…|a_…|sk_…|oc_…>")
    params: dict[str, Any] = {"of": of}
    if args.depth:
        params["depth"] = args.depth
    told = await _ask(TRACE, params, out)
    lines: list[str] = []
    if of.startswith("ep_"):
        lines += episode_lines(told)
        lines.append(
            f"  state {told.get('state')}, {told.get('calls', 0)} calls, "
            f"{told.get('requests', 0)} requests, {told.get('failed', 0)} failed, "
            f"{told.get('refused', 0)} refused"
        )
        for raw in seq(told.get("dead_ends")):
            d = obj(raw)
            lines.append(f"  dead end: {d.get('service')} {d.get('error')} x{d.get('count')}")
        if told.get("jobs"):
            lines.append("  requests: " + " ".join(str(j) for j in seq(told.get("jobs"))))
        if told.get("summed"):
            lines.append(f"  {told['summed']}")
    else:
        job = obj(told.get("job"))
        if job:
            lines.append(
                f"{of}  {job.get('service', '')}  {job.get('status', '')}"
                + (f"  {job.get('error')}" if job.get("error") else "")
            )
        if told.get("note"):
            lines.append(f"{of}  {told['note']}")
        if told.get("part_of"):
            part = told["part_of"]
            lines.append(
                f"  part of {obj(part).get('job', part) if isinstance(part, dict) else part}"
            )
        events = [obj(e) for e in seq(told.get("timeline"))]
        if events:
            lines.append(
                f"chain {told.get('chain')}"
                + (f" ({told['timeline_more']})" if told.get("timeline_more") else "")
            )
            lines += [_event_line(e) for e in events]
        elif not job:
            lines.append(short(told, 400))
    for loop in seq(told.get("loops")):
        lines.append(f"  {obj(loop).get('line')}")
    out.emit(told, *lines)
    return 0


def add_parsers(add: Any) -> dict[str, argparse.ArgumentParser]:
    """`amsyos goal …` and `amsyos trace …` (main.py's `add`)."""
    p = add(
        "goal", cmd_goal,
        "begin a request of your person: what worked before for goals alike, what to avoid",
        "at the start of each request of your person, say what you are after in one line of "
        "your own words (never their message itself): AMSYOS answers what worked before for "
        "goals alike (the cheapest first, with its path and cost), what to avoid, and skills "
        "that fit (episode.begin). When it is done: amsyos goal done worked|failed|abandoned "
        "(episode.end). amsyos goal ls lists the workspace's episodes",
        epilog='examples:\n  amsyos goal "total the November invoices into one sheet"\n'
        "  amsyos goal done worked\n  amsyos goal done failed --note 'the bank export is a PDF'\n"
        '  amsyos goal ls --goal "invoice"',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )  # fmt: skip
    p.add_argument("words", nargs="+", help='"<goal>" | done <verdict> | ls')
    p.add_argument("--want", help="a type the result is (document.pdf, sheet, image…)")
    p.add_argument("--have", help="types of the files you start from, by commas")
    p.add_argument("--note", help="with done: a few words of why")
    p.add_argument("--goal", help="with ls: only episodes whose goal shares words with this")
    p.add_argument("--days", type=int, default=30, help="with ls: how far back (30)")
    t = add(
        "trace", cmd_trace,
        "what happened, in order: a job's chain (calls, states, refused steps, loops), an episode",
        "trace a job (j_…: its chain in order: calls, states, refused steps, loops, the files "
        "it took and made), an episode (ep_…: its goal, path, dead ends, costs), a file, a "
        "skill or an outcome (graph.trace)",
        epilog="examples:\n  amsyos trace j_...\n  amsyos trace ep_...",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )  # fmt: skip
    t.add_argument("of", help="j_… | ep_… | a_… | sk_… | oc_…")
    t.add_argument("--depth", type=int, help="how many jobs back to follow the files (3)")
    return {"goal": p, "trace": t}
