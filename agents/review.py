"""Evidence rules for reviewers: a CRITICAL or MAJOR finding only counts if it points at something real.

A finding carries one `Evidence:` field. Either a quote copied from the code or the check output
(`Evidence: "return a - b"`), or a claim that something is missing (`Evidence: ABSENT "validate_token"`),
which holds only if that text really appears nowhere. Findings that fail are relabelled UNVERIFIED, so they
are shown but never block a release. Small local models invent plausible problems; this is what stops them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

FINDING_RE = re.compile(r"^[\s*>-]*\[(CRITICAL|MAJOR|MINOR)\]", re.I)
VERDICT_RE = re.compile(r"^[\s*>-]*VERDICT:", re.I)
EVIDENCE_RE = re.compile(r"Evidence:\s*(ABSENT\s+)?[\"'`\u201c\u2018](.+?)[\"'`\u201d\u2019](?=\s|[.,;)]|$)", re.I | re.S)
HAS_EVIDENCE_RE = re.compile(r"Evidence:", re.I)
BLOCKING = ("CRITICAL", "MAJOR")
MIN_QUOTE = 5      # shorter quotes match too easily to prove anything


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


@dataclass
class Finding:
    severity: str
    lines: list[str]
    status: str = "unchecked"          # verified, unverified, missing-evidence or unchecked (MINOR)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass
class Review:
    text: str
    verified: list[Finding] = field(default_factory=list)
    dropped: list[Finding] = field(default_factory=list)
    overridden: bool = False


def split_findings(text: str) -> list[Finding]:
    """Each finding is its [SEVERITY] line plus the lines under it, up to the next finding or the verdict."""
    out: list[Finding] = []
    for line in (text or "").splitlines():
        m = FINDING_RE.match(line)
        if m:
            out.append(Finding(m.group(1).upper(), [line]))
        elif out and not VERDICT_RE.match(line) and line.strip():
            out[-1].lines.append(line)
        elif VERDICT_RE.match(line):
            break
    return out


def _check(finding: Finding, corpus: str) -> bool:
    haystack = _norm(corpus).lower()
    m = EVIDENCE_RE.search(finding.text)
    if not m:
        return False
    quote = _norm(m.group(2))
    if len(quote) < MIN_QUOTE:
        return False
    return (quote.lower() not in haystack) if m.group(1) else (quote.lower() in haystack)


def evidence_problem(text: str) -> str | None:
    """Reply-format check: every CRITICAL/MAJOR finding must have an Evidence field at all."""
    bare = [f for f in split_findings(text) if f.severity in BLOCKING and not HAS_EVIDENCE_RE.search(f.text)]
    if not bare:
        return None
    return ("every [CRITICAL] and [MAJOR] finding needs an `Evidence:` field with a quote copied exactly from "
            "the code or check output, like Evidence: \"return a - b\", or Evidence: ABSENT \"name\" when "
            "something is missing and that name appears nowhere. Findings without real evidence are discarded.")


def verify_review(text: str, corpus: str, kind: str = "lens") -> Review:
    """Relabel CRITICAL/MAJOR findings whose evidence is not real, and clear a verdict that rested only on them."""
    findings = split_findings(text)
    review = Review(text=text)
    if not findings:
        return review
    for f in findings:
        if f.severity not in BLOCKING:
            continue
        if _check(f, corpus):
            f.status = "verified"
            review.verified.append(f)
        else:
            f.status = "unverified" if HAS_EVIDENCE_RE.search(f.text) else "missing-evidence"
            review.dropped.append(f)
    if not review.dropped:
        return review

    lines = text.splitlines()
    for f in review.dropped:
        first = f.lines[0]
        relabelled = re.sub(r"\[(CRITICAL|MAJOR)\]", lambda m: f"[UNVERIFIED {m.group(1)}]", first, count=1, flags=re.I)
        why = "no evidence given" if f.status == "missing-evidence" else "evidence not found in the code"
        for i, line in enumerate(lines):
            if line == first:
                lines[i] = relabelled + f" (discarded: {why})"
                break
    out = "\n".join(lines)

    if kind == "shield":
        status = re.search(r"SECURITY:\s*BLOCKED[^\n]*", out, re.I)
        if status and not review.verified:
            out = out[:status.start()] + "SECURITY: PASS" + out[status.end():]
            review.overridden = True
    else:
        verdict = re.search(r"VERDICT:\s*(APPROVE|CHANGES\s+REQUESTED)", out, re.I)
        if verdict and re.match(r"CHANGES", verdict.group(1), re.I) and not review.verified:
            out = out[:verdict.start()] + "VERDICT: APPROVE" + out[verdict.end():]
            review.overridden = True
    if review.overridden:
        out += ("\n\n_The office changed this result to a pass: every blocking finding failed the evidence "
                "check, so none could be shown to be real._")
    review.text = out
    return review


def security_status(text: str | None) -> str:
    """`PASS`, `BLOCKED - reason` or `NO STATUS` from Shield's final line."""
    found = re.findall(r"SECURITY:\s*(PASS|BLOCKED[^\n]*)", text or "", re.I)
    return found[-1].strip() if found else "NO STATUS"
