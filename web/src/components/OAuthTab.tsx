import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Check,
  Copy,
  ExternalLink,
  KeyRound,
  LogOut,
  Plus,
  Radar,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  ShieldCheck,
  ShieldAlert,
} from 'lucide-react'
import { Pill } from './Shared'
import type {
  NonOAuthPlatform,
  OAuthCategory,
  OAuthConnectionStatus,
  OAuthProviderSpec,
  OAuthProvidersResponse,
  OAuthStatusResponse,
} from '../types'

interface OAuthTabProps {
  apiJson: <T>(url: string, init?: RequestInit) => Promise<T>
  flash: (msg: string) => void
  copyText: (id: string, text: string) => Promise<void>
  copiedId: string
}

function accessTone(access: string): 'cyan' | 'emerald' | 'amber' | 'rose' {
  if (access === 'identity') return 'cyan'
  if (access === 'read') return 'emerald'
  if (access === 'write') return 'amber'
  return 'rose'
}

export function OAuthTab({ apiJson, flash, copyText, copiedId }: OAuthTabProps) {
  const [categories, setCategories] = useState<OAuthCategory[]>([])
  const [providers, setProviders] = useState<OAuthProviderSpec[]>([])
  const [nonOAuth, setNonOAuth] = useState<NonOAuthPlatform[]>([])
  const [connections, setConnections] = useState<Record<string, OAuthConnectionStatus>>({})
  const [loading, setLoading] = useState(true)

  const [activeCategory, setActiveCategory] = useState<string>('all')
  const [query, setQuery] = useState('')
  const [selectedId, setSelectedId] = useState<string>('stripe')

  // Editable draft for the selected provider
  const [draftScopes, setDraftScopes] = useState<string[]>([])
  const [draftClientId, setDraftClientId] = useState('')
  const [draftFlow, setDraftFlow] = useState<'auto' | 'device' | 'pkce'>('pkce')
  const [customScope, setCustomScope] = useState('')
  const [saving, setSaving] = useState(false)

  // Live `.well-known` OAuth Discovery state
  const [discoverTarget, setDiscoverTarget] = useState('')
  const [discoverSlug, setDiscoverSlug] = useState('')
  const [discovering, setDiscovering] = useState(false)
  const [discovered, setDiscovered] = useState<{
    provider_id: string
    name: string
    discovered_from: string
    issuer: string
    authorization_url: string
    token_url: string
    device_authorization_url: string
    recommended_flow: string
    supports_pkce_s256: boolean
    supports_device_flow: boolean
    scopes_supported: string[]
    saved: boolean
  } | null>(null)

  const loadAll = useCallback(async () => {
    setLoading(true)
    try {
      const [provRes, statRes] = await Promise.all([
        apiJson<OAuthProvidersResponse>('/api/hub/oauth/providers'),
        apiJson<OAuthStatusResponse>('/api/hub/oauth/status'),
      ])
      setCategories(provRes.categories || [])
      setProviders(provRes.providers || [])
      setNonOAuth(provRes.non_oauth_platforms || [])
      const map: Record<string, OAuthConnectionStatus> = {}
      for (const c of statRes.connections || []) {
        map[c.provider.toLowerCase()] = c
      }
      setConnections(map)
    } catch (err) {
      flash(`Failed to load OAuth providers: ${err}`)
    } finally {
      setLoading(false)
    }
  }, [apiJson, flash])

  useEffect(() => {
    loadAll()
  }, [loadAll])

  const selected = useMemo(
    () => providers.find((p) => p.id === selectedId) || providers[0] || null,
    [providers, selectedId],
  )

  useEffect(() => {
    if (!selected) return
    setDraftScopes([...(selected.profile?.scopes ?? selected.default_scopes)])
    setDraftClientId(selected.profile?.client_id || '')
    setDraftFlow(selected.profile?.flow || selected.default_flow)
    setCustomScope('')
  }, [selected])

  const filteredProviders = useMemo(() => {
    const q = query.trim().toLowerCase()
    return providers.filter((p) => {
      if (activeCategory !== 'all' && p.category !== activeCategory) return false
      if (!q) return true
      return (
        p.id.toLowerCase().includes(q) ||
        p.name.toLowerCase().includes(q) ||
        p.notes.toLowerCase().includes(q) ||
        p.available_scopes.some((s) => s.scope.toLowerCase().includes(q) || s.label.toLowerCase().includes(q))
      )
    })
  }, [providers, activeCategory, query])

  const toggleScope = (scope: string) => {
    setDraftScopes((prev) => (prev.includes(scope) ? prev.filter((s) => s !== scope) : [...prev, scope]))
  }

  const addCustomScope = () => {
    const clean = customScope.trim()
    if (!clean) return
    if (!draftScopes.includes(clean)) {
      setDraftScopes((prev) => [...prev, clean])
    }
    setCustomScope('')
  }

  const saveProfile = async () => {
    if (!selected) return
    setSaving(true)
    try {
      await apiJson(`/api/hub/oauth/config/${encodeURIComponent(selected.id)}`, {
        method: 'POST',
        body: JSON.stringify({
          scopes: draftScopes,
          client_id: draftClientId.trim(),
          flow: draftFlow,
        }),
      })
      await loadAll()
      flash(`Saved OAuth scopes & profile for ${selected.name}.`)
    } catch (err) {
      flash(`Failed to save profile: ${err}`)
    } finally {
      setSaving(false)
    }
  }

  const resetProfile = async () => {
    if (!selected) return
    setSaving(true)
    try {
      await apiJson(`/api/hub/oauth/config/${encodeURIComponent(selected.id)}`, { method: 'DELETE' })
      await loadAll()
      flash(`Reset ${selected.name} back to least-privilege defaults.`)
    } catch (err) {
      flash(`Failed to reset profile: ${err}`)
    } finally {
      setSaving(false)
    }
  }

  const refreshConnection = async (providerId: string) => {
    try {
      await apiJson(`/api/hub/oauth/refresh/${encodeURIComponent(providerId)}`, { method: 'POST' })
      await loadAll()
      flash(`Refreshed OAuth token for ${providerId}.`)
    } catch (err) {
      flash(`Refresh failed: ${err}`)
    }
  }

  const logoutConnection = async (providerId: string) => {
    try {
      await apiJson(`/api/hub/oauth/logout/${encodeURIComponent(providerId)}`, { method: 'DELETE' })
      await loadAll()
      flash(`Removed stored OAuth token for ${providerId} from OS vault.`)
    } catch (err) {
      flash(`Logout failed: ${err}`)
    }
  }

  const runDiscover = async (save: boolean) => {
    const clean = discoverTarget.trim()
    if (!clean) return
    setDiscovering(true)
    try {
      const res = await apiJson<NonNullable<typeof discovered>>('/api/hub/oauth/discover', {
        method: 'POST',
        body: JSON.stringify({ target: clean, provider_id: discoverSlug.trim(), save }),
      })
      setDiscovered(res)
      if (save) {
        await loadAll()
        setSelectedId(res.provider_id)
        flash(`Discovered & added ${res.name} (${res.scopes_supported.length} scopes) to OAuth providers!`)
      } else {
        flash(`Discovered OAuth metadata for ${res.issuer} (${res.scopes_supported.length} scopes).`)
      }
    } catch (err) {
      flash(`Discovery failed: ${err}`)
    } finally {
      setDiscovering(false)
    }
  }

  const loginCmd = useMemo(() => {
    if (!selected) return ''
    const parts = [`/t oauth login ${selected.id}`]
    if (!selected.profile?.client_id && !draftClientId.trim()) {
      parts.push('--client-id <YOUR_CLIENT_ID>')
    }
    return parts.join(' ')
  }, [selected, draftClientId])

  const connectedCount = Object.keys(connections).length
  const hasElevatedScope = useMemo(() => {
    if (!selected) return false
    const byScope = new Map(selected.available_scopes.map((s) => [s.scope, s.access]))
    return draftScopes.some((s) => {
      const tier = byScope.get(s)
      return tier === 'write' || tier === 'admin'
    })
  }, [selected, draftScopes])

  return (
    <div className="space-y-5">
      {/* Top summary bar */}
      <div className="rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <div className="p-2 rounded-lg bg-cyan-500/10 border border-cyan-500/30 text-cyan-300">
            <KeyRound className="w-5 h-5" />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-sm font-semibold text-zinc-100">OAuth 2.0 Providers &amp; Least-Privilege Scopes</h2>
              <Pill tone="emerald">{connectedCount} connected</Pill>
              <Pill tone="zinc">{providers.length} presets</Pill>
            </div>
            <p className="text-xs text-zinc-400 mt-0.5">
              Tokens live strictly inside <span className="font-mono text-zinc-300">key-keep</span> OS Keychain / Credential Manager (never exposed to agent prompts). Saved scopes apply automatically to <span className="font-mono text-cyan-300">/t oauth login</span>.
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={loadAll}
          className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs border border-zinc-700 bg-zinc-900 text-zinc-200 hover:border-cyan-500/50 cursor-pointer"
        >
          <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} /> Refresh Vault Status
        </button>
      </div>

      {/* Live OAuth 2.0 / OIDC Auto-Discovery Bar (RFC 8414 / OIDC / RFC 9728) */}
      <div className="rounded-xl border border-zinc-800 bg-zinc-900/50 p-3.5 space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-xs font-medium text-zinc-200">
            <Radar className="w-4 h-4 text-cyan-400" />
            Discover Any OAuth 2.0 / OIDC Provider
            <Pill tone="cyan">.well-known · RFC 8414 · RFC 9728</Pill>
          </div>
          <span className="text-[11px] text-zinc-500">
            Also available via <span className="font-mono text-cyan-300">/t oauth discover &lt;domain&gt; --save</span> &amp; MCP
          </span>
        </div>
        <div className="flex flex-wrap gap-2">
          <input
            value={discoverTarget}
            onChange={(e) => setDiscoverTarget(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                e.preventDefault()
                runDiscover(false)
              }
            }}
            placeholder="Domain or issuer URL (e.g. accounts.google.com, huggingface.co, gitlab.com, auth.example.com)"
            className="flex-1 min-w-[260px] rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-xs font-mono text-zinc-100 placeholder:text-zinc-500"
          />
          <input
            value={discoverSlug}
            onChange={(e) => setDiscoverSlug(e.target.value)}
            placeholder="Optional ID slug"
            className="w-40 rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-xs font-mono text-zinc-100 placeholder:text-zinc-500"
          />
          <button
            type="button"
            disabled={discovering || !discoverTarget.trim()}
            onClick={() => runDiscover(false)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs border border-cyan-500/50 bg-cyan-500/15 text-cyan-200 hover:bg-cyan-500/25 disabled:opacity-50 cursor-pointer"
          >
            <Radar className={`w-3.5 h-3.5 ${discovering ? 'animate-spin' : ''}`} /> Discover
          </button>
          <button
            type="button"
            disabled={discovering || !discoverTarget.trim()}
            onClick={() => runDiscover(true)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-cyan-500 text-zinc-950 hover:bg-cyan-400 disabled:opacity-50 cursor-pointer"
          >
            <Plus className="w-3.5 h-3.5" /> Discover &amp; Add
          </button>
        </div>
        {discovered && (
          <div className="rounded-lg border border-cyan-500/30 bg-zinc-950/80 p-3 text-xs space-y-1.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <span className="font-semibold text-zinc-100">{discovered.name}</span>
                <Pill tone="cyan">{discovered.provider_id}</Pill>
                {discovered.supports_pkce_s256 && <Pill tone="emerald">PKCE S256</Pill>}
                {discovered.supports_device_flow && <Pill tone="amber">Device Flow</Pill>}
                {discovered.saved && <Pill tone="emerald">Saved</Pill>}
              </div>
              <span className="text-[11px] font-mono text-zinc-500 truncate max-w-[360px]">{discovered.discovered_from}</span>
            </div>
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-1 text-[11px] font-mono text-zinc-400">
              <div className="truncate">auth: {discovered.authorization_url || '—'}</div>
              <div className="truncate">token: {discovered.token_url || '—'}</div>
            </div>
            <div className="text-[11px] text-zinc-400">
              Advertised scopes ({discovered.scopes_supported.length}):{' '}
              <span className="font-mono text-zinc-300">
                {discovered.scopes_supported.slice(0, 10).join(', ') || '(none advertised)'}
                {discovered.scopes_supported.length > 10 ? ` +${discovered.scopes_supported.length - 10} more` : ''}
              </span>
            </div>
          </div>
        )}
      </div>

      {/* Filter pills + search */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-1.5">
          <button
            type="button"
            onClick={() => setActiveCategory('all')}
            className={`px-2.5 py-1 rounded-lg text-xs border cursor-pointer transition ${
              activeCategory === 'all'
                ? 'bg-cyan-500/20 border-cyan-500/50 text-cyan-200 font-medium'
                : 'bg-zinc-900 border-zinc-800 text-zinc-400 hover:text-zinc-200'
            }`}
          >
            All ({providers.length})
          </button>
          {categories.map((cat) => {
            const count = providers.filter((p) => p.category === cat.id).length
            return (
              <button
                key={cat.id}
                type="button"
                onClick={() => setActiveCategory(cat.id)}
                className={`px-2.5 py-1 rounded-lg text-xs border cursor-pointer transition ${
                  activeCategory === cat.id
                    ? 'bg-cyan-500/20 border-cyan-500/50 text-cyan-200 font-medium'
                    : 'bg-zinc-900 border-zinc-800 text-zinc-400 hover:text-zinc-200'
                }`}
              >
                {cat.label} ({count})
              </button>
            )
          })}
        </div>

        <div className="relative w-64">
          <Search className="w-3.5 h-3.5 text-zinc-500 absolute left-2.5 top-1/2 -translate-y-1/2" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Filter providers or scopes..."
            className="w-full rounded-lg bg-zinc-900 border border-zinc-800 pl-8 pr-3 py-1.5 text-xs text-zinc-100 placeholder:text-zinc-500 focus:outline-none focus:border-cyan-500/60"
          />
        </div>
      </div>

      {/* Main split: Provider roster (left) + Scope configurator (right) */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        <div className="lg:col-span-5 space-y-2 max-h-[620px] overflow-y-auto pr-1">
          {filteredProviders.map((p) => {
            const conn = connections[p.id]
            const isSel = selected?.id === p.id
            return (
              <button
                key={p.id}
                type="button"
                onClick={() => setSelectedId(p.id)}
                className={`w-full text-left rounded-xl border p-3 transition cursor-pointer ${
                  isSel
                    ? 'border-cyan-500/60 bg-cyan-500/10'
                    : 'border-zinc-800 bg-zinc-900/50 hover:border-zinc-700 hover:bg-zinc-900'
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <div className="font-medium text-xs text-zinc-100 truncate">{p.name}</div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    {conn ? (
                      <Pill tone={conn.expired ? 'amber' : 'emerald'}>{conn.expired ? 'EXPIRED' : 'ACTIVE'}</Pill>
                    ) : (
                      <Pill tone="zinc">{p.default_flow.toUpperCase()}</Pill>
                    )}
                  </div>
                </div>
                <div className="flex items-center justify-between gap-2 mt-1.5 text-[11px] text-zinc-400">
                  <span className="font-mono text-zinc-500">{p.id}</span>
                  <span>
                    {(p.profile?.scopes ?? p.default_scopes).length} scopes
                    {p.profile?.customized ? ' · custom' : ''}
                  </span>
                </div>
              </button>
            )
          })}
          {!filteredProviders.length && (
            <div className="rounded-xl border border-zinc-800 bg-zinc-900/40 p-6 text-center text-xs text-zinc-500">
              No OAuth providers match &ldquo;{query}&rdquo;.
            </div>
          )}
        </div>

        <div className="lg:col-span-7">
          {selected ? (
            <div className="rounded-xl border border-zinc-800 bg-zinc-900/60 p-4 space-y-4">
              <div className="flex flex-wrap items-start justify-between gap-3 border-b border-zinc-800 pb-3">
                <div>
                  <div className="flex items-center gap-2">
                    <h3 className="text-sm font-semibold text-zinc-100">{selected.name}</h3>
                    <Pill tone="cyan">{selected.id}</Pill>
                    {connections[selected.id] ? (
                      <Pill tone={connections[selected.id].expired ? 'amber' : 'emerald'}>
                        {connections[selected.id].expired ? 'TOKEN EXPIRED' : 'VAULT CONNECTED'}
                      </Pill>
                    ) : (
                      <Pill tone="zinc">Not Connected</Pill>
                    )}
                  </div>
                  <p className="text-xs text-zinc-400 mt-1">{selected.notes}</p>
                </div>
                {selected.docs_url && (
                  <a
                    href={selected.docs_url}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1 text-[11px] text-cyan-300 hover:underline shrink-0"
                  >
                    OAuth Docs <ExternalLink className="w-3 h-3" />
                  </a>
                )}
              </div>

              {/* Public Client ID + Flow */}
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 text-xs">
                <div className="sm:col-span-2">
                  <label className="block text-zinc-400 mb-1">Public OAuth App Client ID (non-secret)</label>
                  <input
                    value={draftClientId}
                    onChange={(e) => setDraftClientId(e.target.value)}
                    placeholder={`Paste your ${selected.name} OAuth client_id`}
                    className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 font-mono text-zinc-100"
                  />
                </div>
                <div>
                  <label className="block text-zinc-400 mb-1">Flow</label>
                  <select
                    value={draftFlow}
                    onChange={(e) => setDraftFlow(e.target.value as 'auto' | 'device' | 'pkce')}
                    className="w-full rounded-lg bg-zinc-950 border border-zinc-800 px-2.5 py-1.5 text-zinc-100"
                  >
                    <option value="pkce">Loopback PKCE (RFC 7636)</option>
                    {selected.device_authorization_url && <option value="device">Device Flow (RFC 8628)</option>}
                    <option value="auto">Auto</option>
                  </select>
                </div>
              </div>

              {/* Interactive Scope Checkboxes */}
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium text-zinc-200 flex items-center gap-1.5">
                    {hasElevatedScope ? (
                      <ShieldAlert className="w-3.5 h-3.5 text-amber-400" />
                    ) : (
                      <ShieldCheck className="w-3.5 h-3.5 text-emerald-400" />
                    )}
                    Requested Scopes ({draftScopes.length})
                  </span>
                  <span className="text-[11px] text-zinc-500">
                    {hasElevatedScope ? 'Includes write/admin scope — review carefully' : 'Least-privilege read/identity only'}
                  </span>
                </div>

                {selected.available_scopes.length > 0 ? (
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                    {selected.available_scopes.map((opt) => {
                      const active = draftScopes.includes(opt.scope)
                      return (
                        <button
                          key={opt.scope}
                          type="button"
                          onClick={() => toggleScope(opt.scope)}
                          className={`text-left rounded-lg border p-2.5 transition cursor-pointer ${
                            active
                              ? 'border-cyan-500/50 bg-cyan-500/10'
                              : 'border-zinc-800 bg-zinc-950/60 hover:border-zinc-700'
                          }`}
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-xs font-medium text-zinc-100 flex items-center gap-1.5">
                              <span
                                className={`inline-flex items-center justify-center w-3.5 h-3.5 rounded border ${
                                  active ? 'bg-cyan-500 border-cyan-400 text-zinc-950' : 'border-zinc-600'
                                }`}
                              >
                                {active && <Check className="w-2.5 h-2.5" />}
                              </span>
                              {opt.label}
                            </span>
                            <Pill tone={accessTone(opt.access)}>{opt.access}</Pill>
                          </div>
                          <div className="text-[11px] font-mono text-zinc-400 mt-1 truncate">{opt.scope}</div>
                          <div className="text-[11px] text-zinc-500 mt-0.5">{opt.description}</div>
                        </button>
                      )
                    })}
                  </div>
                ) : (
                  <div className="text-xs text-zinc-500 rounded-lg border border-zinc-800 bg-zinc-950/50 p-3">
                    Permissions for {selected.name} are chosen directly on the provider&apos;s consent screen. You can still attach custom scopes below if needed.
                  </div>
                )}

                {/* Custom scope chip adder */}
                <div className="flex gap-2 pt-1">
                  <input
                    value={customScope}
                    onChange={(e) => setCustomScope(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault()
                        addCustomScope()
                      }
                    }}
                    placeholder="Add custom scope string..."
                    className="flex-1 rounded-lg bg-zinc-950 border border-zinc-800 px-3 py-1.5 text-xs font-mono text-zinc-100"
                  />
                  <button
                    type="button"
                    onClick={addCustomScope}
                    className="inline-flex items-center gap-1 px-3 py-1.5 rounded-lg text-xs border border-zinc-700 bg-zinc-900 text-zinc-200 hover:border-cyan-500/50 cursor-pointer"
                  >
                    <Plus className="w-3.5 h-3.5" /> Add
                  </button>
                </div>

                {/* Extra custom scopes not in preset list */}
                {draftScopes.filter((s) => !selected.available_scopes.some((a) => a.scope === s)).length > 0 && (
                  <div className="flex flex-wrap gap-1.5 pt-1">
                    {draftScopes
                      .filter((s) => !selected.available_scopes.some((a) => a.scope === s))
                      .map((extra) => (
                        <button
                          key={extra}
                          type="button"
                          onClick={() => toggleScope(extra)}
                          className="px-2 py-0.5 rounded-md text-[11px] font-mono bg-amber-500/15 border border-amber-500/40 text-amber-200 cursor-pointer"
                          title="Click to remove custom scope"
                        >
                          {extra} ×
                        </button>
                      ))}
                  </div>
                )}
              </div>

              {/* Save / Reset / Copy CLI command / Vault actions */}
              <div className="flex flex-wrap items-center justify-between gap-2 pt-3 border-t border-zinc-800">
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={saving}
                    onClick={saveProfile}
                    className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-lg text-xs font-medium bg-cyan-500 text-zinc-950 hover:bg-cyan-400 disabled:opacity-50 cursor-pointer"
                  >
                    <Save className="w-3.5 h-3.5" /> Save Scopes &amp; Profile
                  </button>
                  <button
                    type="button"
                    disabled={saving}
                    onClick={resetProfile}
                    className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs border border-zinc-700 text-zinc-300 hover:border-zinc-500 cursor-pointer"
                  >
                    <RotateCcw className="w-3.5 h-3.5" /> Defaults
                  </button>
                </div>

                {connections[selected.id] && (
                  <div className="flex items-center gap-2">
                    {connections[selected.id].has_refresh_token && (
                      <button
                        type="button"
                        onClick={() => refreshConnection(selected.id)}
                        className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs border border-emerald-500/40 bg-emerald-500/10 text-emerald-200 cursor-pointer"
                      >
                        <RefreshCw className="w-3.5 h-3.5" /> Refresh Token
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={() => logoutConnection(selected.id)}
                      className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs border border-rose-500/40 bg-rose-500/10 text-rose-200 cursor-pointer"
                    >
                      <LogOut className="w-3.5 h-3.5" /> Disconnect
                    </button>
                  </div>
                )}
              </div>

              {/* Ready-to-run /t oauth command */}
              <div className="rounded-lg border border-zinc-800 bg-zinc-950 p-2.5 flex items-center justify-between gap-2">
                <code className="text-[11px] font-mono text-cyan-300 truncate">{loginCmd}</code>
                <button
                  type="button"
                  onClick={() => copyText(`oauth-${selected.id}`, loginCmd)}
                  className="inline-flex items-center gap-1 px-2 py-1 rounded text-[11px] border border-zinc-700 text-zinc-300 hover:border-cyan-500/50 cursor-pointer shrink-0"
                >
                  {copiedId === `oauth-${selected.id}` ? <Check className="w-3 h-3 text-emerald-400" /> : <Copy className="w-3 h-3" />}
                  {copiedId === `oauth-${selected.id}` ? 'Copied' : 'Copy /t cmd'}
                </button>
              </div>
            </div>
          ) : null}
        </div>
      </div>

      {/* Honest Non-OAuth Platforms reference card */}
      {nonOAuth.length > 0 && (
        <div className="rounded-xl border border-zinc-800 bg-zinc-900/40 p-4 space-y-2.5">
          <div className="text-xs font-semibold text-zinc-200">
            Platforms Using Non-Standard / Aggregator Auth (Stored Safely in <span className="font-mono text-cyan-300">key-keep</span>)
          </div>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
            {nonOAuth.map((item) => (
              <div key={item.id} className="rounded-lg border border-zinc-800/80 bg-zinc-950/60 p-3">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-medium text-zinc-100">{item.name}</span>
                  <Pill tone="amber">{item.auth_kind}</Pill>
                </div>
                <p className="text-[11px] text-zinc-400 mt-1 leading-relaxed">{item.guidance}</p>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  )
}
