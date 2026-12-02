"""The integrated office: evidence checking, memory, the owner's comments, parallel agents, file reads,
Shield, per-agent models and the metrics each run writes."""

import json
import threading

import pytest
from test_office_run import CODE, FakeClient

import agents.office as office

GOOD = ("File: calc.py\n```python\ndef add(a, b):\n    return a + b\n```\n"
        "File: tests/test_calc.py\n```python\nfrom calc import add\n\n"
        "def test_add():\n    assert add(2, 2) == 4\n```\n")


def plan(team, kind="feature"):
    return json.dumps({"kind": kind, "priority": "P1", "brief": "Do it.", "team": team})


FEATURE = plan(["nova", "byte", "lens", "probe", "relay", "pulse"])
OK = {"Atlas": [FEATURE], "Byte": [CODE], "Lens": ["VERDICT: APPROVE"], "Probe": ["QA: READY"]}


class Recording(FakeClient):
    """FakeClient that also remembers which model each agent was asked on."""

    def __init__(self, replies):
        super().__init__(replies)
        self.models = []

    def create(self, model, max_tokens, messages):
        who = messages[0]["content"].split("You are ", 1)[1].split(",", 1)[0]
        self.models.append((who, model))
        return super().create(model, max_tokens, messages)


def go(monkeypatch, tmp_path, replies, *extra, tty=True, inputs=("y",), client=None, task="Add SSO login"):
    client = client or FakeClient(replies)
    monkeypatch.setattr(office.anthropic, "Anthropic", lambda: client)
    monkeypatch.setattr(office.sys.stdin, "isatty", lambda: tty)
    answers = iter(inputs)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    rc = office.main([task, "--out", str(tmp_path), *extra])
    run_dir = sorted(p for p in tmp_path.iterdir() if p.is_dir())[-1]
    return rc, client, run_dir


def order(client):
    return [who for who, _, _ in client.calls]


def prompts(client, who):
    return [p for w, p, _ in client.calls if w == who]


def metrics(run_dir):
    return json.loads((run_dir / "metrics.json").read_text())


# ---------- evidence ----------

def test_an_invented_review_finding_cannot_block_a_release(monkeypatch, tmp_path):
    fake = ('[CRITICAL] dup: the code is saved twice. Fix: dedupe. Evidence: "import module_b"\n'
            "VERDICT: CHANGES REQUESTED")
    rc, client, run_dir = go(monkeypatch, tmp_path, {**OK, "Lens": [fake]}, "--approve", tty=False)
    assert rc == 0 and order(client).count("Lens") == 1 and order(client).count("Byte") == 1
    lens = (run_dir / "03-lens.md").read_text()
    assert "[UNVERIFIED CRITICAL]" in lens and "VERDICT: APPROVE" in lens
    assert "Lens verdict: APPROVE" in (run_dir / "GATE.md").read_text()
    assert metrics(run_dir)["counters"]["evidence_dropped"] == 1


def test_a_finding_with_real_evidence_still_sends_the_code_back(monkeypatch, tmp_path):
    real = '[MAJOR] x: y. Fix: z. Evidence: "v100 = 100"\nVERDICT: CHANGES REQUESTED'
    rc, client, _ = go(monkeypatch, tmp_path, {**OK, "Lens": [real, "VERDICT: APPROVE"]}, "--approve", tty=False)
    assert rc == 0 and order(client) == ["Atlas", "Nova", "Byte", "Lens", "Byte", "Lens", "Probe", "Relay", "Pulse"]


def test_a_reviewer_who_gives_no_evidence_is_asked_once_more(monkeypatch, tmp_path):
    bare = "[MAJOR] x: y. Fix: z\nVERDICT: CHANGES REQUESTED"
    fixed = '[MAJOR] x: y. Fix: z. Evidence: "v100 = 100"\nVERDICT: CHANGES REQUESTED'
    rc, client, run_dir = go(monkeypatch, tmp_path, {**OK, "Lens": [bare, fixed, "VERDICT: APPROVE"]}, "--approve",
                             tty=False)
    assert order(client).count("Lens") == 3 and "Evidence:" in prompts(client, "Lens")[1]
    assert metrics(run_dir)["counters"]["format_retries"] == 1


# ---------- memory ----------

