import { cleanup, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, test } from 'vitest'

import { renderAt, stubApi } from '../../test/render'
import { type Kind, planParts } from './kinds'
import { SlicingPage } from './SlicingPage'
import { Route, Routes, useLocation } from 'react-router'

function Where() {
  const { pathname, search, state } = useLocation()
  return <div data-testid="where">{pathname + search + ' ' + JSON.stringify(state)}</div>
}

const view = {
  batch_id: 77,
  subject: 'scan.pdf',
  status: 'ready',
  page_count: 3,
  pages: [1, 2, 3].map((p) => ({
    page: p,
    text_head: `head ${p}`,
    text_tail: `tail ${p}`,
    has_thumbnail: false,
  })),
  proposed_cuts: [{ page: 3, confidence: 'high', kind: 'letter', notes: 'new letterhead' }],
  error: null,
}

function nth(name: string, index: number) {
  const el = screen.getAllByRole('button', { name })[index]
  if (!el) throw new Error(`no ${name} button #${index}`)
  return el
}

test('starts from the AI proposal, lets the user toggle cuts, and confirms', async () => {
  const fetch = stubApi({
    'GET /api/v1/slicing/77': { body: view },
    'POST /api/v1/slicing/77/confirm': { body: { document_ids: [1, 2, 3] } },
  })
  renderAt(
    '/ingest/slice/77',
    <Routes>
      <Route path="/ingest/slice/:batchId" element={<SlicingPage />} />
      <Route path="/triage" element={<Where />} />
    </Routes>,
  )
  const user = userEvent.setup()
  expect(await screen.findByText(/3 pages · 2 documents · 2 letters/)).toBeVisible()
  expect(screen.getByRole('button', { name: 'Split after page 2' })).toHaveAttribute(
    'aria-pressed',
    'true',
  )
  expect(screen.getByRole('button', { name: 'New letter' })).toHaveAttribute('aria-pressed', 'true')
  await user.click(screen.getByRole('button', { name: 'Split after page 1' }))
  // a manually added cut defaults to an attachment of the letter above
  expect(screen.getByText(/3 pages · 3 documents · 2 letters/)).toBeVisible()
  await user.click(nth('New letter', 0))
  expect(screen.getByText(/3 pages · 3 documents · 3 letters/)).toBeVisible()
  await user.click(nth('Attachment', 1))
  expect(screen.getByText(/3 pages · 3 documents · 2 letters/)).toBeVisible()
  await user.click(screen.getByRole('button', { name: /^Confirm/ }))
  await waitFor(async () => {
    const r = fetch.mock.calls.map(([x]) => x).find((x) => x.method === 'POST')
    expect(await r?.clone().json()).toEqual({
      cuts: [
        { page: 1, kind: 'letter' },
        { page: 2, kind: 'attachment' },
      ],
      discard: [],
      discard_edits: false,
    })
  })
  expect(await screen.findByTestId('where')).toHaveTextContent(/^\/triage /)
})

test('a low-confidence proposal is shown but starts uncut', async () => {
  stubApi({
    'GET /api/v1/slicing/77': {
      body: {
        ...view,
        proposed_cuts: [
          { page: 2, confidence: 'low', kind: 'attachment', notes: 'maybe a continuation' },
          { page: 3, confidence: 'medium', kind: 'letter', notes: 'new letterhead' },
        ],
      },
    },
  })
  renderAt(
    '/ingest/slice/77',
    <Routes>
      <Route path="/ingest/slice/:batchId" element={<SlicingPage />} />
    </Routes>,
  )
  expect(await screen.findByText(/3 pages · 2 documents · 2 letters/)).toBeVisible()
  expect(screen.getByRole('button', { name: 'Split after page 1' })).toHaveAttribute(
    'aria-pressed',
    'false',
  )
  expect(screen.getByText('AI low')).toBeVisible()
  expect(screen.getByText('maybe a continuation')).toBeVisible()
})

function renderPage() {
  stubApi({ 'GET /api/v1/slicing/77': { body: view } })
  renderAt(
    '/ingest/slice/77',
    <Routes>
      <Route path="/ingest/slice/:batchId" element={<SlicingPage />} />
    </Routes>,
  )
}

