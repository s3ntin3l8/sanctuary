import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams } from 'react-router'

import {
  fetchHeldDocIds,
  filtersFromParams,
  slicingBase,
  useKeepDocumentWhole,
  useStartDocumentSlicing,
  useSlicing,
  useSlicingConfirm,
  useSlicingRetry,
  type SliceScope,
} from '../../api/triage'
import { formatDocNumber } from '../../format'
import { Badge } from '../../ui/Badge'
import { Button } from '../../ui/Button'
import { ConfirmDialog } from '../../ui/ConfirmDialog'
import { Icon } from '../../ui/Icon'
import { QueryState } from '../../ui/QueryState'
import { useToast } from '../../ui/toast'
import { PageViewer } from './PageViewer'
import { KIND_LABELS, type Kind, planParts } from './kinds'
import { appPath, crumbLabel, isHudPath, searchOf, type SplitOrigin, withoutDoc } from './origin'

type ConfirmBody = Parameters<ReturnType<typeof useSlicingConfirm>['mutate']>[0]

/** Decide where a multi-page PDF (a scanned batch, or a document that came by email) splits
 * into documents, and whether each new part is a letter of its own, a letter the covering
 * letter above forwards, or an attachment of the letter before it. */
export function SlicingPage() {
  const params = useParams()
  // Each review starts clean: moving on to the next held PDF reuses this route.
  return <SlicingReview key={params.docId ?? `batch-${params.batchId}`} />
}

