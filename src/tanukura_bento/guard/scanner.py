# bento-guard: ignore-file  (defines the detection patterns themselves)
"""4-layer clean-room inspection pipeline (Playbook 00 §4.A): path, secret/entropy, lexical/concept, AST stub."""

from __future__ import annotations

import ast
import fnmatch
import math
import re
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from tanukura_bento.guard.policy import GuardPolicy

IGNORE_MARKER = "bento-guard: ignore-file"
RECEIPT_TOPIC = "clean_room.verified.v1"
PUBLIC_API_MARKER = re.compile(r"#\s*public-api:\s*(https?://\S+)")

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b")),
    ("openai_style_key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b")),
    ("huggingface_token", re.compile(r"\bhf_[A-Za-z0-9]{30,}\b")),
    ("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
)
_PEM_BODY = re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----\s*[A-Za-z0-9+/=\s]{40,}?-----END")
_ID_LIKE = re.compile(r"^[a-z]{2,8}_[0-9A-Z]{16,}$")
_SECTION_CONTEXT = re.compile(r"(?i)(?:sec(?:tion)?\.?|\u00a7|version|v|rfc|iso/iec)\s*$")
_PLACEHOLDER_PATH = re.compile(r"\.\.\.|<|>|%|\{|\}")
_WIN_HOME = re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+(?!(?:Public|Default|All Users|username|user|you|example|name)\b)([^\\/\s\"'<>%{}]+)", re.I)
_NIX_HOME = re.compile(r"(?<![\w.])/(?:home|Users)/(?!(?:user|you|example|runner|username|shared|name)\b)([A-Za-z][\w.-]{1,})")
_PRIVATE_IP = re.compile(
    r"(?<![\d.])(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})(?![\d.])"
)
_ENTROPY_TOKEN = re.compile(r"[A-Za-z0-9_+=\-]{24,}")
_WORD = re.compile(r"[A-Za-z][A-Za-z']+")

_SUFFIXES = (
    "ization", "ational", "fulness", "ousness", "iveness", "ements", "ement", "ments", "ment", "ness",
    "ings", "ing", "edly", "ies", "ied", "ed", "ers", "er", "ly", "es", "s",
)


@dataclass(frozen=True)
class Finding:
    layer: int
    code: str
    path: str
    line: int
    message: str
    severity: str = "error"  # error | warn

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer, "code": self.code, "path": self.path, "line": self.line,
            "message": self.message, "severity": self.severity,
        }


@dataclass
class GuardReport:
    findings: list[Finding] = field(default_factory=list)
    files_scanned: int = 0

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warn"]

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def verdict(self) -> str:
        """`PASS` (clean), `WARN` (sign-off required), `FAIL` (any error finding)."""
        if not self.ok:
            return "FAIL"
        return "WARN" if self.warnings else "PASS"

    def to_dict(self, *, receipt_emitted: bool = False) -> dict[str, Any]:
        return {
            "verdict": self.verdict, "ok": self.ok, "passed": self.ok,
            "files_scanned": self.files_scanned,
            "errors": len(self.errors), "warnings": len(self.warnings),
            "findings": [f.to_dict() for f in self.findings],
            "receipt": {"topic": RECEIPT_TOPIC, "emitted": receipt_emitted},
        }


def shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    n = len(text)
    return -sum((c / n) * math.log2(c / n) for c in Counter(text).values())


def stem(word: str) -> str:
    w = word.lower().strip("'")
    for suf in _SUFFIXES:
        if w.endswith(suf) and len(w) - len(suf) >= 4:
            return w[: -len(suf)]
    return w


ALLOW_MARKER = "bento-guard: allow"


def _identifier_like(token: str) -> bool:
    """Snake/kebab-case identifiers, slugs and ULID-style ids are high entropy but are not secrets."""
    if _ID_LIKE.match(token):
        return True
    segs = [x for x in re.split(r"[_\-]", token) if x]
    return len(segs) >= 3 and sum(x.isalpha() and len(x) >= 3 for x in segs) / len(segs) >= 0.6


def _mask(value: str) -> str:
    return (value[:3] + "***") if len(value) > 3 else "***"


def _is_excluded(rel: str, policy: GuardPolicy) -> bool:
    posix = rel.replace("\\", "/")
    name = posix.rsplit("/", 1)[-1]
    for glob in policy.exclude_globs:
        # A glob like `.venv/*` means "this directory anywhere in the tree", so it also covers
        # nested checkouts (`repo/.venv/...`) and per-repo scratch dirs (`repo/.pytest_tmp/...`).
        if fnmatch.fnmatch(posix, glob) or fnmatch.fnmatch(posix, f"*/{glob}") or fnmatch.fnmatch(name, glob):
            return True
    return False


