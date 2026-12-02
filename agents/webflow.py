"""What the browser office gets on localhost, without changing the page.

The page builds each agent's prompt itself and calls the model through /api/sample. This sits in between:

- real automated checks (pytest, ruff, tsc, terraform) run on the code Byte, Pixel, Terra and Vault wrote, and their
  results are put in front of Lens, Shield and Probe, as the command line already does;
- code that fails its checks goes back to its author, a few times, before the page ever sees it;
- reviewers must back findings with evidence, and findings that do not are discarded;
- lessons from earlier work are added for the agents who write and judge code, and new ones are learned;
- replies that break the format the page depends on (File: blocks, VERDICT, QA) are asked for again;
- text streams to the page as it is written.
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from collections.abc import Callable
from pathlib import Path

from .checks import SANDBOX_IMAGE, make_runner, run_checks
from .memory import Memory, first_problem
from .pipeline import CODERS, MEMORY_READERS, correction_prompt, extract_files, reply_problem
from .review import verify_review
from .routing import agent_of_prompt

TOKENS = {"quick": 3000, "default": 6000, "complex": 8000}
CODER_TOKENS = 8000
CODER_SECTION_RE = re.compile(r"### (Byte|Pixel|Terra|Vault) \([^)\n]*\)\n(.*?)(?=\n\n### |\n\nYour job now:|\Z)", re.S)
CHECKED_BY = {"lens", "shield", "probe"}            # agents who should see real check results
REPLY_CHECKED = set(CODERS) | {"lens", "shield", "probe"}
EVIDENCE_RULE = ("\n\nEvidence rule: every [CRITICAL] or [MAJOR] finding must end with Evidence: \"an exact quote "
                 "copied from the code or the automated checks\", or Evidence: ABSENT \"name\" when something is "
                 "missing and that name appears nowhere. Findings without real evidence are discarded.")


def coder_texts(prompt: str) -> list[str]:
    """The latest reply of each coding agent in a prompt's 'work from teammates' section."""
    latest: dict[str, str] = {}
    for m in CODER_SECTION_RE.finditer(prompt):
        latest[m.group(1)] = m.group(2)
    return list(latest.values())


def insert_before(prompt: str, marker: str, block: str) -> str:
    i = prompt.find(marker)
    return prompt[:i] + block + prompt[i:] if i >= 0 else prompt + block


