"""A fixed set of small tasks you rerun after any change to a model, a prompt or the office, to see whether
things got better or worse.

    python -m agents.golden --save-baseline golden-baseline.json -- --provider ollama --run-checks
    # ...change the model or a prompt...
    python -m agents.golden --compare golden-baseline.json -- --provider ollama --run-checks

Each task is run through the real office (never with memory, so runs stay comparable, and only released when
nothing blocks it) and scored on what it produced: did it run, did the gate pass, did the checks pass, are the
expected files and names there, did it follow the formats without being asked twice. Exit code 1 means a regression.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path

TASKS_FILE = Path(__file__).with_name("golden_tasks.json")
MAX_READ = 200_000
CRITERIA = ("ran", "released", "checks", "files", "contains", "formats")


def load_tasks(path: Path = TASKS_FILE, only: set[str] | None = None) -> list[dict]:
    tasks = json.loads(Path(path).read_text(encoding="utf-8"))
    for t in tasks:
        if not isinstance(t, dict) or not t.get("id") or not t.get("task"):
            raise ValueError("Every golden task needs an id and a task.")
    if only:
        unknown = only - {t["id"] for t in tasks}
        if unknown:
            raise ValueError(f"Unknown golden task(s): {', '.join(sorted(unknown))}.")
        tasks = [t for t in tasks if t["id"] in only]
    return tasks


def collect_files(run_dir: Path | None) -> dict[str, str]:
    code = (run_dir / "code") if run_dir else None
    if not code or not code.is_dir():
        return {}
    out = {}
    for f in sorted(p for p in code.rglob("*") if p.is_file()):
        try:
            out[f.relative_to(code).as_posix()] = f.read_text(encoding="utf-8")[:MAX_READ]
        except (OSError, UnicodeDecodeError):
            continue
    return out


def score_run(task: dict, rc: int, metrics: dict, files: dict[str, str]) -> dict[str, bool]:
    """Which criteria a finished run meets. Criteria a task does not ask for are left out."""
    expect = task.get("expect", {})
    counters = metrics.get("counters", {})
    checks = metrics.get("checks", "NOT RUN")
    started = bool(metrics)             # a run that left no results at all must not earn credit for doing nothing
    results = {
        "ran": started and rc != 1 and "model failed" not in str(metrics.get("outcome", "")),
        "released": metrics.get("outcome") == "complete" and rc == 0,
        "checks": started and (checks == "PASSED" if expect.get("checks") == "PASSED" else checks != "FAILED"),
        "formats": started and counters.get("format_retries", 0) == 0,
    }
    if expect.get("no_code"):
        results["files"] = not files
    elif expect.get("files"):
        results["files"] = all(any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(Path(name).name, pat)
                                   for name in files) for pat in expect["files"])
    if expect.get("contains"):
        blob = "\n".join(files.values())
        results["contains"] = all(s in blob for s in expect["contains"])
    return results


def run_golden(tasks: list[dict], office_args: list[str], out: Path, run_office: Callable[[list[str]], int],
               log: Callable[[str], None] = print) -> dict:
    """Run each task through the office and score it. `run_office` is office.main, so tests can fake it."""
    results: dict[str, dict] = {}
    for t in tasks:
        before = {p.name for p in out.glob("*")} if out.is_dir() else set()
        log(f"[{t['id']}] {t['task'][:80]}")
        started = time.time()
        try:
            rc = run_office([t["task"], "--out", str(out), "--approve", "--no-memory", *office_args])
        except SystemExit as e:          # argparse errors inside the office (bad flags) must not end the whole set
            rc = int(e.code) if isinstance(e.code, int) else 1
        new = sorted(p for p in out.glob("*") if p.is_dir() and p.name not in before)
        run_dir = new[-1] if new else None
        metrics: dict = {}
        if run_dir and (run_dir / "metrics.json").is_file():
            try:
                metrics = json.loads((run_dir / "metrics.json").read_text())
            except (OSError, ValueError):
                metrics = {}
        criteria = score_run(t, rc, metrics, collect_files(run_dir))
        score = round(sum(criteria.values()) / len(criteria), 3)
        results[t["id"]] = {"score": score, "criteria": criteria, "seconds": round(time.time() - started, 1),
                            "tokens": metrics.get("in_tokens", 0) + metrics.get("out_tokens", 0),
                            "outcome": metrics.get("outcome", f"exit {rc}"), "folder": run_dir.name if run_dir else ""}
        log(f"    score {score:.0%}  " + " ".join(f"{k}={'ok' if v else 'FAIL'}" for k, v in criteria.items()))
    return {"date": dt.date.today().isoformat(), "office_args": office_args, "tasks": results,
            "average": round(sum(r["score"] for r in results.values()) / len(results), 3) if results else 0.0}


def compare(baseline: dict, current: dict) -> tuple[list[str], list[str]]:
    """(regressions, improvements) of `current` against `baseline`, one readable line each."""
    regressions, improvements = [], []
    for tid, now in current["tasks"].items():
        before = baseline.get("tasks", {}).get(tid)
        if before is None:
            continue
        for crit, was_ok in before["criteria"].items():
            is_ok = now["criteria"].get(crit)
            if was_ok and is_ok is False:
                regressions.append(f"{tid}: {crit} used to pass and now fails")
            elif was_ok is False and is_ok:
                improvements.append(f"{tid}: {crit} now passes")
        if now["score"] < before["score"] - 1e-9 and not any(r.startswith(f"{tid}:") for r in regressions):
            regressions.append(f"{tid}: score fell from {before['score']:.0%} to {now['score']:.0%}")
    return regressions, improvements


def render(result: dict) -> str:
    rows = [f"{'Task':<16}{'Score':>7}{'Seconds':>9}{'Tokens':>9}  Outcome"]
    rows += [f"{tid:<16}{r['score']:>7.0%}{r['seconds']:>9}{r['tokens']:>9,}  {r['outcome']}"
             for tid, r in result["tasks"].items()]
    rows.append(f"{'Average':<16}{result['average']:>7.0%}")
    return "\n".join(rows)


def main(argv: list[str] | None = None, run_office: Callable[[list[str]], int] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    own, office_args = (argv[:argv.index("--")], argv[argv.index("--") + 1:]) if "--" in argv else (argv, [])
    ap = argparse.ArgumentParser(description="Run the golden tasks and compare them with an earlier run.")
    ap.add_argument("--tasks", type=Path, default=TASKS_FILE, help="A JSON file of tasks (default: the built-in set)")
    ap.add_argument("--only", help="Comma-separated task ids to run")
    ap.add_argument("--out", type=Path, default=Path("runs/golden"), help="Where the runs are saved")
    ap.add_argument("--save-baseline", type=Path, metavar="FILE", help="Save these results as the baseline")
    ap.add_argument("--compare", type=Path, metavar="FILE", help="Compare with a saved baseline; exit 1 on regressions")
    args = ap.parse_args(own)
    if "--approve" in office_args:
        ap.error("--approve is always on for golden runs; remove it.")
    try:
        tasks = load_tasks(args.tasks, set(args.only.split(",")) if args.only else None)
        baseline = json.loads(args.compare.read_text()) if args.compare else None
    except (OSError, ValueError) as e:
        ap.error(str(e))
    if run_office is None:
        from . import office
        run_office = office.main
    result = run_golden(tasks, office_args, args.out.resolve(), run_office)
    print("\n" + render(result))
    if args.save_baseline:
        args.save_baseline.write_text(json.dumps(result, indent=2))
        print(f"\nSaved baseline to {args.save_baseline}")
    if baseline is not None:
        regressions, improvements = compare(baseline, result)
        print(f"\nAverage {result['average']:.0%} against a baseline of {baseline.get('average', 0):.0%}")
        for line in improvements:
            print(f"  better: {line}")
        for line in regressions:
            print(f"  WORSE:  {line}")
        if regressions:
            return 1
        print("  No regressions.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
