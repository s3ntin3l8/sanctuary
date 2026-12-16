import { useState } from 'react'

import {
  type CaseDetail,
  useCaseActionStatus,
  useOpposingParties,
  useReenrich,
  useRefreshBrief,
} from '../../../api/caseDetail'
import { useCaseFindings } from '../../../api/reviewFindings'
import { formatEur } from '../../../format'
import { formatDueRelative, formatShortDate } from '../../../time'
import { Button } from '../../../ui/Button'
import { AgentBadge } from '../../../ui/AgentBadge'
import { Badge } from '../../../ui/Badge'
import { Icon } from '../../../ui/Icon'
import { useToast } from '../../../ui/toast'
import { FindingList, useVerifierModel, VerifyButton } from '../../documents/SecondOpinion'

const DEADLINE_LIMIT = 6

const PARTY_TONE: Record<string, string> = {
  own: 'bg-success',
  opposing: 'bg-danger',
  court: 'bg-info',
  third_party: 'bg-warning',
  unknown: 'bg-line3',
}

/** Living brief, deadlines, cost exposure and parties beside the case views. */
export function Rail({
  detail,
  onOpenDoc,
}: {
  detail: CaseDetail
  onOpenDoc: (id: number) => void
}) {
  const toast = useToast()
  const refresh = useRefreshBrief(detail.id)
  const setStatus = useCaseActionStatus(detail.id)
  const [audience, setAudience] = useState<'mine' | 'all'>('mine')
  const [showAll, setShowAll] = useState(false)
  const open = detail.action_items
    .filter(
      (a) =>
        a.status === 'open' &&
        (audience === 'all' || a.addressee === null || a.addressee === 'user'),
    )
    // What still needs the user comes first; the sort keeps the date order within each.
    .sort((a, b) => Number(Boolean(a.resolution_hint)) - Number(Boolean(b.resolution_hint)))
  const shown = showAll ? open : open.slice(0, DEADLINE_LIMIT)
  const brief = detail.brief
  // The last good brief stays visible while a refresh runs or after it failed.
  const hasBrief = brief.posture !== null || brief.next_move !== null
  return (
    <aside
      aria-label="Case brief"
      className="flex w-full shrink-0 flex-col gap-3 overflow-y-auto border-l border-line bg-panel2 p-3.5 text-[12px] xl:w-[270px]"
    >
      <section className="rounded-xl border border-line bg-gradient-to-br from-aibg to-card p-3.5">
        <header className="mb-2 flex items-center gap-1.5">
          <Icon name="auto_awesome" size={15} className="text-accent" />
          <h3 className="text-[10px] font-bold tracking-[.12em] text-muted uppercase">Brief</h3>
          {brief.stale && hasBrief && (
            <span title="The case changed since this brief was written; refresh it to bring it up to date.">
              <Badge tone="warning">stale</Badge>
            </span>
          )}
          {detail.can_edit && (
            <button
              type="button"
              aria-label="Refresh brief"
              disabled={brief.status === 'processing' || refresh.isPending}
              onClick={() =>
                refresh.mutate(undefined, { onError: (e) => toast(e.message, 'error') })
              }
              className="ml-auto text-muted hover:text-ink disabled:opacity-50"
            >
              <Icon
                name="refresh"
                size={14}
                className={brief.status === 'processing' ? 'animate-spin' : ''}
              />
            </button>
          )}
        </header>
        {brief.status === 'processing' && (
          <p className="mb-2 text-muted">{hasBrief ? 'Refreshing brief…' : 'Generating brief…'}</p>
        )}
        {brief.status === 'failed' && (
          <p className="mb-2 text-danger">
            {hasBrief ? 'Refresh failed' : 'Brief failed'}
            {brief.error ? `: ${brief.error}` : ''}.
          </p>
        )}
        {brief.status === 'none' && <p className="text-muted">No brief yet.</p>}
        {hasBrief && (
          <div className="space-y-2 leading-relaxed text-ink2">
            {brief.posture && <p>{brief.posture}</p>}
            {(brief.pressure_points ?? []).length > 0 && (
              <ul className="list-disc space-y-0.5 pl-4">
                {(brief.pressure_points ?? []).map((p) => (
                  <li key={p}>{p}</li>
                ))}
              </ul>
            )}
            {brief.next_move && (
              <p>
                <b className="text-tealink">Next —</b> {brief.next_move}
              </p>
            )}
            {brief.detected_status && (
              <p className="text-[11px] text-muted">
                Status: {brief.detected_status.replace('_', ' ')}
                {brief.status_rationale ? ` — ${brief.status_rationale}` : ''}
              </p>
            )}
            {brief.updated_at && (
              <p className="font-mono text-[10px] text-muted2">
                {formatShortDate(brief.updated_at)}
              </p>
            )}
          </div>
        )}
        <BriefFindings caseId={detail.id} canResolve={detail.can_edit} />
      </section>

      <section>
        <h3 className="mb-1.5 flex items-center text-[10px] font-bold tracking-[.12em] text-muted uppercase">
          Deadlines <span className="ml-1 font-mono normal-case">{open.length}</span>
          <button
            type="button"
            onClick={() => setAudience((v) => (v === 'mine' ? 'all' : 'mine'))}
            className="ml-auto normal-case tracking-normal text-muted hover:text-ink"
            aria-pressed={audience === 'all'}
          >
            {audience === 'mine' ? 'mine' : 'all'}
          </button>
        </h3>
        <ul className="space-y-1.5">
          {shown.map((a) => {
            const hint = a.resolution_hint
            const alarm = a.is_overdue && !hint
            return (
              <li
                key={a.id}
                className={`rounded-lg border px-2.5 py-2 ${alarm ? 'border-danger/40 bg-danger/8' : 'border-line bg-card'}`}
              >
                <div className="flex items-center gap-2 font-mono text-[10.5px]">
                  {!hint && (
                    <span className={alarm ? 'text-danger' : 'text-warning'}>
                      {formatDueRelative(a.due_date)}
                    </span>
                  )}
                  <span className="text-muted">{formatShortDate(a.due_date)}</span>
                  {a.addressee && a.addressee !== 'user' && (
                    <span className="rounded border border-line px-1 text-[9px] text-muted">
                      {a.addressee}
                    </span>
                  )}
                  {detail.can_edit && (
                    <span className="ml-auto flex gap-1">
                      <button
                        type="button"
                        aria-label={`Mark ${a.title} done`}
                        onClick={() =>
                          setStatus.mutate(
                            { itemId: a.id, status: 'completed' },
                            { onError: (e) => toast(e.message, 'error') },
                          )
                        }
                        className="text-muted hover:text-success"
                      >
                        <Icon name="check_circle" size={14} />
                      </button>
                      <button
                        type="button"
                        aria-label={`Dismiss ${a.title}`}
                        onClick={() =>
                          setStatus.mutate(
                            { itemId: a.id, status: 'dismissed' },
                            { onError: (e) => toast(e.message, 'error') },
                          )
                        }
                        className="text-muted hover:text-danger"
                      >
                        <Icon name="close" size={14} />
                      </button>
                    </span>
                  )}
                </div>
                {a.source_document_id !== null ? (
                  <button
                    type="button"
                    onClick={() => onOpenDoc(a.source_document_id ?? 0)}
                    className="mt-0.5 block text-left hover:underline"
                  >
                    {a.title}
                  </button>
                ) : (
                  <p className="mt-0.5">{a.title}</p>
                )}
                {hint && <Resolution hint={hint} onOpenDoc={onOpenDoc} />}
                <AgentBadge name={a.agent_token_name} />
              </li>
            )
          })}
          {open.length === 0 && <li className="text-muted">No open deadlines.</li>}
        </ul>
        {open.length > shown.length && (
          <button
            type="button"
            onClick={() => setShowAll(true)}
            className="mt-1.5 text-[11px] text-muted hover:text-ink"
          >
            {open.length - shown.length} more — show all
          </button>
        )}
      </section>

      <section className="rounded-xl border border-line bg-card p-3">
        <p className="font-display text-[18px] font-bold">
          {formatEur(detail.financials.total_cost_exposure_cents / 100)}
        </p>
        <p className="text-[10.5px] text-muted">projected exposure</p>
        <dl className="mt-2 grid grid-cols-3 gap-1 font-mono text-[10px]">
          <dt className="text-muted">booked</dt>
          <dt className="text-muted">paid</dt>
          <dt className="text-muted">open</dt>
          <dd>{formatEur(detail.financials.booked)}</dd>
          <dd>{formatEur(detail.financials.paid)}</dd>
          <dd>{formatEur(detail.financials.outstanding)}</dd>
        </dl>
      </section>

      <Parties detail={detail} />
    </aside>
  )
}

