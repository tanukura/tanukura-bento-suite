import { z } from "zod";

export interface BentoRpcError {
  code: number;
  message: string;
  data?: WireErrorData;
}

export const BentoRpcErrorSchema = z.object({
  code: z.number().int(),
  message: z.string(),
  data: WireErrorDataSchema.nullable().optional(),
});

export interface WireErrorData {
  error_code: string;
  retryable: boolean;
  retry_after_ms?: number;
  http_status?: number;
  policy_decision?: Record<string, unknown>;
}

export const WireErrorDataSchema = z.object({
  error_code: z.string(),
  retryable: z.boolean(),
  retry_after_ms: z.number().int().nullable().optional(),
  http_status: z.number().int().nullable().optional(),
  policy_decision: z.record(z.string(), z.unknown()).nullable().optional(),
});
