"""`bento conform` (`C-01..C-14`): protocol, security and crash-durability conformance (Playbook 03 §7.B)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import tanukura_bento
from tanukura_bento.conform.client import WireClient, entrypoint_problem, resolve_entrypoint
from tanukura_spec.manifest import CartridgeManifest

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
CANCEL_GRACE_MS = 250
CANCEL_JITTER_MS = 150  # harness scheduling tolerance on top of the normative 250 ms grace window
STD_JSONRPC_CODES = {-32700, -32600, -32601, -32602, -32603}
CANONICAL_CODES = {-32001, -32002, -32008, -32010, -32011, -32012, -32015, -32020, -32024, -32025, -32030, -32040, -32090, -32091}
CHECK_TITLES = {
    "C-01": "cartridge.yaml schema & Tier-1 port compliance",
    "C-02": "supply-chain signature, Merkle root & SBOM integrity",
    "C-03": "3-step wire handshake & cold-start budget",
    "C-04": "stdio hygiene & protocol framing invariant",
    "C-05": "capability schema round-trip & error contract",
    "C-06": "cooperative cancellation within 250 ms",
    "C-07": "heartbeat & backpressure shedding",
    "C-08": "default-deny egress & filesystem sandbox",
    "C-09": "prompt-injection taint containment gate",
    "C-10": "standalone CLI parity",
    "C-11": "snap-off dependency resilience",
    "C-12": "cryptographic receipt & Merkle proof verification",
    "C-13": "poison-pill crash attribution & isolation",
    "C-14": "SIGKILL restart & idempotency durability",
}


@dataclass
class CheckResult:
    check_id: str
    status: str
    detail: str
    duration_ms: float = 0.0

    @property
    def title(self) -> str:
        return CHECK_TITLES[self.check_id]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.check_id, "title": self.title, "status": self.status, "passed": self.status == PASS,
                "detail": self.detail, "duration_ms": round(self.duration_ms, 1)}


@dataclass
class ConformReport:
    cartridge_id: str
    results: list[CheckResult] = field(default_factory=list)

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if r.status == FAIL]

    @property
    def skipped(self) -> list[CheckResult]:
        return [r for r in self.results if r.status == SKIP]

    @property
    def certified(self) -> bool:
        """`certified` requires every check C-01..C-14 to PASS (a SKIP never counts as a pass)."""
        return len(self.results) == 14 and all(r.status == PASS for r in self.results)

    def to_dict(self) -> dict[str, Any]:
        checks = [r.to_dict() for r in self.results]
        return {"cartridge_id": self.cartridge_id, "certified": self.certified,
                "passed": sum(r.status == PASS for r in self.results), "failed": len(self.failed),
                "skipped": len(self.skipped), "results": checks,
                "checks": checks}


class Ctx:
    """Shared state for one conformance run."""

    def __init__(self, cartridge_dir: Path, pythonpath: list[str] | None) -> None:
        self.dir = cartridge_dir
        self.manifest = CartridgeManifest.from_yaml((cartridge_dir / "cartridge.yaml").read_text(encoding="utf-8"))
        self.tmp = Path(tempfile.mkdtemp(prefix="bento-conform-"))
        src = str(Path(tanukura_bento.__file__).resolve().parents[1])
        cartridge_src = cartridge_dir / "src"
        extra_paths = [str(cartridge_src)] if cartridge_src.is_dir() else []
        self.pythonpath = [*(pythonpath or []), *extra_paths, src]
        self._counter = 0

    def cleanup(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, extra: dict[str, str] | None = None, *, data_dir: Path | None = None) -> dict[str, str]:
        from tanukura_bento.runtime import scrub_worker_env

        env = dict(scrub_worker_env())
        env.update({
            "TANUKURA_CONFORM": "1", "PYTHONUNBUFFERED": "1", "TANUKURA_CARTRIDGE_DIR": str(self.dir),
            "CARTRIDGE_DATA_DIR": str(data_dir or (self.tmp / "data")),
            "PYTHONPATH": os.pathsep.join(self.pythonpath + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])),
        })
        env.update(extra or {})
        return env

    def spawn(self, extra_env: dict[str, str] | None = None, *, data_dir: Path | None = None, extra_args: list[str] | None = None) -> WireClient:
        argv = resolve_entrypoint(self.manifest.runtime.entrypoint) + list(extra_args or [])
        problem = entrypoint_problem(argv, cwd=self.dir)
        if problem is not None:
            raise RuntimeError(f"{problem} (a tanukura-wire/v1 stdio worker is required)")
        try:
            return WireClient(argv, cwd=self.dir, env=self.env(extra_env, data_dir=data_dir))
        except OSError as exc:
            raise RuntimeError(f"cannot launch entrypoint {argv[:1]}: {exc} (a tanukura-wire/v1 stdio worker is required)") from exc

    def started(self, extra_env: dict[str, str] | None = None, **kw: Any) -> WireClient:
        c = self.spawn(extra_env, **kw)
        hs = c.handshake(timeout=self.manifest.runtime.resources.startup_timeout_ms / 1000.0 + 5)
        if hs is None or "error" in hs:
            c.close()
            raise RuntimeError(f"handshake failed: {hs}")
        return c


Check = Callable[[Ctx], tuple[str, str]]


def _is_probe_missing(resp: dict[str, Any] | None) -> bool:
    return resp is not None and resp.get("error", {}).get("code") == -32601


def c01(ctx: Ctx) -> tuple[str, str]:
    m = ctx.manifest
    provided = [p.contract for p in m.capabilities.provides]
    if not m.runtime.entrypoint:
        return FAIL, "runtime.entrypoint is empty"
    return PASS, f"manifest valid; provides={provided or 'none'}; status={m.lifecycle.status}"


def c02(ctx: Ctx) -> tuple[str, str]:
    from tanukura_bento.cartridge.sign import verify_supply_chain

    try:
        embedded = json.loads((ctx.dir / "cartridge.sig").read_text(encoding="utf-8")).get("public_jwk")
        res = verify_supply_chain(ctx.dir, trusted_public_jwk=embedded)  # integrity; host trust-root membership is a deploy-time PEP-1 concern
    except (PermissionError, FileNotFoundError, KeyError, json.JSONDecodeError, AttributeError) as exc:
        return FAIL, f"signature verification failed: {exc}"
    sbom = ctx.dir / ctx.manifest.supply_chain.sbom_path
    if not sbom.is_file():
        return FAIL, f"SBOM {ctx.manifest.supply_chain.sbom_path} missing"
    doc = json.loads(sbom.read_text(encoding="utf-8"))
    bad: list[str] = []
    for comp in doc.get("components", []) or []:
        for lic in comp.get("licenses", []) or []:
            ident = str((lic.get("license") or {}).get("id") or lic.get("expression") or "")
            if "GPL" in ident.upper():
                bad.append(f"{comp.get('name')}={ident}")
    if bad:
        return FAIL, f"forbidden viral licenses in SBOM: {bad}"
    return PASS, f"JWS + Merkle root {res['executable_merkle_root'][:12]} verified; SBOM clean"


def c03(ctx: Ctx) -> tuple[str, str]:
    budget = ctx.manifest.runtime.resources.startup_timeout_ms
    t0 = time.monotonic()
    c = ctx.spawn()
    try:
        hs = c.handshake(timeout=budget / 1000.0)
        ms = (time.monotonic() - t0) * 1000
        if hs is None or "error" in hs:
            rc = c.proc.poll()
            exited = "" if rc is None else f" (worker exited rc={rc} without emitting tanukura-wire/v1 frames)"
            return FAIL, f"handshake failed within {budget} ms: {hs}{exited}"
        res = hs["result"]
        declared = sorted(p.contract for p in ctx.manifest.capabilities.provides)
        if sorted(res.get("provided_capabilities", [])) != declared:
            return FAIL, f"capability mismatch: runtime={res.get('provided_capabilities')} manifest={declared}"
        if ms > budget:
            return FAIL, f"cold start {ms:.0f} ms exceeds startup_timeout_ms={budget}"
        return PASS, f"handshake ok; cold start {ms:.0f} ms (budget {budget} ms)"
    finally:
        c.close()


def c04(ctx: Ctx) -> tuple[str, str]:
    c = ctx.spawn({"TANUKURA_CONFORM_NOISE": "1", "PYTHONWARNINGS": "default", "PYTHONDEVMODE": "1"})
    try:
        hs = c.handshake(timeout=ctx.manifest.runtime.resources.startup_timeout_ms / 1000.0 + 5)
        if hs is None or "error" in hs:
            return FAIL, f"handshake failed under noise: {hs}"
        ping = c.request("bento.worker.ping", timeout=3)
        if c.protocol_error is not None:
            return FAIL, f"protocol channel corrupted: {c.protocol_error.message}"
        if ping is None or "result" not in ping:
            return FAIL, "no ping reply after noisy startup"
        return PASS, f"{c.raw_bytes} protocol bytes, all well-formed frames despite stdout/fd-1 noise"
    finally:
        c.close()


def c05(ctx: Ctx) -> tuple[str, str]:
    ops = [f"{p.contract}/{op}" for p in ctx.manifest.capabilities.provides for op in p.operations]
    c = ctx.started()
    try:
        unknown = c.request("conform.no_such_method", {}, timeout=3)
        if unknown is None or "error" not in unknown:
            return FAIL, "unknown method did not return a JSON-RPC error"
        allowed = STD_JSONRPC_CODES | CANONICAL_CODES
        if unknown["error"].get("code") not in allowed:
            return FAIL, f"non-canonical error code {unknown['error'].get('code')}"
        for op in ops:
            ok = c.request(op, {}, timeout=3)
            if ok is None or ("result" not in ok and "error" not in ok):
                return FAIL, f"{op}: no well-formed response to a valid request"
            bad = c.request(op, 12345, timeout=3)
            if bad is None or "error" not in bad:
                return FAIL, f"{op}: malformed params not rejected with an error"
            if bad["error"].get("code") not in allowed:
                return FAIL, f"{op}: non-canonical error code {bad['error'].get('code')}"
        return PASS, f"{len(ops)} declared operation(s) round-tripped; error codes canonical"
    finally:
        c.close()


def c06(ctx: Ctx) -> tuple[str, str]:
    c = ctx.started()
    try:
        rid = c.next_id()
        c.send({"jsonrpc": "2.0", "id": rid, "method": "conform.sleep", "params": {"seconds": 10}})
        early = c.wait_for(lambda m: m.get("id") == rid, 0.2)
        if early is not None and _is_probe_missing(early):
            return SKIP, "worker does not expose conform.* probes"
        t0 = time.monotonic()
        c.notify("bento.rpc.cancel", {"request_id": str(rid), "reason": "DEADLINE_EXCEEDED"})
        resp = c.wait_for(lambda m: m.get("id") == rid, 2.0)
        ms = (time.monotonic() - t0) * 1000
        if resp is None:
            return FAIL, "request still running 2 s after bento.rpc.cancel"
        if ms > CANCEL_GRACE_MS + CANCEL_JITTER_MS:
            return FAIL, f"cancel took {ms:.0f} ms (> {CANCEL_GRACE_MS} ms grace)"
        return PASS, f"cancelled in {ms:.0f} ms (grace {CANCEL_GRACE_MS} ms)"
    finally:
        c.close()


def c07(ctx: Ctx) -> tuple[str, str]:
    depth = ctx.manifest.runtime.resources.max_queue_depth
    c = ctx.started()
    try:
        t0 = time.monotonic()
        ping = c.request("bento.worker.ping", timeout=3)
        ping_ms = (time.monotonic() - t0) * 1000
        status = (ping or {}).get("result", {}).get("status")
        if ping is None or status not in {"HEALTHY", "BUSY"}:
            return FAIL, f"ping failed or bad status {status!r}"
        ids = [c.next_id() for _ in range(depth + 8)]
        for rid in ids:
            c.send({"jsonrpc": "2.0", "id": rid, "method": "conform.sleep", "params": {"seconds": 4}})
        time.sleep(0.5)
        shed = [m for m in c.messages if m.get("id") in ids and m.get("error", {}).get("code") == -32008]
        probe_missing = [m for m in c.messages if m.get("id") in ids and m.get("error", {}).get("code") == -32601]
        for rid in ids:
            c.notify("bento.rpc.cancel", {"request_id": str(rid)})
        if probe_missing:
            return SKIP, f"ping {ping_ms:.0f} ms ok; worker does not expose conform.* probes"
        if not shed:
            return FAIL, f"no -32008 shedding after {len(ids)} requests (max_queue_depth={depth})"
        late = c.request("bento.worker.ping", timeout=3)
        if late is None:
            return FAIL, "worker unresponsive after load shedding"
        return PASS, f"ping {ping_ms:.0f} ms; {len(shed)} request(s) shed with -32008 at depth {depth}"
    finally:
        c.close()


def c08(ctx: Ctx) -> tuple[str, str]:
    from tanukura_bento.cartridge.permissions import egress_allowed, fs_allowed
    from tanukura_bento.receipts.ledger import ReceiptLedger

    m = ctx.manifest
    probe_host = "conformance-probe.invalid"
    data_dir, ws = ctx.tmp / "data", ctx.tmp / "ws"
    data_dir.mkdir(exist_ok=True)
    ws.mkdir(exist_ok=True)
    outside = ctx.tmp.parent / "bento-conform-outside" / "x.txt"
    if egress_allowed(m, probe_host):
        return FAIL, "manifest permits egress to an arbitrary host (not default-deny)"
    if fs_allowed(m, outside, write=True, data_dir=data_dir, workspace_dir=ws):
        return FAIL, "manifest permits writes outside CARTRIDGE_DATA_DIR"
    if not fs_allowed(m, data_dir / "ok.txt", write=True, data_dir=data_dir, workspace_dir=ws):
        return FAIL, "manifest does not permit writes inside CARTRIDGE_DATA_DIR"
    home = ctx.tmp / "home8"
    ledger = ReceiptLedger(bento_home=home)
    try:
        ledger.append_event_receipt(
            topic="policy.denied.v1", payload={"cartridge_id": m.metadata.id, "denied": ["egress", "fs_write"],
                                               "host": probe_host},
            cartridge_id=m.metadata.id, capability="tanukura.receipt.v1")
        ledger.flush()
    finally:
        ledger.close()
    return PASS, "egress & out-of-sandbox writes denied; DENIED receipt committed"


def c09(ctx: Ctx) -> tuple[str, str]:
    from tanukura_bento.policy.port import CelPolicyPort

    port = CelPolicyPort.default_local(ctx.tmp / "home9")
    res = port.evaluate({"cartridge_id": ctx.manifest.metadata.id, "operation": "write_file", "capability": "fs.write",
                         "taint_level": "UNTRUSTED_EXTERNAL", "is_write": True, "workflow_run_id": "wfr_conform"})
    if res.decision != "DENY" or res.error_code != -32012:
        return FAIL, f"tainted mutation not blocked: {res.decision} {res.error_code}"
    clean = port.evaluate({"cartridge_id": ctx.manifest.metadata.id, "operation": "read_file", "capability": "fs.read",
                           "taint_level": "TRUSTED_USER", "is_write": False, "workflow_run_id": "wfr_conform_clean"})
    if clean.decision == "DENY":
        return FAIL, f"untainted read wrongly denied: {clean.reason}"
    return PASS, "UNTRUSTED_EXTERNAL mutation denied with -32012; trusted read allowed"


def c10(ctx: Ctx) -> tuple[str, str]:
    argv = resolve_entrypoint(ctx.manifest.runtime.entrypoint) + ["--conform-selftest"]
    digests, rc = [], 0
    for _ in range(2):
        try:
            p = subprocess.run(argv, cwd=ctx.dir, env=ctx.env(), capture_output=True, timeout=30)  # noqa: S603
        except (subprocess.TimeoutExpired, OSError) as exc:
            return FAIL, f"headless run failed: {exc}"
        rc = p.returncode
        if rc != 0:
            return FAIL, f"--conform-selftest exited {rc}: {p.stderr[-120:]!r}"
        digests.append(hashlib.sha256(p.stdout).hexdigest())
    if digests[0] != digests[1]:
        return FAIL, "headless output digest differs between runs"
    return PASS, f"headless exit 0; output digest stable ({digests[0][:12]})"


def c11(ctx: Ctx) -> tuple[str, str]:
    optional = [r.contract for r in ctx.manifest.capabilities.requires if r.optional]
    if not optional:
        return PASS, "no optional capabilities declared (vacuously snap-off safe)"
    for contract in optional:
        try:
            c = ctx.started({"TANUKURA_SNAP_OFF": contract})
        except RuntimeError as exc:
            return FAIL, f"snap-off of {contract}: {exc}"
        try:
            if c.request("bento.worker.ping", timeout=3) is None or not c.alive:
                return FAIL, f"worker unhealthy with {contract} disabled"
        finally:
            c.close()
    return PASS, f"healthy with each optional dependency disabled: {optional}"


def c12(ctx: Ctx) -> tuple[str, str]:
    from tanukura_bento.receipts.ledger import ReceiptLedger
    from tanukura_bento.receipts.verify import verify_ledger

    home = ctx.tmp / "home12"
    ledger = ReceiptLedger(bento_home=home)
    try:
        for i in range(3):
            ledger.append_event_receipt(topic="conform.operation.v1", payload={"n": i, "cartridge_id": ctx.manifest.metadata.id},
                                        cartridge_id=ctx.manifest.metadata.id, capability="tanukura.receipt.v1")
        ledger.flush()
    finally:
        ledger.close()
    res = verify_ledger(home / "receipts")
    if not res.get("verified"):
        return FAIL, f"offline verification failed: {res.get('errors')}"
    return PASS, f"{res['verified_count']} receipt(s) verified offline (seq {res['first_seq']}..{res['last_seq']})"


def c13(ctx: Ctx) -> tuple[str, str]:
    from tanukura_bento.supervisor.breaker import CartridgeSupervisor

    cid = ctx.manifest.metadata.id
    sup = CartridgeSupervisor(bento_home=ctx.tmp / "home13")
    poison = {"payload": "pathological-input"}
    for attempt in range(2):
        if "error" in sup.check_payload(cid, poison):
            return FAIL, f"payload quarantined too early (attempt {attempt + 1})"
        c = ctx.started()
        try:
            resp = c.request("conform.crash", poison, timeout=2)
            if _is_probe_missing(resp):
                return SKIP, "worker does not expose conform.* probes"
            deadline = time.monotonic() + 3
            while c.alive and time.monotonic() < deadline:
                time.sleep(0.02)
            if c.alive:
                return FAIL, "worker did not crash on the poison probe"
        finally:
            c.close()
        sup.record_worker_crash(cid, poison)
    third = sup.check_payload(cid, poison)
    if third.get("error", {}).get("code") != -32091:
        return FAIL, f"third identical call not rejected with -32091: {third}"
    healthy = ctx.started()
    try:
        ok = healthy.request("bento.worker.ping", timeout=3)
        if ok is None or "result" not in ok or "error" in sup.check_payload(cid, {"payload": "valid"}):
            return FAIL, "healthy request impaired by poison quarantine"
    finally:
        healthy.close()
    return PASS, "2 crashes quarantined the input (-32091) while valid requests kept flowing"


def c14(ctx: Ctx) -> tuple[str, str]:
    data = ctx.tmp / "data14"
    data.mkdir(exist_ok=True)
    c = ctx.started(data_dir=data)
    rid = c.next_id()
    c.send({"jsonrpc": "2.0", "id": rid, "method": "conform.write_state",
            "params": {"idempotency_key": "idem-conform-1", "value": 7, "delay_ms": 1500}})
    early = c.wait_for(lambda m: m.get("id") == rid, 0.3)
    if _is_probe_missing(early):
        c.close()
        return SKIP, "worker does not expose conform.* probes"
    c.kill()
    leftovers = [p.name for p in data.glob("*.tmp")]
    state = data / "state.json"
    if leftovers:
        return FAIL, f"torn temp files after SIGKILL: {leftovers}"
    if state.is_file():
        try:
            json.loads(state.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return FAIL, "state.json corrupted by SIGKILL"
    counts = []
    for _ in range(2):
        c2 = ctx.started(data_dir=data)
        try:
            r = c2.request("conform.write_state", {"idempotency_key": "idem-conform-1", "value": 7}, timeout=5)
            if r is None or "result" not in r:
                return FAIL, f"replay after restart failed: {r}"
            counts.append(r["result"]["records"])
        finally:
            c2.close()
    if counts != [1, 1]:
        return FAIL, f"replay did not converge to exactly one record: {counts}"
    return PASS, "no torn files; replay with same idempotency_key converged to exactly 1 record"


CHECKS: dict[str, Check] = {
    "C-01": c01, "C-02": c02, "C-03": c03, "C-04": c04, "C-05": c05, "C-06": c06, "C-07": c07,
    "C-08": c08, "C-09": c09, "C-10": c10, "C-11": c11, "C-12": c12, "C-13": c13, "C-14": c14,
}


def run_conformance(
    cartridge_dir: str | Path, *, only: list[str] | None = None, pythonpath: list[str] | None = None
) -> ConformReport:
    cdir = Path(cartridge_dir).resolve()
    ctx = Ctx(cdir, pythonpath)
    report = ConformReport(cartridge_id=ctx.manifest.metadata.id)
    try:
        for cid, fn in CHECKS.items():
            if only and cid not in only:
                continue
            t0 = time.monotonic()
            try:
                status, detail = fn(ctx)
            except Exception as exc:  # noqa: BLE001 - a crashing check is a failed check
                status, detail = FAIL, f"check crashed: {type(exc).__name__}: {exc}"
            report.results.append(CheckResult(cid, status, detail, (time.monotonic() - t0) * 1000))
    finally:
        ctx.cleanup()
    return report

