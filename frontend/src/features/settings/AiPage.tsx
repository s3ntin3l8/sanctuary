import { type FormEvent, useState } from 'react'

import type { Schemas } from '../../api/client'
import { useCasesDirectory } from '../../api/cases'
import {
  useAiSettings,
  useCreateInstance,
  useDeleteInstance,
  useInstanceModels,
  useReindex,
  useReindexStatus,
  useRoleHealth,
  useSetHostLimit,
  useSetEngine,
  useSetHoldPackets,
  useSetRole,
  useSetVerifier,
  useTestInstance,
  useUpdateInstance,
  useVerifierSettings,
} from '../../api/settings'
import { Badge } from '../../ui/Badge'
import { Button } from '../../ui/Button'
import { ConfirmDialog } from '../../ui/ConfirmDialog'
import { Field, inputClass } from '../../ui/Field'
import { Icon } from '../../ui/Icon'
import { Modal } from '../../ui/Modal'
import { SettingsCard } from '../../ui/SettingsCard'
import { TextField } from '../../ui/TextField'
import { QueryState } from '../../ui/QueryState'
import { Toggle } from '../../ui/Toggle'
import { useToast } from '../../ui/toast'

type Instance = Schemas['AiInstance']
type Health = Schemas['AiHealth']
type RoleName = Schemas['AiRole']['role']

const ROLE_ICONS: Record<RoleName, string> = {
  chat: 'forum',
  embed: 'scatter_plot',
  ocr: 'document_scanner',
}

export function AiPage() {
  const settingsQuery = useAiSettings()
  const settings = settingsQuery.data
  const [editing, setEditing] = useState<Instance | 'new' | null>(null)
  if (!settings) return <QueryState error={settingsQuery.error} pending={settingsQuery.isPending} />
  return (
    <>
      <SettingsCard
        title="Connections"
        description="Local AI endpoints (Ollama, LM Studio, llama.cpp or an OpenAI-compatible server). The API shape is detected automatically."
      >
        <ul className="divide-y divide-line2">
          {settings.instances.map((inst) => (
            <InstanceRow
              key={inst.id}
              inst={inst}
              roles={settings.roles}
              onEdit={() => setEditing(inst)}
            />
          ))}
        </ul>
        <Button variant="secondary" onClick={() => setEditing('new')}>
          <Icon name="add" size={16} /> Add endpoint
        </Button>
      </SettingsCard>

      <SettingsCard title="Roles" description="Which endpoint and model handle each job.">
        <RoleCards settings={settings} />
      </SettingsCard>

      <Verifier instances={settings.instances} />

      <EmbeddingIndex settings={settings} />
      <ExtractionEngine
        engine={settings.extraction_engine}
        holdPackets={settings.hold_packets}
        tesseractAvailable={settings.tesseract_available}
      />
      <Hosts hosts={settings.hosts} />

      <EndpointModal
        key={editing === 'new' ? 'new' : (editing?.id ?? 'closed')}
        instance={editing === 'new' ? null : editing}
        open={editing !== null}
        onClose={() => setEditing(null)}
      />
    </>
  )
}

function HealthPill({ health, pending }: { health: Health | undefined; pending?: boolean }) {
  if (pending) return <span className="font-mono text-[10px] text-muted">testing…</span>
  if (!health) return null
  return (
    <span
      className={`inline-flex items-center gap-1 font-mono text-[10px] ${health.ok ? 'text-success' : 'text-danger'}`}
    >
      <Icon name={health.ok ? 'check_circle' : 'error'} size={13} />
      {health.provider && health.ok ? `${health.provider} · ` : ''}
      {health.detail}
    </span>
  )
}

function InstanceRow({
  inst,
  roles,
  onEdit,
}: {
  inst: Instance
  roles: Schemas['AiRole'][]
  onEdit: () => void
}) {
  const test = useTestInstance()
  const used = roles.filter((r) => r.active_id === inst.id)
  return (
    <li className="flex items-center gap-3 py-2.5">
      <Icon name="dns" size={18} className="text-muted" />
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-2 text-[13px] font-semibold">
          {inst.label}
          {inst.is_external && (
            <Badge tone="warning" className="normal-case">
              external endpoint
            </Badge>
          )}
        </div>
        <div className="truncate font-mono text-[11px] text-muted">
          {inst.base_url}
          {inst.has_api_key && ' · key set'}
          {used.length > 0 && ` · ${used.map((r) => r.label).join(', ')}`}
        </div>
        {test.data && (
          <div className="mt-0.5">
            <HealthPill health={test.data} />
          </div>
        )}
      </div>
      <Button
        size="sm"
        variant="secondary"
        disabled={test.isPending}
        onClick={() => test.mutate(inst.id)}
      >
        Test
      </Button>
      <Button size="sm" variant="secondary" onClick={onEdit}>
        Edit
      </Button>
    </li>
  )
}

