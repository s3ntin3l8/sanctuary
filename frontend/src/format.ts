const eur = new Intl.NumberFormat('en-GB', { maximumFractionDigits: 0 })

/** "€18,450" */
export function formatEur(amount: number) {
  return `€${eur.format(amount)}`
}

const eurCents = new Intl.NumberFormat('en-GB', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
})

/** "€18,450.00", where the cents matter. */
export function formatEurExact(amount: number) {
  return `€${eurCents.format(amount)}`
}

/** "€195.5k" for KPI tiles. */
export function formatEurCompact(amount: number) {
  if (amount >= 1000) return `€${(amount / 1000).toFixed(1).replace(/\.0$/, '')}k`
  return formatEur(amount)
}

export function pluralize(count: number, noun: string) {
  return `${count} ${noun}${count === 1 ? '' : 's'}`
}

/** "0 KB", "12 KB", "3.0 MB", "1.8 GB" (1 KB = 1024 bytes). */
export function formatBytes(bytes: number) {
  if (bytes === 0) return '0 KB'
  if (bytes < 1024 ** 2) return `${Math.max(1, Math.round(bytes / 1024))} KB`
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`
  return `${(bytes / 1024 ** 3).toFixed(1)} GB`
}

/** "KV" from "Katharina Vogt", "K" from an email. */
export function initials(name: string) {
  const parts = name.split(/[\s@._-]+/).filter(Boolean)
  return parts
    .slice(0, 2)
    .map((p) => p[0]?.toUpperCase() ?? '')
    .join('')
}

/** "d-126", the short way to name a document. */
export function formatDocNumber(id: number) {
  return `d-${id}`
}

/** "ib-0042", the number of a triage bundle. */
export function formatBundleNumber(id: number) {
  return `ib-${String(id).padStart(4, '0')}`
}