# ----- Layer 1 -----------------------------------------------------------------------------------


def _layer1_path(rel: str, policy: GuardPolicy) -> list[Finding]:
    posix = rel.replace("\\", "/")
    name = posix.rsplit("/", 1)[-1]
    out: list[Finding] = []
    for pat in policy.restricted_paths:
        if fnmatch.fnmatch(posix, pat) or fnmatch.fnmatch(name, pat) or posix.startswith(pat.rstrip("*/") + "/"):
            out.append(Finding(1, "GUARD_ERR_ZONE0_PATH_STAGED", rel, 0, f"Restricted Zone 0 path matches {pat!r}"))
            break
    if name in policy.forbidden_filenames or name.startswith(".env."):
        out.append(Finding(1, "GUARD_ERR_FORBIDDEN_FILE", rel, 0, f"Forbidden filename {name!r}"))
    suffix = Path(name).suffix.lower()
    if suffix in policy.forbidden_extensions:
        out.append(Finding(1, "GUARD_ERR_FORBIDDEN_EXTENSION", rel, 0, f"Forbidden extension {suffix!r}"))
    return out


def _gitignore_breadcrumbs(rel: str, lines: list[tuple[int, str]], policy: GuardPolicy) -> list[Finding]:
    if rel.replace("\\", "/").rsplit("/", 1)[-1] != ".gitignore":
        return []
    out: list[Finding] = []
    for no, text in lines:
        entry = text.strip().strip("/").rstrip("*").strip("/")
        if not entry or entry.startswith("#"):
            continue
        for pat in policy.restricted_paths:
            root = pat.split("/")[0].rstrip("*")
            if root and entry == root:
                out.append(Finding(1, "GUARD_ERR_GITIGNORE_BREADCRUMB", rel, no, f".gitignore names Zone 0 directory {root!r}"))
    return out


# ----- Layer 2 -----------------------------------------------------------------------------------


def _layer2_secrets(rel: str, lines: list[tuple[int, str]], policy: GuardPolicy) -> list[Finding]:
    out: list[Finding] = []
    posix = rel.replace("\\", "/")
    name = posix.rsplit("/", 1)[-1]
    public_artifact = any(fnmatch.fnmatch(name, g) or fnmatch.fnmatch(posix, g) for g in policy.public_artifact_globs)
    joined = "\n".join(t for _, t in lines)
    for m in _PEM_BODY.finditer(joined):
        out.append(Finding(2, "GUARD_ERR_SECRET_DETECTED", rel, joined.count("\n", 0, m.start()) + 1, "private_key_pem with key body detected (---***)"))
    for no, text in lines:
        if ALLOW_MARKER in text:
            continue
        pattern_hit = False
        for label, rx in _SECRET_PATTERNS:
            m = rx.search(text)
            if m:
                pattern_hit = True
                out.append(Finding(2, "GUARD_ERR_SECRET_DETECTED", rel, no, f"{label} detected ({_mask(m.group(0))})"))
        for rx, label in ((_WIN_HOME, "windows user path"), (_NIX_HOME, "unix user path")):
            m = rx.search(text)
            if m and not _PLACEHOLDER_PATH.search(text[m.start() : m.end() + 6]):
                out.append(Finding(2, "GUARD_ERR_WORKSTATION_PATH_LEAK", rel, no, f"{label} for user {_mask(m.group(1))}"))
        m = _PRIVATE_IP.search(text)
        if m and not _SECTION_CONTEXT.search(text[max(0, m.start() - 14) : m.start()]):
            out.append(Finding(2, "GUARD_ERR_WORKSTATION_PATH_LEAK", rel, no, f"private LAN IP {m.group(0)} (use RFC 5737 ranges)"))
        if public_artifact or pattern_hit:
            continue  # one secret finding per line
        for tok in _ENTROPY_TOKEN.findall(text):
            if (
                len(tok) >= policy.entropy_min_length
                and any(c.isdigit() for c in tok)
                and any(c.isalpha() for c in tok)
                and not _identifier_like(tok)
                and shannon_entropy(tok) >= policy.shannon_entropy_threshold
            ):
                out.append(Finding(2, "GUARD_ERR_SECRET_DETECTED", rel, no, f"high-entropy token ({_mask(tok)}, H>={policy.shannon_entropy_threshold})"))
                break
    return out


# ----- Layer 3 -----------------------------------------------------------------------------------