test('Clear all cuts is disabled when there is nothing to clear', async () => {
  stubApi({ 'GET /api/v1/slicing/77': { body: { ...view, proposed_cuts: [] } } })
  renderAt(
    '/ingest/slice/77',
    <Routes>
      <Route path="/ingest/slice/:batchId" element={<SlicingPage />} />
    </Routes>,
  )
  expect(await screen.findByRole('button', { name: 'Clear all cuts' })).toBeDisabled()
})

test('the page viewer flips with arrow keys, sets cuts, and Esc only closes it', async () => {
  renderPage()
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Open page 1' }))
  expect(screen.getByRole('dialog', { name: 'Page 1 of 3' })).toBeVisible()
  await user.keyboard('{ArrowRight}')
  expect(screen.getByRole('dialog', { name: 'Page 2 of 3' })).toBeVisible()
  // c toggles the cut before page 2 (after page 1)
  await user.keyboard('c')
  expect(screen.getByText(/A new part starts on this page/)).toBeVisible()
  await user.keyboard('{Enter}')
  expect(screen.queryByText(/queued/)).not.toBeInTheDocument()
  await user.keyboard('{Escape}')
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(screen.getByText(/3 pages · 3 documents/)).toBeVisible()
})

test('choosing a kind in the viewer on an uncut gap creates the cut', async () => {
  renderPage()
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Open page 2' }))
  await user.keyboard('l')
  expect(
    within(screen.getByRole('dialog')).getByRole('button', { name: 'New letter' }),
  ).toHaveAttribute('aria-pressed', 'true')
})

async function confirmedBody(fetch: ReturnType<typeof stubApi>) {
  const user = userEvent.setup()
  await user.click(screen.getByRole('button', { name: /^Confirm/ }))
  return waitFor(async () => {
    const r = fetch.mock.calls.map(([x]) => x).find((x) => x.method === 'POST')
    if (!r) throw new Error('no POST yet')
    return r.clone().json()
  })
}

function renderConfirmable(pages: Record<string, unknown>[]) {
  const fetch = stubApi({
    'GET /api/v1/slicing/77': { body: { ...view, pages, proposed_cuts: [] } },
    'POST /api/v1/slicing/77/confirm': { body: { document_ids: [1] } },
  })
  renderAt(
    '/ingest/slice/77',
    <Routes>
      <Route path="/ingest/slice/:batchId" element={<SlicingPage />} />
    </Routes>,
  )
  return fetch
}

test('the card toggle discards a page and the confirm body carries it', async () => {
  const fetch = renderConfirmable(view.pages)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Discard page 2' }))
  expect(screen.getByRole('button', { name: 'Keep page 2' })).toBeVisible()
  expect(screen.getByText(/1 discarded/)).toBeVisible()
  expect(await confirmedBody(fetch)).toEqual({ cuts: [], discard: [2], discard_edits: false })
})

test('D in the viewer toggles the open page, D in the list the page below the highlight', async () => {
  const fetch = renderConfirmable(view.pages)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Open page 1' }))
  await user.keyboard('d')
  expect(within(screen.getByRole('dialog')).getByText('Discarded')).toBeVisible()
  await user.keyboard('{Escape}')
  await user.keyboard('d') // opening page 1 left the cursor on gap 1
  expect(screen.getByRole('button', { name: 'Keep page 2' })).toBeVisible()
  expect(await confirmedBody(fetch)).toEqual({ cuts: [], discard: [1, 2], discard_edits: false })
})

test('blank pages start discarded and Reset to proposal restores that', async () => {
  const pages = view.pages.map((p) => ({ ...p, blank: p.page === 2 }))
  const fetch = renderConfirmable(pages)
  const user = userEvent.setup()
  expect(await screen.findByRole('button', { name: 'Keep page 2' })).toBeVisible()
  expect(screen.getByText('blank?')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Keep page 2' }))
  await user.click(screen.getByRole('button', { name: 'Discard page 1' }))
  await user.click(screen.getByRole('button', { name: 'Reset to proposal' }))
  expect(await confirmedBody(fetch)).toEqual({ cuts: [], discard: [2], discard_edits: false })
})

function renderSplit(
  entry: { pathname: string; state?: unknown } = { pathname: '/document/113/slice' },
  extra: Parameters<typeof stubApi>[0] = {},
  held = false,
) {
  const fetch = stubApi({
    'GET /api/v1/slicing/documents/113': {
      body: { ...view, batch_id: null, document_id: 113, held_for_split: held },
    },
    'POST /api/v1/slicing/documents/113/confirm': { body: { document_ids: [200, 201] } },
    'POST /api/v1/slicing/documents/113/keep': { body: { document_id: 113 } },
    ...extra,
  })
  renderAt(
    entry,
    <Routes>
      <Route path="/document/:docId/slice" element={<SlicingPage />} />
      <Route path="/document/:docId" element={<Where />} />
      <Route path="/cases/:caseId" element={<Where />} />
      <Route path="/triage" element={<Where />} />
    </Routes>,
  )
  return fetch
}

const FROM_TRIAGE = {
  pathname: '/document/113/slice',
  state: { from: '/triage?bundle=batch-42&doc=113' },
}

async function confirmSplit() {
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /^Confirm/ }))
}

