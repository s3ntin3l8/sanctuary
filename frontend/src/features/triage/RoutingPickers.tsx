import { useQueryClient } from '@tanstack/react-query'
import { type ReactNode, useState } from 'react'

import type { Schemas } from '../../api/client'
import { type TriageBundle, useConfirmBundle } from '../../api/triage'
import { Badge, type Tone } from '../../ui/Badge'
import { Icon } from '../../ui/Icon'
import { CasePicker } from './CasePicker'
import { useToast } from '../../ui/toast'

/** What the triage inbox hands the document review so its case/proceeding cards can route. */
export type Routing = {
  bundle: TriageBundle
  cases: Schemas['PickerCase'][]
  proceedings: Schemas['PickerProceeding'][]
}

export const CONFIDENCE_TONE: Record<string, Tone> = {
  high: 'success',
  medium: 'warning',
  low: 'danger',
}

/** What a proceeding pick did, from the response: one document, or n of m of the bundle. */
function proceedingToast(p: Schemas['ConfirmedProceeding']): string {
  const az = p.az_court ?? 'the proceeding'
  if (p.scope === 'document') return `This document filed under ${az}`
  const kept = p.kept_own > 0 ? `, ${p.kept_own} kept their own` : ''
  return `${p.filed} of ${p.total} documents filed under ${az}${kept}`
}

const CARD_LABEL = 'mb-1.5 text-[8px] font-bold tracking-[.1em] text-muted2 uppercase'

