"""Run a task through the AI Office team from the command line.

    python -m agents.office "Add SSO login with Okta" --repo ../my-service --run-checks

Atlas plans the team, each agent writes its deliverable from the work before it, Lens can send code
back once for changes, and the run stops for your approval before Relay writes the release plan.
Everything lands in runs/<date>-<slug>/.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    import anthropic
except ImportError:      # only needed for --provider anthropic
    anthropic = None  # type: ignore[assignment]

from .checks import SANDBOX_IMAGE, DockerRunner, make_runner, run_checks
from .codebase import SKIP_DIRS, build_context, read_files, read_requests
from .diffview import summary_line, unified_diff
from .memory import Memory, first_problem
from .metrics import FILENAME as METRICS_FILE
from .metrics import MeteredProvider, RunMetrics
from .pipeline import (CHECKS, CODEBASE_READERS, CODERS, OWNER, SHIELD, correction_prompt, extract_files,
                       gate_summary, lens_verdict, plan_problem, planner_prompt, reply_problem, slugify,
                       step_prompt, unique_dir, valid_team)
from .providers import PROVIDERS, ProviderError, build_provider, default_models
from .review import verify_review
from .roles import AGENTS, DEFAULT_COMPANY, DEFAULT_PIPELINES
from .routing import RoutedProvider, parse_agent_models

DEFAULT_MODEL, PLANNER_MODEL = default_models("anthropic")
CUT_OFF_NOTE = "\n\n_(This reply hit the length limit and was cut off.)_"
MAX_FORMAT_RETRIES = 1       # extra tries when a reply breaks the format the pipeline depends on
MAX_REPAIRS = 3              # automatic fix attempts after failed checks, per coding step
MAX_READ_ROUNDS = 2          # times an agent may ask to read more of the repository before it must answer
MAX_OWNER_ROUNDS = 2         # times you may send comments back at the release gate
PARALLEL_GROUPS = [{"nova", "iris"}, {"pulse", "quill", "scribe"}]   # agents that do not depend on each other


def ask(provider, model: str, prompt: str, max_tokens: int = 3000) -> tuple[str, bool]:
    """Return (text, truncated)."""
    return provider.complete(model, prompt, max_tokens)


def ask_valid(provider, model: str, prompt: str, max_tokens: int, agent_id: str,
              retries: int = MAX_FORMAT_RETRIES, on_retry=None) -> tuple[str, bool]:
    """Ask, and if the reply breaks its required format, ask again naming the problem."""
    text, cut = ask(provider, model, prompt, max_tokens)
    for _ in range(retries):
        problem = None if cut else reply_problem(agent_id, text)
        if not problem:
            break
        print(f"  {AGENTS[agent_id].name}'s reply is unusable: {problem} Asking again.")
        if on_retry:
            on_retry()
        text, cut = ask(provider, model, correction_prompt(prompt, problem), max_tokens)
    return text, cut


def batch_at(team: list[str], i: int, limit: int) -> list[str]:
    """The agent at i plus the agents right after it that can work at the same time, up to `limit`."""
    group = next((g for g in PARALLEL_GROUPS if team[i] in g), None)
    if limit < 2 or group is None:
        return [team[i]]
    batch = [team[i]]
    for x in team[i + 1:]:
        if x in group and x not in batch and len(batch) < limit:
            batch.append(x)
        else:
            break
    return batch


def parse_json(text: str) -> dict:
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    body = fence.group(1) if fence else text[text.find("{"): text.rfind("}") + 1]
    try:
        value = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def plan(client, company: str, title: str, tree: str = "", planner_model: str = PLANNER_MODEL) -> dict:
    prompt = planner_prompt(company, title, tree)
    p = parse_json(ask(client, planner_model, prompt, 800)[0])
    problem = plan_problem(p)
    if problem:
        print(f"  Atlas's plan is unusable: {problem} Asking again.")
        p = parse_json(ask(client, planner_model, correction_prompt(prompt, problem), 800)[0])
    kind = p.get("kind") if p.get("kind") in DEFAULT_PIPELINES else "feature"
    priority = p.get("priority") if re.fullmatch(r"P[0-3]", str(p.get("priority"))) else "P2"
    return {"kind": kind, "priority": priority, "brief": str(p.get("brief") or title)[:600],
            "team": valid_team(p.get("team"), str(kind))}


def approve_release(args, summary, run_dir: Path, diff: str = "",
                    can_comment: bool = False) -> tuple[str, str]:
    """Show the release gate and decide. Returns ("release" | "stop" | "changes", your comments)."""
    print("\nRelease gate")
    for line in summary.lines():
        print("  " + line)
    if diff:
        print(f"  Changes: {summary_line(diff)} (full diff in CHANGES.diff)")
    if args.approve:
        if summary.blockers:
            print("--approve only releases when there are no blockers. Stopping here.")
            return "stop", ""
        print("Approved by --approve.")
        return "release", ""
    if not sys.stdin.isatty():
        print("Waiting for your approval. Review the run, then rerun interactively or with --approve.")
        return "stop", ""
    extras = (", d to see the diff" if diff else "") + (", c to send comments back to the author" if can_comment else "")
    ask_text = (f"Blockers above. Review {run_dir}. Type RELEASE to approve anyway{extras}: " if summary.blockers
                else f"Review {run_dir}. Approve the release? [y/N{extras}]: ")
    while True:
        try:
            answer = input(ask_text).strip()
            low = answer.lower()
            if low == "d" and diff:
                lines = diff.splitlines()
                print("\n".join(lines[:300]) + (f"\n... {len(lines) - 300} more lines in CHANGES.diff"
                                                if len(lines) > 300 else ""))
                continue
            if low == "c" and can_comment:
                comments = input("What should change? (one line): ").strip()
                if comments:
                    return "changes", comments
                continue
        except EOFError:
            return "stop", ""
        if summary.blockers:
            return ("release", "") if answer == "RELEASE" else ("stop", "")
        return ("release", "") if low == "y" else ("stop", "")


def prepare_workspace(repo: Path | None, run_dir: Path) -> Path:
    """Where checks run: a copy of the repository with the agents' files on top, or just their files."""
    ws = run_dir / "workspace"
    if repo:
        shutil.copytree(repo, ws, ignore=shutil.ignore_patterns(*SKIP_DIRS, ".env*"))
    else:
        ws.mkdir(parents=True)
    return ws


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Run a task through the AI Office agent team.")
    ap.add_argument("task", help="What you want done, in plain English")
    ap.add_argument("--company", type=Path, help="Text file with your company context")
    ap.add_argument("--repo", type=Path, help="Existing repository the agents should read and fit into")
    ap.add_argument("--run-checks", action="store_true",
                    help="Run pytest, ruff, tsc, npm test and terraform validate on the agents' code. "
                         "Runs model-written code: use --sandbox docker or a throwaway VM.")
    ap.add_argument("--sandbox", choices=["none", "docker"], default="none",
                    help="Where --run-checks runs the code. 'docker' uses a no-network throwaway container.")
    ap.add_argument("--sandbox-image", default=SANDBOX_IMAGE,
                    help=f"Docker image for the sandbox (default {SANDBOX_IMAGE})")
    ap.add_argument("--max-repairs", type=int, default=MAX_REPAIRS,
                    help=f"Automatic fix attempts when checks fail (default {MAX_REPAIRS}, 0 turns it off)")
    ap.add_argument("--approve", action="store_true",
                    help="Pre-approve the release, only if Lens approved, QA is ready and checks did not fail")
    ap.add_argument("--provider", choices=PROVIDERS, default=os.environ.get("AI_OFFICE_PROVIDER", "anthropic"),
                    help="Which model API to use: anthropic (default), ollama (local) or openai (any "
                         "OpenAI-compatible API)")
    ap.add_argument("--base-url", help="API address for ollama or openai (default: the provider's usual one)")
    ap.add_argument("--model", help="Model for the agents (default depends on --provider)")
    ap.add_argument("--planner-model", help="Model for Atlas's planning step (default depends on --provider)")
    ap.add_argument("--agent-model", action="append", default=[], metavar="AGENT=MODEL",
                    help="A different model for one agent, e.g. byte=qwen2.5-coder:14b. Repeatable. "
                         "AI_OFFICE_AGENT_MODELS sets defaults.")
    ap.add_argument("--parallel", type=int, default=None, metavar="N",
                    help="Let up to N independent agents (Nova+Iris, Pulse+Quill+Scribe) work at once. "
                         "Default 2 for hosted APIs, 1 for ollama.")
    ap.add_argument("--memory", type=Path, help="Where lessons from past runs are kept "
                                                "(default: memory.json next to the runs)")
    ap.add_argument("--no-memory", action="store_true", help="Neither read nor write project memory")
    ap.add_argument("--remember", action="append", default=[], metavar="LESSON",
                    help="Add a lesson the agents must follow in this and future runs. Repeatable.")
    ap.add_argument("--out", type=Path, default=Path("runs"), help="Where to save runs")
    return ap


