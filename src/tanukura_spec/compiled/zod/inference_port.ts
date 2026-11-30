import { z } from "zod";

export interface InferencePort {
  operation: string;
  request: InferenceCompleteRequest | InferenceCompleteStreamRequest | InferenceEmbedRequest | InferenceAutoYieldCompleteRequest | InferenceSparkMetricsRequest;
  response?: InferenceCompleteResponse | InferenceEmbedResponse | InferenceAutoYieldCompleteResponse | InferenceSparkMetricsResponse;
  contract_id?: string;
  timeout_ms?: number;
  idempotent?: boolean;
  receipt_type?: string;
}

export const InferencePortSchema = z.object({
  operation: z.string(),
  request: z.union([InferenceCompleteRequestSchema, InferenceCompleteStreamRequestSchema, InferenceEmbedRequestSchema, InferenceAutoYieldCompleteRequestSchema, InferenceSparkMetricsRequestSchema]),
  response: z.union([InferenceCompleteResponseSchema, InferenceEmbedResponseSchema, InferenceAutoYieldCompleteResponseSchema, InferenceSparkMetricsResponseSchema]).nullable().optional(),
  contract_id: z.string().nullable().optional(),
  timeout_ms: z.number().int().nullable().optional(),
  idempotent: z.boolean().nullable().optional(),
  receipt_type: z.string().nullable().optional(),
});

export interface InferenceAutoYieldCompleteRequest {
  model_sha256: string;
  messages: Record<string, unknown>[];
  checkpoint_id?: string;
  auto_yield_cutoff_ms?: number;
  max_tokens?: number;
}

export const InferenceAutoYieldCompleteRequestSchema = z.object({
  model_sha256: z.string(),
  messages: z.array(z.record(z.string(), z.unknown())),
  checkpoint_id: z.string().nullable().optional(),
  auto_yield_cutoff_ms: z.number().int().nullable().optional(),
  max_tokens: z.number().int().nullable().optional(),
});

export interface InferenceAutoYieldCompleteResponse {
  output_text: string;
  output_sha256: string;
  yielded: boolean;
  checkpoint_id?: string;
  tokens_in?: number;
  tokens_out?: number;
}

export const InferenceAutoYieldCompleteResponseSchema = z.object({
  output_text: z.string(),
  output_sha256: z.string(),
  yielded: z.boolean(),
  checkpoint_id: z.string().nullable().optional(),
  tokens_in: z.number().int().nullable().optional(),
  tokens_out: z.number().int().nullable().optional(),
});

export interface InferenceCompleteRequest {
  model_sha256: string;
  messages: Record<string, unknown>[];
  temperature?: number;
  seed?: number;
  priority?: string;
  max_tokens?: number;
}

export const InferenceCompleteRequestSchema = z.object({
  model_sha256: z.string(),
  messages: z.array(z.record(z.string(), z.unknown())),
  temperature: z.number().nullable().optional(),
  seed: z.number().int().nullable().optional(),
  priority: z.string().nullable().optional(),
  max_tokens: z.number().int().nullable().optional(),
});

export interface InferenceCompleteResponse {
  output_text: string;
  output_sha256: string;
  tokens_in: number;
  tokens_out: number;
  tok_per_sec: number;
  yielded_count?: number;
}

export const InferenceCompleteResponseSchema = z.object({
  output_text: z.string(),
  output_sha256: z.string(),
  tokens_in: z.number().int(),
  tokens_out: z.number().int(),
  tok_per_sec: z.number(),
  yielded_count: z.number().int().nullable().optional(),
});

export interface InferenceCompleteStreamRequest {
  model_sha256: string;
  messages: Record<string, unknown>[];
  temperature?: number;
  seed?: number;
  priority?: string;
  max_tokens?: number;
  stream?: boolean;
}

export const InferenceCompleteStreamRequestSchema = z.object({
  model_sha256: z.string(),
  messages: z.array(z.record(z.string(), z.unknown())),
  temperature: z.number().nullable().optional(),
  seed: z.number().int().nullable().optional(),
  priority: z.string().nullable().optional(),
  max_tokens: z.number().int().nullable().optional(),
  stream: z.boolean().nullable().optional(),
});

export interface InferenceEmbedRequest {
  model_sha256: string;
  texts: string[];
}

export const InferenceEmbedRequestSchema = z.object({
  model_sha256: z.string(),
  texts: z.array(z.string()),
});

export interface InferenceEmbedResponse {
  embeddings: unknown[][];
  dimensions: number;
}

export const InferenceEmbedResponseSchema = z.object({
  embeddings: z.array(z.array(z.unknown())),
  dimensions: z.number().int(),
});

export interface InferenceSparkMetricsRequest {
  include_history?: boolean;
}

export const InferenceSparkMetricsRequestSchema = z.object({
  include_history: z.boolean().nullable().optional(),
});

export interface InferenceSparkMetricsResponse {
  tok_per_sec: number;
  active_workers: number;
  gpu_memory_used_mb: number;
  cluster_busy?: boolean;
}

export const InferenceSparkMetricsResponseSchema = z.object({
  tok_per_sec: z.number(),
  active_workers: z.number().int(),
  gpu_memory_used_mb: z.number(),
  cluster_busy: z.boolean().nullable().optional(),
});
