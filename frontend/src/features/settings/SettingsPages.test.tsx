import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, test, vi } from 'vitest'

import type { Schemas } from '../../api/client'
import { adminUsers, aiSettings, emptyQueue, shellView } from '../../test/fixtures'
import { renderAt, stubApi } from '../../test/render'
import { AdminUsersPage } from '../admin/AdminUsersPage'
import { AccountPage } from './AccountPage'
import { AiPage } from './AiPage'
import { AiLogsPage } from './AiLogsPage'
import { DataPage } from './DataPage'
import { IdentityPage } from './IdentityPage'
import { SettingsLayout } from './SettingsLayout'

const account = {
  email: 'k.vogt@ra-vogt.de',
  display_name: 'Katharina Vogt',
  role: 'admin',
  has_password: true,
}

function postedJson(fetch: ReturnType<typeof stubApi>, method: string, suffix: string) {
  const request = fetch.mock.calls
    .map(([r]) => r)
    .find((r) => r.method === method && r.url.endsWith(suffix))
  return request?.clone().json()
}

test('settings nav hides admin-only tabs for regular users', async () => {
  stubApi({
    'GET /api/v1/shell': { body: { ...shellView, user: { ...shellView.user, role: 'user' } } },
    'GET /api/v1/settings/account': { body: { ...account, role: 'user' } },
  })
  renderAt('/settings/account', <AccountPage />, <SettingsLayout />)
  expect(await screen.findByRole('link', { name: 'Account' })).toBeVisible()
  await waitFor(() =>
    expect(screen.queryByRole('link', { name: 'AI & Models' })).not.toBeInTheDocument(),
  )
  expect(screen.queryByRole('link', { name: 'Users' })).not.toBeInTheDocument()
})

test.each([
  [false, /local · nothing leaves this device/, null],
  [true, /external AI endpoint in use/, '/settings/ai'],
])(
  'the settings header tells where document text goes (external: %s)',
  async (aiExternal, text, href) => {
    stubApi({
      'GET /api/v1/shell': { body: { ...shellView, ai_external: aiExternal } },
      'GET /api/v1/settings/account': { body: account },
    })
    renderAt('/settings/account', <AccountPage />, <SettingsLayout />)
    const banner = await screen.findByRole('banner')
    const note = await within(banner).findByText(text)
    expect(note).toBeVisible()
    if (href) expect(note.closest('a')).toHaveAttribute('href', href)
    else expect(within(banner).queryByRole('link')).not.toBeInTheDocument()
  },
)

test('settings nav keeps Import history inside Settings, with Gmail marked only on its own page', async () => {
  stubApi({
    'GET /api/v1/shell': { body: shellView },
    'GET /api/v1/settings/account': { body: account },
  })
  renderAt('/settings/gmail/import', <AccountPage />, <SettingsLayout />)
  const history = await screen.findByRole('link', { name: /Import history/ })
  expect(history).toHaveAttribute('href', '/settings/gmail/import')
  expect(history).toHaveAttribute('aria-current', 'page')
  expect(screen.getByRole('link', { name: 'Gmail' })).not.toHaveAttribute('aria-current')
})

test('account: saves the display name and surfaces a wrong password', async () => {
  const fetch = stubApi({
    'GET /api/v1/settings/account': { body: account },
    'PUT /api/v1/settings/account/profile': { body: { ...account, display_name: 'K. Vogt' } },
    'PUT /api/v1/settings/account/password': {
      status: 422,
      body: { detail: 'Current password is incorrect.', code: 'wrong_password' },
    },
  })
  renderAt('/settings/account', <AccountPage />)
  const user = userEvent.setup()
  const name = await screen.findByLabelText('Display name')
  await user.clear(name)
  await user.type(name, 'K. Vogt')
  await user.click(screen.getByRole('button', { name: 'Save' }))
  await waitFor(async () =>
    expect(await postedJson(fetch, 'PUT', '/profile')).toEqual({ display_name: 'K. Vogt' }),
  )
  expect(await screen.findByRole('status')).toHaveTextContent('Profile updated')

  const passwordForm = screen.getByRole('button', { name: 'Change password' }).closest('form')
  if (!passwordForm) throw new Error('password form not found')
  await user.type(within(passwordForm).getByLabelText('Current password'), 'nope')
  await user.type(within(passwordForm).getByLabelText('New password'), 'newpassword1')
  await user.click(screen.getByRole('button', { name: 'Change password' }))
  expect(await screen.findByText('Current password is incorrect.')).toBeVisible()

  expect(screen.getByRole('link', { name: /Download my data/ })).toHaveAttribute(
    'href',
    '/api/v1/settings/account/export',
  )
})

