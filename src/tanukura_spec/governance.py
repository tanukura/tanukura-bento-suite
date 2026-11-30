# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tanukura
"""Governance contracts: PolicyDecision, ExecutionReceipt (in-toto v1.0 & compact), HLC, and Anchors."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tanukura_spec.taint import TaintLevel

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256_PREFIXED_RE = re.compile(r"^(?:sha256:)?[0-9a-fA-F]{64}$")


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class PolicyDecision(BaseModel):
    """Result returned by `PolicyPort.evaluate`."""

    model_config = ConfigDict(extra="forbid")

    decision: Literal["ALLOW", "DENY", "ALLOW_WITH_APPROVAL"] = Field(...)
    policy_bundle_id: str = Field(default="")
    policy_bundle_sha256: str = Field(default="")
    reason_code: str = Field(default="")
    reason: str = Field(default="")
    rule_id: str = Field(default="")
    violated_rule_id: str | None = Field(default=None)
    approval_token_id: str | None = Field(default=None)

    @model_validator(mode="after")
    def _validate_approval_token(self) -> PolicyDecision:
        if self.decision == "ALLOW_WITH_APPROVAL":
            if not self.approval_token_id or not self.approval_token_id.strip():
                raise ValueError("approval_token_id must be non-empty when decision is ALLOW_WITH_APPROVAL")
        return self


class HLCStamp(BaseModel):
    """Monotonic Hybrid Logical Clock stamp (`DUR-09`)."""

    model_config = ConfigDict(extra="forbid")

    wall_epoch_ms: int = Field(..., ge=0)
    logical: int = Field(default=0, ge=0)
    boot_epoch: int = Field(default=0, ge=0)
    clock_skew_ms: int = Field(default=0)


class InTotoSubject(BaseModel):
    """Subject entry inside an in-toto v1.0 Statement."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1)
    digest: dict[str, str] = Field(..., min_length=1)


class ReceiptActor(BaseModel):
    """Actor section of an ExecutionReceipt predicate."""

    model_config = ConfigDict(extra="forbid")

    principal_hash: str = Field(default="")
    spiffe_id: str = Field(default="")
    cartridge_id: str = Field(..., min_length=1)
    cartridge_version: str = Field(default="0.1.0")
    cartridge_digest: str = Field(default="")


class ReceiptInputs(BaseModel):
    """Inputs section of an ExecutionReceipt predicate."""

    model_config = ConfigDict(extra="forbid")

    operation: str = Field(..., min_length=1)
    input_sha256: str = Field(...)
    taint_level: TaintLevel = Field(default=TaintLevel.TRUSTED_USER)
    idempotency_key: str = Field(default="")

    @field_validator("input_sha256")
    @classmethod
    def _check_input_sha256(cls, v: str) -> str:
        if not _SHA256_PREFIXED_RE.match(v):
            raise ValueError("input_sha256 must be a valid 64-character hex SHA-256 digest")
        return v


class ReceiptArtifacts(BaseModel):
    """Artifacts section of an ExecutionReceipt predicate."""

    model_config = ConfigDict(extra="forbid")

    model_id: str = Field(default="")
    model_sha256: str = Field(default="")
    sandbox_profile: str = Field(default="")
    output_sha256: str = Field(default="")


class ReceiptGovernance(BaseModel):
    """Governance section of an ExecutionReceipt predicate."""

    model_config = ConfigDict(extra="forbid")

    policy_engine: str = Field(default="google-cel-v1")
    policy_bundle_id: str = Field(default="")
    policy_bundle_sha256: str = Field(default="")
    policy_decision: Literal["ALLOW", "DENY", "ALLOW_WITH_APPROVAL"] = Field(default="ALLOW")
    human_approval_jws_thumbprint: str | None = Field(default=None)
    eval_status: str = Field(default="PASS")


class ReceiptTelemetry(BaseModel):
    """Telemetry section of an ExecutionReceipt predicate."""

    model_config = ConfigDict(extra="forbid")

    duration_ms: int = Field(default=0, ge=0)
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    estimated_cost_usd: float = Field(default=0.0, ge=0.0)


class ReceiptMerkleBatch(BaseModel):
    """Merkle batch inclusion metadata for an ExecutionReceipt predicate."""

    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(..., min_length=1)
    batch_merkle_root: str = Field(..., min_length=1)
    merkle_inclusion_proof: list[str] = Field(default_factory=list, max_length=8)


