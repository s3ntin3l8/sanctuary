import { screen } from '@testing-library/react'
import { expect, test } from 'vitest'

import type { Schemas } from '../../../api/client'
import { caseDetail } from '../../../test/fixtures'
import { renderAt, stubApi } from '../../../test/render'
import { CostsTab } from './CostsTab'

const advance: Schemas['CostRow'] = {
  id: 7,
  case_id: 'ADV-024-A',
  proceeding_id: 1,
  title: 'Gerichtskostenvorschuss',
  category: 'vorschuss',
  status: 'bezahlt',
  rvg_position: null,
  amount_net: 900,
  vat_rate: 0,
  amount_gross: 900,
  amount_paid: 900,
  amount_reimbursed: 0,
  is_reimbursable: true,
  issued_at: null,
  due_at: null,
  paid_at: null,
  streitwert: null,
  gebuehren_faktor: null,
  notes: null,
  auto_created: true,
  source_document_id: null,
  counted_in: 'court',
}

const instance: Schemas['InstanceExposure'] = {
  proceeding_id: 1,
  court_name: 'OLG Hamburg',
  court_level: 'olg',
  az_court: null,
  streitwert: 5000,
  allocation_source: 'worst_case',
  own_lawyer_gross: 500,
  own_lawyer_source: 'rvg',
  court_fee: 600,
  court_fee_share: 1,
  court_fee_charged: 900,
  court_fee_source: 'gkg',
  opposing_gross: 500,
  opposing_source: 'rvg',
  subtotal: 1900,
  own_theoretical: 500,
  court_theoretical: 600,
  opposing_theoretical: 500,
  invoices_own: [],
  invoices_court: [],
  invoices_opposing: [],
  invoices_other: [advance],
  other_gross: 0,
}

test('marks a counted advance and the fee line raised to it', async () => {
  stubApi({
    'GET /api/v1/cases/ADV-024-A/financials': {
      body: {
        summary: {
          total_cost_exposure_cents: 190000,
          booked: 900,
          paid: 900,
          outstanding: 0,
          reimbursable: 900,
        },
        instances: [instance],
        case_level_costs: [],
        signal_docs: [],
      },
    },
  })
  renderAt('/', <CostsTab detail={caseDetail} />)

  expect(await screen.findByText('counted in court fee')).toBeVisible()
  // Only the court line is above its estimate.
  expect(screen.getAllByText('raised to its advances')).toHaveLength(1)
  // "Other" shows what it adds to the subtotal, not the sum of its rows.
  expect(screen.getByText('Other').parentElement).toHaveTextContent('€0')
  expect(screen.getByText('Other').parentElement).not.toHaveTextContent(/900/)
})
