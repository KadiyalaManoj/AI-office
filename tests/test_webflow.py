"""What the browser office gets on localhost: real checks, auto-repair, evidence-checked reviews, lessons and streaming."""

import http.client
import json
import threading

import pytest

import agents.webflow as webflow
from agents.memory import Memory
from agents.providers import ProviderError
from agents.routing import agent_of_prompt
from agents.server import HISTORY_LINK, OfficeServer, render_page
from agents.webflow import EVIDENCE_RULE, WebFlow, coder_texts

GOOD = ("File: calc.py\n```python\ndef add(a, b):\n    return a + b\n```\n"
        "File: tests/test_calc.py\n```python\nfrom calc import add\n\n"
        "def test_add():\n    assert add(2, 2) == 4\n```\n")
BAD = GOOD.replace("return a + b", "return a - b")


def page_prompt(agent, role, *sections, job="Do your job."):
    """A prompt shaped like the one office/index.html builds."""
    history = "".join(f"\n\n### {name} ({r})\n{text}" for name, r, text in sections) or "\n\n(none yet)"
    return (f"You are {agent}, the {role} agent in an AI agent team at a software company.\nYour mission: m\n\n"
            f"Company context:\nWe build things.\n\nTask: Add a calculator\nPriority: P1 · Type: feature\n"
            f"Atlas's brief: b\n\nWork from teammates so far:{history}\n\nYour job now: {job}\n\n"
            "Write in plain Markdown.")


class Scripted:
    """Answers per agent from a script; remembers every prompt it was given."""
    name = "scripted"

    def __init__(self, replies):
        self.replies = {k.lower(): list(v) for k, v in replies.items()}
        self.calls = []

    def reply(self, prompt):
        agent = agent_of_prompt(prompt) or "other"
        queue = self.replies.get(agent, [f"{agent} says hi"])
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def complete(self, model, prompt, max_tokens=3000):
        self.calls.append((agent_of_prompt(prompt), model, prompt, max_tokens))
        text = self.reply(prompt)
        if isinstance(text, Exception):
            raise text
        return text, False