test('splits an existing document and posts to its confirm route', async () => {
  const fetch = renderSplit()
  expect(await screen.findByText('Split d-113')).toBeVisible()
  await confirmSplit()
  await waitFor(() => expect(screen.getByTestId('where')).toBeVisible())
  const post = fetch.mock.calls.map(([x]) => x).find((x) => x.method === 'POST')
  expect(new URL(post?.url ?? '').pathname).toBe('/api/v1/slicing/documents/113/confirm')
})

test('a split started in triage returns to the same expanded bundle, without the deleted doc', async () => {
  renderSplit(FROM_TRIAGE)
  await confirmSplit()
  expect(await screen.findByTestId('where')).toHaveTextContent(/^\/triage\?bundle=batch-42 /)
})

test('a triage origin keeps its other parameters and a doc= of another document', async () => {
  renderSplit({
    pathname: '/document/113/slice',
    state: { from: '/triage?bundle=batch-42&doc=900&case=ADV-1' },
  })
  await confirmSplit()
  expect(await screen.findByTestId('where')).toHaveTextContent(
    /^\/triage\?bundle=batch-42&doc=900&case=ADV-1 /,
  )
})

test('a split started in the HUD does not land on the deleted document', async () => {
  renderSplit({ pathname: '/document/113/slice', state: { from: '/document/113' } })
  await confirmSplit()
  expect(await screen.findByTestId('where')).toHaveTextContent(/^\/triage /)
})

test("a split started in the HUD goes to the HUD's own origin when it was passed along", async () => {
  renderSplit({
    pathname: '/document/113/slice',
    state: { from: '/document/113', hudFrom: '/triage?bundle=batch-42&doc=113' },
  })
  await confirmSplit()
  expect(await screen.findByTestId('where')).toHaveTextContent(/^\/triage\?bundle=batch-42 /)
})

test('without an origin a confirmed split returns to triage', async () => {
  renderSplit()
  await confirmSplit()
  expect(await screen.findByTestId('where')).toHaveTextContent(/^\/triage /)
})

test('an origin that is not an in-app path is ignored', async () => {
  for (const from of ['https://evil.example/x', '//evil.example/x', '/\\evil.example']) {
    renderSplit({ pathname: '/document/113/slice', state: { from } })
    await confirmSplit()
    expect(await screen.findByTestId('where')).toHaveTextContent(/^\/triage /)
    cleanup()
  }
})

test('Keep as one returns to the origin', async () => {
  const fetch = renderSplit(FROM_TRIAGE, {}, true)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /Keep as one/ }))
  expect(await screen.findByTestId('where')).toHaveTextContent(
    /^\/triage\?bundle=batch-42&doc=113 /,
  )
  const post = fetch.mock.calls.map(([x]) => x).find((x) => x.method === 'POST')
  expect(new URL(post?.url ?? '').pathname).toBe('/api/v1/slicing/documents/113/keep')
})

test('Keep as one without an origin returns to the document', async () => {
  renderSplit(undefined, {}, true)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /Keep as one/ }))
  expect(await screen.findByTestId('where')).toHaveTextContent(/^\/document\/113 /)
})

test('Keep as one from the HUD hands the HUD its own origin back', async () => {
  renderSplit(
    {
      pathname: '/document/113/slice',
      state: { from: '/document/113', hudFrom: '/triage?bundle=batch-42&doc=113' },
    },
    {},
    true,
  )
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /Keep as one/ }))
  expect(await screen.findByTestId('where')).toHaveTextContent(
    '/document/113 {"from":"/triage?bundle=batch-42&doc=113"}',
  )
})