def _tokens(lines: list[tuple[int, str]], policy: GuardPolicy) -> list[tuple[str, int]]:
    toks: list[tuple[str, int]] = []
    for no, text in lines:
        for w in _WORD.findall(text):
            toks.append((stem(w) if policy.enable_stemming else w.lower(), no))
    return toks


def _layer3_lexical(rel: str, lines: list[tuple[int, str]], policy: GuardPolicy, base_dir: Path | None) -> list[Finding]:
    out: list[Finding] = []
    terms = policy.all_denylist_terms(base_dir)
    toks = _tokens(lines, policy)
    stems_only = [t for t, _ in toks]
    for term in terms:
        term_stems = [stem(w) if policy.enable_stemming else w.lower() for w in _WORD.findall(term)]
        if not term_stems:
            continue
        n = len(term_stems)
        for i in range(0, max(0, len(stems_only) - n + 1)):
            if stems_only[i : i + n] == term_stems:
                out.append(Finding(3, "GUARD_ERR_LEXICAL_DENYLIST", rel, toks[i][1], "Zone 0 deny-list term matched"))
                break
    window = max(2, policy.concept_cluster_window_tokens)
    for cluster in policy.concept_clusters:
        cstems = {stem(s) if policy.enable_stemming else s.lower() for s in cluster.stems}
        last_end = -1
        for i in range(len(toks)):
            if i <= last_end:
                continue
            seg = {t for t, _ in toks[i : i + window]}
            matched = cstems & seg
            if len(matched) >= 2 and len(matched) / len(cstems) >= policy.concept_cluster_threshold:
                out.append(
                    Finding(3, "GUARD_WARN_SEMANTIC_PARAPHRASE", rel, toks[i][1],
                            f"concept cluster {cluster.name!r} co-occurrence ({len(matched)}/{len(cstems)} stems)", "warn")
                )
                last_end = i + window
    return out


# ----- Layer 4 -----------------------------------------------------------------------------------


def _py_files(root: Path, policy: GuardPolicy) -> list[Path]:
    files: list[Path] = []
    for p in root.rglob("*.py"):
        rel = p.relative_to(root).as_posix()
        if not _is_excluded(rel, policy):
            files.append(p)
    return files


def _collect_references(root: Path, policy: GuardPolicy) -> Counter[str]:
    refs: Counter[str] = Counter()
    for p in _py_files(root, policy):
        try:
            tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                refs[node.id] += 1
            elif isinstance(node, ast.Attribute):
                refs[node.attr] += 1
            elif isinstance(node, (ast.ImportFrom, ast.Import)):
                for alias in node.names:
                    refs[alias.name.split(".")[-1]] += 1
    for extra in list(root.glob("pyproject.toml")) + list(root.glob("*/pyproject.toml")):
        refs.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", extra.read_text(encoding="utf-8", errors="replace")))
    return refs


def _layer4_dead_stubs(path: Path, rel: str, root: Path, refs: Counter[str]) -> list[Finding]:
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    src_lines = text.splitlines()
    out: list[Finding] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        name = node.name
        if name.startswith("_") or name.startswith("test_") or name == "main":
            continue
        if node.decorator_list:  # registered with a framework (routes, commands, public_api, dataclass...)
            if any("public_api" in ast.dump(d) for d in node.decorator_list):
                continue
            if not isinstance(node, ast.ClassDef):
                continue
        context = "\n".join(src_lines[max(0, node.lineno - 3) : node.lineno])
        if PUBLIC_API_MARKER.search(context):
            continue
        # references excluding the definition itself
        if refs.get(name, 0) <= 0:
            out.append(Finding(4, "GUARD_ERR_UNREFERENCED_STUB", rel, node.lineno,
                               f"exported {name!r} has zero callers or justification (annotate '# public-api: <url>')"))
    return out


# ----- Orchestration -----------------------------------------------------------------------------


def _read_lines(p: Path) -> list[tuple[int, str]] | None:
    try:
        data = p.read_bytes()
    except OSError:
        return None
    if b"\x00" in data[:4096]:
        return None
    text = data.decode("utf-8", errors="replace")
    if IGNORE_MARKER in text[:2000]:
        return None
    return list(enumerate(text.splitlines(), start=1))


def _scan_lines(rel: str, lines: list[tuple[int, str]], policy: GuardPolicy, base_dir: Path | None) -> list[Finding]:
    posix = rel.replace("\\", "/")
    if any(fnmatch.fnmatch(posix, g) for g in policy.allow_paths):
        return []
    lines = [(n, t) for n, t in lines if ALLOW_MARKER not in t]
    return (
        _gitignore_breadcrumbs(rel, lines, policy)
        + _layer2_secrets(rel, lines, policy)
        + _layer3_lexical(rel, lines, policy, base_dir)
    )


