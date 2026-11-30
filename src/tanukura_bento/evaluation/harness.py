"""Golden eval harness: Wilson-score certification, SLO gates, snap-off parity and model-drift canary maths."""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tanukura_bento.conform.checks import Ctx
from tanukura_spec.manifest import _parse_yaml_subset

Z_95 = 1.959963984540054
MIN_CERTIFY_TRIALS = 30
KL_DRIFT_THRESHOLD = 0.05


def wilson_lower_bound(successes: int, n: int, z: float = Z_95) -> float:
    """Lower bound of the two-sided Wilson score interval for `successes/n`."""
    if n <= 0:
        return 0.0
    if not 0 <= successes <= n:
        raise ValueError("successes must be within [0, n]")
    p = successes / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return max(0.0, (centre - margin) / denom)


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile (q in [0, 100])."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100.0 * len(ordered)))
    return ordered[rank - 1]


def kl_divergence(p: dict[str, float], q: dict[str, float], *, epsilon: float = 1e-12) -> float:
    """KL(p || q) over the union of tokens, with additive smoothing for absent tokens."""
    keys = set(p) | set(q)
    sp = sum(p.values()) or 1.0
    sq = sum(q.values()) or 1.0
    total = 0.0
    for k in keys:
        pk = max(p.get(k, 0.0) / sp, epsilon)
        qk = max(q.get(k, 0.0) / sq, epsilon)
        total += pk * math.log(pk / qk)
    return total


def check_model_drift(
    baseline: list[dict[str, float]], current: list[dict[str, float]], *, threshold: float = KL_DRIFT_THRESHOLD
) -> dict[str, Any]:
    """Compare per-canary-prompt token distributions; flags `MODEL_PROVIDER_SILENT_DRIFT` above `threshold`."""
    if len(baseline) != len(current) or not baseline:
        raise ValueError("baseline and current fingerprints must be equal-length and non-empty")
    kls = [kl_divergence(b, c) for b, c in zip(baseline, current, strict=True)]
    drifted = max(kls) > threshold
    return {"kl_per_prompt": kls, "max_kl": max(kls), "threshold": threshold,
            "drift": "MODEL_PROVIDER_SILENT_DRIFT" if drifted else None, "ok": not drifted}


_PATH_TOKEN = re.compile(r"\.([A-Za-z_][\w-]*)|\[(\*|\d+)\]")


def _json_path(doc: Any, path: str) -> list[Any]:
    """Tiny JSONPath subset: `$`, `.key`, `[n]`, `[*]`."""
    if not path.startswith("$"):
        raise ValueError(f"unsupported json path {path!r}")
    nodes = [doc]
    pos = 1
    while pos < len(path):
        m = _PATH_TOKEN.match(path, pos)
        if not m:
            raise ValueError(f"unsupported json path {path!r}")
        pos = m.end()
        nxt: list[Any] = []
        for node in nodes:
            if m.group(1) is not None:
                if isinstance(node, dict) and m.group(1) in node:
                    nxt.append(node[m.group(1)])
            elif m.group(2) == "*":
                if isinstance(node, list):
                    nxt.extend(node)
            elif isinstance(node, list) and int(m.group(2)) < len(node):
                nxt.append(node[int(m.group(2))])
        nodes = nxt
    return nodes


def _assertion_ok(result: Any, a: dict[str, Any]) -> bool:
    kind, path = str(a.get("type")), str(a.get("path", "$"))
    found = _json_path(result, path)
    if kind == "json_path_exists":
        return bool(found)
    if kind == "json_path_equals":
        return bool(found) and found[0] == a.get("expected")
    if kind == "json_path_contains":
        exp = a.get("expected")
        return any(exp in v if isinstance(v, (list, str)) else v == exp for v in found)
    raise ValueError(f"unknown assertion type {kind!r}")


def load_suite(path: str | Path) -> dict[str, Any]:
    raw = Path(path).read_text(encoding="utf-8-sig")
    doc = json.loads(raw) if raw.lstrip().startswith("{") else _parse_yaml_subset(raw)
    if doc.get("kind") not in (None, "GoldenEvalSuite"):
        raise ValueError("not a GoldenEvalSuite")
    if not isinstance(doc.get("cases"), list):
        raise ValueError("GoldenEvalSuite must declare a `cases` list")
    return doc


@dataclass
class CaseResult:
    case_id: str
    stochastic: bool
    trials: int
    passes: int
    latencies_ms: list[float] = field(default_factory=list)
    wilson_lower: float = 0.0

    @property
    def flaky(self) -> bool:
        return 0 < self.passes < self.trials