def test_a_review_finding_becomes_a_lesson_only_once_it_repeats(monkeypatch, tmp_path):
    real = '[MAJOR] x: validation is missing. Fix: z. Evidence: "v100 = 100"\nVERDICT: CHANGES REQUESTED'

    def fresh():                 # every run needs its own reply lists, because the fake model consumes them
        return {**OK, "Lens": [real, "VERDICT: APPROVE"]}

    go(monkeypatch, tmp_path, fresh(), "--approve", tty=False)
    saved = json.loads((tmp_path / "memory.json").read_text())["lessons"]
    assert any("validation is missing" in x["text"] and x["count"] == 1 for x in saved)      # remembered...
    _, client, _ = go(monkeypatch, tmp_path, fresh(), "--approve", tty=False)
    assert "validation is missing" not in prompts(client, "Byte")[0]                          # ...but one sighting is an opinion
    _, client, _ = go(monkeypatch, tmp_path, dict(OK), "--approve", tty=False)
    byte = prompts(client, "Byte")[0]
    assert "Lessons learned" in byte and "validation is missing" in byte                      # seen twice, so it now applies
    assert "Lessons learned" not in prompts(client, "Pulse")[0]


def test_remember_and_no_memory(monkeypatch, tmp_path):
    _, client, _ = go(monkeypatch, tmp_path, dict(OK), "--approve", "--remember", "Never use global state",
                      tty=False)
    assert all("Never use global state" in p for p in prompts(client, "Nova") + prompts(client, "Byte"))
    _, client, _ = go(monkeypatch, tmp_path, dict(OK), "--approve", "--no-memory", tty=False)
    assert "Never use global state" not in prompts(client, "Byte")[0]


def test_failed_first_drafts_are_remembered(monkeypatch, tmp_path):
    bad = GOOD.replace("return a + b", "return a - b")
    go(monkeypatch, tmp_path, {**OK, "Byte": [bad, GOOD]}, "--approve", "--run-checks", tty=False)
    saved = json.loads((tmp_path / "memory.json").read_text())["lessons"]
    assert any("failed automated checks" in x["text"] and "pytest" in x["text"] for x in saved)


def test_memory_is_kept_per_repository(monkeypatch, tmp_path):
    repo = tmp_path / "my-service"
    repo.mkdir()
    (repo / "README.md").write_text("# x\n")
    out = tmp_path / "out"
    go(monkeypatch, out, dict(OK), "--approve", "--repo", str(repo), "--remember", "Use pytest fixtures", tty=False)
    assert (out / "memory-my-service.json").exists() and not (out / "memory.json").exists()


# ---------- the owner at the release gate ----------

def test_comments_at_the_gate_go_back_to_the_author_and_through_review_again(monkeypatch, tmp_path):
    rc, client, run_dir = go(monkeypatch, tmp_path, dict(OK), inputs=("c", "Rename add to total", "y"))
    assert rc == 0
    assert order(client) == ["Atlas", "Nova", "Byte", "Lens", "Probe", "Byte", "Lens", "Probe", "Relay", "Pulse"]
    second_byte = prompts(client, "Byte")[1]
    assert "Rename add to total" in second_byte and "owner's review comments" in second_byte
    assert "Rename add to total" in (run_dir / "05-owner.md").read_text()
    assert metrics(run_dir)["counters"]["owner_rounds"] == 1


def test_owner_comments_are_limited_to_two_rounds(monkeypatch, tmp_path):
    inputs = ("c", "one", "c", "two", "c", "y")           # the third "c" is refused, then "y" stops (not approved)
    rc, client, _ = go(monkeypatch, tmp_path, dict(OK), inputs=inputs)
    assert order(client).count("Byte") == 3 and rc == 2


def test_the_diff_can_be_read_at_the_gate(monkeypatch, tmp_path, capsys):
    rc, _, run_dir = go(monkeypatch, tmp_path, dict(OK), inputs=("d", "y"))
    out = capsys.readouterr().out
    assert rc == 0 and "+v0 = 0" in out and "1 file changed" in out
    assert "103 more lines in CHANGES.diff" in out and "+v399 = 399" not in out      # only the first 300 lines
    diff = (run_dir / "CHANGES.diff").read_text()
    assert diff.startswith("--- /dev/null") and "+v399 = 399" in diff                # the file has all of it
    assert "Changes: 1 file changed" in (run_dir / "GATE.md").read_text()


def test_blockers_still_need_the_typed_word_even_with_the_new_options(monkeypatch, tmp_path):
    replies = {**OK, "Lens": ["VERDICT: CHANGES REQUESTED"]}
    rc, client, _ = go(monkeypatch, tmp_path, replies, inputs=("d", "y"))
    assert rc == 2 and "Relay" not in order(client)
    rc, client, _ = go(monkeypatch, tmp_path / "b", replies, inputs=("RELEASE",))
    assert rc == 0 and "Relay" in order(client)


