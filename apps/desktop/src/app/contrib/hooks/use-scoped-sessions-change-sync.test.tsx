// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { SessionInfo } from '@/hermes'
import {
  $changeEventsAvailable,
  $sessionsChangeTick,
  createSessionsChangeBatch,
  isDeltaOnlySessionsBatch,
  mergeSessionsChangeBatch,
  notifySessionsChanged,
  resetLiveSync,
  sessionsChangeNoticeForTick
} from '@/store/live-sync'
import { $activeGatewayProfile, setShowAllProfiles } from '@/store/profile'
import { setSessions } from '@/store/session'
import { $sessionTiles } from '@/store/session-states'

const mockState = vi.hoisted(() => ({
  getLatestSessionMessages: vi.fn(),
  getSession: vi.fn(),
  refreshProjectTree: vi.fn()
}))

vi.mock('@/hermes', async importOriginal => {
  const actual = await importOriginal<Record<string, unknown>>()

  return {
    ...actual,
    getLatestSessionMessages: (...args: unknown[]) => mockState.getLatestSessionMessages(...args),
    getSession: (...args: unknown[]) => mockState.getSession(...args)
  }
})

vi.mock('@/store/projects', async importOriginal => {
  const actual = await importOriginal<Record<string, unknown>>()

  return { ...actual, refreshProjectTree: (...args: unknown[]) => mockState.refreshProjectTree(...args) }
})

import { useScopedSessionsChangeSync } from './use-scoped-sessions-change-sync'

function row(id: string, overrides: Partial<SessionInfo> = {}): SessionInfo {
  return {
    archived: false,
    ended_at: null,
    id,
    input_tokens: 0,
    is_active: false,
    last_active: 1000,
    message_count: 3,
    model: 'claude',
    output_tokens: 0,
    pinned: false,
    preview: 'Hello',
    profile: 'default',
    source: 'desktop',
    started_at: 1000,
    title: id,
    tool_call_count: 0,
    ...overrides
  }
}

// `seq` is the per-profile watermark: it must advance by exactly 1, or the change log (rightly) treats
// the gap as a missed notice and degrades to a full refresh. Epochs are unique per test for isolation.
let seq = 0
let epoch = 0

const deltaNotice = (ids: string[]) =>
  notifySessionsChanged(
    {
      broadcast_id: `b-${epoch}-${seq + 1}`,
      changes: [{ profile: 'default', seq: ++seq, session_ids: ids, tree_changed: false }],
      profiles: ['default']
    },
    { connectionId: null, replayEpoch: `ep-${epoch}` }
  )

const fullNotice = () =>
  notifySessionsChanged(
    {
      broadcast_id: `b-${epoch}-${seq + 1}`,
      changes: [{ full_refresh: true, profile: 'default', seq: ++seq, tree_changed: true }],
      profiles: ['default']
    },
    { connectionId: null, replayEpoch: `ep-${epoch}` }
  )

describe('isDeltaOnlySessionsBatch', () => {
  beforeEach(() => {
    resetLiveSync()
    $sessionsChangeTick.set(0)
    seq = 0
    epoch += 1
  })

  const batchFor = (...fire: Array<() => void>) => {
    const batch = createSessionsChangeBatch()

    for (const f of fire) {
      f()
      mergeSessionsChangeBatch(batch, sessionsChangeNoticeForTick($sessionsChangeTick.get()))
    }

    return batch
  }

  it('is false for an empty batch', () => {
    expect(isDeltaOnlySessionsBatch(createSessionsChangeBatch())).toBe(false)
  })

  it('is true when every change is a per-session delta', () => {
    expect(isDeltaOnlySessionsBatch(batchFor(() => deltaNotice(['a']), () => deltaNotice(['b'])))).toBe(true)
  })

  it('is false as soon as any owner needs a full refresh', () => {
    expect(isDeltaOnlySessionsBatch(batchFor(() => deltaNotice(['a']), () => fullNotice()))).toBe(false)
  })

  it('is false for a legacy unscoped notice', () => {
    expect(isDeltaOnlySessionsBatch(batchFor(() => notifySessionsChanged({}, { connectionId: null })))).toBe(false)
  })
})