function EndpointModal({
  instance,
  open,
  onClose,
}: {
  instance: Instance | null
  open: boolean
  onClose: () => void
}) {
  const create = useCreateInstance()
  const update = useUpdateInstance()
  const remove = useDeleteInstance()
  const toast = useToast()
  const [confirmRemove, setConfirmRemove] = useState(false)
  const pending = create.isPending || update.isPending
  const error = create.error ?? update.error ?? remove.error

  function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    const label = String(data.get('label'))
    const base_url = String(data.get('base_url'))
    const host_name = String(data.get('host_name') ?? '').trim()
    const key = String(data.get('api_key'))
    const clearKey = data.get('clear_key') === 'on'
    const done = () => {
      toast(instance ? 'Endpoint saved' : 'Endpoint added')
      onClose()
    }
    if (instance) {
      // null keeps the stored key (never echoed to the browser); "" clears it.
      const api_key = clearKey ? '' : key === '' ? null : key
      update.mutate(
        { id: instance.id, body: { label, base_url, host_name, api_key } },
        { onSuccess: done },
      )
    } else {
      create.mutate({ label, base_url, host_name, api_key: key || null }, { onSuccess: done })
    }
  }

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={instance ? 'Edit endpoint' : 'Add endpoint'}
      icon="dns"
      width={460}
    >
      <form onSubmit={onSubmit} className="space-y-3">
        <TextField
          label="Name"
          name="label"
          required
          defaultValue={instance?.label ?? ''}
          placeholder="Ollama · local"
        />
        <TextField
          label="Base URL"
          name="base_url"
          required
          defaultValue={instance?.base_url ?? 'http://127.0.0.1:11434'}
          className="font-mono"
        />
        <TextField
          label="Runs on"
          name="host_name"
          defaultValue={instance?.host_name ?? ''}
          placeholder="optional, e.g. gpu-box"
          hint="Endpoints that run on the same host share its request limit. By default the host is the one in the URL; set this for a proxy that serves several machines, or a machine with several names."
        />
        <TextField
          label="API key"
          name="api_key"
          type="password"
          autoComplete="off"
          placeholder={instance?.has_api_key ? '•••••••• (unchanged)' : 'optional'}
          hint="Only needed for OpenAI-compatible servers that require one. Stored locally."
        />
        {instance?.has_api_key && (
          <label className="flex items-center gap-2 text-[12px] text-ink2">
            <input type="checkbox" name="clear_key" className="h-4 w-4 accent-accent" /> Remove the
            stored key
          </label>
        )}
        {error && (
          <p role="alert" className="text-[11px] text-danger">
            {error.message}
          </p>
        )}
        <div className="flex gap-2 pt-1">
          {instance && (
            <Button variant="danger-outline" onClick={() => setConfirmRemove(true)}>
              Remove
            </Button>
          )}
          <span className="flex-1" />
          <Button variant="secondary" onClick={onClose}>
            Cancel
          </Button>
          <Button type="submit" disabled={pending}>
            {instance ? 'Save' : 'Add'}
          </Button>
        </div>
      </form>
      {instance && (
        <ConfirmDialog
          open={confirmRemove}
          onClose={() => setConfirmRemove(false)}
          onConfirm={() =>
            remove.mutate(instance.id, {
              onSuccess: () => {
                setConfirmRemove(false)
                toast('Endpoint removed')
                onClose()
              },
              onError: () => setConfirmRemove(false),
            })
          }
          title="Remove endpoint?"
          body={`${instance.label} will be removed. Roles pointing at it must be switched first.`}
          label="Remove"
          danger
          pending={remove.isPending}
        />
      )}
    </Modal>
  )
}

function RoleCards({ settings }: { settings: Schemas['AiSettingsView'] }) {
  const health = useRoleHealth(settings.instances.length > 0)
  return (
    <div className="grid gap-3">
      {settings.roles.map((role) => (
        <RoleCard
          key={role.role}
          role={role}
          instances={settings.instances}
          health={health.data?.[role.role]}
          healthPending={health.isPending}
        />
      ))}
    </div>
  )
}

