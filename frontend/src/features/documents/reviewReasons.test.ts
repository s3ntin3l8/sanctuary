import { expect, test } from 'vitest'

import { lacksProceeding, openReasons, reviewReasonLabel } from './reviewReasons'

test('a missing proceeding is labelled but never open work', () => {
  const doc = { review_reasons: ['pending_confirmation', 'missing_proceeding'] }
  expect(reviewReasonLabel('missing_proceeding')).toBe('no proceeding assigned')
  expect(lacksProceeding(doc)).toBe(true)
  expect(openReasons(doc)).toEqual([])
  expect(openReasons({ review_reasons: ['missing_proceeding', 'missing_sender'] })).toEqual([
    'missing_sender',
  ])
})
