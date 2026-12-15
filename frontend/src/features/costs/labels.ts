import type { Schemas } from '../../api/client'
import type { Tone } from '../../ui/Badge'

/** Category labels and status tones, shared by the costs ledger and the document review. */
export const CATEGORIES: [Schemas['CostCategory'], string][] = [
  ['gerichtskosten', 'Court fees (GKG)'],
  ['anwaltskosten', 'Own lawyer (RVG)'],
  ['anwaltskosten_gegner', 'Opposing lawyer'],
  ['sachverstaendiger', 'Expert (JVEG)'],
  ['vorschuss', 'Advance'],
  ['vollstreckung', 'Enforcement'],
  ['auslagen', 'Expenses'],
  ['sonstiges', 'Other'],
]
export const STATUS_TONE: Record<string, Tone> = {
  offen: 'warning',
  bezahlt: 'success',
  erstattet: 'success',
  teilweise: 'warning',
  strittig: 'danger',
}
