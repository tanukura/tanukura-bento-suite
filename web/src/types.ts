export type SignalCategory =
  | 'protocol_standard'
  | 'model_runtime'
  | 'dev_friction'
  | 'regulatory_pricing'
  | 'hardware_edge'

export type SignalStatus = 'new' | 'watching' | 'spike_ready' | 'promoted' | 'dismissed'
export type IdeaStage = 'spark' | 'compiled_v3' | 'spike_48h' | 'active_box' | 'retired'
export type KnowledgeKind = 'adr' | 'postmortem' | 'anti_pattern' | 'blueprint'
export type RiskCategory = 'contract_drift' | 'version_sprawl' | 'ux_inconsistency' | 'blast_radius'

export interface SignalItem {
  id: string
  title: string
  category: SignalCategory
  source_url: string
  summary: string
  domain_leverage: number
  market_blindspot: number
  combined_score: number
  target_port: string
  status: SignalStatus
  promoted_idea_id: string
  updated_at: string
}

export interface IdeaItem {
  id: string
  title: string
  raw_pitch: string
  stage: IdeaStage
  tier: string
  source_signal_id: string
  irreducible_core: string
  platform_leverage: string[]
  premortem_guardrails: string[]
  golden_eval_criteria: string[]
  target_manifest_yaml: string
  compiled_prompt: string
  sunset_date: string
  updated_at: string
}

export interface KnowledgeRecord {
  id: string
  code: string
  kind: KnowledgeKind
  title: string
  context: string
  decision_or_lesson: string
  guardrail: string
  applies_to: string[]
  updated_at: string
}

export interface RiskItem {
  id: string
  title: string
  affected_products: string[]
  shared_contract: string
  category: RiskCategory
  blast_radius: 'critical' | 'high' | 'medium' | 'low'
  mitigation: string
  fallback_adapter: string
  owner: string
  review_cadence: string
  status: 'open' | 'mitigated' | 'retired'
  updated_at: string
}

export interface ProductTrack {
  app_id: string
  name: string
  repo: string
  visibility: string
  tier: string
  port: number
  status: string
  refactor_phase: number
  golden_eval_ready: boolean
  bento_sdk_wired: boolean
  sunset_date: string
  notes: string
}

export interface BentoEvent {
  id: string
  topic: string
  source_app: string
  timestamp: string
  payload: Record<string, unknown>
}

export interface BentoPeerStatus {
  manifest: {
    app_id: string
    name: string
    version: string
    tier: string
    base_url: string
    port: number
    provides: string[]
    event_topics: string[]
  }
  online: boolean
  latency_ms: number
  error: string
}

export interface HubOverview {
  manifest: Record<string, unknown>
  ports: Record<string, number>
  peers: BentoPeerStatus[]
  products: ProductTrack[]
  signals: SignalItem[]
  ideas: IdeaItem[]
  knowledge: KnowledgeRecord[]
  risks: RiskItem[]
  events: BentoEvent[]
  last_event_seq: number
  counts: Record<string, number>
}

export interface OAuthScopeOption {
  scope: string
  label: string
  access: 'identity' | 'read' | 'write' | 'admin'
  description: string
}

export interface OAuthProviderProfile {
  provider: string
  client_id: string
  scopes: string[]
  flow: 'auto' | 'device' | 'pkce'
  authorization_url: string
  token_url: string
  device_authorization_url: string
  customized: boolean
}

export interface OAuthProviderSpec {
  id: string
  name: string
  category: string
  default_flow: 'device' | 'pkce'
  device_authorization_url: string
  authorization_url: string
  token_url: string
  default_scopes: string[]
  available_scopes: OAuthScopeOption[]
  docs_url: string
  notes: string
  profile: OAuthProviderProfile
}

export interface OAuthCategory {
  id: string
  label: string
  description: string
}

export interface NonOAuthPlatform {
  id: string
  name: string
  category: string
  auth_kind: string
  guidance: string
}

export interface OAuthConnectionStatus {
  provider: string
  key_name: string
  present: boolean
  flow: string
  scopes: string[]
  client_id: string
  has_refresh_token: boolean
  obtained_at: string
  expires_at: string
  expired: boolean
  storage_backend: string
}

export interface OAuthProvidersResponse {
  ok: boolean
  categories: OAuthCategory[]
  providers: OAuthProviderSpec[]
  non_oauth_platforms: NonOAuthPlatform[]
}

export interface OAuthStatusResponse {
  ok: boolean
  service: string
  count: number
  connections: OAuthConnectionStatus[]
}
