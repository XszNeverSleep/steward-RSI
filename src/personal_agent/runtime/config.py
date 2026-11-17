"""Settings loaded from configs/*.yaml + environment. Secrets come only from env (.env)."""

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="", extra="ignore")

    tokenlink_api_key: SecretStr | None = None
    pa_artifacts_dir: Path | None = None
    pa_heldout_dir: Path | None = None
    pa_worktree_dir: Path | None = None
    pa_config_dir: Path = Path("configs")


def load_settings() -> Settings: ...
