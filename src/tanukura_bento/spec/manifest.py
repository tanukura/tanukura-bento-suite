# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Tanukura
"""Thin Apache-2.0 re-export wrapper for `tanukura_spec.manifest`."""

from __future__ import annotations

from tanukura_spec.manifest import (
    BentoEvent,
    CapabilityProvision,
    CapabilityRequirement,
    CartridgeCapabilities,
    CartridgeEvents,
    CartridgeLifecycle,
    CartridgeManifest,
    CartridgeMetadata,
    CartridgePermissions,
    CartridgeResilience,
    CartridgeResources,
    CartridgeRuntime,
    CartridgeSupplyChain,
    CartridgeUI,
    CircuitBreakerConfig,
    FilesystemPolicy,
    NetworkEgressPolicy,
    SecretScope,
    TaintPolicy,
)

__all__ = [
    "BentoEvent",
    "CapabilityProvision",
    "CapabilityRequirement",
    "CartridgeCapabilities",
    "CartridgeEvents",
    "CartridgeLifecycle",
    "CartridgeManifest",
    "CartridgeMetadata",
    "CartridgePermissions",
    "CartridgeResilience",
    "CartridgeResources",
    "CartridgeRuntime",
    "CartridgeSupplyChain",
    "CartridgeUI",
    "CircuitBreakerConfig",
    "FilesystemPolicy",
    "NetworkEgressPolicy",
    "SecretScope",
    "TaintPolicy",
]
