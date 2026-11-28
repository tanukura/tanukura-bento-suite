"""Tanukura Bento Suite SDK — local app discovery, typed inter-app RPC, and SQLite WAL event bus."""

from tanukura_bento.auth import (
    TOKEN_HEADER,
    auth_headers,
    get_bento_token,
    require_bento_token,
    verify_bento_token,
)
from tanukura_bento.bus import BentoClient, BentoEventBus
from tanukura_bento.code_puppy import (
    install_into_code_puppy,
    register_code_puppy_plugin,
)
from tanukura_bento.fastapi_kit import bento_lifespan, create_bento_router
from tanukura_bento.installer import (
    ALL_HARNESS_IDS,
    inspect_harness_installations,
    install_into_harnesses,
    uninstall_from_harnesses,
)
from tanukura_bento.manifest import (
    BENTO_PORTS,
    BENTO_VERSION,
    BentoAppManifest,
    BentoEvent,
    BentoPeerStatus,
)
from tanukura_bento.mcp_server import BentoMCPDispatcher, run_stdio_mcp_server
from tanukura_bento.node_doctor import (
    LeakedDaemonFinding,
    NodeDoctorReport,
    discover_ssh_hosts,
    inspect_and_heal_node,
    run_cluster_doctor,
)
from tanukura_bento.registry import BentoRegistry
from tanukura_bento.runtime import discover_runtime_python, invoke_tool_via_isolated_worker

__all__ = [
    "ALL_HARNESS_IDS",
    "BENTO_PORTS",
    "BENTO_VERSION",
    "TOKEN_HEADER",
    "BentoAppManifest",
    "BentoClient",
    "BentoEvent",
    "BentoEventBus",
    "BentoMCPDispatcher",
    "BentoPeerStatus",
    "BentoRegistry",
    "LeakedDaemonFinding",
    "NodeDoctorReport",
    "auth_headers",
    "bento_lifespan",
    "create_bento_router",
    "discover_runtime_python",
    "discover_ssh_hosts",
    "get_bento_token",
    "inspect_and_heal_node",
    "inspect_harness_installations",
    "install_into_code_puppy",
    "install_into_harnesses",
    "invoke_tool_via_isolated_worker",
    "register_code_puppy_plugin",
    "require_bento_token",
    "run_cluster_doctor",
    "run_stdio_mcp_server",
    "uninstall_from_harnesses",
    "verify_bento_token",
]

__version__ = BENTO_VERSION
