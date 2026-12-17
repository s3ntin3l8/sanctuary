import { type FormEvent, type ReactNode, useState } from 'react'

import { type TriageBundle, useGroupOp } from '../../api/triage'
import { formatDocNumber } from '../../format'
import { formatShortDate } from '../../time'
import { Badge } from '../../ui/Badge'
import { Icon } from '../../ui/Icon'
import { useToast } from '../../ui/toast'
import { ORIGINATOR_COLOR } from '../documents/DocumentReview'
import { lacksProceeding, reviewReasonLabel } from '../documents/reviewReasons'
import { EmailSources } from './EmailSources'

type Doc = TriageBundle['documents'][number]
type Group = TriageBundle['sub_groups'][number]

/** Cover letter, letter, attachment — the server refuses a deeper bundle. */
const MAX_LEVELS = 3

/** Where in a row a drag is: above, on, or below it. */
type DropZone = 'before' | 'onto' | 'after'

/**
 * The letters of `group` that `docId` may belong to: not itself or one below
 * it, not the text of a mail, and not so deep that the bundle gets a fourth
 * level. The server checks the same rules.
 */
export function parentTargets(group: Group, docs: Map<number, Doc>, docId: number): number[] {
  const dragged = docs.get(docId)
  if (!dragged || dragged.is_email_body) return []
  const inGroup = group.doc_ids.map((id) => docs.get(id)).filter((d): d is Doc => d !== undefined)
  const below = new Set<number>([docId])
  for (let grew = true; grew;) {
    grew = false
    for (const d of inGroup) {
      if (d.parent_id !== null && below.has(d.parent_id) && !below.has(d.id)) {
        below.add(d.id)
        grew = true
      }
    }
  }
  const height =
    Math.max(...inGroup.filter((d) => below.has(d.id)).map((d) => d.depth)) - dragged.depth + 1
  return inGroup
    .filter((d) => !below.has(d.id) && !d.is_email_body && d.depth + 1 + height <= MAX_LEVELS)
    .map((d) => d.id)
}

type Props = {
  bundle: TriageBundle
  activeDocId: number | null
  onSelect: (id: number) => void
  /** Archive or delete one document; the caller confirms. Omitted for single-doc bundles. */
  onDocAction?: (doc: TriageBundle['documents'][number], action: 'dismiss' | 'delete') => void
  /** Rendered under the source/received lines (the bundle-level confirm). */
  footer?: ReactNode
}

