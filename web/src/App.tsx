import { useCallback, useEffect, useState } from 'react'
import {
  Activity,
  ArrowUpRight,
  BookOpen,
  Check,
  Copy,
  KeyRound,
  Layers,
  Lightbulb,
  Plus,
  Radar,
  Radio,
  RefreshCw,
  Send,
  ShieldAlert,
  Sparkles,
  Trash2,
} from 'lucide-react'
import { ModalOverlay, Pill } from './components/Shared'
import { OAuthTab } from './components/OAuthTab'
import type {
  HubOverview,
  IdeaItem,
  KnowledgeKind,
  KnowledgeRecord,
  ProductTrack,
  RiskCategory,
  RiskItem,
  SignalCategory,
  SignalItem,
} from './types'

type NavTab = 'overview' | 'oauth' | 'signals' | 'ideas' | 'knowledge' | 'governance' | 'sdk'

const REFACTOR_PHASES = [
  '1. Audit & Cartography',
  '2. Golden Eval Baseline',
  '3. Contract Extraction',
  '4. First 3 Cartridges',
  '5. Data Decoupling',
  '6. Continuous Alignment',
]

async function apiJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    ...init,
  })
  if (!res.ok) throw new Error(await res.text())
  return res.json() as Promise<T>
}

export default function App() {
  const [tab, setTab] = useState<NavTab>('overview')
  const [ov, setOv] = useState<HubOverview | null>(null)
  const [toast, setToast] = useState('')
  const [copiedId, setCopiedId] = useState('')

  // Modal states
  const [sigModal, setSigModal] = useState<Partial<SignalItem> | null>(null)
  const [sigInit, setSigInit] = useState('')
  const [ideaModal, setIdeaModal] = useState<Partial<IdeaItem> | null>(null)
  const [ideaInit, setIdeaInit] = useState('')
  const [knowModal, setKnowModal] = useState<Partial<KnowledgeRecord> | null>(null)
  const [knowInit, setKnowInit] = useState('')
  const [riskModal, setRiskModal] = useState<Partial<RiskItem> | null>(null)
  const [riskInit, setRiskInit] = useState('')
  const [compiledView, setCompiledView] = useState<IdeaItem | null>(null)

  // SDK Event Publisher
  const [pubTopic, setPubTopic] = useState('signal.scored')
  const [pubSource, setPubSource] = useState('bento-hub')
  const [pubPayload, setPubPayload] = useState('{"note": "dogfood test event"}')

  const flash = (msg: string) => {
    setToast(msg)
    setTimeout(() => setToast(''), 4000)
  }

  const refresh = useCallback(async (verifyPeers = false) => {
    const data = await apiJson<HubOverview>(`/api/hub/overview?verify_peers=${verifyPeers}`)
    setOv(data)
  }, [])

  useEffect(() => {
    refresh(true)
    const id = setInterval(() => refresh(false), 6000)
    return () => clearInterval(id)
  }, [refresh])

  const copyText = async (id: string, text: string) => {
    await navigator.clipboard.writeText(text)
    setCopiedId(id)
    setTimeout(() => setCopiedId(''), 1800)
  }

  const nav: { id: NavTab; label: string; icon: typeof Activity; badge?: number }[] = [
    { id: 'overview', label: 'Control Plane', icon: Layers },
    { id: 'oauth', label: 'OAuth & Scopes', icon: KeyRound },
    { id: 'signals', label: 'Signal Radar', icon: Radar, badge: ov?.counts.spike_signals || undefined },
    { id: 'ideas', label: 'Idea Accelerator', icon: Lightbulb, badge: ov?.counts.ideas || undefined },
    { id: 'knowledge', label: 'Knowledge & ADRs', icon: BookOpen },
    { id: 'governance', label: 'Risk & Refactor', icon: ShieldAlert, badge: ov?.counts.open_risks || undefined },
    { id: 'sdk', label: 'SDK & Event Bus', icon: Radio },
  ]

  const saveSignal = async () => {
    if (!sigModal?.title?.trim()) return
    await apiJson('/api/hub/signals', { method: 'POST', body: JSON.stringify(sigModal) })
    setSigModal(null)
    await refresh()
    flash('Saved signal to Weak-Signal Radar & emitted signal.scored on BentoEventBus.')
  }

  const saveIdea = async () => {
    if (!ideaModal?.title?.trim()) return
    await apiJson('/api/hub/ideas', { method: 'POST', body: JSON.stringify(ideaModal) })
    setIdeaModal(null)
    await refresh()
    flash('Saved idea to Zero-to-One Accelerator.')
  }

  const saveKnowledge = async () => {
    if (!knowModal?.title?.trim() || !knowModal?.code?.trim()) return
    await apiJson('/api/hub/knowledge', { method: 'POST', body: JSON.stringify(knowModal) })
    setKnowModal(null)
    await refresh()
    flash('Saved record to Institutional Memory.')
  }

  const saveRisk = async () => {
    if (!riskModal?.title?.trim()) return
    await apiJson('/api/hub/risks', { method: 'POST', body: JSON.stringify(riskModal) })
    setRiskModal(null)
    await refresh()
    flash('Saved risk to Cross-Product Risk Register & emitted risk.flagged.')
  }

  const updateProduct = async (p: ProductTrack, patch: Partial<ProductTrack>) => {
    await apiJson('/api/hub/products', { method: 'POST', body: JSON.stringify({ ...p, ...patch }) })
    await refresh()
  }

  return (
    <div className="min-h-screen flex flex-col bg-zinc-950 text-zinc-100">
      <header className="sticky top-0 z-30 border-b border-zinc-800 bg-zinc-950/95 backdrop-blur-md">
        <div className="px-4 py-2.5 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <img src="/favicon.svg" alt="Tanukura hanko seal" className="w-8 h-8 shrink-0 drop-shadow-md" />
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-sm font-bold tracking-tight text-zinc-100">Tanukura Bento Hub</h1>
                <span className="text-[10px] font-mono uppercase px-1.5 py-0.5 rounded bg-zinc-800 text-cyan-300">
                  Bento v0.0.1 · :8760
                </span>
              </div>
              <div className="text-[11px] text-zinc-500">
                Platform Control Plane · Weak-Signal Radar · Idea Compiler · SDK Dogfood Lab
              </div>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => refresh(true)}
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs border border-zinc-700 bg-zinc-900 hover:bg-zinc-800 text-zinc-200 cursor-pointer"
            >
              <RefreshCw className="w-3.5 h-3.5" /> Probe Peers
            </button>
          </div>
        </div>

        <nav className="px-4 flex items-center gap-1 overflow-x-auto border-t border-zinc-900">
          {nav.map((item) => {
            const Icon = item.icon
            const active = tab === item.id
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setTab(item.id)}
                className={`inline-flex items-center gap-2 px-3 py-2.5 text-xs font-medium border-b-2 transition-colors whitespace-nowrap cursor-pointer ${
                  active ? 'border-cyan-400 text-cyan-200' : 'border-transparent text-zinc-400 hover:text-zinc-200'
                }`}
              >
                <Icon className="w-3.5 h-3.5" />
                {item.label}
                {item.badge !== undefined && item.badge > 0 && (
                  <span className="px-1.5 rounded-full text-[10px] font-mono bg-zinc-800 text-cyan-300 border border-zinc-700">
                    {item.badge}
                  </span>
                )}
              </button>
            )
          })}
        </nav>
      </header>

      <main className="flex-1 p-5 max-w-[1600px] w-full mx-auto space-y-5">
        {toast && (
          <div className="rounded-lg border border-cyan-500/40 bg-cyan-500/10 px-3 py-2 text-xs text-cyan-200">
            {toast}
          </div>
        )}

        {!ov ? (
          <div className="py-20 text-center text-sm text-zinc-500">Connecting to Tanukura Bento Hub...</div>
        ) : (
          <>
            {/* 1. CONTROL PLANE OVERVIEW */}
            {tab === 'overview' && (
              <div className="space-y-5">
                <div className="grid grid-cols-2 lg:grid-cols-5 gap-3">
                  <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4">
                    <div className="text-[10px] uppercase text-zinc-500">Bento Products</div>
                    <div className="text-2xl font-bold mt-1">{ov.counts.products}</div>
                  </div>
                  <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4">
                    <div className="text-[10px] uppercase text-zinc-500">Online Peers</div>
                    <div className="text-2xl font-bold text-emerald-300 mt-1">{ov.counts.online_peers}</div>
                  </div>
                  <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4">
                    <div className="text-[10px] uppercase text-zinc-500">Spike Signals (≥8/10)</div>
                    <div className="text-2xl font-bold text-amber-300 mt-1">{ov.counts.spike_signals}</div>
                  </div>
                  <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4">
                    <div className="text-[10px] uppercase text-zinc-500">Ideas &amp; ADRs</div>
                    <div className="text-2xl font-bold text-cyan-300 mt-1">
                      {ov.counts.ideas} / {ov.counts.knowledge}
                    </div>
                  </div>
                  <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4">
                    <div className="text-[10px] uppercase text-zinc-500">Open Risks · Events</div>
                    <div className="text-2xl font-bold text-rose-300 mt-1">
                      {ov.counts.open_risks} <span className="text-zinc-500 text-base">· {ov.counts.events}</span>
                    </div>
                  </div>
                </div>

                {/* Three-Tier Platform Topology */}
                <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4 space-y-3">
                  <div className="flex items-center justify-between">
                    <h2 className="text-sm font-semibold text-zinc-100">Three-Tier Tanukura Platform Topology</h2>
                    <span className="text-[11px] text-zinc-500">Tier 1 Kernel → Tier 2 Cartridges → Tier 3 Products</span>
                  </div>
                  <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
                    {ov.products.map((p) => {
                      const peer = ov.peers.find((x) => x.manifest.app_id === p.app_id || (p.app_id === 'tanukura-bento-suite' && x.manifest.app_id === 'bento-hub'))
                      return (
                        <div key={p.app_id} className="rounded-xl border border-zinc-800 bg-zinc-950/70 p-3.5 space-y-2">
                          <div className="flex items-start justify-between gap-2">
                            <div>
                              <div className="text-xs font-semibold text-zinc-100">{p.name}</div>
                              <div className="text-[11px] font-mono text-zinc-500">:{p.port} · {p.visibility}</div>
                            </div>
                            <Pill tone={peer?.online ? 'emerald' : 'zinc'}>
                              {peer?.online ? `online ${peer.latency_ms}ms` : p.status}
                            </Pill>
                          </div>
                          <div className="flex flex-wrap gap-1.5">
                            <Pill tone={p.tier === 'tier1_kernel' ? 'rose' : p.tier === 'tier2_cartridge' ? 'violet' : 'cyan'}>
                              {p.tier.replace('_', ' ')}
                            </Pill>
                            <Pill tone={p.bento_sdk_wired ? 'emerald' : 'amber'}>
                              {p.bento_sdk_wired ? 'SDK wired' : 'Standalone'}
                            </Pill>
                            <Pill tone="zinc">Phase {p.refactor_phase}/6</Pill>
                          </div>
                          <p className="text-[11px] text-zinc-400 leading-relaxed">{p.notes}</p>
                        </div>
                      )
                    })}
                  </div>
                </div>

                {/* Live Event Bus Tail */}
                <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4 space-y-2">
                  <div className="flex items-center justify-between">
                    <h2 className="text-sm font-semibold text-zinc-100">Live Bento Event Bus (SQLite WAL)</h2>
                    <button
                      type="button"
                      onClick={() => setTab('sdk')}
                      className="text-xs text-cyan-400 hover:underline cursor-pointer"
                    >
                      Open SDK Dogfood Lab →
                    </button>
                  </div>
                  {ov.events.length === 0 ? (
                    <div className="text-xs text-zinc-500 py-4">No events published yet.</div>
                  ) : (
                    <div className="divide-y divide-zinc-800/70 text-xs font-mono max-h-56 overflow-y-auto">
                      {ov.events.slice(0, 12).map((e) => (
                        <div key={e.id} className="py-1.5 flex items-center gap-3">
                          <span className="text-zinc-600">{e.timestamp.slice(11, 19)}</span>
                          <span className="text-cyan-300 font-semibold">{e.topic}</span>
                          <span className="text-violet-300">[{e.source_app}]</span>
                          <span className="text-zinc-400 truncate">{JSON.stringify(e.payload)}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            )}

            {/* 2. WEAK-SIGNAL INTELLIGENCE RADAR */}
            {tab === 'signals' && (
              <div className="space-y-4">
                <div className="flex items-center justify-between gap-3">
                  <div>
                    <h2 className="text-sm font-semibold text-zinc-100">Weak-Signal Intelligence Radar</h2>
                    <p className="text-xs text-zinc-400">
                      Score upstream primitives on Domain Leverage (1–5) + Market Blindspot (1–5). Anything ≥ 8/10 auto-flags{' '}
                      <strong>spike_ready</strong> for 1-click promotion to the Idea Accelerator.
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() => {
                      const init: Partial<SignalItem> = {
                        title: '',
                        category: 'model_runtime',
                        source_url: '',
                        summary: '',
                        domain_leverage: 4,
                        market_blindspot: 4,
                        target_port: '',
                      }
                      setSigModal(init)
                      setSigInit(JSON.stringify(init))
                    }}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-cyan-500 text-zinc-950 hover:bg-cyan-400 cursor-pointer"
                  >
                    <Plus className="w-3.5 h-3.5" /> Log Signal
                  </button>
                </div>

                <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                  {ov.signals.map((s) => (
                    <div
                      key={s.id}
                      className={`rounded-xl border p-4 space-y-2.5 ${
                        s.combined_score >= 8
                          ? 'border-amber-500/40 bg-amber-500/[0.04]'
                          : 'border-zinc-800 bg-zinc-900/70'
                      }`}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div>
                          <div className="text-sm font-semibold text-zinc-100">{s.title}</div>
                          <div className="flex flex-wrap items-center gap-1.5 mt-1">
                            <Pill tone="cyan">{s.category.replace('_', ' ')}</Pill>
                            <Pill tone={s.combined_score >= 8 ? 'amber' : 'zinc'}>Score {s.combined_score}/10</Pill>
                            <Pill tone={s.status === 'promoted' ? 'emerald' : s.status === 'spike_ready' ? 'amber' : 'zinc'}>
                              {s.status}
                            </Pill>
                          </div>
                        </div>
                        <div className="flex items-center gap-1.5">
                          {s.status !== 'promoted' && (
                            <button
                              type="button"
                              onClick={async () => {
                                const res = await apiJson<{ idea: IdeaItem }>(`/api/hub/signals/${s.id}/promote-idea`, {
                                  method: 'POST',
                                })
                                await refresh()
                                setCompiledView(res.idea)
                                flash('Promoted signal -> compiled V3 Idea Brief!')
                              }}
                              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md text-xs font-medium bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 hover:bg-emerald-500/30 cursor-pointer"
                            >
                              <Sparkles className="w-3.5 h-3.5" /> Promote → Idea
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={async () => {
                              await apiJson(`/api/hub/signals/${s.id}`, { method: 'DELETE' })
                              await refresh()
                            }}
                            className="p-1 text-zinc-500 hover:text-rose-400 cursor-pointer"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>
                      <p className="text-xs text-zinc-300">{s.summary}</p>
                      <div className="flex items-center justify-between text-[11px] text-zinc-500 font-mono">
                        <span>
                          Leverage {s.domain_leverage}/5 · Blindspot {s.market_blindspot}/5
                        </span>
                        <span>Port: {s.target_port || 'TBD'}</span>
                      </div>
                    </div>
                  ))}
                </div>
              </div>
            )}

            {/* 3. ZERO-TO-ONE IDEA ACCELERATOR */}
            {tab === 'ideas' && (
              <div className="space-y-4">
                <div className="flex items-center justify-between gap-3">
                  <div>
                    <h2 className="text-sm font-semibold text-zinc-100">Zero-to-One Idea Accelerator (V3 Compiler)</h2>
                    <p className="text-xs text-zinc-400">
                      Skip v0.1 mistakes: compile any raw idea with your live ADRs, postmortems, anti-patterns, active
                      risks, and Bento capabilities into a ready-to-execute V3 prompt.
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() => {
                      const init: Partial<IdeaItem> = {
                        title: '',
                        raw_pitch: '',
                        stage: 'spark',
                        tier: 'tier3_product',
                        irreducible_core: '',
                        sunset_date: '',
                      }
                      setIdeaModal(init)
                      setIdeaInit(JSON.stringify(init))
                    }}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-cyan-500 text-zinc-950 hover:bg-cyan-400 cursor-pointer"
                  >
                    <Plus className="w-3.5 h-3.5" /> New Idea
                  </button>
                </div>

                <div className="space-y-3">
                  {ov.ideas.map((idea) => (
                    <div key={idea.id} className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4 space-y-3">
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div>
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="text-sm font-semibold text-zinc-100">{idea.title}</span>
                            <Pill tone="cyan">{idea.stage}</Pill>
                            <Pill tone="violet">{idea.tier}</Pill>
                            {idea.sunset_date && <Pill tone="amber">sunset {idea.sunset_date}</Pill>}
                          </div>
                          <p className="text-xs text-zinc-300 mt-1">{idea.raw_pitch}</p>
                        </div>
                        <div className="flex items-center gap-2">
                          <button
                            type="button"
                            onClick={async () => {
                              const compiled = await apiJson<IdeaItem>(`/api/hub/ideas/${idea.id}/compile`, {
                                method: 'POST',
                              })
                              await refresh()
                              setCompiledView(compiled)
                              flash('Compiled V3 Architecture Brief with live scar-tissue guardrails!')
                            }}
                            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-cyan-500/20 text-cyan-200 border border-cyan-500/40 hover:bg-cyan-500/30 cursor-pointer"
                          >
                            <Sparkles className="w-3.5 h-3.5" /> Compile V3 Brief
                          </button>
                          {idea.compiled_prompt && (
                            <button
                              type="button"
                              onClick={() => setCompiledView(idea)}
                              className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs border border-zinc-700 bg-zinc-800 hover:bg-zinc-700 text-zinc-200 cursor-pointer"
                            >
                              View Prompt <ArrowUpRight className="w-3.5 h-3.5" />
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={async () => {
                              await apiJson(`/api/hub/ideas/${idea.id}`, { method: 'DELETE' })
                              await refresh()
                            }}
                            className="p-1.5 text-zinc-500 hover:text-rose-400 cursor-pointer"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                      </div>

                      {idea.irreducible_core && (
                        <div className="text-xs bg-zinc-950/70 border border-zinc-800 rounded-lg p-2.5">
                          <span className="text-[10px] uppercase text-cyan-400 font-semibold">5% Irreducible Core: </span>
                          <span className="text-zinc-200">{idea.irreducible_core}</span>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}

            {/* 4. INSTITUTIONAL MEMORY (ADRs, Postmortems, Anti-Patterns, Blueprints) */}
            {tab === 'knowledge' && (
              <div className="space-y-4">
                <div className="flex items-center justify-between gap-3">
                  <div>
                    <h2 className="text-sm font-semibold text-zinc-100">Institutional Memory &amp; Scar Tissue</h2>
                    <p className="text-xs text-zinc-400">
                      Every ADR, Postmortem, Anti-Pattern, and Blueprint recorded here is automatically injected into
                      the Idea Compiler so future Bento boxes never repeat past failures.
                    </p>
                  </div>
                  <button
                    type="button"
                    onClick={() => {
                      const init: Partial<KnowledgeRecord> = {
                        code: `ADR-${String(ov.knowledge.length + 1).padStart(3, '0')}`,
                        kind: 'adr',
                        title: '',
                        context: '',
                        decision_or_lesson: '',
                        guardrail: '',
                      }
                      setKnowModal(init)
                      setKnowInit(JSON.stringify(init))
                    }}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-cyan-500 text-zinc-950 hover:bg-cyan-400 cursor-pointer"
                  >
                    <Plus className="w-3.5 h-3.5" /> Record Lesson
                  </button>
                </div>

                <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
                  {ov.knowledge.map((k) => (
                    <div key={k.id} className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4 space-y-2 text-xs">
                      <div className="flex items-center justify-between gap-2">
                        <div className="flex items-center gap-2">
                          <span className="font-mono font-bold text-cyan-300">{k.code}</span>
                          <Pill
                            tone={
                              k.kind === 'postmortem'
                                ? 'rose'
                                : k.kind === 'anti_pattern'
                                  ? 'amber'
                                  : k.kind === 'blueprint'
                                    ? 'emerald'
                                    : 'violet'
                            }
                          >
                            {k.kind.replace('_', ' ')}
                          </Pill>
                        </div>
                        <button
                          type="button"
                          onClick={async () => {
                            await apiJson(`/api/hub/knowledge/${k.id}`, { method: 'DELETE' })
                            await refresh()
                          }}
                          className="p-1 text-zinc-500 hover:text-rose-400 cursor-pointer"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </div>
                      <div className="text-sm font-semibold text-zinc-100">{k.title}</div>
                      {k.decision_or_lesson && <p className="text-zinc-300">{k.decision_or_lesson}</p>}
                      {k.guardrail && (
                        <div className="rounded-lg bg-zinc-950/70 border border-zinc-800 px-2.5 py-1.5 text-amber-300/90">
                          <strong>Guardrail:</strong> {k.guardrail}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}

            {/* 5. RISK REGISTER & 6-PHASE REFACTOR GOVERNANCE */}
            {tab === 'governance' && (
              <div className="space-y-5">
                {/* 6-Phase Modular Refactor Tracker */}
                <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4 space-y-3">
                  <h2 className="text-sm font-semibold text-zinc-100">6-Phase Strangler Fig Refactor Progress</h2>
                  <div className="overflow-x-auto">
                    <table className="w-full text-left text-xs">
                      <thead className="bg-zinc-950/60 border-b border-zinc-800 text-[10px] uppercase text-zinc-400">
                        <tr>
                          <th className="px-3 py-2.5">Bento Product</th>
                          <th className="px-3 py-2.5">Tier</th>
                          <th className="px-3 py-2.5">Refactor Phase (1–6)</th>
                          <th className="px-3 py-2.5 text-center">Golden Evals</th>
                          <th className="px-3 py-2.5 text-center">Bento SDK Wired</th>
                          <th className="px-3 py-2.5">Sunset Date</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-zinc-800/60">
                        {ov.products.map((p) => (
                          <tr key={p.app_id}>
                            <td className="px-3 py-2.5">
                              <div className="font-semibold text-zinc-100">{p.name}</div>
                              <div className="font-mono text-[11px] text-zinc-500">{p.repo}</div>
                            </td>
                            <td className="px-3 py-2.5 font-mono text-zinc-300">{p.tier}</td>
                            <td className="px-3 py-2.5">
                              <select
                                value={p.refactor_phase}
                                onChange={(e) => updateProduct(p, { refactor_phase: Number(e.target.value) })}
                                className="rounded bg-zinc-950 border border-zinc-800 px-2 py-1 text-xs text-zinc-200"
                              >
                                {REFACTOR_PHASES.map((label, idx) => (
                                  <option key={label} value={idx + 1}>
                                    {label}
                                  </option>
                                ))}
                              </select>
                            </td>
                            <td className="px-3 py-2.5 text-center">
                              <input
                                type="checkbox"
                                checked={p.golden_eval_ready}
                                onChange={(e) => updateProduct(p, { golden_eval_ready: e.target.checked })}
                              />
                            </td>
                            <td className="px-3 py-2.5 text-center">
                              <input
                                type="checkbox"
                                checked={p.bento_sdk_wired}
                                onChange={(e) => updateProduct(p, { bento_sdk_wired: e.target.checked })}
                              />
                            </td>
                            <td className="px-3 py-2.5 font-mono text-zinc-400">{p.sunset_date || '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>

                {/* Cross-Product Risk Register */}
                <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4 space-y-3">
                  <div className="flex items-center justify-between">
                    <h2 className="text-sm font-semibold text-zinc-100">Cross-Product Risk Register</h2>
                    <button
                      type="button"
                      onClick={() => {
                        const init: Partial<RiskItem> = {
                          title: '',
                          shared_contract: '',
                          category: 'contract_drift',
                          blast_radius: 'medium',
                          mitigation: '',
                          fallback_adapter: '',
                        }
                        setRiskModal(init)
                        setRiskInit(JSON.stringify(init))
                      }}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-cyan-500 text-zinc-950 hover:bg-cyan-400 cursor-pointer"
                    >
                      <Plus className="w-3.5 h-3.5" /> Add Risk
                    </button>
                  </div>
                  <div className="space-y-2.5">
                    {ov.risks.map((r) => (
                      <div key={r.id} className="rounded-lg border border-zinc-800 bg-zinc-950/70 p-3.5 text-xs space-y-1.5">
                        <div className="flex items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-mono font-bold text-rose-300">{r.id}</span>
                            <span className="font-semibold text-zinc-100">{r.title}</span>
                            <Pill tone={r.blast_radius === 'critical' || r.blast_radius === 'high' ? 'rose' : 'amber'}>
                              {r.blast_radius} blast
                            </Pill>
                            <Pill tone="zinc">{r.category.replace('_', ' ')}</Pill>
                          </div>
                          <button
                            type="button"
                            onClick={async () => {
                              await apiJson(`/api/hub/risks/${r.id}`, { method: 'DELETE' })
                              await refresh()
                            }}
                            className="p-1 text-zinc-500 hover:text-rose-400 cursor-pointer"
                          >
                            <Trash2 className="w-3.5 h-3.5" />
                          </button>
                        </div>
                        <div className="text-zinc-300">{r.mitigation}</div>
                        <div className="text-[11px] font-mono text-zinc-500">
                          Contract: {r.shared_contract || '—'} · Fallback: {r.fallback_adapter || '—'} · Review:{' '}
                          {r.review_cadence}
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              </div>
            )}

            {/* 6. SDK & EVENT BUS DOGFOOD LAB */}
            {tab === 'sdk' && (
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
                <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4 space-y-3">
                  <h2 className="text-sm font-semibold text-zinc-100">Live Dogfooded `/api/bento/manifest`</h2>
                  <p className="text-xs text-zinc-400">
                    This Hub consumes the exact same <code>tanukura_bento</code> SDK contract it defines for sibling
                    Bento products.
                  </p>
                  <pre className="rounded-lg bg-black/75 border border-zinc-800 p-3 font-mono text-[11px] text-cyan-200 overflow-x-auto max-h-80">
                    {JSON.stringify(ov.manifest, null, 2)}
                  </pre>
                </div>

                <div className="rounded-xl border border-zinc-800 bg-zinc-900/70 p-4 space-y-3">
                  <h2 className="text-sm font-semibold text-zinc-100">Publish Test Event to BentoEventBus</h2>
                  <div className="space-y-2 text-xs">
                    <div className="grid grid-cols-2 gap-2">
                      <div>
                        <label className="block text-zinc-400 mb-1">Topic</label>
                        <input
                          value={pubTopic}
                          onChange={(e) => setPubTopic(e.target.value)}
                          className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 font-mono text-zinc-100"
                        />
                      </div>
                      <div>
                        <label className="block text-zinc-400 mb-1">Source App</label>
                        <input
                          value={pubSource}
                          onChange={(e) => setPubSource(e.target.value)}
                          className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 font-mono text-zinc-100"
                        />
                      </div>
                    </div>
                    <div>
                      <label className="block text-zinc-400 mb-1">JSON Payload</label>
                      <textarea
                        rows={3}
                        value={pubPayload}
                        onChange={(e) => setPubPayload(e.target.value)}
                        className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 font-mono text-zinc-100"
                      />
                    </div>
                    <button
                      type="button"
                      onClick={async () => {
                        try {
                          const parsed = JSON.parse(pubPayload || '{}')
                          await apiJson('/api/hub/events/publish', {
                            method: 'POST',
                            body: JSON.stringify({ topic: pubTopic, source_app: pubSource, payload: parsed }),
                          })
                          await refresh()
                          flash(`Published ${pubTopic} onto SQLite WAL BentoEventBus!`)
                        } catch (err) {
                          flash(`Invalid JSON payload: ${err}`)
                        }
                      }}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-cyan-500 text-zinc-950 hover:bg-cyan-400 cursor-pointer"
                    >
                      <Send className="w-3.5 h-3.5" /> Publish &amp; Push to Peers
                    </button>
                  </div>
                </div>
              </div>
            )}

            {tab === 'oauth' && (
              <OAuthTab apiJson={apiJson} flash={flash} copyText={copyText} copiedId={copiedId} />
            )}
          </>
        )}
      </main>

      {/* Modals */}
      {sigModal && (
        <ModalOverlay
          title="Log Weak Signal"
          subtitle="Signals scoring ≥ 8/10 combined auto-flag for 48-hour Spike RFC promotion."
          onClose={() => setSigModal(null)}
          hasUnsavedChanges={JSON.stringify(sigModal) !== sigInit}
          onSave={saveSignal}
        >
          <div className="space-y-3 text-xs">
            <div>
              <label className="block text-zinc-400 mb-1">Signal Title</label>
              <input
                value={sigModal.title || ''}
                onChange={(e) => setSigModal({ ...sigModal, title: e.target.value })}
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
              />
            </div>
            <div className="grid grid-cols-3 gap-2">
              <div>
                <label className="block text-zinc-400 mb-1">Category</label>
                <select
                  value={sigModal.category}
                  onChange={(e) => setSigModal({ ...sigModal, category: e.target.value as SignalCategory })}
                  className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-2 py-1.5 text-zinc-100"
                >
                  <option value="protocol_standard">Protocol / Standard</option>
                  <option value="model_runtime">Model / Runtime</option>
                  <option value="dev_friction">Dev Friction</option>
                  <option value="regulatory_pricing">Regulatory / Pricing</option>
                  <option value="hardware_edge">Hardware / Edge</option>
                </select>
              </div>
              <div>
                <label className="block text-zinc-400 mb-1">Domain Leverage (1–5)</label>
                <input
                  type="number"
                  min={1}
                  max={5}
                  value={sigModal.domain_leverage ?? 3}
                  onChange={(e) => setSigModal({ ...sigModal, domain_leverage: Number(e.target.value) })}
                  className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
                />
              </div>
              <div>
                <label className="block text-zinc-400 mb-1">Market Blindspot (1–5)</label>
                <input
                  type="number"
                  min={1}
                  max={5}
                  value={sigModal.market_blindspot ?? 3}
                  onChange={(e) => setSigModal({ ...sigModal, market_blindspot: Number(e.target.value) })}
                  className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
                />
              </div>
            </div>
            <div>
              <label className="block text-zinc-400 mb-1">Target Port / Adapter</label>
              <input
                value={sigModal.target_port || ''}
                onChange={(e) => setSigModal({ ...sigModal, target_port: e.target.value })}
                placeholder="e.g. InferencePort, SandboxPort"
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100 font-mono"
              />
            </div>
            <div>
              <label className="block text-zinc-400 mb-1">Summary</label>
              <textarea
                rows={3}
                value={sigModal.summary || ''}
                onChange={(e) => setSigModal({ ...sigModal, summary: e.target.value })}
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
              />
            </div>
            <div className="flex justify-end gap-2 pt-2 border-t border-zinc-800">
              <button type="button" onClick={() => setSigModal(null)} className="px-3 py-1.5 text-zinc-400 cursor-pointer">
                Cancel
              </button>
              <button
                type="button"
                onClick={saveSignal}
                className="px-4 py-1.5 rounded-lg font-medium bg-cyan-500 text-zinc-950 cursor-pointer"
              >
                Save Signal
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}

      {ideaModal && (
        <ModalOverlay
          title="Capture New Product / Feature Idea"
          onClose={() => setIdeaModal(null)}
          hasUnsavedChanges={JSON.stringify(ideaModal) !== ideaInit}
          onSave={saveIdea}
        >
          <div className="space-y-3 text-xs">
            <div>
              <label className="block text-zinc-400 mb-1">Idea Title</label>
              <input
                value={ideaModal.title || ''}
                onChange={(e) => setIdeaModal({ ...ideaModal, title: e.target.value })}
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
              />
            </div>
            <div>
              <label className="block text-zinc-400 mb-1">Raw Pitch</label>
              <textarea
                rows={3}
                value={ideaModal.raw_pitch || ''}
                onChange={(e) => setIdeaModal({ ...ideaModal, raw_pitch: e.target.value })}
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
              />
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="block text-zinc-400 mb-1">5% Irreducible Core</label>
                <input
                  value={ideaModal.irreducible_core || ''}
                  onChange={(e) => setIdeaModal({ ...ideaModal, irreducible_core: e.target.value })}
                  className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
                />
              </div>
              <div>
                <label className="block text-zinc-400 mb-1">Sunset Date (Anti-Bloat)</label>
                <input
                  type="date"
                  value={ideaModal.sunset_date || ''}
                  onChange={(e) => setIdeaModal({ ...ideaModal, sunset_date: e.target.value })}
                  className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
                />
              </div>
            </div>
            <div className="flex justify-end gap-2 pt-2 border-t border-zinc-800">
              <button type="button" onClick={() => setIdeaModal(null)} className="px-3 py-1.5 text-zinc-400 cursor-pointer">
                Cancel
              </button>
              <button
                type="button"
                onClick={saveIdea}
                className="px-4 py-1.5 rounded-lg font-medium bg-cyan-500 text-zinc-950 cursor-pointer"
              >
                Save Idea
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}

      {knowModal && (
        <ModalOverlay
          title="Record Institutional Memory"
          onClose={() => setKnowModal(null)}
          hasUnsavedChanges={JSON.stringify(knowModal) !== knowInit}
          onSave={saveKnowledge}
        >
          <div className="space-y-3 text-xs">
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="block text-zinc-400 mb-1">Code</label>
                <input
                  value={knowModal.code || ''}
                  onChange={(e) => setKnowModal({ ...knowModal, code: e.target.value })}
                  placeholder="ADR-003 / PM-002 / AP-002"
                  className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100 font-mono"
                />
              </div>
              <div>
                <label className="block text-zinc-400 mb-1">Kind</label>
                <select
                  value={knowModal.kind}
                  onChange={(e) => setKnowModal({ ...knowModal, kind: e.target.value as KnowledgeKind })}
                  className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-2 py-1.5 text-zinc-100"
                >
                  <option value="adr">ADR</option>
                  <option value="postmortem">Postmortem</option>
                  <option value="anti_pattern">Anti-Pattern</option>
                  <option value="blueprint">Blueprint</option>
                </select>
              </div>
            </div>
            <div>
              <label className="block text-zinc-400 mb-1">Title</label>
              <input
                value={knowModal.title || ''}
                onChange={(e) => setKnowModal({ ...knowModal, title: e.target.value })}
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
              />
            </div>
            <div>
              <label className="block text-zinc-400 mb-1">Decision / Lesson</label>
              <textarea
                rows={2}
                value={knowModal.decision_or_lesson || ''}
                onChange={(e) => setKnowModal({ ...knowModal, decision_or_lesson: e.target.value })}
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
              />
            </div>
            <div>
              <label className="block text-zinc-400 mb-1">Enforceable Guardrail</label>
              <input
                value={knowModal.guardrail || ''}
                onChange={(e) => setKnowModal({ ...knowModal, guardrail: e.target.value })}
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
              />
            </div>
            <div className="flex justify-end gap-2 pt-2 border-t border-zinc-800">
              <button type="button" onClick={() => setKnowModal(null)} className="px-3 py-1.5 text-zinc-400 cursor-pointer">
                Cancel
              </button>
              <button
                type="button"
                onClick={saveKnowledge}
                className="px-4 py-1.5 rounded-lg font-medium bg-cyan-500 text-zinc-950 cursor-pointer"
              >
                Save Record
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}

      {riskModal && (
        <ModalOverlay
          title="Add Cross-Product Risk"
          onClose={() => setRiskModal(null)}
          hasUnsavedChanges={JSON.stringify(riskModal) !== riskInit}
          onSave={saveRisk}
        >
          <div className="space-y-3 text-xs">
            <div>
              <label className="block text-zinc-400 mb-1">Risk Title</label>
              <input
                value={riskModal.title || ''}
                onChange={(e) => setRiskModal({ ...riskModal, title: e.target.value })}
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
              />
            </div>
            <div className="grid grid-cols-2 gap-2">
              <div>
                <label className="block text-zinc-400 mb-1">Category</label>
                <select
                  value={riskModal.category}
                  onChange={(e) => setRiskModal({ ...riskModal, category: e.target.value as RiskCategory })}
                  className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-2 py-1.5 text-zinc-100"
                >
                  <option value="contract_drift">Contract Drift</option>
                  <option value="version_sprawl">Version Sprawl</option>
                  <option value="ux_inconsistency">UX Inconsistency</option>
                  <option value="blast_radius">Blast Radius</option>
                </select>
              </div>
              <div>
                <label className="block text-zinc-400 mb-1">Blast Radius</label>
                <select
                  value={riskModal.blast_radius}
                  onChange={(e) =>
                    setRiskModal({ ...riskModal, blast_radius: e.target.value as RiskItem['blast_radius'] })
                  }
                  className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-2 py-1.5 text-zinc-100"
                >
                  <option value="critical">Critical</option>
                  <option value="high">High</option>
                  <option value="medium">Medium</option>
                  <option value="low">Low</option>
                </select>
              </div>
            </div>
            <div>
              <label className="block text-zinc-400 mb-1">Mitigation</label>
              <textarea
                rows={2}
                value={riskModal.mitigation || ''}
                onChange={(e) => setRiskModal({ ...riskModal, mitigation: e.target.value })}
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100"
              />
            </div>
            <div>
              <label className="block text-zinc-400 mb-1">Fallback Adapter / Degraded Mode</label>
              <input
                value={riskModal.fallback_adapter || ''}
                onChange={(e) => setRiskModal({ ...riskModal, fallback_adapter: e.target.value })}
                className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-zinc-100 font-mono"
              />
            </div>
            <div className="flex justify-end gap-2 pt-2 border-t border-zinc-800">
              <button type="button" onClick={() => setRiskModal(null)} className="px-3 py-1.5 text-zinc-400 cursor-pointer">
                Cancel
              </button>
              <button
                type="button"
                onClick={saveRisk}
                className="px-4 py-1.5 rounded-lg font-medium bg-cyan-500 text-zinc-950 cursor-pointer"
              >
                Save Risk
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}

      {compiledView && (
        <ModalOverlay
          title={`V3 Architecture Compiler Brief — ${compiledView.title}`}
          subtitle="Pre-loaded with live Bento topology, ADRs, postmortems, anti-patterns, and active platform risks."
          onClose={() => setCompiledView(null)}
          maxWidth="max-w-3xl"
        >
          <div className="space-y-3">
            <div className="flex justify-end">
              <button
                type="button"
                onClick={() => copyText(compiledView.id, compiledView.compiled_prompt)}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-cyan-500 text-zinc-950 hover:bg-cyan-400 cursor-pointer"
              >
                {copiedId === compiledView.id ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
                {copiedId === compiledView.id ? 'Copied Prompt!' : 'Copy Compiler Prompt'}
              </button>
            </div>
            <pre className="rounded-lg bg-black/80 border border-zinc-800 p-4 font-mono text-[11px] text-zinc-200 whitespace-pre-wrap max-h-[60vh] overflow-y-auto">
              {compiledView.compiled_prompt}
            </pre>
          </div>
        </ModalOverlay>
      )}
    </div>
  )
}
