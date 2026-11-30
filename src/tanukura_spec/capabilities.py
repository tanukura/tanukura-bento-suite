# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tanukura
"""Strictly the 6 canonical Tier-1 Capability contracts (tanukura.*.v1)."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tanukura_spec.governance import PolicyDecision
from tanukura_spec.taint import TaintLevel

_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")

CANONICAL_CAPABILITY_IDS: tuple[str, ...] = (
    "tanukura.vault.v1",
    "tanukura.inference.v1",
    "tanukura.sandbox.v1",
    "tanukura.drift.v1",
    "tanukura.policy.v1",
    "tanukura.receipt.v1",
)

CanonicalCapabilityId = Literal[
    "tanukura.vault.v1",
    "tanukura.inference.v1",
    "tanukura.sandbox.v1",
    "tanukura.drift.v1",
    "tanukura.policy.v1",
    "tanukura.receipt.v1",
]


def _validate_sha256(value: str, field_name: str = "sha256") -> str:
    if not _SHA256_HEX_RE.match(value):
        raise ValueError(f"{field_name} must be a 64-character hex SHA-256 digest")
    return value


# ---------------------------------------------------------------------------
# 1. tanukura.vault.v1 (VaultPort)
# ---------------------------------------------------------------------------


class VaultVerifyWeightRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_uri: str = Field(..., min_length=1)
    expected_sha256: str = Field(...)
    target_runtime: Literal["vllm", "llamacpp", "ollama"] = Field(...)

    @field_validator("expected_sha256")
    @classmethod
    def _check_sha(cls, v: str) -> str:
        return _validate_sha256(v, "expected_sha256")


class VaultVerifyWeightResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vault_id: str = Field(..., min_length=1)
    verified_sha256: str = Field(...)
    format: Literal["safetensors", "gguf"] = Field(...)
    mount_path: str = Field(..., min_length=1)
    link_type: Literal["ntfs_hardlink", "posix_reflink", "apfs_clonefile", "posix_hardlink"] = Field(...)

    @field_validator("verified_sha256")
    @classmethod
    def _check_sha(cls, v: str) -> str:
        return _validate_sha256(v, "verified_sha256")


class VaultMapZeroCopyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_uri: str = Field(..., min_length=1)
    target_dir: str = Field(..., min_length=1)
    link_mode: Literal["auto", "ntfs_hardlink", "posix_reflink", "apfs_clonefile"] = Field(default="auto")


class VaultMapZeroCopyResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mount_path: str = Field(..., min_length=1)
    link_type: str = Field(..., min_length=1)
    bytes_saved: int = Field(default=0, ge=0)


class VaultResolveArtifactRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_id: str = Field(..., min_length=1)
    quantization: str | None = Field(default=None)


class VaultResolveArtifactResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_uri: str = Field(..., min_length=1)
    sha256: str = Field(...)
    format: str = Field(..., min_length=1)
    size_bytes: int = Field(..., ge=0)

    @field_validator("sha256")
    @classmethod
    def _check_sha(cls, v: str) -> str:
        return _validate_sha256(v, "sha256")


class VaultListModelsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filter_prefix: str | None = Field(default=None)


class VaultListModelsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    models: list[dict[str, Any]] = Field(default_factory=list)


class VaultPort(BaseModel):
    """Canonical contract model for `tanukura.vault.v1`."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["verify_weight", "map_zero_copy", "resolve_artifact", "list_models"] = Field(...)
    request: (
        VaultVerifyWeightRequest
        | VaultMapZeroCopyRequest
        | VaultResolveArtifactRequest
        | VaultListModelsRequest
    ) = Field(...)
    response: (
        VaultVerifyWeightResponse
        | VaultMapZeroCopyResponse
        | VaultResolveArtifactResponse
        | VaultListModelsResponse
        | None
    ) = Field(default=None)
    contract_id: Literal["tanukura.vault.v1"] = Field(default="tanukura.vault.v1")
    timeout_ms: int = Field(default=30000, ge=1)
    idempotent: bool = Field(default=True)
    receipt_type: Literal["vault.weight_verified.v1"] = Field(default="vault.weight_verified.v1")


# ---------------------------------------------------------------------------
# 2. tanukura.inference.v1 (InferencePort)
# ---------------------------------------------------------------------------


class InferenceCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_sha256: str = Field(...)
    messages: list[dict[str, Any]] = Field(..., min_length=1)
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    seed: int | None = Field(default=None)
    priority: Literal["interactive", "background_yield"] = Field(default="interactive")
    max_tokens: int = Field(default=4096, ge=1)

    @field_validator("model_sha256")
    @classmethod
    def _check_sha(cls, v: str) -> str:
        return _validate_sha256(v, "model_sha256")


class InferenceCompleteResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    output_text: str = Field(...)
    output_sha256: str = Field(...)
    tokens_in: int = Field(..., ge=0)
    tokens_out: int = Field(..., ge=0)
    tok_per_sec: float = Field(..., ge=0.0)
    yielded_count: int = Field(default=0, ge=0)

    @field_validator("output_sha256")
    @classmethod
    def _check_sha(cls, v: str) -> str:
        return _validate_sha256(v, "output_sha256")


class InferenceCompleteStreamRequest(InferenceCompleteRequest):
    model_config = ConfigDict(extra="forbid")

    stream: Literal[True] = Field(default=True)


class InferenceEmbedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_sha256: str = Field(...)
    texts: list[str] = Field(..., min_length=1)

    @field_validator("model_sha256")
    @classmethod
    def _check_sha(cls, v: str) -> str:
        return _validate_sha256(v, "model_sha256")


class InferenceEmbedResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    embeddings: list[list[float]] = Field(...)
    dimensions: int = Field(..., ge=1)


class InferenceAutoYieldCompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_sha256: str = Field(...)
    messages: list[dict[str, Any]] = Field(..., min_length=1)
    checkpoint_id: str | None = Field(default=None)
    auto_yield_cutoff_ms: int = Field(default=250, ge=1, le=250)
    max_tokens: int = Field(default=4096, ge=1)

    @field_validator("model_sha256")
    @classmethod
    def _check_sha(cls, v: str) -> str:
        return _validate_sha256(v, "model_sha256")


class InferenceAutoYieldCompleteResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    output_text: str = Field(...)
    output_sha256: str = Field(...)
    yielded: bool = Field(...)
    checkpoint_id: str | None = Field(default=None)
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)


class InferenceSparkMetricsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_history: bool = Field(default=False)


class InferenceSparkMetricsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tok_per_sec: float = Field(..., ge=0.0)
    active_workers: int = Field(..., ge=0)
    gpu_memory_used_mb: float = Field(..., ge=0.0)
    cluster_busy: bool = Field(default=False)


class InferencePort(BaseModel):
    """Canonical contract model for `tanukura.inference.v1`."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["complete", "complete_stream", "embed", "auto_yield_complete", "spark_metrics"] = Field(...)
    request: (
        InferenceCompleteRequest
        | InferenceCompleteStreamRequest
        | InferenceEmbedRequest
        | InferenceAutoYieldCompleteRequest
        | InferenceSparkMetricsRequest
    ) = Field(...)
    response: (
        InferenceCompleteResponse
        | InferenceEmbedResponse
        | InferenceAutoYieldCompleteResponse
        | InferenceSparkMetricsResponse
        | None
    ) = Field(default=None)
    contract_id: Literal["tanukura.inference.v1"] = Field(default="tanukura.inference.v1")
    timeout_ms: int = Field(default=120000, ge=1)
    idempotent: bool = Field(default=False)
    receipt_type: Literal["inference.completed.v1"] = Field(default="inference.completed.v1")


# ---------------------------------------------------------------------------
# 3. tanukura.sandbox.v1 (SandboxPort)
# ---------------------------------------------------------------------------


class SandboxVerifyPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sandbox_profile: Literal["smolvm-ephemeral", "worktree"] = Field(...)
    workspace_sha256: str = Field(...)
    command: list[str] = Field(..., min_length=1)
    network_egress: Literal["deny_all", "allowlist"] = Field(default="deny_all")
    env_allowlist: list[str] = Field(default_factory=list)

    @field_validator("workspace_sha256")
    @classmethod
    def _check_sha(cls, v: str) -> str:
        return _validate_sha256(v, "workspace_sha256")


class SandboxVerifyPatchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exit_code: int = Field(...)
    stdout_sha256: str = Field(...)
    stderr_sha256: str = Field(...)
    duration_ms: int = Field(..., ge=0)
    reclaimed_ram_mb: int = Field(default=0, ge=0)


class SandboxRunTestsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_path: str = Field(..., min_length=1)
    test_command: list[str] = Field(..., min_length=1)
    sandbox_profile: Literal["smolvm-ephemeral", "worktree"] = Field(default="worktree")
    timeout_ms: int = Field(default=300000, ge=1)


class SandboxRunTestsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exit_code: int = Field(...)
    passed: int = Field(..., ge=0)
    failed: int = Field(..., ge=0)
    stdout_sha256: str = Field(...)
    duration_ms: int = Field(..., ge=0)


class SandboxExecIsolatedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: list[str] = Field(..., min_length=1)
    sandbox_profile: Literal["smolvm-ephemeral", "worktree"] = Field(default="smolvm-ephemeral")
    network_egress: Literal["deny_all", "allowlist"] = Field(default="deny_all")
    env_allowlist: list[str] = Field(default_factory=list)


class SandboxExecIsolatedResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exit_code: int = Field(...)
    stdout_sha256: str = Field(...)
    stderr_sha256: str = Field(...)
    duration_ms: int = Field(..., ge=0)


class SandboxReclaimVmMemoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="cluster.busy", min_length=1)
    target_mb: int = Field(default=0, ge=0)


class SandboxReclaimVmMemoryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reclaimed_ram_mb: int = Field(..., ge=0)
    stopped_vms: list[str] = Field(default_factory=list)


class SandboxPort(BaseModel):
    """Canonical contract model for `tanukura.sandbox.v1`."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["verify_patch", "run_tests", "exec_isolated", "reclaim_vm_memory"] = Field(...)
    request: (
        SandboxVerifyPatchRequest
        | SandboxRunTestsRequest
        | SandboxExecIsolatedRequest
        | SandboxReclaimVmMemoryRequest
    ) = Field(...)
    response: (
        SandboxVerifyPatchResponse
        | SandboxRunTestsResponse
        | SandboxExecIsolatedResponse
        | SandboxReclaimVmMemoryResponse
        | None
    ) = Field(default=None)
    contract_id: Literal["tanukura.sandbox.v1"] = Field(default="tanukura.sandbox.v1")
    timeout_ms: int = Field(default=300000, ge=1)
    idempotent: bool = Field(default=True)
    receipt_type: Literal["sandbox.executed.v1"] = Field(default="sandbox.executed.v1")