/** Bundle contents: sub-groups (cover letter + enclosures) with manual grouping controls. */
export function BundleTree({ bundle, activeDocId, onSelect, onDocAction, footer }: Props) {
  const op = useGroupOp()
  const toast = useToast()
  const docsById = new Map(bundle.documents.map((d) => [d.id, d]))
  const batchId = bundle.batch_id
  const run = (vars: Parameters<typeof op.mutate>[0]) =>
    op.mutate(vars, { onError: (e) => toast(e.message, 'error') })

  const [draggedDocId, setDraggedDocId] = useState<number | null>(null)
  const [dropTargetGroupId, setDropTargetGroupId] = useState<string | null>(null)
  // The row (or the gap beside it) a drop would act on.
  const [dropHint, setDropHint] = useState<{ id: number; zone: DropZone } | null>(null)

  const targetsFor = (g: Group, docId: number) => parentTargets(g, docsById, docId)

  return (
    <div className="flex flex-col">
      <div className="mb-2 flex items-center gap-2">
        <Icon name="account_tree" size={14} className="text-accent" />
        <h4 className="text-[9.5px] font-bold tracking-[.1em] text-muted uppercase">
          Bundle contents · {bundle.doc_count}
        </h4>
        {batchId !== null && (
          <span className="ml-auto flex gap-1">
            <button
              type="button"
              title="New group"
              aria-label="New group"
              onClick={() => run({ batchId, op: 'new' })}
              className="text-muted hover:text-ink"
            >
              <Icon name="create_new_folder" size={15} />
            </button>
            {bundle.has_manual_groups && (
              <button
                type="button"
                title="Reset to automatic grouping"
                aria-label="Reset groups"
                onClick={() => run({ batchId, op: 'reset' })}
                className="text-muted hover:text-ink"
              >
                <Icon name="restart_alt" size={15} />
              </button>
            )}
          </span>
        )}
      </div>
      <div className="space-y-2">
        {bundle.sub_groups.map((g) => {
          // The heading — the group's cover letter — always leads the list and
          // cannot be dragged: it is what the group hangs on.
          const headingId = g.doc_ids.find((id) => {
            const d = docsById.get(id)
            return d?.role === 'cover_letter' && d.depth === 0
          })
          return (
            <div
              key={g.id}
              onDragOver={(e) => {
                if (draggedDocId !== null && batchId !== null) {
                  e.preventDefault()
                  e.dataTransfer.dropEffect = 'move'
                  if (dropTargetGroupId !== g.id) {
                    setDropTargetGroupId(g.id)
                  }
                }
              }}
              onDragLeave={(e) => {
                if (!e.currentTarget.contains(e.relatedTarget as Node)) {
                  if (dropTargetGroupId === g.id) setDropTargetGroupId(null)
                }
              }}
              onDrop={(e) => {
                e.preventDefault()
                setDropTargetGroupId(null)
                if (draggedDocId === null || batchId === null) return
                const docId = draggedDocId
                if (!g.doc_ids.includes(docId)) {
                  run({
                    batchId,
                    op: 'order',
                    subGroupId: g.sub_group_id ?? 0,
                    docIds: [...g.doc_ids, docId],
                    leadDocId: g.lead_doc_id,
                  })
                }
                setDraggedDocId(null)
              }}
              className={`rounded-lg border transition-all ${
                dropTargetGroupId === g.id &&
                draggedDocId !== null &&
                !g.doc_ids.includes(draggedDocId)
                  ? 'border-accent ring-2 ring-accent/40 bg-accent/5'
                  : 'border-line2'
              }`}
            >
              <GroupHeader
                group={g}
                batchId={batchId}
                manual={bundle.has_manual_groups}
                onRename={(label) =>
                  g.sub_group_id !== null &&
                  batchId !== null &&
                  run({ batchId, op: 'rename', subGroupId: g.sub_group_id, label })
                }
                onDelete={() =>
                  g.sub_group_id !== null &&
                  batchId !== null &&
                  run({ batchId, op: 'delete', subGroupId: g.sub_group_id })
                }
              />
              <ul>
                {g.doc_ids.map((id) => {
                  const d = docsById.get(id)
                  if (!d) return null
                  const isHeading = id === headingId
                  const otherGroups = bundle.sub_groups.filter(
                    (x) => x.sub_group_id !== null && x.id !== g.id,
                  )
                  const parentOptions = targetsFor(g, id)
                    .filter((pid) => pid !== d.parent_id)
                    .map((pid) => docsById.get(pid))
                    .filter((p): p is Doc => p !== undefined)
                  const hasParentHere = d.parent_id !== null && g.doc_ids.includes(d.parent_id)
                  return (
                    <li
                      key={id}
                      draggable={batchId !== null && !isHeading}
                      onDragStart={(e) => {
                        setDraggedDocId(id)
                        e.dataTransfer.setData('text/plain', String(id))
                        e.dataTransfer.effectAllowed = 'move'
                      }}
                      onDragEnd={() => {
                        setDraggedDocId(null)
                        setDropTargetGroupId(null)
                        setDropHint(null)
                      }}
                      onDragOver={(e) => {
                        if (
                          draggedDocId !== null &&
                          draggedDocId !== id &&
                          g.doc_ids.includes(draggedDocId)
                        ) {
                          e.preventDefault()
                          e.stopPropagation()
                          e.dataTransfer.dropEffect = 'move'
                          const zone = dropZone(e, targetsFor(g, draggedDocId).includes(id))
                          if (dropHint?.id !== id || dropHint.zone !== zone)
                            setDropHint({ id, zone })
                        }
                      }}
                      onDragLeave={(e) => {
                        if (
                          !e.currentTarget.contains(e.relatedTarget as Node) &&
                          dropHint?.id === id
                        )
                          setDropHint(null)
                      }}
                      onDrop={(e) => {
                        if (
                          draggedDocId !== null &&
                          draggedDocId !== id &&
                          batchId !== null &&
                          g.doc_ids.includes(draggedDocId)
                        ) {
                          e.preventDefault()
                          e.stopPropagation()
                          const zone = dropZone(e, targetsFor(g, draggedDocId).includes(id))
                          if (zone === 'onto') {
                            run({ batchId, op: 'parent', docId: draggedDocId, parentId: id })
                          } else {
                            const reordered = g.doc_ids.filter((x) => x !== draggedDocId)
                            const targetIdx = reordered.indexOf(id) + (zone === 'after' ? 1 : 0)
                            // Nothing lands above the heading — it leads the group.
                            const headingIdx =
                              headingId === undefined ? -1 : reordered.indexOf(headingId)
                            const insertAt =
                              headingIdx >= 0 ? Math.max(targetIdx, headingIdx + 1) : targetIdx
                            reordered.splice(insertAt, 0, draggedDocId)
                            run({
                              batchId,
                              op: 'order',
                              subGroupId: g.sub_group_id ?? 0,
                              docIds: reordered,
                              leadDocId: g.lead_doc_id,
                            })
                          }
                          setDraggedDocId(null)
                          setDropTargetGroupId(null)
                          setDropHint(null)
                        }
                      }}
                      className={`group/doc flex items-center gap-1 pr-2 transition-opacity ${
                        draggedDocId === id ? 'opacity-40' : ''
                      } ${activeDocId === id ? 'bg-accent/10' : 'hover:bg-accent/5'} ${
                        dropHint?.id === id && draggedDocId !== null
                          ? DROP_CLASS[dropHint.zone]
                          : ''
                      }`}
                      data-drop={dropHint?.id === id ? dropHint.zone : undefined}
                    >
                      <button
                        type="button"
                        onClick={() => onSelect(id)}
                        aria-current={activeDocId === id ? 'true' : undefined}
                        className={`flex min-w-0 flex-1 items-center gap-2 py-1.5 text-left text-[11.5px] ${
                          isHeading ? 'cursor-default' : 'cursor-grab active:cursor-grabbing'
                        }`}
                        style={{ paddingLeft: 8 + d.depth * 12 }}
                      >
                        {batchId !== null &&
                          (isHeading ? (
                            // The heading cannot be dragged — keep the space so
                            // the titles stay aligned.
                            <span className="w-3 shrink-0" />
                          ) : (
                            <Icon
                              name="drag_indicator"
                              size={12}
                              className="shrink-0 text-muted/30 group-hover/doc:text-muted"
                            />
                          ))}
                        <span
                          className={`h-1.5 w-1.5 shrink-0 rounded-full ${ORIGINATOR_COLOR[d.originator_type]}`}
                        />
                        <Icon
                          name={
                            d.role === 'cover_letter'
                              ? 'description'
                              : d.is_proof
                                ? 'verified'
                                : 'attach_file'
                          }
                          size={14}
                          className="text-muted"
                        />
                        {d.exhibit_label && (
                          <span className="shrink-0 rounded-sm bg-accent/10 px-1 font-mono text-[10px] text-muted">
                            {d.exhibit_label}
                          </span>
                        )}
                        {/* Number and state sit under the title, which keeps the tree's width. */}
                        <span className="min-w-0 flex-1">
                          <span className="block truncate">{d.title}</span>
                          <span className="flex flex-wrap items-center gap-1">
                            <span className="font-mono text-[10px] whitespace-nowrap text-muted">
                              {formatDocNumber(d.id)}
                            </span>
                            {d.held_for_split && <Badge tone="warning">awaiting split</Badge>}
                            {d.pipeline_state === 'failed' && <Badge tone="danger">failed</Badge>}
                          </span>
                        </span>
                        {d.reference_inherited && (
                          <span title="Case taken over from its bundle">
                            <Icon name="link" size={12} className="text-muted2" />
                          </span>
                        )}
                        {lacksProceeding(d) && (
                          <span
                            role="img"
                            aria-label={reviewReasonLabel('missing_proceeding')}
                            title={reviewReasonLabel('missing_proceeding')}
                            data-testid="no-proceeding-marker"
                            className="flex shrink-0 text-muted"
                          >
                            <Icon name="account_balance" size={13} />
                          </span>
                        )}
                        {d.needs_review && d.pipeline_state === 'completed' && (
                          <span
                            className="h-1.5 w-1.5 rounded-full bg-warning"
                            title="needs review"
                          />
                        )}
                        <span className="shrink-0 font-mono text-[10px] whitespace-nowrap text-muted">
                          {d.page_count} pp
                        </span>
                      </button>
                      {batchId !== null &&
                        !isHeading &&
                        (otherGroups.length > 0 || parentOptions.length > 0 || hasParentHere) && (
                          <select
                            aria-label={`Move ${d.title} to group`}
                            value=""
                            onChange={(e) => {
                              const value = e.target.value
                              if (value === 'top') {
                                run({ batchId, op: 'parent', docId: id, parentId: null })
                              } else if (value.startsWith('parent:')) {
                                run({
                                  batchId,
                                  op: 'parent',
                                  docId: id,
                                  parentId: Number(value.slice(7)),
                                })
                              } else {
                                const target = otherGroups.find(
                                  (x) => String(x.sub_group_id) === value,
                                )
                                if (target && target.sub_group_id !== null)
                                  run({
                                    batchId,
                                    op: 'order',
                                    subGroupId: target.sub_group_id,
                                    docIds: [...target.doc_ids, id],
                                  })
                              }
                            }}
                            className="w-5 cursor-pointer bg-transparent text-[10px] text-muted"
                            title="Move to group"
                          >
                            <option value="">⇄</option>
                            {otherGroups.map((x) => (
                              <option key={x.id} value={String(x.sub_group_id)}>
                                → {x.label}
                              </option>
                            ))}
                            {parentOptions.map((p) => (
                              <option key={`p${p.id}`} value={`parent:${p.id}`}>
                                Belongs to {p.title}
                              </option>
                            ))}
                            {hasParentHere && <option value="top">Top level</option>}
                          </select>
                        )}
                      {batchId !== null && d.role !== 'cover_letter' && (
                        <button
                          type="button"
                          title="Mark as cover letter"
                          aria-label={`Mark ${d.title} as cover letter`}
                          onClick={() => run({ batchId, op: 'cover', docId: id })}
                          className="text-muted hover:text-ink"
                        >
                          <Icon name="bookmark" size={13} />
                        </button>
                      )}
                      {onDocAction && bundle.doc_count > 1 && (
                        <span className="flex gap-1 opacity-0 group-focus-within/doc:opacity-100 group-hover/doc:opacity-100">
                          <button
                            type="button"
                            title="Archive document"
                            aria-label={`Archive ${d.title}`}
                            onClick={() => onDocAction(d, 'dismiss')}
                            className="text-muted hover:text-ink"
                          >
                            <Icon name="archive" size={13} />
                          </button>
                          <button
                            type="button"
                            title="Delete document"
                            aria-label={`Delete ${d.title}`}
                            onClick={() => onDocAction(d, 'delete')}
                            className="text-muted hover:text-danger"
                          >
                            <Icon name="delete" size={13} />
                          </button>
                        </span>
                      )}
                    </li>
                  )
                })}
              </ul>
            </div>
          )
        })}
      </div>
      <div className="mt-2 space-y-0.5 font-mono text-[10px] text-muted">
        <div>source · {bundle.sender_email ?? bundle.source_type}</div>
        <div>
          {bundle.received_source === 'email_date'
            ? 'sent · arrival unknown'
            : bundle.received_source === 'ingest_time'
              ? 'ingested · arrival unknown'
              : bundle.received_source === 'legacy_unknown'
                ? 'legacy date · origin unknown'
                : 'received'}{' '}
          · {formatShortDate(bundle.received_at)}
        </div>
      </div>
      {bundle.batch_id != null && (bundle.email_source_count ?? 0) > 0 && (
        <EmailSources batchId={bundle.batch_id} />
      )}
      {footer}
    </div>
  )
}