test('ai: lists endpoints and switching a role endpoint puts the role', async () => {
  const fetch = stubApi({
    'GET /api/v1/settings/ai': { body: aiSettings },
    'GET /api/v1/settings/ai/health': {
      body: {
        chat: { ok: true, provider: 'ollama', detail: '4 models available' },
        embed: { ok: true, provider: 'ollama', detail: '4 models available' },
        ocr: { ok: false, provider: null, detail: 'HTTP 500' },
      },
    },
    'GET /api/v1/settings/ai/instances/inst_a/models': {
      body: { chat: ['qwen3.5:9b'], embed: ['nomic-embed-text'], ocr: [] },
    },
    'GET /api/v1/settings/ai/instances/inst_b/models': {
      body: { chat: [], embed: [], ocr: ['chandra-ocr'] },
    },
    'PUT /api/v1/settings/ai/roles/ocr': {
      body: {
        role: { ...aiSettings.roles[2], active_id: 'inst_a', model: '' },
        health: { ok: true, provider: 'ollama', detail: '4 models available' },
        warning: null,
        embed_index: aiSettings.embed_index,
      },
    },
  })
  renderAt('/settings/ai', <AiPage />)
  expect((await screen.findAllByText('Ollama · local')).length).toBeGreaterThan(0)
  expect(screen.getAllByText('LM Studio · OCR').length).toBeGreaterThan(0)
  expect(await screen.findByText('HTTP 500')).toBeVisible()
  const ocrEndpoint = screen.getByLabelText('Endpoint', { selector: '#endpoint-ocr' })
  await userEvent.selectOptions(ocrEndpoint, 'inst_a')
  await waitFor(async () =>
    expect(await postedJson(fetch, 'PUT', '/roles/ocr')).toEqual({
      instance_id: 'inst_a',
      model: '',
    }),
  )
})

test('ai: moving a role to another endpoint refreshes the privacy note', async () => {
  const fetch = stubApi({
    'GET /api/v1/shell': { body: shellView },
    'GET /api/v1/settings/ai': { body: aiSettings },
    'GET /api/v1/settings/ai/health': {
      body: {
        chat: { ok: true, provider: 'ollama', detail: '' },
        embed: { ok: true, provider: 'ollama', detail: '' },
        ocr: { ok: true, provider: 'ollama', detail: '' },
      },
    },
    'GET /api/v1/settings/ai/instances/inst_a/models': {
      body: { chat: ['qwen3.5:9b'], embed: ['nomic-embed-text'], ocr: [] },
    },
    'GET /api/v1/settings/ai/instances/inst_b/models': {
      body: { chat: [], embed: [], ocr: ['chandra-ocr'] },
    },
    'PUT /api/v1/settings/ai/roles/ocr': {
      body: {
        role: { ...aiSettings.roles[2], active_id: 'inst_a', model: '' },
        health: { ok: true, provider: 'ollama', detail: '' },
        warning: null,
        embed_index: aiSettings.embed_index,
      },
    },
  })
  const shellCalls = () =>
    fetch.mock.calls.filter(([r]) => new URL(r.url).pathname === '/api/v1/shell').length
  renderAt('/settings/ai', <AiPage />, <SettingsLayout />)
  const ocrEndpoint = await screen.findByLabelText('Endpoint', { selector: '#endpoint-ocr' })
  await waitFor(() => expect(shellCalls()).toBeGreaterThan(0))
  const before = shellCalls()
  await userEvent.selectOptions(ocrEndpoint, 'inst_a')
  await waitFor(() => expect(shellCalls()).toBeGreaterThan(before))
})

const storageView = {
  documents: { bytes: 1.8 * 1024 ** 3, files: 412 },
  mail: { bytes: 3 * 1024 ** 2, files: 1 },
  scans: { bytes: 2048, files: 2 },
  other: { bytes: 0, files: 0 },
  total_bytes: 1.9 * 1024 ** 3,
  total_files: 415,
  database_bytes: 84 * 1024 ** 2,
  free_bytes: 120 * 1024 ** 3,
  complete: true,
}
const dataView = { doc_count: 148, case_count: 12, claim_count: 63, cost_count: 27 }

