"""`bento-guard.yaml` OutputGuardPolicy model and loader (Playbook 00 §4.B)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ConceptCluster(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    stems: list[str] = Field(min_length=2)


class GuardPolicy(BaseModel):
    """Zone, hygiene, lexical and structural rules enforced by `bento guard`."""

    model_config = ConfigDict(extra="forbid")

    # Zone 0 directories named in Playbook 00 §2 (`playbooks/**`, `big-brain-concepts/**`, `strategy/**`)
    # plus the `*.internal.md` convention: secure defaults even when no `bento-guard.yaml` is present.
    restricted_paths: list[str] = Field(
        default_factory=lambda: ["playbooks/**", "big-brain-concepts/**", "strategy/**", "*.internal.md"]
    )
    restricted_repos: list[str] = Field(default_factory=list)
    forbidden_filenames: list[str] = Field(
        default_factory=lambda: [".env", "id_ed25519", "id_rsa", "secrets.json", "credentials.json"]
    )
    forbidden_extensions: list[str] = Field(
        default_factory=lambda: [".pem", ".key", ".sqlite", ".sqlite3", ".db", ".pfx", ".p12"]
    )
    exclude_globs: list[str] = Field(
        default_factory=lambda: [
            ".git/*", ".venv/*", "venv/*", "node_modules/*", "__pycache__/*", ".pytest_cache/*",
            ".pytest_tmp/*", ".ruff_cache/*", "dist/*", "build/*", "*.pyc", "*.png", "*.jpg", "*.ico",
            "*.woff2", "*.zst", "*.lock", "uv.lock", "bun.lock", "web_dist/*",
        ]
    )
    public_artifact_globs: list[str] = Field(
        default_factory=lambda: ["*.pub.jwk.json", "cartridge.sig", "trust_root.jws", "*.cdx.json", "sbom*.json", "crl.jws"]
    )
    allow_paths: list[str] = Field(default_factory=list)
    shannon_entropy_threshold: float = Field(4.30, gt=0, le=8)
    entropy_min_length: int = 24
    denylist_terms: list[str] = Field(default_factory=lambda: [
        "confidential", "proprietary", "trojan horse", "lock-in", "upsell",
    ])
    private_denylist_file: str | None = None
    enable_stemming: bool = True
    concept_clusters: list[ConceptCluster] = Field(default_factory=list)
    concept_cluster_window_tokens: int = 40
    concept_cluster_threshold: float = Field(0.72, gt=0, le=1)
    forbid_unreferenced_stubs: bool = True
    require_human_signoff_on_flag: bool = True

    def all_denylist_terms(self, base_dir: Path | None = None) -> list[str]:
        terms = [t for t in self.denylist_terms if t.strip()]
        if self.private_denylist_file:
            p = Path(self.private_denylist_file)
            if not p.is_absolute() and base_dir is not None:
                p = base_dir / p
            if p.is_file():
                terms += [
                    ln.strip() for ln in p.read_text(encoding="utf-8").splitlines()
                    if ln.strip() and not ln.lstrip().startswith("#")
                ]
        return terms


_SECTIONS = {"zones", "git_hygiene", "lexical_and_semantic_rules", "structural_ast_rules", "policy"}
_META = {"schema_version", "apiVersion", "kind", "metadata", "description", "version"}
_ALIASES = {"entropy_threshold": "shannon_entropy_threshold", "cluster_threshold": "concept_cluster_threshold"}


def _flatten_policy_doc(doc: dict[str, Any]) -> dict[str, Any]:
    """Accept both flat policy dicts and the nested `bento-guard.yaml` layout from Playbook 00."""
    out: dict[str, Any] = {}
    zones = doc.get("zones") or {}
    if isinstance(zones, dict):
        if "restricted_paths" in zones:
            out["restricted_paths"] = list(zones["restricted_paths"] or [])
        if "restricted_repos" in zones:
            out["restricted_repos"] = list(zones["restricted_repos"] or [])
    hygiene = doc.get("git_hygiene") or {}
    if isinstance(hygiene, dict) and "shannon_entropy_threshold" in hygiene:
        out["shannon_entropy_threshold"] = float(hygiene["shannon_entropy_threshold"])
    lex = doc.get("lexical_and_semantic_rules") or {}
    if isinstance(lex, dict):
        if lex.get("private_denylist_file"):
            out["private_denylist_file"] = str(lex["private_denylist_file"])
        if "enable_stemming" in lex:
            out["enable_stemming"] = bool(lex["enable_stemming"])
        if "concept_cluster_window_tokens" in lex:
            out["concept_cluster_window_tokens"] = int(lex["concept_cluster_window_tokens"])
        if "concept_cluster_threshold" in lex:
            out["concept_cluster_threshold"] = float(lex["concept_cluster_threshold"])
        if "concept_clusters" in lex:
            out["concept_clusters"] = lex["concept_clusters"]
        if "denylist_terms" in lex:
            out["denylist_terms"] = list(lex["denylist_terms"] or [])
    ast_rules = doc.get("structural_ast_rules") or {}
    if isinstance(ast_rules, dict) and "forbid_unreferenced_stubs" in ast_rules:
        out["forbid_unreferenced_stubs"] = bool(ast_rules["forbid_unreferenced_stubs"])
    for key, value in doc.items():
        canonical = _ALIASES.get(key, key)
        if canonical in GuardPolicy.model_fields and canonical not in out:
            out[canonical] = value
    nested = doc.get("policy")
    if isinstance(nested, dict):
        for key, value in nested.items():
            out[_ALIASES.get(key, key)] = value
    recognized = {k for k in doc if _ALIASES.get(k, k) in GuardPolicy.model_fields}
    unknown = sorted(set(doc) - recognized - _SECTIONS - _META)
    if unknown:
        raise ValueError(f"unknown guard policy key(s) {unknown!r}: invalid bento-guard.yaml")
    return out


def load_guard_policy(path: str | Path | None) -> GuardPolicy:
    """Load a JSON or YAML-subset policy file; `None` yields secure defaults."""
    if path is None:
        return GuardPolicy()
    p = Path(path)
    raw = p.read_text(encoding="utf-8-sig")
    if raw.lstrip().startswith("{"):
        doc = json.loads(raw)
    else:
        from tanukura_spec.manifest import _parse_yaml_subset

        doc = _parse_yaml_subset(raw)
    if not isinstance(doc, dict):
        raise ValueError(f"Guard policy {p} must be a mapping")
    return GuardPolicy.model_validate(_flatten_policy_doc(doc))


def _read_doc(p: Path) -> Any:
    raw = p.read_text(encoding="utf-8-sig")
    if raw.lstrip().startswith("{"):
        return json.loads(raw)
    from tanukura_spec.manifest import _parse_yaml_subset

    return _parse_yaml_subset(raw)


def apply_denylist_file(policy: GuardPolicy, path: str | Path) -> GuardPolicy:
    """Merge an external private deny-list reference into POLICY.

    The reference carries `stems` (forbidden Zone 0 vocabulary) and `clusters` /
    `concept_clusters` entries (`{id, terms}`). Every declared term becomes a lexical deny
    term — a private word appearing at all is a leak — and each cluster additionally raises
    the paraphrase warning when its vocabulary co-occurs.
    """
    p = Path(path)
    doc = _read_doc(p)
    if not isinstance(doc, dict):
        raise ValueError(f"denylist reference {p} must be a mapping")
    stems = [str(s) for s in (doc.get("stems") or []) if str(s).strip()]
    clusters: list[ConceptCluster] = []
    for entry in [*(doc.get("clusters") or []), *(doc.get("concept_clusters") or [])]:
        if not isinstance(entry, dict):
            continue
        terms = [str(t) for t in (entry.get("terms") or entry.get("stems") or []) if str(t).strip()]
        if len(terms) < 2:
            continue
        name = str(entry.get("id") or entry.get("name") or f"cluster_{len(clusters)}")
        clusters.append(ConceptCluster(name=name, stems=terms))
    terms = [*stems, *(t for c in clusters for t in c.stems)]
    return policy.model_copy(update={
        "denylist_terms": [*policy.denylist_terms, *terms],
        "concept_clusters": [*policy.concept_clusters, *clusters],
    })
