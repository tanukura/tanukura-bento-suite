import { z } from "zod";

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