@dataclass
class EvalReport:
    cartridge_id: str
    cases: list[CaseResult] = field(default_factory=list)
    gates: dict[str, dict[str, Any]] = field(default_factory=dict)
    certified: bool = False

    @property
    def wilson_lower_bound(self) -> float:
        """Worst-case Wilson 95% lower bound across stochastic cases (`0.0` when there are none)."""
        return min((c.wilson_lower for c in self.cases if c.stochastic), default=0.0)

    @property
    def flake_rate(self) -> float:
        stochastic = [c for c in self.cases if c.stochastic]
        return sum(c.flaky for c in stochastic) / len(stochastic) if stochastic else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "cartridge_id": self.cartridge_id, "certified": self.certified, "gates": self.gates,
            "drift_canary_passed": self.gates.get("model_drift", {}).get("ok", True),
            "wilson_lower_bound": round(self.wilson_lower_bound, 4),
            "flake_rate": round(self.flake_rate, 4),
            "cases": [{"id": c.case_id, "stochastic": c.stochastic, "trials": c.trials, "passes": c.passes,
                       "wilson_lower": round(c.wilson_lower, 4)} for c in self.cases],
        }


@dataclass
class OfflineCertification:
    """`eval --certify` verdict for a suite that declares its own observations (no worker, no LLM call)."""

    trials: int
    successes: int
    wilson_lower_bound: float
    flake_rate: float
    drift: str | None = None
    gates: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def certified(self) -> bool:
        return all(g["ok"] for g in self.gates.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "certified": self.certified, "trials": self.trials, "successes": self.successes,
            "wilson_lower_bound": round(self.wilson_lower_bound, 4), "flake_rate": round(self.flake_rate, 4),
            "drift": self.drift, "drift_canary_passed": self.drift is None, "gates": self.gates,
        }


def _observed_pass(case: dict[str, Any]) -> bool | None:
    """`simulated_pass` wins, then an `observed`/`expected` string match; `None` means undeclared."""
    if isinstance(case.get("simulated_pass"), bool):
        return case["simulated_pass"]
    if "observed" in case and "expected" in case:
        return str(case["observed"]) == str(case["expected"])
    return None


def canary_drift(canary_path: str | Path) -> str | None:
    doc = json.loads(Path(canary_path).read_text(encoding="utf-8-sig"))
    prompts = doc.get("prompts") or []
    baseline = [{f"t{i}": p for i, p in enumerate(pr.get("baseline_probs") or [])} for pr in prompts]
    current = [{f"t{i}": p for i, p in enumerate(pr.get("current_probs") or [])} for pr in prompts]
    return check_model_drift(baseline, current)["drift"]


def certify_offline_suite(
    suite_path: str | Path | None,
    *,
    canary_path: str | Path | None = None,
    simulated_drift: float | None = None,
    min_lb: float = 0.90,
    max_flake: float = 0.03,
) -> OfflineCertification:
    """Apply the N>=30 / Wilson / flake / drift gates to a suite's declared observations.

    `suite_path=None` certifies from the canary alone: the statistical gates fail for lack of
    trials, but a `MODEL_PROVIDER_SILENT_DRIFT` canary still blocks the run. `simulated_drift`
    injects a KL divergence directly, so the drift gate can be drilled without a provider.
    """
    cases: list[dict[str, Any]] = []
    declared: Any = None
    if suite_path is not None:
        doc = load_suite(suite_path)
        cases = [c for c in (doc.get("cases") or []) if isinstance(c, dict)]
        declared = doc.get("canary_kl_divergence")
    trials = len(cases)
    successes = sum(1 for c in cases if _observed_pass(c) is True)
    wilson = wilson_lower_bound(successes, trials)
    flake = sum(float(c.get("flake_rate") or 0.0) for c in cases) / trials if trials else 0.0
    if simulated_drift is not None:
        drift = "MODEL_PROVIDER_SILENT_DRIFT" if simulated_drift > KL_DRIFT_THRESHOLD else None
    elif canary_path is not None:
        drift = canary_drift(canary_path)
    else:
        drift = "MODEL_PROVIDER_SILENT_DRIFT" if declared is not None and float(declared) > KL_DRIFT_THRESHOLD else None
    gates = {
        "min_trials": {
            "ok": trials >= MIN_CERTIFY_TRIALS,
            "detail": f"N={trials} trials, minimum N>={MIN_CERTIFY_TRIALS} (insufficient sample size for eval --certify)"
            if trials < MIN_CERTIFY_TRIALS else f"N={trials} >= {MIN_CERTIFY_TRIALS}",
        },
        "wilson_lower_bound": {
            "ok": wilson >= min_lb,
            "detail": f"wilson lower bound {wilson:.3f} < {min_lb} (eval --certify fail)"
            if wilson < min_lb else f"wilson lower bound {wilson:.3f} >= {min_lb}",
        },
        "flake_rate": {
            "ok": flake <= max_flake,
            "detail": f"flake rate {flake:.3f} (max {max_flake})",
        },
        "model_drift": {"ok": drift is None, "detail": drift or "no silent model-provider drift"},
    }
    return OfflineCertification(trials, successes, wilson, flake, drift, gates)


