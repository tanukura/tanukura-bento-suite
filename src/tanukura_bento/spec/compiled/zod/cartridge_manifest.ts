import { z } from "zod";

export interface CartridgeManifest {
  apiVersion?: string;
  kind?: string;
  metadata: CartridgeMetadata;
  runtime?: CartridgeRuntime;
  capabilities?: CartridgeCapabilities;
  events?: CartridgeEvents;
  permissions?: CartridgePermissions;
  resilience?: CartridgeResilience;
  supply_chain?: CartridgeSupplyChain;
  lifecycle?: CartridgeLifecycle;
  ui?: CartridgeUi;
}

export const CartridgeManifestSchema = z.object({
  apiVersion: z.string().nullable().optional(),
  kind: z.string().nullable().optional(),
  metadata: CartridgeMetadataSchema,
  runtime: CartridgeRuntimeSchema.nullable().optional(),
  capabilities: CartridgeCapabilitiesSchema.nullable().optional(),
  events: CartridgeEventsSchema.nullable().optional(),
  permissions: CartridgePermissionsSchema.nullable().optional(),
  resilience: CartridgeResilienceSchema.nullable().optional(),
  supply_chain: CartridgeSupplyChainSchema.nullable().optional(),
  lifecycle: CartridgeLifecycleSchema.nullable().optional(),
  ui: CartridgeUiSchema.nullable().optional(),
});

export interface CapabilityProvision {
  contract: string;
  operations?: string[];
}

export const CapabilityProvisionSchema = z.object({
  contract: z.string(),
  operations: z.array(z.string()).nullable().optional(),
});

export interface CapabilityRequirement {
  contract: string;
  optional?: boolean;
}

export const CapabilityRequirementSchema = z.object({
  contract: z.string(),
  optional: z.boolean().nullable().optional(),
});

export interface CartridgeCapabilities {
  provides?: CapabilityProvision[];
  requires?: CapabilityRequirement[];
}

export const CartridgeCapabilitiesSchema = z.object({
  provides: z.array(CapabilityProvisionSchema).nullable().optional(),
  requires: z.array(CapabilityRequirementSchema).nullable().optional(),
});

export interface CartridgeEvents {
  publishes?: string[];
  subscribes?: string[];
}

export const CartridgeEventsSchema = z.object({
  publishes: z.array(z.string()).nullable().optional(),
  subscribes: z.array(z.string()).nullable().optional(),
});

export interface CartridgeLifecycle {
  status?: string;
  sunset_date?: string;
  eval_suite?: string;
}

export const CartridgeLifecycleSchema = z.object({
  status: z.string().nullable().optional(),
  sunset_date: z.string().nullable().optional(),
  eval_suite: z.string().nullable().optional(),
});

export interface CartridgeMetadata {
  id: string;
  name?: string;
  version?: string;
  tier?: string;
  owner?: string;
  license?: string;
}

export const CartridgeMetadataSchema = z.object({
  id: z.string(),
  name: z.string().nullable().optional(),
  version: z.string().nullable().optional(),
  tier: z.string().nullable().optional(),
  owner: z.string().nullable().optional(),
  license: z.string().nullable().optional(),
});

export interface CartridgePermissions {
  network_egress?: NetworkEgressPolicy;
  filesystem?: FilesystemPolicy;
  secrets?: SecretScope[];
  pii_access?: boolean;
  taint_policy?: TaintPolicy;
  require_human_approval_for?: string[];
}

export const CartridgePermissionsSchema = z.object({
  network_egress: NetworkEgressPolicySchema.nullable().optional(),
  filesystem: FilesystemPolicySchema.nullable().optional(),
  secrets: z.array(SecretScopeSchema).nullable().optional(),
  pii_access: z.boolean().nullable().optional(),
  taint_policy: TaintPolicySchema.nullable().optional(),
  require_human_approval_for: z.array(z.string()).nullable().optional(),
});

export interface CartridgeResilience {
  fallback_adapter?: string;
  circuit_breaker?: CircuitBreakerConfig;
}

export const CartridgeResilienceSchema = z.object({
  fallback_adapter: z.string().nullable().optional(),
  circuit_breaker: CircuitBreakerConfigSchema.nullable().optional(),
});

export interface CartridgeResources {
  max_memory_mb?: number;
  max_gpu_vram_mb?: number;
  startup_timeout_ms?: number;
  idle_ttl_seconds?: number;
  max_concurrent_requests?: number;
  max_queue_depth?: number;
}

export const CartridgeResourcesSchema = z.object({
  max_memory_mb: z.number().int().nullable().optional(),
  max_gpu_vram_mb: z.number().int().nullable().optional(),
  startup_timeout_ms: z.number().int().nullable().optional(),
  idle_ttl_seconds: z.number().int().nullable().optional(),
  max_concurrent_requests: z.number().int().nullable().optional(),
  max_queue_depth: z.number().int().nullable().optional(),
});

export interface CartridgeRuntime {
  transport?: string;
  entrypoint?: string[];
  isolation?: string;
  resources?: CartridgeResources;
}

export const CartridgeRuntimeSchema = z.object({
  transport: z.string().nullable().optional(),
  entrypoint: z.array(z.string()).nullable().optional(),
  isolation: z.string().nullable().optional(),
  resources: CartridgeResourcesSchema.nullable().optional(),
});

export interface CartridgeSupplyChain {
  sbom_path?: string;
  signature_path?: string;
}

export const CartridgeSupplyChainSchema = z.object({
  sbom_path: z.string().nullable().optional(),
  signature_path: z.string().nullable().optional(),
});

export interface CartridgeUi {
  mount_path?: string;
  nav_label?: string;
  slots?: string[];
}

export const CartridgeUiSchema = z.object({
  mount_path: z.string().nullable().optional(),
  nav_label: z.string().nullable().optional(),
  slots: z.array(z.string()).nullable().optional(),
});

export interface CircuitBreakerConfig {
  max_errors_per_minute?: number;
  max_cost_usd_per_hour?: number;
  cooldown_seconds?: number;
}

export const CircuitBreakerConfigSchema = z.object({
  max_errors_per_minute: z.number().int().nullable().optional(),
  max_cost_usd_per_hour: z.number().nullable().optional(),
  cooldown_seconds: z.number().int().nullable().optional(),
});

export interface FilesystemPolicy {
  read?: string[];
  write?: string[];
}

export const FilesystemPolicySchema = z.object({
  read: z.array(z.string()).nullable().optional(),
  write: z.array(z.string()).nullable().optional(),
});

export interface NetworkEgressPolicy {
  mode?: string;
  domains?: string[];
}

export const NetworkEgressPolicySchema = z.object({
  mode: z.string().nullable().optional(),
  domains: z.array(z.string()).nullable().optional(),
});

export interface SecretScope {
  scope: string;
}

export const SecretScopeSchema = z.object({
  scope: z.string(),
});

export interface TaintPolicy {
  allow_egress_when_tainted?: boolean;
}

export const TaintPolicySchema = z.object({
  allow_egress_when_tainted: z.boolean().nullable().optional(),
});