const DROP_CLASS: Record<DropZone, string> = {
  before: 'shadow-[inset_0_2px_0_0_var(--color-accent)]',
  onto: 'bg-accent/20 ring-1 ring-inset ring-accent',
  after: 'shadow-[inset_0_-2px_0_0_var(--color-accent)]',
}

/** The middle half of a row means "belongs to"; its edges mean "before" and "after". */
function dropZone(e: { clientY: number; currentTarget: Element }, canBeParent: boolean): DropZone {
  const { top, height } = e.currentTarget.getBoundingClientRect()
  const ratio = height > 0 ? (e.clientY - top) / height : 0.5
  if (canBeParent && ratio >= 0.25 && ratio <= 0.75) return 'onto'
  return ratio < 0.5 ? 'before' : 'after'
}

function GroupHeader({
  group,
  batchId,
  manual,
  onRename,
  onDelete,
}: {
  group: TriageBundle['sub_groups'][number]
  batchId: number | null
  manual: boolean
  onRename: (label: string) => void
  onDelete: () => void
}) {
  const [editing, setEditing] = useState(false)
  const canEdit = manual && batchId !== null && group.sub_group_id !== null
  return (
    <div className="flex items-center gap-2 border-b border-line2 bg-panel2 px-2 py-1">
      {editing ? (
        <form
          className="flex-1"
          onSubmit={(e: FormEvent<HTMLFormElement>) => {
            e.preventDefault()
            onRename(String(new FormData(e.currentTarget).get('label')))
            setEditing(false)
          }}
        >
          <input
            name="label"
            defaultValue={group.label}
            autoFocus
            aria-label="Group label"
            className="w-full bg-transparent text-[11px] outline-none"
            onBlur={(e) => e.currentTarget.form?.requestSubmit()}
          />
        </form>
      ) : (
        <button
          type="button"
          disabled={!canEdit}
          onClick={() => setEditing(true)}
          className="min-w-0 flex-1 truncate text-left text-[11px] font-semibold disabled:cursor-default"
        >
          {group.label}
        </button>
      )}
      {group.suggested_case_id && (
        <span className="font-mono text-[10px] text-tealink">{group.suggested_case_id}</span>
      )}
      {canEdit && (
        <button
          type="button"
          aria-label={`Delete group ${group.label}`}
          onClick={onDelete}
          className="text-muted hover:text-danger"
        >
          <Icon name="delete" size={13} />
        </button>
      )}
    </div>
  )
}
