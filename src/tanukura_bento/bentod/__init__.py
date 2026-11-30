"""Compatibility facade package for `bentod` stores, wire IPC, supervisor, gateway, & telemetry."""

from tanukura_bento.bentod.gateway import (
    create_bentod_gateway_app,
    create_gateway_app,
    create_strangler_proxy_router,
)
from tanukura_bento.bentod.policy import (
    CELPolicyPort,
    CelPolicyPort,
    PolicyEngine,
    PolicyPort,
)
from tanukura_bento.bentod.receipts import (
    LedgerReceipt,
    ReceiptLedger,
    reconcile_ledger,
    reinitialize_on_key_loss,
    revoke_key,
    rotate_host_key,
    verify_ledger,
)
from tanukura_bento.bentod.stores import (
    init_host_databases,
    init_host_stores,
    initialize_host_stores,
    open_strict_sqlite,
)
from tanukura_bento.bentod.supervisor import (
    BentodLock,
    BentodSupervisor,
    CartridgeCircuitBreaker,
    CartridgeSupervisor,
    CircuitState,
    PoisonPillTracker,
    WorkerSupervisor,
    get_process_create_time_ns,
    read_active_endpoint,
    run_recovery,
)
from tanukura_bento.bentod.telemetry import (
    TelemetryStore,
    record_spark_telemetry,
    record_telemetry_sample,
)
from tanukura_bento.bentod.wire import (
    WireFramer,
    WireProtocolError,
    WireRouter,
    encode_wire_frame,
    parse_wire_frames,
    validate_initialize_result,
)

__all__ = [
    "BentodLock",
    "BentodSupervisor",
    "CELPolicyPort",
    "CartridgeCircuitBreaker",
    "CartridgeSupervisor",
    "CelPolicyPort",
    "CircuitState",
    "LedgerReceipt",
    "PoisonPillTracker",
    "PolicyEngine",
    "PolicyPort",
    "ReceiptLedger",
    "TelemetryStore",
    "WireFramer",
    "WireProtocolError",
    "WireRouter",
    "WorkerSupervisor",
    "create_bentod_gateway_app",
    "create_gateway_app",
    "create_strangler_proxy_router",
    "encode_wire_frame",
    "get_process_create_time_ns",
    "init_host_databases",
    "init_host_stores",
    "initialize_host_stores",
    "open_strict_sqlite",
    "parse_wire_frames",
    "read_active_endpoint",
    "reconcile_ledger",
    "record_spark_telemetry",
    "record_telemetry_sample",
    "reinitialize_on_key_loss",
    "revoke_key",
    "rotate_host_key",
    "run_recovery",
    "validate_initialize_result",
    "verify_ledger",
]
