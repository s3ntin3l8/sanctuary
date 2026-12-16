import { screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, test, vi } from 'vitest'

import type { CaseDetail } from '../../../api/caseDetail'
import { caseDetail } from '../../../test/fixtures'
import { renderAt, stubApi } from '../../../test/render'
import { Rail } from './Rail'

type Item = CaseDetail['action_items'][number]

function item(id: number, title: string, over: Partial<Item> = {}): Item {
  return {
    ...(caseDetail.action_items[0] as Item),
    id,
    title,
    due_date: '2026-01-10T00:00:00Z',
    is_overdue: true,
    ...over,
  }
}

const reply = {
  kind: 'answered' as const,
  document_id: 77,
  document_title: 'Our reply',
  document_date: '2026-01-09T00:00:00Z',
  late: false,
}
const answered = item(1, 'Answered item', { resolution_hint: reply })
const passed = item(2, 'Past hearing', {
  action_type: 'court_date',
  resolution_hint: { kind: 'event_passed', document_id: null, late: false },
})

function rail(items: Item[], onOpenDoc = vi.fn()) {
  stubApi({
    'GET /api/v1/cases/ADV-024-A/review-findings': { body: [] },
    'GET /api/v1/cases/ADV-024-A/verifier': { body: { enabled: false, model: null } },
  })
  renderAt(
    '/cases/ADV-024-A',
    <Rail detail={{ ...caseDetail, action_items: items }} onOpenDoc={onOpenDoc} />,
  )
  return onOpenDoc
}

const rows = () =>
  within(screen.getByRole('complementary', { name: 'Case brief' }))
    .getAllByRole('listitem')
    .filter((li) => li.textContent.includes("Jan '26"))

test('hinted items are neutral, come last and say why', async () => {
  const onOpenDoc = rail([answered, passed, item(3, 'Still open')])
  const [first, second, third] = rows() as [HTMLElement, HTMLElement, HTMLElement]
  expect(first).toHaveTextContent('Still open')
  expect(first.className).toContain('danger')
  expect(second).toHaveTextContent('Answered by Our reply')
  expect(third).toHaveTextContent('Hearing has passed')
  for (const row of [second, third]) {
    expect(row.className).not.toContain('danger')
    expect(row).not.toHaveTextContent(/late/)
  }
  // Closing stays the user's: the buttons are still there.
  expect(within(second).getByRole('button', { name: 'Mark Answered item done' })).toBeVisible()
  await userEvent.click(within(second).getByRole('button', { name: 'Our reply' }))
  expect(onOpenDoc).toHaveBeenCalledWith(77)
})

test('a late reply is said to be late', () => {
  rail([{ ...answered, resolution_hint: { ...reply, late: true } }])
  expect(rows()[0]).toHaveTextContent('Answered by Our reply (after the due date)')
})

test('shows six entries, says how many more there are and can show all', async () => {
  rail([passed, ...[3, 4, 5, 6, 7, 8, 9].map((id) => item(id, `Open ${id}`))])
  expect(rows()).toHaveLength(6)
  await userEvent.click(screen.getByRole('button', { name: '2 more — show all' }))
  expect(rows()).toHaveLength(8)
  expect(rows()[7]).toHaveTextContent('Hearing has passed')
  expect(screen.queryByRole('button', { name: /show all/ })).not.toBeInTheDocument()
})
