"""Composition root: the only place that knows concrete agents, runtime impls, verifier and optimizer."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values

from personal_agent.agents.financial.agent import FinancialAgent
from personal_agent.agents.financial.tools.executor import RetryingToolExecutor
from personal_agent.agents.health.agent import HealthAgent
from personal_agent.agents.health.context import HealthError
from personal_agent.agents.health.phone_data import PHONE_METRICS, StdioHealthSync
from personal_agent.agents.health.storage import SQLiteHealthStore
from personal_agent.agents.registry import AgentRegistry
from personal_agent.agents.steward.agent import StewardAgent
from personal_agent.agents.steward.memory import (
    EncryptedMemoryStore,
    JsonMemoryStore,
    MemoryStore,
)
from personal_agent.contracts.agent import AgentRequest
from personal_agent.runtime.config import Settings
from personal_agent.runtime.context.budget import BudgetTracker
from personal_agent.runtime.context.execution_context import ExecutionContext
from personal_agent.runtime.media.store import InMemoryMediaStore
from personal_agent.runtime.models.recording import current_recorder
from personal_agent.runtime.models.roles import load_model_roles
from personal_agent.runtime.models.routing import RoleRoutedClient
from personal_agent.runtime.storage.encrypted import EncryptedJsonStore, StoreError, decode_key
from personal_agent.runtime.tools.executor import ToolExecutor
from personal_agent.runtime.tracing.tracer import EventTracer, Tracer

REPO_ROOT = Path(__file__).resolve().parents[3]
ROLES_PATH = REPO_ROOT / "configs/models.yaml"
TRACE_DIR = REPO_ROOT / "artifacts/traces"
FALLBACK_KEY_ENV = "TOKENLINK_API_KEY"
DEFAULT_OWNER = "local"
# Local, non-secret HealthSync settings needed by the console to reach the encrypted phone cache.
# Push receiver credentials/tokens are deliberately excluded: the console only reads the cache.
LOCAL_ENV_KEYS = (
    "HEALTH_DATA_DIR", "HEALTH_ENCRYPTION_KEY", "HEALTH_USER_ID",
    "HEALTHSYNC_MCP_SCRIPT", "HEALTHSYNC_CLI", "HEALTHSYNC_DATA_DIR",
    "HEALTHSYNC_ALLOWED_TYPES", "HEALTHSYNC_OWNER_ID", "HEALTHSYNC_CACHE_CONSENT",
    "HEALTHSYNC_ALLOW_PHONE_SYNC", "HEALTHSYNC_PAIRED_HOST", "HEALTHSYNC_DELIVERY_MODE",
    "HEALTHSYNC_ENCRYPTION_KEY", "HEALTHSYNC_AUTO_ARCHIVE_DAILY",
)


def ensure_api_key() -> str | None:
    """Load TOKENLINK_API_KEY from .env into the environment; return it (or None)."""
    key = os.environ.get(FALLBACK_KEY_ENV)
    if not key:
        settings = Settings(_env_file=REPO_ROOT / ".env")
        secret = settings.tokenlink_api_key
        key = secret.get_secret_value() if secret else None
        if key:
            os.environ[FALLBACK_KEY_ENV] = key
    return key


def _load_provider_keys(names: set[str]) -> None:
    """Load the given provider key vars from repo .env into os.environ (never override).

    Each model provider may use a distinct key (e.g. hy4-flash). Without this, an
    env-only key that lives in .env but not in the process would be treated as missing
    and silently fall back to TOKENLINK_API_KEY, which is not authorized for that model.
    """
    missing = [n for n in names if n and not os.environ.get(n)]
    if not missing or not (REPO_ROOT / ".env").exists():
        return
    values = dotenv_values(REPO_ROOT / ".env")
    for name in missing:
        value = values.get(name)
        if value:
            os.environ.setdefault(name, value)


def build_models(*, models_path: Path = ROLES_PATH, media: InMemoryMediaStore | None = None):
    """Role-routed client: steward -> hy4, sub_agent -> hy4-flash.

    When the hy4-flash key is not configured, that provider reuses TOKENLINK_API_KEY
    (same tokenlink service). The key value is never logged or copied into configs.
    """
    ensure_api_key()
    providers, roles = load_model_roles(str(models_path))
    _load_provider_keys({p.api_key_env for p in providers.values()})
    flash = providers.get("tokenlink_hy4_flash")
    if flash is not None and not os.getenv(flash.api_key_env):
        providers["tokenlink_hy4_flash"] = flash.model_copy(update={"api_key_env": FALLBACK_KEY_ENV})
    return RoleRoutedClient(providers, roles, media=media)


def _health_tool_observer(event: dict) -> None:
    """Forward health's tool events to the per-turn recorder, when one is active."""
    recorder = current_recorder()
    if recorder is None:
        return
    kind = str(event.get("type") or "tool_event")
    recorder.record_tool(kind, event, agent="health")


def load_local_env(path: Path | None = None) -> dict[str, str]:
    """Copy health storage settings from repo .env into os.environ without overriding."""
    env_path = path or REPO_ROOT / ".env"
    if not env_path.exists():
        return {}
    values = {
        key: value
        for key, value in dotenv_values(env_path).items()
        if key in LOCAL_ENV_KEYS and value
    }
    for key, value in values.items():
        os.environ.setdefault(key, value)
    return values