# ---------------------------------------------------------------------------
# 4. tanukura.drift.v1 (DriftPort)
# ---------------------------------------------------------------------------


class DriftScanUpstreamRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_id: str = Field(..., min_length=1)
    upstream_repo: str = Field(..., min_length=1)
    base_sha: str = Field(..., min_length=1)
    head_sha: str = Field(..., min_length=1)
    watched_paths: list[str] = Field(default_factory=list)


class DriftScanUpstreamResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    drift_severity: Literal["NONE", "MINOR", "BREAKING", "CVE"] = Field(...)
    breaking_symbols: list[str] = Field(default_factory=list)
    worktree_branch: str = Field(default="")
    eval_gate_required: bool = Field(default=False)


class DriftTriageSurfaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_id: str = Field(..., min_length=1)
    changed_symbols: list[str] = Field(..., min_length=1)


class DriftTriageSurfaceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    drift_severity: Literal["NONE", "MINOR", "BREAKING", "CVE"] = Field(...)
    affected_cartridges: list[str] = Field(default_factory=list)
    recommended_action: str = Field(..., min_length=1)


class DriftStageParitySyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_id: str = Field(..., min_length=1)
    head_sha: str = Field(..., min_length=1)
    target_branch: str = Field(..., min_length=1)


class DriftStageParitySyncResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worktree_branch: str = Field(..., min_length=1)
    tests_passed: bool = Field(...)
    parity_sha256: str = Field(...)


class DriftScanScienceFeedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feed_url: str = Field(..., min_length=1)
    max_items: int = Field(default=20, ge=1)


class DriftScanScienceFeedResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_papers: list[dict[str, Any]] = Field(default_factory=list)
    scanned_count: int = Field(..., ge=0)