test('data: the storage card shows each group, the total and the free space', async () => {
  stubApi({
    'GET /api/v1/settings/data': { body: dataView },
    'GET /api/v1/settings/data/storage': { body: storageView },
  })
  renderAt('/settings/data', <DataPage />)
  const row = async (label: string) =>
    (await screen.findByText(label, { selector: 'dt' })).parentElement
  expect(await row('Documents')).toHaveTextContent('1.8 GB · 412 files')
  expect(await row('Mail')).toHaveTextContent('3.0 MB · 1 file')
  expect(await row('Scans')).toHaveTextContent('2 KB · 2 files')
  expect(await row('Other')).toHaveTextContent('0 KB · 0 files')
  expect(await row('Database')).toHaveTextContent('84.0 MB')
  expect(await row('Total of files')).toHaveTextContent('1.9 GB · 415 files')
  expect(await row('Free on disk')).toHaveTextContent('120.0 GB')
  expect(screen.queryByText(/incomplete/)).not.toBeInTheDocument()
})

test('data: the storage card says when the figures are incomplete', async () => {
  stubApi({
    'GET /api/v1/settings/data': { body: dataView },
    'GET /api/v1/settings/data/storage': { body: { ...storageView, complete: false } },
  })
  renderAt('/settings/data', <DataPage />)
  expect(await screen.findByText(/figures are incomplete/)).toBeVisible()
})

test('data: a failed storage request leaves the rest of the page usable', async () => {
  stubApi({
    'GET /api/v1/settings/data': { body: dataView },
    'GET /api/v1/settings/data/storage': {
      status: 500,
      body: { detail: 'Disk not available', code: 'error' },
    },
  })
  renderAt('/settings/data', <DataPage />)
  expect(await screen.findByRole('alert')).toHaveTextContent('Disk not available')
  expect(screen.getByText('148')).toBeVisible()
})

