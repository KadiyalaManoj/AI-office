"""Per-agent models, run metrics and history, project memory, the diff view and on-demand file reads."""

import io
import json
import threading
import urllib.error

import pytest

from agents.codebase import READ_HINT, read_files, read_requests
from agents.diffview import summary_line, unified_diff
from agents.memory import Memory, clean_lesson, first_problem
from agents.metrics import (MeteredProvider, RunMetrics, aggregate, load_runs, render_html, render_text)
from agents.providers import (AnthropicProvider, OllamaProvider, OpenAICompatProvider, ProviderError,
                              RetryingProvider, display_text)
from agents.routing import RoutedProvider, agent_of_prompt, parse_agent_models


# ---------- routing ----------

def test_agent_is_read_from_the_prompt():
    assert agent_of_prompt("You are Byte, the Backend developer agent") == "byte"
    assert agent_of_prompt("  You are Lens, the Code reviewer") == "lens"
    assert agent_of_prompt([{"role": "user", "content": "You are Atlas, the CEO"}]) == "atlas"
    assert agent_of_prompt("You are Nobody, x") is None and agent_of_prompt("Hello") is None
    assert agent_of_prompt([{"role": "assistant", "content": "You are Byte, x"}]) is None


def test_agent_model_specs(monkeypatch):
    monkeypatch.setenv("AI_OFFICE_AGENT_MODELS", "byte=small,lens=mid")
    assert parse_agent_models(["byte=big", "echo = tiny"]) == {"byte": "big", "lens": "mid", "echo": "tiny"}
    assert parse_agent_models(["pixel=a,terra=b"], env="") == {"pixel": "a", "terra": "b"}
    for bad in ("byte", "byte=", "nobody=x"):
        with pytest.raises(ValueError):
            parse_agent_models([bad], env="")


class Echoing:
    name = "echo"

    def __init__(self):
        self.models = []

    def complete(self, model, prompt, max_tokens=3000):
        self.models.append(model)
        return "text", False

    def stream(self, model, prompt, max_tokens, on_text):
        self.models.append(model)
        on_text("t")
        return "t", False


def test_routed_provider_overrides_only_the_named_agents():
    inner = Echoing()
    p = RoutedProvider(inner, {"byte": "big"})
    p.complete("small", "You are Byte, x")
    p.complete("small", "You are Lens, x")
    p.complete("small", "not an agent prompt")
    p.stream("small", "You are Byte, x", 10, lambda t: None)
    assert inner.models == ["big", "small", "small", "big"] and p.name == "echo"


# ---------- metrics ----------

def test_metered_provider_records_agent_model_time_and_size():
    m = RunMetrics()
    p = MeteredProvider(Echoing(), m)
    p.complete("m1", "You are Byte, write code", 100)
    p.stream("m2", [{"role": "user", "content": "You are Lens, review"}], 100, lambda t: None)

    class Boom(Echoing):
        def complete(self, *a, **k):
            raise ProviderError("down")

    with pytest.raises(ProviderError):
        MeteredProvider(Boom(), m).complete("m1", "You are Byte, x")
    snap = m.snapshot()
    assert snap["calls"] == 3 and snap["agents"]["byte"]["calls"] == 2 and snap["agents"]["byte"]["failed"] == 1
    assert set(snap["models"]) == {"m1", "m2"} and snap["agents"]["lens"]["calls"] == 1
    assert snap["agents"]["byte"]["in_tokens"] > 0


