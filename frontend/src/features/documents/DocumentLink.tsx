import type { ReactNode } from 'react'
import { Link, useLocation } from 'react-router'
import type { HudOrigin } from './useOpenDocument'

/** A link to the document HUD that remembers the current view as the way back. */
export function DocumentLink({
  id,
  hash,
  className,
  title,
  onClick,
  children,
}: {
  id: number | string
  /** Fragment without the `#`, e.g. `p=<passage>`. */
  hash?: string
  className?: string
  title?: string
  onClick?: () => void
  children: ReactNode
}) {
  const { pathname, search, hash: currentHash, state: current } = useLocation()
  // Opened from inside a document: keep that document's own way back.
  const state: HudOrigin = {
    // On a document the hash is the focused passage; keep it for the way back.
    from: pathname + search + (pathname.startsWith('/document/') ? currentHash : ''),
    back: pathname.startsWith('/document/')
      ? ((current as HudOrigin | null) ?? undefined)
      : undefined,
  }
  return (
    <Link
      to={{ pathname: `/document/${id}`, hash: hash ? `#${hash}` : undefined }}
      state={state}
      className={className}
      title={title}
      onClick={onClick}
    >
      {children}
    </Link>
  )
}
