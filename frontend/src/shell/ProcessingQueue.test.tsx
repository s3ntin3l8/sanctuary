import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, test } from 'vitest'

import type { Schemas } from '../api/client'
import { emptyQueue } from '../test/fixtures'
import { renderAt, stubApi } from '../test/render'
import { ProcessingQueue } from './ProcessingQueue'

test('queue: says why a document is held back from relationship detection', async () => {
  stubApi({
    'GET /api/v1/worker-queue': {
      body: {
        ...emptyQueue,
        counts: { executing: 0, queued: 2, blocked: 0, failed: 0, ai_inflight: 0 },
        queued: [
          {
            kind: 'doc',
            stage: 'relationships',
            label: 'Schriftsatz vom 02.03.',
            doc_id: 12,
            batch_id: 3,
            doc_count: 1,
            note: 'Waiting for earlier documents of the case',
          },
          {
            kind: 'doc',
            stage: 'embeddings',
            label: 'Ladung',
            doc_id: 13,
            batch_id: 4,
            doc_count: 1,
            note: null,
          },
        ],
      },
    },
  })
  renderAt('/', <ProcessingQueue />)

  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /^Processing queue/ }))
  await user.click(await screen.findByRole('tab', { name: /Queued/ }))

  expect(await screen.findByText('Waiting for earlier documents of the case')).toBeVisible()
  expect(screen.getAllByText('Waiting for earlier documents of the case')).toHaveLength(1)
})

const failedDoc = {
  doc_id: 7,
  batch_id: 2,
  title: 'Klageschrift.pdf',
  stages: [
    { stage: 'enrich', error: 'LLM timeout after 600s', attempt: 3 },
    { stage: 'claims', error: 'upstream enrich failed', attempt: null },
  ],
}

test('queue: opens on Failed when something failed, lists every failed stage and retries the root cause', async () => {
  const fetch = stubApi({
    'GET /api/v1/worker-queue': {
      body: {
        ...emptyQueue,
        counts: { executing: 1, queued: 0, blocked: 0, failed: 1, ai_inflight: 1 },
        executing: [
          {
            kind: 'doc',
            stage: 'embeddings',
            label: 'Ladung',
            doc_id: 13,
            batch_id: 4,
            doc_count: 1,
            started_at: new Date(Date.now() - 95_000).toISOString(),
          },
        ],
        failed: [failedDoc],
        ai_calls: ['enrich:doc:7'],
      },
    },
    'POST /api/v1/documents/7/pipeline/enrich/retry': { body: {} },
  })
  renderAt('/', <ProcessingQueue />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /^Processing queue/ }))

  expect(await screen.findByRole('tab', { name: /Failed/, selected: true })).toBeVisible()
  const link = screen.getByRole('link', { name: 'Klageschrift.pdf' })
  expect(link).toHaveAttribute('href', '/document/7')
  expect(screen.getByText('enrich · claims')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Details for D#7' }))
  expect(screen.getByText('LLM timeout after 600s')).toBeVisible()
  expect(screen.getByText('upstream enrich failed')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Retry' }))
  expect(
    fetch.mock.calls.some(
      ([r]) => r.method === 'POST' && r.url.endsWith('/documents/7/pipeline/enrich/retry'),
    ),
  ).toBe(true)

  await user.click(screen.getByRole('tab', { name: /Active/ }))
  expect(screen.getByText(/running 1m 3\ds/)).toBeVisible()
  expect(screen.getByRole('link', { name: 'Ladung' })).toHaveAttribute('href', '/document/13')
  expect(screen.getByText('AI now: enrich:doc:7')).toBeVisible()
})

test('queue: system strip shows workers, backlog and the GPU gate, and tolerates unknowns', async () => {
  stubApi({
    'GET /api/v1/worker-queue': {
      body: {
        ...emptyQueue,
        system: {
          workers: [
            { name: 'ingest', up: true, concurrency: 4 },
            { name: 'ai', up: false, concurrency: 0 },
            { name: 'maintenance', up: true, concurrency: 1 },
          ],
          queue_depth: { interactive: 1, remote: 4, ingest: 3, ai: 12, maintenance: 0 },
          gpu_gate: {
            holders: ['qwen'],
            waiting: 2,
            hosts: { localhost: { holders: ['qwen'], waiting: 2 } },
          },
        },
      },
    },
  })
  renderAt('/', <ProcessingQueue />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /^Processing queue/ }))
  const strip = await screen.findByLabelText('System status')
  expect(within(strip).getByText('ai down')).toBeVisible()
  expect(
    within(strip).getByText('backlog 1 interactive · 4 remote · 3 ingest · 12 ai · 0 maint'),
  ).toBeVisible()
  expect(within(strip).getByText(/GPU qwen · 2 waiting/)).toBeVisible()
  expect(screen.getByText('All document pipelines idle.')).toBeVisible()
})

const host = (over: Partial<Schemas['HostStatus']>): Schemas['HostStatus'] => ({
  host: 'gpu1',
  roles: ['chat'],
  running: 0,
  by_role: {},
  limit: 2,
  ...over,
})

async function openStrip(hosts: Schemas['HostStatus'][] | null) {
  stubApi({
    'GET /api/v1/worker-queue': {
      body: { ...emptyQueue, system: { ...emptyQueue.system, hosts } },
    },
  })
  renderAt('/', <ProcessingQueue />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /^Processing queue/ }))
  return await screen.findByLabelText('System status')
}

