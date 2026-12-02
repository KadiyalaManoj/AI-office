"""What the agents' code would change, as a unified diff you can read before you approve a release."""

from __future__ import annotations

import difflib
from pathlib import Path

MAX_DIFF_CHARS = 60_000


def _read(path: Path) -> list[str] | None:
    try:
        return path.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeDecodeError):
        return None


def unified_diff(code_dir: Path, repo: Path | None = None) -> str:
    """Diff each file in `code_dir` (what the agents wrote) against the same path in `repo`.

    Files that are not in the repository show as new. Without a repository everything is new.
    """
    code_dir = Path(code_dir)
    if not code_dir.is_dir():
        return ""
    chunks: list[str] = []
    for f in sorted(p for p in code_dir.rglob("*") if p.is_file()):
        rel = f.relative_to(code_dir).as_posix()
        new = _read(f)
        if new is None:
            continue
        old_path = (Path(repo) / rel) if repo else None
        old = _read(old_path) if old_path is not None and old_path.is_file() else None
        if old is not None and old == new:
            continue
        diff = difflib.unified_diff(old or [], new, fromfile=f"a/{rel}" if old is not None else "/dev/null",
                                    tofile=f"b/{rel}")
        text = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff)
        if text:
            chunks.append(text)
    out = "".join(chunks)
    if len(out) > MAX_DIFF_CHARS:
        out = out[:MAX_DIFF_CHARS] + "\n... (diff trimmed)\n"
    return out


def summary_line(diff: str) -> str:
    files = sum(1 for ln in diff.splitlines() if ln.startswith("+++ "))
    added = sum(1 for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff.splitlines() if ln.startswith("-") and not ln.startswith("---"))
    return f"{files} file{'s' if files != 1 else ''} changed, +{added} -{removed}"
