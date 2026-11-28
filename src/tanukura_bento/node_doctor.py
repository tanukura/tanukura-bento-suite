"""Cluster node memory & leaked-daemon doctor for Linux / DGX unified-memory nodes.

Detects runaway non-workload background daemons (e.g. polkitd, wireplumber, bluetoothd,
packagekitd, fwupd) that leak unified CPU/GPU RAM on Linux compute nodes, reclaims
memory via targeted service restarts, and installs durable systemd cgroup v2 MemoryMax
drop-ins so leaks cannot recur across reboots.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from tanukura_bento.bus import BentoEventBus

# Map process comm name -> (scope: "system" | "user", systemd_unit)
WATCHED_DAEMONS: dict[str, tuple[str, str]] = {
    "polkitd": ("system", "polkit.service"),
    "bluetoothd": ("system", "bluetooth.service"),
    "packagekitd": ("system", "packagekit.service"),
    "fwupd": ("system", "fwupd.service"),
    "cups-browsed": ("system", "cups-browsed.service"),
    "wireplumber": ("user", "wireplumber.service"),
    "pipewire": ("user", "pipewire.service"),
    "tracker-miner-f": ("user", "tracker-miner-fs-3.service"),
    "tracker-miner-fs-3": ("user", "tracker-miner-fs-3.service"),
}

DEFAULT_CGROUP_TARGETS: tuple[tuple[str, str], ...] = (
    ("system", "polkit.service"),
    ("system", "bluetooth.service"),
    ("user", "wireplumber.service"),
)


class LeakedDaemonFinding(BaseModel):
    pid: int
    comm: str
    user: str
    rss_mib: float
    scope: str  # "system" | "user"
    service: str


class NodeDoctorReport(BaseModel):
    target: str
    hostname: str = ""
    reachable: bool = False
    error: str = ""
    mem_total_gib: float = 0.0
    mem_available_before_gib: float = 0.0
    mem_available_after_gib: float = 0.0
    swap_used_mib: float = 0.0
    reclaimed_mib: float = 0.0
    low_memory_warning: bool = False
    leaked_daemons: list[LeakedDaemonFinding] = Field(default_factory=list)
    restarted_services: list[str] = Field(default_factory=list)
    installed_cgroup_caps: list[str] = Field(default_factory=list)
    top_processes: list[dict[str, Any]] = Field(default_factory=list)


def discover_ssh_hosts(ssh_config_path: Path | None = None) -> list[str]:
    """Discover concrete non-wildcard SSH Host aliases from env or ~/.ssh/config (+ Includes)."""
    env_hosts = os.environ.get("BENTO_CLUSTER_HOSTS", "").strip()
    if env_hosts:
        return [h.strip() for h in env_hosts.split(",") if h.strip()]

    root_cfg = ssh_config_path or (Path.home() / ".ssh" / "config")
    if not root_cfg.is_file():
        return []

    visited: set[Path] = set()
    hosts: list[str] = []

    def _walk(cfg_file: Path) -> None:
        resolved = cfg_file.resolve()
        if resolved in visited or not resolved.is_file():
            return
        visited.add(resolved)
        try:
            lines = resolved.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            return
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m_inc = re.match(r"^Include\s+(.+)$", line, flags=re.IGNORECASE)
            if m_inc:
                raw_inc = m_inc.group(1).strip().strip('"').strip("'")
                expanded = Path(os.path.expanduser(os.path.expandvars(raw_inc)))
                if not expanded.is_absolute():
                    expanded = resolved.parent / expanded
                if "*" in str(expanded) or "?" in str(expanded):
                    for matched in sorted(expanded.parent.glob(expanded.name)):
                        _walk(matched)
                else:
                    _walk(expanded)
                continue
            m_host = re.match(r"^Host\s+(.+)$", line, flags=re.IGNORECASE)
            if m_host:
                for token in m_host.group(1).split():
                    tok = token.strip()
                    if tok and "*" not in tok and "?" not in tok and not tok.startswith("!"):
                        if tok not in hosts:
                            hosts.append(tok)

    _walk(root_cfg)
    return hosts


def parse_probe_snapshot(raw_text: str, rss_limit_mib: float = 384.0) -> dict[str, Any]:
    """Parse structured output emitted by the remote/local Linux memory & RSS probe."""
    hostname = ""
    mem_kb: dict[str, int] = {}
    top_procs: list[dict[str, Any]] = []
    leaks: list[LeakedDaemonFinding] = []
    section = ""

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if line == "---HOST---":
            section = "host"
            continue
        if line == "---MEMINFO---":
            section = "mem"
            continue
        if line == "---PS---":
            section = "ps"
            continue
        if not line:
            continue

        if section == "host" and not hostname:
            hostname = line
        elif section == "mem":
            parts = line.split()
            if len(parts) >= 2 and parts[0].endswith(":"):
                key = parts[0][:-1]
                if parts[1].isdigit():
                    mem_kb[key] = int(parts[1])
        elif section == "ps":
            parts = line.split(None, 3)
            if len(parts) < 4 or not parts[0].isdigit() or not parts[1].isdigit():
                continue
            pid = int(parts[0])
            rss_kb = int(parts[1])
            user = parts[2]
            comm = parts[3].strip()
            rss_mib = round(rss_kb / 1024.0, 1)
            top_procs.append({"pid": pid, "user": user, "comm": comm, "rss_mib": rss_mib})
            if comm in WATCHED_DAEMONS and rss_mib >= rss_limit_mib:
                scope, svc = WATCHED_DAEMONS[comm]
                leaks.append(
                    LeakedDaemonFinding(
                        pid=pid,
                        comm=comm,
                        user=user,
                        rss_mib=rss_mib,
                        scope=scope,
                        service=svc,
                    )
                )

    mem_total_gib = round(mem_kb.get("MemTotal", 0) / (1024.0 * 1024.0), 2)
    mem_avail_gib = round(mem_kb.get("MemAvailable", 0) / (1024.0 * 1024.0), 2)
    swap_total = mem_kb.get("SwapTotal", 0)
    swap_free = mem_kb.get("SwapFree", 0)
    swap_used_mib = round(max(0, swap_total - swap_free) / 1024.0, 1)

    return {
        "hostname": hostname,
        "mem_total_gib": mem_total_gib,
        "mem_available_gib": mem_avail_gib,
        "swap_used_mib": swap_used_mib,
        "top_processes": top_procs[:12],
        "leaked_daemons": leaks,
    }


def build_cgroup_dropin_content(cap_max_mib: int = 256) -> str:
    high_mib = max(64, int(cap_max_mib * 0.75))
    return (
        "# Managed by tanukura-bento node_doctor: bound background daemon RSS on unified-memory nodes\n"
        "[Service]\n"
        "MemoryAccounting=yes\n"
        f"MemoryHigh={high_mib}M\n"
        f"MemoryMax={cap_max_mib}M\n"
    )


def _default_ssh_runner(target: str, remote_script: str, timeout: float = 20.0) -> tuple[int, str, str]:
    proc = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=6",
            target,
            remote_script,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


PROBE_SNIPPET = (
    "echo '---HOST---'; hostname; "
    "echo '---MEMINFO---'; grep -E '^(MemTotal|MemAvailable|SwapTotal|SwapFree):' /proc/meminfo; "
    "echo '---PS---'; ps -eo pid=,rss=,user=,comm= --sort=-rss | head -n 25"
)


def inspect_and_heal_node(
    target: str,
    *,
    rss_limit_mib: float = 384.0,
    mem_warn_gib: float = 6.0,
    fix: bool = False,
    install_cgroup_caps: bool = False,
    cap_max_mib: int = 256,
    ssh_runner: Callable[[str, str, float], tuple[int, str, str]] = _default_ssh_runner,
    timeout: float = 20.0,
) -> NodeDoctorReport:
    """Inspect a remote Linux/Spark node over SSH, optionally restarting leaked daemons & installing cgroup caps."""
    try:
        rc, out, err = ssh_runner(target, PROBE_SNIPPET, timeout)
    except Exception as exc:
        return NodeDoctorReport(target=target, reachable=False, error=str(exc))

    if rc != 0:
        return NodeDoctorReport(target=target, reachable=False, error=(err or out).strip() or f"ssh exit {rc}")

    snap = parse_probe_snapshot(out, rss_limit_mib=rss_limit_mib)
    before_gib = snap["mem_available_gib"]
    after_gib = before_gib
    restarted: list[str] = []
    capped: list[str] = []

    leaks: list[LeakedDaemonFinding] = snap["leaked_daemons"]
    actions_cmds: list[str] = []

    if install_cgroup_caps:
        dropin = build_cgroup_dropin_content(cap_max_mib=cap_max_mib)
        quoted_dropin = shlex.quote(dropin)
        for scope, svc in DEFAULT_CGROUP_TARGETS:
            if scope == "system":
                d_dir = f"/etc/systemd/system/{svc}.d"
                actions_cmds.append(
                    f"if systemctl list-unit-files {shlex.quote(svc)} >/dev/null 2>&1; then "
                    f"sudo -n mkdir -p {shlex.quote(d_dir)} && "
                    f"printf '%s' {quoted_dropin} | sudo -n tee {shlex.quote(d_dir + '/90-bento-memcap.conf')} >/dev/null && "
                    f"echo 'CAPPED:system:{svc}'; fi"
                )
            else:
                u_dir = f"$HOME/.config/systemd/user/{svc}.d"
                actions_cmds.append(
                    f"mkdir -p {u_dir} && "
                    f"printf '%s' {quoted_dropin} > {u_dir}/90-bento-memcap.conf && "
                    f"echo 'CAPPED:user:{svc}'"
                )
        actions_cmds.append("sudo -n systemctl daemon-reload 2>/dev/null || true")
        actions_cmds.append("systemctl --user daemon-reload 2>/dev/null || true")

    if fix and leaks:
        seen_svcs: set[tuple[str, str]] = set()
        for lk in leaks:
            key = (lk.scope, lk.service)
            if key in seen_svcs:
                continue
            seen_svcs.add(key)
            if lk.scope == "user":
                actions_cmds.append(
                    f"systemctl --user restart {shlex.quote(lk.service)} 2>/dev/null && echo 'RESTARTED:user:{lk.service}' || true"
                )
            else:
                actions_cmds.append(
                    f"sudo -n systemctl restart {shlex.quote(lk.service)} 2>/dev/null && echo 'RESTARTED:system:{lk.service}' || true"
                )

    if actions_cmds:
        actions_cmds.append("sleep 0.6")
        actions_cmds.append(PROBE_SNIPPET)
        rc2, out2, _ = ssh_runner(target, "; ".join(actions_cmds), timeout)
        if rc2 == 0 and out2:
            for line in out2.splitlines():
                s = line.strip()
                if s.startswith("RESTARTED:"):
                    restarted.append(s.split(":", 1)[1])
                elif s.startswith("CAPPED:"):
                    capped.append(s.split(":", 1)[1])
            snap2 = parse_probe_snapshot(out2, rss_limit_mib=rss_limit_mib)
            if snap2["mem_total_gib"] > 0:
                after_gib = snap2["mem_available_gib"]
                snap["swap_used_mib"] = snap2["swap_used_mib"]
                snap["top_processes"] = snap2["top_processes"]

    reclaimed_mib = round(max(0.0, (after_gib - before_gib) * 1024.0), 1)
    return NodeDoctorReport(
        target=target,
        hostname=snap["hostname"] or target,
        reachable=True,
        mem_total_gib=snap["mem_total_gib"],
        mem_available_before_gib=before_gib,
        mem_available_after_gib=after_gib,
        swap_used_mib=snap["swap_used_mib"],
        reclaimed_mib=reclaimed_mib,
        low_memory_warning=(after_gib < mem_warn_gib),
        leaked_daemons=leaks,
        restarted_services=restarted,
        installed_cgroup_caps=capped,
        top_processes=snap["top_processes"],
    )


def run_cluster_doctor(
    hosts: list[str] | None = None,
    *,
    rss_limit_mib: float = 384.0,
    mem_warn_gib: float = 6.0,
    fix: bool = False,
    install_cgroup_caps: bool = False,
    cap_max_mib: int = 256,
    event_bus: BentoEventBus | None = None,
    ssh_runner: Callable[[str, str, float], tuple[int, str, str]] = _default_ssh_runner,
) -> dict[str, Any]:
    """Run node doctor across all discovered or specified cluster hosts and optionally emit Bento events."""
    targets = [h.strip() for h in (hosts or discover_ssh_hosts()) if h.strip()]
    reports: list[NodeDoctorReport] = []
    for t in targets:
        rep = inspect_and_heal_node(
            t,
            rss_limit_mib=rss_limit_mib,
            mem_warn_gib=mem_warn_gib,
            fix=fix,
            install_cgroup_caps=install_cgroup_caps,
            cap_max_mib=cap_max_mib,
            ssh_runner=ssh_runner,
        )
        reports.append(rep)
        if event_bus is not None and rep.reachable:
            topic = "cluster.daemon_leak_healed" if rep.restarted_services else "cluster.node_checked"
            event_bus.publish(
                topic,
                source_app="bento-node-doctor",
                payload={
                    "target": rep.target,
                    "hostname": rep.hostname,
                    "mem_available_gib": rep.mem_available_after_gib,
                    "reclaimed_mib": rep.reclaimed_mib,
                    "leaked_count": len(rep.leaked_daemons),
                    "restarted_services": rep.restarted_services,
                    "installed_cgroup_caps": rep.installed_cgroup_caps,
                },
                push_to_peers=False,
            )

    total_reclaimed = round(sum(r.reclaimed_mib for r in reports), 1)
    total_leaks = sum(len(r.leaked_daemons) for r in reports)
    return {
        "ok": all(r.reachable for r in reports) if reports else True,
        "node_count": len(reports),
        "total_leaked_daemons": total_leaks,
        "total_reclaimed_mib": total_reclaimed,
        "nodes": [r.model_dump() for r in reports],
    }
