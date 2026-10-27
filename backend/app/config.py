from functools import lru_cache

import re

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

INSECURE_SECRETS = {"", "change-me"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    app_base_url: str = "http://localhost:3000"
    session_secret: str = "change-me"
    session_days: int = 7
    org_name: str = "My organization"

    database_url: str = "postgresql+psycopg://rino:rino@localhost:5432/rino"
    redis_url: str = "redis://localhost:6379/0"

    bootstrap_admin_github_login: str = ""
    github_client_id: str = ""
    github_client_secret: str = ""

    # GitHub App (repo access). The private key can be given as a file path
    # (preferred) or inline, with "\n" for line breaks.
    github_app_id: str = ""
    github_app_slug: str = ""
    github_app_private_key_path: str = ""
    github_app_private_key: str = ""
    github_webhook_secret: str = ""
    github_api_url: str = "https://api.github.com"

    dev_login_enabled: bool = False

    # Analysis (step 3+)
    # "docker" runs repo code in a throwaway container (required in production);
    # "local" runs it in a temp folder on the worker, for development only.
    sandbox_mode: str = "docker"
    sandbox_image: str = "python:{version}-slim"
    sandbox_memory: str = "2g"
    sandbox_cpus: float = 2.0
    sandbox_tools: str = "pytest pytest-timeout pylint bandit"
    run_timeout_seconds: int = 600
    per_test_timeout_seconds: int = 60
    rules_path: str = "rules.yaml"
    # Run analysis jobs in the API process instead of the RQ worker (tests only).
    jobs_inline: bool = False

    @field_validator("github_app_slug", mode="before")
    @classmethod
    def _slug_only(cls, v):
        # Accept a pasted URL like https://github.com/settings/apps/rino-local or .../apps/rino-local
        if not isinstance(v, str):
            return v
        v = v.strip().rstrip("/")
        match = re.search(r"/apps/([^/?#]+)", v)
        return (match.group(1) if match else v).lower()

    @field_validator("sandbox_mode")
    @classmethod
    def _sandbox_mode(cls, v: str) -> str:
        if v not in ("docker", "local"):
            raise ValueError("SANDBOX_MODE must be 'docker' or 'local'")
        return v

    @property
    def github_app_configured(self) -> bool:
        return bool(self.github_app_id and self.github_app_slug and (self.github_app_private_key_path or self.github_app_private_key))

    def load_github_app_private_key(self) -> str:
        if self.github_app_private_key_path:
            with open(self.github_app_private_key_path, encoding="utf-8") as fh:
                return fh.read()
        return self.github_app_private_key.replace("\\n", "\n")

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"

    @property
    def github_configured(self) -> bool:
        return bool(self.github_client_id and self.github_client_secret)

    @property
    def dev_login_allowed(self) -> bool:
        return self.dev_login_enabled and not self.is_production

    @property
    def oauth_callback_url(self) -> str:
        return f"{self.app_base_url.rstrip('/')}/api/auth/github/callback"

    @model_validator(mode="after")
    def _check_production(self) -> "Settings":
        if self.is_production:
            if self.session_secret in INSECURE_SECRETS or len(self.session_secret) < 32:
                raise ValueError("SESSION_SECRET must be a random string of 32+ characters in production")
            if self.dev_login_enabled:
                raise ValueError("DEV_LOGIN_ENABLED must be false in production")
            if self.github_app_id and len(self.github_webhook_secret) < 20:
                raise ValueError("GITHUB_WEBHOOK_SECRET must be set (20+ characters) in production")
            if self.sandbox_mode != "docker":
                raise ValueError("SANDBOX_MODE must be 'docker' in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
