import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, test, vi } from 'vitest'

import { documentReview, triageBundle, triageView } from '../../test/fixtures'
import { renderAt, stubApi } from '../../test/render'
import { Route, Routes, useLocation } from 'react-router'

import { SlicingPage } from '../slicing/SlicingPage'
import { TriagePage } from './TriagePage'

function Search() {
  return <span data-testid="search">{useLocation().search}</span>
}

function stub(extra: Parameters<typeof stubApi>[0] = {}) {
  return stubApi({
    'GET /api/v1/triage': { body: triageView },
    'GET /api/v1/documents/2211/review': { body: documentReview },
    ...extra,
  })
}

async function postedJson(fetch: ReturnType<typeof stubApi>, suffix: string) {
  const r = fetch.mock.calls
    .map(([x]) => x)
    .find((x) => x.method === 'POST' && x.url.endsWith(suffix))
  return r?.clone().json()
}

test('lists bundles with their state and filters by status chip', async () => {
  stub()
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  expect(await screen.findByText('Klageerwiderung')).toBeVisible()
  expect(screen.getByText('2 pending')).toBeVisible()
  // two bundles plus the scan awaiting slicing, which links to its cutting page
  expect(screen.getAllByRole('listitem')).toHaveLength(3)
  expect(screen.getByRole('link', { name: /Slice/ })).toHaveAttribute('href', '/ingest/slice/77')
  expect(screen.getByText(/1 cut proposed/)).toBeVisible()
  expect(screen.getByText('Docling conversion failed — file too large.')).toBeVisible()
  await user.click(screen.getByRole('button', { name: /^Stuck/ }))
  expect(screen.getAllByRole('listitem')).toHaveLength(1)
  // scans awaiting slicing belong to the unfiltered inbox only
  expect(screen.queryByRole('link', { name: /Slice/ })).not.toBeInTheDocument()
  expect(screen.getByText(/1 scan awaiting slicing/)).toBeVisible()
})

test('the case cell shows the case title under the ID', async () => {
  stub()
  renderAt('/triage', <TriagePage />)
  expect(await screen.findByText('Klageerwiderung')).toBeVisible()
  expect(screen.getAllByText('Weber ./. Weber').length).toBeGreaterThan(0)
})

test('a confirmed bundle shows its case title', async () => {
  stub({
    'GET /api/v1/triage': {
      body: {
        ...triageView,
        bundles: [
          {
            ...triageView.bundles[0],
            suggestion: null,
            confirmed_case_id: 'ADV-024-A',
            confirmed_case_title: 'Weber ./. Weber',
          },
        ],
      },
    },
  })
  renderAt('/triage', <TriagePage />)
  expect(await screen.findByText('ADV-024-A')).toBeVisible()
  expect(screen.getByText('Weber ./. Weber')).toBeVisible()
})

test('a case filter lists the title, shows a chip and lives in the URL', async () => {
  const fetch = stub()
  renderAt(
    '/triage',
    <>
      <TriagePage />
      <Search />
    </>,
  )
  const user = userEvent.setup()
  await screen.findByText('Klageerwiderung')
  await user.click(screen.getByRole('button', { name: 'Filter Case / status' }))
  const panel = await screen.findByRole('dialog', { name: 'Case / status filter' })
  expect(within(panel).getByText('Weber ./. Weber')).toBeVisible()
  await user.click(within(panel).getByRole('checkbox'))
  expect(screen.getByTestId('search')).toHaveTextContent('?case=ADV-024-A')
  const chips = screen.getByRole('group', { name: 'Active filters' })
  await waitFor(() => {
    const urls = fetch.mock.calls.map(([x]) => x.url)
    expect(urls.some((u) => u.includes('case_id=ADV-024-A'))).toBe(true)
  })
  await user.click(within(chips).getByRole('button', { name: 'Remove filter ADV-024-A' }))
  expect(screen.getByTestId('search')).toHaveTextContent(/^$/)
  expect(screen.queryByRole('group', { name: 'Active filters' })).not.toBeInTheDocument()
})

test('filters are restored from the URL and Clear filters resets them', async () => {
  stub()
  renderAt(
    '/triage?case=ADV-024-A&pipeline=failed&sort=docs&dir=asc&bundle=batch-42',
    <>
      <TriagePage />
      <Search />
    </>,
  )
  const user = userEvent.setup()
  const chips = await screen.findByRole('group', { name: 'Active filters' })
  expect(within(chips).getByText('ADV-024-A')).toBeVisible()
  expect(await within(chips).findByText('Failed')).toBeVisible()
  await user.click(within(chips).getByRole('button', { name: 'Clear filters' }))
  // sort and the open bundle are not filters
  const search = screen.getByTestId('search')
  expect(search).toHaveTextContent('bundle=batch-42')
  expect(search).toHaveTextContent('sort=docs')
  expect(search).not.toHaveTextContent('case=')
  expect(search).not.toHaveTextContent('pipeline=')
})

test('opening and closing Ingest keeps the filters', async () => {
  stub()
  renderAt(
    '/triage?case=ADV-024-A&case=ADV-019-C&pipeline=failed',
    <>
      <TriagePage />
      <Search />
    </>,
  )
  const user = userEvent.setup()
  await screen.findByText('Klageerwiderung')
  await user.click(screen.getByRole('button', { name: /Ingest/ }))
  expect(screen.getByTestId('search')).toHaveTextContent('upload=1')
  await user.keyboard('{Escape}')
  const search = screen.getByTestId('search')
  expect(search).not.toHaveTextContent('upload=')
  expect(search).toHaveTextContent('case=ADV-024-A&case=ADV-019-C&pipeline=failed')
})

test('empty and repeated filter values in the URL are ignored', async () => {
  stub()
  renderAt('/triage?case=&case=ADV-024-A&case=ADV-024-A', <TriagePage />)
  const chips = await screen.findByRole('group', { name: 'Active filters' })
  expect(within(chips).getAllByRole('button', { name: /^Remove filter/ })).toHaveLength(1)
})

