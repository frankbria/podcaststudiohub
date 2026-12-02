const nextJest = require('next/jest')

// Run in a zone that isn't UTC, so a date read in the wrong zone shows up as
// a wrong day in tests instead of passing on a UTC machine. Set before the
// workers start, which inherit it.
process.env.TZ = 'America/Los_Angeles'

/** @type {import('jest').Config} */
const createJestConfig = nextJest({
  // Provide the path to your Next.js app to load next.config.js and .env files in your test environment
  dir: './',
})

// Add any custom config to be passed to Jest
const config = {
  // Add more setup options before each test is run
  setupFilesAfterEnv: ['<rootDir>/jest.setup.js'],

  // Test environment
  testEnvironment: 'jest-environment-jsdom',

  // Module name mapping for path aliases and stubs for packages not installed in test env
  moduleNameMapper: {
    '^@/(.*)$': '<rootDir>/src/$1',
    '^@radix-ui/react-progress$': '<rootDir>/__mocks__/@radix-ui/react-progress.tsx',
    '^@radix-ui/react-select$': '<rootDir>/__mocks__/@radix-ui/react-select.tsx',
    '^@radix-ui/react-dropdown-menu$': '<rootDir>/__mocks__/@radix-ui/react-dropdown-menu.tsx',
    '^@hugeicons/react$': '<rootDir>/__mocks__/@hugeicons/react.tsx',
    '^@hugeicons/core-free-icons$': '<rootDir>/__mocks__/@hugeicons/core-free-icons.ts',
  },

  // Coverage collection settings
  collectCoverageFrom: [
    'src/**/*.{js,jsx,ts,tsx}',
    '!src/**/*.d.ts',
    '!src/**/*.stories.{js,jsx,ts,tsx}',
    '!src/**/__tests__/**',
    '!src/**/*.test.{js,jsx,ts,tsx}',
    '!src/**/*.spec.{js,jsx,ts,tsx}',
    '!src/app/**/layout.tsx', // layout boilerplate only — pages and route handlers stay under coverage
    '!src/types/**', // Exclude type definitions
  ],

  // Coverage thresholds — enforced at 80% across all metrics
  coverageThreshold: {
    global: {
      branches: 80,
      functions: 80,
      lines: 80,
      statements: 80,
    },
  },

  // Coverage reporters
  coverageReporters: ['lcov', 'html', 'text', 'json-summary'],

  // Coverage directory
  coverageDirectory: 'coverage/frontend',

  // Test match patterns
  testMatch: [
    '**/__tests__/**/*.[jt]s?(x)',
    '**/?(*.)+(spec|test).[jt]s?(x)',
  ],

  // Exclude Playwright E2E tests from Jest
  testPathIgnorePatterns: ['/node_modules/', '/e2e/'],
}

// createJestConfig is exported this way to ensure that next/jest can load the Next.js config which is async
module.exports = createJestConfig(config)