class DriftPort(BaseModel):
    """Canonical contract model for `tanukura.drift.v1`."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["scan_upstream", "triage_surface", "stage_parity_sync", "scan_science_feed"] = Field(...)
    request: (
        DriftScanUpstreamRequest
        | DriftTriageSurfaceRequest
        | DriftStageParitySyncRequest
        | DriftScanScienceFeedRequest
    ) = Field(...)
    response: (
        DriftScanUpstreamResponse
        | DriftTriageSurfaceResponse
        | DriftStageParitySyncResponse
        | DriftScanScienceFeedResponse
        | None
    ) = Field(default=None)
    contract_id: Literal["tanukura.drift.v1"] = Field(default="tanukura.drift.v1")
    timeout_ms: int = Field(default=60000, ge=1)
    idempotent: bool = Field(default=True)
    receipt_type: Literal["stream.drift_detected.v1"] = Field(default="stream.drift_detected.v1")


# ---------------------------------------------------------------------------
# 5. tanukura.policy.v1 (PolicyPort)
# ---------------------------------------------------------------------------


class PolicyEvaluateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cartridge_id: str = Field(..., min_length=1)
    operation: str = Field(..., min_length=1)
    target_resource: str = Field(..., min_length=1)
    taint_level: TaintLevel = Field(default=TaintLevel.TRUSTED_USER)
    cost_estimate_usd: float = Field(default=0.0, ge=0.0)


class PolicyBrokerSecretRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cartridge_id: str = Field(..., min_length=1)
    scope: str = Field(..., min_length=1)
    purpose: str = Field(default="")


class PolicyBrokerSecretResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    granted: bool = Field(...)
    secret_ref: str = Field(..., min_length=1)
    expires_epoch_ms: int = Field(..., ge=0)


class PolicyRequestApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cartridge_id: str = Field(..., min_length=1)
    operation: str = Field(..., min_length=1)
    params_sha256: str = Field(...)
    reason: str = Field(default="")

    @field_validator("params_sha256")
    @classmethod
    def _check_sha(cls, v: str) -> str:
        return _validate_sha256(v, "params_sha256")


class PolicyRequestApprovalResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_request_id: str = Field(..., min_length=1)
    status: Literal["PENDING_APPROVAL", "APPROVED", "DENIED"] = Field(...)


class PolicyCheckQuotaRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cartridge_id: str = Field(..., min_length=1)
    cost_estimate_usd: float = Field(default=0.0, ge=0.0)
    gpu_vram_mb: int = Field(default=0, ge=0)


class PolicyCheckQuotaResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    within_quota: bool = Field(...)
    remaining_usd_per_hour: float = Field(..., ge=0.0)
    remaining_vram_mb: int = Field(..., ge=0)


class PolicyPort(BaseModel):
    """Canonical contract model for `tanukura.policy.v1`."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["evaluate", "broker_secret", "request_approval", "check_quota"] = Field(...)
    request: (
        PolicyEvaluateRequest
        | PolicyBrokerSecretRequest
        | PolicyRequestApprovalRequest
        | PolicyCheckQuotaRequest
    ) = Field(...)
    response: (
        PolicyDecision
        | PolicyBrokerSecretResponse
        | PolicyRequestApprovalResponse
        | PolicyCheckQuotaResponse
        | None
    ) = Field(default=None)
    contract_id: Literal["tanukura.policy.v1"] = Field(default="tanukura.policy.v1")
    timeout_ms: int = Field(default=50, ge=1)
    idempotent: bool = Field(default=True)
    receipt_type: Literal["ExecutionReceipt.governance"] = Field(default="ExecutionReceipt.governance")


# ---------------------------------------------------------------------------
# 6. tanukura.receipt.v1 (ReceiptPort)
# ---------------------------------------------------------------------------


class ReceiptAppendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor: dict[str, Any] = Field(...)
    inputs: dict[str, Any] = Field(...)
    artifacts: dict[str, Any] = Field(default_factory=dict)
    governance: dict[str, Any] = Field(default_factory=dict)
    telemetry: dict[str, Any] = Field(default_factory=dict)
    worker_claim_jws: str = Field(..., min_length=1)


class ReceiptAppendResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt_id: str = Field(..., min_length=1)
    seq: int = Field(..., ge=0)
    prev_receipt_sha256: str = Field(...)
    batch_merkle_root: str = Field(..., min_length=1)
    merkle_inclusion_proof: list[str] = Field(default_factory=list, max_length=8)
    host_jws: str = Field(..., min_length=1)


class ReceiptVerifyChainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ledger_path: str = Field(..., min_length=1)
    trust_root_path: str | None = Field(default=None)
    from_seq: int = Field(default=0, ge=0)


class ReceiptVerifyChainResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    valid: bool = Field(...)
    verified_count: int = Field(..., ge=0)
    first_seq: int = Field(..., ge=0)
    last_seq: int = Field(..., ge=0)
    errors: list[str] = Field(default_factory=list)


class ReceiptExportEvidenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_run_id: str = Field(..., min_length=1)
    format: Literal["intoto", "jsonl"] = Field(default="intoto")


class ReceiptExportEvidenceResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    receipt_count: int = Field(..., ge=0)
    bundle_sha256: str = Field(...)
    statements: list[dict[str, Any]] = Field(default_factory=list)


class ReceiptAnchorBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(..., min_length=1)
    merkle_root: str = Field(..., min_length=1)
    last_seq: int = Field(..., ge=0)


class ReceiptAnchorBatchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    anchored: bool = Field(...)
    anchor_id: str = Field(..., min_length=1)
    witness_uri: str = Field(..., min_length=1)


class ReceiptPort(BaseModel):
    """Canonical contract model for `tanukura.receipt.v1`."""

    model_config = ConfigDict(extra="forbid")

    operation: Literal["append_receipt", "verify_chain", "export_evidence", "anchor_batch"] = Field(...)
    request: (
        ReceiptAppendRequest
        | ReceiptVerifyChainRequest
        | ReceiptExportEvidenceRequest
        | ReceiptAnchorBatchRequest
    ) = Field(...)
    response: (
        ReceiptAppendResponse
        | ReceiptVerifyChainResponse
        | ReceiptExportEvidenceResponse
        | ReceiptAnchorBatchResponse
        | None
    ) = Field(default=None)
    contract_id: Literal["tanukura.receipt.v1"] = Field(default="tanukura.receipt.v1")
    timeout_ms: int = Field(default=25, ge=1)
    idempotent: bool = Field(default=True)
    receipt_type: Literal["ExecutionReceipt"] = Field(default="ExecutionReceipt")


# ---------------------------------------------------------------------------
# Strictly 6 Tier-1 Capability Registry
# ---------------------------------------------------------------------------


class CapabilityContractSpec(BaseModel):
    """Metadata descriptor for one of the 6 Tier-1 Capability contracts."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    capability_id: CanonicalCapabilityId = Field(...)
    port_name: str = Field(..., min_length=1)
    operations: tuple[str, ...] = Field(..., min_length=1)
    default_timeout_ms: int = Field(..., ge=1)
    idempotent: bool = Field(...)
    receipt_type: str = Field(..., min_length=1)


TIER1_CAPABILITIES: dict[str, CapabilityContractSpec] = {
    "tanukura.vault.v1": CapabilityContractSpec(
        capability_id="tanukura.vault.v1",
        port_name="VaultPort",
        operations=("verify_weight", "map_zero_copy", "resolve_artifact", "list_models"),
        default_timeout_ms=30000,
        idempotent=True,
        receipt_type="vault.weight_verified.v1",
    ),
    "tanukura.inference.v1": CapabilityContractSpec(
        capability_id="tanukura.inference.v1",
        port_name="InferencePort",
        operations=("complete", "complete_stream", "embed", "auto_yield_complete", "spark_metrics"),
        default_timeout_ms=120000,
        idempotent=False,
        receipt_type="inference.completed.v1",
    ),
    "tanukura.sandbox.v1": CapabilityContractSpec(
        capability_id="tanukura.sandbox.v1",
        port_name="SandboxPort",
        operations=("verify_patch", "run_tests", "exec_isolated", "reclaim_vm_memory"),
        default_timeout_ms=300000,
        idempotent=True,
        receipt_type="sandbox.executed.v1",
    ),
    "tanukura.drift.v1": CapabilityContractSpec(
        capability_id="tanukura.drift.v1",
        port_name="DriftPort",
        operations=("scan_upstream", "triage_surface", "stage_parity_sync", "scan_science_feed"),
        default_timeout_ms=60000,
        idempotent=True,
        receipt_type="stream.drift_detected.v1",
    ),
    "tanukura.policy.v1": CapabilityContractSpec(
        capability_id="tanukura.policy.v1",
        port_name="PolicyPort",
        operations=("evaluate", "broker_secret", "request_approval", "check_quota"),
        default_timeout_ms=50,
        idempotent=True,
        receipt_type="ExecutionReceipt.governance",
    ),
    "tanukura.receipt.v1": CapabilityContractSpec(
        capability_id="tanukura.receipt.v1",
        port_name="ReceiptPort",
        operations=("append_receipt", "verify_chain", "export_evidence", "anchor_batch"),
        default_timeout_ms=25,
        idempotent=True,
        receipt_type="ExecutionReceipt",
    ),
}

CAPABILITY_CONTRACTS = TIER1_CAPABILITIES
TIER1_CAPABILITY_CONTRACTS = TIER1_CAPABILITIES
