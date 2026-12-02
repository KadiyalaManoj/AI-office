"""Per-agent model choice. Wrap any provider so each agent can use its own model, e.g. a big one for Byte and
Lens and a small fast one for Echo and Quill, without the rest of the office knowing.

The agent is read from the prompt itself ("You are Byte, ..."), which every office prompt starts with.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable

from .roles import AGENTS

PROMPT_AGENT_RE = re.compile(r"^\s*You are (\w+),")
ENV_VAR = "AI_OFFICE_AGENT_MODELS"


def agent_of_prompt(prompt) -> str | None:
    """The agent id a prompt is written for, or None for prompts that are not agent steps."""
    if isinstance(prompt, list):
        prompt = next((m.get("content") for m in prompt if isinstance(m, dict) and m.get("role") == "user"), "")
    m = PROMPT_AGENT_RE.match(prompt if isinstance(prompt, str) else "")
    name = m.group(1).lower() if m else ""
    return name if name in AGENTS else None


def parse_agent_models(specs: Iterable[str] | None = None, env: str | None = None) -> dict[str, str]:
    """`byte=qwen2.5-coder:14b` items (or one comma-separated string) -> {agent id: model}.

    Settings from AI_OFFICE_AGENT_MODELS are read first; the flags win over them.
    """
    mapping: dict[str, str] = {}
    sources = [env if env is not None else os.environ.get(ENV_VAR, ""), *(specs or [])]
    for source in sources:
        for item in str(source).split(","):
            item = item.strip()
            if not item:
                continue
            agent, sep, model = item.partition("=")
            agent, model = agent.strip().lower(), model.strip()
            if not sep or not model:
                raise ValueError(f"Use agent=model, for example byte=qwen2.5-coder:14b (got '{item}').")
            if agent not in AGENTS:
                raise ValueError(f"'{agent}' is not an agent. Choose from: {', '.join(AGENTS)}.")
            mapping[agent] = model
    return mapping


class RoutedProvider:
    """Sends each agent's prompt to that agent's model; everything else keeps the model it was given."""

    def __init__(self, inner, models: dict[str, str] | None = None):
        self.inner, self.models = inner, dict(models or {})
        self.name = inner.name

    def _model(self, model: str, prompt) -> str:
        return self.models.get(agent_of_prompt(prompt) or "", model)

    def complete(self, model: str, prompt, max_tokens: int = 3000) -> tuple[str, bool]:
        return self.inner.complete(self._model(model, prompt), prompt, max_tokens)

    def stream(self, model: str, prompt, max_tokens: int, on_text: Callable[[str], None]) -> tuple[str, bool]:
        return self.inner.stream(self._model(model, prompt), prompt, max_tokens, on_text)