class SignatureEntry(BaseModel):
    """RFC 7515 JWS signature wrapper."""

    model_config = ConfigDict(extra="forbid")

    alg: str = Field(default="EdDSA", min_length=1)
    kid: str = Field(..., min_length=1)
    jws: str = Field(..., min_length=1)


class ReceiptSignatures(BaseModel):
    """Dual worker + host signatures on an ExecutionReceipt."""

    model_config = ConfigDict(extra="forbid")

    worker_claim: SignatureEntry | None = Field(default=None)
    host_attestation: SignatureEntry = Field(...)


class ExecutionReceiptPredicate(BaseModel):
    """Predicate payload for an in-toto v1.0 ExecutionReceipt statement."""

    model_config = ConfigDict(extra="forbid")

    receipt_id: str = Field(default="")
    ledger_instance_uuid: str = Field(default="")
    tenant_id: str = Field(default="tnt_default")
    workspace_id: str = Field(default="ws_local")
    workflow_run_id: str = Field(default="")
    parent_receipt_id: str | None = Field(default=None)
    seq: int = Field(default=0, ge=0)
    prev_receipt_sha256: str = Field(default="")
    decision: Literal["ALLOW", "DENY", "ALLOW_WITH_APPROVAL"] | None = Field(default=None)
    timestamp: str = Field(default_factory=_utc_now_iso)
    hlc: HLCStamp | None = Field(default=None)
    cartridge_id: str | None = Field(default=None)
    capability: str | None = Field(default=None)
    operation: str | None = Field(default=None)
    input_sha256: str | None = Field(default=None)
    output_sha256: str | None = Field(default=None)
    actor: ReceiptActor | None = Field(default=None)
    inputs: ReceiptInputs | None = Field(default=None)
    artifacts: ReceiptArtifacts | None = Field(default=None)
    governance: ReceiptGovernance | None = Field(default=None)
    telemetry: ReceiptTelemetry | None = Field(default=None)
    merkle_batch: ReceiptMerkleBatch | None = Field(default=None)

    @field_validator("prev_receipt_sha256")
    @classmethod
    def _check_prev_sha(cls, v: str) -> str:
        if v and not _SHA256_PREFIXED_RE.match(v):
            raise ValueError("prev_receipt_sha256 must be a 64-hex SHA-256 digest when provided")
        return v