test('queue: one host for every role is one entry, and the host name is the tooltip', async () => {
  const strip = await openStrip([
    host({ roles: ['chat', 'ocr', 'embed', 'verifier'], running: 4, limit: 4 }),
  ])
  const entry = within(strip).getByText('Chat, OCR, Embeddings, Verifier 4/4')
  expect(entry).toHaveAttribute('title', 'gpu1')
})

test('queue: separate hosts are separate entries, unused roles are left out, over the limit shows as is', async () => {
  const strip = await openStrip([
    host({ host: 'a', roles: ['chat'], running: 5, limit: 4 }),
    host({ host: 'b', roles: ['embed'], running: 1, limit: 2 }),
  ])
  const hosts = within(strip).getByLabelText('Model hosts')
  expect(hosts).toHaveTextContent('Chat 5/4 · Embeddings 1/2')
  expect(hosts).not.toHaveTextContent(/OCR|Verifier/)
})

test('queue: a host with unknown numbers shows a question mark; non-admins get no host name', async () => {
  const strip = await openStrip([host({ host: null, running: null, by_role: null })])
  const entry = within(strip).getByText('Chat ?/2')
  expect(entry).not.toHaveAttribute('title')
})

test('queue: the reason the chat host is not full is shown after its entry', async () => {
  const strip = await openStrip([
    host({ roles: ['chat', 'ocr'], running: 1, limit: 4, note: 'waiting for OCR' }),
  ])
  expect(within(strip).getByLabelText('Model hosts')).toHaveTextContent(
    'Chat, OCR 1/4 · waiting for OCR',
  )
})

test('queue: recent tab lists finished stages with their duration', async () => {
  stubApi({
    'GET /api/v1/worker-queue': {
      body: {
        ...emptyQueue,
        system: { workers: null, queue_depth: null, gpu_gate: null, hosts: null },
        recent: [
          {
            doc_id: 5,
            batch_id: 1,
            title: 'Beschluss.pdf',
            stage: 'metadata',
            completed_at: new Date(Date.now() - 5 * 60_000).toISOString(),
            duration_ms: 72_000,
          },
        ],
      },
    },
  })
  renderAt('/', <ProcessingQueue />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /^Processing queue/ }))
  expect(await screen.findByText('Workers: unknown (broker unreachable)')).toBeVisible()
  await user.click(screen.getByRole('tab', { name: /Recent/ }))
  expect(screen.getByRole('link', { name: 'Beschluss.pdf' })).toBeVisible()
  expect(screen.getByText('1m 12s')).toBeVisible()
  expect(screen.getByText('5m')).toBeVisible()
})

test('queue: tabs, numbers and links of blocked work', async () => {
  const fetch = stubApi({
    'GET /api/v1/worker-queue': {
      body: {
        ...emptyQueue,
        counts: { executing: 2, queued: 36, blocked: 3, failed: 0, ai_inflight: 0 },
        blocked: [
          {
            kind: 'email',
            batch_id: 4,
            label: 'Court post',
            note: '2 PDFs to split or keep as one',
            doc_count: 5,
            doc_id: 12,
          },
          {
            kind: 'email',
            batch_id: 5,
            label: 'Shared email',
            note: '1 PDF to split or keep as one',
            doc_count: 1,
            doc_id: null,
          },
          {
            kind: 'scan',
            batch_id: 9,
            label: 'Scan #9 — stack.pdf',
            note: 'Ready — review cuts',
            doc_count: 0,
            doc_id: null,
          },
        ],
      },
    },
  })
  renderAt('/', <ProcessingQueue />)
  const user = userEvent.setup()
  const badge = await screen.findByRole('button', { name: 'Processing queue, 41' })
  await user.click(badge)

  expect(screen.getByText('2 active · 36 queued · 3 blocked · 0 failed')).toBeVisible()
  expect(screen.getAllByRole('tab').map((t) => t.textContent)).toEqual([
    'Active2',
    'Queued36',
    'Blocked3',
    'Failed0',
    'Recent',
  ])
  expect(screen.getByRole('tab', { name: /Active/, selected: true })).toBeVisible()
  await user.click(screen.getByRole('tab', { name: /Blocked/ }))
  expect(screen.getByText('2 PDFs to split or keep as one · 5 docs waiting')).toBeVisible()
  expect(screen.queryByRole('link', { name: 'Shared email' })).not.toBeInTheDocument()
  expect(screen.getByText('Shared email')).toBeVisible()
  expect(screen.getByRole('link', { name: 'Scan #9 — stack.pdf' })).toHaveAttribute(
    'href',
    '/ingest/slice/9',
  )
  const email = screen.getByRole('link', { name: 'Court post' })
  expect(email).toHaveAttribute('href', '/document/12/slice')
  await user.click(email)
  await waitFor(() => expect(screen.queryByRole('tablist')).not.toBeInTheDocument())
  // A plain link (it must also work in a new tab): the slice page starts the proposal.
  expect(fetch.mock.calls.some(([r]) => r.method === 'POST')).toBe(false)
})

test('queue: an empty Queued tab does not claim all is done while work is blocked', async () => {
  stubApi({
    'GET /api/v1/worker-queue': {
      body: {
        ...emptyQueue,
        counts: { executing: 0, queued: 0, blocked: 1, failed: 0, ai_inflight: 0 },
      },
    },
  })
  renderAt('/', <ProcessingQueue />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: /^Processing queue/ }))
  await user.click(screen.getByRole('tab', { name: /Queued/ }))
  expect(screen.getByText(/see Blocked/)).toBeVisible()
  expect(screen.queryByText(/every document is being processed or done/)).not.toBeInTheDocument()
})