class Run:
    """One run of the office: state shared by the steps so main() can stay a readable loop."""

    def __init__(self, args, client, metrics: RunMetrics, run_dir: Path, company: str, meta: dict, codebase: str,
                 model: str, memory: Memory | None, lessons: str, runner, workspace: Path | None):
        self.args, self.client, self.metrics, self.run_dir = args, client, metrics, run_dir
        self.company, self.meta, self.codebase, self.model = company, meta, codebase, model
        self.memory, self.lessons, self.runner, self.workspace = memory, lessons, runner, workspace
        self.team: list[str] = meta["team"]
        self.history: list[tuple[str, str]] = []
        self.checks_status = "NOT RUN"
        self.agent_files: set[str] = set()      # every file the agents have written so far, for linting
        self.findings: list[str] = []           # reviewer findings that proved real, for project memory
        self.check_problems: list[str] = []     # first-draft problems the checks caught, for project memory

    # ---------- recording ----------
    def record(self, agent_id: str, text: str) -> None:
        self.history.append((agent_id, text))
        if agent_id == CHECKS:
            title = "Automated checks"
        elif agent_id == OWNER:
            title = "Your review comments"
        else:
            title = f"{AGENTS[agent_id].name} — {AGENTS[agent_id].role}"
        (self.run_dir / f"{len(self.history):02d}-{agent_id}.md").write_text(f"# {title}\n\n{text}\n")

    def corpus(self) -> str:
        """What a reviewer's evidence may quote: the latest code from each author and the latest check output."""
        parts = [next((t for aid, t in reversed(self.history) if aid == c), "") for c in sorted(CODERS)]
        parts.append(next((t for aid, t in reversed(self.history) if aid == CHECKS), ""))
        return "\n".join(parts)

    # ---------- one agent ----------
    def generate(self, agent_id: str, position: int) -> tuple[str, bool]:
        """Ask the model for one agent's deliverable, following READ: requests and fixing broken formats."""
        a = AGENTS[agent_id]
        prompt = step_prompt(self.company, self.args.task, self.meta, self.team, position, self.history,
                             self.codebase, self.lessons)
        tokens = 8000 if agent_id in CODERS else 3000
        retried = lambda: self.metrics.count("format_retries")      # noqa: E731
        text, cut = ask_valid(self.client, self.model, prompt, tokens, agent_id, on_retry=retried)
        for _ in range(MAX_READ_ROUNDS):
            wanted = read_requests(text) if (self.args.repo and agent_id in CODEBASE_READERS) else []
            if not wanted:
                break
            block, served, _refused = read_files(self.args.repo, wanted)
            self.metrics.count("file_reads", len(served))
            print(f"  {a.name} reads {', '.join(served) or 'nothing it is allowed to'}")
            prompt += f"\n\nFiles you asked for:\n{block}\nNow write your deliverable."
            text, cut = ask_valid(self.client, self.model, prompt, tokens, agent_id, on_retry=retried)
        return text, cut

    def finish(self, agent_id: str, text: str, cut: bool) -> list[str]:
        """Check, save and record one agent's reply. Returns the files it wrote."""
        a = AGENTS[agent_id]
        if cut:
            text += CUT_OFF_NOTE
            print(f"  Warning: {a.name}'s reply hit the length limit and was cut off.")
        if agent_id in ("lens", SHIELD):
            review = verify_review(text, self.corpus(), "shield" if agent_id == SHIELD else "lens")
            if review.dropped:
                self.metrics.count("evidence_dropped", len(review.dropped))
                print(f"  {len(review.dropped)} finding(s) from {a.name} had no real evidence and were discarded"
                      f"{'; the verdict was cleared' if review.overridden else ''}.")
            self.findings += [f.lines[0] for f in review.verified]
            text = review.text
        written: list[str] = []
        if a.writes_code:
            got = extract_files(text, self.run_dir / "code")
            for f in got.saved:
                print(f"  wrote {f.relative_to(self.run_dir)}")
            for bad in got.skipped:
                print(f"  Skipped unsafe path: {bad}")
            if not got.saved:
                text += "\n\n_(No files were saved: code blocks need a `File: path` line above them.)_"
                print(f"  Warning: no files saved from {a.name}'s reply ({got.unlabeled_blocks} unlabeled code blocks).")
            written = [f.relative_to(self.run_dir / "code").as_posix() for f in got.saved]
        self.record(agent_id, text)
        return written

    def check(self, coder_text: str, changed: list[str]) -> str:
        assert self.workspace is not None
        extract_files(coder_text, self.workspace)
        self.agent_files.update(changed)
        print("  Running checks...")
        self.checks_status, report = run_checks(self.workspace, runner=self.runner, changed=sorted(self.agent_files))
        print(f"  Checks: {self.checks_status}")
        self.record(CHECKS, f"Status: {self.checks_status}\n\n{report}")
        return report

    def work_coder(self, agent_id: str, position: int) -> str:
        """A coding step: write, check, and send the code back to its author while the checks fail."""
        a = AGENTS[agent_id]
        changed = self.finish(agent_id, *self.generate(agent_id, position))
        text = self.history[-1][1]
        if self.workspace is None:
            return text
        report = self.check(text, changed)
        repairs = 0
        if self.checks_status == "FAILED" and self.args.max_repairs:
            self.metrics.count("repair_runs")
            problem = first_problem(report)
            if problem:
                self.check_problems.append(problem)
        while self.checks_status == "FAILED" and repairs < self.args.max_repairs:
            repairs += 1
            print(f"  Checks failed; {a.name} fixes the code (attempt {repairs} of {self.args.max_repairs}).")
            changed = self.finish(agent_id, *self.generate(agent_id, position))
            text = self.history[-1][1]
            self.check(text, changed)
        if repairs and self.checks_status != "FAILED":
            self.metrics.count("repairs_succeeded")
        if self.checks_status == "FAILED" and self.args.max_repairs:
            print(f"  Checks still fail after {self.args.max_repairs} fix attempts. The release gate will block.")
        return text

    # ---------- the owner at the release gate ----------
    def send_comments_back(self, i: int, comments: str) -> bool:
        """Put the coder, a fresh review and QA in front of Relay again, with your comments in their history."""
        coder = next((aid for aid, _ in reversed(self.history) if aid in CODERS), None)
        if coder is None:
            return False
        self.record(OWNER, comments)
        again = [coder, "lens"] + ([SHIELD] if SHIELD in self.team else []) + ["probe"]
        self.team[i:i] = again
        self.metrics.count("owner_rounds")
        print(f"  Sent your comments to {AGENTS[coder].name}; review and QA will run again.")
        return True


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.repo and not args.repo.is_dir():
        ap.error(f"--repo {args.repo} is not a directory")
    if args.provider not in PROVIDERS:      # an AI_OFFICE_PROVIDER default is not checked by argparse
        ap.error(f"unknown provider '{args.provider}' (from AI_OFFICE_PROVIDER?). Choose one of: "
                 f"{', '.join(PROVIDERS)}")
    if args.sandbox == "docker" and not args.run_checks:
        ap.error("--sandbox only applies together with --run-checks")
    if args.sandbox == "docker" and not DockerRunner.available():
        ap.error("--sandbox docker needs Docker running. Start Docker Desktop, or leave --sandbox off.")
    if args.sandbox == "docker":
        try:
            DockerRunner.ensure_image(args.sandbox_image)
        except (subprocess.CalledProcessError, OSError) as e:
            ap.error(f"Could not build the sandbox image '{args.sandbox_image}': {e}")
    try:
        agent_models = parse_agent_models(args.agent_model)
    except ValueError as e:
        ap.error(str(e))
    company = args.company.read_text().strip() if args.company else DEFAULT_COMPANY
    main_model, planner_model = default_models(args.provider)
    model, planner_model = args.model or main_model, args.planner_model or planner_model
    try:
        base = build_provider(args.provider, args.base_url)
    except (ValueError, ImportError) as e:
        ap.error(str(e))
    except Exception as e:      # e.g. the Anthropic SDK complaining about a missing API key
        ap.error(f"Could not set up the {args.provider} provider: {e}")
    metrics = RunMetrics()
    client = RoutedProvider(MeteredProvider(base, metrics), agent_models)
    parallel = args.parallel if args.parallel else (1 if args.provider == "ollama" else 2)

    out = args.out.resolve()
    run_dir = unique_dir(out / f"{dt.date.today():%Y-%m-%d}-{slugify(args.task)}")
    run_dir.mkdir(parents=True)
    memory = None
    if not args.no_memory:
        memory = Memory(args.memory or out / (f"memory-{slugify(args.repo.resolve().name)}.json" if args.repo
                                              else "memory.json"))
        for lesson in args.remember:
            memory.add(lesson, "owner")
    lessons = memory.render() if memory else ""
    if args.run_checks:
        if args.sandbox == "docker":
            print("Checks run in a throwaway Docker container with no network access.\n")
        else:
            print("Checks will run code the agents wrote on this machine. Secrets are removed from its environment,\n"
                  "but use --sandbox docker, a container or a throwaway VM.\n")
    if lessons:
        print(f"Using {len(lessons.splitlines())} lesson(s) from earlier runs.\n")

    tree = build_context(args.repo, args.task)[0] if args.repo else ""
    print(f"Atlas is planning: {args.task}")
    try:
        meta = plan(client, company, args.task, tree, planner_model)
    except ProviderError as e:
        run_dir.rmdir()
        print(f"\nCould not start: {e}")
        return 1
    codebase = build_context(args.repo, f"{args.task} {meta['brief']}")[1] if args.repo else ""
    print(f"  {meta['kind']} · {meta['priority']} — {meta['brief']}")
    print(f"  Team: {' -> '.join(AGENTS[x].name for x in meta['team'])}\n")

    workspace = prepare_workspace(args.repo, run_dir) if args.run_checks else None
    runner = make_runner(args.sandbox, workspace, args.sandbox_image) if workspace is not None else None
    run = Run(args, client, metrics, run_dir, company, meta, codebase, model, memory, lessons, runner, workspace)
    team = run.team
    revised = False
    owner_rounds = 0
    outcome = "complete"
    i = 0

    try:
        while i < len(team):
            agent_id = team[i]
            a = AGENTS[agent_id]

            if agent_id == "relay":
                summary = gate_summary(run.history, run.checks_status)
                diff = unified_diff(run_dir / "code", args.repo)
                if diff:
                    (run_dir / "CHANGES.diff").write_text(diff)
                (run_dir / "GATE.md").write_text("# Release gate\n\n" + "\n".join(f"- {ln}" for ln in summary.lines())
                                                 + (f"\n- Changes: {summary_line(diff)}\n" if diff else "\n"))
                decision, comments = approve_release(args, summary, run_dir, diff, owner_rounds < MAX_OWNER_ROUNDS)
                if decision == "changes" and run.send_comments_back(i, comments):
                    owner_rounds += 1
                    continue
                if decision != "release":
                    outcome = "stopped at the release gate"
                    break

            batch = batch_at(team, i, parallel)
            if len(batch) > 1:
                names = ", ".join(AGENTS[x].name for x in batch)
                print(f"{names} are working at the same time...")
                with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                    futures = [pool.submit(run.generate, x, i) for x in batch]
                    results = [f.result() for f in futures]
                for x, (text, cut) in zip(batch, results, strict=True):
                    run.finish(x, text, cut)
                i += len(batch)
                continue

            print(f"{a.name} ({a.role}) is working...")
            if a.writes_code:
                text = run.work_coder(agent_id, i)
            else:
                run.finish(agent_id, *run.generate(agent_id, i))
                text = run.history[-1][1]

            if agent_id == "lens" and lens_verdict(text) == "CHANGES REQUESTED" and not revised:
                coder = next((aid for aid, _ in reversed(run.history) if aid in CODERS), None)
                if coder:
                    team[i + 1:i + 1] = [coder, "lens"]
                    revised = True
                    print(f"  Lens requested changes; back to {AGENTS[coder].name}.")
            i += 1
    except ProviderError as e:
        outcome = f"stopped, the model failed: {e}"
        print(f"\nStopped: {e}")

    gate = gate_summary(run.history, run.checks_status)
    learned = 0
    if memory:
        learned = memory.learn(run.findings, run.check_problems)
    summary_lines = [f"# {args.task}", "", f"- Outcome: {outcome}", f"- Type: {meta['kind']}",
                     f"- Priority: {meta['priority']}", f"- Brief: {meta['brief']}",
                     f"- Team: {' -> '.join(AGENTS[x].name for x in team)}", f"- Checks: {run.checks_status}", ""]
    summary_lines += [f"- [{'Automated checks' if aid == CHECKS else 'Your comments' if aid == OWNER else AGENTS[aid].name}]"
                      f"({n:02d}-{aid}.md)" for n, (aid, _) in enumerate(run.history, 1)]
    (run_dir / "README.md").write_text("\n".join(summary_lines) + "\n")
    snap = metrics.snapshot()
    (run_dir / METRICS_FILE).write_text(json.dumps({
        "task": args.task, "provider": args.provider, "model": model, "outcome": outcome, "kind": meta["kind"],
        "priority": meta["priority"], "team": team, "seconds": round(time.time() - metrics.started, 1),
        "checks": run.checks_status, "lens_verdict": gate.lens_verdict if "lens" in team else "NOT RUN",
        "qa": gate.qa, "security": gate.security, "blockers": gate.blockers, "lessons_learned": learned,
        "in_tokens": snap["in_tokens"], "out_tokens": snap["out_tokens"], "agents": snap["agents"],
        "models": snap["models"], "counters": snap["counters"],
        "files": sorted(run.agent_files) or sorted(p.relative_to(run_dir / "code").as_posix()
                                                   for p in (run_dir / "code").rglob("*") if p.is_file()),
    }, indent=2))
    print(f"\nRun {outcome}. Deliverables are in {run_dir}")
    if memory and learned:
        print(f"Remembered {learned} new lesson(s) in {memory.path}")
    return 0 if outcome == "complete" else 2 if outcome.startswith("stopped at") else 1


if __name__ == "__main__":
    sys.exit(main())
