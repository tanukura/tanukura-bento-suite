import { z } from "zod";

export interface ReceiptPort {
  operation: string;
  request: ReceiptAppendRequest | ReceiptVerifyChainRequest | ReceiptExportEvidenceRequest | ReceiptAnchorBatchRequest;
  response?: ReceiptAppendResponse | ReceiptVerifyChainResponse | ReceiptExportEvidenceResponse | ReceiptAnchorBatchResponse;
  contract_id?: string;
  timeout_ms?: number;
  idempotent?: boolean;
  receipt_type?: string;
}

export const ReceiptPortSchema = z.object({
  operation: z.string(),
  request: z.union([ReceiptAppendRequestSchema, ReceiptVerifyChainRequestSchema, ReceiptExportEvidenceRequestSchema, ReceiptAnchorBatchRequestSchema]),
  response: z.union([ReceiptAppendResponseSchema, ReceiptVerifyChainResponseSchema, ReceiptExportEvidenceResponseSchema, ReceiptAnchorBatchResponseSchema]).nullable().optional(),
  contract_id: z.string().nullable().optional(),
  timeout_ms: z.number().int().nullable().optional(),
  idempotent: z.boolean().nullable().optional(),
  receipt_type: z.string().nullable().optional(),
});

export interface ReceiptAnchorBatchRequest {
  batch_id: string;
  merkle_root: string;
  last_seq: number;
}

export const ReceiptAnchorBatchRequestSchema = z.object({
  batch_id: z.string(),
  merkle_root: z.string(),
  last_seq: z.number().int(),
});

export interface ReceiptAnchorBatchResponse {
  anchored: boolean;
  anchor_id: string;
  witness_uri: string;
}

export const ReceiptAnchorBatchResponseSchema = z.object({
  anchored: z.boolean(),
  anchor_id: z.string(),
  witness_uri: z.string(),
});

export interface ReceiptAppendRequest {
  actor: Record<string, unknown>;
  inputs: Record<string, unknown>;
  artifacts?: Record<string, unknown>;
  governance?: Record<string, unknown>;
  telemetry?: Record<string, unknown>;
  worker_claim_jws: string;
}

export const ReceiptAppendRequestSchema = z.object({
  actor: z.record(z.string(), z.unknown()),
  inputs: z.record(z.string(), z.unknown()),
  artifacts: z.record(z.string(), z.unknown()).nullable().optional(),
  governance: z.record(z.string(), z.unknown()).nullable().optional(),
  telemetry: z.record(z.string(), z.unknown()).nullable().optional(),
  worker_claim_jws: z.string(),
});

export interface ReceiptAppendResponse {
  receipt_id: string;
  seq: number;
  prev_receipt_sha256: string;
  batch_merkle_root: string;
  merkle_inclusion_proof?: string[];
  host_jws: string;
}

export const ReceiptAppendResponseSchema = z.object({
  receipt_id: z.string(),
  seq: z.number().int(),
  prev_receipt_sha256: z.string(),
  batch_merkle_root: z.string(),
  merkle_inclusion_proof: z.array(z.string()).nullable().optional(),
  host_jws: z.string(),
});

export interface ReceiptExportEvidenceRequest {
  workflow_run_id: string;
  format?: string;
}

export const ReceiptExportEvidenceRequestSchema = z.object({
  workflow_run_id: z.string(),
  format: z.string().nullable().optional(),
});

export interface ReceiptExportEvidenceResponse {
  receipt_count: number;
  bundle_sha256: string;
  statements?: Record<string, unknown>[];
}

export const ReceiptExportEvidenceResponseSchema = z.object({
  receipt_count: z.number().int(),
  bundle_sha256: z.string(),
  statements: z.array(z.record(z.string(), z.unknown())).nullable().optional(),
});

export interface ReceiptVerifyChainRequest {
  ledger_path: string;
  trust_root_path?: string;
  from_seq?: number;
}

export const ReceiptVerifyChainRequestSchema = z.object({
  ledger_path: z.string(),
  trust_root_path: z.string().nullable().optional(),
  from_seq: z.number().int().nullable().optional(),
});

export interface ReceiptVerifyChainResponse {
  valid: boolean;
  verified_count: number;
  first_seq: number;
  last_seq: number;
  errors?: string[];
}

export const ReceiptVerifyChainResponseSchema = z.object({
  valid: z.boolean(),
  verified_count: z.number().int(),
  first_seq: z.number().int(),
  last_seq: z.number().int(),
  errors: z.array(z.string()).nullable().optional(),
});
