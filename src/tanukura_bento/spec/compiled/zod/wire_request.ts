import { z } from "zod";

export interface WireRequest {
  jsonrpc?: string;
  id: string;
  method: string;
  params?: Record<string, unknown>;
  _bento: BentoContextMetadata;
}

export const WireRequestSchema = z.object({
  jsonrpc: z.string().nullable().optional(),
  id: z.string(),
  method: z.string(),
  params: z.record(z.string(), z.unknown()).nullable().optional(),
  _bento: BentoContextMetadataSchema,
});

export interface BentoContextMetadata {
  wire_version?: string;
  tenant_id?: string;
  workspace_id?: string;
  workflow_run_id?: string;
  parent_receipt_id?: string;
  traceparent?: string;
  deadline_epoch_ms?: number;
  idempotency_key?: string;
  taint_level?: string;
  capability_token?: string;
  stream?: boolean;
}

export const BentoContextMetadataSchema = z.object({
  wire_version: z.string().nullable().optional(),
  tenant_id: z.string().nullable().optional(),
  workspace_id: z.string().nullable().optional(),
  workflow_run_id: z.string().nullable().optional(),
  parent_receipt_id: z.string().nullable().optional(),
  traceparent: z.string().nullable().optional(),
  deadline_epoch_ms: z.number().int().nullable().optional(),
  idempotency_key: z.string().nullable().optional(),
  taint_level: z.string().nullable().optional(),
  capability_token: z.string().nullable().optional(),
  stream: z.boolean().nullable().optional(),
});
