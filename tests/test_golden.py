"""The golden-task regression set: scoring, comparing with a baseline, and real runs through the office."""

import json
from pathlib import Path

import pytest
from test_office_run import FakeClient

import agents.golden as golden
import agents.office as office

GOOD = ("File: calc.py\n```python\ndef add(a, b):\n    return a + b\n```\n"
        "File: tests/test_calc.py\n```python\nfrom calc import add\n\n"
        "def test_add():\n    assert add(2, 2) == 4\n```\n")
BAD = GOOD.replace("return a + b", "return a - b")
CODE_PLAN = json.dumps({"kind": "feature", "priority": "P2", "brief": "b", "team": ["byte"]})
POST_PLAN = json.dumps({"kind": "growth", "priority": "P2", "brief": "b", "team": ["quill"]})
TASKS = [{"id": "add", "task": "Add an add function",
          "expect": {"contains": ["def add"], "files": ["*.py"], "checks": "PASSED"}},
         {"id": "post", "task": "Write the launch post", "expect": {"no_code": True}}]


def fake(monkeypatch, byte=GOOD):
    client = FakeClient({"Atlas": [CODE_PLAN, POST_PLAN], "Byte": [byte], "Lens": ["VERDICT: APPROVE"],
                         "Probe": ["QA: READY"], "Quill": ["A launch post."]})
    monkeypatch.setattr(office.anthropic, "Anthropic", lambda: client)
    return client


def tasks_file(tmp_path, tasks=TASKS):
    f = tmp_path / "tasks.json"
    f.write_text(json.dumps(tasks))
    return f


# ---------- the built-in set ----------

def test_the_built_in_tasks_are_valid_and_cover_code_infra_and_writing():
    tasks = golden.load_tasks()
    assert len(tasks) >= 5 and len({t["id"] for t in tasks}) == len(tasks)
    assert any(t["expect"].get("no_code") for t in tasks) and any("*.tf" in t["expect"].get("files", []) for t in tasks)
    assert all(t["task"] and t["expect"] for t in tasks)


def test_loading_validates_and_filters(tmp_path):
    assert [t["id"] for t in golden.load_tasks(only={"slugify"})] == ["slugify"]
    with pytest.raises(ValueError, match="Unknown golden task"):
        golden.load_tasks(only={"nope"})
    with pytest.raises(ValueError, match="needs an id"):
        golden.load_tasks(tasks_file(tmp_path, [{"id": "x"}]))


# ---------- scoring ----------

GOOD_METRICS = {"outcome": "complete", "checks": "PASSED", "counters": {}}


def test_a_perfect_run_meets_every_criterion():
    r = golden.score_run(TASKS[0], 0, GOOD_METRICS, {"calc.py": "def add(a, b): pass", "tests/t.py": "x"})
    assert r == {"ran": True, "released": True, "checks": True, "formats": True, "files": True, "contains": True}


def test_each_way_a_run_can_fall_short_is_its_own_criterion():
    files = {"calc.py": "def add(a, b): pass"}
    assert golden.score_run(TASKS[0], 1, {"outcome": "stopped, the model failed: x"}, {})["ran"] is False
    assert golden.score_run(TASKS[0], 2, {**GOOD_METRICS, "outcome": "stopped at the release gate"}, files)["released"] is False
    assert golden.score_run(TASKS[0], 0, {**GOOD_METRICS, "checks": "FAILED"}, files)["checks"] is False
    assert golden.score_run(TASKS[0], 0, {**GOOD_METRICS, "checks": "SKIPPED"}, files)["checks"] is False      # PASSED required
    assert golden.score_run(TASKS[0], 0, {**GOOD_METRICS, "counters": {"format_retries": 1}}, files)["formats"] is False
    assert golden.score_run(TASKS[0], 0, GOOD_METRICS, {"other.py": "x"})["contains"] is False
    assert golden.score_run(TASKS[0], 0, GOOD_METRICS, {"readme.md": "def add"})["files"] is False


def test_a_run_that_left_no_results_earns_nothing():
    assert not any(golden.score_run(TASKS[0], 2, {}, {}).values())
    assert not any(golden.score_run({"expect": {}}, 1, {}, {}).values())


def test_criteria_a_task_does_not_ask_for_are_not_scored():
    r = golden.score_run({"expect": {}}, 0, {"outcome": "complete", "checks": "NOT RUN"}, {})
    assert set(r) == {"ran", "released", "checks", "formats"} and all(r.values())
    assert golden.score_run(TASKS[1], 0, {"outcome": "complete"}, {"x.py": "y"})["files"] is False
    assert golden.score_run(TASKS[1], 0, {"outcome": "complete"}, {})["files"] is True
    assert golden.score_run({"expect": {"checks": "PASSED"}}, 0, {"outcome": "complete", "checks": "NOT RUN"}, {})["checks"] is False


