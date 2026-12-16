import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, test } from 'vitest'

import type { Schemas } from '../../api/client'
import { caseCard } from '../../test/fixtures'
import { renderAt, stubApi } from '../../test/render'
import { CostsPage } from './CostsPage'

const row: Schemas['CostRow'] = {
  id: 7,
  case_id: 'ADV-024-A',
  proceeding_id: null,
  title: 'Verfahrensgebühr',
  category: 'anwaltskosten',
  status: 'offen',
  rvg_position: 'VV 3100',
  amount_net: 100,
  vat_rate: 0.19,
  amount_gross: 119,
  amount_paid: null,
  amount_reimbursed: null,
  is_reimbursable: true,
  issued_at: '2026-09-01T00:00:00Z',
  due_at: '2026-10-01T00:00:00Z',
  paid_at: null,
  streitwert: 12000,
  gebuehren_faktor: 1.3,
  notes: null,
  auto_created: false,
  source_document_id: null,
}
const overview: Schemas['CostsOverview'] = {
  summary: {
    total_cost_exposure_cents: 0,
    booked: 119,
    paid: 0,
    outstanding: 119,
    reimbursable: 119,
  },
  overdue: [{ cost: row, case_title: 'Vane ./. Vane', open_amount: 119 }],
  due_soon: [],
  cases: [
    {
      id: 'ADV-024-A',
      title: 'Vane ./. Vane',
      status: 'discovery',
      can_edit: true,
      summary: {
        total_cost_exposure_cents: 0,
        booked: 119,
        paid: 0,
        outstanding: 119,
        reimbursable: 119,
      },
      costs: [row],
    },
  ],
}

test('lists the ledger with alerts and books a payment', async () => {
  const fetch = stubApi({
    'GET /api/v1/costs': { body: overview },
    'POST /api/v1/costs/7/pay': { body: { ...row, status: 'bezahlt', amount_paid: 119 } },
  })
  renderAt('/costs', <CostsPage />)
  const user = userEvent.setup()
  expect(await screen.findByRole('heading', { level: 1, name: 'Costs' })).toBeVisible()
  expect(
    within(screen.getByRole('region', { name: 'Overdue' })).getByText('Verfahrensgebühr'),
  ).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'paid' }))
  await waitFor(() =>
    expect(fetch.mock.calls.some(([r]) => r.url.endsWith('/costs/7/pay'))).toBe(true),
  )
})

test('the add-cost form derives gross from net and VAT', async () => {
  const fetch = stubApi({
    'GET /api/v1/costs': { body: { ...overview, cases: [], overdue: [] } },
    'GET /api/v1/cases': { body: { cases: [caseCard], counts_by_status: {}, total: 1 } },
    'POST /api/v1/cases/ADV-024-A/costs': { status: 201, body: row },
  })
  renderAt('/costs', <CostsPage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /Add cost/ }))
  const dialog = await screen.findByRole('dialog', { name: 'Add cost' })
  await user.selectOptions(within(dialog).getByLabelText('Case'), 'ADV-024-A')
  await user.type(within(dialog).getByLabelText('Title'), 'Verfahrensgebühr')
  await user.type(within(dialog).getByLabelText('Net amount (€)'), '100')
  expect(within(dialog).getByLabelText('Gross amount')).toHaveValue('119.00')
  await user.click(within(dialog).getByRole('button', { name: 'Book cost' }))
  await waitFor(() => expect(fetch.mock.calls.some(([r]) => r.method === 'POST')).toBe(true))
  const posted = fetch.mock.calls.map(([r]) => r).find((r) => r.method === 'POST')
  expect(await posted?.clone().json()).toMatchObject({
    title: 'Verfahrensgebühr',
    amount_net: 100,
    vat_rate: 0.19,
  })
})

test('the edit modal sends only the fields that changed, nulls included', async () => {
  const fetch = stubApi({
    'GET /api/v1/costs': { body: overview },
    'PATCH /api/v1/costs/7': { body: { ...row, streitwert: null, status: 'strittig' } },
  })
  renderAt('/costs', <CostsPage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Edit Verfahrensgebühr' }))
  const dialog = await screen.findByRole('dialog', { name: 'Edit cost' })
  await user.clear(within(dialog).getByLabelText('Streitwert (€)'))
  await user.selectOptions(within(dialog).getByLabelText('Status'), 'strittig')
  await user.click(within(dialog).getByRole('button', { name: 'Save' }))
  await waitFor(() => expect(fetch.mock.calls.some(([r]) => r.method === 'PATCH')).toBe(true))
  const patched = fetch.mock.calls.map(([r]) => r).find((r) => r.method === 'PATCH')
  expect(await patched?.clone().json()).toEqual({ streitwert: null, status: 'strittig' })
})

test('the add-cost form only offers open cases the user may edit', async () => {
  stubApi({
    'GET /api/v1/costs': { body: { ...overview, cases: [], overdue: [] } },
    'GET /api/v1/cases': {
      body: {
        cases: [
          caseCard,
          { ...caseCard, id: 'ADV-030-B', title: 'Shared read-only', can_edit: false },
          { ...caseCard, id: 'ADV-031-C', title: 'Closed', status: 'closed' },
        ],
        counts_by_status: {},
        total: 3,
      },
    },
  })
  renderAt('/costs', <CostsPage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /Add cost/ }))
  const dialog = await screen.findByRole('dialog', { name: 'Add cost' })
  const options = within(within(dialog).getByLabelText('Case')).getAllByRole('option')
  expect(options.map((o) => o.getAttribute('value')).filter(Boolean)).toEqual(['ADV-024-A'])
})

test('removing an automatic cost confirms first and offers Undo, which restores it', async () => {
  const auto = { ...row, auto_created: true }
  const fetch = stubApi({
    'GET /api/v1/costs': {
      body: { ...overview, overdue: [], cases: [{ ...overview.cases[0], costs: [auto] }] },
    },
    'DELETE /api/v1/costs/7': { status: 204, body: null },
    'POST /api/v1/costs/7/restore': { body: auto },
  })
  renderAt('/costs', <CostsPage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Remove Verfahrensgebühr' }))
  const dialog = await screen.findByRole('dialog', { name: 'Remove cost' })
  expect(fetch.mock.calls.some(([r]) => r.method === 'DELETE')).toBe(false)
  await user.click(within(dialog).getByRole('button', { name: 'Remove' }))
  await waitFor(() => expect(fetch.mock.calls.some(([r]) => r.method === 'DELETE')).toBe(true))
  await user.click(await screen.findByRole('button', { name: 'Undo' }))
  await waitFor(() =>
    expect(fetch.mock.calls.some(([r]) => r.url.endsWith('/costs/7/restore'))).toBe(true),
  )
})

test('a manual cost is removed without an Undo', async () => {
  stubApi({
    'GET /api/v1/costs': { body: overview },
    'DELETE /api/v1/costs/7': { status: 204, body: null },
  })
  renderAt('/costs', <CostsPage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Remove Verfahrensgebühr' }))
  const dialog = await screen.findByRole('dialog', { name: 'Remove cost' })
  await user.click(within(dialog).getByRole('button', { name: 'Remove' }))
  expect(await screen.findByText('Cost removed')).toBeVisible()
  expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull()
})
