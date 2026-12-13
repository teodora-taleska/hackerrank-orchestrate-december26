"""Run settings, read from environment variables only (no secrets in files)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = CODE_DIR.parent


def _env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


@dataclass(frozen=True)
class Settings:
    dataset_dir: Path = field(default_factory=lambda: Path(_env("CAMPAIGN_DATASET_DIR", str(REPO_ROOT / "dataset"))))
    output_path: Path = field(default_factory=lambda: Path(_env("CAMPAIGN_OUTPUT_PATH", str(REPO_ROOT / "output.csv"))))
    cache_dir: Path = field(default_factory=lambda: Path(_env("CAMPAIGN_CACHE_DIR", str(CODE_DIR / ".cache"))))
    trace_dir: Path = field(default_factory=lambda: Path(_env("CAMPAIGN_TRACE_DIR", str(CODE_DIR / "traces"))))
    # LLM settings. The provider is pluggable; credentials are read by the provider adapter from its own env var.
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "anthropic"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "claude-opus-5-5"))
    llm_base_url: str | None = field(default_factory=lambda: _env("LLM_BASE_URL"))
    # Vision model for inspect_creative; defaults to the agent model (one model, one cache namespace).
    vision_model: str | None = field(default_factory=lambda: _env("LLM_VISION_MODEL"))
    agent_effort: str = field(default_factory=lambda: _env("AGENT_EFFORT", "high"))
    vision_effort: str = field(default_factory=lambda: _env("VISION_EFFORT", "medium"))
    max_workers: int = field(default_factory=lambda: int(_env("MAX_WORKERS", "4")))
    max_turns: int = field(default_factory=lambda: int(_env("MAX_TURNS", "20")))
    max_repair_rounds: int = field(default_factory=lambda: int(_env("MAX_REPAIR_ROUNDS", "2")))
    # Per-case guards: total tokens (input incl. cache, plus output) and wall-clock seconds, then fallback.
    max_case_tokens: int = field(default_factory=lambda: int(_env("MAX_CASE_TOKENS", "600000")))
    max_case_seconds: int = field(default_factory=lambda: int(_env("MAX_CASE_SECONDS", "1200")))
    max_tool_calls_per_turn: int = field(default_factory=lambda: int(_env("MAX_TOOL_CALLS_PER_TURN", "8")))
    prompt_version: str = field(default_factory=lambda: _env("PROMPT_VERSION", "v3"))
    # The model's context window in tokens. 0 = unknown/large (hosted Claude has 1M). Set it for small
    # local models: the loop then stops a case before the prompt overflows, because some servers
    # (Ollama) silently drop the oldest messages, system prompt included, instead of failing.
    context_window_tokens: int = field(default_factory=lambda: int(_env("CONTEXT_WINDOW_TOKENS", "0")))
    # Largest single tool result, in characters; also capped at about a third of the context window.
    max_tool_result_chars: int = field(default_factory=lambda: int(_env("MAX_TOOL_RESULT_CHARS", "120000")))

    @property
    def tool_result_limit(self) -> int:
        if self.context_window_tokens:
            return min(self.max_tool_result_chars, self.context_window_tokens)  # ~3 chars per token: a third of the window
        return self.max_tool_result_chars


def load_env_file(paths: list[Path] | None = None) -> list[str]:
    """Reads KEY=VALUE lines from code/.env (then the repo root .env) into the environment. A variable
    already set in the shell wins. The file is gitignored and never packaged; it is a convenience for
    the provider settings and key, so secrets still reach the code only as environment variables."""
    loaded = []
    for path in paths or [CODE_DIR / ".env", REPO_ROOT / ".env"]:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = (part.strip() for part in line.split("=", 1))
            if key.startswith("export "):
                key = key[len("export "):].strip()
            value = value.strip("'\"")
            if key and value and key not in os.environ:
                os.environ[key] = value
                loaded.append(key)
    return loaded


def load_settings() -> Settings:
    load_env_file()
    return Settings()