test('data: clearing the workspace needs a confirmation and reports the result', async () => {
  const fetch = stubApi({
    'GET /api/v1/settings/data': { body: dataView },
    'GET /api/v1/settings/data/storage': { body: storageView },
    'POST /api/v1/settings/data/clear-all-data': {
      body: { message: 'Cleared 300 database rows; 12 disk artifacts removed.' },
    },
  })
  renderAt('/settings/data', <DataPage />)
  const user = userEvent.setup()
  expect(await screen.findByText('148')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Clear' }))
  const dialog = screen.getByRole('dialog')
  expect(fetch.mock.calls.some(([r]) => r.method === 'POST')).toBe(false)
  await user.click(within(dialog).getByRole('button', { name: 'Clear workspace' }))
  expect(await screen.findByRole('status')).toHaveTextContent('Cleared 300 database rows')
  // The storage card reloads.
  await waitFor(() =>
    expect(fetch.mock.calls.filter(([r]) => r.url.endsWith('/settings/data/storage'))).toHaveLength(
      2,
    ),
  )
})

test('admin: creates a user and never offers self-destructive actions on yourself', async () => {
  const fetch = stubApi({
    'GET /api/v1/shell': { body: shellView },
    'GET /api/v1/worker-queue': { body: emptyQueue },
    'GET /api/v1/admin/users': { body: adminUsers },
    'POST /api/v1/admin/users': {
      status: 201,
      body: {
        ...adminUsers,
        users: [
          ...adminUsers.users,
          { ...adminUsers.users[1], id: 3, email: 'new@example.com', display_name: null },
        ],
      },
    },
  })
  renderAt('/admin/users', <AdminUsersPage />)
  const user = userEvent.setup()
  expect(await screen.findByText('Users (2)')).toBeVisible()
  const [me, other] = screen.getAllByRole('listitem')
  if (!me || !other) throw new Error('expected two user rows')
  expect(within(me).getByText('you')).toBeVisible()
  expect(within(me).queryByRole('button', { name: 'Delete' })).not.toBeInTheDocument()
  expect(within(other).getByRole('button', { name: 'Delete' })).toBeVisible()

  await user.type(screen.getByLabelText('Email'), 'new@example.com')
  await user.type(screen.getByLabelText('Password'), 'password123') // pragma: allowlist secret
  await user.click(screen.getByRole('button', { name: 'Create' }))
  await waitFor(async () =>
    expect(await postedJson(fetch, 'POST', '/admin/users')).toEqual({
      email: 'new@example.com',
      password: 'password123', // pragma: allowlist secret
      role: 'user',
    }),
  )
  expect(await screen.findByText('Users (3)')).toBeVisible()
})

test('ai: editing an endpoint keeps, replaces or clears the stored key', async () => {
  const fetch = stubApi({
    'GET /api/v1/settings/ai': { body: aiSettings },
    'GET /api/v1/settings/ai/health': {
      body: {
        chat: { ok: true, provider: null, detail: 'ok' },
        embed: { ok: true, provider: null, detail: 'ok' },
        ocr: { ok: true, provider: null, detail: 'ok' },
      },
    },
    'GET /api/v1/settings/ai/instances/inst_a/models': { body: { chat: [], embed: [], ocr: [] } },
    'GET /api/v1/settings/ai/instances/inst_b/models': { body: { chat: [], embed: [], ocr: [] } },
    'PUT /api/v1/settings/ai/instances/inst_b': { body: aiSettings.instances[1] },
  })
  renderAt('/settings/ai', <AiPage />)
  const user = userEvent.setup()
  const bodies = async () =>
    Promise.all(
      fetch.mock.calls
        .map(([r]) => r)
        .filter((r) => r.method === 'PUT')
        .map((r) => r.clone().json()),
    )

  const openSecondEndpoint = async () => {
    const edits = await screen.findAllByRole('button', { name: 'Edit' })
    const second = edits[1]
    if (!second) throw new Error('expected two endpoints')
    await user.click(second)
    return screen.getByRole('dialog')
  }

  // Untouched key field → null (keep).
  let dialog = await openSecondEndpoint()
  await user.click(within(dialog).getByRole('button', { name: 'Save' }))
  await waitFor(async () => expect((await bodies()).at(-1)).toMatchObject({ api_key: null }))
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

  // Remove-the-stored-key checkbox → "" (clear).
  dialog = await openSecondEndpoint()
  await user.click(within(dialog).getByLabelText('Remove the stored key'))
  await user.click(within(dialog).getByRole('button', { name: 'Save' }))
  await waitFor(async () => expect((await bodies()).at(-1)).toMatchObject({ api_key: '' }))
})

test('settings pages explain a 403 instead of rendering nothing', async () => {
  stubApi({
    'GET /api/v1/settings/data': {
      status: 403,
      body: { detail: 'Admin access required', code: 'forbidden' },
    },
  })
  renderAt('/settings/data', <DataPage />)
  expect(await screen.findByRole('alert')).toHaveTextContent(
    'Only an administrator can open this page.',
  )
})

test('ai: warns when the tesseract binary is missing, whichever engine is selected', async () => {
  stubApi({
    'GET /api/v1/settings/ai': { body: { ...aiSettings, tesseract_available: false } },
    'GET /api/v1/settings/ai/health': {
      body: {
        chat: { ok: true, provider: 'ollama', detail: '' },
        embed: { ok: true, provider: 'ollama', detail: '' },
        ocr: { ok: true, provider: 'ollama', detail: '' },
      },
    },
  })
  renderAt('/settings/ai', <AiPage />)
  expect(await screen.findByText(/tesseract binary is not installed/)).toBeVisible()
})

test('ai: the packet hold switch is on by default, saves, and rolls back on an error', async () => {
  const fetch = stubApi({
    'GET /api/v1/settings/ai': { body: aiSettings },
    'GET /api/v1/settings/ai/health': {
      body: {
        chat: { ok: true, provider: 'ollama', detail: '' },
        embed: { ok: true, provider: 'ollama', detail: '' },
        ocr: { ok: true, provider: 'ollama', detail: '' },
      },
    },
    'PUT /api/v1/settings/ai/hold-packets': {
      status: 500,
      body: { detail: 'boom', code: 'error' },
    },
  })
  renderAt('/settings/ai', <AiPage />)
  const user = userEvent.setup()
  const toggle = await screen.findByRole('switch', {
    name: 'Hold email PDFs that look like several letters',
  })
  expect(toggle).toBeChecked()
  await user.click(toggle)
  await waitFor(async () =>
    expect(await postedJson(fetch, 'PUT', '/hold-packets')).toEqual({ enabled: false }),
  )
  // The failed save puts the switch back.
  await waitFor(() => expect(toggle).toBeChecked())
  expect(await screen.findByText('boom')).toBeVisible()
})

test('identity: own-side parties split on lines as well as commas', async () => {
  const identity = {
    own_self: 'Björn Hansen',
    own_parties: ['Haidl Funk'],
    user_context: '',
  }
  const fetch = stubApi({
    'GET /api/v1/settings/identity': { body: identity },
    'PUT /api/v1/settings/identity': { body: identity },
  })
  renderAt('/settings/identity', <IdentityPage />)
  const user = userEvent.setup()
  const parties = await screen.findByLabelText('Own-side parties')
  await user.clear(parties)
  await user.type(parties, 'Haidl Funk{Enter}Hr. Funk{Enter}Andreas Funk, Kanzlei X')
  await user.click(screen.getByRole('button', { name: 'Save' }))
  await waitFor(async () =>
    expect((await postedJson(fetch, 'PUT', '/settings/identity'))?.own_parties).toEqual([
      'Haidl Funk',
      'Hr. Funk',
      'Andreas Funk',
      'Kanzlei X',
    ]),
  )
})

const logRow = {
  ts: '2026-10-11T00:16:53+02:00',
  kind: 'doc',
  scope_id: '64',
  stage: 'claims-p1',
  model: 'gemma',
  provider: 'lmstudio',
  duration_ms: 60000,
  ttfb_ms: 1200,
  status: 'ok',
  error: null,
  doc_id: 64,
  batch_id: 12,
  case_id: null,
  prompt_tokens: 3000,
  completion_tokens: 900,
  reasoning_tokens: null,
  watchdog: null,
  path: 'ib-0012/doc_64.md',
}
const logList = {
  rows: [
    logRow,
    { ...logRow, ts: '2026-10-11T00:15:00+02:00', stage: 'embed', status: 'error', path: null },
  ],
  facets: { kind: ['doc'], stage: ['claims-p1', 'embed'], model: ['gemma'] },
  log_root: '/data/ai_debug',
  ai_debug_capture: true,
}

test('ai logs: a call expands right under its row and shows only that call', async () => {
  stubApi({
    'GET /api/v1/settings/ai/logs': { body: logList },
    'GET /api/v1/settings/ai/logs/view': {
      body: { path: 'ib-0012/doc_64.md', body: '# call: doc_64 | stage=claims-p1' },
    },
  })
  renderAt('/settings/ai/logs', <AiLogsPage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'View call' }))
  const detail = await screen.findByText('# call: doc_64 | stage=claims-p1')
  const row = within(screen.getByRole('table')).getByText('claims-p1').closest('tr')
  expect(row?.nextElementSibling).toContainElement(detail)
  expect(screen.getByRole('link', { name: 'Bundle #12' })).toHaveAttribute(
    'href',
    '/triage?bundle=batch-12',
  )
  // The call without a log file has nothing to expand.
  expect(screen.getAllByRole('button', { name: 'Hide call' })).toHaveLength(1)
  expect(screen.queryByRole('button', { name: 'View call' })).not.toBeInTheDocument()
})