def scan_files(
    root: str | Path,
    rel_paths: list[str],
    policy: GuardPolicy,
    *,
    ast_layer: bool = False,
    policy_dir: Path | None = None,
) -> GuardReport:
    root_p = Path(root).resolve()
    report = GuardReport()
    refs = _collect_references(root_p, policy) if ast_layer and policy.forbid_unreferenced_stubs else None
    for rel in rel_paths:
        if _is_excluded(rel, policy):
            continue
        report.findings += _layer1_path(rel, policy)
        full = root_p / rel
        if not full.is_file():
            continue
        lines = _read_lines(full)
        report.files_scanned += 1
        if lines is None:
            continue
        report.findings += _scan_lines(rel, lines, policy, policy_dir or root_p)
        if refs is not None and full.suffix == ".py" and "tests" not in Path(rel).parts:
            report.findings += _layer4_dead_stubs(full, rel, root_p, refs)
    return report


def _git_toplevel(root: Path) -> Path | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=True, timeout=60,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    out = res.stdout.strip()
    return Path(out).resolve() if out else None


def _tracked_or_all(root: Path) -> list[str]:
    """Git-tracked + untracked files when ROOT is a worktree root, else every file under ROOT.

    `git ls-files` run inside a subdirectory of a larger repo resolves the enclosing worktree, so
    `--exclude-standard` silently hides a git-ignored subtree (e.g. `.pytest_tmp/`). Scanning an
    explicit path must never return an empty file set for that reason, so non-root paths fall back
    to a plain walk.
    """
    if _git_toplevel(root) == root:
        try:
            res = subprocess.run(
                ["git", "-C", str(root), "ls-files", "--cached", "--others", "--exclude-standard"],
                capture_output=True, text=True, check=True, timeout=60,
            )
            files = [ln for ln in res.stdout.splitlines() if ln.strip()]
            if files:
                return files
        except (subprocess.SubprocessError, OSError):
            pass
    return [p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()]


def scan_tree(
    root: str | Path, policy: GuardPolicy, *, ast_layer: bool = False, policy_dir: Path | None = None
) -> GuardReport:
    root_p = Path(root).resolve()
    return scan_files(root_p, _tracked_or_all(root_p), policy, ast_layer=ast_layer, policy_dir=policy_dir)


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _added_lines_from_diff(diff_text: str) -> dict[str, list[tuple[int, str]]]:
    files: dict[str, list[tuple[int, str]]] = {}
    cur: str | None = None
    new_no = 0
    for ln in diff_text.splitlines():
        if ln.startswith("+++ "):
            tgt = ln[4:].strip()
            cur = None if tgt == "/dev/null" else tgt[2:] if tgt.startswith("b/") else tgt
            if cur is not None:
                files.setdefault(cur, [])
        elif (m := _HUNK.match(ln)) and cur is not None:
            new_no = int(m.group(1))
        elif cur is not None and ln.startswith("+") and not ln.startswith("+++"):
            files[cur].append((new_no, ln[1:]))
            new_no += 1
        elif cur is not None and ln.startswith(" "):
            new_no += 1
    return files


def scan_diff(
    root: str | Path, policy: GuardPolicy, *, ref: str | None = None, staged: bool = True,
    policy_dir: Path | None = None, ast_layer: bool = True,
) -> GuardReport:
    """Scan only added lines of a staged diff (or `git diff <ref>`).

    When ROOT is not a git worktree (unpacked tarball, fresh workspace, CI checkout without `.git`)
    the diff cannot be computed, so the same 4-layer guarantees are delivered by scanning every file.
    """
    root_p = Path(root).resolve()
    if _git_toplevel(root_p) != root_p:
        # A subdirectory of some enclosing worktree has no diff of its own (and may sit under an
        # ignored path): scan every file so `scan-diff` can never silently report a clean PASS.
        return scan_tree(root_p, policy, ast_layer=ast_layer, policy_dir=policy_dir)
    cmd = ["git", "-C", str(root_p), "diff", "-U0", "--no-color"]
    cmd += [ref] if ref else (["--cached"] if staged else [])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if res.returncode != 0:
        return scan_tree(root_p, policy, ast_layer=ast_layer, policy_dir=policy_dir)
    report = GuardReport()
    for rel, added in _added_lines_from_diff(res.stdout).items():
        if _is_excluded(rel, policy):
            continue
        report.files_scanned += 1
        report.findings += _layer1_path(rel, policy)
        if added and IGNORE_MARKER not in "\n".join(t for _, t in added[:30]):
            report.findings += _scan_lines(rel, added, policy, policy_dir or root_p)
    return report