/** What happened since an overdue item's date. It does not close the item. */
function Resolution({
  hint,
  onOpenDoc,
}: {
  hint: NonNullable<CaseDetail['action_items'][number]['resolution_hint']>
  onOpenDoc: (id: number) => void
}) {
  if (hint.kind === 'event_passed') {
    return <p className="mt-1 text-[11px] text-muted">Hearing has passed</p>
  }
  return (
    <p className="mt-1 text-[11px] text-muted">
      Answered by{' '}
      <button
        type="button"
        onClick={() => onOpenDoc(hint.document_id ?? 0)}
        className="text-left text-tealink hover:underline"
      >
        {hint.document_title}
      </button>
      {hint.late && ' (after the due date)'}
    </p>
  )
}

/**
 * Second opinions with no document page to live on: the brief itself (posture, next move or
 * status) and booked costs whose source document is gone.
 */
function BriefFindings({ caseId, canResolve }: { caseId: string; canResolve: boolean }) {
  const query = useCaseFindings(caseId)
  const verifierModel = useVerifierModel({ caseId })
  const findings = (query.data ?? []).filter(
    (f) =>
      f.target_kind === 'case_brief' || (f.target_kind === 'legal_cost' && f.document_id === null),
  )
  if (findings.length === 0 && !verifierModel) return null
  return (
    <div className="mt-3 border-t border-line2 pt-2.5">
      <h4 className="mb-1.5 flex items-center text-[9px] font-bold tracking-[.1em] text-muted uppercase">
        Second opinion
        {verifierModel && (
          <span className="ml-auto normal-case">
            <VerifyButton target={{ caseId }} model={verifierModel} />
          </span>
        )}
      </h4>
      {findings.length > 0 && <FindingList findings={findings} canResolve={canResolve} />}
    </div>
  )
}