test('ai logs: a call with no recorded dump says so instead of loading forever', async () => {
  stubApi({
    'GET /api/v1/settings/ai/logs': { body: { ...logList, ai_debug_capture: false } },
    'GET /api/v1/settings/ai/logs/view': {
      status: 404,
      body: { detail: 'Log file not found.', code: 'not_found' },
    },
  })
  renderAt('/settings/ai/logs', <AiLogsPage />)
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'View call' }))
  expect(await screen.findByText(/No prompt or response was recorded/)).toBeInTheDocument()
  expect(screen.queryByText('Loading…')).not.toBeInTheDocument()
})

test('ai logs: filters are sent to the server', async () => {
  const fetch = stubApi({ 'GET /api/v1/settings/ai/logs': { body: logList } })
  renderAt('/settings/ai/logs', <AiLogsPage />)
  const user = userEvent.setup()
  await user.selectOptions(await screen.findByRole('combobox', { name: 'Status' }), 'error')
  await user.type(screen.getByRole('textbox', { name: 'Bundle id' }), '12')
  await waitFor(() => {
    const last = fetch.mock.calls.map(([r]) => r.url).at(-1) ?? ''
    expect(last).toContain('status=error')
    expect(last).toContain('batch_id=12')
  })
})

test('ai logs: the prompt-capture switch lives here', async () => {
  const fetch = stubApi({
    'GET /api/v1/settings/ai/logs': { body: logList },
    'PUT /api/v1/settings/ai/debug-capture': { body: { enabled: false } },
  })
  renderAt('/settings/ai/logs', <AiLogsPage />)
  const user = userEvent.setup()
  const toggle = await screen.findByRole('switch', { name: 'Record full AI prompts and responses' })
  expect(toggle).toBeChecked()
  await user.click(toggle)
  await waitFor(async () =>
    expect(await postedJson(fetch, 'PUT', '/debug-capture')).toEqual({ enabled: false }),
  )
})

