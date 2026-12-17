import { createEvent, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { expect, test } from 'vitest'

import type { Schemas } from '../../api/client'
import { triageBundle } from '../../test/fixtures'
import { renderAt, stubApi } from '../../test/render'

import { BundleTree } from './BundleTree'

/** A DataTransfer stand-in — jsdom has none, the handlers only write to it. */
function dataTransfer() {
  return {
    setData: () => {},
    effectAllowed: '',
    dropEffect: '',
  } as unknown as DataTransfer
}

function renderTree() {
  renderAt('/triage', <BundleTree bundle={triageBundle} activeDocId={null} onSelect={() => {}} />)
}

test('the cover letter leads its group and cannot be dragged away', () => {
  renderTree()
  const rows = screen.getAllByRole('listitem')
  // Begleitschreiben.pdf (2210) is the cover letter, the two others its enclosures.
  expect(rows).toHaveLength(3)
  expect(rows[0]).toHaveAttribute('draggable', 'false')
  expect(rows[1]).toHaveAttribute('draggable', 'true')
  expect(rows[2]).toHaveAttribute('draggable', 'true')
  // The heading does not advertise a drag it cannot do.
  expect(within(rows[0] as HTMLElement).queryByText('drag_indicator')).toBeNull()
  expect(within(rows[1] as HTMLElement).getByText('drag_indicator')).toBeVisible()
})

test('the cover letter cannot be moved into another group', () => {
  const bundle: Schemas['TriageBundle'] = {
    ...triageBundle,
    has_manual_groups: true,
    sub_groups: [
      {
        id: 'batch-42-g0',
        sub_group_id: 1,
        label: 'Klageerwiderung.pdf',
        lead_doc_id: 2210,
        suggested_case_id: null,
        suggested_case_title: null,
        case_confidence: null,
        doc_ids: [2210, 2211, 2212],
      },
      {
        id: 'batch-42-g1',
        sub_group_id: 2,
        label: 'Anlagen',
        lead_doc_id: null,
        suggested_case_id: null,
        suggested_case_title: null,
        case_confidence: null,
        doc_ids: [],
      },
    ],
  }
  renderAt('/triage', <BundleTree bundle={bundle} activeDocId={null} onSelect={() => {}} />)
  const rows = screen.getAllByRole('listitem')
  expect(within(rows[0] as HTMLElement).queryByLabelText(/^Move /)).toBeNull()
  expect(within(rows[1] as HTMLElement).getByLabelText(/^Move /)).toBeVisible()
})

/** jsdom has no layout: give a row a 100px box at the top so clientY picks the zone. */
function layout(row: HTMLElement) {
  row.getBoundingClientRect = () => ({ top: 0, height: 100 }) as DOMRect
}

/** jsdom's drag events drop `clientY`: set it on the event itself. */
function dragAt(type: 'dragOver' | 'drop', el: HTMLElement, clientY: number) {
  const event = createEvent[type](el, { dataTransfer: dataTransfer() })
  Object.defineProperty(event, 'clientY', { value: clientY })
  fireEvent(el, event)
}

async function putBody(fetch: ReturnType<typeof stubApi>) {
  let body: unknown
  await waitFor(async () => {
    const call = fetch.mock.calls.find(([r]) => r.method === 'PUT')
    expect(call).toBeTruthy()
    body = await (call?.[0] as Request).clone().json()
  })
  return { body, url: (fetch.mock.calls.find(([r]) => r.method === 'PUT')?.[0] as Request).url }
}

test('dropping on the middle of a row makes the document belong to it', async () => {
  const fetch = stubApi({
    'PUT /api/v1/triage/bundles/42/documents/2212/parent': { body: triageBundle },
  })
  renderTree()
  const rows = screen.getAllByRole('listitem')
  layout(rows[1] as HTMLElement)

  fireEvent.dragStart(rows[2] as HTMLElement, { dataTransfer: dataTransfer() })
  dragAt('dragOver', rows[1] as HTMLElement, 50)
  expect(rows[1]).toHaveAttribute('data-drop', 'onto')
  dragAt('drop', rows[1] as HTMLElement, 50)

  const { body, url } = await putBody(fetch)
  expect(url).toContain('/documents/2212/parent')
  expect(body).toEqual({ parent_id: 2211 })
})

test('dropping between two rows changes the order', async () => {
  const fetch = stubApi({
    'PUT /api/v1/triage/bundles/42/groups/0/order': { body: triageBundle },
  })
  renderTree()
  const rows = screen.getAllByRole('listitem')
  layout(rows[1] as HTMLElement)

  fireEvent.dragStart(rows[2] as HTMLElement, { dataTransfer: dataTransfer() })
  dragAt('dragOver', rows[1] as HTMLElement, 5)
  expect(rows[1]).toHaveAttribute('data-drop', 'before')
  dragAt('drop', rows[1] as HTMLElement, 5)

  const { body } = await putBody(fetch)
  expect((body as { doc_ids: number[] }).doc_ids).toEqual([2210, 2212, 2211])
})

test('a row that cannot be a parent only takes the order change', () => {
  const bundle: Schemas['TriageBundle'] = {
    ...triageBundle,
    documents: triageBundle.documents.map((d) =>
      d.id === 2211 ? { ...d, is_email_body: true } : d,
    ),
  }
  renderAt('/triage', <BundleTree bundle={bundle} activeDocId={null} onSelect={() => {}} />)
  const rows = screen.getAllByRole('listitem')
  layout(rows[1] as HTMLElement)
  fireEvent.dragStart(rows[2] as HTMLElement, { dataTransfer: dataTransfer() })
  dragAt('dragOver', rows[1] as HTMLElement, 50)
  expect(rows[1]).not.toHaveAttribute('data-drop', 'onto')
})

test('the menu offers the allowed letters and the top level, nothing else', async () => {
  const fetch = stubApi({
    'PUT /api/v1/triage/bundles/42/documents/2212/parent': { body: triageBundle },
  })
  renderTree()
  const select = screen.getByLabelText('Move Anlage B1.pdf to group')
  // Its own parent is not offered; the cover letter's other enclosure is.
  const labels = within(select)
    .getAllByRole('option')
    .map((o) => o.textContent)
  expect(labels).toEqual(['⇄', 'Belongs to Klageerwiderung.pdf', 'Top level'])

  fireEvent.change(select, { target: { value: 'top' } })
  const { body } = await putBody(fetch)
  expect(body).toEqual({ parent_id: null })
})

test('a letter is not offered below a document under it, nor past three levels', () => {
  const bundle: Schemas['TriageBundle'] = {
    ...triageBundle,
    documents: triageBundle.documents.map((d) =>
      d.id === 2212 ? { ...d, parent_id: 2211, depth: 2 } : d,
    ),
  }
  renderAt('/triage', <BundleTree bundle={bundle} activeDocId={null} onSelect={() => {}} />)
  // Klageerwiderung (with an attachment below) cannot go under that attachment,
  // and the attachment cannot get a child (that would be a fourth level).
  const select = screen.getByLabelText('Move Klageerwiderung.pdf to group')
  const labels = within(select)
    .getAllByRole('option')
    .map((o) => o.textContent)
  expect(labels).toEqual(['⇄', 'Top level'])
  const attachment = screen.getByLabelText('Move Anlage B1.pdf to group')
  expect(
    within(attachment)
      .getAllByRole('option')
      .map((o) => o.textContent),
  ).toEqual(['⇄', 'Belongs to Begleitschreiben.pdf', 'Top level'])
})

test('dropping a document never puts it above the cover letter', async () => {
  const fetch = stubApi({
    'PUT /api/v1/triage/bundles/42/groups/0/order': { body: triageBundle },
  })
  renderTree()
  const rows = screen.getAllByRole('listitem')

  // Drag the second document onto the cover letter.
  layout(rows[0] as HTMLElement)
  fireEvent.dragStart(rows[1] as HTMLElement, { dataTransfer: dataTransfer() })
  dragAt('drop', rows[0] as HTMLElement, 2)

  await waitFor(async () => {
    const call = fetch.mock.calls.find(([r]) => r.method === 'PUT')
    expect(call).toBeTruthy()
    const body = (await (call?.[0] as Request).clone().json()) as { doc_ids: number[] }
    expect(body.doc_ids).toEqual([2210, 2211, 2212])
  })
})

test('a document without a proceeding is marked with a text alternative', () => {
  const bundle: Schemas['TriageBundle'] = {
    ...triageBundle,
    documents: triageBundle.documents.map((d) =>
      d.id === 2212 ? { ...d, review_reasons: ['missing_proceeding'] } : d,
    ),
  }
  renderAt('/triage', <BundleTree bundle={bundle} activeDocId={null} onSelect={() => {}} />)
  const rows = screen.getAllByRole('listitem')
  expect(
    within(rows[2] as HTMLElement).getByRole('img', { name: 'no proceeding assigned' }),
  ).toBeVisible()
  expect(screen.getAllByRole('img', { name: 'no proceeding assigned' })).toHaveLength(1)
  // Distinct from the "needs review" dot, which only the document that needs review carries.
  expect(within(rows[2] as HTMLElement).queryByTitle('needs review')).toBeNull()
  expect(screen.getAllByTitle('needs review')).toHaveLength(1)
})