/** Case and proceeding cards; the case picker re-routes the whole bundle, the proceeding picker one document or the whole bundle. */
export function RoutingCards({
  review,
  routing,
}: {
  review: Schemas['DocumentReview']
  routing: Routing
}) {
  const { bundle, cases, proceedings } = routing
  const confirm = useConfirmBundle()
  const queryClient = useQueryClient()
  const toast = useToast()
  const [open, setOpen] = useState<'case' | 'proceeding' | null>(null)
  const [scope, setScope] = useState<'document' | 'bundle'>('bundle')
  // With one document there is nothing to choose between.
  const canScope = bundle.batch_id !== null && bundle.documents.length > 1
  const caseId = review.case?.id ?? null
  const suggested = bundle.suggestion?.case_id ?? null
  const confidence = bundle.sub_groups[0]?.case_confidence ?? null
  const reserveSub = review.case !== null || review.proceeding !== null
  const procOptions = proceedings.filter((p) => p.case_id === caseId)

  function route(
    nextCase: string,
    nextProceeding: number | null,
    created?: { id: string; title: string },
    documentId: number | null = null,
  ) {
    setOpen(null)
    confirm.mutate(
      {
        key: bundle.key,
        action: 'assign_case',
        batch_id: bundle.batch_id,
        doc_id: bundle.batch_id === null ? bundle.lead_doc_id : null,
        case_id: created ? null : nextCase,
        new_case_id: created?.id ?? null,
        new_case_title: created?.title ?? null,
        proceeding_id: nextProceeding,
        document_id: documentId,
      },
      {
        onSuccess: (r) => {
          queryClient.invalidateQueries({ queryKey: ['document'] })
          toast(
            r.proceeding
              ? proceedingToast(r.proceeding)
              : r.case.action === 'created'
                ? `Case ${r.case.id} created`
                : `Assigned to ${r.case.id}`,
          )
        },
        onError: (e) => toast(e.message, 'error'),
      },
    )
  }

  /** The document a proceeding pick applies to, or null for the whole bundle. */
  function pickedDocument(): number | null {
    return canScope && scope === 'document' ? review.id : null
  }

  return (
    <div className="grid grid-cols-2 gap-2.5">
      <div className="relative">
        <PickerCard
          label="Case"
          ariaLabel="Change case"
          expanded={open === 'case'}
          disabled={confirm.isPending}
          onClick={() => setOpen(open === 'case' ? null : 'case')}
          sub={review.case?.title}
          reserveSub={reserveSub}
        >
          {review.case ? (
            <span className="font-mono text-[13px] font-semibold">{review.case.id}</span>
          ) : (
            <span className="text-[11px] text-muted">Unassigned · in triage</span>
          )}
          {review.case?.is_draft && (
            <Badge tone="warning" pill>
              draft
            </Badge>
          )}
          {confidence && (
            <Badge tone={CONFIDENCE_TONE[confidence] ?? 'neutral'} pill>
              {confidence}
            </Badge>
          )}
        </PickerCard>
        {open === 'case' && (
          <Popover onClose={() => setOpen(null)}>
            <CasePicker
              cases={cases}
              suggestedId={suggested}
              activeId={caseId}
              defaultTitle={bundle.suggestion?.title ?? review.case?.title ?? ''}
              onPick={(id) => route(id, null)}
              onCreate={(c) => route('', null, c)}
            />
          </Popover>
        )}
      </div>
      <div id="review-proceeding" className="relative">
        <PickerCard
          label="Proceeding"
          highlight={review.review_reasons.includes('missing_proceeding')}
          ariaLabel="Change proceeding"
          expanded={open === 'proceeding'}
          disabled={confirm.isPending || caseId === null}
          onClick={() => {
            if (open !== 'proceeding') {
              // Whole bundle only while nothing in it is filed yet.
              setScope(
                bundle.documents.some((d) => d.proceeding_id !== null) ? 'document' : 'bundle',
              )
            }
            setOpen(open === 'proceeding' ? null : 'proceeding')
          }}
          sub={review.proceeding?.court_name}
          reserveSub={reserveSub}
        >
          {review.proceeding ? (
            <>
              <span className="font-mono text-[13px] font-semibold">
                {review.proceeding.az_court ?? '—'}
              </span>
              <Badge tone="accent" pill>
                {review.proceeding.court_level.toUpperCase()}
              </Badge>
            </>
          ) : (
            <span className="text-[11px] text-muted">
              {review.az_court ? `AZ ${review.az_court} · no proceeding yet` : 'No proceeding'}
            </span>
          )}
        </PickerCard>
        {open === 'proceeding' && caseId && (
          <Popover onClose={() => setOpen(null)}>
            {canScope && (
              <div
                role="radiogroup"
                aria-label="Apply to"
                className="flex gap-1 border-b border-line p-1.5"
              >
                {(
                  [
                    ['document', 'This document'],
                    ['bundle', 'Whole bundle'],
                  ] as const
                ).map(([value, label]) => (
                  <button
                    key={value}
                    type="button"
                    role="radio"
                    aria-checked={scope === value}
                    onClick={() => setScope(value)}
                    className={`flex-1 rounded-[6px] px-2 py-1 text-[10.5px] ${
                      scope === value ? 'bg-accent/15 text-ink' : 'text-muted hover:bg-accent/7'
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
            )}
            {procOptions.map((p) => (
              <PickRow
                key={p.id}
                active={review.proceeding?.id === p.id}
                title={p.label}
                onClick={() => route(caseId, p.id, undefined, pickedDocument())}
              />
            ))}
            <PickRow
              active={!review.proceeding}
              title="— none —"
              onClick={() => route(caseId, null, undefined, pickedDocument())}
            />
          </Popover>
        )}
      </div>
    </div>
  )
}

/** The card both pickers share, so the two stay visually identical. */
function PickerCard({
  label,
  ariaLabel,
  expanded,
  disabled,
  onClick,
  sub,
  reserveSub,
  icon = 'edit',
  highlight = false,
  children,
}: {
  label: string
  ariaLabel: string
  expanded: boolean
  disabled: boolean
  onClick: () => void
  sub?: string
  /** Keep the subtitle row so a sibling card with one stays the same height. */
  reserveSub: boolean
  /** Affordance glyph; both pickers open a popover and read as "change". */
  icon?: string
  /** Draw attention to a card that is empty for a reason the review lists. */
  highlight?: boolean
  children: ReactNode
}) {
  return (
    <button
      type="button"
      aria-label={ariaLabel}
      aria-expanded={expanded}
      disabled={disabled}
      onClick={onClick}
      className={`block w-full rounded-[9px] border bg-card px-[11px] py-[9px] text-left hover:bg-accent/7 disabled:opacity-60 ${
        highlight ? 'border-warning/70 bg-warning/5' : 'border-line'
      }`}
    >
      <div className={CARD_LABEL}>{label}</div>
      <div className="flex items-center gap-[7px]">
        {children}
        <Icon name={icon} size={14} className="ml-auto text-muted2" />
      </div>
      {reserveSub && <div className="mt-1 h-[15px] truncate text-[10px] text-muted">{sub}</div>}
    </button>
  )
}

function Popover({ onClose, children }: { onClose: () => void; children: ReactNode }) {
  return (
    <>
      <button
        type="button"
        aria-label="Close picker"
        onClick={onClose}
        className="fixed inset-0 z-190 cursor-default"
      />
      <div
        role="menu"
        className="absolute top-[calc(100%+6px)] right-0 left-0 z-200 overflow-hidden rounded-[10px] border border-line3 bg-panel shadow-[0_18px_40px_rgba(0,0,0,.35)]"
      >
        {children}
      </div>
    </>
  )
}

function PickRow({
  active,
  title,
  sub,
  onClick,
}: {
  active: boolean
  title: string
  sub?: string
  onClick: () => void
}) {
  return (
    <button
      type="button"
      role="menuitem"
      onClick={onClick}
      className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-accent/7"
    >
      {active ? (
        <Icon name="check" size={14} className="text-accent" />
      ) : (
        <span className="w-[14px] shrink-0" />
      )}
      <span className="min-w-0">
        <span className={`block truncate font-mono text-[11.5px] ${active ? '' : 'text-ink2'}`}>
          {title}
        </span>
        {sub && <span className="block truncate text-[9px] text-muted">{sub}</span>}
      </span>
    </button>
  )
}
