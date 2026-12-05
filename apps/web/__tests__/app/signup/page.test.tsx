import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import SignupPage from '@/app/signup/page'

const mockPush = jest.fn()

jest.mock('next/navigation', () => ({
  useRouter: () => ({ push: mockPush }),
  useSearchParams: () => new URLSearchParams(window.location.search),
}))

async function fillAndSubmit() {
  await userEvent.type(screen.getByLabelText(/email/i), 'a@b.com')
  await userEvent.type(screen.getByLabelText(/password/i), 'password123')
  await userEvent.click(screen.getByRole('button', { name: /sign up/i }))
}

describe('SignupPage', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    window.history.replaceState({}, '', '/signup')
  })

  it('carries a plan picked on the pricing page on to sign-in', async () => {
    window.history.replaceState({}, '', '/signup?plan=pro')
    global.fetch = jest.fn().mockResolvedValue({ ok: true, json: async () => ({}) }) as jest.Mock

    render(<SignupPage />)
    await fillAndSubmit()

    await waitFor(() => expect(mockPush).toHaveBeenCalledWith('/login?registered=true&plan=pro'))
  })

  it('keeps the picked plan on the link for people who already have an account', () => {
    window.history.replaceState({}, '', '/signup?plan=creator')

    render(<SignupPage />)

    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/login?plan=creator')
  })

  it('tells people the terms and privacy policy apply before they sign up', () => {
    render(<SignupPage />)

    const agreement = screen.getByText(/by creating an account you agree to our/i)
    // The form's links open a new tab so a half-filled form survives a look at the terms.
    for (const link of within(agreement).getAllByRole('link')) {
      expect(link).toHaveAttribute('target', '_blank')
    }
    for (const link of screen.getAllByRole('link', { name: 'Terms of Service' })) {
      expect(link).toHaveAttribute('href', '/terms')
    }
    for (const link of screen.getAllByRole('link', { name: 'Privacy Policy' })) {
      expect(link).toHaveAttribute('href', '/privacy')
    }
  })

  it('links plainly to sign-in when no plan was picked', () => {
    render(<SignupPage />)

    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/login')
  })

  it('drops a plan value that is not a plan id', async () => {
    window.history.replaceState({}, '', '/signup?plan=%2F%2Fevil.example')
    global.fetch = jest.fn().mockResolvedValue({ ok: true, json: async () => ({}) }) as jest.Mock

    render(<SignupPage />)
    await fillAndSubmit()

    await waitFor(() => expect(mockPush).toHaveBeenCalledWith('/login?registered=true'))
  })

  it('resets loading before redirecting on success', async () => {
    global.fetch = jest.fn().mockResolvedValue({ ok: true, json: async () => ({}) }) as jest.Mock

    render(<SignupPage />)
    await fillAndSubmit()

    await waitFor(() => expect(mockPush).toHaveBeenCalledWith('/login?registered=true'))
    // Button text reset (no longer "Creating account...") — proves loading=false before redirect.
    expect(screen.getByRole('button', { name: /sign up/i })).toBeInTheDocument()
  })

  it('trims whitespace from the full name before sending', async () => {
    const fetchMock = jest
      .fn()
      .mockResolvedValue({ ok: true, json: async () => ({}) }) as jest.Mock
    global.fetch = fetchMock

    render(<SignupPage />)
    await userEvent.type(screen.getByLabelText(/full name/i), '  Jane Doe  ')
    await fillAndSubmit()

    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    const body = JSON.parse(fetchMock.mock.calls[0][1].body)
    expect(body.full_name).toBe('Jane Doe')
  })

  it('shows the error and resets loading on failure', async () => {
    global.fetch = jest
      .fn()
      .mockResolvedValue({ ok: false, json: async () => ({ detail: 'Email taken' }) }) as jest.Mock

    render(<SignupPage />)
    await fillAndSubmit()

    expect(await screen.findByText('Email taken')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /sign up/i })).toBeEnabled()
    expect(mockPush).not.toHaveBeenCalled()
  })

  // A 422 from FastAPI puts an array of {msg, loc, type} in `detail`, not a string.
  // Rendering that array as a React child throws "Objects are not valid as a React
  // child" and, with no error boundary on the route, takes the whole page down —
  // which is how #481 presented (a browser-level "This page couldn't load").
  it('renders a Pydantic 422 detail array instead of crashing', async () => {
    global.fetch = jest.fn().mockResolvedValue({
      ok: false,
      status: 422,
      json: async () => ({
        detail: [
          {
            type: 'string_too_short',
            loc: ['body', 'full_name'],
            msg: 'String should have at least 1 character',
            input: '',
          },
        ],
      }),
    }) as jest.Mock

    render(<SignupPage />)
    await fillAndSubmit()

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('String should have at least 1 character')
    expect(screen.getByRole('button', { name: /sign up/i })).toBeEnabled()
    expect(mockPush).not.toHaveBeenCalled()
  })

  it('falls back to a generic message when detail carries no usable text', async () => {
    global.fetch = jest
      .fn()
      .mockResolvedValue({ ok: false, json: async () => ({ detail: [{}] }) }) as jest.Mock

    render(<SignupPage />)
    await fillAndSubmit()

    expect(await screen.findByText('Registration failed')).toBeInTheDocument()
  })

  it('announces the error via role=alert and marks the inputs invalid', async () => {
    global.fetch = jest
      .fn()
      .mockResolvedValue({ ok: false, json: async () => ({ detail: 'Email taken' }) }) as jest.Mock

    render(<SignupPage />)
    await fillAndSubmit()

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Email taken')
    expect(alert).toHaveAttribute('id', 'signup-error')

    const email = screen.getByLabelText(/email/i)
    expect(email).toHaveAttribute('aria-invalid', 'true')
    expect(email).toHaveAttribute('aria-describedby', 'signup-error')
  })
})
