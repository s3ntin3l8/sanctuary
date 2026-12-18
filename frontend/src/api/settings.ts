import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { api, type ApiError, type Schemas, unwrap } from './client'

type S = Schemas

function useSettingsQuery<T>(key: string, fetch: () => Promise<T>) {
  return useQuery<T, ApiError>({ queryKey: ['settings', key], queryFn: fetch })
}

/** Mutation that replaces the cached view with the server's response. */
function useReplace<T, V>(key: string, run: (vars: V) => Promise<T>) {
  const queryClient = useQueryClient()
  return useMutation<T, ApiError, V>({
    mutationFn: run,
    onSuccess: (view) => queryClient.setQueryData(['settings', key], view),
  })
}

// --- Account -----------------------------------------------------------------

export const useAccount = () =>
  useSettingsQuery<S['AccountView']>('account', () => unwrap(api.GET('/api/v1/settings/account')))
export const useUpdateProfile = () =>
  useReplace<S['AccountView'], S['ProfileUpdate']>('account', (body) =>
    unwrap(api.PUT('/api/v1/settings/account/profile', { body })),
  )
export const useChangeEmail = () =>
  useReplace<S['AccountView'], S['EmailChange']>('account', (body) =>
    unwrap(api.PUT('/api/v1/settings/account/email', { body })),
  )
export const useChangePassword = () =>
  useMutation<unknown, ApiError, S['PasswordChange']>({
    mutationFn: (body) => unwrap(api.PUT('/api/v1/settings/account/password', { body })),
  })

// --- Agent access ------------------------------------------------------------

export const useAgentAccess = () =>
  useSettingsQuery<S['AgentAccessView']>('agent-access', () =>
    unwrap(api.GET('/api/v1/settings/agent-access')),
  )
function useAgentTokenMutation<T, V>(run: (vars: V) => Promise<T>) {
  const queryClient = useQueryClient()
  return useMutation<T, ApiError, V>({
    mutationFn: run,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['settings', 'agent-access'] }),
  })
}
export const useCreateAgentToken = () =>
  useAgentTokenMutation<S['ApiTokenCreated'], S['ApiTokenCreate']>((body) =>
    unwrap(api.POST('/api/v1/settings/agent-access', { body })),
  )
export const useRevokeAgentToken = () =>
  useAgentTokenMutation<S['ApiTokenView'], number>((token_id) =>
    unwrap(
      api.DELETE('/api/v1/settings/agent-access/{token_id}', { params: { path: { token_id } } }),
    ),
  )

// --- Gmail -------------------------------------------------------------------

export const useGmail = () =>
  useSettingsQuery<S['GmailView']>('gmail', () => unwrap(api.GET('/api/v1/settings/gmail')))
export const useSaveGmailFilters = () =>
  useReplace<S['GmailView'], S['GmailFilters']>('gmail', (body) =>
    unwrap(api.PUT('/api/v1/settings/gmail/filters', { body })),
  )
export const useSaveGmailOAuthClient = () =>
  useReplace<S['GmailView'], S['GmailOAuthClientUpdate']>('gmail', (body) =>
    unwrap(api.PUT('/api/v1/settings/gmail/oauth-client', { body })),
  )
export const useClearGmailOAuthClient = () =>
  useReplace<S['GmailView'], undefined>('gmail', () =>
    unwrap(api.DELETE('/api/v1/settings/gmail/oauth-client')),
  )
export const useGmailFilterPreview = () =>
  useMutation<S['GmailFilterPreview'], ApiError, S['GmailFilters']>({
    mutationFn: (body) => unwrap(api.POST('/api/v1/settings/gmail/filters/preview', { body })),
  })
export const useSetGmailSyncMode = () =>
  useReplace<S['GmailView'], S['GmailSyncMode']>('gmail', (body) =>
    unwrap(api.PUT('/api/v1/settings/gmail/sync-mode', { body })),
  )
export function useGmailSyncNow() {
  const queryClient = useQueryClient()
  return useMutation<unknown, ApiError>({
    mutationFn: () => unwrap(api.POST('/api/v1/settings/gmail/sync')),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['settings', 'gmail'] }),
  })
}
export const useResetGmailSync = () =>
  useReplace<S['GmailView'], S['GmailResetSync']>('gmail', (body) =>
    unwrap(api.POST('/api/v1/settings/gmail/reset-sync', { body })),
  )