class WebFlow:
    def __init__(self, provider, model: str, planner_model: str, memory: Memory | None = None,
                 run_checks_enabled: bool = False, sandbox: str = "none", sandbox_image: str = SANDBOX_IMAGE,
                 max_repairs: int = 3, count: Callable[..., None] | None = None):
        self.provider, self.model, self.planner_model = provider, model, planner_model
        self.memory, self.run_checks_enabled = memory, run_checks_enabled
        self.sandbox, self.sandbox_image, self.max_repairs = sandbox, sandbox_image, max_repairs
        self.count = count or (lambda name, n=1: None)
        self._cache: dict[str, tuple[str, str]] = {}

    # ---------- model calls ----------
    def _ask(self, model: str, prompt, max_tokens: int, emit: Callable[[str], None] | None) -> tuple[str, bool]:
        if emit is not None and hasattr(self.provider, "stream"):
            return self.provider.stream(model, prompt, max_tokens, emit)
        text, cut = self.provider.complete(model, prompt, max_tokens)
        if emit is not None:
            emit(text)
        return text, cut

    # ---------- real checks ----------
    def check(self, texts: list[str]) -> tuple[str, str]:
        """Run the checks on the files in these replies. Results are remembered for identical code."""
        key = hashlib.sha256("\n\x00".join(texts).encode()).hexdigest()
        if key not in self._cache:
            with tempfile.TemporaryDirectory(prefix="ai-office-web-") as tmp:
                ws = Path(tmp).resolve()
                changed: list[str] = []
                for t in texts:
                    got = extract_files(t, ws)
                    changed += [f.relative_to(ws).as_posix() for f in got.saved]
                runner = make_runner(self.sandbox, ws, self.sandbox_image)
                self._cache[key] = run_checks(ws, runner=runner, changed=changed) if changed else (
                    "SKIPPED", "No files were saved: code blocks need a `File: path` line above them.")
            if len(self._cache) > 50:
                self._cache.pop(next(iter(self._cache)))
        return self._cache[key]

    # ---------- preparing the prompt ----------
    def prepare(self, agent: str | None, prompt: str) -> tuple[str, str]:
        """The prompt to send and the text a reviewer's evidence may quote."""
        corpus = ""
        if agent in MEMORY_READERS and self.memory:
            lessons = self.memory.render()
            if lessons:
                block = f"\n\nLessons learned from earlier work in this project. Apply them:\n{lessons}"
                prompt = insert_before(prompt, "\n\nTask: ", block)
        if agent in CHECKED_BY:
            texts = coder_texts(prompt)
            corpus = "\n".join(texts)
            if texts and self.run_checks_enabled:
                status, report = self.check(texts)
                corpus += "\n" + report
                prompt = insert_before(prompt, "\n\nYour job now:", f"\n\n### Automated checks\nStatus: {status}\n\n{report}")
        if agent in ("lens", "shield"):
            prompt += EVIDENCE_RULE
        return prompt, corpus

    # ---------- one request ----------
    def run(self, body: dict, emit: Callable[[str], None] | None = None) -> dict:
        tier = body.get("tier")
        tier = tier if isinstance(tier, str) and tier in TOKENS else "default"
        model = self.planner_model if tier == "quick" else self.model
        prompt = body.get("messages") or body.get("prompt")
        valid_turns = isinstance(prompt, list) and all(
            isinstance(m, dict) and isinstance(m.get("role"), str) and isinstance(m.get("content"), str)
            for m in prompt)
        if not (isinstance(prompt, str) and prompt) and not (valid_turns and prompt):
            raise ValueError("Send a prompt string or a list of {role, content} messages.")
        agent = agent_of_prompt(prompt)
        max_tokens = CODER_TOKENS if agent in CODERS else TOKENS[tier]

        if body.get("json"):
            return self._json(model, prompt, max_tokens)

        corpus = ""
        if isinstance(prompt, str):
            prompt, corpus = self.prepare(agent, prompt)
        text, cut = self._ask(model, prompt, max_tokens, emit)
        if agent in REPLY_CHECKED and isinstance(prompt, str):
            text, cut = self._postprocess(agent, prompt, corpus, text, cut, model, max_tokens, emit)
        return {"text": text, "truncated": cut}

    def _json(self, model: str, prompt, max_tokens: int) -> dict:
        from .office import parse_json      # imported here: office imports providers, not this module
        text, cut = self._ask(model, prompt, max_tokens, None)
        data = parse_json(text)
        if not data and isinstance(prompt, str):
            text, cut = self._ask(model, correction_prompt(prompt, "it was not a JSON object."), max_tokens, None)
            data = parse_json(text)
        if not data:
            raise ValueError("invalid_json")
        return {"json": data, "text": text, "truncated": cut}

    def _postprocess(self, agent: str, prompt: str, corpus: str, text: str, cut: bool, model: str, max_tokens: int,
                     emit) -> tuple[str, bool]:
        problem = None if cut else reply_problem(agent, text)
        if problem:
            self.count("format_retries")
            text, cut = self._ask(model, correction_prompt(prompt, problem), max_tokens, emit)

        if agent in CODERS and self.run_checks_enabled:
            status, report = self.check([text])
            repairs = 0
            if status == "FAILED" and self.max_repairs and self.memory and (lesson := first_problem(report)):
                self.memory.learn([], [lesson])
            while status == "FAILED" and repairs < self.max_repairs:
                repairs += 1
                again = (f"{prompt}\n\n---\nYour previous reply was run through automated checks and they failed:\n"
                         f"{report}\nFix every problem and write the complete reply again, in the same format.")
                text, cut = self._ask(model, again, max_tokens, emit)
                status, report = self.check([text])
            if repairs:
                self.count("repair_runs")
                if status != "FAILED":
                    self.count("repairs_succeeded")
            note = f" after {repairs} fix attempt{'s' if repairs != 1 else ''}" if repairs else ""
            text += f"\n\n_Automated checks: {status}{note}._"

        if agent in ("lens", "shield"):
            review = verify_review(text, corpus, "shield" if agent == "shield" else "lens")
            if review.dropped:
                self.count("evidence_dropped", len(review.dropped))
            if self.memory and review.verified:
                self.memory.learn([f.lines[0] for f in review.verified], [])
            text = review.text
        return text, cut
