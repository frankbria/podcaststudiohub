# Podcast Studio Hub 🎤️

[![Follow on X](https://img.shields.io/twitter/follow/FrankBria18044?style=social)](https://x.com/FrankBria18044)

A multi-tenant SaaS platform for AI-generated podcasts. It began as a wrapper around the open-source [Podcastfy](https://github.com/souzatharsis/podcastfy) package and now runs its own generation engine (`apps/api/src/engine/`).

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

## Overview

Podcast Studio Hub is a full-stack web application that turns web pages, PDFs, YouTube videos and plain text into AI-generated podcast episodes. Around the generation engine it provides:

- **User authentication and authorization** (JWT-based)
- **Project and episode management**
- **Asynchronous background processing** with Celery
- **Multi-tenant data isolation**
- **RESTful API** built with FastAPI
- **Modern web interface** built with Next.js
- **Production-ready deployment** for VPS hosting

## Architecture

This is a **monorepo** containing:

```
podcaststudiohub/
├── apps/
│   ├── api/              # FastAPI backend (Python)
│   └── web/              # Next.js frontend (TypeScript/React)
├── deployment/           # VPS deployment configurations
└── tests/                # E2E test suite (Playwright)
```

### Tech Stack

**Backend (FastAPI)**
- Python 3.11+
- FastAPI for API framework
- SQLAlchemy ORM with PostgreSQL
- Alembic for database migrations
- Celery + Redis for async task processing
- Bcrypt for password hashing
- In-repo generation engine (`src/engine/`): scripts via the Google Gemini and OpenAI SDKs, voices via OpenAI, ElevenLabs and Edge TTS

**Frontend (Next.js)**
- Next.js 16 (App Router)
- TypeScript
- React 19
- Tailwind CSS + Shadcn/UI components
- NextAuth.js for authentication
- TanStack Query for data fetching

**Infrastructure**
- PostgreSQL 15 for database
- Redis for caching and task queue
- Nginx as reverse proxy
- PM2 for process management
- VPS deployment (Ubuntu/Debian)

## Features

### Core Podcast Generation
- Transform content (websites, PDFs, YouTube videos, plain text) into engaging audio conversations
- Scripts written with Google Gemini or OpenAI models
- Standard voices (OpenAI, Edge TTS) and premium ElevenLabs voices
- Short-form (2-5 min) and long-form (30+ min) podcasts
- Multi-language support

### Platform Features
- **User Management**: Secure authentication with JWT tokens
- **Project Organization**: Group episodes into projects
- **Episode Management**: Create, track, and manage podcast episodes
- **Content Sources**: Support for web URLs, PDF uploads, and plain text
- **Background Processing**: Async generation with progress tracking
- **Multi-tenant**: Complete data isolation per user
- **Storage**: Local filesystem with optional S3 integration

## Plans

Plans are metered in minutes of finished audio. The numbers below are defined once in
`apps/api/src/utils/pricing.py`; the public `/pricing` page and the in-app `/billing` page read them from
`GET /billing/plans`, so they cannot drift from what billing enforces.

| Plan | Price | Audio minutes a month | Voices | Storage |
|---|---|---|---|---|
| Free | $0 | 20 | Standard | 1 GB |
| Creator | $25/month | 200 | Standard and premium | 10 GB |
| Pro | $49/month | 500 | Standard and premium | 50 GB |

- A premium (ElevenLabs) audio minute counts as 4 minutes of allowance.
- Minutes reset on the 1st of each month and do not roll over; generation stops at the limit.
- Paid plans are bought through Stripe Checkout and charged at the Stripe Price ids in
  `STRIPE_PRICE_CREATOR_MONTHLY` and `STRIPE_PRICE_PRO_MONTHLY`. Billing also needs `STRIPE_SECRET_KEY`,
  `STRIPE_WEBHOOK_SECRET` and a Stripe webhook endpoint for `customer.subscription.*` events. The API
  serves it at `/billing/webhooks/stripe`; behind the bundled nginx config (`deployment/nginx/`), which
  sends `/api/*` to the API, register `https://<your-host>/api/billing/webhooks/stripe` in Stripe.

## Getting Started

### Prerequisites

- Python 3.11 or higher
- Node.js 24 (the version in `.nvmrc`; `nvm use` picks it up)
- PostgreSQL 15+
- Redis 7+
- FFmpeg (for audio processing)

### Local Development Setup

#### 1. Clone the Repository

```bash
git clone https://github.com/frankbria/podcaststudiohub.git
cd podcaststudiohub
pre-commit install   # installs secret-scanner and hygiene hooks (requires pre-commit: pip install pre-commit)
```

#### 2. Set Up Backend (API)

```bash
cd apps/api

# Create virtual environment
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install dependencies (uv reads apps/api/pyproject.toml)
uv sync

# Configure environment variables
cp .env.example .env
# Edit .env with your settings:
# - DATABASE_URL
# - REDIS_URL
# - JWT_SECRET_KEY
# - ENCRYPTION_KEY
# - API keys (OPENAI_API_KEY, GEMINI_API_KEY, etc.)

# Run database migrations
alembic upgrade head

# Start the API server
uvicorn src.main:app --reload --host 0.0.0.0 --port 8000

# In another terminal, start Celery worker
celery -A src.worker worker --loglevel=info
```

#### 3. Set Up Frontend (Web)

```bash
cd apps/web

# Install dependencies
npm install

# Configure environment variables
cp .env.example .env.local
# Edit .env.local with your settings:
# - NEXT_PUBLIC_API_URL=http://localhost:8000
# - NEXTAUTH_SECRET
# - NEXTAUTH_URL=http://localhost:3000

# Start development server
npm run dev
```

#### 4. Access the Application

- **Frontend**: http://localhost:3000
- **API Documentation**: http://localhost:8000/docs
- **API Health Check**: http://localhost:8000/health

### Environment Variables

#### Backend (`apps/api/.env`)

```bash
# Database
DATABASE_URL=postgresql://user:password@localhost/podcastfy

# Redis
REDIS_URL=redis://localhost:6379/0

# Security
JWT_SECRET_KEY=<generate-with-openssl-rand-hex-32>
JWT_ALGORITHM=HS256
ENCRYPTION_KEY=<generate-with-openssl-rand-hex-32>

# API Settings
DEBUG=True
LOG_LEVEL=INFO
API_HOST=0.0.0.0
API_PORT=8000
CORS_ORIGINS=http://localhost:3000

# AI API Keys (users can override in their profiles)
OPENAI_API_KEY=sk-...
GEMINI_API_KEY=...
ELEVENLABS_API_KEY=...

# Storage (optional S3)
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...
AWS_S3_BUCKET=...
```

#### Frontend (`apps/web/.env.local`)

```bash
NEXT_PUBLIC_API_URL=http://localhost:8000
NEXTAUTH_URL=http://localhost:3000
NEXTAUTH_SECRET=<generate-with-openssl-rand-hex-32>
```

## Production Deployment

Deployment to **<SERVER_IP>** (`/opt/podcaststudiohub/`) using **PM2** for process management.

### Automated Deployment (Recommended)

**GitHub Actions automatically deploys on push to `main`:**

```bash
git push origin main
```

The workflow (`.github/workflows/deploy-dev.yml`):
- Runs tests (API + Frontend)
- Builds Next.js frontend
- Syncs code via rsync
- Installs dependencies with `uv` and `npm`
- Runs database migrations
- Restarts PM2 processes
- Performs health checks

**Manual trigger in GitHub:**
1. Go to **Actions** tab
2. Select **Deploy to Development**
3. Click **Run workflow**

### Manual Deployment

For manual deployment that parallels the GitHub Actions workflow, see [`deployment/README.md`](deployment/README.md).

### Deployment Features

- **Process Manager**: PM2 for all services (API, Celery, Frontend)
- **Python Dependencies**: Managed with `uv`
- **Database Migrations**: Automated Alembic migrations
- **Nginx Reverse Proxy**: Routes traffic to PM2 processes
- **Health Checks**: Automated verification after deployment
- **SSL/TLS**: Configured for https://dev.podcaststudiohub.me

See [`deployment/README.md`](deployment/README.md) for complete deployment documentation and troubleshooting.

## Project Structure

```
podcaststudiohub/
├── apps/
│   ├── api/                          # FastAPI backend
│   │   ├── src/
│   │   │   ├── api/                  # API endpoints (routers)
│   │   │   ├── models/               # SQLAlchemy models
│   │   │   ├── schemas/              # Pydantic schemas
│   │   │   ├── services/             # Business logic
│   │   │   │   ├── auth_service.py   # Authentication
│   │   │   │   ├── podcast_service.py # Podcast generation
│   │   │   │   └── storage_service.py # File storage
│   │   │   ├── middleware/           # CORS, tenant context
│   │   │   ├── routers/              # API route handlers
│   │   │   ├── config.py             # Configuration
│   │   │   ├── database.py           # Database connection
│   │   │   ├── main.py               # FastAPI app
│   │   │   └── worker.py             # Celery worker
│   │   ├── alembic/                  # Database migrations
│   │   └── pyproject.toml            # Python dependencies
│   │
│   └── web/                          # Next.js frontend
│       ├── src/
│       │   ├── app/                  # App router pages
│       │   ├── components/           # React components
│       │   ├── lib/                  # Utilities
│       │   └── styles/               # CSS styles
│       └── package.json              # Node dependencies
│
├── deployment/                       # Deployment configs
│   ├── nginx/                        # Nginx configuration
│   ├── scripts/                      # Deployment scripts
│   ├── tests/                        # Deployment smoke tests
│   └── README.md                     # Deployment guide & host hardening
│
├── tests/                            # Test suite
│   └── e2e/                          # Playwright end-to-end tests
│
├── data/                             # New runtime output gitignored; committed sample audio stays tracked
│   ├── audio/                        # Generated podcasts
│   └── transcripts/                  # Generated transcripts
│
├── .github/workflows/                # CI/CD workflows
│   └── deploy-dev.yml                # Deployment workflow
│
├── package.json                      # Root npm scripts (orchestrates both apps)
├── CLAUDE.md                         # Claude Code instructions
└── README.md                         # This file
```

## API Endpoints

### Authentication
- `POST /api/auth/register` - Register new user
- `POST /api/auth/login` - Login user
- `POST /api/auth/logout` - Logout user
- `GET /api/auth/me` - Get current user
- `DELETE /api/auth/me` - Permanently erase the account (GDPR; requires password re-entry)

### Projects
- `GET /api/projects` - List user's projects
- `POST /api/projects` - Create new project
- `GET /api/projects/{id}` - Get project details
- `PUT /api/projects/{id}` - Update project
- `DELETE /api/projects/{id}` - Delete project

### Episodes
- `GET /api/episodes` - List episodes
- `POST /api/episodes` - Create episode
- `GET /api/episodes/{id}` - Get episode details
- `PUT /api/episodes/{id}` - Update episode
- `DELETE /api/episodes/{id}` - Delete episode

### Content & Generation
- `POST /api/content/extract` - Extract content from source
- `POST /api/generate/podcast` - Generate podcast (async)
- `GET /api/generate/status/{task_id}` - Get generation status
- `GET /api/episodes/{id}/audio` - Download audio file

### Billing
- `GET /api/billing/plans` - Public plan catalog (no sign-in)
- `GET /api/billing/subscription` - Current plan, minutes used and plan features
- `POST /api/billing/checkout` - Start Stripe Checkout for a paid plan
- `PATCH /api/billing/subscription` - Upgrade, downgrade or cancel
- `GET /api/billing/usage` - Usage for the current month

See full API documentation at http://localhost:8000/docs (when running locally).

## Testing

```bash
# Run all tests
pytest

# Run with coverage
pytest --cov=src --cov-report=html

# Run specific test file
pytest tests/test_api.py

# Run frontend tests
cd apps/web
npm test

# Run end-to-end tests with Playwright
npx playwright test
```

## Development Workflow

### Backend Development

```bash
cd apps/api

# Activate virtual environment
source .venv/bin/activate

# Install new dependency
uv add <package-name>

# Create database migration
alembic revision --autogenerate -m "Description"

# Run migration
alembic upgrade head

# Run tests
pytest

# Format code
black src/ tests/
ruff check src/ tests/
```

### Frontend Development

```bash
cd apps/web

# Install new dependency
npm install <package-name>

# Run development server
npm run dev

# Build for production
npm run build

# Run production build locally
npm start

# Lint
npm run lint
```

## Contributing

Contributions are welcome! Please:

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Run `pre-commit install` once after cloning so the secret-scanner and hygiene hooks run on every commit
4. Commit your changes (`git commit -m 'Add amazing feature'`)
5. Push to the branch (`git push origin feature/amazing-feature`)
6. Open a Pull Request

### Code Style

- **Python**: Follow PEP 8, use Black formatter, type hints required
- **TypeScript**: Follow ESLint config, use Prettier formatter
- **Git**: Conventional commits preferred

## Origins

This project began as a wrapper around the excellent [Podcastfy](https://github.com/souzatharsis/podcastfy)
package by Tharsis T. P. Souza. That dependency was removed in #543: generation now runs on the in-repo engine
in `apps/api/src/engine/`, and `tests/test_dependency_reachability.py` keeps podcastfy's dependency tree out.

## License

This project is licensed under the Apache License 2.0 - see the [LICENSE](LICENSE) file for details.

## Acknowledgments

- [Podcastfy](https://github.com/souzatharsis/podcastfy) by Tharsis T. P. Souza - The project this one grew out of
- [FastAPI](https://fastapi.tiangolo.com/) - Modern Python web framework
- [Next.js](https://nextjs.org/) - React framework for production
- [Shadcn/UI](https://ui.shadcn.com/) - Beautiful UI components

## Support

- **Documentation**: See [`deployment/`](deployment/) directory for deployment docs
- **Issues**: Report bugs or request features via GitHub Issues
- **API Docs**: Available at `/docs` endpoint when API is running

---

**Repository**: https://github.com/frankbria/podcaststudiohub
**Origin**: https://github.com/souzatharsis/podcastfy