class Streaming(Scripted):
    def stream(self, model, prompt, max_tokens, on_text):
        text, cut = self.complete(model, prompt, max_tokens)
        for i in range(2, len(text) + 2, max(1, len(text) // 3)):
            on_text(text[:i])
        return text, cut


def flow(provider, **kw):
    return WebFlow(provider, "big", "small", **kw)


def calls_for(provider, agent):
    return [c for c in provider.calls if c[0] == agent]


# ---------- reading the page's prompts ----------

def test_the_latest_code_of_each_author_is_found_in_a_page_prompt():
    p = page_prompt("Lens", "Code reviewer", ("Nova", "Product manager", "spec"),
                    ("Byte", "Backend developer", "File: old.py\n```python\nx = 1\n```"),
                    ("Byte", "Backend developer", GOOD), ("Pixel", "Frontend developer", "File: a.tsx\n```x```"))
    texts = coder_texts(p)
    assert len(texts) == 2 and texts[0] == GOOD and "a.tsx" in texts[1] and "spec" not in "".join(texts)
    assert coder_texts(page_prompt("Lens", "Code reviewer")) == []


# ---------- checks in front of the reviewers ----------

def test_reviewers_see_the_real_check_results(tmp_path):
    prov = Scripted({"Lens": ["VERDICT: APPROVE"]})
    f = flow(prov, run_checks_enabled=True)
    p = page_prompt("Lens", "Code reviewer", ("Byte", "Backend developer", BAD))
    f.run({"prompt": p})
    sent = calls_for(prov, "lens")[0][2]
    assert "### Automated checks\nStatus: FAILED" in sent and "pytest: failed" in sent
    assert sent.index("### Automated checks") < sent.index("Your job now:") and sent.endswith(EVIDENCE_RULE)
    prov2 = Scripted({"Probe": ["QA: READY"]})
    flow(prov2, run_checks_enabled=True).run({"prompt": page_prompt("Probe", "QA engineer",
                                                                    ("Byte", "Backend developer", GOOD))})
    assert "Status: PASSED" in calls_for(prov2, "probe")[0][2]


def test_without_run_checks_nothing_is_run_and_the_prompt_is_only_extended_for_reviewers():
    prov = Scripted({})
    f = flow(prov)
    f.run({"prompt": page_prompt("Probe", "QA engineer", ("Byte", "Backend developer", BAD))})
    assert "Automated checks" not in calls_for(prov, "probe")[0][2]


def test_identical_code_is_only_checked_once(monkeypatch):
    runs = []
    real = webflow.run_checks
    monkeypatch.setattr(webflow, "run_checks", lambda *a, **k: runs.append(1) or real(*a, **k))
    prov = Scripted({"Lens": ["VERDICT: APPROVE"], "Probe": ["QA: READY"]})
    f = flow(prov, run_checks_enabled=True)
    for agent, role in (("Lens", "Code reviewer"), ("Probe", "QA engineer"), ("Lens", "Code reviewer")):
        f.run({"prompt": page_prompt(agent, role, ("Byte", "Backend developer", GOOD))})
    assert len(runs) == 1


# ---------- auto-repair ----------

def test_code_that_fails_its_checks_goes_back_to_its_author(tmp_path):
    prov = Scripted({"Byte": [BAD, GOOD]})
    f = flow(prov, run_checks_enabled=True, memory=Memory(tmp_path / "m.json"))
    out = f.run({"prompt": page_prompt("Byte", "Backend developer", job="Implement it.")})
    assert len(calls_for(prov, "byte")) == 2 and out["text"].startswith(GOOD)
    assert "Automated checks: PASSED after 1 fix attempt" in out["text"]
    assert "pytest: failed" in calls_for(prov, "byte")[1][2] and calls_for(prov, "byte")[0][3] == 8000
    assert any("failed automated checks" in x["text"] for x in Memory(tmp_path / "m.json").load())


def test_repairs_are_bounded(tmp_path):
    prov = Scripted({"Byte": [BAD]})
    counts = {}
    f = flow(prov, run_checks_enabled=True, max_repairs=2, count=lambda n, k=1: counts.update({n: counts.get(n, 0) + k}))
    out = f.run({"prompt": page_prompt("Byte", "Backend developer")})
    assert len(calls_for(prov, "byte")) == 3 and "Automated checks: FAILED after 2 fix attempts" in out["text"]
    assert counts == {"repair_runs": 1}


def test_repair_can_be_turned_off():
    prov = Scripted({"Byte": [BAD]})
    out = flow(prov, run_checks_enabled=True, max_repairs=0).run({"prompt": page_prompt("Byte", "Backend developer")})
    assert len(calls_for(prov, "byte")) == 1 and "Automated checks: FAILED._" in out["text"]


def test_a_reply_with_no_files_is_asked_again_before_any_checking():
    prov = Scripted({"Byte": ["just prose", GOOD]})
    out = flow(prov, run_checks_enabled=True).run({"prompt": page_prompt("Byte", "Backend developer")})
    assert len(calls_for(prov, "byte")) == 2 and "previous reply was rejected" in calls_for(prov, "byte")[1][2]
    assert "Automated checks: PASSED" in out["text"]


# ---------- evidence ----------

def test_an_invented_finding_is_discarded_before_the_page_reads_the_verdict():
    fake = '[CRITICAL] dup: saved twice. Fix: x. Evidence: "import module_b"\nVERDICT: CHANGES REQUESTED'
    prov = Scripted({"Lens": [fake]})
    out = flow(prov).run({"prompt": page_prompt("Lens", "Code reviewer", ("Byte", "Backend developer", GOOD))})
    assert "[UNVERIFIED CRITICAL]" in out["text"] and "VERDICT: APPROVE" in out["text"]
    assert "CHANGES REQUESTED" not in out["text"].split("VERDICT:")[-1]


def test_a_real_finding_keeps_the_verdict_and_is_remembered(tmp_path):
    real = '[MAJOR] math: add subtracts. Fix: use +. Evidence: "return a - b"\nVERDICT: CHANGES REQUESTED'
    prov = Scripted({"Lens": [real]})
    mem = Memory(tmp_path / "m.json")
    counts = {}
    out = flow(prov, memory=mem, count=lambda n, k=1: counts.update({n: k})).run(
        {"prompt": page_prompt("Lens", "Code reviewer", ("Byte", "Backend developer", BAD))})
    assert out["text"].rstrip().endswith("VERDICT: CHANGES REQUESTED") and counts == {}
    assert [x["text"] for x in mem.load()] == ["Reviewers flagged: math: add subtracts"]


def test_a_reviewer_with_no_verdict_or_evidence_is_asked_again():
    prov = Scripted({"Lens": ["looks fine", "VERDICT: APPROVE"]})
    out = flow(prov).run({"prompt": page_prompt("Lens", "Code reviewer", ("Byte", "Backend developer", GOOD))})
    assert len(calls_for(prov, "lens")) == 2 and "VERDICT: APPROVE" in out["text"]
    prov = Scripted({"Lens": ["[MAJOR] a: b\nVERDICT: CHANGES REQUESTED", 'x [MAJOR] a. Evidence: "return a + b"\nVERDICT: APPROVE']})
    flow(prov).run({"prompt": page_prompt("Lens", "Code reviewer", ("Byte", "Backend developer", GOOD))})
    assert "Evidence:" in calls_for(prov, "lens")[1][2]


def test_shield_gets_the_same_treatment():
    fake = '[CRITICAL] key: leaked. Fix: rotate. Evidence: "AWS_SECRET"\nSECURITY: BLOCKED - key'
    out = flow(Scripted({"Shield": [fake]})).run(
        {"prompt": page_prompt("Shield", "Security reviewer", ("Byte", "Backend developer", GOOD))})
    assert "SECURITY: PASS" in out["text"] and "BLOCKED" not in out["text"].split("[UNVERIFIED")[0]


# ---------- memory ----------

def test_lessons_reach_the_agents_who_write_and_judge_code_but_not_the_rest(tmp_path):
    mem = Memory(tmp_path / "m.json")
    mem.add("Always add type hints", "owner")
    prov = Scripted({})
    f = flow(prov, memory=mem)
    f.run({"prompt": page_prompt("Nova", "Product manager")})
    f.run({"prompt": page_prompt("Quill", "Marketing")})
    nova, quill = calls_for(prov, "nova")[0][2], calls_for(prov, "quill")[0][2]
    assert "Always add type hints" in nova and nova.index("Lessons learned") < nova.index("Task: Add a calculator")
    assert "Always add type hints" not in quill


# ---------- json and chat ----------

def test_json_requests_are_parsed_retried_and_never_post_processed():
    prov = Scripted({"Atlas": ["not json", '{"kind": "feature", "team": ["nova"]}']})
    out = flow(prov).run({"prompt": "You are Atlas, the CEO. Reply with JSON.", "json": True, "tier": "quick"})
    assert out["json"] == {"kind": "feature", "team": ["nova"]} and len(prov.calls) == 2
    assert prov.calls[0][1] == "small"
    with pytest.raises(ValueError, match="invalid_json"):
        flow(Scripted({"Atlas": ["nope"]})).run({"prompt": "You are Atlas, x", "json": True})


def test_chat_turns_and_bad_input():
    prov = Scripted({})
    turns = [{"role": "user", "content": "hi"}]
    assert flow(prov).run({"messages": turns})["text"] == "other says hi"
    for bad in ({}, {"prompt": 5}, {"messages": [{"role": "user"}]}, {"messages": []}):
        with pytest.raises(ValueError):
            flow(prov).run(bad)


# ---------- over HTTP ----------

@pytest.fixture
def serve(tmp_path):
    servers = []

    def start(provider, **kw):
        flow_kw = {k: kw.pop(k) for k in list(kw) if k in ("run_checks_enabled", "max_repairs")}
        memory = kw.get("memory")
        server = OfficeServer(("127.0.0.1", 0), provider, "big", "small", "fake", memory=memory,
                              flow=WebFlow(provider, "big", "small", memory, **flow_kw), **{k: v for k, v in kw.items() if k != "memory"})
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


def http_call(server, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=20)
    hdrs = dict(headers or {})
    payload = None
    if body is not None:
        payload = json.dumps(body)
        hdrs.setdefault("Content-Type", "application/json")
    conn.request(method, path, payload, hdrs)
    resp = conn.getresponse()
    return resp.status, resp.getheader("Content-Type"), resp.read()


def ndjson(server, body):
    status, ctype, data = http_call(server, "POST", "/api/sample", body)
    return status, ctype, [json.loads(ln) for ln in data.decode().splitlines() if ln.strip()]


def test_a_streaming_request_gets_drafts_then_the_final_text(serve):
    server = serve(Streaming({"other": ["Hello streaming world"]}))
    status, ctype, events = ndjson(server, {"prompt": "hi", "stream": True})
    assert status == 200 and ctype == "application/x-ndjson"
    texts = [e["text"] for e in events if "text" in e]
    assert len(texts) >= 2 and texts == sorted(texts, key=len) and "final" in events[-1]
    assert events[-1]["final"] == {"text": "Hello streaming world", "truncated": False}


def test_a_provider_that_cannot_stream_still_answers_a_streaming_request(serve):
    status, _, events = ndjson(serve(Scripted({"other": ["whole"]})), {"prompt": "hi", "stream": True})
    assert status == 200 and events[0] == {"text": "whole"} and events[-1]["final"]["text"] == "whole"


def test_the_final_text_of_a_stream_includes_repairs_and_reviews(serve):
    fake = '[CRITICAL] x: y. Fix: z. Evidence: "nothing like it"\nVERDICT: CHANGES REQUESTED'
    server = serve(Streaming({"Lens": [fake]}))
    prompt = page_prompt("Lens", "Code reviewer", ("Byte", "Backend developer", GOOD))
    _, _, events = ndjson(server, {"prompt": prompt, "stream": True})
    assert "CHANGES REQUESTED" in events[-2]["text"] and "VERDICT: APPROVE" in events[-1]["final"]["text"]


def test_stream_errors_arrive_as_a_line_the_page_can_show(serve):
    server = serve(Scripted({"other": [ProviderError("Ollama isn't running. Start it with: ollama serve")]}))
    status, _, events = ndjson(server, {"prompt": "hi", "stream": True})
    assert status == 200 and events[-1]["error"]["code"] == "provider_error" and "ollama serve" in events[-1]["error"]["message"]
    _, _, events = ndjson(serve(Scripted({})), {"prompt": 7, "stream": True})
    assert events[-1]["error"]["code"] == "bad_request"
    _, _, events = ndjson(serve(Scripted({"other": [ProviderError("slow", True)]})), {"prompt": "x", "stream": True})
    assert events[-1]["error"]["code"] == "rate_limited"


def test_json_requests_ignore_the_stream_flag(serve):
    prov = Scripted({"Atlas": ['{"team": ["nova"]}']})
    status, ctype, data = http_call(serve(prov), "POST", "/api/sample",
                                    {"prompt": "You are Atlas, x", "json": True, "stream": True})
    assert status == 200 and ctype == "application/json" and json.loads(data)["json"] == {"team": ["nova"]}


def test_nonstreaming_requests_are_unchanged(serve):
    status, ctype, data = http_call(serve(Scripted({"other": ["plain"]})), "POST", "/api/sample", {"prompt": "hi"})
    assert status == 200 and ctype == "application/json" and json.loads(data)["text"] == "plain"


def test_streaming_is_still_same_origin_only(serve):
    server = serve(Scripted({}))
    status, _, _ = http_call(server, "POST", "/api/sample", {"prompt": "x", "stream": True},
                             {"Origin": "http://localhost:9999"})
    assert status == 403


# ---------- memory, history and stats endpoints ----------

def test_memory_can_be_listed_added_and_forgotten(serve, tmp_path):
    server = serve(Scripted({}), memory=Memory(tmp_path / "m.json"))
    status, _, data = http_call(server, "POST", "/api/memory", {"add": "Use dependency injection"})
    assert status == 200 and json.loads(data)["lessons"][0]["text"] == "Use dependency injection"
    _, _, data = http_call(server, "GET", "/api/memory")
    assert json.loads(data)["enabled"] is True and len(json.loads(data)["lessons"]) == 1
    _, _, data = http_call(server, "POST", "/api/memory", {"forget": "Use dependency injection"})
    assert json.loads(data)["lessons"] == []
    assert http_call(server, "POST", "/api/memory", {"nothing": 1})[0] == 400
    assert http_call(server, "POST", "/api/memory", {"add": "x"}, {"Origin": "http://localhost:9999"})[0] == 403


def test_memory_endpoint_when_memory_is_off(serve):
    server = serve(Scripted({}))
    assert json.loads(http_call(server, "GET", "/api/memory")[2]) == {"enabled": False, "lessons": []}
    assert http_call(server, "POST", "/api/memory", {"add": "A real lesson"})[0] == 400


def test_history_page_and_stats(serve, tmp_path):
    from agents.metrics import MeteredProvider, RunMetrics
    run = tmp_path / "runs" / "2026-12-02-x"
    run.mkdir(parents=True)
    (run / "metrics.json").write_text(json.dumps({"outcome": "complete", "seconds": 30, "kind": "feature",
                                                  "agents": {"byte": {"calls": 2, "seconds": 20.0, "in_tokens": 50,
                                                                      "out_tokens": 50}}, "models": {}, "counters": {}}))
    metrics = RunMetrics()
    prov = MeteredProvider(Scripted({}), metrics)
    server = serve(prov, metrics=metrics, history_dir=tmp_path / "runs")
    http_call(server, "POST", "/api/sample", {"prompt": "You are Nova, hi"})
    status, ctype, page = http_call(server, "GET", "/history")
    html = page.decode()
    assert status == 200 and "text/html" in ctype and "Office history" in html
    assert "2026-12-02-x" in html and "This web session" in html and "nova" in html
    stats = json.loads(http_call(server, "GET", "/api/stats")[2])
    assert stats["history"]["runs"] == 1 and stats["session"]["calls"] == 1


def test_history_without_any_runs_still_renders(serve):
    status, _, page = http_call(serve(Scripted({})), "GET", "/history")
    assert status == 200 and b"Office history" in page


def test_the_page_links_to_history_without_the_original_file_changing():
    html = render_page("x")
    assert html.count(HISTORY_LINK) == 1 and html.index(HISTORY_LINK) > html.rindex("</script>")
    from agents.server import OFFICE_DIR
    assert "/history" not in (OFFICE_DIR / "index.html").read_text(encoding="utf-8")


def test_the_injected_page_still_has_valid_javascript(tmp_path):
    """The page mentions </body> inside a script string; injecting there once broke the whole page."""
    import re
    import shutil
    import subprocess
    if shutil.which("node") is None:
        pytest.skip("node is not installed")
    scripts = re.findall(r"<script>(.*?)</script>", render_page("x"), re.S)
    assert scripts
    for i, code in enumerate(scripts):
        f = tmp_path / f"s{i}.js"
        f.write_text(code)
        check = subprocess.run(["node", "--check", str(f)], capture_output=True, text=True)
        assert check.returncode == 0, check.stderr