export const useDisconnectGmail = () =>
  useReplace<S['GmailView'], undefined>('gmail', () => unwrap(api.DELETE('/api/v1/settings/gmail')))

// --- Identity ----------------------------------------------------------------

export const useIdentity = () =>
  useSettingsQuery<S['IdentityView']>('identity', () =>
    unwrap(api.GET('/api/v1/settings/identity')),
  )
export const useSaveIdentity = () =>
  useReplace<S['IdentityView'], S['IdentityView']>('identity', (body) =>
    unwrap(api.PUT('/api/v1/settings/identity', { body })),
  )

// --- AI ----------------------------------------------------------------------

export const useAiSettings = () =>
  useSettingsQuery<S['AiSettingsView']>('ai', () => unwrap(api.GET('/api/v1/settings/ai')))

export function useRoleHealth(enabled: boolean) {
  return useQuery<S['RoleHealthView'], ApiError>({
    queryKey: ['settings', 'ai-health'],
    queryFn: () => unwrap(api.GET('/api/v1/settings/ai/health')),
    enabled,
    staleTime: 30_000,
  })
}

export function useInstanceModels(instanceId: string | null) {
  return useQuery<S['ModelsView'], ApiError>({
    queryKey: ['settings', 'ai-models', instanceId],
    queryFn: () =>
      unwrap(
        api.GET('/api/v1/settings/ai/instances/{instance_id}/models', {
          params: { path: { instance_id: instanceId ?? '' } },
        }),
      ),
    enabled: !!instanceId,
    staleTime: 60_000,
  })
}

function useAiInvalidate() {
  const queryClient = useQueryClient()
  return () => {
    queryClient.invalidateQueries({ queryKey: ['settings', 'ai'] })
    queryClient.invalidateQueries({ queryKey: ['settings', 'ai-health'] })
    // Which endpoint is in use decides the shell's privacy note.
    queryClient.invalidateQueries({ queryKey: ['shell'] })
  }
}

export function useCreateInstance() {
  const invalidate = useAiInvalidate()
  return useMutation<S['AiInstance'], ApiError, S['AiInstanceInput']>({
    mutationFn: (body) => unwrap(api.POST('/api/v1/settings/ai/instances', { body })),
    onSuccess: invalidate,
  })
}

export function useUpdateInstance() {
  const invalidate = useAiInvalidate()
  return useMutation<S['AiInstance'], ApiError, { id: string; body: S['AiInstanceInput'] }>({
    mutationFn: ({ id, body }) =>
      unwrap(
        api.PUT('/api/v1/settings/ai/instances/{instance_id}', {
          params: { path: { instance_id: id } },
          body,
        }),
      ),
    onSuccess: invalidate,
  })
}

export function useDeleteInstance() {
  const invalidate = useAiInvalidate()
  return useMutation<unknown, ApiError, string>({
    mutationFn: (id) =>
      unwrap(
        api.DELETE('/api/v1/settings/ai/instances/{instance_id}', {
          params: { path: { instance_id: id } },
        }),
      ),
    onSuccess: invalidate,
  })
}

export const useTestInstance = () =>
  useMutation<S['AiHealth'], ApiError, string>({
    mutationFn: (id) =>
      unwrap(
        api.POST('/api/v1/settings/ai/instances/{instance_id}/test', {
          params: { path: { instance_id: id } },
        }),
      ),
  })

export function useSetRole() {
  const queryClient = useQueryClient()
  return useMutation<
    S['RoleUpdateResult'],
    ApiError,
    { role: S['AiRole']['role']; body: S['RoleUpdate'] }
  >({
    mutationFn: ({ role, body }) =>
      unwrap(api.PUT('/api/v1/settings/ai/roles/{role}', { params: { path: { role } }, body })),
    onSuccess: (result, { role }) => {
      queryClient.setQueryData<S['AiSettingsView']>(['settings', 'ai'], (prev) =>
        prev
          ? {
              ...prev,
              roles: prev.roles.map((r) => (r.role === role ? result.role : r)),
              embed_index: result.embed_index,
            }
          : prev,
      )
      queryClient.setQueryData<S['RoleHealthView']>(['settings', 'ai-health'], (prev) =>
        prev ? { ...prev, [role]: result.health } : prev,
      )
      queryClient.invalidateQueries({ queryKey: ['settings', 'ai'] })
      // A role moved to another endpoint can change the privacy note.
      queryClient.invalidateQueries({ queryKey: ['shell'] })
    },
  })
}

