import { z } from "zod";

export interface BentoEvent {
  id?: string;
  topic: string;
  source_app: string;
  timestamp?: string;
  payload?: Record<string, unknown>;
  correlation_id?: string;
}

export const BentoEventSchema = z.object({
  id: z.string().nullable().optional(),
  topic: z.string(),
  source_app: z.string(),
  timestamp: z.string().nullable().optional(),
  payload: z.record(z.string(), z.unknown()).nullable().optional(),
  correlation_id: z.string().nullable().optional(),
});
