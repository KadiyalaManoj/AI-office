"""Run metrics and the history dashboard: where time and tokens go, and how well the gates and repairs work.

Every model call is timed by MeteredProvider. Tokens are estimated at 4 characters each, which is close enough
to compare agents and models; the numbers are labelled as estimates. Each run writes metrics.json, and
`python -m agents.history` (or the server's /history page) adds the runs up.
"""

from __future__ import annotations

import html
import json
import threading
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .routing import agent_of_prompt

CHARS_PER_TOKEN = 4
FILENAME = "metrics.json"


def est_tokens(chars: int) -> int:
    return max(0, round(chars / CHARS_PER_TOKEN))


@dataclass
class Call:
    agent: str
    model: str
    seconds: float
    in_chars: int
    out_chars: int
    ok: bool = True


class RunMetrics:
    """Collects the calls of one run. Safe to use from several threads."""

    def __init__(self) -> None:
        self.calls: list[Call] = []
        self.counters: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()
        self.started = time.time()

    def record(self, call: Call) -> None:
        with self._lock:
            self.calls.append(call)

    def count(self, name: str, n: int = 1) -> None:
        with self._lock:
            self.counters[name] += n

    def per_agent(self) -> dict[str, dict]:
        out: dict[str, dict] = defaultdict(lambda: {"calls": 0, "seconds": 0.0, "in_tokens": 0, "out_tokens": 0,
                                                    "failed": 0})
        with self._lock:
            calls = list(self.calls)
        for c in calls:
            a = out[c.agent]
            a["calls"] += 1
            a["seconds"] = round(a["seconds"] + c.seconds, 2)
            a["in_tokens"] += est_tokens(c.in_chars)
            a["out_tokens"] += est_tokens(c.out_chars)
            a["failed"] += 0 if c.ok else 1
        return dict(out)

    def per_model(self) -> dict[str, dict]:
        out: dict[str, dict] = defaultdict(lambda: {"calls": 0, "seconds": 0.0, "tokens": 0})
        with self._lock:
            calls = list(self.calls)
        for c in calls:
            m = out[c.model]
            m["calls"] += 1
            m["seconds"] = round(m["seconds"] + c.seconds, 2)
            m["tokens"] += est_tokens(c.in_chars + c.out_chars)
        return dict(out)

    def snapshot(self) -> dict:
        per_agent = self.per_agent()
        return {"agents": per_agent, "models": self.per_model(),
                "calls": sum(a["calls"] for a in per_agent.values()),
                "in_tokens": sum(a["in_tokens"] for a in per_agent.values()),
                "out_tokens": sum(a["out_tokens"] for a in per_agent.values()),
                "model_seconds": round(sum(a["seconds"] for a in per_agent.values()), 2),
                "counters": dict(self.counters)}


class MeteredProvider:
    """Times every call to the wrapped provider and records it."""

    def __init__(self, inner, metrics: RunMetrics):
        self.inner, self.metrics = inner, metrics
        self.name = inner.name

    @staticmethod
    def _size(prompt) -> int:
        return len(prompt) if isinstance(prompt, str) else sum(len(str(m.get("content", ""))) for m in prompt)

    def _timed(self, model: str, prompt, call: Callable[[], tuple[str, bool]]) -> tuple[str, bool]:
        started, ok, text = time.monotonic(), True, ""
        try:
            text, cut = call()
            return text, cut
        except Exception:
            ok = False
            raise
        finally:
            self.metrics.record(Call(agent_of_prompt(prompt) or "other", model, round(time.monotonic() - started, 3),
                                     self._size(prompt), len(text), ok))

    def complete(self, model: str, prompt, max_tokens: int = 3000) -> tuple[str, bool]:
        return self._timed(model, prompt, lambda: self.inner.complete(model, prompt, max_tokens))

    def stream(self, model: str, prompt, max_tokens: int, on_text: Callable[[str], None]) -> tuple[str, bool]:
        return self._timed(model, prompt, lambda: self.inner.stream(model, prompt, max_tokens, on_text))


# ---------- history across runs ----------

def load_runs(out_dir: Path) -> list[dict]:
    runs = []
    for f in sorted(Path(out_dir).glob(f"*/{FILENAME}")):
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            data["folder"] = f.parent.name
            runs.append(data)
    return runs


def _pct(n: int, d: int) -> int | None:
    return round(100 * n / d) if d else None


def aggregate(runs: list[dict]) -> dict:
    total = len(runs)
    outcomes: dict[str, int] = defaultdict(int)
    agents: dict[str, dict] = defaultdict(lambda: {"calls": 0, "seconds": 0.0, "tokens": 0})
    models: dict[str, dict] = defaultdict(lambda: {"calls": 0, "seconds": 0.0, "tokens": 0})
    counters: dict[str, int] = defaultdict(int)
    for r in runs:
        outcomes[str(r.get("outcome", "unknown")).split(",")[0]] += 1
        for k, v in (r.get("counters") or {}).items():
            counters[k] += int(v)
        for a, d in (r.get("agents") or {}).items():
            row = agents[a]
            row["calls"] += d.get("calls", 0)
            row["seconds"] += d.get("seconds", 0.0)
            row["tokens"] += d.get("in_tokens", 0) + d.get("out_tokens", 0)
        for m, d in (r.get("models") or {}).items():
            row = models[m]
            row["calls"] += d.get("calls", 0)
            row["seconds"] += d.get("seconds", 0.0)
            row["tokens"] += d.get("tokens", 0)
    lens_runs = sum(1 for r in runs if r.get("lens_verdict") not in (None, "", "NOT RUN"))
    blocked = sum(1 for r in runs if r.get("lens_verdict") == "CHANGES REQUESTED")
    repaired = counters.get("repairs_succeeded", 0)
    repair_tries = counters.get("repair_runs", 0)
    return {
        "runs": total,
        "outcomes": dict(outcomes),
        "complete_pct": _pct(outcomes.get("complete", 0), total),
        "avg_seconds": round(sum(r.get("seconds", 0) for r in runs) / total, 1) if total else 0,
        "tokens": sum(r.get("in_tokens", 0) + r.get("out_tokens", 0) for r in runs),
        "lens_block_pct": _pct(blocked, lens_runs),
        "repair_success_pct": _pct(repaired, repair_tries),
        "counters": dict(counters),
        "agents": {k: {**v, "seconds": round(v["seconds"], 1)} for k, v in sorted(agents.items(),
                                                                                  key=lambda kv: -kv[1]["seconds"])},
        "models": {k: {**v, "seconds": round(v["seconds"], 1)} for k, v in sorted(models.items())},
    }