const verifierOff = {
  enabled: false,
  instance_id: null,
  endpoint_label: null,
  model: '',
  groups: [],
  all_cases: false,
  case_ids: [],
  is_external: false,
  batch: false,
  batch_supported: false,
  batch_pending: 0,
}

test('ai: the verifier warns before document text leaves the machine, and saves its scope', async () => {
  const cloud = {
    ...aiSettings.instances[0],
    id: 'inst_cloud',
    label: 'Anthropic',
    base_url: 'https://api.anthropic.com',
    has_api_key: true,
    is_external: true,
  }
  const saved = {
    ...verifierOff,
    enabled: true,
    instance_id: 'inst_cloud',
    endpoint_label: 'Anthropic',
    model: 'claude-opus-5',
    groups: ['claims'],
    all_cases: true,
    is_external: true,
  }
  const fetch = stubApi({
    'GET /api/v1/settings/ai': {
      body: { ...aiSettings, instances: [...aiSettings.instances, cloud] },
    },
    'GET /api/v1/settings/ai/verifier': { body: verifierOff },
    'GET /api/v1/settings/ai/instances/inst_cloud/models': {
      body: { chat: ['claude-opus-5'], embed: [], ocr: [] },
    },
    'GET /api/v1/cases': { body: { cases: [], counts_by_status: {}, total: 0 } },
    'PUT /api/v1/settings/ai/verifier': { body: saved },
  })
  renderAt('/settings/ai', <AiPage />)
  const user = userEvent.setup()
  const toggle = await screen.findByRole('switch', { name: 'Verify AI output with a second model' })
  expect(toggle).not.toBeChecked()
  expect(screen.queryByText(/leave this machine/)).not.toBeInTheDocument()

  await user.selectOptions(
    screen.getByLabelText('Endpoint', { selector: '#verifier-endpoint' }),
    'inst_cloud',
  )
  expect(screen.getByText(/leave this machine/)).toBeVisible()
  await user.selectOptions(
    await screen.findByLabelText('Model', { selector: '#verifier-model' }),
    'claude-opus-5',
  )
  await user.click(screen.getByRole('checkbox', { name: 'Claims' }))
  await user.click(screen.getByRole('radio', { name: 'All cases, including ones created later' }))
  await user.click(toggle)
  await user.click(screen.getByRole('button', { name: 'Save verifier' }))
  await waitFor(async () =>
    expect(await postedJson(fetch, 'PUT', '/settings/ai/verifier')).toEqual({
      enabled: true,
      instance_id: 'inst_cloud',
      model: 'claude-opus-5',
      groups: ['claims'],
      all_cases: true,
      case_ids: [],
    }),
  )
})