function RoleCard({
  role,
  instances,
  health,
  healthPending,
}: {
  role: Schemas['AiRole']
  instances: Instance[]
  health: Health | undefined
  healthPending: boolean
}) {
  const setRole = useSetRole()
  const models = useInstanceModels(role.active_id)
  const toast = useToast()
  const options = models.data?.[role.role] ?? []
  const listed = role.model && !options.includes(role.model) ? [role.model, ...options] : options
  return (
    <div className="rounded-xl border border-line bg-card2 p-3">
      <div className="flex items-center gap-2">
        <Icon name={ROLE_ICONS[role.role]} size={18} className="text-accent" />
        <div className="text-[13px] font-semibold">{role.label}</div>
        <span className="font-mono text-[11px] text-muted">
          {role.model || '— no model —'}
          {role.embed_dim ? ` · ${role.embed_dim}d` : ''}
        </span>
        <span className="ml-auto">
          <HealthPill health={health} pending={healthPending && !!role.active_id} />
        </span>
      </div>
      <p className="mt-0.5 text-[11px] text-muted">{role.hint}</p>
      <div className="mt-2 grid grid-cols-2 gap-2">
        <Field label="Endpoint" htmlFor={`endpoint-${role.role}`}>
          <select
            id={`endpoint-${role.role}`}
            value={role.active_id ?? ''}
            disabled={instances.length === 0 || setRole.isPending}
            onChange={(e) =>
              setRole.mutate(
                { role: role.role, body: { instance_id: e.target.value, model: '' } },
                { onError: (err) => toast(err.message, 'error') },
              )
            }
            className={inputClass}
          >
            {instances.length === 0 && <option value="">No endpoints</option>}
            {instances.map((i) => (
              <option key={i.id} value={i.id}>
                {i.label}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Model" htmlFor={`model-${role.role}`}>
          <div className="flex gap-1">
            <select
              id={`model-${role.role}`}
              value={role.model}
              disabled={!role.active_id || setRole.isPending}
              onChange={(e) =>
                setRole.mutate(
                  {
                    role: role.role,
                    body: { instance_id: role.active_id ?? '', model: e.target.value },
                  },
                  {
                    onSuccess: (r) =>
                      toast(
                        r.warning ?? `${r.role.model} active for ${role.label}`,
                        r.warning ? 'error' : 'success',
                      ),
                    onError: (err) => toast(err.message, 'error'),
                  },
                )
              }
              className={inputClass}
            >
              {!role.model && <option value="">— select a model —</option>}
              {listed.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
            <Button
              size="sm"
              variant="secondary"
              aria-label={`Discover models for ${role.label}`}
              disabled={!role.active_id || models.isFetching}
              onClick={() => models.refetch()}
            >
              <Icon name="refresh" size={16} />
            </Button>
          </div>
        </Field>
      </div>
    </div>
  )
}

function EmbeddingIndex({ settings }: { settings: Schemas['AiSettingsView'] }) {
  const job = useReindexStatus(settings.reindex_job).data
  const rebuild = useReindex('rebuild-index')
  const reindex = useReindex('reindex')
  const [confirm, setConfirm] = useState(false)
  const toast = useToast()
  const idx = settings.embed_index
  const running = job?.status === 'running'
  const pct =
    job && job.total > 0 ? Math.round((100 * (job.reindexed + job.failed)) / job.total) : 0
  return (
    <SettingsCard
      title="Embedding index"
      description="pgvector columns are sized to the embedding dimension; a model with a different dimension needs a rebuild."
    >
      <div className="flex items-center gap-4 font-mono text-[12px]">
        <span>
          Dim <strong>{idx.dim}</strong>
        </span>
        <span>
          Model <strong>{idx.model || '—'}</strong>
        </span>
        {idx.mismatch && (
          <Badge tone="danger" className="normal-case">
            index is {idx.index_dim}d — rebuild needed
          </Badge>
        )}
        <span className="flex-1" />
        <Button
          size="sm"
          variant="secondary"
          disabled={running || rebuild.isPending}
          onClick={() => setConfirm(true)}
        >
          Rebuild index
        </Button>
        <Button
          size="sm"
          variant="secondary"
          disabled={running || reindex.isPending}
          onClick={() =>
            reindex.mutate(undefined, { onError: (err) => toast(err.message, 'error') })
          }
        >
          Quick reindex
        </Button>
      </div>
      {job && (
        <div className="text-[11.5px]">
          {running ? (
            <>
              <div>
                Reindexing embeddings… {job.reindexed} of {job.total}
                {job.failed > 0 && ` (${job.failed} failed)`} · dim={job.embed_dim}
              </div>
              <div className="mt-1 h-1.5 w-full rounded bg-line2">
                <div
                  className="h-1.5 rounded bg-accent transition-all"
                  style={{ width: `${pct}%` }}
                />
              </div>
            </>
          ) : job.status === 'done' ? (
            <span className="text-success">
              Rebuilt at dim={job.embed_dim}: {job.reindexed}/{job.total} indexed
            </span>
          ) : (
            <span className="text-danger">Reindex failed. {job.error}</span>
          )}
        </div>
      )}
      <ConfirmDialog
        open={confirm}
        onClose={() => setConfirm(false)}
        onConfirm={() => {
          setConfirm(false)
          rebuild.mutate(undefined, { onError: (err) => toast(err.message, 'error') })
        }}
        title="Drop all vectors and reindex?"
        body="Every document chunk embedding is deleted, both vector columns are resized to the configured dimension, and all documents are re-embedded in the background."
        label="Rebuild"
        danger
      />
    </SettingsCard>
  )
}

function ExtractionEngine({
  engine,
  holdPackets,
  tesseractAvailable,
}: {
  engine: Schemas['AiSettingsView']['extraction_engine']
  holdPackets: boolean
  tesseractAvailable: boolean
}) {
  const set = useSetEngine()
  const setHold = useSetHoldPackets()
  const [current, setCurrent] = useState(engine)
  const [hold, setHoldState] = useState(holdPackets)
  const toast = useToast()
  return (
    <SettingsCard
      title="Document extraction engine"
      description="How PDFs are turned into text before the AI reads them."
    >
      {(
        [
          [
            'chandra',
            'Chandra OCR',
            'Vision-model OCR via the OCR role. Best for scans and stamped letters. Recommended.',
          ],
          [
            'docling',
            'Docling + Tesseract',
            'Classic layout parsing with Tesseract fallback. No OCR model needed.',
          ],
        ] as const
      ).map(([value, label, hint]) => (
        <label key={value} className="flex items-start gap-2 text-[12.5px]">
          <input
            type="radio"
            name="engine"
            value={value}
            checked={current === value}
            onChange={() => {
              const previous = current
              setCurrent(value)
              set.mutate(
                { engine: value },
                {
                  onSuccess: () => toast(`Default engine: ${label}`),
                  onError: (err) => {
                    setCurrent(previous)
                    toast(err.message, 'error')
                  },
                },
              )
            }}
            className="mt-0.5 accent-accent"
          />
          <span>
            <span className="font-semibold">{label}</span>
            <span className="block text-[11px] text-muted">{hint}</span>
          </span>
        </label>
      ))}
      {!tesseractAvailable && (
        <p className="text-[11px] text-danger">
          The tesseract binary is not installed on this server: the Docling engine, and the fallback
          when Chandra fails, cannot read scanned pages.
        </p>
      )}
      <div className="flex items-center gap-3 border-t border-line2 pt-3 text-[12.5px]">
        <div className="flex-1">
          <div className="font-semibold">Hold email PDFs that look like several letters</div>
          <div className="text-[11px] text-muted">
            The email waits for you to split the PDF or keep it as one before the AI reads anything.
            Off: the PDF is only flagged, and the AI reads it as one document.
          </div>
        </div>
        <Toggle
          checked={hold}
          label="Hold email PDFs that look like several letters"
          disabled={setHold.isPending}
          onChange={(next) => {
            setHoldState(next)
            setHold.mutate(
              { enabled: next },
              {
                onSuccess: () => toast(next ? 'Packets are held for splitting' : 'Holds released'),
                onError: (err) => {
                  setHoldState(!next)
                  toast(err.message, 'error')
                },
              },
            )
          }}
        />
      </div>
    </SettingsCard>
  )
}

const HOST_ROLE_LABEL: Record<Schemas['AiHost']['roles'][number], string> = {
  chat: 'Chat',
  ocr: 'OCR',
  embed: 'Embeddings',
  verifier: 'Verifier',
}

function Hosts({ hosts }: { hosts: Schemas['AiHost'][] }) {
  return (
    <SettingsCard
      title="Hosts"
      description="How many requests each model host takes at once. Roles on the same host share its number; the workers follow live when they are running."
    >
      <div className="space-y-3">
        {hosts.map((h) => (
          <HostLimitField key={`${h.host}:${h.limit}`} host={h} />
        ))}
      </div>
    </SettingsCard>
  )
}

function HostLimitField({ host }: { host: Schemas['AiHost'] }) {
  const set = useSetHostLimit()
  const toast = useToast()
  const roles = host.roles.map((r) => HOST_ROLE_LABEL[r]).join(', ')
  return (
    <form
      className="flex items-end gap-2"
      onSubmit={(e) => {
        e.preventDefault()
        const limit = Number(new FormData(e.currentTarget).get('limit'))
        set.mutate(
          { host: host.host, limit },
          {
            onSuccess: (r) =>
              toast(
                r.applied_live
                  ? `${r.host} → ${r.limit} (applied live)`
                  : `Saved (${r.limit}); applies on next worker start`,
              ),
            onError: (err) => toast(err.message, 'error'),
          },
        )
      }}
    >
      <div className="flex-1">
        <TextField
          label={`${host.host} · ${roles} · Parallel requests`}
          name="limit"
          type="number"
          min={1}
          max={16}
          defaultValue={host.limit}
          hint="Use the number set on the model server."
        />
      </div>
      <Button size="form" type="submit" variant="secondary" disabled={set.isPending}>
        Apply
      </Button>
    </form>
  )
}

type VerifierGroup = Schemas['VerifierView']['groups'][number]

const VERIFIER_GROUPS: [VerifierGroup, string][] = [
  ['document_fields', 'Document fields (title, type, sender, dates, file numbers)'],
  ['summary', 'Management summary'],
  ['relationships', 'Relationships to earlier documents'],
  ['claims', 'Claims'],
  ['action_items', 'Deadlines and cost decisions'],
  ['brief', 'Case brief'],
]

/** Settings → AI → Verifier: an opt-in second model checks the local AI's output. */
function Verifier({ instances }: { instances: Instance[] }) {
  const query = useVerifierSettings()
  if (!query.data) return <QueryState error={query.error} pending={query.isPending} />
  return <VerifierForm key={JSON.stringify(query.data)} view={query.data} instances={instances} />
}

function VerifierForm({
  view,
  instances,
}: {
  view: Schemas['VerifierView']
  instances: Instance[]
}) {
  const save = useSetVerifier()
  const cases = useCasesDirectory().data?.cases ?? []
  const toast = useToast()
  const [enabled, setEnabled] = useState(view.enabled)
  const [instanceId, setInstanceId] = useState(view.instance_id ?? '')
  const [model, setModel] = useState(view.model)
  const [groups, setGroups] = useState<VerifierGroup[]>(view.groups)
  const [allCases, setAllCases] = useState(view.all_cases)
  const [picked, setPicked] = useState<string[]>(view.case_ids)
  const [batch, setBatch] = useState(view.batch)
  const models = useInstanceModels(instanceId || null)
  const instance = instances.find((i) => i.id === instanceId)
  const options = models.data?.chat ?? []
  const listed = model && !options.includes(model) ? [model, ...options] : options
  // The server knows the saved endpoint's provider; another pick hides the
  // switch (the stored value stays: the PUT then leaves `batch` out).
  const showBatch = view.batch_supported && instanceId === view.instance_id

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    save.mutate(
      {
        enabled,
        instance_id: instanceId || null,
        model,
        groups,
        all_cases: allCases,
        case_ids: allCases ? [] : picked,
        ...(showBatch ? { batch } : {}),
      },
      {
        onSuccess: (v) => toast(v.enabled ? `Verifier on: ${v.model}` : 'Verifier saved (off)'),
        onError: (err) => toast(err.message, 'error'),
      },
    )
  }

  return (
    <SettingsCard
      title="Verifier"
      description="A second, stronger model checks what the local AI produced and records where it agrees or disagrees. You confirm or dismiss each finding under Second opinion; nothing changes on its own. Separate from agent access (MCP)."
    >
      <form className="space-y-4" onSubmit={submit}>
        <div className="flex items-center gap-3 text-[12.5px]">
          <div className="flex-1">
            <div className="font-semibold">Verify AI output with a second model</div>
            <div className="text-[11px] text-muted">
              Runs when a document's claims step ends (also when it is skipped, as for a court cover
              letter) in a chosen case, after the case brief is generated (when Case brief is
              selected and the brief changed), and on demand from the document and case pages. Off
              by default.
            </div>
          </div>
          <Toggle
            checked={enabled}
            label="Verify AI output with a second model"
            onChange={setEnabled}
          />
        </div>

        {instance?.is_external && (
          <p
            role="note"
            className="flex gap-2 rounded-lg border border-warning/40 bg-warning/10 p-3 text-[12px] text-ink2"
          >
            <Icon name="warning" size={16} />
            <span>
              {instance.label} is on the public internet: document text, party names and the local
              AI's output for the chosen stages and cases leave this machine whenever the verifier
              runs.
            </span>
          </p>
        )}

        <div className="grid grid-cols-2 gap-2">
          <Field label="Endpoint" htmlFor="verifier-endpoint">
            <select
              id="verifier-endpoint"
              value={instanceId}
              onChange={(e) => {
                setInstanceId(e.target.value)
                setModel('')
              }}
              className={inputClass}
            >
              <option value="">— no endpoint —</option>
              {instances.map((i) => (
                <option key={i.id} value={i.id}>
                  {i.label}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Model" htmlFor="verifier-model">
            <div className="flex gap-1">
              <select
                id="verifier-model"
                value={model}
                disabled={!instanceId}
                onChange={(e) => setModel(e.target.value)}
                className={inputClass}
              >
                <option value="">— select a model —</option>
                {listed.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
              <Button
                size="sm"
                variant="secondary"
                aria-label="Discover models for the verifier"
                disabled={!instanceId || models.isFetching}
                onClick={() => models.refetch()}
              >
                <Icon name="refresh" size={16} />
              </Button>
            </div>
          </Field>
        </div>

        {(showBatch || view.batch_pending > 0) && (
          <div className="space-y-2">
            {showBatch && (
              <div className="flex items-center gap-3 text-[12.5px]">
                <div className="flex-1">
                  <div className="font-semibold">Send checks in batches</div>
                  <div id="verifier-batch-hint" className="text-[11px] text-muted">
                    Half the price. Answers usually arrive within an hour, at the latest after a
                    day. Anthropic keeps batch results for up to 29 days; Sanctuary deletes them
                    there once it has read them. Verify on a single document is still answered right
                    away.
                  </div>
                </div>
                <Toggle
                  checked={batch}
                  label="Send checks in batches"
                  describedBy="verifier-batch-hint"
                  onChange={setBatch}
                />
              </div>
            )}
            {view.batch_pending > 0 && (
              <p className="text-[11px] text-muted">
                {view.batch_pending === 1
                  ? '1 check is waiting for an answer'
                  : `${view.batch_pending} checks are waiting for an answer`}
              </p>
            )}
          </div>
        )}

        <fieldset className="space-y-1.5">
          <legend className="text-[10px] font-bold tracking-[.1em] text-muted uppercase">
            Stages to verify
          </legend>
          {VERIFIER_GROUPS.map(([group, label]) => (
            <label key={group} className="flex items-center gap-2 text-[12.5px]">
              <input
                type="checkbox"
                className="h-4 w-4 accent-accent"
                checked={groups.includes(group)}
                onChange={(e) =>
                  setGroups((g) =>
                    e.target.checked ? [...g, group] : g.filter((x) => x !== group),
                  )
                }
              />
              {label}
            </label>
          ))}
        </fieldset>

        <fieldset className="space-y-1.5">
          <legend className="text-[10px] font-bold tracking-[.1em] text-muted uppercase">
            Cases
          </legend>
          <label className="flex items-center gap-2 text-[12.5px]">
            <input type="radio" checked={allCases} onChange={() => setAllCases(true)} />
            All cases, including ones created later
          </label>
          <label className="flex items-center gap-2 text-[12.5px]">
            <input type="radio" checked={!allCases} onChange={() => setAllCases(false)} />
            Only these cases
          </label>
          {!allCases && (
            <ul className="max-h-48 space-y-1 overflow-y-auto rounded-lg border border-line p-2">
              {cases.map((c) => (
                <li key={c.id}>
                  <label className="flex items-center gap-2 text-[12px]">
                    <input
                      type="checkbox"
                      checked={picked.includes(c.id)}
                      onChange={(e) =>
                        setPicked((p) =>
                          e.target.checked ? [...p, c.id] : p.filter((x) => x !== c.id),
                        )
                      }
                    />
                    <span className="font-mono text-[11px]">{c.id}</span>
                    <span className="truncate text-muted">{c.title}</span>
                  </label>
                </li>
              ))}
              {cases.length === 0 && <li className="text-[12px] text-muted">No cases yet.</li>}
            </ul>
          )}
        </fieldset>

        <div className="flex justify-end">
          <Button type="submit" disabled={save.isPending}>
            Save verifier
          </Button>
        </div>
      </form>
    </SettingsCard>
  )
}
