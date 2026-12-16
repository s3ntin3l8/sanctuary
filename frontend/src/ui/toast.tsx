import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

import { Icon } from './Icon'

type Kind = 'success' | 'error'
type ToastAction = { label: string; onClick: () => void }
type Toast = { id: number; kind: Kind; message: string; action?: ToastAction }
type Push = (message: string, kind?: Kind, action?: ToastAction) => void

const ToastContext = createContext<Push>(() => {})

/** `const toast = useToast(); toast('Saved')` — transient bottom-right notices. */
export function useToast() {
  return useContext(ToastContext)
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([])
  const timers = useRef(new Set<ReturnType<typeof setTimeout>>())
  // A timer outliving the provider would set state after unmount (and after jsdom teardown in tests).
  useEffect(() => {
    const pending = timers.current
    return () => {
      pending.forEach(clearTimeout)
      pending.clear()
    }
  }, [])
  const dismiss = useCallback((id: number) => {
    setToasts((t) => t.filter((x) => x.id !== id))
  }, [])
  const push = useCallback<Push>(
    (message, kind = 'success', action) => {
      const id = Date.now() + Math.random()
      setToasts((t) => [...t, { id, kind, message, action }])
      // A toast that offers an action stays long enough to be used.
      const timer = setTimeout(
        () => {
          timers.current.delete(timer)
          dismiss(id)
        },
        action ? 8000 : 4000,
      )
      timers.current.add(timer)
    },
    [dismiss],
  )
  const value = useMemo(() => push, [push])
  return (
    <ToastContext.Provider value={value}>
      {children}
      <div
        aria-live="polite"
        className="pointer-events-none fixed right-4 bottom-4 z-200 flex flex-col gap-2"
      >
        {toasts.map((t) => (
          <div
            key={t.id}
            role="status"
            className={`flex items-center gap-2 rounded-xl border px-3 py-2 text-[12px] shadow-[0_16px_40px_rgba(0,0,0,.5)] ${
              t.kind === 'error'
                ? 'border-danger/40 bg-card text-danger'
                : 'border-accent/30 bg-card text-ink'
            }`}
          >
            <Icon name={t.kind === 'error' ? 'error' : 'check_circle'} size={16} />
            {t.message}
            {t.action && (
              <button
                type="button"
                className="pointer-events-auto ml-1 font-semibold text-accent hover:underline"
                onClick={() => {
                  t.action?.onClick()
                  dismiss(t.id)
                }}
              >
                {t.action.label}
              </button>
            )}
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  )
}
