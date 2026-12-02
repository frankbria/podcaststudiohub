import { render, screen } from '@testing-library/react'
import PricingPage from '@/app/pricing/page'

const catalog = {
  plans: [
    { id: 'free', name: 'Free', price_monthly: 0, minutes_per_month: 20, premium_voices: false, storage_gb: 1 },
    { id: 'creator', name: 'Creator', price_monthly: 25, minutes_per_month: 200, premium_voices: true, storage_gb: 10 },
    { id: 'pro', name: 'Pro', price_monthly: 49, minutes_per_month: 500, premium_voices: true, storage_gb: 50 },
  ],
  premium_minute_multiplier: 4,
}

describe('PricingPage', () => {
  it('lists the plans from the API and carries a paid pick into signup', async () => {
    global.fetch = jest.fn().mockResolvedValue({ ok: true, json: async () => catalog }) as jest.Mock

    render(await PricingPage())

    expect(screen.getByText('$25/month')).toBeInTheDocument()
    expect(screen.getByText('500 audio minutes a month')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Start free' })).toHaveAttribute('href', '/signup')
    expect(screen.getByRole('link', { name: 'Get Creator' })).toHaveAttribute('href', '/signup?plan=creator')
    expect(screen.getByRole('link', { name: 'Get Pro' })).toHaveAttribute('href', '/signup?plan=pro')
  })

  it('says so when the plans cannot be loaded', async () => {
    global.fetch = jest.fn().mockResolvedValue({ ok: false, json: async () => ({}) }) as jest.Mock

    render(await PricingPage())

    expect(screen.getByRole('status')).toHaveTextContent(/pricing could not be loaded/i)
  })

  it('says so when the API cannot be reached', async () => {
    global.fetch = jest.fn().mockRejectedValue(new Error('down')) as jest.Mock

    render(await PricingPage())

    expect(screen.getByRole('status')).toHaveTextContent(/pricing could not be loaded/i)
  })
})