export function useReindex(kind: 'reindex' | 'rebuild-index') {
  const queryClient = useQueryClient()
  return useMutation<S['ReindexJob'], ApiError>({
    mutationFn: () =>
      unwrap(
        kind === 'reindex'
          ? api.POST('/api/v1/settings/ai/reindex')
          : api.POST('/api/v1/settings/ai/rebuild-index'),
      ),
    onSuccess: (job) => {
      queryClient.setQueryData(['settings', 'reindex'], job)
      // A rebuild resizes the columns synchronously: the mismatch flag is already stale.
      queryClient.invalidateQueries({ queryKey: ['settings', 'ai'] })
    },
  })
}

export function useReindexStatus(initial: S['ReindexJob'] | null | undefined) {
  const queryClient = useQueryClient()
  return useQuery<S['ReindexJob'] | null, ApiError>({
    queryKey: ['settings', 'reindex'],
    queryFn: async () => {
      const job = await unwrap(api.GET('/api/v1/settings/ai/reindex/status'))
      const previous = queryClient.getQueryData<S['ReindexJob'] | null>(['settings', 'reindex'])
      if (previous?.status === 'running' && job?.status !== 'running') {
        queryClient.invalidateQueries({ queryKey: ['settings', 'ai'] })
      }
      return job
    },
    initialData: initial === undefined ? undefined : initial,
    refetchInterval: (query) => (query.state.data?.status === 'running' ? 4_000 : false),
  })
}

/** The engine decides whether the OCR endpoint is in use, so the privacy note and the Hosts list may change. */
export function useSetEngine() {
  const queryClient = useQueryClient()
  return useMutation<S['ExtractionEngineUpdate'], ApiError, S['ExtractionEngineUpdate']>({
    mutationFn: (body) => unwrap(api.PUT('/api/v1/settings/ai/extraction-engine', { body })),
    onSuccess: () => {
      // The OCR role's host only counts while Chandra is the engine.
      queryClient.invalidateQueries({ queryKey: ['settings', 'ai'] })
      queryClient.invalidateQueries({ queryKey: ['shell'] })
    },
  })
}
/** Turning the hold off releases every held packet, so the triage views change too. */
export function useSetHoldPackets() {
  const queryClient = useQueryClient()
  return useMutation<S['HoldPacketsUpdate'], ApiError, S['HoldPacketsUpdate']>({
    mutationFn: (body) => unwrap(api.PUT('/api/v1/settings/ai/hold-packets', { body })),
    onSuccess: () => {
      for (const key of ['triage', 'document', 'worker-queue']) {
        queryClient.invalidateQueries({ queryKey: [key] })
      }
    },
  })
}
/** The opt-in verifier: a second model checking the local AI's output (admin only). */
export const useVerifierSettings = () =>
  useSettingsQuery<S['VerifierView']>('ai-verifier', () =>
    unwrap(api.GET('/api/v1/settings/ai/verifier')),
  )

export function useSetVerifier() {
  const queryClient = useQueryClient()
  return useMutation<S['VerifierView'], ApiError, S['VerifierUpdate']>({
    mutationFn: (body) => unwrap(api.PUT('/api/v1/settings/ai/verifier', { body })),
    onSuccess: (view) => {
      queryClient.setQueryData(['settings', 'ai-verifier'], view)
      // The verifier's host is listed only while it is on.
      queryClient.invalidateQueries({ queryKey: ['settings', 'ai'] })
      // Where "Verify with <model>" shows follows the switch and the scope.
      queryClient.invalidateQueries({ queryKey: ['verifier'] })
      // An external verifier switched on or off changes the privacy note.
      queryClient.invalidateQueries({ queryKey: ['shell'] })
    },
  })
}

