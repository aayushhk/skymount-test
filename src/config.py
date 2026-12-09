"""Single source of truth for environment variables and service constants."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from src.errors import ConfigurationError

APPROVED_DOC_STATUS = "Approved current"
VALID_MODEL_PROVIDERS = frozenset({"anthropic", "stub"})
VALID_CRM_FAULTS = frozenset(
    {"none", "error", "timeout_before_save", "timeout_after_save"}
)
FORBIDDEN_OPERATOR_NAMES = frozenset(
    {"model", "llm", "ai", "claude", "assistant", "bot", "system", "auto"}
)

DEFAULT_MODEL_PROVIDER = "anthropic"
DEFAULT_MODEL_NAME = "claude-sonnet-4-20250514"
DEFAULT_APP_HOST = "127.0.0.1"
DEFAULT_APP_PORT = 8000
DEFAULT_CRM_HOST = "127.0.0.1"
DEFAULT_CRM_PORT = 8001
DEFAULT_CRM_BASE_URL = f"http://{DEFAULT_CRM_HOST}:{DEFAULT_CRM_PORT}"
DEFAULT_MCP_HOST = "127.0.0.1"
DEFAULT_MCP_PORT = 8002
DEFAULT_APP_BASE_URL = f"http://{DEFAULT_APP_HOST}:{DEFAULT_APP_PORT}"
DEFAULT_CRM_TIMEOUT_SECONDS = 3.0
DEFAULT_CRM_FAULT = "none"
DEFAULT_CRM_FAULT_DELAY_SECONDS = 6.0
DEFAULT_DOCS_DIR = Path("docs")
DEFAULT_APP_DB_PATH = Path("data/app_drafts.db")
DEFAULT_CRM_DB_PATH = Path("data/mock_crm.db")


@dataclass(frozen=True)
class Settings:
    """Immutable application and mock CRM configuration."""

    model_provider: str = DEFAULT_MODEL_PROVIDER
    model_name: str = DEFAULT_MODEL_NAME
    anthropic_api_key: str = ""
    app_host: str = DEFAULT_APP_HOST
    app_port: int = DEFAULT_APP_PORT
    app_base_url: str = DEFAULT_APP_BASE_URL
    app_db_path: Path = DEFAULT_APP_DB_PATH
    docs_dir: Path = DEFAULT_DOCS_DIR
    crm_base_url: str = DEFAULT_CRM_BASE_URL
    crm_timeout_seconds: float = DEFAULT_CRM_TIMEOUT_SECONDS
    crm_host: str = DEFAULT_CRM_HOST
    crm_port: int = DEFAULT_CRM_PORT
    crm_db_path: Path = DEFAULT_CRM_DB_PATH
    crm_fault: str = DEFAULT_CRM_FAULT
    crm_fault_delay_seconds: float = DEFAULT_CRM_FAULT_DELAY_SECONDS
    mcp_host: str = DEFAULT_MCP_HOST
    mcp_port: int = DEFAULT_MCP_PORT

    def validate(self) -> None:
        if self.model_provider not in VALID_MODEL_PROVIDERS:
            raise ConfigurationError(
                f"Unsupported MODEL_PROVIDER '{self.model_provider}'. "
                f"Must be one of: {', '.join(sorted(VALID_MODEL_PROVIDERS))}."
            )
        if self.crm_fault not in VALID_CRM_FAULTS:
            raise ConfigurationError(
                f"Unsupported CRM_FAULT '{self.crm_fault}'. "
                f"Must be one of: {', '.join(sorted(VALID_CRM_FAULTS))}."
            )
        if self.crm_timeout_seconds <= 0:
            raise ConfigurationError("CRM_TIMEOUT_SECONDS must be positive.")
        if self.crm_fault_delay_seconds < 0:
            raise ConfigurationError("CRM_FAULT_DELAY_SECONDS cannot be negative.")


def _parse_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"Environment variable {name} must be an integer.") from exc


def _parse_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"Environment variable {name} must be a number.") from exc


def load_settings(*, load_dotenv_file: bool = True) -> Settings:
    """Load and validate configuration from environment variables."""
    if load_dotenv_file:
        load_dotenv(override=False)

    settings = Settings(
        model_provider=os.getenv("MODEL_PROVIDER", DEFAULT_MODEL_PROVIDER).strip().lower(),
        model_name=os.getenv("MODEL_NAME", DEFAULT_MODEL_NAME).strip(),
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
        app_host=os.getenv("APP_HOST", DEFAULT_APP_HOST).strip(),
        app_port=_parse_int("APP_PORT", DEFAULT_APP_PORT),
        app_base_url=os.getenv("APP_BASE_URL", DEFAULT_APP_BASE_URL).strip().rstrip("/"),
        app_db_path=Path(os.getenv("APP_DB_PATH", str(DEFAULT_APP_DB_PATH))),
        docs_dir=Path(os.getenv("DOCS_DIR", str(DEFAULT_DOCS_DIR))),
        crm_base_url=os.getenv("CRM_BASE_URL", DEFAULT_CRM_BASE_URL).strip().rstrip("/"),
        crm_timeout_seconds=_parse_float("CRM_TIMEOUT_SECONDS", DEFAULT_CRM_TIMEOUT_SECONDS),
        crm_host=os.getenv("CRM_HOST", DEFAULT_CRM_HOST).strip(),
        crm_port=_parse_int("CRM_PORT", DEFAULT_CRM_PORT),
        crm_db_path=Path(os.getenv("CRM_DB_PATH", str(DEFAULT_CRM_DB_PATH))),
        crm_fault=os.getenv("CRM_FAULT", DEFAULT_CRM_FAULT).strip().lower(),
        crm_fault_delay_seconds=_parse_float(
            "CRM_FAULT_DELAY_SECONDS", DEFAULT_CRM_FAULT_DELAY_SECONDS
        ),
        mcp_host=os.getenv("MCP_HOST", DEFAULT_MCP_HOST).strip(),
        mcp_port=_parse_int("MCP_PORT", DEFAULT_MCP_PORT),
    )
    settings.validate()
    return settings
