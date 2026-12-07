"""Canonical Tanukura Tool-Chaining Registry & Agent Workflow Contract (`tanukura.workflows/v1`).

Provides a single deterministic, machine-readable workflow graph and router so both
Tanukura's own services and external AI agents can discover:

- Which tool, cartridge, or service to invoke next for a given intent or step outcome.
- Exact entrypoints (Python API, CLI, MCP action, or HTTP route), inputs, and outputs.
- Mandatory safety invariants, confirmation gates, and failure/rollback transitions.

Exposed via:
- Python API: `tanukura_bento.code_puppy.workflows` (re-exported by `tanukura_hub`)
- CLI / Slash: `/t workflows [--json]`, `/t workflow <id> [--json]`, `/t next <query> [--json]`
- Hub HTTP API: `GET /api/hub/workflows`, `GET /api/hub/workflows/{workflow_id}`, `GET /api/hub/workflows/next`
- MCP: `bento://workflows/manifest` resource + `tanukura_bento_loadout(action="workflows"|"workflow_next")`
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from tanukura_bento.manifest import BENTO_PORTS, BENTO_VERSION

WORKFLOW_SCHEMA_VERSION = "tanukura.workflows/v1"

CANONICAL_INVARIANTS: dict[str, str] = {
    "model_vault_single_source": (
        "Central Model Vault (default F:\\MODELS via model-mapper) is the sole master store "
        "for large AI weights; target apps (e.g. ComfyUI) receive zero-copy NTFS hard links (nlink >= 2)."
    ),
    "cipher_crest_streaming_verification": (
        "All downloaded weights must pass streaming NIST FIPS 180-4 SHA-256 verification via "
        "cipher-crest (8 MiB chunks) against Hugging Face LFS/Xet digests before promotion."
    ),
    "atomic_durability_ap_dur_001": (
        "Persisted state under src/tanukura_bento/ must use atomic_write_text, atomic_write_bytes, "
        "or atomic_promote_file; never raw .write_text()/.write_bytes()/os.replace()."
    ),
    "gb10_cluster_warm_rule": (
        "Never unload warm GB10 cluster models (spark-a/spark-b) during local GPU swaps unless "
        "the user explicitly requests a cluster unload."
    ),
    "explicit_download_confirmation": (
        "Never initiate multi-GB model downloads without first checking System Storage Bento "
        "headroom and receiving explicit user confirmation."
    ),
    "mcp_loadout_isolation": (
        "Preserve existing MCP tool names, schemas, and active cartridge loadout counts; use "
        "tanukura_bento_loadout or bento:// resources for control-plane discovery."
    ),
    "subgraph_api_compilation": (
        "Flatten ComfyUI UI+Subgraph templates against live /object_info, fold static ComfySwitchNode "
        "branches, and prune unreachable dead loaders before submitting POST /prompt."
    ),
    "compatible_vault_weight_substitution": (
        "Map compatible installed vault weights automatically against live /object_info combo lists "
        "(e.g. anima-base-v1.0 -> anima-preview3-base) instead of failing on minor revision drift."
    ),
    "tui_output_viewer_autopopup": (
        "Every completed ComfyUI generation records a rolling gallery receipt and automatically opens "
        "inside the interactive TUI Output Viewer (Truecolor half-block / Braille + [O] full-res)."
    ),
}


@dataclass(frozen=True)
class WorkflowStep:
    """Single deterministic node inside a Tanukura cross-tool workflow."""

    step: int
    id: str
    tool: str
    entrypoint: str
    action: str
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    transitions: dict[str, str] = field(default_factory=dict)
    requires_confirmation: bool = False
    on_failure: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "id": self.id,
            "tool": self.tool,
            "entrypoint": self.entrypoint,
            "action": self.action,
            "inputs": list(self.inputs),
            "outputs": list(self.outputs),
            "transitions": dict(self.transitions),
            "requires_confirmation": self.requires_confirmation,
            "on_failure": self.on_failure,
        }


@dataclass(frozen=True)
class WorkflowSpec:
    """Canonical end-to-end tool-chaining contract for a Tanukura domain workflow."""

    id: str
    title: str
    summary: str
    category: str
    triggers: tuple[str, ...]
    preconditions: tuple[str, ...]
    invariants: tuple[str, ...]
    steps: tuple[WorkflowStep, ...]
    cli_examples: tuple[str, ...] = ()

    def step_by_id(self, step_id: str) -> WorkflowStep | None:
        norm = _normalize_token(step_id)
        for st in self.steps:
            if _normalize_token(st.id) == norm:
                return st
        return None

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "category": self.category,
            "step_count": len(self.steps),
            "step_ids": [s.id for s in self.steps],
            "triggers": list(self.triggers),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "category": self.category,
            "triggers": list(self.triggers),
            "preconditions": list(self.preconditions),
            "invariants": list(self.invariants),
            "cli_examples": list(self.cli_examples),
            "steps": [s.to_dict() for s in self.steps],
        }


@dataclass(frozen=True)
class WorkflowRecommendation:
    """Deterministic next-tool routing decision for an agent or internal caller."""

    mode: str
    workflow_id: str
    workflow_title: str
    confidence: float
    current_step: str
    outcome: str
    next_step_id: str
    terminal: bool
    next_step: dict[str, Any] | None
    reason: str
    alternatives: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": WORKFLOW_SCHEMA_VERSION,
            "mode": self.mode,
            "workflow_id": self.workflow_id,
            "workflow_title": self.workflow_title,
            "confidence": round(self.confidence, 3),
            "current_step": self.current_step,
            "outcome": self.outcome,
            "next_step_id": self.next_step_id,
            "terminal": self.terminal,
            "next_step": self.next_step,
            "reason": self.reason,
            "alternatives": list(self.alternatives),
        }


WORKFLOW_REGISTRY: tuple[WorkflowSpec, ...] = (
    WorkflowSpec(
        id="model-provision",
        title="ROM Genie -> Model Vault -> Storage -> Download -> Cipher Crest",
        summary=(
            "Audit Cheat Code model dependencies, hard-link existing weights from the central "
            "Model Vault (zero-copy), check System Storage Bento headroom, confirm downloads, "
            "verify streaming SHA-256 via cipher-crest, and promote atomically."
        ),
        category="models",
        triggers=(
            "missing models",
            "rom genie",
            "cheat code",
            "download weights",
            "provision models",
            "safetensors",
            "hardlink vault",
            "reinstalled comfyui",
            "model pipeline",
        ),
        preconditions=(
            "Active CheatCode with CheatModelDep entries in tanukura-tui / rom_genie.",
            "Central Model Vault path resolved (default F:\\MODELS) and target app models dir accessible.",
        ),
        invariants=(
            "model_vault_single_source",
            "explicit_download_confirmation",
            "cipher_crest_streaming_verification",
            "atomic_durability_ap_dur_001",
        ),
        cli_examples=(
            "tanukura-hub workflow model-provision --json",
            "tanukura-hub next model-provision:rom_genie.audit:missing --json",
            "tanukura-hub next model-provision:cipher_crest.sha256_verify:hash_mismatch --json",
        ),
        steps=(
            WorkflowStep(
                step=1,
                id="rom_genie.audit",
                tool="tanukura-tui / rom_genie",
                entrypoint="tanukura_bento.code_puppy.model_pipeline.resolve_and_link_cheat_models",
                action="Inspect target app models directory (e.g. ComfyUI) for each CheatModelDep.",
                inputs=("cheat_code", "target_models_dir"),
                outputs=("ModelPipelinePlan", "missing_deps"),
                transitions={
                    "ok": "done",
                    "all_present": "done",
                    "missing": "model_mapper.lookup_and_hardlink",
                },
                on_failure="Report unreadable target_models_dir and abort without touching vault.",
            ),
            WorkflowStep(
                step=2,
                id="model_mapper.lookup_and_hardlink",
                tool="tanukura-tools/model-mapper",
                entrypoint="tanukura_bento.code_puppy.model_pipeline.find_in_model_vault + link_vault_file_to_target",
                action="Search central Model Vault; if found, create zero-copy NTFS hard link into target app.",
                inputs=("missing_deps", "vault_root", "target_models_dir"),
                outputs=("linked_items", "still_missing_items"),
                transitions={
                    "ok": "done",
                    "all_linked": "done",
                    "missing": "bento.disk_headroom_check",
                },
                on_failure="Cross-volume link fails cleanly; report volume mismatch instead of duplicating.",
            ),
            WorkflowStep(
                step=3,
                id="bento.disk_headroom_check",
                tool="tanukura-bento-suite / system_storage",
                entrypoint="tanukura_bento.code_puppy.model_pipeline.probe_system_storage",
                action=(
                    "Verify vault drive free_gb >= required_download_gb + safety headroom (2.0 GiB) "
                    "and prompt user for explicit 2-step confirmation before downloading."
                ),
                inputs=("vault_root", "required_download_gb", "headroom_gb"),
                outputs=("DiskVolume", "can_fit", "user_confirmed"),
                transitions={
                    "ok": "hf.download_to_vault",
                    "confirmed": "hf.download_to_vault",
                    "insufficient_space": "abort_insufficient_space",
                    "declined": "done_user_declined",
                },
                requires_confirmation=True,
                on_failure="Block download and surface free/required GiB in System Storage Bento.",
            ),
            WorkflowStep(
                step=4,
                id="hf.download_to_vault",
                tool="model_pipeline.downloader",
                entrypoint="tanukura_bento.code_puppy.model_pipeline.download_verify_and_link_models",
                action="Stream missing weights from Hugging Face into a .part staging file inside the central vault.",
                inputs=("still_missing_items", "vault_root"),
                outputs=("part_file_path", "expected_sha256"),
                transitions={
                    "ok": "cipher_crest.sha256_verify",
                    "downloaded": "cipher_crest.sha256_verify",
                    "network_error": "quarantine_delete_part",
                },
                on_failure="Delete partial .part file and record error in model_pipeline_state.json.",
            ),
            WorkflowStep(
                step=5,
                id="cipher_crest.sha256_verify",
                tool="tanukura-tools/cipher-crest",
                entrypoint="tanukura_bento.code_puppy.model_pipeline.verify_file_with_cipher_crest",
                action=(
                    "Compute streaming NIST FIPS 180-4 SHA-256 (8 MiB chunks) and compare against "
                    "authoritative Hugging Face LFS/Xet pointer SHA-256."
                ),
                inputs=("part_file_path", "expected_sha256"),
                outputs=("actual_sha256", "verified"),
                transitions={
                    "ok": "model_mapper.promote_and_hardlink",
                    "pass": "model_mapper.promote_and_hardlink",
                    "fail": "quarantine_delete_part",
                    "hash_mismatch": "quarantine_delete_part",
                },
                on_failure="Immediately delete corrupted .part file; NEVER promote or link unverified weights.",
            ),
            WorkflowStep(
                step=6,
                id="model_mapper.promote_and_hardlink",
                tool="tanukura-bento-suite / storage.atomic + model-mapper",
                entrypoint="tanukura_bento.storage.atomic.atomic_promote_file + link_vault_file_to_target",
                action=(
                    "Atomically promote verified .part file into vault master path, create NTFS hard link "
                    "into target app models dir, and persist model_pipeline_state.json."
                ),
                inputs=("part_file_path", "vault_dest", "target_dest"),
                outputs=("vault_master_path", "hardlink_path", "pipeline_receipt"),
                transitions={"ok": "done"},
                on_failure="Keep verified vault file intact; report target link failure for retry.",
            ),
        ),
    ),
    WorkflowSpec(
        id="comfyui-generate",
        title="ComfyUI ROM Genie -> Prompt -> Compile Subgraph -> Generate -> TUI Output Viewer",
        summary=(
            "Inspect the active ROM Genie ComfyUI Cheat Code manifest, craft a model-tailored prompt, "
            "compile UI+Subgraph JSON against live /object_info with compatible vault weight mapping, "
            "execute on the live GPU worker, and pull up the generated media inside the TUI Output Viewer."
        ),
        category="comfyui",
        triggers=(
            "comfyui",
            "generate image",
            "anime",
            "anima",
            "z-image",
            "draw",
            "render",
            "comfy workflow",
            "output viewer",
            "first prompt",
        ),
        preconditions=(
            "ComfyUI cartridge seated or local worker reachable on :8189 / :8188.",
            "Template weights linked in F:\\REPOS\\ComfyUI\\models or F:\\MODELS vault.",
        ),
        invariants=(
            "subgraph_api_compilation",
            "compatible_vault_weight_substitution",
            "tui_output_viewer_autopopup",
        ),
        cli_examples=(
            "/t comfy status",
            "/t comfy gen masterpiece, best quality, anime, cyberpunk tanuki samurai",
            "/t comfy view",
        ),
        steps=(
            WorkflowStep(
                step=1,
                id="rom_genie.inspect_active",
                tool="tanukura-bento-suite / comfyui_bridge",
                entrypoint="tanukura_bento.code_puppy.comfyui_bridge.get_active_comfyui_context",
                action="Inspect the active ROM Genie Cheat Code, template JSON, default prompt style, and manifest readiness.",
                inputs=("cheat_code",),
                outputs=("template_id", "defaults", "manifest", "missing_models"),
                transitions={
                    "ok": "comfyui.compile_and_submit",
                    "missing_models": "model_pipeline.prompt_download",
                },
                on_failure="Report unconfigured ComfyUI dir or missing template JSON.",
            ),
            WorkflowStep(
                step=2,
                id="model_pipeline.prompt_download",
                tool="tanukura-bento-suite / model_pipeline",
                entrypoint="tanukura_bento.code_puppy.model_pipeline.resolve_and_link_cheat_models",
                action="Auto-link vault weights and open the interactive TUI download prompt if any required tensors are missing.",
                inputs=("spec", "cheat"),
                outputs=("ModelPipelinePlan",),
                transitions={
                    "ok": "comfyui.compile_and_submit",
                    "missing": "done_await_download",
                },
                requires_confirmation=True,
                on_failure="Surface missing weights and vault headroom in TTS/ROM GENIE.",
            ),
            WorkflowStep(
                step=3,
                id="comfyui.compile_and_submit",
                tool="tanukura-bento-suite / comfyui_bridge",
                entrypoint="tanukura_bento.code_puppy.comfyui_bridge.execute_comfyui_generation",
                action="Compile UI+Subgraph workflow against /object_info, patch prompt/seed/size, POST /prompt, and wait for outputs.",
                inputs=("prompt", "negative_prompt", "width", "height", "steps", "cfg", "seed"),
                outputs=("prompt_id", "files", "primary_file", "seed"),
                transitions={
                    "ok": "tui.open_output_viewer",
                    "missing_nodes": "comfy_cli.install_nodes",
                },
                on_failure="Return ComfyUI validation/execution error without leaving orphan temp files.",
            ),
            WorkflowStep(
                step=4,
                id="comfy_cli.install_nodes",
                tool="comfy-cli",
                entrypoint="tanukura_bento.code_puppy.comfyui_bridge.install_workflow_custom_nodes",
                action="Install missing workflow custom nodes via comfy-cli (dry-run preview unless execute=True).",
                inputs=("packages", "workflow_path", "execute"),
                outputs=("returncode", "output"),
                transitions={"ok": "comfyui.compile_and_submit"},
                requires_confirmation=True,
                on_failure="Surface exact pip/comfy-cli install command.",
            ),
            WorkflowStep(
                step=5,
                id="tui.open_output_viewer",
                tool="tanukura-tui / console_deck",
                entrypoint="tanukura_bento.code_puppy.comfyui_bridge.open_output_in_tui_viewer",
                action="Push generated output into OutputViewerState and display it in the TUI (Truecolor half-block / Braille + [O] full-res).",
                inputs=("primary_file",),
                outputs=("viewer_opened",),
                transitions={"ok": "done"},
                on_failure="Keep file saved in ComfyUI/output and return absolute path in chat.",
            ),
        ),
    ),
    WorkflowSpec(
        id="model-dedup-adopt",
        title="Adopt Standalone App Models into Vault & Hard-Link Back",
        summary=(
            "Move standalone model weights (nlink == 1) out of an app directory such as ComfyUI/models "
            "into the central Model Vault (F:\\MODELS) and hard-link them back for zero duplicates."
        ),
        category="models",
        triggers=(
            "duplicate models",
            "dedup",
            "deduplicate",
            "adopt models",
            "standalone weights",
            "move comfyui models",
            "model-mapper adopt",
            "nlink",
        ),
        preconditions=(
            "Target app models folder and central Model Vault reside on the same NTFS volume (e.g. F:\\).",
            "No active inference job is writing to the model files being moved.",
        ),
        invariants=("model_vault_single_source",),
        cli_examples=(
            "tanukura-hub workflow model-dedup-adopt --json",
            "python -m model_mapper.cli adopt F:\\REPOS\\ComfyUI\\models --vault F:\\MODELS",
        ),
        steps=(
            WorkflowStep(
                step=1,
                id="model_mapper.scan_standalone",
                tool="tanukura-tools/model-mapper",
                entrypoint="model_mapper.cli adopt <app_models_dir> --vault <vault_root> --dry-run",
                action="Scan app models directory for files with st_nlink == 1 (unlinked standalone weights).",
                inputs=("app_models_dir", "vault_root"),
                outputs=("standalone_files", "already_linked_count"),
                transitions={
                    "ok": "done",
                    "none_standalone": "done",
                    "standalone_found": "model_mapper.adopt_to_vault",
                },
                on_failure="Verify paths exist on the same volume before proceeding.",
            ),
            WorkflowStep(
                step=2,
                id="model_mapper.adopt_to_vault",
                tool="tanukura-tools/model-mapper",
                entrypoint="model_mapper.cli adopt <app_models_dir> --vault <vault_root>",
                action="Move each standalone weight into central vault canonical layout and recreate NTFS hard link.",
                inputs=("standalone_files", "vault_root"),
                outputs=("adopted_count", "reclaimed_duplicate_bytes"),
                transitions={
                    "ok": "model_mapper.verify_hardlinks",
                },
                on_failure="Do not delete source unless vault target exists and matches file identity.",
            ),
            WorkflowStep(
                step=3,
                id="model_mapper.verify_hardlinks",
                tool="tanukura-tools/model-mapper",
                entrypoint="os.stat(path).st_nlink >= 2 and os.path.samefile(app_path, vault_path)",
                action="Verify 100% of app model weights have st_nlink >= 2 and point to vault masters (0 standalone).",
                inputs=("app_models_dir", "vault_root"),
                outputs=("linked_ratio", "standalone_remaining"),
                transitions={
                    "ok": "done",
                    "mismatch": "model_mapper.scan_standalone",
                },
            ),
        ),
    ),
    WorkflowSpec(
        id="cartridge-boot-hybrid",
        title="Hybrid Cartridge Boot (Warm GB10 Cluster + Local GPU Role)",
        summary=(
            "Inspect active cluster/local GPU topology via tanukura-tensor, preserve warm GB10 "
            "models, plan safe local GPU swaps on the 5060 Ti, and sync the Cartridge manifest."
        ),
        category="compute",
        triggers=(
            "boot cartridge",
            "tensor status",
            "gpu swap",
            "5060 ti",
            "gb10",
            "spark cluster",
            "lm studio",
            "vram",
            "cartridge runtime",
        ),
        preconditions=(
            "tanukura-tensor reachable (local CLI or :8760/:8766 bridge).",
            "CartridgeSpec selected in tanukura-tui Cartridge Console.",
        ),
        invariants=("gb10_cluster_warm_rule", "atomic_durability_ap_dur_001"),
        cli_examples=(
            "tanukura-hub tensor status",
            "tanukura-hub tensor plan <model>",
            "tanukura-hub workflow cartridge-boot-hybrid --json",
        ),
        steps=(
            WorkflowStep(
                step=1,
                id="tensor.preflight_status",
                tool="tanukura-tensor",
                entrypoint="/t tensor status  (tanukura_bento.code_puppy.tensor_command.handle_tensor_command)",
                action="Query live cluster (spark-a/spark-b) and local 5060 Ti VRAM / loaded model state.",
                inputs=("cluster_nodes", "local_gpu"),
                outputs=("tensor_status", "loaded_models", "free_vram_gb"),
                transitions={
                    "ok": "tensor.plan_local_swap",
                    "already_ready": "bento.sync_cartridge_manifest",
                },
                on_failure="Fall back to local-only status; do not kill remote processes on timeout.",
            ),
            WorkflowStep(
                step=2,
                id="tensor.plan_local_swap",
                tool="tanukura-tensor",
                entrypoint="/t tensor plan <target_model>  (dry-run by default; --execute only when confirmed)",
                action="Compute a dry-run local GPU swap plan while keeping warm GB10 cluster models untouched.",
                inputs=("target_role", "tensor_status"),
                outputs=("swap_plan", "requires_unload"),
                transitions={
                    "ok": "bento.sync_cartridge_manifest",
                    "swap_needed": "tensor.execute_local_swap",
                },
                requires_confirmation=True,
                on_failure="Abort swap if plan touches a warm GB10 model without explicit override.",
            ),
            WorkflowStep(
                step=3,
                id="tensor.execute_local_swap",
                tool="tanukura-tensor",
                entrypoint="/t tensor swap <target_model> --execute",
                action="Execute approved local GPU swap on workstation (never touching warm GB10 cluster).",
                inputs=("swap_plan",),
                outputs=("active_local_model",),
                transitions={"ok": "bento.sync_cartridge_manifest"},
            ),
            WorkflowStep(
                step=4,
                id="bento.sync_cartridge_manifest",
                tool="tanukura-bento-suite / cartridge_runtime",
                entrypoint="tanukura_bento.code_puppy.cartridge_runtime (atomic active_cheat_code.json + :8766 sync)",
                action="Atomically persist active cartridge/cheat-code manifest and notify live Bento bridge.",
                inputs=("cartridge_spec", "active_local_model"),
                outputs=("active_cheat_code_json",),
                transitions={"ok": "done"},
            ),
        ),
    ),
    WorkflowSpec(
        id="comfyui-easel-dispatch",
        title="ComfyUI / Tanukura Easel Generation Dispatch",
        summary=(
            "Select a ROM Genie Cheat Code, ensure required weights are provisioned from the vault, "
            "route execution through Tanukura Easel (local 5060 Ti or Spark tunnel), and verify outputs."
        ),
        category="creative",
        triggers=(
            "comfyui",
            "easel",
            "generate image",
            "flux",
            "sdxl",
            "wan video",
            "render workflow",
            "comfyui dispatch",
        ),
        preconditions=(
            "ComfyUI installed (local :8188/:8189 or Spark tunnel :18190).",
            "CheatCode placement resolved for target VRAM class.",
        ),
        invariants=("model_vault_single_source", "gb10_cluster_warm_rule"),
        cli_examples=(
            "tanukura-hub workflow comfyui-easel-dispatch --json",
            "tanukura-hub next comfyui-easel-dispatch:rom_genie.select_cheat:missing_models --json",
        ),
        steps=(
            WorkflowStep(
                step=1,
                id="rom_genie.select_cheat",
                tool="tanukura-tui / rom_genie",
                entrypoint="tanukura_tui.rom_genie (select CheatCode & placement)",
                action="Choose ComfyUI Cheat Code and check whether required checkpoints/LoRAs/VAEs are present.",
                inputs=("cheat_id", "target_gpu"),
                outputs=("cheat_code", "models_ready"),
                transitions={
                    "ok": "easel.route_worker",
                    "missing_models": "workflow:model-provision",
                },
            ),
            WorkflowStep(
                step=2,
                id="easel.route_worker",
                tool="tanukura-easel",
                entrypoint="tanukura-easel router (:8188 / :8189 / SSH :18190)",
                action="Submit ComfyUI prompt graph to the selected worker and stream progress.",
                inputs=("cheat_code", "workflow_graph", "worker_url"),
                outputs=("prompt_id", "output_files"),
                transitions={
                    "ok": "easel.verify_outputs",
                    "worker_offline": "workflow:cartridge-boot-hybrid",
                },
            ),
            WorkflowStep(
                step=3,
                id="easel.verify_outputs",
                tool="tanukura-tools/chroma-canon",
                entrypoint="image_inspect / image_visual_diff",
                action="Inspect generated output dimensions, color integrity, and visual quality.",
                inputs=("output_files",),
                outputs=("inspection_report",),
                transitions={"ok": "done"},
            ),
        ),
    ),
    WorkflowSpec(
        id="artifact-integrity-audit",
        title="Cipher Crest Artifact Integrity & Bento Receipt Audit",
        summary=(
            "Compute streaming SHA-256/SRI digests or validate PEM/JWT/SBOM artifacts with "
            "cipher-crest, then record an auditable Bento event and inspect receipts."
        ),
        category="security",
        triggers=(
            "sha256",
            "hash",
            "checksum",
            "cipher crest",
            "verify artifact",
            "sbom",
            "jwt",
            "pem",
            "certificate",
            "integrity audit",
        ),
        preconditions=(
            "cipher-crest available (via tanukura-tools or enabled MCP cartridge).",
        ),
        invariants=("cipher_crest_streaming_verification",),
        cli_examples=(
            "tanukura-hub cipher digest <path>",
            "tanukura-hub workflow artifact-integrity-audit --json",
        ),
        steps=(
            WorkflowStep(
                step=1,
                id="cipher_crest.audit_artifact",
                tool="tanukura-tools/cipher-crest",
                entrypoint="/t cipher digest|sri|sbom|jwt|pem  (cipher_crest.engine.compute_artifact_digests)",
                action="Run streaming 8 MiB digest or cryptographic/SBOM validation on target artifact.",
                inputs=("artifact_path_or_token", "expected_digest"),
                outputs=("digests", "audit_findings", "verified"),
                transitions={
                    "ok": "bento.record_audit_event",
                    "fail": "abort_integrity_failure",
                },
                on_failure="Quarantine untrusted artifact and return non-zero verification status.",
            ),
            WorkflowStep(
                step=2,
                id="bento.record_audit_event",
                tool="tanukura-bento-suite / bento-hub",
                entrypoint="POST /api/bento/events  |  GET /api/hub/receipts",
                action="Publish integrity receipt event on Bento Event Bus (:8760) if Hub is online.",
                inputs=("digests", "verified"),
                outputs=("event_seq", "receipt_id"),
                transitions={"ok": "done"},
            ),
        ),
    ),
    WorkflowSpec(
        id="visual-asset-loop",
        title="Closed-Loop Visual Asset & WCAG Layout Verification",
        summary=(
            "Ensure the visual MCP preset is active, create or edit SVG/raster assets with "
            "Chroma Canon, audit contrast/boxes/HTML/TUI with Layout Lens, and diff renders."
        ),
        category="creative",
        triggers=(
            "svg",
            "image",
            "visual",
            "wcag",
            "contrast",
            "layout audit",
            "chroma canon",
            "layout lens",
            "heatmap",
            "email html",
        ),
        preconditions=(
            "Visual cartridges (chroma-canon + layout-lens) enabled in Bento loadout.",
        ),
        invariants=("mcp_loadout_isolation",),
        cli_examples=(
            "tanukura-hub preset visual",
            "tanukura-hub layout contrast #FFFFFF #18181B",
            "tanukura-hub workflow visual-asset-loop --json",
        ),
        steps=(
            WorkflowStep(
                step=1,
                id="bento.ensure_visual_preset",
                tool="tanukura-bento-suite / loadout",
                entrypoint="tanukura_bento_loadout(action='apply_preset', target='visual')  |  /t preset visual",
                action="Confirm chroma-canon and layout-lens cartridges are enabled in the active loadout.",
                inputs=("preset='visual'",),
                outputs=("enabled_cartridges",),
                transitions={"ok": "chroma_canon.author_asset"},
            ),
            WorkflowStep(
                step=2,
                id="chroma_canon.author_asset",
                tool="tanukura-tools/chroma-canon",
                entrypoint="svg_create | svg_edit | image_create | image_edit | svg_render_feedback",
                action="Create or edit SVG/raster asset and visually inspect the rendered PNG feedback.",
                inputs=("asset_spec", "output_path"),
                outputs=("artifact_path", "preview_png"),
                transitions={
                    "ok": "layout_lens.audit",
                    "needs_fix": "chroma_canon.author_asset",
                },
            ),
            WorkflowStep(
                step=3,
                id="layout_lens.audit",
                tool="tanukura-tools/layout-lens",
                entrypoint="layout_wcag_contrast | layout_audit_html | layout_audit_boxes | layout_audit_tui",
                action="Audit WCAG AA/AAA contrast, bounding boxes, clipping, and visual hierarchy.",
                inputs=("artifact_path", "html_or_boxes"),
                outputs=("audit_report", "violations"),
                transitions={
                    "ok": "chroma_canon.verify_final",
                    "violations_found": "chroma_canon.author_asset",
                },
            ),
            WorkflowStep(
                step=4,
                id="chroma_canon.verify_final",
                tool="tanukura-tools/chroma-canon",
                entrypoint="svg_validate | image_visual_diff",
                action="Validate final SVG/image conformance and compare before/after visual diff.",
                inputs=("artifact_path", "baseline_path"),
                outputs=("validation_result", "diff_score"),
                transitions={"ok": "done"},
            ),
        ),
    ),
    WorkflowSpec(
        id="agent-oauth-connect",
        title="Agentic OAuth 2.0 Device / PKCE Login via key-keep",
        summary=(
            "Connect an AI agent or tool to an external site/API using human-in-the-loop "
            "OAuth 2.0 Device Flow (RFC 8628) or Loopback PKCE (RFC 7636) with direct OS vault storage."
        ),
        category="security",
        triggers=(
            "oauth",
            "login",
            "device flow",
            "pkce",
            "connect site",
            "authenticate",
            "key-keep oauth",
            "refresh token",
            "authorize api",
        ),
        preconditions=(
            "Target site/provider supports OAuth 2.0 Device Flow (RFC 8628) or Loopback PKCE (RFC 7636).",
            "Provider client_id is configured; least-privilege scopes are chosen.",
        ),
        invariants=("mcp_loadout_isolation",),
        cli_examples=(
            "key-keep oauth providers",
            "key-keep oauth login github --client-id <id> --scopes read:user",
            "key-keep oauth status github",
        ),
        steps=(
            WorkflowStep(
                step=1,
                id="key_keep.check_oauth_status",
                tool="tanukura-tools/key-keep",
                entrypoint="key_keep.oauth.oauth_status  |  key-keep oauth status <provider>",
                action="Inspect redacted OAuth metadata in OS vault without exposing plaintext tokens.",
                inputs=("provider",),
                outputs=("OAuthTokenStatus", "present", "expired"),
                transitions={
                    "ok": "key_keep.deliver_scoped_token",
                    "missing": "key_keep.oauth_device_or_pkce_login",
                    "expired": "key_keep.refresh_oauth_token",
                },
            ),
            WorkflowStep(
                step=2,
                id="key_keep.oauth_device_or_pkce_login",
                tool="tanukura-tools/key-keep",
                entrypoint="key_keep.oauth.login_device_flow | key_keep.oauth.login_pkce_flow",
                action=(
                    "Display one-time user code + verification URL (RFC 8628) or open loopback PKCE "
                    "browser consent (RFC 7636); store resulting token directly into KeyringVault."
                ),
                inputs=("provider", "client_id", "scopes"),
                outputs=("OAuthTokenStatus", "key_name"),
                transitions={
                    "ok": "key_keep.deliver_scoped_token",
                    "denied": "abort_user_denied",
                },
                requires_confirmation=True,
                on_failure="Never fall back to scraping passwords or browser cookies; report OAuth error cleanly.",
            ),
            WorkflowStep(
                step=3,
                id="key_keep.refresh_oauth_token",
                tool="tanukura-tools/key-keep",
                entrypoint="key_keep.oauth.refresh_oauth_token  |  key-keep oauth refresh <provider>",
                action="Exchange stored refresh_token silently and atomically update KeyringVault.",
                inputs=("provider",),
                outputs=("OAuthTokenStatus",),
                transitions={
                    "ok": "key_keep.deliver_scoped_token",
                    "refresh_failed": "key_keep.oauth_device_or_pkce_login",
                },
            ),
            WorkflowStep(
                step=4,
                id="key_keep.deliver_scoped_token",
                tool="tanukura-tools/key-keep",
                entrypoint="key_keep.oauth.get_valid_oauth_token | key_keep.transport.deliver_via_https",
                action="Deliver live Bearer token to trusted tool or child process in RAM/tmpfs with zero prompt exposure.",
                inputs=("provider", "target_endpoint"),
                outputs=("DeliveryResult",),
                transitions={"ok": "done"},
            ),
        ),
    ),
    WorkflowSpec(
        id="ecosystem-synergy-review",
        title="Cross-Tool Synergy & Integration Audit (New Tool / Feature)",
        category="governance",
        summary=(
            "Mandatory review whenever developing any new Tanukura tool, service, or capability: "
            "investigate practical ways it can compose with existing tools, workflows, MCP resources, "
            "key-keep OAuth, api-atlas, Bento Event Bus, and the Web Hub / TUI."
        ),
        triggers=(
            "new tool",
            "build a new tool",
            "new feature synergy",
            "cross-tool integration",
            "ecosystem synergy",
            "integrate with existing tools",
            "new service",
        ),
        preconditions=(
            "A new Tanukura tool, cartridge, service, or major capability is being designed or implemented.",
        ),
        invariants=("mcp_loadout_isolation",),
        cli_examples=(
            '/t manifest synergy "external banking oauth api scanner"',
            '/t next "build a new tool synergy" --json',
            "tanukura-hub workflow ecosystem-synergy-review --json",
        ),
        steps=(
            WorkflowStep(
                step=1,
                id="manifest.synergy_check",
                tool="tanukura-bento-suite/tool-manifest",
                entrypoint="tanukura_bento.code_puppy.tool_manifest.suggest_ecosystem_synergies",
                action="Run `tanukura_bento_loadout(action='synergy_check', target='<feature>')` and skim `bento://manifest/skim` to find overlapping or complementary Tanukura tools.",
                inputs=("feature_description",),
                outputs=("matched_tools", "matched_workflows", "integration_checklist"),
                transitions={"ok": "repo_map.locate_touchpoints"},
            ),
            WorkflowStep(
                step=2,
                id="repo_map.locate_touchpoints",
                tool="tanukura-map",
                entrypoint="tanukura_bento.code_puppy.repo_map.map_query",
                action="Inspect exact symbols & callers in `tanukura-bento-suite` (`mcp_server`, `hub_api`, `completer`, `workflows`) before wiring integrations.",
                inputs=("repo", "query"),
                outputs=("matched_symbols",),
                transitions={"ok": "integration.wire_and_report"},
            ),
            WorkflowStep(
                step=3,
                id="integration.wire_and_report",
                tool="tanukura-bento-suite",
                entrypoint="tanukura_bento.code_puppy.tool_manifest.write_static_tools_manifest",
                action="Wire high-value synergies (MCP, `/t` CLI, Hub GUI, `key-keep` OAuth, `api-atlas`, Event Bus), refresh `MANIFEST.json`, and present a brief Ecosystem Synergy Check to the user.",
                inputs=("synergy_plan",),
                outputs=("updated_manifest", "synergy_summary"),
                transitions={"ok": "done"},
            ),
        ),
    ),
)

WORKFLOW_BY_ID: dict[str, WorkflowSpec] = {wf.id: wf for wf in WORKFLOW_REGISTRY}

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _normalize_token(raw: str) -> str:
    return raw.strip().lower().replace("_", "-").replace(" ", "-")


def _tokenize(text: str) -> set[str]:
    return set(_TOKEN_RE.findall(text.lower()))


def resolve_workflow(workflow_id: str) -> WorkflowSpec | None:
    """Resolve a workflow ID case-insensitively (accepts hyphens or underscores)."""
    norm = _normalize_token(workflow_id)
    for wf in WORKFLOW_REGISTRY:
        if _normalize_token(wf.id) == norm:
            return wf
    return None


def list_workflows() -> list[dict[str, Any]]:
    """Return compact summary dicts for all canonical Tanukura workflows."""
    return [wf.to_summary_dict() for wf in WORKFLOW_REGISTRY]


def get_workflow(workflow_id: str) -> dict[str, Any] | None:
    """Return the full workflow contract dict for `workflow_id`, or `None` if unknown."""
    wf = resolve_workflow(workflow_id)
    if wf is None:
        return None
    return {
        "schema": WORKFLOW_SCHEMA_VERSION,
        "workflow": wf.to_dict(),
        "invariants_detail": {
            key: CANONICAL_INVARIANTS[key]
            for key in wf.invariants
            if key in CANONICAL_INVARIANTS
        },
    }


def export_workflow_manifest() -> dict[str, Any]:
    """Return the complete machine-readable Tanukura workflow registry manifest."""
    return {
        "schema": WORKFLOW_SCHEMA_VERSION,
        "bento_version": BENTO_VERSION,
        "ports": dict(BENTO_PORTS),
        "invariants": dict(CANONICAL_INVARIANTS),
        "workflows": [wf.to_dict() for wf in WORKFLOW_REGISTRY],
    }


def _recommend_from_transition(
    wf: WorkflowSpec,
    step_id: str,
    outcome: str,
) -> WorkflowRecommendation:
    cur = wf.step_by_id(step_id)
    if cur is None:
        first = wf.steps[0]
        return WorkflowRecommendation(
            mode="transition",
            workflow_id=wf.id,
            workflow_title=wf.title,
            confidence=0.6,
            current_step=step_id,
            outcome=outcome,
            next_step_id=first.id,
            terminal=False,
            next_step=first.to_dict(),
            reason=(
                f"Step {step_id!r} was not found in workflow {wf.id!r}; "
                f"recommending entry step {first.id!r}."
            ),
            alternatives=tuple(s.id for s in wf.steps),
        )

    out_norm = _normalize_token(outcome or "ok")
    target_id: str | None = None
    matched_key = ""
    for key, val in cur.transitions.items():
        if _normalize_token(key) == out_norm:
            target_id = val
            matched_key = key
            break

    if target_id is None:
        # Fall back to "ok" if outcome was empty or generic, otherwise sequential next step
        if out_norm in ("", "ok", "success", "passed") and "ok" in cur.transitions:
            target_id = cur.transitions["ok"]
            matched_key = "ok"
        else:
            idx = next((i for i, s in enumerate(wf.steps) if s.id == cur.id), -1)
            if 0 <= idx + 1 < len(wf.steps):
                target_id = wf.steps[idx + 1].id
                matched_key = "sequential_default"
            else:
                target_id = "done"
                matched_key = "sequential_end"

    # Cross-workflow jump (`workflow:<other-id>`)
    if target_id.startswith("workflow:"):
        chained_id = target_id.split(":", 1)[1].strip()
        chained_wf = resolve_workflow(chained_id)
        if chained_wf is not None:
            first = chained_wf.steps[0]
            return WorkflowRecommendation(
                mode="transition",
                workflow_id=chained_wf.id,
                workflow_title=chained_wf.title,
                confidence=1.0,
                current_step=f"{wf.id}:{cur.id}",
                outcome=outcome or "ok",
                next_step_id=first.id,
                terminal=False,
                next_step=first.to_dict(),
                reason=(
                    f"Outcome '{matched_key}' on {wf.id}:{cur.id} chains directly into "
                    f"workflow '{chained_wf.id}' starting at '{first.id}'."
                ),
            )

    next_spec = wf.step_by_id(target_id)
    if next_spec is None:
        return WorkflowRecommendation(
            mode="transition",
            workflow_id=wf.id,
            workflow_title=wf.title,
            confidence=1.0,
            current_step=cur.id,
            outcome=outcome or "ok",
            next_step_id=target_id,
            terminal=True,
            next_step=None,
            reason=(
                f"Outcome '{matched_key}' on {wf.id}:{cur.id} reaches terminal state '{target_id}'."
                + (f" Failure policy: {cur.on_failure}" if cur.on_failure and target_id != "done" else "")
            ),
        )

    return WorkflowRecommendation(
        mode="transition",
        workflow_id=wf.id,
        workflow_title=wf.title,
        confidence=1.0,
        current_step=cur.id,
        outcome=outcome or "ok",
        next_step_id=next_spec.id,
        terminal=False,
        next_step=next_spec.to_dict(),
        reason=(
            f"Outcome '{matched_key}' on {wf.id}:{cur.id} transitions to step {next_spec.step} "
            f"('{next_spec.id}' via {next_spec.tool})."
        ),
    )


def recommend_next_step(
    query: str,
    *,
    current_step: str = "",
    outcome: str = "ok",
    resolve_code: bool = False,
) -> dict[str, Any]:
    """Recommend the exact next Tanukura tool/step for either a state transition or natural intent.

    Accepts:
    - Exact transition shorthand: `"model-provision:rom_genie.audit:missing"`
    - Explicit arguments: `recommend_next_step("model-provision", current_step="rom_genie.audit", outcome="missing")`
    - Natural language intent: `"ComfyUI is missing safetensors weights"`, `"deduplicate models"`, `"audit svg contrast"`

    When `resolve_code=True`, enriches `next_step` with live file, line range, typed signature,
    and importer count from the Rust `tanukura-map` semantic indexer.
    """
    rec = _recommend_next_step_core(query, current_step=current_step, outcome=outcome)
    if resolve_code and isinstance(rec.get("next_step"), dict):
        from tanukura_bento.code_puppy.repo_map import resolve_entrypoint_coordinates

        coords = resolve_entrypoint_coordinates(str(rec["next_step"].get("entrypoint", "")))
        if coords is not None:
            rec["resolved_code"] = coords
    return rec


def _recommend_next_step_core(
    query: str,
    *,
    current_step: str = "",
    outcome: str = "ok",
) -> dict[str, Any]:
    raw = (query or "").strip()

    # 1. Colon-delimited state transition (`workflow:step` or `workflow:step:outcome`)
    if ":" in raw and not current_step:
        parts = [p.strip() for p in raw.split(":")]
        wf = resolve_workflow(parts[0])
        if wf is not None and len(parts) >= 2 and parts[1]:
            step_tok = parts[1]
            out_tok = parts[2] if len(parts) >= 3 and parts[2] else outcome
            return _recommend_from_transition(wf, step_tok, out_tok).to_dict()

    # 2. Explicit workflow ID (+ optional current_step)
    exact_wf = resolve_workflow(raw)
    if exact_wf is not None:
        if current_step:
            return _recommend_from_transition(exact_wf, current_step, outcome).to_dict()
        first = exact_wf.steps[0]
        return WorkflowRecommendation(
            mode="transition",
            workflow_id=exact_wf.id,
            workflow_title=exact_wf.title,
            confidence=1.0,
            current_step="",
            outcome=outcome,
            next_step_id=first.id,
            terminal=False,
            next_step=first.to_dict(),
            reason=f"Matched workflow '{exact_wf.id}'; start at step 1 ('{first.id}').",
        ).to_dict()

    # 3. Deterministic intent scoring across triggers, titles, summaries, and step tools
    q_low = raw.lower()
    q_tokens = _tokenize(q_low)
    scored: list[tuple[float, WorkflowSpec]] = []

    for wf in WORKFLOW_REGISTRY:
        score = 0.0
        for trig in wf.triggers:
            t_low = trig.lower()
            if t_low in q_low:
                score += 4.0 + 0.5 * len(t_low.split())
            else:
                t_tokens = _tokenize(t_low)
                overlap = len(q_tokens & t_tokens)
                if overlap:
                    score += 1.5 * (overlap / max(1, len(t_tokens)))
        # Lighter weight for title, summary, category, and tool names
        meta_tokens = _tokenize(
            " ".join([wf.id, wf.title, wf.summary, wf.category, *(s.tool for s in wf.steps)])
        )
        score += 0.45 * len(q_tokens & meta_tokens)
        if score > 0.0:
            scored.append((score, wf))

    scored.sort(key=lambda item: (-item[0], item[1].id))

    if scored:
        best_score, best_wf = scored[0]
        first = best_wf.steps[0]
        confidence = min(0.98, round(best_score / (best_score + 3.0), 3))
        alts = tuple(wf.id for _, wf in scored[1:3])
        return WorkflowRecommendation(
            mode="intent",
            workflow_id=best_wf.id,
            workflow_title=best_wf.title,
            confidence=confidence,
            current_step="",
            outcome="start",
            next_step_id=first.id,
            terminal=False,
            next_step=first.to_dict(),
            reason=(
                f"Intent matched workflow '{best_wf.id}' ({best_wf.title}). "
                f"Invoke step 1 '{first.id}' via {first.tool}."
            ),
            alternatives=alts,
        ).to_dict()

    # 4. Safe fallback if query is empty or unrecognized
    fallback_wf = WORKFLOW_BY_ID["model-provision"]
    return WorkflowRecommendation(
        mode="fallback",
        workflow_id="",
        workflow_title="",
        confidence=0.0,
        current_step="",
        outcome="unknown_intent",
        next_step_id="",
        terminal=False,
        next_step=None,
        reason=(
            f"No workflow strongly matched {raw!r}. Inspect all canonical workflows with "
            "`tanukura-hub workflows --json` or pass an exact `<workflow_id>:<step_id>:<outcome>`."
        ),
        alternatives=tuple(wf.id for wf in WORKFLOW_REGISTRY) or (fallback_wf.id,),
    ).to_dict()


def format_workflows_overview() -> str:
    """Format a concise terminal overview of all canonical Tanukura workflows."""
    lines = [
        f"狸 Tanukura Canonical Tool-Chaining Workflows ({WORKFLOW_SCHEMA_VERSION})",
        "  Use `/t workflow <id> [--json]` for step details or `/t next <intent|id:step:outcome> [--json]`.",
        "",
    ]
    for wf in WORKFLOW_REGISTRY:
        chain = " -> ".join(s.id for s in wf.steps)
        lines.append(f"  [{wf.category:<10}] {wf.id:<24} ({len(wf.steps)} steps) — {wf.title}")
        lines.append(f"               chain: {chain}")
    return "\n".join(lines)


def format_workflow_detail(workflow_id: str) -> str:
    """Format a human-readable detail view for a single workflow."""
    wf = resolve_workflow(workflow_id)
    if wf is None:
        valid = ", ".join(w.id for w in WORKFLOW_REGISTRY)
        return f"狸 Unknown workflow {workflow_id!r}. Available workflows: {valid}"
    lines = [
        f"狸 Workflow `{wf.id}` — {wf.title}",
        f"  {wf.summary}",
        f"  Category: {wf.category} · Schema: {WORKFLOW_SCHEMA_VERSION}",
        "",
        "Steps:",
    ]
    for st in wf.steps:
        gate = " [CONFIRM]" if st.requires_confirmation else ""
        trans = ", ".join(f"{k}->{v}" for k, v in st.transitions.items())
        lines.append(f"  {st.step}. {st.id}{gate}  ({st.tool})")
        lines.append(f"     action:     {st.action}")
        lines.append(f"     entrypoint: {st.entrypoint}")
        if trans:
            lines.append(f"     next:       {trans}")
        if st.on_failure:
            lines.append(f"     on_failure: {st.on_failure}")
    if wf.invariants:
        lines.append("")
        lines.append("Invariants:")
        for inv in wf.invariants:
            lines.append(f"  - {inv}: {CANONICAL_INVARIANTS.get(inv, '')}")
    return "\n".join(lines)


def format_recommendation_text(rec: dict[str, Any]) -> str:
    """Format a `recommend_next_step()` dict for terminal display."""
    if not rec.get("workflow_id"):
        alts = ", ".join(rec.get("alternatives") or ())
        return f"狸 {rec.get('reason')}\n  Available workflows: {alts}"
    lines = [
        f"狸 Next Tool Recommendation [{rec['mode']} · confidence={rec['confidence']:.2f}]",
        f"  Workflow: {rec['workflow_id']} — {rec['workflow_title']}",
        f"  Reason:   {rec['reason']}",
    ]
    nxt = rec.get("next_step")
    if isinstance(nxt, dict):
        gate = "  [REQUIRES USER CONFIRMATION]" if nxt.get("requires_confirmation") else ""
        lines.append(f"  Next:     step {nxt['step']} `{nxt['id']}` ({nxt['tool']}){gate}")
        lines.append(f"  Invoke:   {nxt['entrypoint']}")
        lines.append(f"  Action:   {nxt['action']}")
    else:
        lines.append(f"  State:    terminal (`{rec.get('next_step_id')}`)")
    rc = rec.get("resolved_code")
    if isinstance(rc, dict) and rc.get("file"):
        lines.append(
            f"  Code:     {rc['repo']}/{rc['file']}:L{rc['line_start']}-L{rc['line_end']}  "
            f"[{rc.get('engine', '')}]  {rc.get('signature', '')}"
        )
    if rec.get("alternatives"):
        lines.append(f"  Also see: {', '.join(rec['alternatives'])}")
    return "\n".join(lines)


def handle_workflows_subcommand(sub: str, rest: Sequence[str]) -> str:
    """Handle `/t workflows`, `/t workflow <id>`, and `/t next <query>` CLI/slash commands."""
    want_json = any(tok.lower() in ("--json", "-j") for tok in rest)
    positional = [tok for tok in rest if tok.lower() not in ("--json", "-j")]

    if sub == "workflows":
        if positional and positional[0].lower() == "manifest":
            return json.dumps(export_workflow_manifest(), indent=2, ensure_ascii=False)
        if want_json:
            return json.dumps(export_workflow_manifest(), indent=2, ensure_ascii=False)
        return format_workflows_overview()

    if sub == "workflow":
        if not positional:
            if want_json:
                return json.dumps({"schema": WORKFLOW_SCHEMA_VERSION, "workflows": list_workflows()}, indent=2)
            return "Usage: /t workflow <workflow-id> [--json]\n\n" + format_workflows_overview()
        wf_id = positional[0]
        if want_json:
            data = get_workflow(wf_id)
            if data is None:
                return json.dumps(
                    {
                        "ok": False,
                        "error": f"Unknown workflow {wf_id!r}",
                        "available": [w.id for w in WORKFLOW_REGISTRY],
                    },
                    indent=2,
                )
            return json.dumps(data, indent=2, ensure_ascii=False)
        return format_workflow_detail(wf_id)

    # sub == "next"
    resolve_code = any(tok.lower() in ("--resolve-code", "--code") for tok in positional)
    positional = [tok for tok in positional if tok.lower() not in ("--resolve-code", "--code")]
    if not positional:
        usage = (
            "Usage: /t next <intent | workflow:step[:outcome]> [--resolve-code] [--json]\n"
            "  Examples:\n"
            "    /t next \"comfyui missing models\" --resolve-code --json\n"
            "    /t next model-provision:rom_genie.audit:missing --json\n"
            "    /t next model-provision:cipher_crest.sha256_verify:hash_mismatch --json"
        )
        if want_json:
            return json.dumps({"ok": False, "error": "Missing query", "usage": usage}, indent=2)
        return usage

    query = " ".join(positional)
    rec = recommend_next_step(query, resolve_code=resolve_code)
    if want_json:
        return json.dumps(rec, indent=2, ensure_ascii=False)
    return format_recommendation_text(rec)


__all__ = [
    "CANONICAL_INVARIANTS",
    "WORKFLOW_BY_ID",
    "WORKFLOW_REGISTRY",
    "WORKFLOW_SCHEMA_VERSION",
    "WorkflowRecommendation",
    "WorkflowSpec",
    "WorkflowStep",
    "export_workflow_manifest",
    "format_recommendation_text",
    "format_workflow_detail",
    "format_workflows_overview",
    "get_workflow",
    "handle_workflows_subcommand",
    "list_workflows",
    "recommend_next_step",
    "resolve_workflow",
]