# ---------- parallel agents ----------

def test_independent_agents_really_run_at_the_same_time(monkeypatch, tmp_path):
    barrier = threading.Barrier(2, timeout=10)

    class Concurrent(FakeClient):
        def create(self, model, max_tokens, messages):
            who = messages[0]["content"].split("You are ", 1)[1].split(",", 1)[0]
            if who in ("Nova", "Iris"):
                barrier.wait()          # only passes if both are inside create() together
            return super().create(model, max_tokens, messages)

    replies = {**OK, "Atlas": [plan(["nova", "iris", "byte", "lens", "probe", "relay"])]}
    rc, client, run_dir = go(monkeypatch, tmp_path, replies, "--approve", tty=False, client=Concurrent(replies))
    assert rc == 0
    assert [p.name for p in sorted(run_dir.glob("0[12]-*.md"))] == ["01-nova.md", "02-iris.md"]      # team order


def test_one_at_a_time_when_asked_and_by_default_for_local_models(monkeypatch, tmp_path):
    replies = {**OK, "Atlas": [plan(["nova", "iris", "byte", "lens", "probe", "relay", "pulse", "quill"])]}
    _, client, _ = go(monkeypatch, tmp_path, replies, "--approve", "--parallel", "1", tty=False)
    assert order(client) == ["Atlas", "Nova", "Iris", "Byte", "Lens", "Probe", "Relay", "Pulse", "Quill"]
    assert office.batch_at(["nova", "iris", "forge"], 0, 2) == ["nova", "iris"]
    assert office.batch_at(["nova", "iris", "forge"], 0, 1) == ["nova"]
    assert office.batch_at(["pulse", "quill", "scribe", "echo"], 0, 3) == ["pulse", "quill", "scribe"]
    assert office.batch_at(["forge", "iris"], 0, 3) == ["forge"]
    assert office.batch_at(["nova", "forge", "iris"], 0, 3) == ["nova"]


def test_ollama_defaults_to_one_at_a_time(monkeypatch, tmp_path):
    seen = {}

    class Local:
        name = "ollama"

        def complete(self, model, prompt, max_tokens=3000):
            seen.setdefault("threads", set()).add(threading.current_thread().name)
            if "You are Atlas," in prompt:
                return plan(["nova", "iris"], "growth"), False
            return "text", False

    monkeypatch.setattr(office, "build_provider", lambda name, base_url=None: Local())
    assert office.main(["Launch", "--provider", "ollama", "--out", str(tmp_path)]) == 0
    assert seen["threads"] == {threading.current_thread().name}


# ---------- reading files on demand ----------

