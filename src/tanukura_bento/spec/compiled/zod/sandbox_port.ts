import { z } from "zod";

export interface SandboxPort {
  operation: string;
  request: SandboxVerifyPatchRequest | SandboxRunTestsRequest | SandboxExecIsolatedRequest | SandboxReclaimVmMemoryRequest;
  response?: SandboxVerifyPatchResponse | SandboxRunTestsResponse | SandboxExecIsolatedResponse | SandboxReclaimVmMemoryResponse;
  contract_id?: string;
  timeout_ms?: number;
  idempotent?: boolean;
  receipt_type?: string;
}

export const SandboxPortSchema = z.object({
  operation: z.string(),
  request: z.union([SandboxVerifyPatchRequestSchema, SandboxRunTestsRequestSchema, SandboxExecIsolatedRequestSchema, SandboxReclaimVmMemoryRequestSchema]),
  response: z.union([SandboxVerifyPatchResponseSchema, SandboxRunTestsResponseSchema, SandboxExecIsolatedResponseSchema, SandboxReclaimVmMemoryResponseSchema]).nullable().optional(),
  contract_id: z.string().nullable().optional(),
  timeout_ms: z.number().int().nullable().optional(),
  idempotent: z.boolean().nullable().optional(),
  receipt_type: z.string().nullable().optional(),
});

export interface SandboxExecIsolatedRequest {
  command: string[];
  sandbox_profile?: string;
  network_egress?: string;
  env_allowlist?: string[];
}

export const SandboxExecIsolatedRequestSchema = z.object({
  command: z.array(z.string()),
  sandbox_profile: z.string().nullable().optional(),
  network_egress: z.string().nullable().optional(),
  env_allowlist: z.array(z.string()).nullable().optional(),
});

export interface SandboxExecIsolatedResponse {
  exit_code: number;
  stdout_sha256: string;
  stderr_sha256: string;
  duration_ms: number;
}

export const SandboxExecIsolatedResponseSchema = z.object({
  exit_code: z.number().int(),
  stdout_sha256: z.string(),
  stderr_sha256: z.string(),
  duration_ms: z.number().int(),
});

export interface SandboxReclaimVmMemoryRequest {
  reason?: string;
  target_mb?: number;
}

export const SandboxReclaimVmMemoryRequestSchema = z.object({
  reason: z.string().nullable().optional(),
  target_mb: z.number().int().nullable().optional(),
});

export interface SandboxReclaimVmMemoryResponse {
  reclaimed_ram_mb: number;
  stopped_vms?: string[];
}

export const SandboxReclaimVmMemoryResponseSchema = z.object({
  reclaimed_ram_mb: z.number().int(),
  stopped_vms: z.array(z.string()).nullable().optional(),
});

export interface SandboxRunTestsRequest {
  workspace_path: string;
  test_command: string[];
  sandbox_profile?: string;
  timeout_ms?: number;
}

export const SandboxRunTestsRequestSchema = z.object({
  workspace_path: z.string(),
  test_command: z.array(z.string()),
  sandbox_profile: z.string().nullable().optional(),
  timeout_ms: z.number().int().nullable().optional(),
});

export interface SandboxRunTestsResponse {
  exit_code: number;
  passed: number;
  failed: number;
  stdout_sha256: string;
  duration_ms: number;
}

export const SandboxRunTestsResponseSchema = z.object({
  exit_code: z.number().int(),
  passed: z.number().int(),
  failed: z.number().int(),
  stdout_sha256: z.string(),
  duration_ms: z.number().int(),
});

export interface SandboxVerifyPatchRequest {
  sandbox_profile: string;
  workspace_sha256: string;
  command: string[];
  network_egress?: string;
  env_allowlist?: string[];
}

export const SandboxVerifyPatchRequestSchema = z.object({
  sandbox_profile: z.string(),
  workspace_sha256: z.string(),
  command: z.array(z.string()),
  network_egress: z.string().nullable().optional(),
  env_allowlist: z.array(z.string()).nullable().optional(),
});

export interface SandboxVerifyPatchResponse {
  exit_code: number;
  stdout_sha256: string;
  stderr_sha256: string;
  duration_ms: number;
  reclaimed_ram_mb?: number;
}

export const SandboxVerifyPatchResponseSchema = z.object({
  exit_code: z.number().int(),
  stdout_sha256: z.string(),
  stderr_sha256: z.string(),
  duration_ms: z.number().int(),
  reclaimed_ram_mb: z.number().int().nullable().optional(),
});
