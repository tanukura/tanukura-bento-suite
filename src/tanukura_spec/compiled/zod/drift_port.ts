import { z } from "zod";

export interface DriftPort {
  operation: string;
  request: DriftScanUpstreamRequest | DriftTriageSurfaceRequest | DriftStageParitySyncRequest | DriftScanScienceFeedRequest;
  response?: DriftScanUpstreamResponse | DriftTriageSurfaceResponse | DriftStageParitySyncResponse | DriftScanScienceFeedResponse;
  contract_id?: string;
  timeout_ms?: number;
  idempotent?: boolean;
  receipt_type?: string;
}

export const DriftPortSchema = z.object({
  operation: z.string(),
  request: z.union([DriftScanUpstreamRequestSchema, DriftTriageSurfaceRequestSchema, DriftStageParitySyncRequestSchema, DriftScanScienceFeedRequestSchema]),
  response: z.union([DriftScanUpstreamResponseSchema, DriftTriageSurfaceResponseSchema, DriftStageParitySyncResponseSchema, DriftScanScienceFeedResponseSchema]).nullable().optional(),
  contract_id: z.string().nullable().optional(),
  timeout_ms: z.number().int().nullable().optional(),
  idempotent: z.boolean().nullable().optional(),
  receipt_type: z.string().nullable().optional(),
});

export interface DriftScanScienceFeedRequest {
  feed_url: string;
  max_items?: number;
}

export const DriftScanScienceFeedRequestSchema = z.object({
  feed_url: z.string(),
  max_items: z.number().int().nullable().optional(),
});

export interface DriftScanScienceFeedResponse {
  new_papers?: Record<string, unknown>[];
  scanned_count: number;
}

export const DriftScanScienceFeedResponseSchema = z.object({
  new_papers: z.array(z.record(z.string(), z.unknown())).nullable().optional(),
  scanned_count: z.number().int(),
});

export interface DriftScanUpstreamRequest {
  stream_id: string;
  upstream_repo: string;
  base_sha: string;
  head_sha: string;
  watched_paths?: string[];
}

export const DriftScanUpstreamRequestSchema = z.object({
  stream_id: z.string(),
  upstream_repo: z.string(),
  base_sha: z.string(),
  head_sha: z.string(),
  watched_paths: z.array(z.string()).nullable().optional(),
});

export interface DriftScanUpstreamResponse {
  drift_severity: string;
  breaking_symbols?: string[];
  worktree_branch?: string;
  eval_gate_required?: boolean;
}

export const DriftScanUpstreamResponseSchema = z.object({
  drift_severity: z.string(),
  breaking_symbols: z.array(z.string()).nullable().optional(),
  worktree_branch: z.string().nullable().optional(),
  eval_gate_required: z.boolean().nullable().optional(),
});

export interface DriftStageParitySyncRequest {
  stream_id: string;
  head_sha: string;
  target_branch: string;
}

export const DriftStageParitySyncRequestSchema = z.object({
  stream_id: z.string(),
  head_sha: z.string(),
  target_branch: z.string(),
});

export interface DriftStageParitySyncResponse {
  worktree_branch: string;
  tests_passed: boolean;
  parity_sha256: string;
}

export const DriftStageParitySyncResponseSchema = z.object({
  worktree_branch: z.string(),
  tests_passed: z.boolean(),
  parity_sha256: z.string(),
});

export interface DriftTriageSurfaceRequest {
  stream_id: string;
  changed_symbols: string[];
}

export const DriftTriageSurfaceRequestSchema = z.object({
  stream_id: z.string(),
  changed_symbols: z.array(z.string()),
});

export interface DriftTriageSurfaceResponse {
  drift_severity: string;
  affected_cartridges?: string[];
  recommended_action: string;
}

export const DriftTriageSurfaceResponseSchema = z.object({
  drift_severity: z.string(),
  affected_cartridges: z.array(z.string()).nullable().optional(),
  recommended_action: z.string(),
});