test('a long filter list gets a search box', async () => {
  const many = Array.from({ length: 12 }, (_, i) => ({
    value: `C-${i}`,
    label: `C-${i}`,
    detail: i === 7 ? 'Findme' : null,
  }))
  stub({
    'GET /api/v1/triage': {
      body: { ...triageView, filter_options: { ...triageView.filter_options, cases: many } },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await screen.findByText('Klageerwiderung')
  await user.click(screen.getByRole('button', { name: 'Filter Case / status' }))
  const panel = await screen.findByRole('dialog', { name: 'Case / status filter' })
  await user.type(within(panel).getByRole('searchbox', { name: 'Search Case / status' }), 'findme')
  expect(within(panel).getAllByRole('checkbox')).toHaveLength(1)
  expect(within(panel).getByText('C-7')).toBeVisible()
})

test('an enclosure shows the exhibit label its sender gave it', async () => {
  stub()
  renderAt('/triage?bundle=batch-42', <TriagePage />)
  expect(await screen.findByText('Bundle contents · 3')).toBeVisible()
  expect(screen.getByText('B 1')).toBeVisible()
})

test('a ?bundle= deep link opens that bundle and scrolls it into view', async () => {
  const scrollIntoView = vi.fn()
  const original = Element.prototype.scrollIntoView
  Element.prototype.scrollIntoView = scrollIntoView
  try {
    stub()
    renderAt('/triage?bundle=batch-42', <TriagePage />)
    expect(await screen.findByText('Bundle contents · 3')).toBeVisible()
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalledTimes(1))
  } finally {
    Element.prototype.scrollIntoView = original
  }
})

test('confirm uses the AI suggestion and posts the routing', async () => {
  const fetch = stub({
    'POST /api/v1/triage/confirm': {
      body: {
        bundle: null,
        case: { id: 'ADV-024-A', title: 'Weber ./. Weber', action: 'assigned' },
      },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  await user.click(within(row).getByRole('button', { name: 'Confirm' }))
  const dialog = screen.getByRole('dialog')
  expect(within(dialog).getByText('AI suggested')).toBeVisible()
  await user.click(within(dialog).getByRole('button', { name: /Confirm & complete/ }))
  await waitFor(async () =>
    expect(await postedJson(fetch, '/triage/confirm')).toMatchObject({
      batch_id: 42,
      action: 'confirm_bundle',
      case_id: 'ADV-024-A',
      proceeding_id: 5,
    }),
  )
  expect(await screen.findByRole('status')).toHaveTextContent('Filed into ADV-024-A')
})

test('expanding a row shows the bundle tree and the review panel', async () => {
  const fetch = stub({
    'POST /api/v1/documents/2211/reactions': {
      body: [{ reaction: 'lies', notes: null, created_at: null }],
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  expect(await screen.findByText('Bundle contents · 3')).toBeVisible()
  expect(await screen.findByText('Directly rebuts the core custody claim.')).toBeVisible()
  expect(screen.getByText('Umgang wurde verweigert')).toBeVisible()
  expect(screen.getByText('LLM timeout')).toBeVisible()
  await user.click(screen.getByRole('button', { name: '🚩 Lies' }))
  await waitFor(async () =>
    expect(await postedJson(fetch, '/2211/reactions')).toEqual({ reaction: 'lies' }),
  )
  expect(screen.getByRole('button', { name: '🚩 Lies' })).toHaveAttribute('aria-pressed', 'true')
})

const sliceView = {
  batch_id: null,
  document_id: 2211,
  subject: 'ib-0042',
  status: 'ready',
  page_count: 2,
  pages: [1, 2].map((p) => ({
    page: p,
    text_head: `head ${p}`,
    text_tail: `tail ${p}`,
    has_thumbnail: false,
  })),
  proposed_cuts: [],
  error: null,
}

function renderTriageWithSplit(path: string) {
  renderAt(
    path,
    <Routes>
      <Route
        path="/triage"
        element={
          <>
            <TriagePage />
            <Search />
          </>
        }
      />
      <Route path="/document/:docId/slice" element={<SlicingPage />} />
    </Routes>,
  )
}

test('a multi-page PDF can be split into documents from its review header', async () => {
  const fetch = stub({
    'POST /api/v1/slicing/documents/2211': {
      body: { ...sliceView, status: 'preparing', pages: [] },
    },
    'GET /api/v1/slicing/documents/2211': { body: sliceView },
  })
  renderTriageWithSplit('/triage')
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  await user.click(await screen.findByRole('button', { name: /Split/ }))
  expect(await screen.findByText('Split d-2211')).toBeVisible()
  expect(
    fetch.mock.calls.some(
      ([r]) => r.method === 'POST' && r.url.endsWith('/slicing/documents/2211'),
    ),
  ).toBe(true)
})

test('splitting from triage returns to the same expanded bundle, without the deleted document', async () => {
  const fetch = stub({
    'POST /api/v1/slicing/documents/2211': { body: sliceView },
    'GET /api/v1/slicing/documents/2211': { body: sliceView },
    'POST /api/v1/slicing/documents/2211/confirm': { body: { document_ids: [3001, 3002] } },
  })
  renderTriageWithSplit('/triage?bundle=batch-42&doc=2211')
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /Split/ }))
  await user.click(await screen.findByRole('button', { name: /^Confirm/ }))
  // back in triage, the bundle is still open and nothing points at document 2211
  await waitFor(() => expect(screen.queryByText('Split d-2211')).toBeNull())
  expect(await screen.findByTestId('search')).toHaveTextContent('bundle=batch-42')
  expect(screen.getByTestId('search')).not.toHaveTextContent('doc=2211')
  expect(screen.getByRole('button', { name: /ib-0042/ })).toBeVisible()
  const triageCalls = () =>
    fetch.mock.calls.filter(([r]) => r.method === 'GET' && r.url.includes('/api/v1/triage')).length
  // the bundle list was fetched again (no full page load any more)
  await waitFor(() => expect(triageCalls()).toBeGreaterThan(1))
})

test('a PDF that looks like several letters says where they start and offers the split', async () => {
  stub({
    'GET /api/v1/documents/2211/review': {
      body: { ...documentReview, packet_starts: [3, 17] },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  const hint = await screen.findByTestId('packet-hint')
  expect(hint).toHaveTextContent('more start on pages 3, 17')
  // The hint carries the only Split button: the header's would be a second one.
  expect(screen.getAllByRole('button', { name: /Split/ })).toHaveLength(1)
  expect(within(hint).getByRole('button', { name: /Split/ })).toBeVisible()
})

test('a PDF without signs of several letters shows no packet hint', async () => {
  stub()
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  await screen.findByText('Bundle contents · 3')
  expect(screen.queryByTestId('packet-hint')).toBeNull()
})

test('batch selection confirms every selected bundle', async () => {
  const fetch = stub({
    'POST /api/v1/triage/batch/confirm': {
      body: { confirmed: 1, skipped: 1, bundles: [], removed_keys: ['batch-42'] },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await screen.findByText('Klageerwiderung')
  await user.click(screen.getByRole('checkbox', { name: 'Select all visible' }))
  // The stuck bundle is selected too, but only confirmable bundles are confirmed.
  await user.click(screen.getByRole('button', { name: 'Confirm (1)' }))
  // Nothing is sent until the summary dialog is confirmed.
  const dialog = await screen.findByRole('dialog', { name: 'Confirm 1 bundles' })
  expect(await postedJson(fetch, '/batch/confirm')).toBeUndefined()
  // Open items per bundle are listed (the fixture bundle has a relationship to confirm).
  expect(within(dialog).getAllByText(/relationships to confirm/).length).toBeGreaterThan(0)
  await user.click(within(dialog).getByRole('button', { name: /Confirm & complete/ }))
  await waitFor(async () =>
    expect(await postedJson(fetch, '/batch/confirm')).toEqual({ keys: ['batch-42'] }),
  )
})

test('batch selection archives every selected bundle after confirming', async () => {
  const fetch = stub({
    'POST /api/v1/triage/batch/dismiss': {
      body: { removed_keys: ['batch-42'], skipped: [] },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await screen.findByText('Klageerwiderung')
  await user.click(screen.getByRole('checkbox', { name: 'Select all visible' }))
  await user.click(screen.getByRole('button', { name: 'Archive (2)' }))
  expect(await postedJson(fetch, '/batch/dismiss')).toBeUndefined()
  const dialog = await screen.findByRole('dialog', { name: 'Archive 2 bundle(s)?' })
  await user.click(within(dialog).getByRole('button', { name: 'Archive' }))
  await waitFor(async () =>
    expect(await postedJson(fetch, '/batch/dismiss')).toEqual({ keys: ['batch-42', 'batch-39'] }),
  )
})

test('batch selection re-analyzes every selected bundle including stuck ones', async () => {
  const fetch = stub({
    'POST /api/v1/triage/batch/retry': {
      body: { retried_keys: ['batch-42', 'batch-39'], skipped: [] },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await screen.findByText('Klageerwiderung')
  expect(screen.queryByRole('button', { name: /Re-Analyze all/ })).not.toBeInTheDocument()
  await user.click(screen.getByRole('checkbox', { name: 'Select all visible' }))
  await user.click(screen.getByRole('button', { name: 'Retry (2)' }))
  expect(await postedJson(fetch, '/batch/retry')).toBeUndefined()
  const dialog = await screen.findByRole('dialog', { name: 'Retry 2 bundle(s)?' })
  await user.click(within(dialog).getByRole('button', { name: 'Retry' }))
  await waitFor(async () =>
    expect(await postedJson(fetch, '/batch/retry')).toEqual({ keys: ['batch-42', 'batch-39'] }),
  )
})

test('?upload=1 opens the ingest modal', async () => {
  stub()
  renderAt('/triage?upload=1', <TriagePage />)
  expect(await screen.findByRole('dialog', { name: 'Ingest documents' })).toBeVisible()
  expect(screen.getByText(/Drop files here/)).toBeVisible()
})

test('a bundle without a suggestion offers routing', async () => {
  stub({
    'GET /api/v1/triage': {
      body: {
        ...triageView,
        bundles: [{ ...triageBundle, suggestion: null, status: 'needs_classification' }],
      },
    },
  })
  renderAt('/triage', <TriagePage />)
  expect(await screen.findByRole('button', { name: 'Route' })).toBeVisible()
})

test('keyboard: Enter on a row action does not toggle the row, ⌘↵ opens confirm', async () => {
  stub()
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  const row = await screen.findByRole('button', { name: /ib-0042/ })
  row.focus()
  await user.keyboard('{Enter}')
  expect(await screen.findByText('Bundle contents · 3')).toBeVisible()
  const checkbox = within(row.closest('li') as HTMLElement).getByRole('checkbox', {
    name: /^Select /,
  })
  checkbox.focus()
  await user.keyboard('{Enter}')
  expect(screen.getByText('Bundle contents · 3')).toBeVisible()
  await user.keyboard('{Meta>}{Enter}{/Meta}')
  expect(await screen.findByRole('dialog')).toBeVisible()
})

test('the case card re-routes the bundle from an inline picker', async () => {
  const fetch = stub({
    'POST /api/v1/triage/confirm': {
      body: {
        bundle: null,
        case: { id: 'ADV-019-C', title: 'Brandt GmbH ./. Keller', action: 'assigned' },
      },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  await user.click(await screen.findByRole('button', { name: 'Change case' }))
  await user.click(screen.getByRole('menuitem', { name: /ADV-019-C/ }))
  await waitFor(async () =>
    expect(await postedJson(fetch, '/triage/confirm')).toMatchObject({
      action: 'assign_case',
      batch_id: 42,
      case_id: 'ADV-019-C',
      proceeding_id: null,
    }),
  )
  expect(await screen.findByRole('status')).toHaveTextContent('Assigned to ADV-019-C')
})

test('the proceeding picker lists only the assigned case’s proceedings', async () => {
  const fetch = stub({
    'GET /api/v1/documents/2211/review': {
      body: {
        ...documentReview,
        case: { id: 'ADV-024-A', title: 'Weber ./. Weber', is_draft: false },
      },
    },
    'POST /api/v1/triage/confirm': {
      body: {
        bundle: null,
        case: { id: 'ADV-024-A', title: 'Weber ./. Weber', action: 'assigned' },
      },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  await user.click(await screen.findByRole('button', { name: 'Change proceeding' }))
  const items = screen.getAllByRole('menuitem')
  expect(items).toHaveLength(2)
  expect(items[0]).toHaveTextContent('Amtsgericht Hamburg · 003 F 426/25')
  expect(items[1]).toHaveTextContent('— none —')
  await user.click(screen.getByRole('menuitem', { name: /Amtsgericht Hamburg/ }))
  await waitFor(async () =>
    expect(await postedJson(fetch, '/triage/confirm')).toMatchObject({
      case_id: 'ADV-024-A',
      proceeding_id: 5,
    }),
  )
})

function proceedingStub(proceeding: Record<string, unknown>, docProceedingId: number | null) {
  const [base] = triageView.bundles
  if (!base) throw new Error('fixture has no bundle')
  return stub({
    'GET /api/v1/triage': {
      body: {
        ...triageView,
        bundles: [
          {
            ...base,
            documents: base.documents.map((d) => ({ ...d, proceeding_id: docProceedingId })),
          },
        ],
      },
    },
    'GET /api/v1/documents/2211/review': {
      body: {
        ...documentReview,
        case: { id: 'ADV-024-A', title: 'Weber ./. Weber', is_draft: false },
      },
    },
    'POST /api/v1/triage/confirm': {
      body: {
        bundle: null,
        case: { id: 'ADV-024-A', title: 'Weber ./. Weber', action: 'assigned' },
        proceeding,
      },
    },
  })
}

async function openProceedingPicker() {
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  await user.click(await screen.findByRole('button', { name: 'Change proceeding' }))
  return user
}

test('the proceeding picker preselects the whole bundle while nothing in it is filed', async () => {
  const fetch = proceedingStub(
    { id: 5, az_court: '3 F 426/25', scope: 'bundle', filed: 3, kept_own: 0, total: 3 },
    null,
  )
  const user = await openProceedingPicker()
  expect(screen.getByRole('radio', { name: 'Whole bundle' })).toBeChecked()
  await user.click(screen.getByRole('menuitem', { name: /Amtsgericht Hamburg/ }))
  await waitFor(async () =>
    expect(await postedJson(fetch, '/triage/confirm')).toMatchObject({
      proceeding_id: 5,
      document_id: null,
    }),
  )
  expect(await screen.findByRole('status')).toHaveTextContent(
    '3 of 3 documents filed under 3 F 426/25',
  )
})

test('with a filed document the picker preselects this document and reports the pick', async () => {
  const fetch = proceedingStub(
    { id: 5, az_court: '3 F 426/25', scope: 'document', filed: 1, kept_own: 2, total: 3 },
    7,
  )
  const user = await openProceedingPicker()
  expect(screen.getByRole('radio', { name: 'This document' })).toBeChecked()
  await user.click(screen.getByRole('menuitem', { name: /Amtsgericht Hamburg/ }))
  await waitFor(async () =>
    expect(await postedJson(fetch, '/triage/confirm')).toMatchObject({
      proceeding_id: 5,
      document_id: 2211,
    }),
  )
  expect(await screen.findByRole('status')).toHaveTextContent(
    'This document filed under 3 F 426/25',
  )
})

test('a whole-bundle pick reports how many documents kept their own proceeding', async () => {
  proceedingStub(
    { id: 5, az_court: '3 F 426/25', scope: 'bundle', filed: 1, kept_own: 2, total: 3 },
    7,
  )
  const user = await openProceedingPicker()
  await user.click(screen.getByRole('radio', { name: 'Whole bundle' }))
  await user.click(screen.getByRole('menuitem', { name: /Amtsgericht Hamburg/ }))
  expect(await screen.findByRole('status')).toHaveTextContent(
    '1 of 3 documents filed under 3 F 426/25, 2 kept their own',
  )
})

test('email-header relationships get a badge, not confirm/reject controls', async () => {
  stub({
    'GET /api/v1/documents/2211/review': {
      body: {
        ...documentReview,
        relationships: [
          {
            id: 501,
            doc_id: 1500,
            title: 'Antragsschrift',
            originator_type: 'opposing',
            rel_type: 'replies_to',
            confidence: 'ai_detected',
            direction: 'out',
          },
          {
            id: 502,
            doc_id: 1501,
            title: 'Beschluss',
            originator_type: 'court',
            rel_type: 'replies_to',
            confidence: 'email_header',
            direction: 'out',
          },
        ],
      },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  expect(await screen.findByText('email header')).toBeInTheDocument()
  // Only the AI suggestion can be confirmed or rejected.
  expect(screen.getAllByRole('button', { name: 'Confirm relationship' })).toHaveLength(1)
  expect(screen.getAllByRole('button', { name: 'Reject relationship' })).toHaveLength(1)
})

test('pending claim links can be confirmed from the Grounds card', async () => {
  const fetch = stub({
    'GET /api/v1/documents/2211/review': {
      body: {
        ...documentReview,
        evidence_proposals: [
          {
            proposal_id: 31,
            proposed_role: 'contests',
            excerpt: 'Der Umgang wurde nie verweigert.',
            target_claim_id: 9,
            target_claim_text: 'Umgang wurde verweigert',
            target_claim_status: 'asserted',
            source_document_id: 2211,
            source_document_title: 'Klageerwiderung.pdf',
          },
        ],
      },
    },
    'POST /api/v1/claims/proposals/evidence/31/confirm': { status: 204, body: null },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  expect(await screen.findByText('Claim links to confirm')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Confirm claim link' }))
  await waitFor(() =>
    expect(
      fetch.mock.calls.some(
        ([r]) => r.method === 'POST' && r.url.endsWith('/claims/proposals/evidence/31/confirm'),
      ),
    ).toBe(true),
  )
})

test('the checklist lists what is left to review on the open document', async () => {
  stub()
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  const list = await screen.findByRole('region', { name: 'To review' })
  expect(within(list).getByText(/Check metadata:.*sender.*issued/)).toBeVisible()
  expect(within(list).getByText('1 relationship to confirm')).toBeVisible()
  expect(within(list).getByText('1 claim link to confirm')).toBeVisible()
  expect(within(list).getByText('AI summary to approve')).toBeVisible()
})

const clearReview = {
  ...documentReview,
  review_reasons: [],
  metadata: documentReview.metadata.map((f) => ({ ...f, confidence: 'high' as const })),
  relationships: [],
  evidence_proposals: [],
  summary: { ...documentReview.summary, approved_at: '2026-06-21T11:00:00Z' },
}

function withSiblingReasons(reasons: string[], summaryPending = false) {
  const [bundle, ...rest] = triageView.bundles
  if (!bundle) throw new Error('fixture has no bundle')
  const documents = bundle.documents.map((d) =>
    d.id === 2210
      ? { ...d, review_reasons: reasons, summary_pending: summaryPending }
      : { ...d, review_reasons: [], summary_pending: false },
  )
  return { ...triageView, bundles: [{ ...bundle, documents }, ...rest] }
}

test('the checklist is green when this document and its bundle are clear', async () => {
  stub({
    'GET /api/v1/triage': { body: withSiblingReasons([]) },
    'GET /api/v1/documents/2211/review': { body: clearReview },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  expect(await screen.findByText(/Ready to confirm/)).toBeVisible()
})

test('a sibling with an unapproved summary also keeps the bundle from being ready', async () => {
  stub({
    'GET /api/v1/triage': { body: withSiblingReasons([], true) },
    'GET /api/v1/documents/2211/review': { body: clearReview },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  expect(await screen.findByText(/This document is clear, but 1 other document/)).toBeVisible()
  expect(screen.queryByText(/Ready to confirm/)).not.toBeInTheDocument()
})

test('a clear document is not "ready" while a sibling still has open items', async () => {
  stub({
    'GET /api/v1/triage': { body: withSiblingReasons(['unresolved_relationship']) },
    'GET /api/v1/documents/2211/review': { body: clearReview },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  expect(await screen.findByText(/This document is clear, but 1 other document/)).toBeVisible()
  expect(screen.queryByText(/Ready to confirm/)).not.toBeInTheDocument()
})

test('the confirm modal itemises what is still open, per document', async () => {
  stub()
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  await user.click(within(row).getByRole('button', { name: 'Confirm' }))
  const dialog = screen.getByRole('dialog')
  const note = within(dialog).getByRole('note')
  expect(within(note).getByText('Still open in this bundle')).toBeVisible()
  expect(within(note).getByText('Klageerwiderung.pdf')).toBeVisible()
  // Same rows as the in-pane checklist, once the document's review has loaded.
  expect(await within(note).findByText(/1 relationship to confirm/)).toBeVisible()
  expect(within(note).getByText(/AI summary to approve/)).toBeVisible()
  expect(within(dialog).queryByText(/metadata review/)).not.toBeInTheDocument()
  // Open items never block confirming.
  expect(within(dialog).getByRole('button', { name: /Confirm & complete/ })).toBeEnabled()
})

test('Review in the confirm modal opens that document and closes the dialog', async () => {
  stub({
    'GET /api/v1/documents/2212/review': {
      body: { ...documentReview, id: 2212, title: 'Anlage B1.pdf' },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  await user.click(within(row).getByRole('button', { name: 'Confirm' }))
  const dialog = screen.getByRole('dialog')
  await user.click(await within(dialog).findByRole('button', { name: 'Review' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  expect(await screen.findByText('Bundle contents · 3')).toBeVisible()
})

test('?doc= selects the document shown in the pane, falling back to the lead', async () => {
  // Review titles differ from the bundle-tree titles so the pane is identifiable.
  stub({
    'GET /api/v1/documents/2211/review': {
      body: { ...documentReview, title: 'Pane: lead document' },
    },
    'GET /api/v1/documents/2212/review': {
      body: { ...documentReview, id: 2212, title: 'Pane: chosen document' },
    },
  })
  const first = renderAt('/triage?bundle=batch-42&doc=2212', <TriagePage />)
  expect(await screen.findByText('Pane: chosen document')).toBeVisible()
  first.unmount()

  // A document that isn't in the bundle is ignored.
  renderAt('/triage?bundle=batch-42&doc=9999', <TriagePage />)
  expect(await screen.findByText('Pane: lead document')).toBeVisible()
})

test('a document of a bundle is archived after confirming, and the selection resets', async () => {
  const fetch = stub({
    'GET /api/v1/documents/2212/review': { body: { ...documentReview, id: 2212 } },
    'POST /api/v1/triage/documents/2212/dismiss': { status: 204, body: null },
  })
  renderAt(
    '/triage?bundle=batch-42&doc=2212',
    <>
      <TriagePage />
      <Search />
    </>,
  )
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Archive Anlage B1.pdf' }))
  const dialog = screen.getByRole('dialog')
  expect(within(dialog).getByText('Archive this document?')).toBeVisible()
  await user.click(within(dialog).getByRole('button', { name: 'Archive' }))
  await waitFor(() =>
    expect(
      fetch.mock.calls.some(
        ([r]) => r.method === 'POST' && r.url.endsWith('/triage/documents/2212/dismiss'),
      ),
    ).toBe(true),
  )
  expect(await screen.findByRole('status')).toHaveTextContent('Document archived')
  await waitFor(() => expect(screen.getByTestId('search')).not.toHaveTextContent('doc='))
})

test('an approved summary can be undone', async () => {
  const fetch = stub({
    'GET /api/v1/documents/2211/review': {
      body: {
        ...documentReview,
        summary: { ...documentReview.summary, approved_at: '2026-06-21T11:00:00Z' },
      },
    },
    'POST /api/v1/documents/2211/summary': {
      body: { ...documentReview.summary, approved_at: null },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  await user.click(await screen.findByRole('button', { name: 'Undo' }))
  await waitFor(async () =>
    expect(await postedJson(fetch, '/documents/2211/summary')).toEqual({ action: 'unapprove' }),
  )
})

test('the checklist only counts what the backend flags', async () => {
  const [rel] = documentReview.relationships
  const [proposal] = documentReview.evidence_proposals
  if (!rel || !proposal) throw new Error('fixture')
  stub({
    'GET /api/v1/documents/2211/review': {
      body: {
        ...documentReview,
        // An incoming AI edge is the other document's to confirm; an "asserts" link is no stance.
        relationships: [{ ...rel, direction: 'in' as const }],
        evidence_proposals: [{ ...proposal, proposed_role: 'asserts' as const }],
      },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  const list = await screen.findByRole('region', { name: 'To review' })
  expect(within(list).queryByText(/relationship.* to confirm/)).not.toBeInTheDocument()
  expect(within(list).queryByText(/claim link.* to confirm/)).not.toBeInTheDocument()
})

test('confirming an already-routed bundle shows its case collapsed', async () => {
  const [bundle, ...rest] = triageView.bundles
  if (!bundle) throw new Error('fixture')
  stub({
    'GET /api/v1/triage': {
      body: {
        ...triageView,
        bundles: [{ ...bundle, suggestion: null, confirmed_case_id: 'ADV-024-A' }, ...rest],
      },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  await user.click(within(row).getByRole('button', { name: /^(Confirm|Route)/ }))
  const dialog = screen.getByRole('dialog')
  expect(within(dialog).getByText('ADV-024-A')).toBeVisible()
  expect(within(dialog).getByText('Already assigned')).toBeVisible()
  expect(within(dialog).queryByLabelText('Filter cases')).not.toBeInTheDocument()
})

test('the batch dialog skips a suggestion whose case does not exist yet', async () => {
  const [bundle, ...rest] = triageView.bundles
  if (!bundle?.suggestion) throw new Error('fixture')
  stub({
    'GET /api/v1/triage': {
      body: {
        ...triageView,
        bundles: [{ ...bundle, suggestion: { ...bundle.suggestion, exists: false } }, ...rest],
      },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await screen.findByText('Klageerwiderung')
  await user.click(screen.getByRole('checkbox', { name: 'Select all visible' }))
  await user.click(screen.getByRole('button', { name: /^Confirm \(/ }))
  const dialog = await screen.findByRole('dialog')
  expect(within(dialog).getByText(/case not created yet · skipped/)).toBeVisible()
})

test('⌘↵ is ignored while typing in a field', async () => {
  stub()
  renderAt('/triage?bundle=batch-42', <TriagePage />)
  const user = userEvent.setup()
  await screen.findByText('Bundle contents · 3')
  const title = await screen.findByTitle('Rename')
  await user.click(title)
  await user.type(await screen.findByLabelText('Document title'), 'x')
  await user.keyboard('{Meta>}{Enter}{/Meta}')
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
})

test.each([
  ['leaving it unchanged', '', '{Tab}'],
  ['pressing Escape', 'x', '{Escape}'],
])('the title input saves nothing when %s', async (_name, typed, key) => {
  const fetch = stub()
  renderAt('/triage?bundle=batch-42', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByTitle('Rename'))
  const input = await screen.findByLabelText('Document title')
  if (typed) await user.type(input, typed)
  await user.keyboard(key)
  expect(screen.queryByLabelText('Document title')).not.toBeInTheDocument()
  expect(fetch.mock.calls.filter(([r]) => r.method === 'PUT')).toHaveLength(0)
})

test('the title input saves a changed title when left', async () => {
  const fetch = stub()
  renderAt('/triage?bundle=batch-42', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByTitle('Rename'))
  await user.type(await screen.findByLabelText('Document title'), 'x')
  await user.tab()
  await waitFor(() => expect(fetch.mock.calls.filter(([r]) => r.method === 'PUT')).toHaveLength(1))
})

test('a deep link to a bundle that is no longer in the feed is dropped', async () => {
  stub()
  renderAt(
    '/triage?bundle=batch-999&doc=1',
    <>
      <TriagePage />
      <Search />
    </>,
  )
  await screen.findByText('Klageerwiderung')
  await waitFor(() => expect(screen.getByTestId('search')).toHaveTextContent(/^$/))
})

test('filing the open bundle moves on to the next one', async () => {
  stub({
    'POST /api/v1/triage/confirm': {
      body: {
        bundle: null,
        case: { id: 'ADV-024-A', title: 'Weber ./. Weber', action: 'assigned' },
      },
    },
  })
  renderAt(
    '/triage?bundle=batch-42&doc=2212',
    <>
      <TriagePage />
      <Search />
    </>,
  )
  const user = userEvent.setup()
  await screen.findByText('Bundle contents · 3')
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  await user.click(within(row).getByRole('button', { name: 'Confirm' }))
  await user.click(
    within(screen.getByRole('dialog')).getByRole('button', { name: /Confirm & complete/ }),
  )
  await waitFor(() => expect(screen.getByTestId('search')).toHaveTextContent('?bundle=batch-39'))
  expect(screen.getByTestId('search')).not.toHaveTextContent('doc=')
})

test('a single later start is worded as one more letter', async () => {
  stub({
    'GET /api/v1/documents/2211/review': {
      body: { ...documentReview, packet_starts: [3] },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  expect(await screen.findByTestId('packet-hint')).toHaveTextContent(
    'more than one letter: another starts on page 3',
  )
})

function heldView(heldIds: number[]) {
  const documents = triageBundle.documents.map((d) =>
    heldIds.includes(d.id) ? { ...d, held_for_split: true } : d,
  )
  return {
    ...triageView,
    bundles: [
      {
        ...triageBundle,
        status: 'processing' as const,
        pipeline: { ...triageBundle.pipeline, active_label: 'Awaiting split' },
        documents,
      },
    ],
  }
}

test('a bundle with a held packet offers Split and Keep as one as icon actions', async () => {
  const fetch = stub({
    'GET /api/v1/triage': { body: heldView([2211]) },
    'POST /api/v1/slicing/documents/2211/keep': { body: { document_id: 2211 } },
    'POST /api/v1/slicing/documents/2211': { body: sliceView },
    'GET /api/v1/slicing/documents/2211': { body: sliceView },
  })
  renderTriageWithSplit('/triage')
  const user = userEvent.setup()
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  // The state is named once, by the Docs column; the Actions cell carries no second badge.
  expect(within(row).getAllByText(/awaiting split/i)).toHaveLength(1)
  expect(within(row).getByRole('button', { name: 'Split' })).not.toHaveTextContent(/split/i)
  expect(within(row).getByRole('button', { name: 'Keep as one' })).not.toHaveTextContent(/keep/i)
  // No hourglass, and the bundle can still be archived or deleted while it waits.
  expect(within(row).queryByText('hourglass_top')).toBeNull()
  expect(within(row).getByRole('button', { name: 'More actions' })).toBeVisible()

  await user.click(within(row).getByRole('button', { name: 'Keep as one' }))
  await waitFor(() =>
    expect(
      fetch.mock.calls.some(
        ([r]) => r.method === 'POST' && r.url.endsWith('/slicing/documents/2211/keep'),
      ),
    ).toBe(true),
  )
  await user.click(within(row).getByRole('button', { name: 'Split' }))
  expect(await screen.findByText('Split d-2211')).toBeVisible()
})

test('with two held packets the row offers Split with the count, and no Keep as one', async () => {
  stub({ 'GET /api/v1/triage': { body: heldView([2211, 2212]) } })
  renderAt('/triage', <TriagePage />)
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  expect(within(row).getAllByText(/awaiting split/i)).toHaveLength(1)
  expect(within(row).queryByRole('button', { name: 'Keep as one' })).toBeNull()
  const split = within(row).getByRole('button', { name: 'Split, 2 waiting' })
  expect(split).toHaveTextContent('2')
})

test('held documents carry an awaiting split badge in the bundle contents, others do not', async () => {
  stub({ 'GET /api/v1/triage': { body: heldView([2211, 2212]) } })
  renderAt('/triage?bundle=batch-42', <TriagePage />)
  const contents = (await screen.findByText(/Bundle contents/)).closest('div')?.parentElement
  if (!contents) throw new Error('contents')
  const badged = within(contents)
    .getAllByText('awaiting split')
    .map((el) => el.closest('li')?.textContent ?? '')
  expect(badged).toHaveLength(2)
  const items = within(contents).getAllByRole('listitem')
  const unheld = items.filter((li) => !/awaiting split/.test(li.textContent ?? ''))
  expect(unheld.length).toBe(items.length - 2)
  expect(unheld.length).toBeGreaterThan(0)
})

test('with several held PDFs each decision opens the next, the last returns to the expanded bundle', async () => {
  let held = [2211, 2212]
  const posts: string[] = []
  const fetch = vi.fn(async (request: Request) => {
    const { pathname } = new URL(request.url)
    const key = `${request.method} ${pathname}`
    if (key === 'GET /api/v1/triage') return Response.json(heldView(held))
    if (key === 'GET /api/v1/documents/2211/review') return Response.json(documentReview)
    const doc = /\/slicing\/documents\/(\d+)/.exec(pathname)?.[1]
    if (doc && request.method === 'GET')
      return Response.json({ ...sliceView, document_id: Number(doc), held_for_split: true })
    if (doc && key.endsWith('/keep')) {
      posts.push(key)
      held = held.filter((id) => id !== Number(doc))
      return Response.json({ document_id: Number(doc) })
    }
    if (doc && key.endsWith('/confirm')) {
      posts.push(key)
      held = held.filter((id) => id !== Number(doc))
      return Response.json({ document_ids: [3001, 3002] })
    }
    if (doc && request.method === 'POST') {
      posts.push(key)
      return Response.json({ ...sliceView, document_id: Number(doc), held_for_split: true })
    }
    throw new Error(`unexpected request: ${key}`)
  })
  vi.stubGlobal('fetch', fetch)
  renderTriageWithSplit('/triage')
  const user = userEvent.setup()
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  await user.click(within(row).getByRole('button', { name: 'Split, 2 waiting' }))
  expect(await screen.findByText('Split d-2211')).toBeVisible()

  // Keep as one lives in the review; deciding opens the next held PDF of the email.
  await user.click(screen.getByRole('button', { name: /Keep as one/ }))
  expect(await screen.findByText('Split d-2212')).toBeVisible()
  expect(screen.queryByText('Split d-2211')).toBeNull()

  await user.click(await screen.findByRole('button', { name: /^Confirm/ }))
  await waitFor(() => expect(screen.queryByText('Split d-2212')).toBeNull())
  expect(await screen.findByTestId('search')).toHaveTextContent('bundle=batch-42')
  expect(screen.getByTestId('search')).not.toHaveTextContent('doc=')
  expect(posts).toEqual([
    'POST /api/v1/slicing/documents/2211',
    'POST /api/v1/slicing/documents/2211/keep',
    'POST /api/v1/slicing/documents/2212',
    'POST /api/v1/slicing/documents/2212/confirm',
  ])
})

function sequenceFetch(failNext = false) {
  let held = [2211, 2212]
  const fetch = vi.fn(async (request: Request) => {
    const { pathname } = new URL(request.url)
    const key = `${request.method} ${pathname}`
    if (key === 'GET /api/v1/triage') return Response.json(heldView(held))
    if (key === 'GET /api/v1/documents/2211/review') return Response.json(documentReview)
    const doc = /\/slicing\/documents\/(\d+)/.exec(pathname)?.[1]
    if (doc && request.method === 'GET')
      return Response.json({ ...sliceView, document_id: Number(doc), held_for_split: true })
    if (doc && key.endsWith('/confirm')) {
      held = held.filter((id) => id !== Number(doc))
      return Response.json({ document_ids: [3001, 3002] })
    }
    if (doc && request.method === 'POST') {
      if (failNext && doc === '2212')
        return Response.json({ detail: 'no slicer', code: 'x' }, { status: 502 })
      return Response.json({ ...sliceView, document_id: Number(doc), held_for_split: true })
    }
    throw new Error(`unexpected request: ${key}`)
  })
  vi.stubGlobal('fetch', fetch)
  return fetch
}

test('confirming the first of two held PDFs opens the second', async () => {
  sequenceFetch()
  renderTriageWithSplit('/triage')
  const user = userEvent.setup()
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  await user.click(within(row).getByRole('button', { name: 'Split, 2 waiting' }))
  expect(await screen.findByText('Split d-2211')).toBeVisible()
  await user.click(await screen.findByRole('button', { name: /^Confirm/ }))
  expect(await screen.findByText('Split d-2212')).toBeVisible()
})

test('splitting from the detail pane carries the sequence to the next held PDF', async () => {
  sequenceFetch()
  renderTriageWithSplit('/triage?bundle=batch-42&doc=2211')
  const user = userEvent.setup()
  const pane = await screen.findByRole('button', { name: /^Split(?!,)/ })
  await user.click(pane)
  expect(await screen.findByText('Split d-2211')).toBeVisible()
  await user.click(await screen.findByRole('button', { name: /^Confirm/ }))
  expect(await screen.findByText('Split d-2212')).toBeVisible()
})

test('leaving the review while the next one is being prepared stays in triage', async () => {
  const fetch = sequenceFetch()
  const inner = fetch.getMockImplementation()
  if (!inner) throw new Error('impl')
  let release: () => void = () => {}
  const gate = new Promise<void>((r) => (release = r))
  fetch.mockImplementation(async (request: Request) => {
    const { pathname } = new URL(request.url)
    if (request.method === 'POST' && pathname.endsWith('/slicing/documents/2212')) await gate
    return inner(request)
  })
  renderTriageWithSplit('/triage')
  const user = userEvent.setup()
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  await user.click(within(row).getByRole('button', { name: 'Split, 2 waiting' }))
  expect(await screen.findByText('Split d-2211')).toBeVisible()
  await user.click(await screen.findByRole('button', { name: /^Confirm/ }))
  await waitFor(() =>
    expect(
      fetch.mock.calls.some(
        ([r]) => r.method === 'POST' && r.url.endsWith('/slicing/documents/2212'),
      ),
    ).toBe(true),
  )
  await user.keyboard('{Escape}')
  expect(await screen.findByTestId('search')).toHaveTextContent('bundle=batch-42')
  release()
  await new Promise((r) => setTimeout(r, 50))
  expect(screen.queryByText('Split d-2212')).toBeNull()
  expect(screen.getByTestId('search')).toHaveTextContent('bundle=batch-42')
})

test('when the next split review cannot be started the error shows and triage returns', async () => {
  sequenceFetch(true)
  renderTriageWithSplit('/triage')
  const user = userEvent.setup()
  const row = (await screen.findByText('Klageerwiderung')).closest('li')
  if (!row) throw new Error('row')
  await user.click(within(row).getByRole('button', { name: 'Split, 2 waiting' }))
  expect(await screen.findByText('Split d-2211')).toBeVisible()
  await user.click(await screen.findByRole('button', { name: /^Confirm/ }))
  expect(await screen.findByText('no slicer')).toBeVisible()
  expect(await screen.findByTestId('search')).toHaveTextContent('bundle=batch-42')
  expect(screen.queryByText('Split d-2212')).toBeNull()
})

test('a held packet explains the wait in its review and can be kept whole', async () => {
  const fetch = stub({
    'GET /api/v1/triage': { body: heldView([2211]) },
    'GET /api/v1/documents/2211/review': {
      body: { ...documentReview, packet_starts: [3], held_for_split: true },
    },
    'POST /api/v1/slicing/documents/2211/keep': { body: { document_id: 2211 } },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  const hint = await screen.findByTestId('packet-hint')
  expect(hint).toHaveTextContent('Nothing in this email is read by the AI until you split it')
  await user.click(within(hint).getByRole('button', { name: /Keep as one/ }))
  await waitFor(() =>
    expect(
      fetch.mock.calls.some(
        ([r]) => r.method === 'POST' && r.url.endsWith('/slicing/documents/2211/keep'),
      ),
    ).toBe(true),
  )
})

test('an unheld packet hint offers only the split', async () => {
  stub({
    'GET /api/v1/documents/2211/review': {
      body: { ...documentReview, packet_starts: [3] },
    },
  })
  renderAt('/triage', <TriagePage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /ib-0042/ }))
  const hint = await screen.findByTestId('packet-hint')
  expect(hint).toHaveTextContent('The AI reads it as one document until it is split.')
  expect(within(hint).queryByRole('button', { name: /Keep as one/ })).toBeNull()
})

function withoutProceeding(ids: number[], bundle: Partial<typeof triageBundle> = {}) {
  return {
    ...triageView,
    bundles: [
      {
        ...triageBundle,
        ...bundle,
        documents: triageBundle.documents.map((d) =>
          ids.includes(d.id)
            ? { ...d, review_reasons: [...d.review_reasons, 'missing_proceeding'] }
            : d,
        ),
      },
    ],
  }
}

test('a partly assigned bundle says how many of its documents have no proceeding', async () => {
  stub({ 'GET /api/v1/triage': { body: withoutProceeding([2212]) } })
  renderAt('/triage', <TriagePage />)
  expect(await screen.findByText('1 of 3 without a proceeding')).toBeVisible()
  // The bundle's own proceeding is still shown, and the reason is not open work.
  expect(screen.getByText('003 F 426/25')).toBeVisible()
  const row = screen.getByText('Klageerwiderung').closest('li')
  if (!row) throw new Error('row')
  expect(within(row).getByRole('button', { name: 'Confirm' })).toBeEnabled()
})

test('a bundle with no proceeding at all and every document flagged says so', async () => {
  stub({
    'GET /api/v1/triage': {
      body: withoutProceeding([2210, 2211, 2212], { proceeding: null }),
    },
  })
  renderAt('/triage', <TriagePage />)
  expect(await screen.findByText('no proceeding assigned')).toBeVisible()
  const row = screen.getByText('Klageerwiderung').closest('li')
  if (!row) throw new Error('row')
  expect(within(row).getByRole('button', { name: 'Confirm' })).toBeEnabled()
})

test('a bundle with no proceeding of its own still counts its partly flagged documents', async () => {
  stub({
    'GET /api/v1/triage': {
      body: withoutProceeding([2212], { proceeding: null }),
    },
  })
  renderAt('/triage', <TriagePage />)
  expect(await screen.findByText('1 of 3 without a proceeding')).toBeVisible()
})