def scan_history(
    root: str | Path, policy: GuardPolicy, *, max_commits: int = 2000, policy_dir: Path | None = None
) -> GuardReport:
    """Scan every commit's added lines and paths from the root (Playbook 07 §1 `scan-history`)."""
    root_p = Path(root).resolve()
    res = subprocess.run(
        ["git", "-C", str(root_p), "log", "--all", f"--max-count={max_commits}", "-p", "-U0", "--no-color",
         "--pretty=format:@@@COMMIT %H"],
        capture_output=True, text=True, errors="replace", timeout=600,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git log failed: {res.stderr.strip()}")
    report = GuardReport()
    sha = ""
    chunk: list[str] = []

    def _flush() -> None:
        if not chunk:
            return
        for rel, added in _added_lines_from_diff("\n".join(chunk)).items():
            if _is_excluded(rel, policy):
                continue
            tag = f"{sha[:10]}:{rel}"
            report.findings += _layer1_path(rel, policy)
            if added and IGNORE_MARKER not in "\n".join(t for _, t in added[:30]):
                report.findings += _scan_lines(tag, added, policy, policy_dir or root_p)
        report.files_scanned += 1

    for ln in res.stdout.splitlines():
        if ln.startswith("@@@COMMIT "):
            _flush()
            chunk = []
            sha = ln.split(" ", 1)[1].strip()
        else:
            chunk.append(ln)
    _flush()
    return report


class SpecFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    signatures: list[str] = Field(default_factory=list)
    docstrings: list[str] = Field(default_factory=list)
    tests: list[str] = Field(default_factory=list)


class SanitizedTechnicalSpec(BaseModel):
    """Stage A -> Stage B handoff envelope: structured data only, zero free-form prose (Playbook 00 §3 Vector 4)."""

    model_config = ConfigDict(extra="forbid")

    version: str = "1"
    files: list[SpecFile]


def scan_spec(spec: dict[str, Any] | str | Path, policy: GuardPolicy, *, policy_dir: Path | None = None) -> GuardReport:
    """Validate a `SanitizedTechnicalSpec` envelope then run Layers 1-3 over every string it carries.

    A Stage A handoff may also arrive as loose JSON or plain Markdown: anything that is not a
    `{"files": [...]}` envelope is scanned string-by-string rather than rejected outright, because
    the leak, not the shape, is what must be blocked.
    """
    import json

    report = GuardReport()
    label = str(spec) if isinstance(spec, (str, Path)) else "<spec>"
    if isinstance(spec, (str, Path)):
        raw = Path(spec).read_text(encoding="utf-8-sig")
        try:
            doc: Any = json.loads(raw)
        except json.JSONDecodeError:
            doc = raw
    else:
        doc = spec
    if not (isinstance(doc, dict) and "files" in doc):
        return _scan_loose(doc, label, policy, policy_dir)
    try:
        model = SanitizedTechnicalSpec.model_validate(doc)
    except Exception as exc:  # noqa: BLE001 - schema violations are findings, not crashes
        report.findings.append(Finding(3, "GUARD_ERR_SPEC_SCHEMA", label, 0, f"spec violates SanitizedTechnicalSpec schema: {type(exc).__name__}"))
        return report
    for f in model.files:
        report.files_scanned += 1
        report.findings += _layer1_path(f.path, policy)
        strings = f.signatures + f.docstrings + f.tests + [f.path]
        lines = list(enumerate(strings, start=1))
        report.findings += _scan_lines(f"{label}::{f.path}", lines, policy, policy_dir)
    return report


def _string_leaves(doc: Any, label: str = "$") -> list[tuple[str, str]]:
    """Every string a JSON-ish document carries, tagged with a dotted path for the finding."""
    if isinstance(doc, str):
        return [(label, doc)]
    if isinstance(doc, dict):
        return [leaf for k, v in doc.items() for leaf in _string_leaves(v, f"{label}.{k}")]
    if isinstance(doc, list):
        return [leaf for i, v in enumerate(doc) for leaf in _string_leaves(v, f"{label}[{i}]")]
    return []


def _scan_loose(doc: Any, label: str, policy: GuardPolicy, policy_dir: Path | None) -> GuardReport:
    report = GuardReport()
    for where, text in _string_leaves(doc):
        report.files_scanned += 1
        lines = list(enumerate(text.splitlines() or [text], start=1))
        report.findings += _scan_lines(f"{label}::{where}", lines, policy, policy_dir)
    return report
