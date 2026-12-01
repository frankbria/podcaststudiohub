import { StrictMode } from 'react'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import BillingPage from '@/app/(auth)/billing/page'

let mockSearch = ''

jest.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(mockSearch),
}))

jest.mock('@/lib/toast', () => ({
  showSuccessToast: jest.fn(),
  showErrorToast: jest.fn(),
  showWarningToast: jest.fn(),
}))

const { showWarningToast, showSuccessToast, showErrorToast } = jest.requireMock('@/lib/toast')

const catalog = {
  plans: [
    { id: 'free', name: 'Free', price_monthly: 0, minutes_per_month: 20, premium_voices: false, storage_gb: 1 },
    { id: 'creator', name: 'Creator', price_monthly: 25, minutes_per_month: 200, premium_voices: true, storage_gb: 10 },
    { id: 'pro', name: 'Pro', price_monthly: 49, minutes_per_month: 500, premium_voices: true, storage_gb: 50 },
  ],
  premium_minute_multiplier: 4,
}

function overview(tier: string, subscriptionId: string | null, autoRenew = true, status = 'active') {
  return {
    subscription: {
      tier,
      status,
      renewal_date: '2027-01-01T00:00:00Z',
      auto_renew: autoRenew,
      stripe_subscription_id: subscriptionId,
    },
    usage: { minutes_used: 5, minutes_reserved: 0, minutes_limit: 20 },
    features: {},
  }
}

function json(body: unknown, ok = true) {
  return Promise.resolve({ ok, json: async () => body })
}

/** Answers GET /billing/plans with the catalog and GET /billing/subscription with each overview in turn. */
function mockApi(overviews: ReturnType<typeof overview>[], patchBody: unknown = {}) {
  let call = 0
  const fetchMock = jest.fn((url: string, init?: RequestInit) => {
    if (url.endsWith('/billing/plans')) return json(catalog)
    if (url.endsWith('/billing/subscription') && (!init || !init.method)) {
      const next = overviews[Math.min(call, overviews.length - 1)]
      call += 1
      return json(next)
    }
    return json(patchBody)
  })
  global.fetch = fetchMock as unknown as typeof fetch
  return fetchMock
}