def build_health_store():
    """Encrypted store when both env vars are set; ephemeral only when both are absent."""
    directory = (os.environ.get("HEALTH_DATA_DIR") or "").strip()
    raw_key = (os.environ.get("HEALTH_ENCRYPTION_KEY") or "").strip()
    if not directory and not raw_key:
        from personal_agent.evaluation.testbench.adapters import MemoryHealthStore

        return MemoryHealthStore()
    if not directory or not raw_key:
        raise HealthError("HEALTH_DATA_DIR 与 HEALTH_ENCRYPTION_KEY 必须同时配置")
    path = Path(directory)
    if not path.is_absolute():
        path = REPO_ROOT / path
    try:
        key = decode_key(raw_key)
    except StoreError as exc:
        raise HealthError(str(exc)) from exc
    return SQLiteHealthStore(path / "health.sqlite3", key)


def build_memory_store(store, *, owner: str = DEFAULT_OWNER) -> MemoryStore:
    """Same backend as health when encrypted; plaintext JSON only in ephemeral dev mode."""
    if isinstance(store, EncryptedJsonStore):
        return EncryptedMemoryStore(store, owner=owner)
    return JsonMemoryStore(owner=owner)


def migrate_legacy_memory(store, *, owner: str = DEFAULT_OWNER) -> bool:
    """Move an old plaintext memory file into the encrypted store, then delete it."""
    if not isinstance(store, EncryptedJsonStore):
        return False
    legacy = JsonMemoryStore(owner=owner).path
    return EncryptedMemoryStore(store, owner=owner).migrate_json(legacy)


def build_phone_provider(owner: str) -> StdioHealthSync | None:
    """Wire the local encrypted phone cache only for its explicitly configured owner.

    The cache AAD binds HEALTHSYNC_OWNER_ID, so an account/testbench owner must never
    inherit a provider that decrypts another principal's samples.
    """
    if os.environ.get("HEALTHSYNC_CACHE_CONSENT") != "yes":
        return None
    if os.environ.get("HEALTHSYNC_OWNER_ID", "") == owner:
        return StdioHealthSync.from_env(owner)
    # Per-account caches written by the phone upload receiver: each account owner reads only
    # its own directory, and the AAD binds the owner so files cannot be swapped between them.
    from personal_agent.cli.phone_accounts import phone_dir_for

    directory = phone_dir_for(owner)
    script = os.environ.get("HEALTHSYNC_MCP_SCRIPT")
    if directory is None or not script:
        return None
    metrics = set(os.environ.get("HEALTHSYNC_ALLOWED_TYPES", "").split(",")) - {""}
    if not metrics or not metrics <= PHONE_METRICS:
        return None
    env = dict(os.environ, HEALTHSYNC_DATA_DIR=str(directory), HEALTHSYNC_DELIVERY_MODE="upload",
               HEALTHSYNC_ALLOW_PHONE_SYNC="no")
    return StdioHealthSync(Path(script), owner, metrics, env=env)


def build_agent_registry(*, owner: str = DEFAULT_OWNER, models=None, store=None, memory=None) -> AgentRegistry:
    store = store if store is not None else build_health_store()

    def memory_factory(memory_owner: str) -> MemoryStore:
        return build_memory_store(store, owner=memory_owner)

    phone = build_phone_provider(owner)
    registry = AgentRegistry()
    registry.register(FinancialAgent())
    # Health must run without a cost cap (it refuses all model calls when one is set),
    # so the Steward drops the policy it hands to this agent.
    registry.register(
        HealthAgent(
            owner=owner,
            store=store,
            allow_model_data=True,
            health_data=phone,
            phone_metrics=phone.allowed_metrics if phone else frozenset(),
            allow_phone_sync=phone is not None and os.environ.get("HEALTHSYNC_ALLOW_PHONE_SYNC") == "yes",
            # Owner has authorised sending health values to the configured model, so the reply
            # writer can answer sleep/steps questions with real numbers instead of asking for consent.
            allow_phone_values_to_model=phone is not None,
            model_phone_metrics=phone.allowed_metrics if phone else frozenset(),
            auto_archive_daily=phone is not None and os.environ.get("HEALTHSYNC_AUTO_ARCHIVE_DAILY") == "yes",
            observer=_health_tool_observer,
        ),
        bindings={"policy": None},
    )
    registry.register(StewardAgent(registry, memory=memory if memory is not None else memory_factory))
    return registry


def build_context(
    request: AgentRequest,
    *,
    models=None,
    tracer: Tracer | None = None,
    media: InMemoryMediaStore | None = None,
    tools: ToolExecutor | None = None,
    stream=None,
) -> ExecutionContext:
    return ExecutionContext(
        request=request,
        models=models if models is not None else build_models(),
        # Financial F7 calls ctx.tools; without an executor every quote silently becomes "no data".
        tools=tools if tools is not None else RetryingToolExecutor(),
        tracer=tracer if tracer is not None else EventTracer(request.trace_id, task_id=request.task_id),
        budget=BudgetTracker(request.budget),
        media=media if media is not None else InMemoryMediaStore(),
        profiles=None,
        policy=None,
        stream=stream,
    )
