import { z } from "zod";

export interface PolicyPort {
  operation: string;
  request: PolicyEvaluateRequest | PolicyBrokerSecretRequest | PolicyRequestApprovalRequest | PolicyCheckQuotaRequest;
  response?: PolicyDecision | PolicyBrokerSecretResponse | PolicyRequestApprovalResponse | PolicyCheckQuotaResponse;
  contract_id?: string;
  timeout_ms?: number;
  idempotent?: boolean;
  receipt_type?: string;
}

export const PolicyPortSchema = z.object({
  operation: z.string(),
  request: z.union([PolicyEvaluateRequestSchema, PolicyBrokerSecretRequestSchema, PolicyRequestApprovalRequestSchema, PolicyCheckQuotaRequestSchema]),
  response: z.union([PolicyDecisionSchema, PolicyBrokerSecretResponseSchema, PolicyRequestApprovalResponseSchema, PolicyCheckQuotaResponseSchema]).nullable().optional(),
  contract_id: z.string().nullable().optional(),
  timeout_ms: z.number().int().nullable().optional(),
  idempotent: z.boolean().nullable().optional(),
  receipt_type: z.string().nullable().optional(),
});

export interface PolicyBrokerSecretRequest {
  cartridge_id: string;
  scope: string;
  purpose?: string;
}

export const PolicyBrokerSecretRequestSchema = z.object({
  cartridge_id: z.string(),
  scope: z.string(),
  purpose: z.string().nullable().optional(),
});

export interface PolicyBrokerSecretResponse {
  granted: boolean;
  secret_ref: string;
  expires_epoch_ms: number;
}

export const PolicyBrokerSecretResponseSchema = z.object({
  granted: z.boolean(),
  secret_ref: z.string(),
  expires_epoch_ms: z.number().int(),
});

export interface PolicyCheckQuotaRequest {
  cartridge_id: string;
  cost_estimate_usd?: number;
  gpu_vram_mb?: number;
}

export const PolicyCheckQuotaRequestSchema = z.object({
  cartridge_id: z.string(),
  cost_estimate_usd: z.number().nullable().optional(),
  gpu_vram_mb: z.number().int().nullable().optional(),
});

export interface PolicyCheckQuotaResponse {
  within_quota: boolean;
  remaining_usd_per_hour: number;
  remaining_vram_mb: number;
}

export const PolicyCheckQuotaResponseSchema = z.object({
  within_quota: z.boolean(),
  remaining_usd_per_hour: z.number(),
  remaining_vram_mb: z.number().int(),
});

export interface PolicyDecision {
  decision: string;
  policy_bundle_id?: string;
  policy_bundle_sha256?: string;
  reason_code?: string;
  reason?: string;
  rule_id?: string;
  violated_rule_id?: string;
  approval_token_id?: string;
}

export const PolicyDecisionSchema = z.object({
  decision: z.string(),
  policy_bundle_id: z.string().nullable().optional(),
  policy_bundle_sha256: z.string().nullable().optional(),
  reason_code: z.string().nullable().optional(),
  reason: z.string().nullable().optional(),
  rule_id: z.string().nullable().optional(),
  violated_rule_id: z.string().nullable().optional(),
  approval_token_id: z.string().nullable().optional(),
});

export interface PolicyEvaluateRequest {
  cartridge_id: string;
  operation: string;
  target_resource: string;
  taint_level?: string;
  cost_estimate_usd?: number;
}

export const PolicyEvaluateRequestSchema = z.object({
  cartridge_id: z.string(),
  operation: z.string(),
  target_resource: z.string(),
  taint_level: z.string().nullable().optional(),
  cost_estimate_usd: z.number().nullable().optional(),
});

export interface PolicyRequestApprovalRequest {
  cartridge_id: string;
  operation: string;
  params_sha256: string;
  reason?: string;
}

export const PolicyRequestApprovalRequestSchema = z.object({
  cartridge_id: z.string(),
  operation: z.string(),
  params_sha256: z.string(),
  reason: z.string().nullable().optional(),
});

export interface PolicyRequestApprovalResponse {
  approval_request_id: string;
  status: string;
}

export const PolicyRequestApprovalResponseSchema = z.object({
  approval_request_id: z.string(),
  status: z.string(),
});
