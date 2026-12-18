"""Load, validate and freeze role text. No model, tools or agent imports."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from string import Template

ROLES = ("orchestrator", "analyst", "implementer")
DEFAULT_PROMPTS = Path(__file__).resolve().parents[1] / "prompts" / "v4"


def _read(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain an object")
    return data


def _text(s):
    return isinstance(s, str) and bool(s.strip())


def _validate(role, spec):
    if not all(_text(spec.get(k)) for k in ("role_spec_id", "summary", "system_prompt")):
        raise ValueError(f"Missing role metadata or system prompt for {role}.")
    if not spec["role_spec_id"].startswith(role + "."):
        raise ValueError(f"Role spec ID must start with {role}.")
    if not isinstance(spec.get("constraints"), list) or not all(map(_text, spec["constraints"])):
        raise ValueError(f"{role}: constraints must be a list of strings.")
    duties = spec.get("duties")
    if not isinstance(duties, dict) or not all(_text(k) and _text(v) for k, v in duties.items()):
        raise ValueError(f"{role}: duties must map duty IDs to non-empty text.")


@dataclass(frozen=True)
class PromptSet:
    contracts: dict
    protocol: dict

    def __post_init__(self):
        if set(self.contracts) != set(ROLES):
            raise ValueError("All three role definitions are required.")
        for role, spec in self.contracts.items():
            _validate(role, spec)
        if not all(_text(self.protocol.get(k)) for k in ("single_call", "truncated")):
            raise ValueError("Missing retry prompts in protocol.json.")
        try:
            self.protocol["truncated"].format(max_tokens=4096)
        except (IndexError, KeyError, AttributeError, ValueError) as exc:
            raise ValueError("Invalid truncated-message template.") from exc

    @property
    def digest(self):
        encoded = json.dumps([self.contracts, self.protocol], sort_keys=True, ensure_ascii=False,
                             separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    def snapshot(self):
        return {"role_contracts": deepcopy(self.contracts), "protocol": dict(self.protocol),
                "prompt_sha256": self.digest}


def load_prompts(directory=DEFAULT_PROMPTS, overrides=None):
    """Load a complete set and optionally replace individual role JSON files."""
    directory = Path(directory)
    overrides = overrides or {}
    if set(overrides) - set(ROLES):
        raise ValueError("Unknown role override.")
    templates = {}
    contracts = {}
    for role in ROLES:
        path = Path(overrides.get(role, directory / f"{role}.json"))
        spec = _read(path)
        language = spec.pop("language", "en")
        if language not in ("en", "zh"):
            raise ValueError(f"Unsupported prompt language in {path}.")
        if language not in templates:
            source = directory / ("system.zh.txt" if language == "zh" else "system.txt")
            template = Template(source.read_text(encoding="utf-8").rstrip("\r\n"))
            if not template.is_valid() or set(template.get_identifiers()) != {"intro", "constraints", "duties"}:
                raise ValueError(f"{source} must interpolate intro, constraints and duties.")
            templates[language] = template
        template = templates[language]
        if set(spec) != {"role_spec_id", "summary", "intro", "constraints", "duties"}:
            raise ValueError(f"{path} requires role_spec_id, summary, intro, constraints and duties.")
        spec["system_prompt"] = spec.pop("intro")
        _validate(role, spec)
        spec["system_prompt"] = template.substitute(
            intro=spec["system_prompt"],
            constraints="\n".join(f"- {line}" for line in spec["constraints"]),
            duties="\n".join(f"{i}. {line}" for i, line in enumerate(spec["duties"].values(), 1)),
        )
        contracts[role] = spec
    return PromptSet(contracts, _read(directory / "protocol.json"))


def frozen_prompts(private: Path, record=None):
    """Restore the exact observed configuration, never today's default for new seeds."""
    if record is None:
        record = _read(private / "private_run_record.json")
    if "prompt_sha256" in record:
        prompts = PromptSet(record["role_contracts"], record["protocol"])
        if prompts.digest != record["prompt_sha256"]:
            raise ValueError("Recorded prompts do not match their fingerprint.")
        return prompts
    # Early pilot records exported the exact role prompts to audit/roles.json.
    roles = record.get("role_contracts") or _read(private.parent / "audit" / "roles.json")
    return PromptSet(roles, _read(DEFAULT_PROMPTS / "protocol.json"))