test('Escape returns to the origin', async () => {
  renderSplit(FROM_TRIAGE)
  await screen.findByText('Split d-113')
  const user = userEvent.setup()
  await user.keyboard('{Escape}')
  expect(await screen.findByTestId('where')).toHaveTextContent(
    /^\/triage\?bundle=batch-42&doc=113 /,
  )
})

test('the breadcrumb names where it leads and goes there', async () => {
  renderSplit(FROM_TRIAGE)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('link', { name: 'Triage ›' }))
  expect(await screen.findByTestId('where')).toHaveTextContent(
    /^\/triage\?bundle=batch-42&doc=113 /,
  )
})

test('the breadcrumb of a split started in a case names the case', async () => {
  renderSplit({ pathname: '/document/113/slice', state: { from: '/cases/ADV-024-A' } })
  expect(await screen.findByRole('link', { name: 'ADV-024-A ›' })).toHaveAttribute(
    'href',
    '/cases/ADV-024-A',
  )
})

test('the breadcrumb without an origin leads to the document', async () => {
  renderSplit()
  expect(await screen.findByRole('link', { name: 'd-113 ›' })).toHaveAttribute(
    'href',
    '/document/113',
  )
})

test('a document that carries your own work is not replaced, and says why', async () => {
  renderSplit(FROM_TRIAGE, {
    'POST /api/v1/slicing/documents/113/confirm': {
      status: 409,
      body: {
        code: 'has_user_data',
        detail: 'The document has your own work attached: pins',
      },
    },
  })
  await confirmSplit()
  expect(await screen.findByText(/your own work attached: pins/)).toBeVisible()
  expect(screen.queryByTestId('where')).toBeNull()
})

test('edited fields are given up only after the user agrees, with the same cuts', async () => {
  const sent: unknown[] = []
  const fetch = renderSplit(FROM_TRIAGE, {
    'POST /api/v1/slicing/documents/113/confirm': {
      status: 409,
      body: {
        code: 'has_user_edits',
        detail: 'The document has your own work attached: edited sender',
      },
    },
  })
  const posts = async () => {
    const requests = fetch.mock.calls.map(([r]) => r).filter((r) => r.method === 'POST')
    sent.splice(0, sent.length, ...(await Promise.all(requests.map((r) => r.clone().json()))))
    return sent
  }
  await confirmSplit()
  const dialog = await screen.findByRole('dialog')
  expect(within(dialog).getByText(/edited sender\. These edits will be lost/)).toBeVisible()
  const user = userEvent.setup()
  // The page's own shortcuts are off under the dialog.
  await user.keyboard('{Escape}')
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.queryByTestId('where')).toBeNull()
  expect(await posts()).toHaveLength(1)

  await user.click(screen.getByRole('button', { name: /^Confirm/ }))
  await user.click(
    within(await screen.findByRole('dialog')).getByRole('button', { name: 'Split anyway' }),
  )
  await waitFor(async () => expect(await posts()).toHaveLength(3))
  expect(sent[2]).toEqual({ ...(sent[0] as object), discard_edits: true })
})

test('a document that is not held offers no keep button', async () => {
  renderSplit()
  await screen.findByText('Split d-113')
  expect(screen.queryByRole('button', { name: /Keep as one/ })).toBeNull()
})

test.each([
  [0, null],
  [1, 'The AI could not check 1 page break. Check it yourself or run the proposal again.'],
  [4, 'The AI could not check 4 page breaks. Check them yourself or run the proposal again.'],
])('says how many page breaks the AI could not check (%i)', async (failed, text) => {
  stubApi({ 'GET /api/v1/slicing/77': { body: { ...view, ai_failed: failed } } })
  renderAt(
    '/ingest/slice/77',
    <Routes>
      <Route path="/ingest/slice/:batchId" element={<SlicingPage />} />
    </Routes>,
  )
  await screen.findByRole('button', { name: /^Confirm/ })
  if (text === null) expect(screen.queryByText(/could not check/)).not.toBeInTheDocument()
  else expect(screen.getByRole('status')).toHaveTextContent(text)
})

test.each([
  [true, 1],
  [false, 0],
])('shows the agent notice only for a suggestion (%s)', async (suggested, notices) => {
  stubApi({ 'GET /api/v1/slicing/77': { body: { ...view, suggested_by_agent: suggested } } })
  renderAt(
    '/ingest/slice/77',
    <Routes>
      <Route path="/ingest/slice/:batchId" element={<SlicingPage />} />
    </Routes>,
  )
  expect(await screen.findByRole('button', { name: 'Split after page 2' })).toBeVisible()
  expect(screen.queryAllByText(/suggested by an agent/)).toHaveLength(notices)
})

