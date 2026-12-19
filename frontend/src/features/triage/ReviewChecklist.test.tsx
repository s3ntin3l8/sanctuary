import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { expect, test } from 'vitest'

import { documentReview } from '../../test/fixtures'
import { renderAt, stubApi } from '../../test/render'
import type { TriageBundle } from '../../api/triage'
import { reviewReasonLabel } from '../documents/reviewReasons'
import { ReviewChecklist } from './ReviewChecklist'

const flagged = {
  ...documentReview,
  review_reasons: ['ocr_unverified'],
  pipeline: {
    ...documentReview.pipeline,
    ocr_unverified: [
      { page: 2, words: ['wohnplatz', 'sicherung'] },
      { page: 5, words: ['muniba', ...Array.from({ length: 10 }, (_, i) => `wort${i}`)] },
    ],
  },
}

test('lists the pages whose OCR text could not be corroborated and lets the user mark them checked', async () => {
  const fetch = stubApi({
    'POST /api/v1/documents/1/ocr-unverified/acknowledge': {
      body: {
        ...flagged,
        review_reasons: [],
        pipeline: { ...flagged.pipeline, ocr_unverified: [] },
      },
    },
  })
  renderAt('/triage', <ReviewChecklist review={{ ...flagged, id: 1 }} />)
  const user = userEvent.setup()

  expect(screen.getByText('OCR text to check on pages 2, 5')).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Details' }))
  expect(screen.getByText('wohnplatz, sicherung')).toBeVisible()
  expect(screen.getByText(/^muniba, wort0.*\+3 more$/)).toBeVisible()

  await user.click(screen.getByRole('button', { name: 'Checked' }))
  await waitFor(() => {
    const sent = fetch.mock.calls.map(([r]) => `${r.method} ${new URL(r.url).pathname}`)
    expect(sent).toContain('POST /api/v1/documents/1/ocr-unverified/acknowledge')
  })
})

test('shows no OCR row once the cross-check found nothing', () => {
  stubApi({})
  renderAt('/triage', <ReviewChecklist review={{ ...documentReview, id: 1, review_reasons: [] }} />)
  expect(screen.queryByText(/OCR text to check/)).not.toBeInTheDocument()
})

test('offers to acknowledge an unresolved email grouping without opening the email sources', async () => {
  const fetch = stubApi({
    'POST /api/v1/triage/bundles/42/sources/acknowledge': { body: {} },
  })
  const bundle = {
    batch_id: 42,
    source_review_reasons: ['unresolved_source_group'],
    documents: [],
  } as unknown as TriageBundle
  renderAt(
    '/triage',
    <ReviewChecklist review={{ ...documentReview, id: 1, review_reasons: [] }} bundle={bundle} />,
  )
  const user = userEvent.setup()
  expect(
    screen.getByText(/could not match all attachments to their letters\. Arrange them in Bundle/),
  ).toBeVisible()
  await user.click(screen.getByRole('button', { name: 'Acknowledge' }))
  await waitFor(() => {
    const sent = fetch.mock.calls.map(([r]) => `${r.method} ${new URL(r.url).pathname}`)
    expect(sent).toContain('POST /api/v1/triage/bundles/42/sources/acknowledge')
  })
})

test('keeps the grouping line next to the open-siblings message', () => {
  stubApi({})
  const bundle = {
    batch_id: 42,
    source_review_reasons: ['unresolved_source_group'],
    documents: [
      { id: 1, title: 'Own', review_reasons: [], summary_pending: false },
      {
        id: 2,
        title: 'Sibling letter',
        review_reasons: ['ocr_unverified'],
        summary_pending: false,
      },
    ],
  } as unknown as TriageBundle
  const clean = {
    ...documentReview,
    id: 1,
    review_reasons: [],
    metadata: [],
    relationships: [],
    evidence_proposals: [],
    summary: { ...documentReview.summary, bullets: [] },
  }
  renderAt('/triage', <ReviewChecklist review={clean} bundle={bundle} />)
  expect(screen.getByText(/Sibling letter/)).toBeVisible()
  expect(screen.getByText(/could not match all attachments to their letters/)).toBeVisible()
  expect(screen.getByRole('button', { name: 'Acknowledge' })).toBeVisible()
})

test('labels the grouping reason readably', () => {
  expect(reviewReasonLabel('unresolved_source_group')).toBe('email grouping to check')
})