def test_metrics_are_thread_safe():
    m = RunMetrics()
    p = MeteredProvider(Echoing(), m)
    threads = [threading.Thread(target=lambda: [p.complete("m", "You are Byte, x") for _ in range(50)])
               for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert m.snapshot()["calls"] == 400


def write_run(root, name, **kw):
    d = root / name
    d.mkdir()
    data = {"outcome": "complete", "seconds": 60, "kind": "feature", "lens_verdict": "APPROVE", "checks": "PASSED",
            "in_tokens": 1000, "out_tokens": 500,
            "agents": {"byte": {"calls": 2, "seconds": 40.0, "in_tokens": 800, "out_tokens": 400},
                       "lens": {"calls": 1, "seconds": 10.0, "in_tokens": 200, "out_tokens": 100}},
            "models": {"m": {"calls": 3, "seconds": 50.0, "tokens": 1500}}, "counters": {}} | kw
    (d / "metrics.json").write_text(json.dumps(data))


def test_history_adds_runs_up(tmp_path):
    write_run(tmp_path, "a", counters={"repair_runs": 1, "repairs_succeeded": 1, "evidence_dropped": 2})
    write_run(tmp_path, "b", outcome="stopped at the release gate", lens_verdict="CHANGES REQUESTED", seconds=120,
              counters={"repair_runs": 1, "format_retries": 3})
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken/metrics.json").write_text("{not json")
    agg = aggregate(load_runs(tmp_path))
    assert agg["runs"] == 2 and agg["complete_pct"] == 50 and agg["avg_seconds"] == 90
    assert agg["lens_block_pct"] == 50 and agg["repair_success_pct"] == 50
    assert agg["counters"]["evidence_dropped"] == 2 and agg["counters"]["format_retries"] == 3
    assert agg["agents"]["byte"]["seconds"] == 80.0 and list(agg["agents"])[0] == "byte"     # slowest first
    assert agg["tokens"] == 3000


def test_history_text_and_html_and_empty_case(tmp_path):
    assert "No runs yet" in render_text(aggregate([]))
    write_run(tmp_path, "run<img onerror=alert(1)>", outcome="<b>complete</b>")
    runs = load_runs(tmp_path)
    page = render_html(aggregate(runs), runs)
    assert "<img onerror" not in page and "&lt;img onerror" in page and "&lt;b&gt;" in page
    text = render_text(aggregate(runs))
    assert "byte" in text and "Runs: 1" in text


# ---------- memory ----------

def test_memory_counts_repeats_and_ranks_owner_lessons_first(tmp_path):
    m = Memory(tmp_path / "m.json")
    assert m.add("Reviewers flagged: missing input validation", "review") is True
    assert m.add("reviewers flagged: Missing input validation!", "review") is False       # same lesson
    m.add("Always use type hints", "owner")
    items = m.load()
    assert items[0]["text"] == "Always use type hints"
    assert next(x for x in items if "validation" in x["text"])["count"] == 2
    assert m.render().splitlines()[0] == "- Always use type hints"


def test_one_review_opinion_is_remembered_but_not_used_until_it_repeats(tmp_path):
    m = Memory(tmp_path / "m.json")
    m.learn(["[MAJOR] math: add subtracts instead of adding"], ["pytest: failed (exit 1): AssertionError"])
    rendered = m.render()
    assert "failed automated checks" in rendered and "add subtracts" not in rendered     # a real check failure applies at once
    m.learn(["[MAJOR] math: add subtracts instead of adding"], [])
    assert "add subtracts" in m.render()
    m.add("Always use type hints", "owner")
    assert m.render().splitlines()[0] == "- Always use type hints"
    assert len(m.load()) == 3                                                             # everything stays visible and editable


def test_memory_ignores_junk_limits_size_and_can_forget(tmp_path):
    m = Memory(tmp_path / "m.json")
    assert m.add("short", "owner") is False
    for i in range(60):
        m.add(f"Lesson number {i} about something specific", "checks")
    assert len(m.load()) == 40
    m.add("x" * 500 + " tail", "owner")
    assert all(len(x["text"]) <= 220 for x in m.load())
    newest = "Lesson number 59 about something specific"
    assert any(x["text"] == newest for x in m.load())
    assert m.forget(newest) is True and not any(x["text"] == newest for x in m.load())
    assert m.forget(newest) is False


def test_memory_render_is_bounded_and_survives_a_corrupt_file(tmp_path):
    f = tmp_path / "m.json"
    f.write_text("garbage")
    m = Memory(f)
    assert m.load() == [] and m.render() == ""
    for i in range(30):
        m.add(f"Lesson {i} " + "word " * 20, "owner")
    assert len(m.render(max_items=8, max_chars=500)) <= 520


def test_memory_learns_from_a_run_and_cleans_finding_text(tmp_path):
    m = Memory(tmp_path / "m.json")
    n = m.learn(['[MAJOR] math: add subtracts instead of adding. Fix: use +. Evidence: "return a - b"'],
                ["pytest: failed (exit 1)"])
    assert n == 2
    texts = [x["text"] for x in m.load()]
    assert "Reviewers flagged: math: add subtracts instead of adding" in texts
    assert "A first draft failed automated checks: pytest: failed (exit 1)" in texts
    assert clean_lesson("[CRITICAL] a: b. Fix: c") == "a: b"


def test_first_problem_picks_the_failing_check():
    report = "pytest: failed (exit 1).\n```\nstuff\n```\n\nruff: found errors (exit 1)."
    assert first_problem(report) == "pytest: failed (exit 1)"
    assert first_problem("pytest: passed.") == "" and first_problem("tsc: type errors (exit 2).")


def test_first_problem_names_the_first_error_the_check_quoted():
    report = ("pytest: failed (exit 1).\n```\n>       assert f('12345') == False\n"
              "E       AssertionError: assert True == False\nE        +  where True = f('12345')\n```")
    assert first_problem(report) == "pytest: failed (exit 1): AssertionError: assert True == False"
    assert first_problem("ruff: found errors (exit 1).\n```\nE   F821 undefined name\n```").endswith("F821 undefined name")


def test_memory_writes_are_safe_across_threads(tmp_path):
    m = Memory(tmp_path / "m.json")
    ts = [threading.Thread(target=lambda i=i: m.add(f"Thread lesson {i} is important", "owner")) for i in range(20)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(m.load()) == 20


# ---------- diff view ----------

def test_diff_shows_new_and_changed_files_and_skips_identical_ones(tmp_path):
    repo, code = tmp_path / "repo", tmp_path / "code"
    (repo / "app").mkdir(parents=True)
    (code / "app").mkdir(parents=True)
    (repo / "app/calc.py").write_text("def add(a, b):\n    return a - b\n")
    (code / "app/calc.py").write_text("def add(a, b):\n    return a + b\n")
    (repo / "same.py").write_text("x = 1\n")
    (code / "same.py").write_text("x = 1\n")
    (code / "new.py").write_text("y = 2")
    diff = unified_diff(code, repo)
    assert "--- a/app/calc.py" in diff and "-    return a - b" in diff and "+    return a + b" in diff
    assert "--- /dev/null" in diff and "+++ b/new.py" in diff and "No newline at end of file" in diff
    assert "same.py" not in diff
    assert summary_line(diff) == "2 files changed, +2 -1"


def test_diff_without_a_repository_or_code(tmp_path):
    assert unified_diff(tmp_path / "missing") == ""
    code = tmp_path / "code"
    code.mkdir()
    (code / "a.py").write_text("x = 1\n")
    assert "--- /dev/null" in unified_diff(code, None)


# ---------- reading files on demand ----------

def test_only_whole_read_replies_count_as_requests():
    assert read_requests("READ: app/a.py\nREAD: `b.py`") == ["app/a.py", "b.py"]
    assert read_requests("Here is my plan.\nREAD: a.py") == []
    assert read_requests("") == [] and read_requests("READ: a.py\nREAD: a.py") == ["a.py"]
    assert len(read_requests("\n".join(f"READ: f{i}.py" for i in range(9)))) == 5
    assert "READ:" in READ_HINT


def test_reads_are_limited_to_files_the_context_builder_would_show(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app/a.py").write_text("print('a')\n")
    (tmp_path / ".env").write_text("SECRET=hunter2")
    (tmp_path / "credentials.json").write_text("{}")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules/x.js").write_text("x")
    (tmp_path / "big.txt").write_text("x" * 300_000)
    text, served, refused = read_files(tmp_path, ["app/a.py", ".env", "../../etc/passwd", "/etc/passwd",
                                                  "node_modules/x.js", "big.txt", "credentials.json", "nope.py"])
    assert served == ["app/a.py"] and "print('a')" in text
    assert len(refused) == 7 and "hunter2" not in text and "Not available" in text


def test_long_files_are_trimmed_and_the_total_is_capped(tmp_path):
    for i in range(6):
        (tmp_path / f"f{i}.py").write_text("x = 1\n" * 3000)
    text, served, refused = read_files(tmp_path, [f"f{i}.py" for i in range(5)], max_chars=20_000, per_file=8_000)
    assert "(trimmed)" in text and len(text) < 21_000 and refused and served


# ---------- streaming ----------

class Lines(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *e):
        return False


def streaming_opener(lines, seen=None):
    def opener(req, timeout):
        if seen is not None:
            seen.append(json.loads(req.data))
        return Lines(("\n".join(lines) + "\n").encode())
    return opener


def test_ollama_streams_cumulative_text_and_hides_thinking():
    lines = [json.dumps({"message": {"content": "<think>hmm"}}), json.dumps({"message": {"content": "</think>Hel"}}),
             json.dumps({"message": {"content": "lo"}, "done": True, "done_reason": "stop"})]
    seen, shown = [], []
    p = OllamaProvider(opener=streaming_opener(lines, seen))
    assert p.stream("m", "hi", 50, shown.append) == ("Hello", False)
    assert shown == ["", "Hel", "Hello"] and seen[0]["stream"] is True


def test_ollama_stream_reports_cutoff_errors_and_a_missing_model():
    cut = [json.dumps({"message": {"content": "abc"}, "done": True, "done_reason": "length"})]
    assert OllamaProvider(opener=streaming_opener(cut)).stream("m", "x", 5, lambda t: None) == ("abc", True)
    with pytest.raises(ProviderError, match="out of memory"):
        OllamaProvider(opener=streaming_opener([json.dumps({"error": "out of memory"})])).stream(
            "m", "x", 5, lambda t: None)

    def missing(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b""))

    with pytest.raises(ProviderError, match="ollama pull qwen"):
        OllamaProvider(opener=missing).stream("qwen", "x", 5, lambda t: None)


def test_openai_stream_reads_server_sent_events():
    lines = ['data: {"choices":[{"delta":{"content":"Hi"}}]}', ": keep-alive",
             'data: {"choices":[{"delta":{"content":" there"},"finish_reason":"length"}]}', "data: [DONE]"]
    shown = []
    p = OpenAICompatProvider("http://x/v1", opener=streaming_opener(lines))
    assert p.stream("m", "q", 9, shown.append) == ("Hi there", True) and shown == ["Hi", "Hi there"]


def test_anthropic_stream_uses_the_sdk_stream():
    class Stream:
        text_stream = iter(["a", "b"])

        def __enter__(self):
            return self

        def __exit__(self, *e):
            return False

        def get_final_message(self):
            return type("M", (), {"stop_reason": "max_tokens"})()

    class Messages:
        def stream(self, **kw):
            return Stream()

    client = type("C", (), {"messages": Messages()})()
    shown = []
    assert AnthropicProvider(client).stream("m", "q", 5, shown.append) == ("ab", True) and shown == ["a", "ab"]


def test_retrying_stream_retries_only_before_anything_was_shown():
    class Flaky:
        name = "f"

        def __init__(self, fail_after_text):
            self.calls, self.fail_after_text = 0, fail_after_text

        def stream(self, model, prompt, max_tokens, on_text):
            self.calls += 1
            if self.calls == 1:
                if self.fail_after_text:
                    on_text("partial")
                raise ProviderError("dropped", True)
            on_text("done")
            return "done", False

    early = Flaky(False)
    assert RetryingProvider(early, sleep=lambda s: None).stream("m", "x", 5, lambda t: None) == ("done", False)
    assert early.calls == 2
    late = Flaky(True)
    with pytest.raises(ProviderError):
        RetryingProvider(late, sleep=lambda s: None).stream("m", "x", 5, lambda t: None)
    assert late.calls == 1


def test_a_provider_without_streaming_still_answers_through_stream():
    shown = []

    class Plain:
        name = "p"

        def complete(self, model, prompt, max_tokens=3000):
            return "whole answer", False

    assert RetryingProvider(Plain()).stream("m", "x", 5, shown.append) == ("whole answer", False)
    assert shown == ["whole answer"]


def test_display_text_hides_an_unfinished_thinking_block():
    assert display_text("<think>a</think>b") == "b" and display_text("<think>still thinking") == ""
    assert display_text("plain") == "plain"