export function useSetHostLimit() {
  const invalidate = useAiInvalidate()
  return useMutation<S['HostLimitResult'], ApiError, S['HostLimitUpdate']>({
    mutationFn: (body) => unwrap(api.PUT('/api/v1/settings/ai/hosts', { body })),
    onSuccess: invalidate,
  })
}
export const useSetDebugCapture = () =>
  useMutation<S['DebugCaptureUpdate'], ApiError, S['DebugCaptureUpdate']>({
    mutationFn: (body) => unwrap(api.PUT('/api/v1/settings/ai/debug-capture', { body })),
  })

// --- Appearance --------------------------------------------------------------

export const useAppearance = () =>
  useSettingsQuery<S['AppearanceView']>('appearance', () =>
    unwrap(api.GET('/api/v1/settings/appearance')),
  )
/** The shell carries the theme too (it applies it on load), so keep its copy in step. */
export function useSaveTheme() {
  const queryClient = useQueryClient()
  return useMutation<S['AppearanceView'], ApiError, S['ThemeUpdate']>({
    mutationFn: (body) => unwrap(api.PUT('/api/v1/settings/appearance/theme', { body })),
    onSuccess: async (view) => {
      queryClient.setQueryData(['settings', 'appearance'], view)
      // A /shell fetch already in flight would land after this and bring back the old
      // theme (which the shell then writes to localStorage); drop it.
      await queryClient.cancelQueries({ queryKey: ['shell'] })
      queryClient.setQueryData<S['ShellView']>(['shell'], (shell) =>
        shell ? { ...shell, theme: view.theme } : shell,
      )
    },
  })
}
export const useSaveDashboardCards = () =>
  useReplace<S['AppearanceView'], S['DashboardCards']>('appearance', (body) =>
    unwrap(api.PUT('/api/v1/settings/appearance/dashboard-cards', { body })),
  )
/** The zone is workspace-wide: the shell carries it and the server dates it computed are stale. */
export function useSaveTimezone() {
  const queryClient = useQueryClient()
  return useMutation<S['AppearanceView'], ApiError, S['TimezoneUpdate']>({
    mutationFn: (body) => unwrap(api.PUT('/api/v1/settings/appearance/timezone', { body })),
    onSuccess: (view) => {
      queryClient.setQueryData(['settings', 'appearance'], view)
      // Includes ['shell'], which carries the zone, and every server-dated view.
      return queryClient.invalidateQueries()
    },
  })
}

// --- Data --------------------------------------------------------------------

export const useDataView = () =>
  useSettingsQuery<S['DataView']>('data', () => unwrap(api.GET('/api/v1/settings/data')))
/** A request of its own: walking the files can be slow. */
export const useStorage = () =>
  useSettingsQuery<S['StorageView']>('storage', () =>
    unwrap(api.GET('/api/v1/settings/data/storage')),
  )
export function useMaintenance(kind: 'reset-enrichment' | 'clear-all-data') {
  const queryClient = useQueryClient()
  return useMutation<S['MaintenanceResult'], ApiError>({
    mutationFn: () =>
      unwrap(
        kind === 'reset-enrichment'
          ? api.POST('/api/v1/settings/data/reset-enrichment')
          : api.POST('/api/v1/settings/data/clear-all-data'),
      ),
    onSuccess: () =>
      Promise.all(
        ['data', 'storage'].map((key) =>
          queryClient.invalidateQueries({ queryKey: ['settings', key] }),
        ),
      ),
  })
}
export type AiLogFilters = {
  kind?: string
  stage?: string
  model?: string
  status?: 'ok' | 'error'
  doc_id?: number
  batch_id?: number
  q?: string
}
export function useAiLogs(filters: AiLogFilters) {
  return useQuery<S['DebugLogList'], ApiError>({
    queryKey: ['settings', 'ai-logs', filters],
    queryFn: () => unwrap(api.GET('/api/v1/settings/ai/logs', { params: { query: filters } })),
    placeholderData: keepPreviousData,
    refetchInterval: 15_000,
  })
}
export function useAiLogView(row: {
  path: string | null
  stage: string | null
  ts: string | null
}) {
  return useQuery<S['DebugLogView'], ApiError>({
    queryKey: ['settings', 'ai-log', row.path, row.stage, row.ts],
    queryFn: () =>
      unwrap(
        api.GET('/api/v1/settings/ai/logs/view', {
          params: {
            query: { path: row.path ?? '', stage: row.stage ?? undefined, ts: row.ts ?? undefined },
          },
        }),
      ),
    enabled: !!row.path,
  })
}