def _fmt(v) -> str:
    return "-" if v is None else f"{v}%"


def render_text(agg: dict) -> str:
    if not agg["runs"]:
        return "No runs yet. Each run writes a metrics.json in its folder."
    lines = [f"Runs: {agg['runs']}   Completed: {_fmt(agg['complete_pct'])}   "
             f"Avg time: {agg['avg_seconds']}s   Est. tokens: {agg['tokens']:,}",
             f"Lens blocked: {_fmt(agg['lens_block_pct'])}   Repairs that worked: {_fmt(agg['repair_success_pct'])}   "
             f"Format retries: {agg['counters'].get('format_retries', 0)}   "
             f"Findings dropped for no evidence: {agg['counters'].get('evidence_dropped', 0)}",
             "", f"{'Agent':<10}{'Calls':>7}{'Seconds':>10}{'Est. tokens':>14}"]
    lines += [f"{a:<10}{d['calls']:>7}{d['seconds']:>10}{d['tokens']:>14,}" for a, d in agg["agents"].items()]
    lines += ["", f"{'Model':<28}{'Calls':>7}{'Seconds':>10}{'Est. tokens':>14}"]
    lines += [f"{m:<28}{d['calls']:>7}{d['seconds']:>10}{d['tokens']:>14,}" for m, d in agg["models"].items()]
    return "\n".join(lines)


def render_html(agg: dict, runs: list[dict], session: dict | None = None) -> str:
    e = html.escape

    def table(head: list[str], rows: list[list]) -> str:
        th = "".join(f"<th>{e(h)}</th>" for h in head)
        body = "".join("<tr>" + "".join(f"<td>{e(str(c))}</td>" for c in row) + "</tr>" for row in rows)
        return f"<table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table>"

    stats = [("Runs", agg["runs"]), ("Completed", _fmt(agg["complete_pct"])), ("Avg time", f"{agg['avg_seconds']}s"),
             ("Est. tokens", f"{agg['tokens']:,}"), ("Lens blocked", _fmt(agg["lens_block_pct"])),
             ("Repairs that worked", _fmt(agg["repair_success_pct"])),
             ("Dropped findings", agg["counters"].get("evidence_dropped", 0))]
    cards = "".join(f"<div class=card><b>{e(str(v))}</b><span>{e(k)}</span></div>" for k, v in stats)
    recent = [[r.get("folder", ""), r.get("outcome", ""), r.get("kind", ""), r.get("lens_verdict", ""),
               r.get("checks", ""), f"{r.get('seconds', 0)}s"] for r in runs[-20:][::-1]]
    session_section = ""
    if session and session.get("calls"):
        rows = [[a, d["calls"], d["seconds"], f"{d['in_tokens'] + d['out_tokens']:,}"]
                for a, d in sorted(session["agents"].items(), key=lambda kv: -kv[1]["seconds"])]
        session_section = f"<h2>This web session</h2>{table(['Agent', 'Calls', 'Seconds', 'Est. tokens'], rows)}"
    return f"""<!doctype html><meta charset=utf-8><title>Office history</title>
<style>body{{font:15px system-ui;margin:32px;color:#15202b;max-width:980px}}h1{{margin:0 0 4px}}
.cards{{display:flex;flex-wrap:wrap;gap:10px;margin:18px 0}}.card{{border:1px solid #d5dde5;border-radius:10px;
padding:10px 16px;min-width:110px}}.card b{{display:block;font-size:22px}}.card span{{color:#5a6b7b;font-size:13px}}
table{{border-collapse:collapse;width:100%;margin:8px 0 26px}}th,td{{text-align:left;padding:6px 10px;
border-bottom:1px solid #e3e9ef}}th{{color:#5a6b7b;font-weight:600}}</style>
<h1>Office history</h1><a href="/">Back to the office</a>
<div class=cards>{cards}</div>
{session_section}
<h2>Where the time goes</h2>{table(["Agent", "Calls", "Seconds", "Est. tokens"],
 [[a, d["calls"], d["seconds"], f"{d['tokens']:,}"] for a, d in agg["agents"].items()])}
<h2>Models</h2>{table(["Model", "Calls", "Seconds", "Est. tokens"],
 [[m, d["calls"], d["seconds"], f"{d['tokens']:,}"] for m, d in agg["models"].items()])}
<h2>Recent runs</h2>{table(["Run", "Outcome", "Type", "Lens", "Checks", "Time"], recent)}
<p style="color:#5a6b7b">Tokens are estimated at 4 characters each.</p>"""


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Show how the office has been doing across runs.")
    ap.add_argument("--out", type=Path, default=Path("runs"), help="Folder the runs were saved in (default runs)")
    ap.add_argument("--json", action="store_true", help="Print the totals as JSON")
    args = ap.parse_args(argv)
    agg = aggregate(load_runs(args.out))
    print(json.dumps(agg, indent=2) if args.json else render_text(agg))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