test('ai: the batch switch shows only for a supported endpoint, saves, and counts waiting checks', async () => {
  const cloud = {
    ...aiSettings.instances[0],
    id: 'inst_cloud',
    label: 'Anthropic',
    base_url: 'https://api.anthropic.com',
  }
  const view = {
    ...verifierOff,
    enabled: true,
    instance_id: 'inst_cloud',
    endpoint_label: 'Anthropic',
    model: 'claude-opus-5',
    groups: ['claims'],
    all_cases: true,
    batch_supported: true,
  }
  const fetch = stubApi({
    'GET /api/v1/settings/ai': {
      body: { ...aiSettings, instances: [...aiSettings.instances, cloud] },
    },
    'GET /api/v1/settings/ai/verifier': { body: { ...view, batch_pending: 3 } },
    'GET /api/v1/settings/ai/instances/inst_cloud/models': {
      body: { chat: ['claude-opus-5'], embed: [], ocr: [] },
    },
    'GET /api/v1/cases': { body: { cases: [], counts_by_status: {}, total: 0 } },
    'PUT /api/v1/settings/ai/verifier': { body: view },
  })
  renderAt('/settings/ai', <AiPage />)
  const user = userEvent.setup()
  const toggle = await screen.findByRole('switch', { name: 'Send checks in batches' })
  expect(toggle).not.toBeChecked()
  expect(toggle).toHaveAccessibleDescription(/Half the price/)
  expect(screen.getByText('3 checks are waiting for an answer')).toBeVisible()
  await user.click(toggle)
  await user.click(screen.getByRole('button', { name: 'Save verifier' }))
  await waitFor(async () =>
    expect(await postedJson(fetch, 'PUT', '/settings/ai/verifier')).toMatchObject({ batch: true }),
  )
})

test('ai: the batch switch is hidden when unsupported or after picking another endpoint', async () => {
  const other = { ...aiSettings.instances[0], id: 'inst_other', label: 'Other' }
  const cloud = { ...aiSettings.instances[0], id: 'inst_cloud', label: 'Anthropic' }
  const stub = (view: object) =>
    stubApi({
      'GET /api/v1/settings/ai': {
        body: { ...aiSettings, instances: [...aiSettings.instances, cloud, other] },
      },
      'GET /api/v1/settings/ai/verifier': { body: view },
      'GET /api/v1/settings/ai/instances/inst_cloud/models': {
        body: { chat: [], embed: [], ocr: [] },
      },
      'GET /api/v1/settings/ai/instances/inst_other/models': {
        body: { chat: [], embed: [], ocr: [] },
      },
      'GET /api/v1/cases': { body: { cases: [], counts_by_status: {}, total: 0 } },
      'PUT /api/v1/settings/ai/verifier': { body: verifierOff },
    })
  let fetch = stub({
    ...verifierOff,
    instance_id: 'inst_cloud',
    batch_supported: false,
    batch_pending: 1,
  })
  const first = renderAt('/settings/ai', <AiPage />)
  expect(await screen.findByText('1 check is waiting for an answer')).toBeVisible()
  expect(screen.queryByRole('switch', { name: 'Send checks in batches' })).not.toBeInTheDocument()
  first.unmount()

  fetch = stub({ ...verifierOff, instance_id: 'inst_cloud', batch_supported: true })
  renderAt('/settings/ai', <AiPage />)
  const user = userEvent.setup()
  expect(await screen.findByRole('switch', { name: 'Send checks in batches' })).toBeVisible()
  expect(screen.queryByText(/waiting for an answer/)).not.toBeInTheDocument()
  await user.selectOptions(
    screen.getByLabelText('Endpoint', { selector: '#verifier-endpoint' }),
    'inst_other',
  )
  expect(screen.queryByRole('switch', { name: 'Send checks in batches' })).not.toBeInTheDocument()
  // The stored value stays: saving without the switch sends no `batch`.
  await user.click(screen.getByRole('button', { name: 'Save verifier' }))
  await waitFor(async () =>
    expect(await postedJson(fetch, 'PUT', '/settings/ai/verifier')).not.toHaveProperty('batch'),
  )
})

