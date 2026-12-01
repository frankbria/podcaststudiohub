import { safeCallbackPath } from '@/lib/safe-callback'

describe('safeCallbackPath', () => {
  it.each(['/billing?plan=pro', '/dashboard', '/'])('keeps the same-site path %s', (path) => {
    expect(safeCallbackPath(path)).toBe(path)
  })

  it.each([
    null,
    '',
    'https://evil.example',
    '//evil.example',
    '/\\evil.example',
    '/\t/evil.example',
    '/\n/evil.example',
    'billing',
  ])('drops %p', (value) => {
    expect(safeCallbackPath(value)).toBeNull()
  })
})
