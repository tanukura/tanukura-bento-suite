import { z } from "zod";

export interface VaultPort {
  operation: string;
  request: VaultVerifyWeightRequest | VaultMapZeroCopyRequest | VaultResolveArtifactRequest | VaultListModelsRequest;
  response?: VaultVerifyWeightResponse | VaultMapZeroCopyResponse | VaultResolveArtifactResponse | VaultListModelsResponse;
  contract_id?: string;
  timeout_ms?: number;
  idempotent?: boolean;
  receipt_type?: string;
}

export const VaultPortSchema = z.object({
  operation: z.string(),
  request: z.union([VaultVerifyWeightRequestSchema, VaultMapZeroCopyRequestSchema, VaultResolveArtifactRequestSchema, VaultListModelsRequestSchema]),
  response: z.union([VaultVerifyWeightResponseSchema, VaultMapZeroCopyResponseSchema, VaultResolveArtifactResponseSchema, VaultListModelsResponseSchema]).nullable().optional(),
  contract_id: z.string().nullable().optional(),
  timeout_ms: z.number().int().nullable().optional(),
  idempotent: z.boolean().nullable().optional(),
  receipt_type: z.string().nullable().optional(),
});

export interface VaultListModelsRequest {
  filter_prefix?: string;
}

export const VaultListModelsRequestSchema = z.object({
  filter_prefix: z.string().nullable().optional(),
});

export interface VaultListModelsResponse {
  models?: Record<string, unknown>[];
}

export const VaultListModelsResponseSchema = z.object({
  models: z.array(z.record(z.string(), z.unknown())).nullable().optional(),
});

export interface VaultMapZeroCopyRequest {
  artifact_uri: string;
  target_dir: string;
  link_mode?: string;
}

export const VaultMapZeroCopyRequestSchema = z.object({
  artifact_uri: z.string(),
  target_dir: z.string(),
  link_mode: z.string().nullable().optional(),
});

export interface VaultMapZeroCopyResponse {
  mount_path: string;
  link_type: string;
  bytes_saved?: number;
}

export const VaultMapZeroCopyResponseSchema = z.object({
  mount_path: z.string(),
  link_type: z.string(),
  bytes_saved: z.number().int().nullable().optional(),
});

export interface VaultResolveArtifactRequest {
  model_id: string;
  quantization?: string;
}

export const VaultResolveArtifactRequestSchema = z.object({
  model_id: z.string(),
  quantization: z.string().nullable().optional(),
});

export interface VaultResolveArtifactResponse {
  artifact_uri: string;
  sha256: string;
  format: string;
  size_bytes: number;
}

export const VaultResolveArtifactResponseSchema = z.object({
  artifact_uri: z.string(),
  sha256: z.string(),
  format: z.string(),
  size_bytes: z.number().int(),
});

export interface VaultVerifyWeightRequest {
  artifact_uri: string;
  expected_sha256: string;
  target_runtime: string;
}

export const VaultVerifyWeightRequestSchema = z.object({
  artifact_uri: z.string(),
  expected_sha256: z.string(),
  target_runtime: z.string(),
});

export interface VaultVerifyWeightResponse {
  vault_id: string;
  verified_sha256: string;
  format: string;
  mount_path: string;
  link_type: string;
}

export const VaultVerifyWeightResponseSchema = z.object({
  vault_id: z.string(),
  verified_sha256: z.string(),
  format: z.string(),
  mount_path: z.string(),
  link_type: z.string(),
});