def _run_suite_once(ctx: Ctx, suite: dict[str, Any], trials_override: int | None, extra_env: dict[str, str] | None) -> list[CaseResult]:
    meth = suite.get("methodology") or {}
    det_trials = int(((meth.get("deterministic_cases") or {}).get("trials_per_case")) or 1)
    sto_trials = int(((meth.get("stochastic_llm_cases") or {}).get("trials_per_case")) or MIN_CERTIFY_TRIALS)
    results: list[CaseResult] = []
    client = ctx.started(extra_env)
    try:
        for case in suite.get("cases") or []:
            stochastic = bool(case.get("stochastic"))
            n = trials_override or (sto_trials if stochastic else det_trials)
            inp = case.get("input") or {}
            op = str(inp.get("operation"))
            params = inp.get("params") if isinstance(inp.get("params"), dict) else {}
            res = CaseResult(str(case.get("id")), stochastic, n, 0)
            for _ in range(n):
                t0 = time.monotonic()
                resp = client.request(op, params, timeout=15)
                res.latencies_ms.append((time.monotonic() - t0) * 1000)
                if resp is not None and "result" in resp:
                    with_ok = all(_assertion_ok(resp["result"], a) for a in (case.get("assertions") or []))
                    res.passes += 1 if with_ok else 0
            res.wilson_lower = wilson_lower_bound(res.passes, res.trials)
            results.append(res)
    finally:
        client.close()
    return results


def run_eval(
    cartridge_dir: str | Path,
    *,
    suite_path: str | Path | None = None,
    certify: bool = False,
    trials: int | None = None,
    pythonpath: list[str] | None = None,
) -> EvalReport:
    """Run a cartridge's golden suite; with `certify=True` enforce N>=30 and the Wilson/SLO/flake/snap-off gates."""
    cdir = Path(cartridge_dir).resolve()
    ctx = Ctx(cdir, pythonpath)
    try:
        suite_file = Path(suite_path) if suite_path else cdir / ctx.manifest.lifecycle.eval_suite
        suite = load_suite(suite_file)
        meth = suite.get("methodology") or {}
        sto = meth.get("stochastic_llm_cases") or {}
        min_lb = float(sto.get("min_wilson_lower_bound", 0.90))
        max_flake = float(sto.get("max_flake_rate", 0.03))
        slos = suite.get("slos") or {}
        report = EvalReport(cartridge_id=ctx.manifest.metadata.id)

        cases = _run_suite_once(ctx, suite, trials, None)
        report.cases = cases
        if not certify:
            return report

        sto_cases = [c for c in cases if c.stochastic]
        short = [c.case_id for c in sto_cases if c.trials < MIN_CERTIFY_TRIALS]
        report.gates["min_trials"] = {"ok": not short, "detail": f"stochastic cases need N>={MIN_CERTIFY_TRIALS}: {short}" if short else f"N>={MIN_CERTIFY_TRIALS}"}
        det_fail = [c.case_id for c in cases if not c.stochastic and c.passes < c.trials]
        report.gates["deterministic_cases"] = {"ok": not det_fail, "detail": f"failing: {det_fail}" if det_fail else "all deterministic cases pass"}
        low = [(c.case_id, round(c.wilson_lower, 3)) for c in sto_cases if c.wilson_lower < min_lb]
        report.gates["wilson_lower_bound"] = {"ok": not low, "detail": f"below {min_lb}: {low}" if low else f"all >= {min_lb}"}
        flake = sum(c.flaky for c in sto_cases) / len(sto_cases) if sto_cases else 0.0
        report.gates["flake_rate"] = {"ok": flake <= max_flake, "detail": f"{flake:.3f} (max {max_flake})"}
        lats = [x for c in cases for x in c.latencies_ms]
        p95, p99 = percentile(lats, 95), percentile(lats, 99)
        lat_ok = p95 <= float(slos.get("max_p95_latency_ms", math.inf)) and p99 <= float(slos.get("max_p99_latency_ms", math.inf))
        report.gates["latency_slo"] = {"ok": lat_ok, "detail": f"p95={p95:.1f}ms p99={p99:.1f}ms"}
        if slos.get("require_snap_off_parity"):
            optional = [r.contract for r in ctx.manifest.capabilities.requires if r.optional]
            parity_ok, detail = True, "no optional dependencies"
            if optional:
                off = _run_suite_once(ctx, suite, trials, {"TANUKURA_SNAP_OFF": optional[0]})
                base = {c.case_id: c.passes for c in cases}
                parity_ok = all(base.get(c.case_id) == c.passes for c in off)
                detail = f"snap-off {optional[0]}: " + ("pass counts identical" if parity_ok else "pass counts diverge")
            report.gates["snap_off_parity"] = {"ok": parity_ok, "detail": detail}
        report.certified = all(g["ok"] for g in report.gates.values())
        return report
    finally:
        ctx.cleanup()
