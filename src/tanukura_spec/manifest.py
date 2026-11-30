# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tanukura
"""Canonical CartridgeManifest (cartridge.yaml) and BentoEvent contracts."""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tanukura_spec.capabilities import CanonicalCapabilityId

_KEBAB_CASE_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

_TOP_LEVEL_MANIFEST_KEYS: frozenset[str] = frozenset(
    {
        "apiVersion",
        "kind",
        "metadata",
        "spec",
        "runtime",
        "capabilities",
        "events",
        "permissions",
        "resilience",
        "supply_chain",
        "lifecycle",
        "ui",
        # Compact flat-shape aliases
        "id",
        "name",
        "version",
        "tier",
        "owner",
        "license",
        "provides",
        "requires",
    }
)

_SPEC_SECTION_KEYS: frozenset[str] = frozenset(
    {
        "runtime",
        "capabilities",
        "provides",
        "requires",
        "events",
        "permissions",
        "resilience",
        "supply_chain",
        "lifecycle",
        "ui",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _parse_yaml_scalar(raw: str) -> Any:
    s = raw.strip()
    if s == "" or s in ("null", "Null", "NULL", "~"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith('"'):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return s[1:-1]
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return [_parse_yaml_scalar(part) for part in _split_inline_items(inner)]
    if s.startswith("{") and s.endswith("}"):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            pass
    if re.match(r"^-?\d+$", s):
        return int(s)
    if re.match(r"^-?\d+\.\d+$", s):
        return float(s)
    return s


def _split_inline_items(text: str) -> list[str]:
    items: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    depth = 0
    for ch in text:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                items.append("".join(cur).strip())
                cur = []
                continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _parse_yaml_subset(raw_yaml: str) -> dict[str, Any]:
    """Pure-Python YAML subset parser supporting cartridge.yaml and JSON."""
    stripped = raw_yaml.strip()
    if not stripped:
        return {}
    if stripped.startswith("{"):
        loaded = json.loads(stripped)
        if not isinstance(loaded, dict):
            raise ValueError("Manifest YAML/JSON root must be a mapping")
        return loaded

    tokens: list[tuple[int, str]] = []
    for raw_line in raw_yaml.splitlines():
        no_comment = _strip_yaml_comment(raw_line).rstrip()
        if not no_comment.strip():
            continue
        if no_comment.strip() in ("---", "..."):
            continue
        indent = len(no_comment) - len(no_comment.lstrip(" "))
        tokens.append((indent, no_comment.strip()))

    if not tokens:
        return {}

    def _parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        if idx >= len(tokens):
            return {}, idx
        first_indent, first_text = tokens[idx]
        if first_text.startswith("- ") or first_text == "-":
            return _parse_list(idx, first_indent)
        return _parse_dict(idx, first_indent)

    def _parse_list(idx: int, base_indent: int) -> tuple[list[Any], int]:
        result: list[Any] = []
        while idx < len(tokens):
            indent, text = tokens[idx]
            if indent < base_indent:
                break
            if indent > base_indent:
                break
            if not (text.startswith("- ") or text == "-"):
                break
            rest = text[1:].strip() if text == "-" else text[2:].strip()
            idx += 1
            if not rest:
                if idx < len(tokens) and tokens[idx][0] > indent:
                    child, idx = _parse_block(idx, tokens[idx][0])
                    result.append(child)
                else:
                    result.append(None)
            elif (": " in rest or rest.endswith(":")) and not rest.startswith(('"', "'", "{", "[")):
                k, v_str = rest.split(":", 1)
                item_dict: dict[str, Any] = {}
                key = k.strip()
                v_clean = v_str.strip()
                if v_clean:
                    item_dict[key] = _parse_yaml_scalar(v_clean)
                elif idx < len(tokens) and tokens[idx][0] > indent + 2:
                    child, idx = _parse_block(idx, tokens[idx][0])
                    item_dict[key] = child
                else:
                    item_dict[key] = {}
                if idx < len(tokens) and tokens[idx][0] > indent:
                    cont, idx = _parse_dict(idx, indent + 1)
                    item_dict.update(cont)
                result.append(item_dict)
            else:
                result.append(_parse_yaml_scalar(rest))
        return result, idx

    def _parse_dict(idx: int, min_indent: int) -> tuple[dict[str, Any], int]:
        result: dict[str, Any] = {}
        block_indent = tokens[idx][0] if idx < len(tokens) else min_indent
        while idx < len(tokens):
            indent, text = tokens[idx]
            if indent < min_indent or indent < block_indent:
                break
            if text.startswith("- ") or text == "-":
                break
            if ":" not in text:
                raise ValueError(f"Invalid YAML mapping line: {text!r}")
            k, v_str = text.split(":", 1)
            key = k.strip().strip("\"'")
            v_clean = v_str.strip()
            idx += 1
            if v_clean:
                result[key] = _parse_yaml_scalar(v_clean)
            elif idx < len(tokens) and (
                tokens[idx][0] > indent
                or (tokens[idx][0] == indent and (tokens[idx][1].startswith("- ") or tokens[idx][1] == "-"))
            ):
                child, idx = _parse_block(idx, tokens[idx][0])
                result[key] = child
            else:
                result[key] = {}
        return result, idx

    parsed, _ = _parse_block(0, 0)
    if not isinstance(parsed, dict):
        raise ValueError("Manifest root must be a mapping")
    return parsed


class CartridgeMetadata(BaseModel):
    """Metadata header for `cartridge.yaml`."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1)
    name: str = Field(default="")
    version: str = Field(default="0.1.0", min_length=1)
    tier: Literal["tier1_kernel", "tier2_capability", "tier3_product"] = Field(default="tier3_product")
    owner: str = Field(default="platform-eng")
    license: str = Field(default="Apache-2.0", min_length=1)

    @field_validator("version", mode="before")
    @classmethod
    def _coerce_numeric_version(cls, v: Any) -> Any:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return str(v)
        return v

    @field_validator("id")
    @classmethod
    def _validate_kebab_id(cls, v: str) -> str:
        if not _KEBAB_CASE_RE.match(v):
            raise ValueError(f"Cartridge id {v!r} must be lowercase kebab-case (^[a-z0-9]+(?:-[a-z0-9]+)*$)")
        return v

    @model_validator(mode="after")
    def _default_name(self) -> CartridgeMetadata:
        if not self.name:
            self.name = self.id
        return self


class CartridgeResources(BaseModel):
    """Resource and concurrency limits for a supervised Cartridge worker."""

    model_config = ConfigDict(extra="forbid")

    max_memory_mb: int = Field(default=1024, ge=1)
    max_gpu_vram_mb: int = Field(default=0, ge=0)
    startup_timeout_ms: int = Field(default=5000, ge=1)
    idle_ttl_seconds: int = Field(default=300, ge=0)
    max_concurrent_requests: int = Field(default=4, ge=1)
    max_queue_depth: int = Field(default=32, ge=1)


class CartridgeRuntime(BaseModel):
    """Execution transport and isolation configuration for a Cartridge."""

    model_config = ConfigDict(extra="forbid")

    transport: Literal[
        "stdio",
        "uds",
        "named_pipe",
        "grpc_mtls",
        "http_loopback",
        "tanukura-wire/v1",
    ] = Field(default="stdio")
    entrypoint: list[str] = Field(default_factory=list)
    isolation: Literal["process", "container", "microvm", "wasm_component"] = Field(default="process")
    resources: CartridgeResources = Field(default_factory=CartridgeResources)


class CapabilityProvision(BaseModel):
    """A Tier-1 capability provided by this Cartridge."""

    model_config = ConfigDict(extra="forbid")

    contract: CanonicalCapabilityId = Field(...)
    operations: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_provision(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"contract": data}
        if isinstance(data, dict):
            out = dict(data)
            if "capability" in out and "contract" not in out:
                out["contract"] = out.pop("capability")
            return out
        return data


class CapabilityRequirement(BaseModel):
    """A Tier-1 capability required (optionally or strictly) by this Cartridge."""

    model_config = ConfigDict(extra="forbid")

    contract: CanonicalCapabilityId = Field(...)
    optional: bool = Field(default=False)

    @model_validator(mode="before")
    @classmethod
    def _normalize_requirement(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"contract": data}
        if isinstance(data, dict):
            out = dict(data)
            if "capability" in out and "contract" not in out:
                out["contract"] = out.pop("capability")
            return out
        return data


class CartridgeCapabilities(BaseModel):
    """Provided and required Tier-1 capability declarations."""

    model_config = ConfigDict(extra="forbid")

    provides: list[CapabilityProvision] = Field(default_factory=list)
    requires: list[CapabilityRequirement] = Field(default_factory=list)


class CartridgeEvents(BaseModel):
    """Event topics published and subscribed by a Cartridge."""

    model_config = ConfigDict(extra="forbid")

    publishes: list[str] = Field(default_factory=list)
    subscribes: list[str] = Field(default_factory=list)


class NetworkEgressPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["deny_all", "allowlist"] = Field(default="deny_all")
    domains: list[str] = Field(default_factory=list)


class FilesystemPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    read: list[str] = Field(default_factory=list)
    write: list[str] = Field(default_factory=list)


class SecretScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: str = Field(..., min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _coerce_str(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"scope": data}
        return data


class TaintPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    allow_egress_when_tainted: bool = Field(default=False)


class CartridgePermissions(BaseModel):
    """Host-enforced PolicyPort permissions declared in `cartridge.yaml`."""

    model_config = ConfigDict(extra="forbid")

    network_egress: NetworkEgressPolicy = Field(default_factory=NetworkEgressPolicy)
    filesystem: FilesystemPolicy = Field(default_factory=FilesystemPolicy)
    secrets: list[SecretScope] = Field(default_factory=list)
    pii_access: bool = Field(default=False)
    taint_policy: TaintPolicy = Field(default_factory=TaintPolicy)
    require_human_approval_for: list[str] = Field(default_factory=list)


class CircuitBreakerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_errors_per_minute: int = Field(default=10, ge=1)
    max_cost_usd_per_hour: float = Field(default=5.0, ge=0.0)
    cooldown_seconds: int = Field(default=60, ge=1)


class CartridgeResilience(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fallback_adapter: str = Field(default="none")
    circuit_breaker: CircuitBreakerConfig = Field(default_factory=CircuitBreakerConfig)


class CartridgeSupplyChain(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sbom_path: str = Field(default="sbom.cdx.json")
    signature_path: str = Field(default="cartridge.sig")


class CartridgeLifecycle(BaseModel):
    """Lifecycle status and mandatory sunset bounds for experimental/quarantined cartridges."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["quarantined_draft", "experimental", "certified", "active", "deprecated"] = Field(
        default="active"
    )
    sunset_date: str = Field(default="")
    eval_suite: str = Field(default="evals/golden.yaml")

    @field_validator("sunset_date", mode="before")
    @classmethod
    def _coerce_sunset_date(cls, value: Any) -> Any:
        """Accept a YAML/JSON-parsed `date`/`datetime` and normalise it to ISO-8601 text."""
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        return value

    @model_validator(mode="after")
    def _enforce_sunset_bounds(self) -> CartridgeLifecycle:
        if self.status in ("experimental", "quarantined_draft"):
            if not self.sunset_date or not self.sunset_date.strip():
                raise ValueError(f"sunset_date is mandatory when lifecycle.status == '{self.status}'")
            raw = self.sunset_date.strip()
            try:
                if "T" in raw or "t" in raw:
                    parsed_date = datetime.fromisoformat(raw).date()
                else:
                    parsed_date = date.fromisoformat(raw)
            except ValueError as exc:
                raise ValueError(f"Invalid ISO-8601 sunset_date: {self.sunset_date!r}") from exc
            delta_days = (parsed_date - date.today()).days
            max_days = 60 if self.status == "experimental" else 45
            if delta_days < 0 or delta_days > max_days:
                raise ValueError(
                    f"sunset_date {self.sunset_date!r} for status '{self.status}' "
                    f"must be between 0 and {max_days} days from today (got {delta_days} days)"
                )
        return self


class CartridgeUI(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mount_path: str = Field(default="")
    nav_label: str = Field(default="")
    slots: list[str] = Field(default_factory=list)


class CartridgeManifest(BaseModel):
    """Canonical `cartridge.yaml` specification adhering strictly to the 6 Tier-1 Capabilities."""

    model_config = ConfigDict(extra="forbid")

    apiVersion: Literal["tanukura.dev/v1"] = Field(default="tanukura.dev/v1")
    kind: Literal["Cartridge"] = Field(default="Cartridge")
    metadata: CartridgeMetadata = Field(...)
    runtime: CartridgeRuntime = Field(default_factory=CartridgeRuntime)
    capabilities: CartridgeCapabilities = Field(default_factory=CartridgeCapabilities)
    events: CartridgeEvents = Field(default_factory=CartridgeEvents)
    permissions: CartridgePermissions = Field(default_factory=CartridgePermissions)
    resilience: CartridgeResilience = Field(default_factory=CartridgeResilience)
    supply_chain: CartridgeSupplyChain = Field(default_factory=CartridgeSupplyChain)
    lifecycle: CartridgeLifecycle = Field(default_factory=CartridgeLifecycle)
    ui: CartridgeUI = Field(default_factory=CartridgeUI)

    @property
    def id(self) -> str:
        return self.metadata.id

    @model_validator(mode="before")
    @classmethod
    def _normalize_shapes(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        unknown_top = set(data.keys()) - _TOP_LEVEL_MANIFEST_KEYS
        if unknown_top:
            return data

        out = dict(data)

        # Support E2E Tier 1 nested `spec` wrapper
        if "spec" in out:
            spec_block = out.pop("spec")
            if not isinstance(spec_block, dict):
                raise ValueError("`spec` section must be a mapping")
            unknown_spec = set(spec_block.keys()) - _SPEC_SECTION_KEYS
            if unknown_spec:
                raise ValueError(f"Unknown keys in CartridgeManifest spec section: {sorted(unknown_spec)}")
            for k, v in spec_block.items():
                if k not in out:
                    out[k] = v

        # Support compact flat shape (`id`, `version`, `license`, `provides`, ...)
        flat_meta_keys = ("id", "name", "version", "tier", "owner", "license")
        if "metadata" not in out and "id" in out:
            meta: dict[str, Any] = {}
            for mk in flat_meta_keys:
                if mk in out:
                    meta[mk] = out.pop(mk)
            out["metadata"] = meta

        # Normalize top-level `provides` / `requires` into `capabilities`
        if ("provides" in out or "requires" in out) and "capabilities" not in out:
            caps: dict[str, Any] = {}
            if "provides" in out:
                caps["provides"] = out.pop("provides")
            if "requires" in out:
                caps["requires"] = out.pop("requires")
            out["capabilities"] = caps

        return out

    @classmethod
    def from_yaml(cls, raw_yaml: str | Any) -> CartridgeManifest:
        """Parse YAML/JSON text — or a path-like object exposing `read_text()` — into a validated manifest."""
        text = raw_yaml.read_text(encoding="utf-8-sig") if hasattr(raw_yaml, "read_text") else raw_yaml
        return cls.model_validate(_parse_yaml_subset(text))

    model_validate_yaml = from_yaml


class BentoEvent(BaseModel):
    """Standardized cross-app event envelope shared over the Bento Event Bus."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(default_factory=lambda: f"evt_{uuid.uuid4().hex[:14]}")
    topic: str = Field(..., min_length=1)
    source_app: str = Field(..., min_length=1)
    timestamp: str = Field(default_factory=_utc_now_iso)
    payload: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str = Field(default="")