test('a held PDF opened without a proposal starts one', async () => {
  const held = { ...view, batch_id: null, document_id: 12, held_for_split: true }
  const fetch = stubApi({
    'GET /api/v1/slicing/documents/12': {
      body: { ...held, status: 'not_started', page_count: 0, pages: [], proposed_cuts: [] },
    },
    'POST /api/v1/slicing/documents/12': { body: held },
  })
  renderAt(
    '/document/12/slice',
    <Routes>
      <Route path="/document/:docId/slice" element={<SlicingPage />} />
    </Routes>,
  )
  expect(await screen.findByRole('button', { name: 'Split after page 2' })).toBeVisible()
  expect(fetch.mock.calls.filter(([r]) => r.method === 'POST')).toHaveLength(1)
})

test('a part can be a forwarded letter, by button or the F key, and is indented by level', async () => {
  const fetch = stubApi({
    'GET /api/v1/slicing/77': { body: { ...view, proposed_cuts: [] } },
    'POST /api/v1/slicing/77/confirm': { body: { document_ids: [1, 2, 3] } },
  })
  renderAt(
    '/ingest/slice/77',
    <Routes>
      <Route path="/ingest/slice/:batchId" element={<SlicingPage />} />
      <Route path="/triage" element={<Where />} />
    </Routes>,
  )
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Split after page 1' }))
  await user.click(screen.getByRole('button', { name: 'Split after page 2' }))
  expect(screen.getByText(/Forwarded letter: passed on by the letter above/)).toBeVisible()
  await user.click(nth('Forwarded letter', 0))
  expect(nth('Forwarded letter', 0)).toHaveAttribute('aria-pressed', 'true')
  // a forwarded letter is not a new letter; its attachment sits one level deeper
  expect(screen.getByText(/3 pages · 3 documents · 1 letter$/)).toBeVisible()
  const card = (p: number) => screen.getByRole('button', { name: `Open page ${p}` }).parentElement
  expect([1, 2, 3].map((p) => card(p)?.style.marginLeft)).toEqual(['0px', '24px', '48px'])
  // move the highlight from the gap after page 1 to the one after page 2
  await user.keyboard('{ArrowDown}f')
  expect(nth('Forwarded letter', 1)).toHaveAttribute('aria-pressed', 'true')
  expect(card(3)?.style.marginLeft).toBe('24px')
  await user.click(screen.getByRole('button', { name: /^Confirm/ }))
  await waitFor(async () => {
    const r = fetch.mock.calls.map(([x]) => x).find((x) => x.method === 'POST')
    expect(await r?.clone().json()).toEqual({
      cuts: [
        { page: 1, kind: 'forwarded' },
        { page: 2, kind: 'forwarded' },
      ],
      discard: [],
      discard_edits: false,
    })
  })
})

test('the page viewer offers the three kinds and sets forwarded with F', async () => {
  renderPage()
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Open page 3' }))
  const dialog = within(screen.getByRole('dialog'))
  for (const name of ['New letter', 'Forwarded letter', 'Attachment'])
    expect(dialog.getByRole('button', { name })).toBeVisible()
  await user.keyboard('f')
  expect(dialog.getByRole('button', { name: 'Forwarded letter' })).toHaveAttribute(
    'aria-pressed',
    'true',
  )
})

test('a discarded covering part carries its kind to the next kept part', () => {
  const cuts = new Map<number, Kind>([
    [1, 'letter'],
    [2, 'forwarded'],
    [3, 'attachment'],
  ])
  const shape = (discarded: number[]) =>
    planParts([1, 2, 3, 4], cuts, new Set(discarded)).map((p) => [p.kind, p.level])
  expect(shape([])).toEqual([
    ['letter', 0],
    ['letter', 0],
    ['forwarded', 1],
    ['attachment', 2],
  ])
  expect(shape([3])).toEqual([
    ['letter', 0],
    ['letter', 0],
    ['forwarded', 1],
  ])
  expect(shape([2, 3])).toEqual([
    ['letter', 0],
    ['letter', 0],
  ])
  // a discarded first part: the next kept one opens the first bundle
  expect(planParts([1, 2], new Map([[1, 'attachment']]), new Set([1]))[0]?.kind).toBe('letter')
})
