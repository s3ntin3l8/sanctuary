import { useEffect } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router'

import { useSearch } from '../../api/shell'
import { formatBundleNumber, formatDocNumber, pluralize } from '../../format'
import type { HudOrigin } from '../documents/useOpenDocument'
import { Badge } from '../../ui/Badge'
import { Button } from '../../ui/Button'
import { Icon } from '../../ui/Icon'
import { QueryState } from '../../ui/QueryState'

/** Full search results (the palette shows the first few of each kind). */
export function SearchPage() {
  const [params, setParams] = useSearchParams()
  const q = params.get('q') ?? ''
  const { pathname, search } = useLocation()
  const origin: HudOrigin = { from: pathname + search }
  const bundleFirst = /^\s*ib-/i.test(q)
  const query = useSearch(q, 120)
  useEffect(() => {
    document.title = `${q ? `“${q}” · ` : ''}Search | The Sanctuary`
  }, [q])
  const r = query.isPlaceholderData ? undefined : query.data
  const hasQuery = q.trim().length >= 2
  const empty =
    r && r.documents.length + r.bundles.length + r.cases.length + r.contacts.length === 0
  const bundlesSection = r && (
    <Section title="Bundles" count={r.bundles.length}>
      {r.bundles.map((b) => (
        <li key={b.batch_id}>
          <Link
            to={`/triage?bundle=${encodeURIComponent(b.key)}`}
            className="flex items-center gap-2 py-1.5 hover:bg-accent/5"
          >
            <Icon name="inbox" size={14} className="text-muted" />
            <span className="min-w-0 flex-1 truncate">{b.title}</span>
            <span className="shrink-0 font-mono text-[10.5px] whitespace-nowrap text-muted">
              {formatBundleNumber(b.batch_id)} · {pluralize(b.doc_count, 'document')}
            </span>
          </Link>
        </li>
      ))}
    </Section>
  )
  return (
    <div className="mx-auto max-w-[900px] p-6 text-[12px]">
      <form
        className="mb-4 flex items-center gap-2 rounded-xl border border-line bg-card px-3 py-2"
        onSubmit={(e) => {
          e.preventDefault()
          const next = String(new FormData(e.currentTarget).get('q') ?? '').trim()
          setParams(next ? { q: next } : {})
        }}
      >
        <Icon name="search" size={16} className="text-muted" />
        <input
          key={q}
          name="q"
          defaultValue={q}
          aria-label="Search"
          placeholder="Search cases, documents, contacts, or d-126…"
          className="min-w-0 flex-1 bg-transparent text-[14px] outline-none"
          autoFocus
        />
        <Button type="submit" variant="secondary">
          Search
        </Button>
      </form>
      {q.trim().length < 2 && <p className="text-muted">Type at least two characters.</p>}
      {hasQuery && query.error && (
        <div className="space-y-2">
          <QueryState error={query.error} pending={false} />
          <Button variant="secondary" onClick={() => void query.refetch()}>
            Retry search
          </Button>
        </div>
      )}
      {hasQuery && !query.error && query.isFetching && (
        <p role="status" className="py-3 text-muted">
          Searching…
        </p>
      )}
      {hasQuery && !query.error && !query.isFetching && empty && (
        <div className="rounded-xl border border-line bg-card p-6 text-center">
          <p className="mb-3 text-muted">No results for “{q}”. Try another name or keyword.</p>
          <Button variant="secondary" onClick={() => setParams({})}>
            Reset search
          </Button>
        </div>
      )}
      {hasQuery && r && !query.error && (
        <>
          <p className="mb-3 font-mono text-[11px] text-muted">
            {r.total + r.contacts.length} results for “{q}”
          </p>
          {bundleFirst && bundlesSection}
          <Section title="Documents" count={r.documents.length}>
            {r.documents.map((d) => (
              <li key={d.id}>
                <Link
                  to={`/document/${d.id}`}
                  state={origin}
                  className="flex items-center gap-2 py-1.5 hover:bg-accent/5"
                >
                  <Icon name="description" size={14} className="text-muted" />
                  <span className="min-w-0 flex-1 truncate">{d.title}</span>
                  <span className="shrink-0 font-mono text-[10.5px] whitespace-nowrap text-muted">
                    {[
                      formatDocNumber(d.id),
                      d.triage_key && d.batch_id != null ? formatBundleNumber(d.batch_id) : null,
                      d.case_id,
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </span>
                </Link>
              </li>
            ))}
          </Section>
          {!bundleFirst && bundlesSection}
          <Section title="Cases" count={r.cases.length}>
            {r.cases.map((c) => (
              <li key={c.id}>
                <Link
                  to={`/cases/${c.id}`}
                  className="flex items-center gap-2 py-1.5 hover:bg-accent/5"
                >
                  <Icon name="folder" size={14} className="text-muted" />
                  <span className="font-mono text-[10.5px] text-tealink">{c.id}</span>
                  <span className="min-w-0 flex-1 truncate">{c.title}</span>
                  <Badge>{c.status.replace('_', ' ')}</Badge>
                </Link>
              </li>
            ))}
          </Section>
          <Section title="Contacts" count={r.contacts.length}>
            {r.contacts.map((c) => (
              <li key={c.name}>
                <Link
                  to={`/contacts?name=${encodeURIComponent(c.name)}`}
                  className="flex items-center gap-2 py-1.5 hover:bg-accent/5"
                >
                  <Icon name="person" size={14} className="text-muted" />
                  <span className="truncate">{c.name}</span>
                </Link>
              </li>
            ))}
          </Section>
        </>
      )}
    </div>
  )
}

function Section({
  title,
  count,
  children,
}: {
  title: string
  count: number
  children: React.ReactNode
}) {
  if (count === 0) return null
  return (
    <section className="mb-4">
      <h2 className="mb-1 text-[10px] font-bold tracking-[.12em] text-muted uppercase">
        {title} <span className="font-mono normal-case">{count}</span>
      </h2>
      <ul className="divide-y divide-line2 rounded-xl border border-line bg-card px-3">
        {children}
      </ul>
    </section>
  )
}
