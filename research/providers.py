"""Shared DeepSeek connection for execution and blind audits."""
import os
from dataclasses import dataclass
from pathlib import Path

from epistemic_mas.llm_client import DEFAULT_MAX_CALLS, OpenAICompatClient, PROVIDER_PRESETS, read_dotenv
from .storage import PROJECT_ROOT

AUDIT_TIMEOUT_SECONDS = 900


@dataclass(frozen=True)
class Connection:
    provider: str
    model: str
    files: tuple[Path, ...]

    def key_configured(self):
        cfg = read_dotenv(list(self.files))
        return any(os.environ.get(k, cfg.get(k, "")).strip()
                   for k in PROVIDER_PRESETS[self.provider]["key_vars"])


def connection():
    files = [PROJECT_ROOT / ".env"]
    cfg = read_dotenv(files)
    shared = os.environ.get("MAS_DEEPSEEK_CONFIG") or cfg.get("MAS_DEEPSEEK_CONFIG")
    if shared:
        files.append(PROJECT_ROOT / Path(shared).expanduser())
        cfg = read_dotenv(files)
    provider = (os.environ.get("MAS_DEEPSEEK_PROVIDER") or cfg.get("MAS_DEEPSEEK_PROVIDER") or "deepseek").strip().lower()
    if provider not in ("oneapi", "deepseek"):
        raise ValueError("MAS_DEEPSEEK_PROVIDER must be oneapi or deepseek.")
    default = "deepseek-v4-flash" if provider == "oneapi" else "deepseek-flash"
    model = os.environ.get("DEEPSEEK_MODEL") or cfg.get("DEEPSEEK_MODEL") or default
    return Connection(provider, model, tuple(files))


def configuration():
    """Return the dotenv paths and default model used by existing study scripts."""
    config = connection()
    return list(config.files), config.model


def deepseek(model, directory, budget=DEFAULT_MAX_CALLS):
    config = connection()
    if not model.startswith("deepseek-"):
        raise ValueError("Select a DeepSeek model with --model.")
    return OpenAICompatClient(
        provider=config.provider, model=model, config_paths=list(config.files),
        timeout=60 if config.provider == "oneapi" else 180,
        disable_thinking=True, max_calls=budget, max_retries=2, request_dir=directory,
    )


def audit_deepseek(model, directory, budget=DEFAULT_MAX_CALLS):
    """Stream blind audits on both providers, leaving execution clients unchanged."""
    client = deepseek(model, directory, budget)
    client.timeout = AUDIT_TIMEOUT_SECONDS
    client.stream = True
    # The audit protocol owns recovery. Never resubmit the same truncated
    # request with a larger limit behind the audit logger's back.
    client.auto_expand_on_truncation = False
    return client
