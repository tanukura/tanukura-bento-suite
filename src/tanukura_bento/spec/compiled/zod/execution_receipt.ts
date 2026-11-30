import { z } from "zod";

export interface ExecutionReceipt {
  _type?: string;
  subject?: InTotoSubject[];
  predicateType?: string;
  predicate?: ExecutionReceiptPredicate;
  signatures?: ReceiptSignatures;
  receipt_id?: string;
  seq?: number;
  cartridge_id?: string;
  capability?: string;
  input_sha256?: string;
  output_sha256?: string;
  prev_receipt_sha256?: string;
  batch_merkle_root?: string;
  merkle_inclusion_proof?: string[];
  host_attestation?: string;
  timestamp?: string;
  hlc?: HlcStamp;
  taint_level?: string;
  policy_decision?: string;
}

export const ExecutionReceiptSchema = z.object({
  _type: z.string().nullable().optional(),
  subject: z.array(InTotoSubjectSchema).nullable().optional(),
  predicateType: z.string().nullable().optional(),
  predicate: ExecutionReceiptPredicateSchema.nullable().optional(),
  signatures: ReceiptSignaturesSchema.nullable().optional(),
  receipt_id: z.string().nullable().optional(),
  seq: z.number().int().nullable().optional(),
  cartridge_id: z.string().nullable().optional(),
  capability: z.string().nullable().optional(),
  input_sha256: z.string().nullable().optional(),
  output_sha256: z.string().nullable().optional(),
  prev_receipt_sha256: z.string().nullable().optional(),
  batch_merkle_root: z.string().nullable().optional(),
  merkle_inclusion_proof: z.array(z.string()).nullable().optional(),
  host_attestation: z.string().nullable().optional(),
  timestamp: z.string().nullable().optional(),
  hlc: HlcStampSchema.nullable().optional(),
  taint_level: z.string().nullable().optional(),
  policy_decision: z.string().nullable().optional(),
});

export interface ExecutionReceiptPredicate {
  receipt_id?: string;
  ledger_instance_uuid?: string;
  tenant_id?: string;
  workspace_id?: string;
  workflow_run_id?: string;
  parent_receipt_id?: string;
  seq?: number;
  prev_receipt_sha256?: string;
  decision?: string;
  timestamp?: string;
  hlc?: HlcStamp;
  cartridge_id?: string;
  capability?: string;
  operation?: string;
  input_sha256?: string;
  output_sha256?: string;
  actor?: ReceiptActor;
  inputs?: ReceiptInputs;
  artifacts?: ReceiptArtifacts;
  governance?: ReceiptGovernance;
  telemetry?: ReceiptTelemetry;
  merkle_batch?: ReceiptMerkleBatch;
}

export const ExecutionReceiptPredicateSchema = z.object({
  receipt_id: z.string().nullable().optional(),
  ledger_instance_uuid: z.string().nullable().optional(),
  tenant_id: z.string().nullable().optional(),
  workspace_id: z.string().nullable().optional(),
  workflow_run_id: z.string().nullable().optional(),
  parent_receipt_id: z.string().nullable().optional(),
  seq: z.number().int().nullable().optional(),
  prev_receipt_sha256: z.string().nullable().optional(),
  decision: z.string().nullable().optional(),
  timestamp: z.string().nullable().optional(),
  hlc: HlcStampSchema.nullable().optional(),
  cartridge_id: z.string().nullable().optional(),
  capability: z.string().nullable().optional(),
  operation: z.string().nullable().optional(),
  input_sha256: z.string().nullable().optional(),
  output_sha256: z.string().nullable().optional(),
  actor: ReceiptActorSchema.nullable().optional(),
  inputs: ReceiptInputsSchema.nullable().optional(),
  artifacts: ReceiptArtifactsSchema.nullable().optional(),
  governance: ReceiptGovernanceSchema.nullable().optional(),
  telemetry: ReceiptTelemetrySchema.nullable().optional(),
  merkle_batch: ReceiptMerkleBatchSchema.nullable().optional(),
});

