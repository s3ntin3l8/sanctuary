import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router'
import { expect, test } from 'vitest'

import { DocumentLink } from './DocumentLink'

function Hud() {
  const { pathname, hash, state } = useLocation()
  return <p data-testid="hud">{JSON.stringify({ pathname, hash, state })}</p>
}

function renderLink(
  start: unknown,
  link: React.ReactNode = <DocumentLink id={7}>Open</DocumentLink>,
) {
  render(
    <MemoryRouter initialEntries={[start as string]}>
      <Routes>
        <Route path="/document/:id" element={<Hud />} />
        <Route path="*" element={link} />
      </Routes>
    </MemoryRouter>,
  )
}

test('remembers the current path and search as the way back', async () => {
  renderLink('/triage?bundle=batch-96&doc=242')
  await userEvent.click(screen.getByRole('link', { name: 'Open' }))
  expect(JSON.parse(screen.getByTestId('hud').textContent ?? '')).toEqual({
    pathname: '/document/7',
    hash: '',
    state: { from: '/triage?bundle=batch-96&doc=242' },
  })
})

test('carries a passage hash', async () => {
  renderLink(
    '/cases/X',
    <DocumentLink id={7} hash="p=abc">
      Open
    </DocumentLink>,
  )
  await userEvent.click(screen.getByRole('link', { name: 'Open' }))
  expect(JSON.parse(screen.getByTestId('hud').textContent ?? '').hash).toBe('#p=abc')
})

test('from a document keeps its focused passage in the way back', async () => {
  function Doc() {
    const { pathname, state } = useLocation()
    return (
      <>
        <p data-testid="at">{JSON.stringify({ pathname, state })}</p>
        <DocumentLink id={7}>Open</DocumentLink>
      </>
    )
  }
  render(
    <MemoryRouter initialEntries={['/document/3#p=p1']}>
      <Routes>
        <Route path="/document/:id" element={<Doc />} />
      </Routes>
    </MemoryRouter>,
  )
  await userEvent.click(screen.getByRole('link', { name: 'Open' }))
  expect(JSON.parse(screen.getByTestId('at').textContent ?? '')).toMatchObject({
    pathname: '/document/7',
    state: { from: '/document/3#p=p1' },
  })
})
