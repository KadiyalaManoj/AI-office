"""Run the browser office on localhost with any model provider.

    python -m agents.server --provider ollama

The page in office/index.html expects to run on claude.ai and talks to `window.claude`. This server serves that
same, unmodified file and adds one script (office/local-shim.js) that provides `window.claude` from this machine:
model calls go to /api/sample (and from there to your provider), saved tasks go to the browser's localStorage,
and GitHub pull requests and email run through /api/ship and /api/email (see agents/integrations.py).
Slack, Calendar and "Build on my computer" need claude.ai and stay unavailable.

Between the page and the model sits agents/webflow.py: real checks, auto-repair, evidence-checked reviews, project
memory and streaming. /history shows how the office has been doing; /api/memory lists and edits its lessons.
"""

from __future__ import annotations

import argparse
import json
import socketserver
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .checks import SANDBOX_IMAGE, DockerRunner
from .integrations import IntegrationError, Integrations, load_env_file
from .memory import Memory
from .metrics import MeteredProvider, RunMetrics, aggregate, load_runs, render_html
from .providers import PROVIDERS, ProviderError, build_provider, default_models
from .routing import RoutedProvider, parse_agent_models
from .webflow import WebFlow

OFFICE_DIR = Path(__file__).resolve().parent.parent / "office"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
MAX_BODY = 4_000_000
ONLINE_LABEL = "Agents online · Claude"
HISTORY_LINK = ('<a href="/history" style="position:fixed;right:14px;bottom:12px;z-index:9;padding:6px 12px;'
                'border:1px solid #c8d2dc;border-radius:999px;background:#fff;color:#15202b;font:13px system-ui;'
                'text-decoration:none">History</a>')


def render_page(label: str, office_dir: Path = OFFICE_DIR) -> str:
    """The unmodified page with the local shim loaded first and the connection label corrected."""
    html = (office_dir / "index.html").read_text(encoding="utf-8")
    html = html.replace("<script", '<script src="/local-shim.js"></script>\n<script', 1)
    # The page is a fragment with no closing body tag (its only "</body>" is inside a script string), so the link
    # goes at the very end, where browsers put it in the body.
    html = html.rstrip() + "\n" + HISTORY_LINK + "\n"
    return html.replace(ONLINE_LABEL, f"Agents online · {label}")


class OfficeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, provider, model: str, planner_model: str, label: str,
                 office_dir: Path = OFFICE_DIR, integrations: Integrations | None = None,
                 flow: WebFlow | None = None, memory: Memory | None = None, metrics: RunMetrics | None = None,
                 history_dir: Path | None = None, agent_models: dict | None = None):
        super().__init__(address, Handler)
        self.provider, self.model, self.planner_model = provider, model, planner_model
        self.label, self.office_dir = label, office_dir
        self.integrations = integrations or Integrations()
        self.flow = flow or WebFlow(provider, model, planner_model, memory)
        self.memory, self.metrics = memory, metrics
        self.history_dir, self.agent_models = history_dir, agent_models or {}

    def sample(self, body: dict, emit=None) -> dict:
        return self.flow.run(body, emit)

    def memory_action(self, body: dict) -> dict:
        if self.memory is None:
            raise ValueError("Project memory is turned off (--no-memory).")
        if isinstance(body.get("add"), str):
            self.memory.add(body["add"], "owner")
        elif isinstance(body.get("forget"), str):
            self.memory.forget(body["forget"])
        else:
            raise ValueError('Send {"add": "lesson"} or {"forget": "lesson"}.')
        return {"lessons": self.memory.load()}

    def history_page(self) -> str:
        runs = load_runs(self.history_dir) if self.history_dir else []
        session = self.metrics.snapshot() if self.metrics else None
        return render_html(aggregate(runs), runs, session)

    def stats(self) -> dict:
        runs = load_runs(self.history_dir) if self.history_dir else []
        return {"session": self.metrics.snapshot() if self.metrics else None, "history": aggregate(runs)}

    def ship(self, body: dict) -> dict:
        texts = body.get("texts")
        if not (isinstance(texts, list) and texts and all(isinstance(t, str) for t in texts)):
            raise ValueError("Send the agents' replies as a list of texts.")
        return self.integrations.open_pull_request(str(body.get("repo") or ""), str(body.get("title") or "AI Office"),
                                                   texts[:50])

    def email(self, body: dict) -> dict:
        to = self.integrations.send_email(str(body.get("to") or ""), str(body.get("subject") or "AI Office"),
                                          str(body.get("body") or ""))
        return {"to": to}

    def server_bind(self):
        # The stock HTTPServer looks up this machine's full hostname here, which can stall for seconds on macOS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "localhost", self.server_address[1]


