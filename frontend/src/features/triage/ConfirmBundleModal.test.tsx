import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, test, vi } from 'vitest'

import { triageBundle } from '../../test/fixtures'
import { renderAt, stubApi } from '../../test/render'
import { ConfirmBundleModal } from './ConfirmBundleModal'

const cases = [
  { id: 'ADV-024-A', title: 'Weber ./. Weber', is_draft: false },
  { id: 'ADV-019-C', title: 'Brandt GmbH ./. Keller', is_draft: false },
] as never

function open(bundle: typeof triageBundle) {
  const fetch = stubApi({
    'POST /api/v1/triage/confirm': {
      body: { bundle: null, case: { id: 'ADV-019-C', title: 'x', action: 'assigned' } },
    },
  })
  renderAt(
    '/triage',
    <ConfirmBundleModal
      target={{ mode: 'single', bundle, action: 'assign_case' }}
      onClose={vi.fn()}
      cases={cases}
      proceedings={[]}
      onReview={vi.fn()}
      onBatchConfirmed={vi.fn()}
      onFiled={vi.fn()}
    />,
  )
  return fetch
}

const routed = {
  ...triageBundle,
  suggestion: null,
  confirmed_case_id: 'ADV-024-A',
  confirmed_case_title: 'Weber ./. Weber',
}

test('a routed bundle shows its case collapsed; change opens the picker, picking collapses it', async () => {
  const fetch = open(routed)
  const user = userEvent.setup()
  expect(screen.getByText('ADV-024-A')).toBeVisible()
  expect(screen.getByText('Already assigned')).toBeVisible()
  expect(screen.queryByLabelText('Filter cases')).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: 'change' }))
  expect(screen.getByLabelText('Filter cases')).toBeVisible()
  await user.click(screen.getByRole('menuitem', { name: /ADV-019-C/ }))
  expect(screen.queryByLabelText('Filter cases')).not.toBeInTheDocument()
  expect(screen.getByText('ADV-019-C')).toBeVisible()
  expect(screen.getByText('Brandt GmbH ./. Keller')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Assign' }))
  await waitFor(async () => {
    const r = fetch.mock.calls.map(([x]) => x).find((x) => x.method === 'POST')
    expect(await r?.clone().json()).toMatchObject({ case_id: 'ADV-019-C' })
  })
})

test('submitting a routed bundle with the case left collapsed sends the routed case', async () => {
  const fetch = open(routed)
  const user = userEvent.setup()
  await user.click(screen.getByRole('button', { name: 'Assign' }))
  await waitFor(async () => {
    const r = fetch.mock.calls.map(([x]) => x).find((x) => x.method === 'POST')
    expect(await r?.clone().json()).toMatchObject({ case_id: 'ADV-024-A' })
  })
})

test('a bundle with no known case opens with the picker expanded', () => {
  open({ ...routed, confirmed_case_id: null, confirmed_case_title: null })
  expect(screen.getByLabelText('Filter cases')).toBeVisible()
})

test('a routed case missing from the list falls back to the picker', () => {
  open({ ...routed, confirmed_case_id: 'GONE-1' })
  expect(screen.getByLabelText('Filter cases')).toBeVisible()
})

test('an AI suggestion stays collapsed, and change opens the picker', async () => {
  open({ ...triageBundle, confirmed_case_id: null })
  const user = userEvent.setup()
  expect(screen.getByText('AI suggested')).toBeVisible()
  expect(screen.queryByLabelText('Filter cases')).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: 'change' }))
  expect(screen.getByLabelText('Filter cases')).toBeVisible()
})
