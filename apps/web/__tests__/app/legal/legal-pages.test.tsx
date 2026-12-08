import { render, screen } from '@testing-library/react'
import TermsPage from '@/app/terms/page'
import PrivacyPage from '@/app/privacy/page'
import { LEGAL } from '@/lib/legal'

describe('Terms of Service page', () => {
  it('names the operator, governing law and minimum age from the shared legal facts', () => {
    render(<TermsPage />)

    expect(screen.getByRole('heading', { level: 1, name: 'Terms of Service' })).toBeInTheDocument()
    expect(screen.getAllByText(new RegExp(LEGAL.company)).length).toBeGreaterThan(0)
    expect(screen.getAllByText(new RegExp(`State of ${LEGAL.governingState}`)).length).toBe(1)
    expect(screen.getByText(new RegExp(`at least ${LEGAL.minimumAge} years old`))).toBeInTheDocument()
    expect(screen.getByText(`Last updated: ${LEGAL.lastUpdated}`)).toBeInTheDocument()
  })

  it('states the cancellation and refund terms the billing code implements', () => {
    render(<TermsPage />)

    expect(screen.getByText(/stays active until the end of the period/i)).toBeInTheDocument()
    expect(screen.getByText(/payments are not refunded/i)).toBeInTheDocument()
  })

  it('links to the pricing page, the privacy policy and the contact address', () => {
    render(<TermsPage />)

    expect(screen.getByRole('link', { name: 'pricing page' })).toHaveAttribute('href', '/pricing')
    expect(screen.getAllByRole('link', { name: 'Privacy Policy' })[0]).toHaveAttribute('href', '/privacy')
    expect(screen.getAllByRole('link', { name: LEGAL.contactEmail })[0]).toHaveAttribute(
      'href',
      `mailto:${LEGAL.contactEmail}`,
    )
  })
})

describe('Privacy Policy page', () => {
  it('names every provider that receives user content', () => {
    render(<PrivacyPage />)

    expect(screen.getByRole('heading', { level: 1, name: 'Privacy Policy' })).toBeInTheDocument()
    const providers = screen.getByText(/to write scripts from your content/i)
    for (const name of ['OpenAI', 'Google', 'ElevenLabs', 'Microsoft']) {
      expect(providers).toHaveTextContent(name)
    }
    expect(screen.getAllByText(/Stripe/).length).toBeGreaterThan(0)
  })

  it('links back to the terms and to the contact address', () => {
    render(<PrivacyPage />)

    expect(screen.getAllByRole('link', { name: 'Terms of Service' })[0]).toHaveAttribute('href', '/terms')
    expect(screen.getAllByRole('link', { name: LEGAL.contactEmail })[0]).toHaveAttribute(
      'href',
      `mailto:${LEGAL.contactEmail}`,
    )
  })
})