describe('BillingPage', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockSearch = ''
  })

  afterEach(() => {
    jest.useRealTimers()
  })

  it('keeps reading the plan after checkout until the subscription shows', async () => {
    jest.useFakeTimers()
    mockSearch = 'checkout=success'
    // The webhook lands on the third read after the redirect.
    mockApi([overview('free', null), overview('free', null), overview('free', null), overview('pro', 'sub_1')])

    render(<BillingPage />)
    await screen.findByText(/You're on Free/)

    for (let i = 0; i < 3; i++) {
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3000)
      })
    }

    await waitFor(() => expect(screen.getByText(/You're on Pro/)).toBeInTheDocument())
    const subscriptionReads = (global.fetch as jest.Mock).mock.calls.filter(([url]) =>
      String(url).endsWith('/billing/subscription')
    ).length

    // Once the plan shows, no more reads.
    await act(async () => {
      await jest.advanceTimersByTimeAsync(30000)
    })
    expect(
      (global.fetch as jest.Mock).mock.calls.filter(([url]) => String(url).endsWith('/billing/subscription')).length
    ).toBe(subscriptionReads)
    expect(showWarningToast).not.toHaveBeenCalled()
  })

  it('keeps reading past an incomplete subscription until the paid plan applies', async () => {
    jest.useFakeTimers()
    mockSearch = 'checkout=success'
    mockApi([
      overview('free', null),
      overview('free', 'sub_1', true, 'past_due'),
      overview('pro', 'sub_1'),
    ])

    render(<BillingPage />)
    await screen.findByText(/You're on Free/)
    for (let i = 0; i < 2; i++) {
      await act(async () => {
        await jest.advanceTimersByTimeAsync(3000)
      })
    }

    await waitFor(() => expect(screen.getByText(/You're on Pro/)).toBeInTheDocument())
  })

  it('does not let a slow first read put back the old plan', async () => {
    jest.useFakeTimers()
    mockSearch = 'checkout=success'
    let releaseFirst: (value: unknown) => void = () => {}
    let reads = 0
    global.fetch = jest.fn((url: string) => {
      if (url.endsWith('/billing/plans')) return json(catalog)
      reads += 1
      if (reads === 1) {
        // The first read (Free) is slow and finishes after the poll saw Pro.
        return new Promise((resolve) => {
          releaseFirst = resolve
        })
      }
      return json(overview('pro', 'sub_1'))
    }) as unknown as typeof fetch

    render(<BillingPage />)
    await act(async () => {
      await jest.advanceTimersByTimeAsync(3000)
    })
    await waitFor(() => expect(screen.getByText(/You're on Pro/)).toBeInTheDocument())

    await act(async () => {
      releaseFirst({ ok: true, json: async () => overview('free', null) })
    })

    expect(screen.getByText(/You're on Pro/)).toBeInTheDocument()
  })

  it('still shows a slow first read when a later poll failed first', async () => {
    jest.useFakeTimers()
    mockSearch = 'checkout=success'
    let releaseFirst: (value: unknown) => void = () => {}
    let reads = 0
    global.fetch = jest.fn((url: string) => {
      if (url.endsWith('/billing/plans')) return json(catalog)
      reads += 1
      if (reads === 1) {
        return new Promise((resolve) => {
          releaseFirst = resolve
        })
      }
      // Every poll fails.
      return json({}, false)
    }) as unknown as typeof fetch

    render(<BillingPage />)
    await act(async () => {
      await jest.advanceTimersByTimeAsync(3000)
    })
    expect(reads).toBeGreaterThan(1)

    await act(async () => {
      releaseFirst({ ok: true, json: async () => overview('free', null) })
    })

    expect(await screen.findByText(/You're on Free/)).toBeInTheDocument()
  })

  it('reports a failed load even when a discarded earlier read succeeded', async () => {
    // Strict Mode runs the load effect twice: the first read is discarded by
    // its cleanup and succeeds, the second (the one that counts) fails.
    let releaseFirst: (value: unknown) => void = () => {}
    let releaseSecond: (value: unknown) => void = () => {}
    let reads = 0
    global.fetch = jest.fn((url: string) => {
      if (url.endsWith('/billing/plans')) return json(catalog)
      reads += 1
      return new Promise((resolve) => {
        if (reads === 1) releaseFirst = resolve
        else releaseSecond = resolve
      })
    }) as unknown as typeof fetch

    render(
      <StrictMode>
        <BillingPage />
      </StrictMode>
    )
    await waitFor(() => expect(reads).toBe(2))

    await act(async () => {
      releaseFirst({ ok: true, json: async () => overview('free', null) })
    })
    await act(async () => {
      releaseSecond({ ok: false, json: async () => ({}) })
    })

    expect(await screen.findByText('Your plan could not be loaded. Please try again.')).toBeInTheDocument()
    expect(showErrorToast).toHaveBeenCalledWith('Failed to load your plan')
  })

  it('stops loading once polling gives up even if no read succeeded', async () => {
    jest.useFakeTimers()
    mockSearch = 'checkout=success'
    global.fetch = jest.fn((url: string) => {
      if (url.endsWith('/billing/plans')) return json(catalog)
      return json({}, false)
    }) as unknown as typeof fetch

    render(<BillingPage />)
    await act(async () => {
      await jest.advanceTimersByTimeAsync(61000)
    })

    expect(screen.getByText('Your plan could not be loaded. Please try again.')).toBeInTheDocument()
    expect(showWarningToast).toHaveBeenCalledTimes(1)
  })

  it('says so when the plan still has not updated after a minute', async () => {
    jest.useFakeTimers()
    mockSearch = 'checkout=success'
    mockApi([overview('free', null)])

    render(<BillingPage />)
    await screen.findByText(/You're on Free/)
    await act(async () => {
      await jest.advanceTimersByTimeAsync(61000)
    })

    expect(showWarningToast).toHaveBeenCalledTimes(1)
  })

  it('offers to keep a plan that is scheduled to switch to Free', async () => {
    const fetchMock = mockApi([overview('pro', 'sub_1', false), overview('pro', 'sub_1', true)])

    render(<BillingPage />)
    const keep = await screen.findByRole('button', { name: 'Keep Pro' })
    await userEvent.click(keep)

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        '/api/proxy/billing/subscription',
        expect.objectContaining({
          method: 'PATCH',
          body: JSON.stringify({ action: 'keep', tier: 'pro', subscription_id: 'sub_1' }),
        })
      )
    )
    await waitFor(() => expect(screen.getByRole('button', { name: 'Current plan' })).toBeInTheDocument())
  })

  it('lets an account moved to Free end its unpaid subscription now', async () => {
    jest.spyOn(window, 'confirm').mockReturnValue(true)
    const fetchMock = mockApi([overview('free', 'sub_1', true, 'past_due'), overview('free', null)])

    render(<BillingPage />)
    await userEvent.click(await screen.findByRole('button', { name: 'Cancel unpaid subscription' }))

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        '/api/proxy/billing/subscription',
        expect.objectContaining({
          method: 'PATCH',
          body: JSON.stringify({ action: 'cancel', at_period_end: false, only_if_unpaid: true, subscription_id: 'sub_1' }),
        })
      )
    )
  })

  it('stops a paid subscription on Free renewing rather than ending it now', async () => {
    jest.spyOn(window, 'confirm').mockReturnValue(true)
    const fetchMock = mockApi([overview('free', 'sub_1', true, 'active'), overview('free', 'sub_1', false, 'active')])

    render(<BillingPage />)
    await userEvent.click(await screen.findByRole('button', { name: 'Stop renewal' }))

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        '/api/proxy/billing/subscription',
        expect.objectContaining({
          method: 'PATCH',
          body: JSON.stringify({ action: 'cancel', at_period_end: true, subscription_id: 'sub_1' }),
        })
      )
    )
  })

  it('switches a plan with no Stripe subscription to Free right away', async () => {
    const confirm = jest.spyOn(window, 'confirm').mockReturnValue(true)
    const fetchMock = mockApi([overview('pro', null), overview('free', null)], { tier: 'free' })

    render(<BillingPage />)
    await userEvent.click(await screen.findByRole('button', { name: 'Switch to Free' }))

    expect(confirm).toHaveBeenCalledWith('Switch to Free now?')
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        '/api/proxy/billing/subscription',
        expect.objectContaining({
          method: 'PATCH',
          // null says the page showed no Stripe subscription.
          body: JSON.stringify({ action: 'cancel', at_period_end: true, subscription_id: null }),
        })
      )
    )
    await waitFor(() => expect(showSuccessToast).toHaveBeenCalledWith("You're now on Free."))
  })

  it('switches a paid Stripe plan to Free at the end of the period', async () => {
    const confirm = jest.spyOn(window, 'confirm').mockReturnValue(true)
    const fetchMock = mockApi([overview('pro', 'sub_1'), overview('pro', 'sub_1', false)], { tier: 'pro' })

    render(<BillingPage />)
    await userEvent.click(await screen.findByRole('button', { name: 'Switch to Free' }))

    expect(confirm).toHaveBeenCalledWith('Switch to Free at the end of your current billing period?')
    // The cancel names the subscription shown, so a replaced one is refused.
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/proxy/billing/subscription',
      expect.objectContaining({
        method: 'PATCH',
        body: JSON.stringify({ action: 'cancel', at_period_end: true, subscription_id: 'sub_1' }),
      })
    )
    await waitFor(() =>
      expect(showSuccessToast).toHaveBeenCalledWith('Your plan will switch to Free at the end of this billing period.')
    )
  })

  it('names the subscription shown when upgrading a paid plan', async () => {
    const fetchMock = mockApi([overview('creator', 'sub_1'), overview('pro', 'sub_1')], { tier: 'pro' })

    render(<BillingPage />)
    await userEvent.click(await screen.findByRole('button', { name: 'Upgrade to Pro' }))

    // A subscription replaced since the page loaded is refused, not changed.
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        '/api/proxy/billing/subscription',
        expect.objectContaining({
          method: 'PATCH',
          body: JSON.stringify({ action: 'upgrade', tier: 'pro', subscription_id: 'sub_1' }),
        })
      )
    )
  })

  it('reads a renewal time without an offset as UTC', async () => {
    // jest.config.js runs the tests in California's zone.
    const plan = overview('pro', 'sub_1')
    // 1 AM UTC on the 2nd is still the 1st in California.
    plan.subscription.renewal_date = '2026-12-02T01:00:00'
    mockApi([plan])

    render(<BillingPage />)

    expect(await screen.findByText(/renewing on December 1, 2026/)).toBeInTheDocument()
  })

  it('points out the plan picked before signing up', async () => {
    mockSearch = 'plan=creator'
    mockApi([overview('free', null)])

    render(<BillingPage />)

    expect(await screen.findByText('You picked Creator. Choose it below to continue.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Choose Creator' })).toBeEnabled()
  })
})