describe('sessions.changed coalescing gap', () => {
  const refreshSessions = vi.fn().mockResolvedValue(undefined)

  const mount = () =>
    renderHook(() =>
      useScopedSessionsChangeSync({
        activeConnectionId: null,
        activeGatewayProfile: 'default',
        activeSessionId: null,
        activeStoredSessionId: null,
        changeEventsAvailable: true,
        gatewayState: 'open',
        isTypingBurstActive: () => false,
        reconcileTiles: vi.fn(),
        refreshMessagingSessions: vi.fn().mockResolvedValue(undefined),
        refreshSessions,
        remainingTypingQuietMs: () => 0,
        requestActiveTranscriptRefresh: vi.fn(),
        resolveActiveSession: () => undefined
      })
    )

  beforeEach(() => {
    vi.useFakeTimers()
    vi.clearAllMocks()
    resetLiveSync()
    $sessionsChangeTick.set(0)
    $changeEventsAvailable.set(true)
    $activeGatewayProfile.set('default')
    setShowAllProfiles(false)
    $sessionTiles.set([])
    setSessions([row('s1'), row('s2')])
    mockState.refreshProjectTree.mockResolvedValue(undefined)
    mockState.getLatestSessionMessages.mockResolvedValue({ messages: [] })
    mockState.getSession.mockImplementation(async (id: string) => row(id, { unread: true }))
    seq = 0
    epoch += 1
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
  })

  const settle = async (ms: number) => {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms)
    })
  }

  it('flushes a delta-only batch on the short gap (a chat marked unread shows up in ~1s, not 10s)', async () => {
    mount()
    await settle(20_000) // park lastRunAt in the past

    await act(async () => {
      deltaNotice(['s1']) // first pass runs at once
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(mockState.getSession).toHaveBeenCalledTimes(1)

    await settle(100)
    await act(async () => {
      deltaNotice(['s2']) // inside the gap: held
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(mockState.getSession).toHaveBeenCalledTimes(1)

    await settle(900) // 1.0 s after the first pass: still held
    expect(mockState.getSession).toHaveBeenCalledTimes(1)

    await settle(400) // past the 1.2 s delta gap
    expect(mockState.getSession).toHaveBeenCalledTimes(2)
    expect(refreshSessions).not.toHaveBeenCalled()
  })

  it('keeps the long throttle for a full refresh', async () => {
    mount()
    await settle(20_000)

    await act(async () => {
      fullNotice()
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(refreshSessions).toHaveBeenCalledTimes(1)

    await settle(100)
    await act(async () => {
      fullNotice()
      await vi.advanceTimersByTimeAsync(0)
    })

    await settle(5_000)
    expect(refreshSessions).toHaveBeenCalledTimes(1) // still held

    await settle(5_000) // 10 s after the first pass
    expect(refreshSessions).toHaveBeenCalledTimes(2)
  })

  it('does not run a full refresh early when it merges into a timer armed for a delta', async () => {
    mount()
    await settle(20_000)

    await act(async () => {
      deltaNotice(['s1'])
      await vi.advanceTimersByTimeAsync(0)
    })
    await settle(100)
    await act(async () => {
      deltaNotice(['s2']) // arms the short trailing timer
      await vi.advanceTimersByTimeAsync(0)
    })
    await settle(100)
    await act(async () => {
      fullNotice() // now the batch needs a full refresh: must wait for the long gap
      await vi.advanceTimersByTimeAsync(0)
    })

    await settle(2_000) // the short timer fires here and must re-arm, not flush
    expect(refreshSessions).not.toHaveBeenCalled()

    await settle(8_500)
    expect(refreshSessions).toHaveBeenCalledTimes(1)
  })
})