function SlicingReview() {
  const params = useParams()
  const scope: SliceScope =
    params.docId !== undefined
      ? { kind: 'document', id: Number(params.docId) }
      : { kind: 'batch', id: Number(params.batchId) }
  const query = useSlicing(scope)
  const confirm = useSlicingConfirm(scope)
  const retry = useSlicingRetry(scope)
  const keep = useKeepDocumentWhole()
  const toast = useToast()
  const [cuts, setCuts] = useState<Map<number, Kind> | null>(null)
  // null = the pages the server marked blank; edited once the user toggles a page.
  const [discarded, setDiscarded] = useState<Set<number> | null>(null)
  const [cursor, setCursor] = useState(1)
  const [viewing, setViewing] = useState<number | null>(null)
  // A split refused only because fields were edited by hand, waiting for the user's answer.
  const [refused, setRefused] = useState<{ body: ConfirmBody; detail: string } | null>(null)
  const view = query.data
  // A split of a document goes back to the view that started it (router state, set by the Split
  // button); without one the HUD is the way back and a finished split ends in triage.
  const navigate = useNavigate()
  const state = useLocation().state as SplitOrigin | null
  const origin = scope.kind === 'document' ? appPath(state?.from) : null
  const hudFrom = appPath(state?.hudFrom)
  const backTo = scope.kind === 'document' ? (origin ?? `/document/${scope.id}`) : '/triage'
  // A HUD the user came from keeps its own way back.
  const backState = isHudPath(backTo) && hudFrom ? ({ from: hudFrom } satisfies SplitOrigin) : null
  // The split deletes the document: never return to its HUD or to a `doc=` pointing at it.
  const afterSplit =
    scope.kind === 'document'
      ? withoutDoc(
          origin !== null && !isHudPath(origin, scope.id) ? origin : (hudFrom ?? '/triage'),
          scope.id,
        )
      : '/triage'
  // Leaving (Escape, breadcrumb) or unmounting ends the sequence: a lookup still in flight must
  // not pull the user into the next review afterwards.
  const active = useRef(true)
  const [advancing, setAdvancing] = useState(false)
  useEffect(() => {
    active.current = true
    return () => {
      active.current = false
    }
  }, [])
  const leaveBack = () => {
    active.current = false
    navigate(backTo, { state: backState })
  }

  // Opened from a triage row with several held PDFs: after this one is decided, the next held PDF
  // of the same email (read from the server now, not from a list taken at the start) is next.
  const queryClient = useQueryClient()
  const startNext = useStartDocumentSlicing()
  const sequence = scope.kind === 'document' && origin !== null ? state?.sequence : undefined
  async function proceed(leave: () => void) {
    if (!sequence || scope.kind !== 'document') return leave()
    setAdvancing(true)
    try {
      const next = (
        await queryClient.fetchQuery({
          queryKey: ['triage', 'held', sequence.bundle, origin],
          queryFn: () =>
            fetchHeldDocIds(filtersFromParams(searchOf(origin ?? '/triage')), sequence.bundle),
          staleTime: 0,
        })
      ).find((id) => id !== scope.id)
      if (!active.current) return
      if (next === undefined) return leave()
      await startNext.mutateAsync(next)
      if (!active.current) return
      navigate(`/document/${next}/slice`, { state })
    } catch (e) {
      if (!active.current) return
      toast(e instanceof Error ? e.message : 'Could not open the next split review', 'error')
      leave()
    } finally {
      if (active.current) setAdvancing(false)
    }
  }

  useEffect(() => {
    document.title = 'Slicing review | The Sanctuary'
  }, [])
  // A held PDF opened by a plain link (the processing queue) has no proposal yet: start it, once.
  const begin = useStartDocumentSlicing()
  const begun = useRef(false)
  const notStarted = scope.kind === 'document' && view?.status === 'not_started'
  function beginSplit() {
    begin.mutateAsync(scope.id).then(
      (started) => queryClient.setQueryData(['slicing', scope.kind, scope.id], started),
      () => {}, // shown from begin.error
    )
  }
  useEffect(() => {
    if (!notStarted || begun.current) return
    begun.current = true
    beginSplit()
    // eslint-disable-next-line react-hooks/exhaustive-deps -- only the status may start a proposal
  }, [notStarted])
  // A proposal's page is where the new part starts; a cut is stored as the page it follows.
  // A low-confidence proposal stays visible at its gap but starts uncut: the AI is
  // asked about every boundary, so the unsure ones are mostly continuation pages.
  const activeCuts: Map<number, Kind> =
    cuts ??
    new Map(
      view?.proposed_cuts.filter((c) => c.confidence !== 'low').map((c) => [c.page - 1, c.kind]) ??
        [],
    )
  const activeDiscarded: Set<number> =
    discarded ?? new Set(view?.pages.filter((p) => p.blank).map((p) => p.page) ?? [])

  function submit() {
    send({
      cuts: [...activeCuts].sort(([a], [b]) => a - b).map(([page, kind]) => ({ page, kind })),
      discard: [...activeDiscarded].sort((a, b) => a - b),
      discard_edits: false,
    })
  }

  function send(body: ConfirmBody) {
    confirm.mutate(body, {
      onSuccess: (r) => {
        toast(`${r.document_ids.length} document(s) queued`)
        void proceed(() => navigate(afterSplit))
      },
      onError: (e) => {
        if (e.code === 'has_user_edits') setRefused({ body, detail: e.message })
        else toast(e.message, 'error')
      },
    })
  }

  function toggle(after: number) {
    setCuts((prev) => {
      const next = new Map(prev ?? activeCuts)
      if (next.has(after)) next.delete(after)
      else next.set(after, 'attachment')
      return next
    })
  }

  function toggleDiscard(page: number) {
    setDiscarded((prev) => {
      const next = new Set(prev ?? activeDiscarded)
      if (next.has(page)) next.delete(page)
      else next.add(page)
      return next
    })
  }

  function setKind(after: number, kind: Kind) {
    setCuts((prev) => {
      // Choosing a kind on a gap that isn't cut yet cuts it.
      const next = new Map(prev ?? activeCuts)
      next.set(after, kind)
      return next
    })
  }

  useEffect(() => {
    if (!view || view.status !== 'ready') return
    const onKey = (e: KeyboardEvent) => {
      // The dialog owns the keyboard: Enter must not re-send, c/d/l/f/a must not change cuts.
      if (refused !== null) return
      if (e.target instanceof HTMLInputElement) return
      if (viewing !== null) {
        // The viewer owns the keyboard: Esc closes it, not the page; Enter never confirms.
        const k = e.key.toLowerCase()
        if (e.key === 'ArrowLeft') setViewing(Math.max(viewing - 1, 1))
        else if (e.key === 'ArrowRight') setViewing(Math.min(viewing + 1, view.page_count))
        else if (e.key === 'Escape') setViewing(null)
        else if (k === 'd') toggleDiscard(viewing)
        else if (viewing > 1 && k === 'c') toggle(viewing - 1)
        else if (viewing > 1 && k === 'l') setKind(viewing - 1, 'letter')
        else if (viewing > 1 && k === 'f') setKind(viewing - 1, 'forwarded')
        else if (viewing > 1 && k === 'a') setKind(viewing - 1, 'attachment')
        return
      }
      if (e.key === ' ' || e.key.toLowerCase() === 'o') {
        e.preventDefault()
        setViewing(cursor)
      }
      if (e.key === 'ArrowDown') setCursor((c) => Math.min(c + 1, view.page_count - 1))
      else if (e.key === 'ArrowUp') setCursor((c) => Math.max(c - 1, 1))
      else if (e.key.toLowerCase() === 'c') toggle(cursor)
      else if (e.key.toLowerCase() === 'l') setKind(cursor, 'letter')
      else if (e.key.toLowerCase() === 'f') setKind(cursor, 'forwarded')
      else if (e.key.toLowerCase() === 'a') setKind(cursor, 'attachment')
      else if (e.key.toLowerCase() === 'd') toggleDiscard(cursor + 1)
      else if (e.key === 'Enter' && !confirm.isPending && !advancing) submit()
      else if (e.key === 'Escape') leaveBack()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  })

  if (!view)
    return (
      <div className="p-6">
        <QueryState error={query.error} pending={query.isPending} />
      </div>
    )
  const sorted = [...activeCuts.keys()].sort((a, b) => a - b)
  const parts = planParts(
    view.pages.map((p) => p.page),
    activeCuts,
    activeDiscarded,
  )
  const partCount = parts.length
  const letterCount = parts.filter((p) => p.kind === 'letter').length
  // Indentation of everything belonging to the part that holds `page`.
  const indentOf = (page: number) => ({
    marginLeft: (parts.find((p) => page > p.after && page <= p.end)?.level ?? 0) * 24,
  })

  return (
    <div className="flex min-h-full flex-col">
      <header className="flex items-center gap-4 border-b border-line bg-panel px-6 py-4">
        <div>
          <Link
            to={backTo}
            state={backState}
            className="font-mono text-[11px] text-muted hover:underline"
          >
            {crumbLabel(backTo)}
          </Link>
          <h1 className="font-display text-[22px] font-extrabold tracking-tight">
            {scope.kind === 'document'
              ? `Split ${formatDocNumber(scope.id)}`
              : `Slice scan #${scope.id}`}
          </h1>
          <p className="font-mono text-[11px] text-muted">
            {view.subject ?? 'scan'} · {view.page_count} pages · {partCount} document
            {partCount === 1 ? '' : 's'} · {letterCount} letter{letterCount === 1 ? '' : 's'}
            {activeDiscarded.size > 0 && ` · ${activeDiscarded.size} discarded`}
          </p>
        </div>
        <div className="ml-auto flex items-center gap-2">
          {scope.kind === 'document' && view.held_for_split && (
            <Button
              variant="secondary"
              disabled={confirm.isPending || keep.isPending || advancing}
              title="Keep this PDF as one document; the email's processing continues"
              onClick={() =>
                keep.mutate(scope.id, {
                  onSuccess: () => void proceed(leaveBack),
                  onError: (e) => toast(e.message, 'error'),
                })
              }
            >
              <Icon name="check" size={16} /> Keep as one
            </Button>
          )}
          {view.status === 'ready' && (
            <>
              <Button
                variant="secondary"
                disabled={activeCuts.size === 0}
                title={
                  activeCuts.size === 0
                    ? 'No cuts — Confirm keeps the scan as one document'
                    : 'Remove every cut and keep the scan as one document'
                }
                onClick={() => setCuts(new Map())}
              >
                Clear all cuts
              </Button>
              <Button
                variant="secondary"
                title="Discard your edits and go back to the saved proposal"
                onClick={() => {
                  setCuts(null)
                  setDiscarded(null)
                }}
              >
                Reset to proposal
              </Button>
              <Button
                variant="secondary"
                title="Read the pages again and compute a fresh proposal on the server"
                disabled={retry.isPending}
                onClick={() =>
                  retry.mutate(undefined, { onError: (e) => toast(e.message, 'error') })
                }
              >
                <Icon name="replay" size={16} /> Re-run proposal
              </Button>
              <Button
                disabled={confirm.isPending || keep.isPending || advancing || partCount === 0}
                title={partCount === 0 ? 'Every page is discarded' : undefined}
                onClick={submit}
              >
                Confirm <kbd className="ml-1 font-mono text-[9px] opacity-70">↵</kbd>
              </Button>
            </>
          )}
          {view.status === 'failed' && (
            <Button
              disabled={retry.isPending}
              onClick={() => retry.mutate(undefined, { onError: (e) => toast(e.message, 'error') })}
            >
              <Icon name="replay" size={16} /> Retry preparation
            </Button>
          )}
        </div>
      </header>

      <div className="px-6 py-4">
        {view.status === 'preparing' && (
          <div className="space-y-2">
            <p className="flex items-center gap-2 text-[12px] text-muted">
              <Icon name="hourglass_top" size={16} className="text-warning" />
              {view.progress_phase === 'ai'
                ? 'Asking the model where one letter ends and the next begins…'
                : view.progress_done && view.progress_total
                  ? `Reading page ${view.progress_done} of ${view.progress_total}…`
                  : 'Preparing page previews and a split proposal…'}
            </p>
            {view.progress_total ? (
              <div
                role="progressbar"
                aria-valuenow={view.progress_done ?? 0}
                aria-valuemax={view.progress_total}
                className="h-1 w-64 overflow-hidden rounded-full bg-line2"
              >
                <div
                  className="h-full bg-accent transition-[width] duration-500"
                  style={{
                    width: `${Math.round(((view.progress_done ?? 0) / view.progress_total) * 100)}%`,
                  }}
                />
              </div>
            ) : null}
          </div>
        )}
        {view.status === 'failed' && (
          <p
            role="alert"
            className="rounded-xl border border-danger/40 bg-danger/10 px-4 py-3 text-[12px] text-danger"
          >
            Preparation failed. {view.error}
          </p>
        )}
        {view.status === 'not_started' &&
          (begin.error ? (
            <div role="alert" className="space-y-2 text-[12px] text-danger">
              <p>Could not start the split proposal. {begin.error.message}</p>
              <Button variant="secondary" disabled={begin.isPending} onClick={beginSplit}>
                <Icon name="replay" size={16} /> Try again
              </Button>
            </div>
          ) : (
            <p className="text-[12px] text-muted">Starting the split proposal…</p>
          ))}
        {view.status === 'done' && (
          <p className="text-[12px] text-muted">
            This scan has already been sliced.{' '}
            <Link to="/triage" className="text-tealink hover:underline">
              Back to triage
            </Link>
            .
          </p>
        )}
        {view.status === 'ready' && (
          <>
            {(view.ai_failed ?? 0) > 0 && (
              <p
                role="status"
                className="mb-3 rounded-xl border border-warning/40 bg-warning/10 px-4 py-3 text-[12px] text-ink"
              >
                The AI could not check {view.ai_failed} page break
                {view.ai_failed === 1 ? '' : 's'}. Check {view.ai_failed === 1 ? 'it' : 'them'}{' '}
                yourself or run the proposal again.
              </p>
            )}
            {view.suggested_by_agent && (
              <p
                role="note"
                className="mb-3 flex items-center gap-2 rounded-xl border border-warning/40 bg-warning/10 px-4 py-2 text-[12px]"
              >
                <Icon name="smart_toy" size={16} className="text-warning" />
                These cuts were suggested by an agent. Check them before you confirm.
              </p>
            )}
            <p className="mb-3 text-[11px] text-muted">
              Click a gutter (or press <kbd className="font-mono">C</kbd> on the highlighted one) to
              split after that page, then mark the new part as a <b>new letter</b>, a{' '}
              <b>forwarded letter</b> or an <b>attachment</b> of the letter above (
              <kbd className="font-mono">L</kbd> / <kbd className="font-mono">F</kbd> /{' '}
              <kbd className="font-mono">A</kbd>). Forwarded letter: passed on by the letter above,
              for example what the court sends you from the other side. ↑↓ moves the highlight,{' '}
              <kbd className="font-mono">Space</kbd> opens the page,{' '}
              <kbd className="font-mono">D</kbd> discards the page below the highlight (it ends up
              in no document), ↵ confirms, Esc leaves.
            </p>
            <ol className="space-y-1">
              {view.pages.map((p, i) => {
                const after = p.page
                const cutKind = activeCuts.get(after)
                const isCut = cutKind !== undefined
                const proposed = view.proposed_cuts.find((c) => c.page - 1 === after)
                const isDiscarded = activeDiscarded.has(p.page)
                return (
                  <li key={p.page}>
                    <div
                      style={indentOf(p.page)}
                      className={`flex gap-3 rounded-xl border border-line bg-card p-2 ${isDiscarded ? 'opacity-50' : ''}`}
                    >
                      <button
                        type="button"
                        aria-label={`Open page ${p.page}`}
                        onClick={() => {
                          setCursor(Math.min(p.page, view.page_count - 1))
                          setViewing(p.page)
                        }}
                        className="relative h-28 w-20 shrink-0 cursor-zoom-in overflow-hidden rounded-md border border-line2 bg-panel2 hover:border-accent"
                      >
                        {p.has_thumbnail ? (
                          <img
                            src={`${slicingBase(scope)}/thumb/${p.page}`}
                            alt={`Page ${p.page}`}
                            className="h-full w-full object-cover"
                            loading="lazy"
                          />
                        ) : (
                          <span className="flex h-full items-center justify-center font-mono text-[10px] text-muted">
                            p. {p.page}
                          </span>
                        )}
                        {isDiscarded && (
                          <span className="absolute inset-0 flex items-center justify-center bg-bg/60 font-mono text-[10px] text-danger line-through">
                            discarded
                          </span>
                        )}
                      </button>
                      <div className="min-w-0 flex-1 text-[11px]">
                        <div className="flex items-center gap-2 font-mono text-[10px] text-muted">
                          Page {p.page}
                          {p.blank && <Badge tone="warning">blank?</Badge>}
                        </div>
                        <p className="line-clamp-2 text-ink2" title={p.text_head}>
                          <span className="font-mono text-[9px] text-muted uppercase">starts </span>
                          {p.text_head}
                        </p>
                        <p className="mt-1 line-clamp-1 text-muted" title={p.text_tail}>
                          <span className="font-mono text-[9px] uppercase">ends </span>…
                          {p.text_tail}
                        </p>
                        <button
                          type="button"
                          aria-pressed={isDiscarded}
                          aria-label={`${isDiscarded ? 'Keep' : 'Discard'} page ${p.page}`}
                          onClick={() => toggleDiscard(p.page)}
                          className={`mt-1 flex items-center gap-1 rounded-md border px-2 py-0.5 text-[10.5px] ${isDiscarded ? 'border-danger/50 text-danger' : 'border-line3 text-muted hover:text-ink'}`}
                        >
                          <Icon name={isDiscarded ? 'undo' : 'delete'} size={13} />{' '}
                          {isDiscarded ? 'Keep page' : 'Discard page'}
                        </button>
                      </div>
                    </div>
                    {i < view.pages.length - 1 && (
                      <div className="my-1 flex items-center gap-1" style={indentOf(after + 1)}>
                        <button
                          type="button"
                          onClick={() => {
                            setCursor(after)
                            toggle(after)
                          }}
                          aria-pressed={isCut}
                          aria-label={`Split after page ${after}`}
                          className={`flex min-w-0 flex-1 items-center gap-2 rounded-md border px-3 py-1 text-[10.5px] ${isCut ? 'border-accent bg-accent/12 text-ink' : cursor === after ? 'border-line3 text-muted' : 'border-transparent text-muted2 hover:border-line3'}`}
                        >
                          <Icon name="content_cut" size={13} />{' '}
                          {isCut
                            ? `Part ${sorted.indexOf(after) + 2} starts on page ${after + 1}`
                            : 'continue'}
                          {proposed && (
                            <Badge
                              tone={
                                proposed.confidence === 'high'
                                  ? 'success'
                                  : proposed.confidence === 'low'
                                    ? 'danger'
                                    : 'warning'
                              }
                            >
                              AI {proposed.confidence ?? 'proposed'}
                            </Badge>
                          )}
                          {proposed?.notes && (
                            <span className="truncate text-muted">{proposed.notes}</span>
                          )}
                        </button>
                        {isCut && (
                          <div
                            role="group"
                            aria-label={`Part ${sorted.indexOf(after) + 2} is`}
                            className="flex shrink-0"
                          >
                            {KIND_LABELS.map(([k, label]) => (
                              <button
                                key={k}
                                type="button"
                                aria-pressed={cutKind === k}
                                onClick={() => {
                                  setCursor(after)
                                  setKind(after, k)
                                }}
                                className={`border px-2 py-1 text-[10.5px] first:rounded-l-md last:rounded-r-md ${cutKind === k ? 'border-accent bg-accent/12 text-ink' : 'border-line3 text-muted hover:text-ink'}`}
                              >
                                {label}
                              </button>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                  </li>
                )
              })}
            </ol>
          </>
        )}
      </div>
      {viewing !== null && view.status === 'ready' && (
        <PageViewer
          base={slicingBase(scope)}
          page={viewing}
          pages={view.pages}
          cuts={activeCuts}
          discarded={activeDiscarded}
          onToggleDiscard={toggleDiscard}
          onPage={setViewing}
          onClose={() => setViewing(null)}
          onToggleCut={toggle}
          onSetKind={setKind}
        />
      )}
      <ConfirmDialog
        open={refused !== null}
        onClose={() => setRefused(null)}
        onConfirm={() => {
          if (!refused) return
          setRefused(null)
          send({ ...refused.body, discard_edits: true })
        }}
        title="Your edits will be lost"
        body={`${refused?.detail}. These edits will be lost because the parts are read anew.`}
        label="Split anyway"
        danger
      />
    </div>
  )
}
