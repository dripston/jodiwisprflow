"""Settings come from environment variables only. Every key is optional: with none set the app
runs fully offline (lexicon extraction, mock calls) and the UI says which key is missing."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Read a local .env (KEY=value lines) without overriding real environment variables."""
    if not path.exists() or os.environ.get("JODI_NO_DOTENV"):
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and not key.lstrip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


@dataclass(frozen=True)
class Settings:
    # Sarvam platform key: used for fact extraction with sarvam-105b (optional)
    sarvam_api_key: str = field(default_factory=lambda: _env("SARVAM_API_KEY"))
    sarvam_llm_url: str = field(default_factory=lambda: _env("SARVAM_LLM_URL", "https://api.sarvam.ai/v1/chat/completions"))
    sarvam_llm_model: str = field(default_factory=lambda: _env("SARVAM_LLM_MODEL", "sarvam-105b"))

    # Sarvam Voice Agents: used to place real phone calls (optional)
    sarvam_agents_api_key: str = field(default_factory=lambda: _env("SARVAM_AGENTS_API_KEY"))
    sarvam_org_id: str = field(default_factory=lambda: _env("SARVAM_ORG_ID"))
    sarvam_workspace_id: str = field(default_factory=lambda: _env("SARVAM_WORKSPACE_ID"))
    sarvam_agent_id: str = field(default_factory=lambda: _env("SARVAM_AGENT_ID"))
    sarvam_agent_version: int = field(default_factory=lambda: int(_env("SARVAM_AGENT_VERSION", "1")))
    sarvam_connection_id: str = field(default_factory=lambda: _env("SARVAM_CONNECTION_ID"))
    sarvam_from_number: str = field(default_factory=lambda: _env("SARVAM_FROM_NUMBER"))
    sarvam_outbound_url: str = field(default_factory=lambda: _env(
        "SARVAM_OUTBOUND_URL",
        "https://apps.sarvam.ai/api/outbounds/v1/orgs/{org_id}/workspaces/{workspace_id}/outbounds",
    ))

    # Shared secret the Sarvam agent sends as `Authorization: Bearer ...` on hooks and tools
    tool_shared_secret: str = field(default_factory=lambda: _env("TOOL_SHARED_SECRET"))
    public_base_url: str = field(default_factory=lambda: _env("PUBLIC_BASE_URL"))

    database_path: str = field(default_factory=lambda: _env("DATABASE_PATH", str(ROOT / "data" / "jodi.db")))
    seed_demo: bool = field(default_factory=lambda: _env("SEED_DEMO", "true").lower() != "false")

    @property
    def llm_ready(self) -> bool:
        return bool(self.sarvam_api_key)

    @property
    def calls_missing(self) -> list[str]:
        needed = {
            "SARVAM_AGENTS_API_KEY": self.sarvam_agents_api_key,
            "SARVAM_ORG_ID": self.sarvam_org_id,
            "SARVAM_WORKSPACE_ID": self.sarvam_workspace_id,
            "SARVAM_AGENT_ID": self.sarvam_agent_id,
            "SARVAM_CONNECTION_ID": self.sarvam_connection_id,
            "SARVAM_FROM_NUMBER": self.sarvam_from_number,
        }
        return [k for k, v in needed.items() if not v]


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    global _settings
    _settings = None
