import React, { useEffect, useState } from 'react'
import { AlertTriangle, X } from 'lucide-react'

export function Pill({
  tone,
  children,
}: {
  tone: 'emerald' | 'cyan' | 'amber' | 'rose' | 'violet' | 'zinc'
  children: React.ReactNode
}) {
  const map: Record<string, string> = {
    emerald: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30',
    cyan: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30',
    amber: 'bg-amber-500/15 text-amber-300 border-amber-500/30',
    rose: 'bg-rose-500/15 text-rose-300 border-rose-500/30',
    violet: 'bg-violet-500/15 text-violet-300 border-violet-500/30',
    zinc: 'bg-zinc-800 text-zinc-300 border-zinc-700',
  }
  return (
    <span className={`inline-flex items-center gap-1 px-2 py-0.5 text-[11px] font-medium rounded-full border ${map[tone]}`}>
      {children}
    </span>
  )
}

export function ModalOverlay({
  title,
  subtitle,
  onClose,
  hasUnsavedChanges = false,
  onSave,
  maxWidth = 'max-w-xl',
  children,
}: {
  title: string
  subtitle?: string
  onClose: () => void
  hasUnsavedChanges?: boolean
  onSave?: () => Promise<void> | void
  maxWidth?: string
  children: React.ReactNode
}) {
  const [confirmDiscard, setConfirmDiscard] = useState(false)

  const requestClose = () => {
    if (hasUnsavedChanges) setConfirmDiscard(true)
    else onClose()
  }

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault()
        requestClose()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  })

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 backdrop-blur-xs p-4"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) requestClose()
      }}
    >
      <div
        className={`relative w-full ${maxWidth} max-h-[88vh] flex flex-col rounded-xl border border-zinc-800 bg-zinc-900 shadow-2xl overflow-hidden`}
        onMouseDown={(e) => e.stopPropagation()}
      >
        <div className="flex items-start justify-between gap-4 px-5 py-4 border-b border-zinc-800">
          <div>
            <h3 className="text-sm font-semibold text-zinc-100">{title}</h3>
            {subtitle && <p className="text-xs text-zinc-400 mt-0.5">{subtitle}</p>}
          </div>
          <button
            type="button"
            onClick={requestClose}
            className="p-1 rounded-lg text-zinc-400 hover:text-zinc-100 hover:bg-zinc-800 cursor-pointer"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
        <div className="overflow-y-auto p-5 flex-1">{children}</div>
        {confirmDiscard && (
          <div className="absolute inset-0 z-10 flex items-center justify-center bg-black/75 p-4">
            <div className="w-full max-w-sm rounded-xl border border-amber-500/40 bg-zinc-900 p-4 space-y-3">
              <div className="flex items-center gap-2 text-amber-300 font-semibold text-sm">
                <AlertTriangle className="w-4 h-4" /> Unsaved changes
              </div>
              <p className="text-xs text-zinc-300">Save your changes before closing?</p>
              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setConfirmDiscard(false)}
                  className="px-3 py-1.5 rounded text-xs text-zinc-300 hover:bg-zinc-800 cursor-pointer"
                >
                  Keep editing
                </button>
                <button
                  type="button"
                  onClick={onClose}
                  className="px-3 py-1.5 rounded text-xs bg-rose-500/20 text-rose-300 cursor-pointer"
                >
                  Discard
                </button>
                {onSave && (
                  <button
                    type="button"
                    onClick={async () => {
                      await onSave()
                      onClose()
                    }}
                    className="px-3 py-1.5 rounded text-xs font-medium bg-cyan-400 text-zinc-950 cursor-pointer"
                  >
                    Save &amp; Close
                  </button>
                )}
              </div>
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