class ExecutionReceipt(BaseModel):
    """Cryptographic ExecutionReceipt supporting both in-toto v1.0 Statements and compact ledger records."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    # in-toto v1.0 Statement fields
    statement_type: Literal["https://in-toto.io/Statement/v1"] | None = Field(default=None, alias="_type")
    subject: list[InTotoSubject] | None = Field(default=None)
    predicateType: str | None = Field(default=None)
    predicate: ExecutionReceiptPredicate | None = Field(default=None)
    signatures: ReceiptSignatures | None = Field(default=None)

    # Compact receipt fields
    receipt_id: str | None = Field(default=None)
    seq: int | None = Field(default=None, ge=0)
    cartridge_id: str | None = Field(default=None)
    capability: str | None = Field(default=None)
    input_sha256: str | None = Field(default=None)
    output_sha256: str | None = Field(default=None)
    prev_receipt_sha256: str | None = Field(default=None)
    batch_merkle_root: str | None = Field(default=None)
    merkle_inclusion_proof: list[str] | None = Field(default=None, max_length=8)
    host_attestation: str | None = Field(default=None)
    timestamp: str | None = Field(default=None)
    hlc: HLCStamp | None = Field(default=None)
    taint_level: TaintLevel | None = Field(default=None)
    policy_decision: Literal["ALLOW", "DENY", "ALLOW_WITH_APPROVAL"] | None = Field(default=None)

    @model_validator(mode="after")
    def _validate_receipt_shape(self) -> ExecutionReceipt:
        is_intoto = (
            self.statement_type is not None
            or self.subject is not None
            or self.predicateType is not None
            or self.predicate is not None
            or self.signatures is not None
        )
        if is_intoto:
            if self.statement_type != "https://in-toto.io/Statement/v1":
                raise ValueError("_type must be 'https://in-toto.io/Statement/v1'")
            if not self.subject:
                raise ValueError("in-toto ExecutionReceipt requires non-empty `subject`")
            if not self.predicateType or not self.predicateType.strip():
                raise ValueError("in-toto ExecutionReceipt requires non-empty `predicateType`")
            if self.predicate is None:
                raise ValueError("in-toto ExecutionReceipt requires `predicate`")
            return self

        # Compact receipt validation
        if self.seq is None or self.seq < 0:
            raise ValueError("Compact ExecutionReceipt requires `seq >= 0`")
        if not self.cartridge_id or not self.cartridge_id.strip():
            raise ValueError("Compact ExecutionReceipt requires non-empty `cartridge_id`")
        if not self.capability or not self.capability.strip():
            raise ValueError("Compact ExecutionReceipt requires non-empty `capability`")
        if not self.input_sha256 or not _SHA256_HEX_RE.match(self.input_sha256):
            raise ValueError("Compact ExecutionReceipt requires 64-hex `input_sha256`")
        if not self.output_sha256 or not _SHA256_HEX_RE.match(self.output_sha256):
            raise ValueError("Compact ExecutionReceipt requires 64-hex `output_sha256`")
        if self.prev_receipt_sha256 is not None and not _SHA256_HEX_RE.match(self.prev_receipt_sha256):
            raise ValueError("Compact ExecutionReceipt `prev_receipt_sha256` must be 64-hex SHA-256 when provided")
        if self.merkle_inclusion_proof is None or len(self.merkle_inclusion_proof) > 8:
            raise ValueError("Compact ExecutionReceipt requires `merkle_inclusion_proof` with length <= 8")
        if not self.host_attestation or not self.host_attestation.strip():
            raise ValueError("Compact ExecutionReceipt requires non-empty `host_attestation`")
        return self


class ScienceVerificationReceipt(BaseModel):
    """Verifiable scientific proof / numerical verification receipt (`axiom-arbiter`)."""

    model_config = ConfigDict(extra="forbid")

    receipt_id: str = Field(default="")
    challenge_id: str = Field(..., min_length=1)
    lean_kernel_passed: bool = Field(...)
    axioms_used: list[str] = Field(default_factory=list)
    numerical_passed: bool = Field(...)
    audit_card_sha256: str = Field(..., min_length=1)
    timestamp: str = Field(default_factory=_utc_now_iso)
    signatures: dict[str, Any] = Field(default_factory=dict)

    @field_validator("audit_card_sha256")
    @classmethod
    def _check_card_sha(cls, v: str) -> str:
        if not _SHA256_HEX_RE.match(v):
            raise ValueError("audit_card_sha256 must be a 64-hex SHA-256 digest")
        return v


class BatchAnchorHeader(BaseModel):
    """Compact signed Merkle batch anchor committed atomically and pushed to external witnesses."""

    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(..., min_length=1)
    ledger_instance_uuid: str = Field(..., min_length=1)
    boot_epoch: int = Field(..., ge=0)
    first_seq: int = Field(..., ge=0)
    last_seq: int = Field(..., ge=0)
    prev_batch_root: str = Field(..., min_length=1)
    merkle_root: str = Field(..., min_length=1)
    timestamp: str = Field(default_factory=_utc_now_iso)
    kid: str = Field(default="")
    jws: str = Field(default="")


class GenesisMigrationReceipt(BaseModel):
    """Seq-0 anchor receipt emitted when migrating legacy v0 events into ReceiptLedger."""

    model_config = ConfigDict(extra="forbid")

    event_type: Literal["ledger.genesis_from_v0.v1"] = Field(default="ledger.genesis_from_v0.v1")
    trust_tier: Literal["UNVERIFIED_LEGACY_V0"] = Field(default="UNVERIFIED_LEGACY_V0")
    seq: Literal[0] = Field(default=0)
    legacy_row_count: int = Field(..., ge=0)
    legacy_archive_sha256: str = Field(...)
    timestamp: str = Field(default_factory=_utc_now_iso)
    host_attestation: str = Field(..., min_length=1)

    @field_validator("legacy_archive_sha256")
    @classmethod
    def _check_archive_sha(cls, v: str) -> str:
        if not _SHA256_HEX_RE.match(v):
            raise ValueError("legacy_archive_sha256 must be a 64-hex SHA-256 digest")
        return v
