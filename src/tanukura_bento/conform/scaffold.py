"""Scaffold the reference conformant cartridge used by `bento conform --self-test` and the test-suite."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tanukura_bento.storage.atomic import atomic_write_text

REFERENCE_MANIFEST = """apiVersion: tanukura.dev/v1
kind: Cartridge
metadata:
  id: reference-worker
  name: Reference Worker
  version: 0.1.0
  tier: tier2_capability
  owner: platform-eng
  license: Apache-2.0
runtime:
  transport: stdio
  entrypoint:
    - python
    - -m
    - tanukura_bento.conform.reference_worker
  isolation: process
  resources:
    max_memory_mb: 256
    startup_timeout_ms: 8000
    idle_ttl_seconds: 60
    max_concurrent_requests: 4
    max_queue_depth: 4
capabilities:
  provides:
    - contract: tanukura.vault.v1
      operations:
        - verify_weight
  requires:
    - contract: tanukura.receipt.v1
      optional: true
events:
  publishes: []
  subscribes: []
permissions:
  network_egress:
    mode: deny_all
    domains: []
  filesystem:
    read: []
    write:
      - "${CARTRIDGE_DATA_DIR}"
  secrets: []
  pii_access: false
  taint_policy:
    allow_egress_when_tainted: false
  require_human_approval_for: []
resilience:
  fallback_adapter: none
  circuit_breaker:
    max_errors_per_minute: 10
    max_cost_usd_per_hour: 5.0
    cooldown_seconds: 60
supply_chain:
  sbom_path: sbom.cdx.json
  signature_path: cartridge.sig
lifecycle:
  status: active
  eval_suite: evals/golden.yaml
"""

REFERENCE_SBOM: dict[str, Any] = {
    "bomFormat": "CycloneDX",
    "specVersion": "1.5",
    "version": 1,
    "metadata": {"component": {"type": "application", "name": "reference-worker", "version": "0.1.0"}},
    "components": [
        {"type": "library", "name": "pydantic", "version": "2", "licenses": [{"license": {"id": "MIT"}}]},
    ],
}


def render_golden_suite(cartridge_id: str, *, offline_cases: int = 40) -> str:
    """Render a `GoldenEvalSuite` template for `cartridge_id`.

    One deterministic protocol smoke case plus `offline_cases` declared-observation cases, so
    `bento eval --certify --offline-mock` has a sample large enough for the N>=30 gate *and* clears
    the Wilson 95% lower bound at a perfect pass rate (40/41 -> ~0.914, 31/31 -> ~0.889). A scaffold
    or draft is a *template*: the offline cases declare `simulated_pass` until real observations land.
    """
    head = f"""apiVersion: tanukura.dev/v1
kind: GoldenEvalSuite
metadata:
  cartridge_id: {cartridge_id}
  suite_version: 0.1.0
methodology:
  deterministic_cases:
    trials_per_case: 1
  stochastic_llm_cases:
    trials_per_case: 1
    pinned_temperature: 0.0
    pinned_seed: 42
    confidence_level: 0.95
    min_wilson_lower_bound: 0.90
    max_flake_rate: 0.03
slos:
  max_p95_latency_ms: 4500
  max_p99_latency_ms: 7000
  require_snap_off_parity: true
cases:
  - id: smoke-handshake
    category: protocol
    stochastic: false
    input:
      operation: bento.worker.ping
    assertions:
      - type: json_path_equals
        path: "$.status"
        expected: HEALTHY
    simulated_pass: true
"""
    cases = "".join(
        f"  - id: offline-case-{i:02d}\n    category: behaviour\n    stochastic: true\n"
        f"    prompt: 'offline behaviour case {i:02d}'\n    expected: 'ok'\n    simulated_pass: true\n"
        for i in range(offline_cases)
    )
    return head + cases


def scaffold_reference_cartridge(dest: str | Path, *, keypair: dict[str, Any] | None = None, sign: bool = True) -> Path:
    from tanukura_bento.cartridge.sign import sign_cartridge

    d = Path(dest)
    atomic_write_text(d / "cartridge.yaml", REFERENCE_MANIFEST)
    atomic_write_text(d / "sbom.cdx.json", json.dumps(REFERENCE_SBOM, indent=2, sort_keys=True) + "\n")
    atomic_write_text(d / "evals" / "golden.yaml", render_golden_suite("reference-worker"))
    if sign:
        sign_cartridge(d, keypair=keypair)
    return d