def test_file_patterns_match_names_and_paths():
    t = {"expect": {"files": ["*.tf"]}}
    assert golden.score_run(t, 0, {}, {"infra/main.tf": "x"})["files"] is True
    assert golden.score_run(t, 0, {}, {"main.py": "x"})["files"] is False


# ---------- comparing ----------

def result(**tasks):
    return {"average": 0.5, "tasks": {k: {"score": v[0], "criteria": v[1]} for k, v in tasks.items()}}


def test_regressions_and_improvements_are_named():
    base = result(a=(1.0, {"ran": True, "checks": True}), b=(0.5, {"ran": True, "checks": False}))
    now = result(a=(0.5, {"ran": True, "checks": False}), b=(1.0, {"ran": True, "checks": True}))
    regressions, improvements = golden.compare(base, now)
    assert regressions == ["a: checks used to pass and now fails"] and improvements == ["b: checks now passes"]


def test_a_lower_score_with_no_criterion_change_is_still_a_regression_and_new_tasks_are_ignored():
    base = result(a=(1.0, {}))
    regressions, _ = golden.compare(base, result(a=(0.8, {}), brand_new=(0.1, {"ran": False})))
    assert regressions == ["a: score fell from 100% to 80%"]
    assert golden.compare(base, result(a=(1.0, {}))) == ([], [])


# ---------- real runs through the office ----------

def test_a_good_model_passes_every_criterion(monkeypatch, tmp_path, capsys):
    fake(monkeypatch)
    rc = golden.main(["--tasks", str(tasks_file(tmp_path)), "--out", str(tmp_path / "g"), "--", "--run-checks"])
    out = capsys.readouterr().out
    assert rc == 0 and "add" in out and "post" in out and "Average" in out and "100%" in out
    runs = sorted((tmp_path / "g").iterdir())
    assert len(runs) == 2 and not (tmp_path / "g/memory.json").exists()          # memory is off, so runs stay comparable


def test_a_degraded_model_is_flagged_against_the_saved_baseline(monkeypatch, tmp_path, capsys):
    fake(monkeypatch)
    base = tmp_path / "baseline.json"
    assert golden.main(["--tasks", str(tasks_file(tmp_path)), "--out", str(tmp_path / "g1"),
                        "--save-baseline", str(base), "--", "--run-checks"]) == 0
    saved = json.loads(base.read_text())
    assert saved["average"] == 1.0 and saved["tasks"]["add"]["criteria"]["checks"] is True

    fake(monkeypatch, byte=BAD)
    rc = golden.main(["--tasks", str(tasks_file(tmp_path)), "--out", str(tmp_path / "g2"),
                      "--compare", str(base), "--", "--run-checks", "--max-repairs", "0"])
    out = capsys.readouterr().out
    assert rc == 1 and "WORSE:  add: checks used to pass and now fails" in out
    assert "better:" not in out


def test_comparing_a_run_with_itself_reports_no_regressions(monkeypatch, tmp_path, capsys):
    fake(monkeypatch)
    base = tmp_path / "b.json"
    golden.main(["--tasks", str(tasks_file(tmp_path)), "--out", str(tmp_path / "g1"), "--save-baseline", str(base),
                 "--", "--run-checks"])
    fake(monkeypatch)
    rc = golden.main(["--tasks", str(tasks_file(tmp_path)), "--out", str(tmp_path / "g2"), "--compare", str(base),
                      "--", "--run-checks"])
    assert rc == 0 and "No regressions." in capsys.readouterr().out


def test_a_task_whose_office_run_fails_is_scored_not_fatal(tmp_path, capsys):
    def broken(argv):
        raise SystemExit(2)          # e.g. a bad flag inside the office

    rc = golden.main(["--tasks", str(tasks_file(tmp_path, TASKS[:1])), "--out", str(tmp_path / "g")],
                     run_office=broken)
    out = capsys.readouterr().out
    assert rc == 0 and "add                  0%" in out and "ran=FAIL" in out and "formats=FAIL" in out


def test_only_filters_tasks_and_approve_is_refused(monkeypatch, tmp_path, capsys):
    fake(monkeypatch)
    golden.main(["--tasks", str(tasks_file(tmp_path)), "--only", "post", "--out", str(tmp_path / "g")])
    assert len(list((tmp_path / "g").iterdir())) == 1
    with pytest.raises(SystemExit):
        golden.main(["--tasks", str(tasks_file(tmp_path)), "--", "--approve"])
    with pytest.raises(SystemExit):
        golden.main(["--tasks", str(tmp_path / "missing.json")])


def test_the_files_a_run_wrote_are_collected(tmp_path):
    code = tmp_path / "code/app"
    code.mkdir(parents=True)
    (code / "a.py").write_text("x = 1")
    (code / "bin.dat").write_bytes(b"\xff\xfe\x00")
    assert golden.collect_files(tmp_path) == {"app/a.py": "x = 1"}
    assert golden.collect_files(None) == {} and golden.collect_files(Path("/nonexistent")) == {}