export interface HlcStamp {
  wall_epoch_ms: number;
  logical?: number;
  boot_epoch?: number;
  clock_skew_ms?: number;
}

export const HlcStampSchema = z.object({
  wall_epoch_ms: z.number().int(),
  logical: z.number().int().nullable().optional(),
  boot_epoch: z.number().int().nullable().optional(),
  clock_skew_ms: z.number().int().nullable().optional(),
});

export interface InTotoSubject {
  name: string;
  digest: Record<string, unknown>;
}

export const InTotoSubjectSchema = z.object({
  name: z.string(),
  digest: z.record(z.string(), z.unknown()),
});

export interface ReceiptActor {
  principal_hash?: string;
  spiffe_id?: string;
  cartridge_id: string;
  cartridge_version?: string;
  cartridge_digest?: string;
}

export const ReceiptActorSchema = z.object({
  principal_hash: z.string().nullable().optional(),
  spiffe_id: z.string().nullable().optional(),
  cartridge_id: z.string(),
  cartridge_version: z.string().nullable().optional(),
  cartridge_digest: z.string().nullable().optional(),
});

export interface ReceiptArtifacts {
  model_id?: string;
  model_sha256?: string;
  sandbox_profile?: string;
  output_sha256?: string;
}

export const ReceiptArtifactsSchema = z.object({
  model_id: z.string().nullable().optional(),
  model_sha256: z.string().nullable().optional(),
  sandbox_profile: z.string().nullable().optional(),
  output_sha256: z.string().nullable().optional(),
});

export interface ReceiptGovernance {
  policy_engine?: string;
  policy_bundle_id?: string;
  policy_bundle_sha256?: string;
  policy_decision?: string;
  human_approval_jws_thumbprint?: string;
  eval_status?: string;
}

export const ReceiptGovernanceSchema = z.object({
  policy_engine: z.string().nullable().optional(),
  policy_bundle_id: z.string().nullable().optional(),
  policy_bundle_sha256: z.string().nullable().optional(),
  policy_decision: z.string().nullable().optional(),
  human_approval_jws_thumbprint: z.string().nullable().optional(),
  eval_status: z.string().nullable().optional(),
});

export interface ReceiptInputs {
  operation: string;
  input_sha256: string;
  taint_level?: string;
  idempotency_key?: string;
}

export const ReceiptInputsSchema = z.object({
  operation: z.string(),
  input_sha256: z.string(),
  taint_level: z.string().nullable().optional(),
  idempotency_key: z.string().nullable().optional(),
});

export interface ReceiptMerkleBatch {
  batch_id: string;
  batch_merkle_root: string;
  merkle_inclusion_proof?: string[];
}

export const ReceiptMerkleBatchSchema = z.object({
  batch_id: z.string(),
  batch_merkle_root: z.string(),
  merkle_inclusion_proof: z.array(z.string()).nullable().optional(),
});

export interface ReceiptSignatures {
  worker_claim?: SignatureEntry;
  host_attestation: SignatureEntry;
}

export const ReceiptSignaturesSchema = z.object({
  worker_claim: SignatureEntrySchema.nullable().optional(),
  host_attestation: SignatureEntrySchema,
});

export interface ReceiptTelemetry {
  duration_ms?: number;
  tokens_in?: number;
  tokens_out?: number;
  estimated_cost_usd?: number;
}

export const ReceiptTelemetrySchema = z.object({
  duration_ms: z.number().int().nullable().optional(),
  tokens_in: z.number().int().nullable().optional(),
  tokens_out: z.number().int().nullable().optional(),
  estimated_cost_usd: z.number().nullable().optional(),
});

export interface SignatureEntry {
  alg?: string;
  kid: string;
  jws: string;
}

export const SignatureEntrySchema = z.object({
  alg: z.string().nullable().optional(),
  kid: z.string(),
  jws: z.string(),
});