class Handler(BaseHTTPRequestHandler):
    server: OfficeServer

    def log_message(self, fmt, *args):      # keep the terminal quiet; the office prints its own progress
        pass

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _local(self) -> bool:
        """Only answer requests addressed to localhost, and only from this server's own page.

        The Host check blocks DNS-rebinding. The Origin check (when a browser sends one) means another app or tab
        on a different localhost port cannot drive the email and GitHub endpoints.
        """
        host_header = self.headers.get("Host") or ""
        origin = self.headers.get("Origin")
        if host_header.rsplit(":", 1)[0] not in LOCAL_HOSTS:
            return False
        return origin is None or origin.split("://", 1)[-1] == host_header

    def do_GET(self):
        if not self._local():
            return self._json(403, {"error": {"code": "forbidden", "message": "Only localhost may use this."}})
        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            return self._send(200, render_page(self.server.label, self.server.office_dir).encode(),
                              "text/html; charset=utf-8")
        if path == "/local-shim.js":
            return self._send(200, (self.server.office_dir / "local-shim.js").read_bytes(),
                              "text/javascript; charset=utf-8")
        if path == "/api/config":
            flow = self.server.flow
            return self._json(200, {"provider": self.server.provider.name, "model": self.server.model,
                                    "planner_model": self.server.planner_model,
                                    "agent_models": self.server.agent_models,
                                    "checks": {"enabled": flow.run_checks_enabled, "sandbox": flow.sandbox,
                                               "max_repairs": flow.max_repairs},
                                    "memory": self.server.memory is not None})
        if path == "/api/integrations":
            return self._json(200, self.server.integrations.status())
        if path == "/api/memory":
            mem = self.server.memory
            return self._json(200, {"enabled": mem is not None, "lessons": mem.load() if mem else []})
        if path == "/api/stats":
            return self._json(200, self.server.stats())
        if path == "/history":
            return self._send(200, self.server.history_page().encode(), "text/html; charset=utf-8")
        self._json(404, {"error": {"code": "not_found", "message": "Not found."}})

    def do_POST(self):
        if not self._local():
            return self._json(403, {"error": {"code": "forbidden", "message": "Only localhost may use this."}})
        routes = {"/api/sample": self.server.sample, "/api/ship": self.server.ship, "/api/email": self.server.email,
                  "/api/memory": self.server.memory_action}
        action = routes.get(self.path.split("?", 1)[0])
        if action is None:
            return self._json(404, {"error": {"code": "not_found", "message": "Not found."}})
        # Requiring JSON forces browsers to send a CORS preflight for requests from other sites.
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._json(415, {"error": {"code": "bad_request", "message": "Send application/json."}})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                raise ValueError("Body size is not allowed.")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("Body must be a JSON object.")
            if action == self.server.sample and body.get("stream") and not body.get("json"):
                return self._stream_sample(body)
            self._json(200, action(body))
        except ProviderError as e:
            self._json(502, {"error": {"code": "rate_limited" if e.transient else "provider_error",
                                       "message": str(e)}})
        except IntegrationError as e:
            self._json(400, {"error": {"code": "integration_error", "message": str(e)}})
        except ValueError as e:
            code = "invalid_json" if str(e) == "invalid_json" else "bad_request"
            self._json(502 if code == "invalid_json" else 400, {"error": {"code": code, "message": str(e)}})
        except Exception as e:      # never leave the page hanging on an unexpected failure
            self._json(500, {"error": {"code": "provider_error", "message": f"Unexpected server error: {e}"}})


    def _stream_sample(self, body: dict) -> None:
        """Answer as newline-delimited JSON: {"text": so far} lines while writing, then {"final": ...} or {"error": ...}."""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

        def line(obj: dict) -> None:
            self.wfile.write(json.dumps(obj).encode() + b"\n")
            self.wfile.flush()

        try:
            line({"final": self.server.sample(body, lambda text: line({"text": text}))})
        except (BrokenPipeError, ConnectionResetError):
            return                          # the page went away (Stop, or a reload)
        except Exception as e:
            if isinstance(e, ProviderError):
                err = {"code": "rate_limited" if e.transient else "provider_error", "message": str(e)}
            elif isinstance(e, ValueError):
                code = "invalid_json" if str(e) == "invalid_json" else "bad_request"
                err = {"code": code, "message": str(e)}
            else:
                err = {"code": "provider_error", "message": f"Unexpected server error: {e}"}
            try:
                line({"error": err})
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the browser office on localhost with any model provider.")
    ap.add_argument("--provider", choices=PROVIDERS, default="ollama",
                    help="Model API: ollama (default, local), anthropic or openai")
    ap.add_argument("--base-url", help="API address for ollama or openai")
    ap.add_argument("--model", help="Model for the agents (default depends on --provider)")
    ap.add_argument("--planner-model", help="Model for quick planning steps (default depends on --provider)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--github-repo", action="append", default=[], metavar="OWNER/NAME",
                    help="A repository the page may open pull requests in (repeatable). This project's own "
                         "origin is always allowed.")
    ap.add_argument("--agent-model", action="append", default=[], metavar="AGENT=MODEL",
                    help="A different model for one agent, e.g. byte=qwen2.5-coder:14b. Repeatable.")
    ap.add_argument("--run-checks", action="store_true",
                    help="Run real checks on the code the agents write and show the results to the reviewers. "
                         "Runs model-written code: use --sandbox docker.")
    ap.add_argument("--sandbox", choices=["none", "docker"], default="none",
                    help="Where --run-checks runs the code. 'docker' uses a no-network throwaway container.")
    ap.add_argument("--sandbox-image", default=SANDBOX_IMAGE)
    ap.add_argument("--max-repairs", type=int, default=3,
                    help="Automatic fix attempts when checks fail (default 3, 0 turns it off)")
    ap.add_argument("--memory", type=Path, help="Where lessons are kept (default runs/memory.json)")
    ap.add_argument("--no-memory", action="store_true", help="Neither read nor write project memory")
    ap.add_argument("--out", type=Path, default=Path("runs"),
                    help="Folder of saved runs, used for /history and the default memory file")
    args = ap.parse_args(argv)
    if args.sandbox == "docker" and not args.run_checks:
        ap.error("--sandbox only applies together with --run-checks")
    if args.sandbox == "docker" and not DockerRunner.available():
        ap.error("--sandbox docker needs Docker running. Start Docker Desktop, or leave --sandbox off.")
    try:
        agent_models = parse_agent_models(args.agent_model)
    except ValueError as e:
        ap.error(str(e))

    project = Path(__file__).resolve().parent.parent
    load_env_file(project / ".env")
    integrations = Integrations.from_env(project, args.github_repo)
    main_model, planner_model = default_models(args.provider)
    model, planner_model = args.model or main_model, args.planner_model or planner_model
    try:
        base = build_provider(args.provider, args.base_url)
    except Exception as e:
        ap.error(f"Could not set up the {args.provider} provider: {e}")
    metrics = RunMetrics()
    provider = RoutedProvider(MeteredProvider(base, metrics), agent_models)
    out = args.out.resolve()
    memory = None if args.no_memory else Memory(args.memory or out / "memory.json")
    flow = WebFlow(provider, model, planner_model, memory, args.run_checks, args.sandbox, args.sandbox_image,
                   args.max_repairs, count=metrics.count)
    server = OfficeServer(("127.0.0.1", args.port), provider, model, planner_model, f"{args.provider} · {model}",
                          integrations=integrations, flow=flow, memory=memory, metrics=metrics, history_dir=out,
                          agent_models=agent_models)
    print(f"AI Office on http://localhost:{args.port}  ({args.provider}: {model}, planning: {planner_model})")
    if agent_models:
        print("  models: " + ", ".join(f"{a}={m}" for a, m in agent_models.items()))
    checks = f"on ({args.sandbox if args.sandbox != 'none' else 'this machine'}, up to {args.max_repairs} repairs)" \
        if args.run_checks else "off (use --run-checks)"
    print(f"  checks: {checks}   memory: {memory.path if memory else 'off'}   history: /history")
    state = integrations.status()
    for name in ("github", "email"):
        s = state[name]
        print(f"  {name}: {'ready' if s['ready'] else 'not set up. ' + s['reason']}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
