import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useLocation } from 'react-router'
import { expect, test } from 'vitest'

import { renderAt, stubApi } from '../test/render'
import { CommandPalette } from './CommandPalette'

const empty = { documents: [], bundles: [], cases: [], contacts: [], total: 0 }

test('palette exposes Settings (no nameless Contacts page) and resets an empty query', async () => {
  stubApi({ 'GET /api/v1/search': { body: empty } })
  renderAt('/', <CommandPalette open onClose={() => {}} />)
  const dialog = screen.getByRole('dialog', { name: 'Command palette' })
  expect(within(dialog).queryByRole('button', { name: 'Contacts' })).not.toBeInTheDocument()
  expect(within(dialog).getByRole('button', { name: 'Costs' })).toBeVisible()
  expect(within(dialog).getByRole('button', { name: 'Settings' })).toBeVisible()
  const user = userEvent.setup()
  await user.type(screen.getByLabelText('Search'), 'Nobody')
  await user.click(await screen.findByRole('button', { name: 'Reset search' }))
  expect(screen.getByLabelText('Search')).toHaveValue('')
  expect(screen.getByLabelText('Search')).toHaveFocus()
  expect(screen.getByRole('button', { name: 'Settings' })).toBeVisible()
})

test('palette shows request failure with a working retry rather than no results', async () => {
  const fetch = stubApi({ 'GET /api/v1/search': { body: empty } })
  fetch.mockImplementationOnce(async () =>
    Response.json({ detail: 'Unavailable', code: 'unavailable' }, { status: 503 }),
  )
  renderAt('/', <CommandPalette open onClose={() => {}} />)
  const user = userEvent.setup()
  await user.type(screen.getByLabelText('Search'), 'Weber')
  expect(await screen.findByRole('alert')).toHaveTextContent('Search failed: Unavailable')
  expect(screen.queryByText(/No results/)).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: 'Retry search' }))
  await waitFor(() => expect(screen.getByText(/No results/)).toBeVisible())
})

test('Enter immediately after typing searches the current text instead of activating stale navigation', async () => {
  function Page() {
    const location = useLocation()
    return (
      <>
        <span>{location.pathname + location.search}</span>
        <CommandPalette open onClose={() => {}} />
      </>
    )
  }
  stubApi({ 'GET /api/v1/search': { body: empty } })
  renderAt('/', <Page />)
  await userEvent.setup().type(screen.getByLabelText('Search'), 'Weber{Enter}')
  expect(await screen.findByText('/search?q=Weber')).toBeVisible()
})

test('palette shows the document number with its bundle and opens document and bundle', async () => {
  function Page() {
    const location = useLocation()
    return (
      <>
        <span data-testid="at">{location.pathname + location.search}</span>
        <CommandPalette open onClose={() => {}} />
      </>
    )
  }
  stubApi({
    'GET /api/v1/search': {
      body: {
        documents: [
          { id: 126, title: 'Klage', case_id: 'ADV-024-A', batch_id: 42, triage_key: 'batch-42' },
        ],
        bundles: [{ batch_id: 42, key: 'batch-42', title: 'Mail vom Montag', doc_count: 2 }],
        cases: [],
        contacts: [],
        total: 2,
      },
    },
  })
  renderAt('/', <Page />)
  const user = userEvent.setup()
  expect(screen.getByLabelText('Search')).toHaveAttribute(
    'placeholder',
    'Search cases, documents, contacts, or d-126…',
  )
  await user.type(screen.getByLabelText('Search'), '126')
  const doc = await screen.findByRole('button', { name: /Klage/ })
  expect(doc).toHaveTextContent('d-126 · ib-0042 · ADV-024-A')
  const labels = screen.getAllByText(/^(Documents|Bundles)$/).map((e) => e.textContent)
  expect(labels).toEqual(['Documents', 'Bundles'])
  await user.click(screen.getByRole('button', { name: /Mail vom Montag/ }))
  expect(screen.getByTestId('at')).toHaveTextContent('/triage?bundle=batch-42')
})

test('an ib- search lists the bundle before the documents', async () => {
  stubApi({
    'GET /api/v1/search': {
      body: {
        ...empty,
        bundles: [{ batch_id: 42, key: 'batch-42', title: 'Mail vom Montag', doc_count: 1 }],
        total: 1,
      },
    },
  })
  renderAt('/', <CommandPalette open onClose={() => {}} />)
  await userEvent.setup().type(screen.getByLabelText('Search'), 'ib-42')
  expect(await screen.findByRole('button', { name: /Mail vom Montag/ })).toHaveTextContent(
    'ib-0042 · 1 document',
  )
})

test('opening a document from the palette remembers the view it was opened over', async () => {
  function Page() {
    const location = useLocation()
    return (
      <>
        <span data-testid="state">{JSON.stringify(location.state)}</span>
        <span data-testid="at">{location.pathname}</span>
        <CommandPalette open onClose={() => {}} />
      </>
    )
  }
  stubApi({
    'GET /api/v1/search': {
      body: {
        ...empty,
        documents: [{ id: 126, title: 'Klage', case_id: null, batch_id: null, triage_key: null }],
        total: 1,
      },
    },
  })
  renderAt('/triage?bundle=batch-1', <Page />)
  const user = userEvent.setup()
  await user.type(screen.getByLabelText('Search'), 'd-126')
  await user.click(await screen.findByRole('button', { name: /Klage/ }))
  expect(screen.getByTestId('at')).toHaveTextContent('/document/126')
  expect(screen.getByTestId('state')).toHaveTextContent('{"from":"/triage?bundle=batch-1"}')
})
