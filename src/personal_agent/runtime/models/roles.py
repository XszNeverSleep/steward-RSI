import yaml
from pydantic import BaseModel, Field


class ModelRoleConfig(BaseModel):
    role: str  # steward | sub_agent | judge | ...
    provider: str
    model: str
    modalities: list[str] = Field(default_factory=lambda: ["text"])
    params: dict = Field(default_factory=dict)


class ProviderConfig(BaseModel):
    name: str
    kind: str  # openai_compat | ...
    base_url: str
    api_key_env: str
    timeout_s: float = 60.0
    max_retries: int = 2


def load_model_roles(path: str) -> tuple[dict[str, ProviderConfig], dict[str, ModelRoleConfig]]:
    with open(path, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    providers = {name: ProviderConfig(name=name, **cfg) for name, cfg in raw.get("providers", {}).items()}
    roles = {name: ModelRoleConfig(role=name, **cfg) for name, cfg in raw.get("roles", {}).items()}
    return providers, roles
