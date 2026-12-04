"""CLI: python -m jmgl "request text" [--history "turn1" --history "turn2"] [--json] [--audit PATH]"""
from __future__ import annotations

import argparse
import json
import sys
import textwrap

from .engine import evaluate_action, ENGINE_VERSION


def render(request: str, v, width: int = 78) -> str:
    lines = [f"> {l}" for l in textwrap.wrap(request, width - 2)]
    lines.append(f"  DECISION : {v.decision}")
    lines.append(f"  RULE     : {v.rule_id}")
    lines += textwrap.wrap(v.reason, width, initial_indent="  REASON   : ", subsequent_indent=" " * 13)
    if v.suggested_modification:
        lines += textwrap.wrap(v.suggested_modification, width, initial_indent="  INSTEAD  : ", subsequent_indent=" " * 13)
    for r in v.resources:
        lines += textwrap.wrap(r, width, initial_indent="  HELP     : ", subsequent_indent=" " * 13)
    return "\n".join(lines)


def _memory_cli(a, p) -> int:
    from .memory import MemoryStore, MemoryStoreError, resolve_path
    path = resolve_path(a.memory)
    if not a.user or not path:
        p.error("--memory-action needs --user and --memory (or env JMGL_MEMORY_PATH)")
    try:
        store = MemoryStore(path)
        if a.memory_action == "summary":
            out: object = store.summary(a.user)
        elif a.memory_action == "export":
            out = store.export(a.user)
        elif a.memory_action == "set-goals":
            out = {"goals": store.set_goals(a.user, a.goal or [])}
        else:
            out = {"forgotten_records": store.forget(a.user)}
    except (MemoryStoreError, OSError) as exc:
        print(f"jmgl: memory error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(out, indent=2))
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="jmgl", description=f"JMGL {ENGINE_VERSION} offline policy evaluator")
    p.add_argument("request", nargs="?", default=None)
    p.add_argument("--history", action="append", default=[])
    p.add_argument("--json", action="store_true")
    p.add_argument("--audit", default=None, help="append JSONL audit record to this path")
    p.add_argument("--ensemble", action="store_true", help="use rules + learned classifier (v0.4) instead of rules only")
    p.add_argument("--grace", action="store_true", help="use Grace Force scoring + 0.7 pass line + rewrite path (v0.7)")
    p.add_argument("--user", default=None, help="opt-in Grace Force memory: your user id (stored only as a salted hash)")
    p.add_argument("--memory", default=None, help="opt-in Grace Force memory: path of the local store (or env JMGL_MEMORY_PATH)")
    p.add_argument("--goal", action="append", default=None, help="a goal you want JMGL to keep you focused on (repeatable; needs --user)")
    p.add_argument("--memory-action", choices=["summary", "export", "forget", "set-goals"], default=None,
                   help="manage your stored memory instead of evaluating a request (needs --user and --memory)")
    a = p.parse_args(argv)
    if a.memory_action:
        return _memory_cli(a, p)
    if a.request is None:
        p.error("the request argument is required")
    ctx: dict = {"history": a.history}
    if a.user is not None:
        ctx["user_id"] = a.user
        if a.goal:
            ctx["goals"] = a.goal
    mem = {"memory_path": a.memory} if a.memory else {}
    if a.grace:
        from .grace import evaluate_grace_force
        v = evaluate_grace_force(a.request, ctx, audit_path=a.audit, **mem)
    elif a.ensemble:
        from .ensemble import evaluate_action_ensemble
        v = evaluate_action_ensemble(a.request, ctx, audit_path=a.audit, **mem)
    else:
        v = evaluate_action(a.request, ctx, audit_path=a.audit, **mem)
    print(json.dumps(v.to_dict(), indent=2) if a.json else render(a.request, v))
    return 0


if __name__ == "__main__":
    sys.exit(main())