// --- Admin -------------------------------------------------------------------

export function useAdminUsers() {
  return useQuery<S['AdminUsersView'], ApiError>({
    queryKey: ['admin', 'users'],
    queryFn: () => unwrap(api.GET('/api/v1/admin/users')),
  })
}

function useAdminReplace<V>(run: (vars: V) => Promise<S['AdminUsersView']>) {
  const queryClient = useQueryClient()
  return useMutation<S['AdminUsersView'], ApiError, V>({
    mutationFn: run,
    onSuccess: (view) => queryClient.setQueryData(['admin', 'users'], view),
  })
}

const userPath = (id: number) => ({ params: { path: { user_id: id } } })

export const useAdminCreateUser = () =>
  useAdminReplace<S['AdminUserCreate']>((body) => unwrap(api.POST('/api/v1/admin/users', { body })))
export const useAdminToggleActive = () =>
  useAdminReplace<{ id: number; isActive: boolean }>(({ id, isActive }) =>
    unwrap(
      api.PUT('/api/v1/admin/users/{user_id}/active', {
        ...userPath(id),
        body: { is_active: isActive },
      }),
    ),
  )
export const useAdminSetRole = () =>
  useAdminReplace<{ id: number; role: S['AdminRoleUpdate']['role'] }>(({ id, role }) =>
    unwrap(api.PUT('/api/v1/admin/users/{user_id}/role', { ...userPath(id), body: { role } })),
  )
export const useAdminDeleteUser = () =>
  useAdminReplace<number>((id) => unwrap(api.DELETE('/api/v1/admin/users/{user_id}', userPath(id))))
export const useAdminReassign = () =>
  useAdminReplace<{ id: number; newOwnerId: number }>(({ id, newOwnerId }) =>
    unwrap(
      api.POST('/api/v1/admin/users/{user_id}/reassign-cases', {
        ...userPath(id),
        body: { new_owner_id: newOwnerId },
      }),
    ),
  )
export const useAdminResetPassword = () =>
  useMutation<unknown, ApiError, { id: number; password: string }>({
    mutationFn: ({ id, password }) =>
      unwrap(
        api.PUT('/api/v1/admin/users/{user_id}/password', {
          ...userPath(id),
          body: { new_password: password },
        }),
      ),
  })
export const useAdminSignup = () =>
  useAdminReplace<boolean>((enabled) =>
    unwrap(api.PUT('/api/v1/admin/signup', { body: { enabled } })),
  )

// --- Admin: agent access -------------------------------------------------------

export const useAdminAgentAccess = () =>
  useQuery<S['AdminAgentAccessView'], ApiError>({
    queryKey: ['admin', 'agent-access'],
    queryFn: () => unwrap(api.GET('/api/v1/admin/agent-access')),
  })

function useAdminAgentMutation<V>(run: (vars: V) => Promise<S['AdminAgentAccessView']>) {
  const queryClient = useQueryClient()
  return useMutation<S['AdminAgentAccessView'], ApiError, V>({
    mutationFn: run,
    onSuccess: (view) => {
      queryClient.setQueryData(['admin', 'agent-access'], view)
      // The user-facing page shows the instance switch and the revoked state too.
      void queryClient.invalidateQueries({ queryKey: ['settings', 'agent-access'] })
    },
  })
}
export const useAdminSetMcpEnabled = () =>
  useAdminAgentMutation<boolean>((enabled) =>
    unwrap(api.PUT('/api/v1/admin/agent-access/enabled', { body: { enabled } })),
  )
export const useAdminRevokeAgentToken = () =>
  useAdminAgentMutation<number>((token_id) =>
    unwrap(
      api.DELETE('/api/v1/admin/agent-access/tokens/{token_id}', {
        params: { path: { token_id } },
      }),
    ),
  )
export const useAdminTokenActivity = (tokenId: number, enabled: boolean) =>
  useQuery<S['TokenActivityView'], ApiError>({
    queryKey: ['admin', 'agent-access', 'activity', tokenId],
    enabled,
    queryFn: () =>
      unwrap(
        api.GET('/api/v1/admin/agent-access/tokens/{token_id}/activity', {
          params: { path: { token_id: tokenId } },
        }),
      ),
  })