test('ai: the Hosts card follows endpoint, engine and verifier saves without a reload', async () => {
  // A tiny server: `hosts` is derived from the saved state like hosts_in_use does.
  const urls: Record<string, string> = {
    inst_a: 'http://127.0.0.1:11434',
    inst_b: 'http://gpu-box.lan:1234',
  }
  const server = { engine: 'chandra' as 'chandra' | 'docling', verifier: false }
  const hostOf = (id: string) =>
    new URL(urls[id] ?? '').hostname.replace(/^127\.0\.0\.1$/, 'localhost')
  const hostsNow = (): Schemas['AiHost'][] => {
    const byHost = new Map<string, Schemas['AiHost']['roles']>()
    const addRole = (host: string, role: Schemas['AiHost']['roles'][number]) =>
      byHost.set(host, [...(byHost.get(host) ?? []), role])
    addRole(hostOf('inst_a'), 'chat')
    if (server.engine === 'chandra') addRole(hostOf('inst_b'), 'ocr')
    addRole(hostOf('inst_a'), 'embed')
    if (server.verifier) addRole(hostOf('inst_b'), 'verifier')
    return [...byHost].map(([host, roles]) => ({ host, roles, limit: 2 }))
  }
  const view = (): Schemas['AiSettingsView'] => ({
    ...aiSettings,
    instances: aiSettings.instances.map((i) => ({ ...i, base_url: urls[i.id] ?? i.base_url })),
    extraction_engine: server.engine,
    hosts: hostsNow(),
  })
  const verifierView = (): Schemas['VerifierView'] => ({
    enabled: server.verifier,
    instance_id: 'inst_b',
    model: 'big-model',
    groups: ['summary'],
    all_cases: true,
    case_ids: [],
    endpoint_label: 'LM Studio · OCR',
    is_external: false,
    batch: false,
    batch_supported: false,
    batch_pending: 0,
  })
  const json = (body: unknown) => Response.json(body)
  const fetch = vi.fn(async (request: Request) => {
    const { pathname } = new URL(request.url)
    const key = `${request.method} ${pathname}`
    if (key === 'GET /api/v1/settings/ai') return json(view())
    if (key === 'GET /api/v1/settings/ai/health')
      return json({
        chat: { ok: true, provider: null, detail: 'ok' },
        embed: { ok: true, provider: null, detail: 'ok' },
        ocr: { ok: true, provider: null, detail: 'ok' },
      })
    if (key === 'GET /api/v1/settings/ai/verifier') return json(verifierView())
    if (key === 'GET /api/v1/cases') return json({ cases: [] })
    if (key.startsWith('GET /api/v1/settings/ai/instances/') && pathname.endsWith('/models'))
      return json({ chat: ['big-model'], embed: [], ocr: [] })
    if (key === 'PUT /api/v1/settings/ai/instances/inst_b') {
      const body = (await request.json()) as { base_url: string }
      urls.inst_b = body.base_url
      return json(view().instances[1])
    }
    if (key === 'PUT /api/v1/settings/ai/extraction-engine') {
      const body = (await request.json()) as { engine: 'chandra' | 'docling' }
      server.engine = body.engine
      return json(body)
    }
    if (key === 'PUT /api/v1/settings/ai/verifier') {
      const body = (await request.json()) as { enabled: boolean }
      server.verifier = body.enabled
      return json(verifierView())
    }
    throw new Error(`unexpected request: ${key}`)
  })
  vi.stubGlobal('fetch', fetch)
  renderAt('/settings/ai', <AiPage />)
  const user = userEvent.setup()
  const hostField = (label: RegExp) => screen.findByLabelText(label)

  expect(await hostField(/^gpu-box\.lan · OCR · Parallel/)).toBeVisible()

  // (a) chat and OCR end up on one host after an endpoint edit.
  const edits = await screen.findAllByRole('button', { name: 'Edit' })
  await user.click(edits[1] as HTMLElement)
  const dialog = screen.getByRole('dialog')
  const url = within(dialog).getByLabelText('Base URL')
  await user.clear(url)
  await user.type(url, 'http://127.0.0.1:1234')
  await user.click(within(dialog).getByRole('button', { name: 'Save' }))
  expect(await hostField(/^localhost · Chat, OCR, Embeddings · Parallel/)).toBeVisible()
  expect(screen.queryByLabelText(/^gpu-box\.lan/)).not.toBeInTheDocument()

  // The verifier moves to another host; point inst_b back out so a new row can appear.
  urls.inst_b = 'http://gpu-box.lan:1234'

  // (b) dropping Chandra removes the OCR role from the host.
  await user.click(screen.getByLabelText(/^Docling \+ Tesseract/))
  await waitFor(() => expect(screen.queryByLabelText(/Chat, OCR, Embeddings ·/)).toBeNull())
  expect(await hostField(/^localhost · Chat, Embeddings · Parallel/)).toBeVisible()

  // (c) switching the verifier on adds the verifier's host.
  await user.click(
    await screen.findByRole('switch', { name: 'Verify AI output with a second model' }),
  )
  await user.click(screen.getByRole('button', { name: 'Save verifier' }))
  expect(await hostField(/^gpu-box\.lan · Verifier · Parallel/)).toBeVisible()
})
