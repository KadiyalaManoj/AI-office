"""Project memory: short lessons the office keeps between runs so it stops repeating mistakes.

Lessons come from three places: things you tell it (`--remember`), review findings that proved real
(evidence-checked), and the first-draft problems that automated checks caught. Repeats count, so the lessons
that keep coming back rise to the top, and a review finding is only used once it has shown up twice. The agents who write or judge code read the top few before each step.
Stored as plain JSON, so you can read, edit or delete it.
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

MAX_LESSONS = 40
MAX_TEXT = 220
SOURCE_WEIGHT = {"owner": 100, "review": 10, "checks": 5}
# A review finding is only a model's opinion, so it must come up in two runs before it steers the agents.
# Your own lessons and failures that real checks caught apply at once.
MIN_COUNT = {"review": 2}


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def clean_lesson(text: str) -> str:
    text = re.sub(r"^[\s*>\-\[\]A-Z ]*?(?:CRITICAL|MAJOR|MINOR)\]\s*", "", text.strip())     # drop [MAJOR]
    text = re.split(r"\s+(?:Fix|Evidence):", text, maxsplit=1)[0]
    text = re.sub(r"\s+", " ", text).strip(" -*.")
    return text[:MAX_TEXT]


class Memory:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def load(self) -> list[dict]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = data.get("lessons") if isinstance(data, dict) else None
        return [x for x in (items or []) if isinstance(x, dict) and isinstance(x.get("text"), str)]

    def _save(self, lessons: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"lessons": lessons}, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _rank(self, lesson: dict) -> float:
        return SOURCE_WEIGHT.get(lesson.get("source", ""), 1) * lesson.get("count", 1) + lesson.get("last", 0) / 1e10

    def add(self, text: str, source: str = "owner") -> bool:
        """Add a lesson, or count a repeat. Returns True when it is new."""
        text = clean_lesson(text) if source != "owner" else re.sub(r"\s+", " ", text).strip()[:MAX_TEXT]
        if len(text) < 8:
            return False
        with self._lock:
            lessons = self.load()
            existing = next((x for x in lessons if _key(x["text"]) == _key(text)), None)
            if existing:
                existing["count"] = existing.get("count", 1) + 1
                existing["last"] = time.time()
                if source == "owner":
                    existing["source"] = "owner"
            else:
                lessons.append({"text": text, "source": source, "count": 1, "last": time.time()})
            lessons.sort(key=self._rank, reverse=True)
            self._save(lessons[:MAX_LESSONS])
            return existing is None

    def forget(self, text: str) -> bool:
        with self._lock:
            lessons = self.load()
            kept = [x for x in lessons if _key(x["text"]) != _key(text)]
            if len(kept) == len(lessons):
                return False
            self._save(kept)
            return True

    def render(self, max_items: int = 8, max_chars: int = 1400) -> str:
        """The top lessons as bullet lines for a prompt, or an empty string."""
        out, used = [], 0
        active = [x for x in self.load() if x.get("count", 1) >= MIN_COUNT.get(x.get("source", ""), 1)]
        for lesson in sorted(active, key=self._rank, reverse=True)[:max_items]:
            line = f"- {lesson['text']}"
            if used + len(line) > max_chars:
                break
            out.append(line)
            used += len(line) + 1
        return "\n".join(out)

    def learn(self, findings: list[str], check_problems: list[str]) -> int:
        """Remember what this run showed. Returns how many lessons were new."""
        new = 0
        for f in findings:
            new += self.add(f"Reviewers flagged: {clean_lesson(f)}", "review")
        for p in check_problems:
            new += self.add(f"A first draft failed automated checks: {p}", "checks")
        return new


def first_problem(report: str) -> str:
    """One line describing what a failed check report complained about, with the first error it quoted."""
    lines = report.splitlines()
    for i, line in enumerate(lines):
        head = line.strip()
        if re.match(r"^(pytest|ruff|tsc|npm test|terraform [a-z]+(?: \(.+\))?): (failed|found|type errors|no tests)", head, re.I):
            detail = next((ln.strip()[1:].strip() for ln in lines[i + 1:] if re.match(r"^E\s{2,}\S", ln)), "")
            return (head.rstrip(".") + (f": {detail}" if detail else ""))[:200]
    return ""
