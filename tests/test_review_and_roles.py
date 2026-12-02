"""Evidence rules for reviews, the optional Shield security gate, and the new agents."""

import pytest

from agents.pipeline import (CODERS, GATES, MAX_TEAM, OWNER, PSEUDO_LABELS, gate_summary, history_text,
                             reply_problem, step_prompt, valid_team)
from agents.review import evidence_problem, security_status, split_findings, verify_review
from agents.roles import AGENTS

CODE = "def add(a, b):\n    return a - b\n\n\ndef total(items):\n    return sum(items)\n"
CHECKS = "pytest: failed (exit 1).\nE   assert 0 == 4"


def test_a_finding_that_quotes_real_code_is_verified():
    text = '[MAJOR] math: add subtracts. Fix: use +. Evidence: "return a - b"\nVERDICT: CHANGES REQUESTED'
    r = verify_review(text, CODE)
    assert len(r.verified) == 1 and not r.dropped and r.text == text and not r.overridden


def test_quotes_may_span_lines_and_ignore_spacing():
    text = '[MAJOR] x: y. Fix: z. Evidence: "def add(a, b): return a - b"\nVERDICT: CHANGES REQUESTED'
    assert verify_review(text, CODE).verified


def test_quotes_from_check_output_count():
    text = '[CRITICAL] tests: failing. Fix: z. Evidence: "assert 0 == 4"\nVERDICT: CHANGES REQUESTED'
    assert verify_review(text, CODE + CHECKS).verified


def test_an_invented_quote_is_discarded_and_a_verdict_resting_on_it_is_cleared():
    text = ('[CRITICAL] dup: code saved twice. Fix: dedupe. Evidence: "module_a imports module_b"\n'
            "VERDICT: CHANGES REQUESTED")
    r = verify_review(text, CODE)
    assert not r.verified and len(r.dropped) == 1 and r.overridden
    assert "[UNVERIFIED CRITICAL]" in r.text and "discarded: evidence not found" in r.text
    assert "VERDICT: APPROVE" in r.text and "CHANGES REQUESTED" not in r.text


def test_a_finding_with_no_evidence_at_all_is_discarded():
    r = verify_review("[MAJOR] vague: looks wrong. Fix: rewrite\nVERDICT: CHANGES REQUESTED", CODE)
    assert r.overridden and "no evidence given" in r.text


def test_one_real_finding_keeps_the_verdict_and_only_drops_the_invented_one():
    text = ('[MAJOR] real: bug. Fix: x. Evidence: "return a - b"\n'
            '[CRITICAL] fake: nope. Fix: y. Evidence: "nothing like this"\nVERDICT: CHANGES REQUESTED')
    r = verify_review(text, CODE)
    assert len(r.verified) == 1 and len(r.dropped) == 1 and not r.overridden
    assert r.text.rstrip().endswith("VERDICT: CHANGES REQUESTED")
    assert gate_summary([("lens", r.text)]).findings == ['[MAJOR] real: bug. Fix: x. Evidence: "return a - b"']


def test_absent_claims_hold_only_when_the_name_really_is_missing():
    ok = '[MAJOR] no auth: nothing checks users. Fix: add. Evidence: ABSENT "check_permission"\nVERDICT: CHANGES REQUESTED'
    assert verify_review(ok, CODE).verified
    lie = ok.replace("check_permission", "total")
    assert verify_review(lie, CODE).dropped


def test_tiny_quotes_prove_nothing():
    assert verify_review('[MAJOR] x: y. Evidence: "a"\nVERDICT: CHANGES REQUESTED', CODE).dropped


def test_minor_findings_are_never_checked_or_dropped():
    r = verify_review("[MINOR] style: naming. Fix: rename\nVERDICT: APPROVE", CODE)
    assert not r.dropped and not r.verified and r.text.endswith("APPROVE")


def test_findings_are_split_with_their_continuation_lines():
    text = "[MAJOR] a: b.\n  more detail\n[MINOR] c: d\nVERDICT: APPROVE"
    found = split_findings(text)
    assert [f.severity for f in found] == ["MAJOR", "MINOR"] and "more detail" in found[0].text


def test_evidence_problem_asks_for_a_field_only_on_blocking_findings():
    assert evidence_problem("[MAJOR] a: b. Fix: c") and evidence_problem("[CRITICAL] a: b")
    assert evidence_problem("[MINOR] a: b") is None and evidence_problem('[MAJOR] a. Evidence: "xxxxxx"') is None


def test_shield_blocked_with_only_invented_findings_becomes_a_pass():
    text = '[CRITICAL] secrets: key in code. Fix: x. Evidence: "API_KEY = abc"\nSECURITY: BLOCKED - leaked key'
    r = verify_review(text, CODE, kind="shield")
    assert r.overridden and security_status(r.text) == "PASS"
    real = verify_review(text.replace("API_KEY = abc", "return a - b"), CODE, kind="shield")
    assert security_status(real.text).startswith("BLOCKED")


