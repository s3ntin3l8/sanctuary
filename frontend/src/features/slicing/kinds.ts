import type { Schemas } from '../../api/client'

export type Kind = Schemas['SliceCut']['kind']

export const KIND_LABELS: [Kind, string][] = [
  ['letter', 'New letter'],
  ['forwarded', 'Forwarded letter'],
  ['attachment', 'Attachment'],
]

/** A higher rank opens a higher level of the family. */
const RANK: Record<Kind, number> = { attachment: 0, forwarded: 1, letter: 2 }

/** The parts that end up as documents, with the kind the server gives each and its level in the
 * family (letter 0, forwarded 1, attachment one below the letter it hangs under). A part whose
 * pages are all discarded vanishes; its kind carries to the next kept part if it ranks higher
 * (mirrors `_plan_parts` on the server). */
export function planParts(
  pages: number[],
  cuts: Map<number, Kind>,
  discarded: Set<number>,
): { after: number; end: number; kind: Kind; level: number }[] {
  const starts = [0, ...[...cuts.keys()].sort((a, b) => a - b)]
  const parts: { after: number; end: number; kind: Kind; level: number }[] = []
  let carried: Kind = 'attachment'
  let anchorLevel = 0
  starts.forEach((after, i) => {
    const end = starts[i + 1] ?? Math.max(...pages)
    let kind: Kind = i === 0 ? 'letter' : (cuts.get(after) ?? 'attachment')
    if (RANK[carried] > RANK[kind]) kind = carried
    if (!pages.some((p) => p > after && p <= end && !discarded.has(p))) {
      carried = kind
      return
    }
    carried = 'attachment'
    if (parts.length === 0) kind = 'letter'
    const level = kind === 'letter' ? 0 : kind === 'forwarded' ? 1 : anchorLevel + 1
    if (kind !== 'attachment') anchorLevel = level
    parts.push({ after, end, kind, level })
  })
  return parts
}
