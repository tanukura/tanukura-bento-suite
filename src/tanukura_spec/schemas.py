# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tanukura
"""Deterministic JSON Schema Draft 2020-12 generation and SHA-256 contract digests."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import BaseModel

from tanukura_spec.capabilities import (
    DriftPort,
    InferencePort,
    PolicyPort,
    ReceiptPort,
    SandboxPort,
    VaultPort,
)
from tanukura_spec.errors import BentoRpcError
from tanukura_spec.governance import ExecutionReceipt, PolicyDecision
from tanukura_spec.manifest import BentoEvent, CartridgeManifest
from tanukura_spec.wire import WireRequest

DRAFT_2020_12_URL = "https://json-schema.org/draft/2020-12/schema"

CONTRACT_MODELS: dict[str, type[BaseModel]] = {
    "vault_port": VaultPort,
    "inference_port": InferencePort,
    "sandbox_port": SandboxPort,
    "drift_port": DriftPort,
    "policy_port": PolicyPort,
    "receipt_port": ReceiptPort,
    "cartridge_manifest": CartridgeManifest,
    "bento_event": BentoEvent,
    "policy_decision": PolicyDecision,
    "execution_receipt": ExecutionReceipt,
    "wire_request": WireRequest,
    "wire_error": BentoRpcError,
}


def _enforce_strict_objects(node: Any, *, allow_open_maps: bool = True) -> None:
    if isinstance(node, dict):
        if node.get("type") == "object":
            if "properties" in node or not allow_open_maps:
                node["additionalProperties"] = False
            elif "additionalProperties" not in node:
                node["additionalProperties"] = False
        for key, value in node.items():
            if key in ("$defs", "definitions", "properties") and isinstance(value, dict):
                for sub_val in value.values():
                    _enforce_strict_objects(sub_val, allow_open_maps=allow_open_maps)
            elif key in ("anyOf", "oneOf", "allOf") and isinstance(value, list):
                for sub_val in value:
                    _enforce_strict_objects(sub_val, allow_open_maps=allow_open_maps)
            elif key == "items":
                _enforce_strict_objects(value, allow_open_maps=allow_open_maps)
    elif isinstance(node, list):
        for item in node:
            _enforce_strict_objects(item, allow_open_maps=allow_open_maps)


def build_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Build a Draft 2020-12 JSON Schema dictionary for `model` with strict object boundaries."""
    raw = model.model_json_schema()
    schema: dict[str, Any] = {"$schema": DRAFT_2020_12_URL}
    for k, v in raw.items():
        if k != "$schema":
            schema[k] = v
    _enforce_strict_objects(schema, allow_open_maps=True)
    if schema.get("type") == "object":
        schema["additionalProperties"] = False
    return schema


def export_json_schemas() -> dict[str, dict[str, Any]]:
    """Return deterministic Draft 2020-12 JSON Schemas keyed by contract slug."""
    return {name: build_json_schema(model) for name, model in CONTRACT_MODELS.items()}


def schema_sha256(schema_obj: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest of a JSON Schema object."""
    canonical = json.dumps(schema_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def compute_contract_digests() -> dict[str, str]:
    """Return canonical SHA-256 digests for all registered `tanukura-spec` contracts."""
    return {name: schema_sha256(schema_obj) for name, schema_obj in export_json_schemas().items()}
