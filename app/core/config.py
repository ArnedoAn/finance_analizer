"""Single-owner settings; environment names are uppercase field names."""
import json
import os
from decimal import Decimal
from functools import lru_cache

from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class MailAccount(BaseModel):
    name: str
    provider: str = "custom"
    host: str = ""
    port: int = 993
    username: str
    password: SecretStr
    folder: str = "INBOX"
    ssl: bool = True
    authserv_ids: list[str] | None = None

    @model_validator(mode="after")
    def resolve_host(self):
        if not self.host:
            self.host = {"gmail": "imap.gmail.com", "yahoo": "imap.mail.yahoo.com", "icloud": "imap.mail.me.com"}.get(self.provider, "")
        if not self.host or not self.name or not self.username:
            raise ValueError("Mail account requires name, username and host (or known provider)")
        return self


class OwnAccount(BaseModel):
    """One entry of the OWN_ACCOUNTS seed file; the runtime model is the ``own_accounts`` table (``OwnAccountRow``)."""
    firefly_account: str = Field(min_length=1)
    bank: str
    kind: str = Field(pattern="^(savings|checking|credit|wallet|pocket|cash|loan)$")
    last4: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False, enable_decoding=False, hide_input_in_errors=True)
    finance_api_key: SecretStr = Field(min_length=32)
    # Legacy shared ingest key; optional. When set it is adopted as the `phone-legacy` device (see app.api.dependencies).
    phone_api_key: SecretStr | None = None
    app_name: str = "finance-analyzer"
    app_env: str = "development"
    debug: bool = False
    log_level: str = "INFO"
    log_dir: str = "logs"
    log_file: str = "finance_analyzer.log"
    log_max_bytes: int = 10485760
    log_backup_count: int = 3
    database_url: str = "sqlite+aiosqlite:///./data/finance_v3.db"
    timezone: str = "America/Bogota"
    firefly_base_url: str = ""
    firefly_api_token: SecretStr = SecretStr("")
    manual_default_account: str = "Efectivo"
    # Official TRM (datos.gov.co, SODA dataset "Tasa de Cambio Representativa del Mercado - Historico").
    trm_base_url: str = "https://www.datos.gov.co/resource/32sa-8pi3.json"
    trm_timeout_seconds: float = Field(default=10, gt=0)
    firefly_cache_ttl_minutes: int = Field(default=360, ge=0)
    mail_accounts: list[MailAccount] = Field(default_factory=list)
    # INITIAL SEED ONLY. At startup, if the ``own_accounts`` table is empty, these are imported once (audited as
    # ``own_account.seed``); afterwards the table, managed through /api/v1/own-accounts, is the only source and this
    # file is never read for accounts again. Editing it on a deployed system has no effect.
    own_accounts: list[OwnAccount] = Field(default_factory=list)
    expose_docs: bool = False
    max_amount_cop: Decimal = Decimal("50000000")
    # Alert threshold for big_amount and the default max_amount_cop of the auto-approval policy (app.services.flags).
    # The three *_AUTO_APPROVE_MAX_COP variables are gone: an environment that still sets them is ignored (extra="ignore").
    review_amount_cop: Decimal = Decimal("2000000")
    # v4 (A1): per ingest device and hour; the 429 + system_failure alert fire past it. Counted in memory per process
    # (production runs one uvicorn worker), so with N workers the effective limit is N times higher.
    ingest_max_events_per_hour: int = Field(default=120, ge=1)
    fail_after_hours: int = Field(default=72, gt=0)
    transfer_pair_window_minutes: int = Field(default=30, ge=0)
    raw_text_retention_days: int = Field(default=30, ge=1)
    # v4 Phase 2: base64 32-byte AES-GCM master key, normally via FIELD_ENCRYPTION_KEY_FILE.
    field_encryption_key: SecretStr = SecretStr("")
    # v4 Phase 5: JSON status written atomically by infra/backup/backup.sh.
    backup_status_file: str = "/var/lib/finance/backup-status.json"
    notify_min_interval_minutes: int = Field(default=15, ge=0)
    phone_silence_hours: int = Field(default=24, gt=0)
    reconcile_cron: str = "0 4 * * *"
    email_lookback_days: int = Field(default=7, ge=0)
    email_max_body_chars: int = Field(default=12000, gt=0)
    llm_base_url: str = "https://opencode.ai/inference/go/openai/v1"
    llm_api_key: SecretStr = SecretStr("")
    llm_models: str = "deepseek-v4.1-flash,hy3,mimo-v2.6-flash"
    llm_user_agent: str = "finance-analyzer/3.0"
    llm_fallback_base_url: str = "https://api.deepseek.com/v1"
    llm_fallback_api_key: SecretStr = SecretStr("")
    llm_fallback_model: str = "deepseek-chat"
    dedup_window_minutes: int = Field(default=60, ge=0)
    cycle_cron: str = "0 * * * *"
    sender_learning_cron: str = "0 3 1,15 * *"
    scheduler_enabled: bool = True
    # Nightly precompute of the dashboard snapshots (current month + previous 3), in the settings timezone.
    snapshot_precompute_cron: str = "30 4 * * *"
    # Seconds that GET /health reuses the Firefly/LLM checks (process-local); 0 checks on every request.
    health_cache_seconds: int = Field(default=30, ge=0)
    # Public base URL (no /api/v1) that the phone reaches, e.g. https://financeapi.example. POST /devices/enroll-qr puts it in the
    # QR link and the view URL; empty = the URL of the request (wrong behind a proxy that rewrites the host).
    public_api_base_url: str = ""

    @model_validator(mode="before")
    @classmethod
    def file_secrets(cls, values):
        from app.core.secrets import read_secret

        values = dict(values)
        for name in ("FINANCE_API_KEY", "PHONE_API_KEY", "DATABASE_URL", "FIREFLY_API_TOKEN", "LLM_API_KEY", "LLM_FALLBACK_API_KEY", "MAIL_ACCOUNTS", "OWN_ACCOUNTS", "FIELD_ENCRYPTION_KEY"):
            if name.lower() in values and not os.environ.get(name + "_FILE"):
                continue
            value = read_secret(name)
            if value is not None:
                values[name.lower()] = value
        for key in ("mail_accounts", "own_accounts"):
            value = values.get(key)
            if isinstance(value, str):
                values[key] = json.loads(value) if value.strip() else []
        return values

    @model_validator(mode="after")
    def unique_mail_names(self):
        phone = self.phone_api_key.get_secret_value() if self.phone_api_key is not None else None
        if phone is not None and len(phone) < 32:
            raise ValueError("PHONE_API_KEY must be at least 32 characters")
        if phone is not None and self.finance_api_key.get_secret_value() == phone:
            raise ValueError("FINANCE_API_KEY and PHONE_API_KEY must be distinct")
        names = [account.name for account in self.mail_accounts]
        if len(names) != len(set(names)):
            raise ValueError("MAIL_ACCOUNTS names must be unique")
        return self

    @model_validator(mode="after")
    def check_production_api_keys(self):
        """B1: the example files ship ``replace-with-...`` placeholders that are long enough to pass min_length.

        The variety floor only catches hand-typed or repeated keys: a random hex key (64 chars, 256 bits)
        uses at most 16 symbols and often shows 14 or 15 of them, so the threshold stays well below that.
        """
        if not self.is_production:
            return self
        for name in ("finance_api_key", "phone_api_key"):
            secret = getattr(self, name)
            value = secret.get_secret_value() if secret is not None else None
            if value is not None and (value.casefold().startswith("replace-with") or len(set(value)) < 10):
                raise ValueError(f"{name.upper()} must be a random key in production: no 'replace-with' placeholder and at least 10 distinct characters")
        return self

    @model_validator(mode="after")
    def check_public_api_base_url(self):
        from urllib.parse import urlsplit

        value = self.public_api_base_url.strip().rstrip("/")
        if value:
            parts = urlsplit(value)
            if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment or value.endswith("/api/v1"):
                raise ValueError("PUBLIC_API_BASE_URL must be an http(s) base URL without /api/v1, query or fragment")
        self.public_api_base_url = value
        return self

    @model_validator(mode="after")
    def check_field_encryption_key(self):
        from app.security.crypto import parse_key

        key = self.field_encryption_key.get_secret_value()
        if key:
            parse_key(key)
        elif self.app_env == "production":
            raise ValueError("FIELD_ENCRYPTION_KEY or FIELD_ENCRYPTION_KEY_FILE is required in production")
        return self

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