def test_an_agent_can_ask_to_read_files_and_secrets_stay_out_of_reach(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    (repo / "billing").mkdir(parents=True)
    (repo / "billing/invoice.py").write_text("def total_invoice(lines):\n    return sum(lines)\n")
    (repo / ".env").write_text("SECRET=hunter2\n")
    replies = {**OK, "Atlas": [plan(["forge", "byte", "lens", "probe", "relay"])],
               "Forge": ["READ: billing/invoice.py\nREAD: .env\nREAD: ../../etc/passwd", "Design done."]}
    rc, client, run_dir = go(monkeypatch, tmp_path / "out", replies, "--approve", "--repo", str(repo), tty=False)
    assert rc == 0 and order(client).count("Forge") == 2
    second = prompts(client, "Forge")[1]
    assert "Files you asked for" in second and "def total_invoice" in second
    assert "hunter2" not in second and "Not available: .env, ../../etc/passwd" in second
    assert "Design done." in (run_dir / "01-forge.md").read_text()
    assert metrics(run_dir)["counters"]["file_reads"] == 1


def test_an_agent_that_keeps_asking_must_eventually_answer(monkeypatch, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1\n")
    replies = {**OK, "Atlas": [plan(["forge", "byte", "lens", "probe", "relay"])], "Forge": ["READ: a.py"]}
    rc, client, run_dir = go(monkeypatch, tmp_path / "out", replies, "--approve", "--repo", str(repo), tty=False)
    assert order(client).count("Forge") == 1 + office.MAX_READ_ROUNDS and rc == 0


def test_read_requests_are_ignored_without_a_repository(monkeypatch, tmp_path):
    replies = {**OK, "Atlas": [plan(["forge", "byte", "lens", "probe", "relay"])], "Forge": ["READ: a.py"]}
    _, client, run_dir = go(monkeypatch, tmp_path, replies, "--approve", tty=False)
    assert order(client).count("Forge") == 1 and "READ: a.py" in (run_dir / "01-forge.md").read_text()


# ---------- Shield and Vault ----------

SHIELD_TEAM = plan(["nova", "byte", "shield", "lens", "probe", "relay"])


def test_shield_reviews_after_lens_and_a_real_block_stops_the_release(monkeypatch, tmp_path):
    block = '[MAJOR] sql: unsafe. Fix: bind. Evidence: "v100 = 100"\nSECURITY: BLOCKED - unsafe query'
    replies = {**OK, "Atlas": [SHIELD_TEAM], "Shield": [block]}
    rc, client, run_dir = go(monkeypatch, tmp_path, replies, "--approve", tty=False)
    assert rc == 2 and order(client) == ["Atlas", "Nova", "Byte", "Lens", "Shield", "Probe"]
    gate = (run_dir / "GATE.md").read_text()
    assert "Security:     BLOCKED - unsafe query" in gate and "Shield: security BLOCKED" in gate


def test_an_invented_security_block_is_cleared_and_a_pass_releases(monkeypatch, tmp_path):
    fake = '[CRITICAL] key: leaked. Fix: rotate. Evidence: "AWS_SECRET = abc"\nSECURITY: BLOCKED - leaked key'
    replies = {**OK, "Atlas": [SHIELD_TEAM], "Shield": [fake]}
    rc, _, run_dir = go(monkeypatch, tmp_path, replies, "--approve", tty=False)
    assert rc == 0 and "Security:     PASS" in (run_dir / "GATE.md").read_text()


def test_vault_writes_migration_files_like_any_coder(monkeypatch, tmp_path):
    sql = ("File: migrations/001_users.up.sql\n```sql\nCREATE TABLE users (id INT);\n```\n"
           "File: migrations/001_users.down.sql\n```sql\nDROP TABLE users;\n```\n")
    replies = {**OK, "Atlas": [plan(["vault", "lens", "probe", "relay"])], "Vault": [sql]}
    rc, client, run_dir = go(monkeypatch, tmp_path, replies, "--approve", tty=False)
    assert rc == 0 and (run_dir / "code/migrations/001_users.down.sql").read_text().startswith("DROP TABLE")
    assert "Lens" in order(client) and order(client).index("Vault") < order(client).index("Lens")


# ---------- models and metrics ----------

def test_each_agent_can_use_its_own_model(monkeypatch, tmp_path):
    client = Recording(dict(OK))
    go(monkeypatch, tmp_path, dict(OK), "--approve", "--model", "small", "--planner-model", "plan-model",
       "--agent-model", "byte=big", "--agent-model", "lens=mid", tty=False, client=client)
    used = dict(client.models)
    assert used == {"Atlas": "plan-model", "Nova": "small", "Byte": "big", "Lens": "mid", "Probe": "small",
                    "Relay": "small", "Pulse": "small"}


def test_a_bad_agent_model_is_a_usage_error(monkeypatch, tmp_path):
    for bad in ("byte", "nobody=x"):
        with pytest.raises(SystemExit):
            office.main(["task", "--agent-model", bad, "--out", str(tmp_path)])
    assert not any(tmp_path.iterdir())


def test_every_run_writes_metrics(monkeypatch, tmp_path):
    _, _, run_dir = go(monkeypatch, tmp_path, dict(OK), "--approve", tty=False)
    m = metrics(run_dir)
    assert m["outcome"] == "complete" and m["kind"] == "feature" and m["lens_verdict"] == "APPROVE"
    assert m["agents"]["byte"]["calls"] == 1 and m["agents"]["atlas"]["calls"] == 1
    assert m["in_tokens"] > 0 and m["out_tokens"] > 0 and m["seconds"] >= 0
    assert m["team"][0] == "nova" and m["files"] == ["app/sso.py"]


def test_metrics_say_when_a_run_stopped_at_the_gate(monkeypatch, tmp_path):
    _, _, run_dir = go(monkeypatch, tmp_path, dict(OK), tty=False)
    m = metrics(run_dir)
    assert m["outcome"] == "stopped at the release gate" and m["lens_verdict"] == "APPROVE"


def test_the_history_command_reads_what_runs_wrote(monkeypatch, tmp_path, capsys):
    from agents import metrics as metrics_module
    go(monkeypatch, tmp_path, dict(OK), "--approve", tty=False)
    assert metrics_module.main(["--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "Runs: 1" in out and "byte" in out