function Parties({ detail }: { detail: CaseDetail }) {
  const toast = useToast()
  const save = useOpposingParties(detail.id)
  const reenrich = useReenrich(detail.id)
  const [editing, setEditing] = useState(false)
  return (
    <section>
      <h3 className="mb-1.5 flex items-center text-[10px] font-bold tracking-[.12em] text-muted uppercase">
        Parties
        {detail.can_edit && (
          <button
            type="button"
            onClick={() => setEditing((v) => !v)}
            className="ml-auto normal-case tracking-normal text-muted hover:text-ink"
          >
            {editing ? 'cancel' : 'edit'}
          </button>
        )}
      </h3>
      <ul className="space-y-1">
        {detail.parties.map((p) => (
          <li key={`${p.role}-${p.name}`} className="flex items-center gap-2">
            <span className={`h-2 w-2 rounded-full ${PARTY_TONE[p.role] ?? 'bg-line3'}`} />
            <span className="truncate">{p.name}</span>
            <span className="ml-auto font-mono text-[10px] text-muted">{p.role}</span>
          </li>
        ))}
        {detail.parties.length === 0 && <li className="text-muted">No parties detected yet.</li>}
      </ul>
      {editing ? (
        <form
          className="mt-2 space-y-1.5"
          onSubmit={(e) => {
            e.preventDefault()
            const raw = String(new FormData(e.currentTarget).get('opposing'))
            save.mutate(
              raw
                .split(',')
                .map((s) => s.trim())
                .filter(Boolean),
              { onSuccess: () => setEditing(false), onError: (err) => toast(err.message, 'error') },
            )
          }}
        >
          <input
            name="opposing"
            defaultValue={detail.opposing_parties.join(', ')}
            aria-label="Opposing parties"
            placeholder="Opposing parties, comma-separated"
            className="w-full rounded-md border border-line bg-card px-2 py-1 text-[11.5px]"
          />
          <div className="flex gap-1.5">
            <Button size="sm" type="submit" disabled={save.isPending}>
              Save
            </Button>
            <Button
              size="sm"
              type="button"
              variant="secondary"
              disabled={reenrich.isPending}
              onClick={() =>
                reenrich.mutate(undefined, {
                  onSuccess: (r) => toast(`${r.queued} documents queued for re-enrichment`),
                  onError: (err) => toast(err.message, 'error'),
                })
              }
            >
              Re-enrich
            </Button>
          </div>
        </form>
      ) : (
        detail.opposing_parties.length > 0 && (
          <p className="mt-1 text-[11px] text-muted">vs. {detail.opposing_parties.join(', ')}</p>
        )
      )}
    </section>
  )
}
