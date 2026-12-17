import { formatDocNumber } from '../../format'
import type { HudOrigin } from '../documents/useOpenDocument'

/** Router state a split review is opened with: the view that started it, and, when that was a
 * document HUD, the view the HUD itself was opened from. */
export type SplitOrigin = HudOrigin & {
  hudFrom?: string
  /** Opened from a triage row with several held PDFs: after each one, open the next held PDF of
   * this bundle (key). */
  sequence?: { bundle: string }
}

const BASE = 'http://origin.invalid'

/** Only an in-app path ever counts as an origin, never a full URL or a protocol-relative one. */
export function appPath(value: unknown): string | null {
  if (typeof value !== 'string' || !value.startsWith('/') || value.startsWith('//')) return null
  if (value.includes('\\')) return null
  try {
    return new URL(value, BASE).origin === BASE ? value : null
  } catch {
    return null
  }
}

export function pathnameOf(path: string): string {
  return new URL(path, BASE).pathname
}

export function isHudPath(path: string, docId?: number): boolean {
  const match = /^\/document\/(\d+)\/?$/.exec(pathnameOf(path))
  return match !== null && (docId === undefined || Number(match[1]) === docId)
}

/** The path without a `doc=` parameter that points at `docId`. */
export function withoutDoc(path: string, docId: number): string {
  const url = new URL(path, BASE)
  if (url.searchParams.get('doc') === String(docId)) url.searchParams.delete('doc')
  return url.pathname + url.search + url.hash
}

/** The triage feed filters an origin path carries. */
export function searchOf(path: string): URLSearchParams {
  return new URL(path, BASE).searchParams
}

/** What a breadcrumb leading to `path` says. */
export function crumbLabel(path: string): string {
  const name = pathnameOf(path)
  const hud = /^\/document\/(\d+)/.exec(name)
  if (hud) return `${formatDocNumber(Number(hud[1]))} ›`
  const kase = /^\/cases\/([^/]+)/.exec(name)
  if (kase?.[1]) {
    let id = kase[1]
    try {
      id = decodeURIComponent(id)
    } catch {
      // A malformed escape keeps the raw segment.
    }
    return `${id} ›`
  }
  if (name === '/triage') return 'Triage ›'
  return 'Back ›'
}