def test_security_status():
    assert security_status("x\nSECURITY: PASS") == "PASS"
    assert security_status("SECURITY: BLOCKED - hardcoded key") == "BLOCKED - hardcoded key"
    assert security_status("nothing") == "NO STATUS" and security_status(None) == "NO STATUS"


def test_reply_formats_for_the_reviewers():
    assert reply_problem("lens", "[MAJOR] a: b\nVERDICT: CHANGES REQUESTED")        # no evidence
    assert reply_problem("lens", '[MAJOR] a. Evidence: "xxxxxx"\nVERDICT: CHANGES REQUESTED') is None
    assert reply_problem("lens", "fine") and reply_problem("lens", "VERDICT: APPROVE") is None
    assert reply_problem("shield", "all good") and reply_problem("shield", "SECURITY: PASS") is None


# ---------- team rules with Shield ----------

def gated(team):
    return team.index("lens") < team.index("probe") < team.index("relay")


def test_shield_sits_between_lens_and_probe_whatever_order_atlas_proposed():
    t = valid_team(["shield", "nova", "byte", "relay", "probe", "shield", "lens"], "feature")
    assert t == ["nova", "byte", "lens", "shield", "probe", "relay"]


def test_without_code_there_is_nothing_for_shield_to_review():
    assert "shield" not in valid_team(["nova", "shield", "quill"], "growth")


def test_the_team_without_shield_is_unchanged():
    assert valid_team(["nova", "byte"], "feature") == ["nova", "byte", *GATES]


def test_the_cap_still_keeps_every_gate_including_shield():
    t = valid_team(["nova", "iris", "forge", "pixel", "byte", "terra", "vault", "shield", "pulse", "quill",
                    "scribe", "echo"], "feature")
    assert len(t) <= MAX_TEAM and t[-1] != "shield" and gated(t) and "shield" in t
    assert all(c in t for c in ("pixel", "byte", "terra", "vault"))


def test_scribe_writes_docs_after_release():
    t = valid_team(["scribe", "byte", "nova"], "feature")
    assert t.index("scribe") > t.index("relay")


def test_gate_includes_security_only_when_shield_ran():
    plain = gate_summary([("lens", "VERDICT: APPROVE"), ("probe", "QA: READY")])
    assert plain.security == "" and not any("Security" in ln for ln in plain.lines())
    blocked = gate_summary([("lens", "VERDICT: APPROVE"), ("shield", "SECURITY: BLOCKED - key"),
                            ("probe", "QA: READY")])
    assert any(b.startswith("Shield: security BLOCKED") for b in blocked.blockers)
    assert "Security:     BLOCKED - key" in blocked.lines()
    ok = gate_summary([("lens", "VERDICT: APPROVE"), ("shield", "SECURITY: PASS"), ("probe", "QA: READY")])
    assert not ok.blockers and ok.security == "PASS"
    silent = gate_summary([("lens", "VERDICT: APPROVE"), ("shield", "I looked."), ("probe", "QA: READY")])
    assert any("did not give a security status" in b for b in silent.blockers)


def test_security_findings_show_at_the_gate():
    shield = '[MAJOR] injection: sql. Fix: bind. Evidence: "return a - b"\nSECURITY: BLOCKED - sql'
    g = gate_summary([("lens", "VERDICT: APPROVE"), ("shield", shield), ("probe", "QA: READY")])
    assert any(f.startswith("(security) [MAJOR] injection") for f in g.findings)


def test_new_agents_exist_and_vault_is_a_coder():
    for aid in ("shield", "scribe", "vault"):
        assert AGENTS[aid].job
    assert "vault" in CODERS and AGENTS["vault"].writes_code and not AGENTS["scribe"].writes_code


@pytest.mark.parametrize("agent", ["lens", "shield"])
def test_reviewers_are_told_the_evidence_rule(agent):
    assert "Evidence:" in AGENTS[agent].job and "ABSENT" in AGENTS[agent].job


def test_owner_comments_are_labelled_for_the_next_agent():
    assert OWNER in PSEUDO_LABELS
    text = history_text([("byte", "File: a.py"), (OWNER, "rename add to total")])
    assert "owner's review comments" in text and "rename add to total" in text


def test_lessons_reach_the_agents_who_write_and_judge_code():
    meta = {"kind": "feature", "priority": "P1", "brief": "b"}
    lessons = "- Always add type hints"
    for agent in ("byte", "lens", "nova", "shield"):
        team = [agent]
        assert "Always add type hints" in step_prompt("c", "t", meta, team, 0, [], "", lessons)
    assert "Lessons learned" not in step_prompt("c", "t", meta, ["byte"], 0, [], "", "")
    assert "Always add type hints" not in step_prompt("c", "t", meta, ["quill"], 0, [], "", lessons)
