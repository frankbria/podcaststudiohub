"""Remove the Google voice providers (gemini, gemini_multi)

The two Google Cloud Text-to-Speech backends are gone from the engine: the
platform never held Google Cloud credentials, so they could not produce audio,
and the voice picker already hid them. This drops them from the provider check
constraint, which 001 created with all five.

Rows still naming either provider would violate the narrowed constraint, so
they are first switched to the engine's own fallback voice (OpenAI echo and
shimmer, the voice a generation with no TTS configuration already uses). Each
keeps its id, name, owner and default flag, so the episodes and projects that
point at it keep their link and now generate instead of failing.

Gemini for script writing (GEMINI_API_KEY, ENGINE_GEMINI_MODEL) is unaffected:
it has nothing to do with this table.

Both statements are idempotent, so a rerun is a no-op (#318).

Revision ID: 022
Revises: 021
Create Date: 2026-12-01 00:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '022'
down_revision: Union[str, None] = '021'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


CONSTRAINT = 'tts_config_provider_check'
FALLBACK_CONFIG = '{"model": "gpt-4o-mini-tts", "voice_1": "echo", "voice_2": "shimmer"}'


def upgrade() -> None:
    bind = op.get_bind()
    # tts_configurations is under FORCE RLS for the app role. A migration runs
    # as a role that may bypass it; with row_security=off a no-bypass role
    # errors instead of silently touching only the rows of no tenant (#301).
    bind.execute(sa.text("SET LOCAL row_security = off"))
    bind.execute(
        sa.text(
            "UPDATE tts_configurations "
            "SET provider = 'openai', config = CAST(:config AS jsonb) "
            "WHERE provider IN ('gemini', 'gemini_multi')"
        ),
        {"config": FALLBACK_CONFIG},
    )
    op.drop_constraint(CONSTRAINT, 'tts_configurations', type_='check')
    op.create_check_constraint(
        CONSTRAINT,
        'tts_configurations',
        "provider IN ('openai', 'elevenlabs', 'edge')",
    )


def downgrade() -> None:
    # Restores the five-provider constraint only. The converted rows stay on
    # OpenAI: their Google settings were overwritten and named no voice the
    # engine could use, so there is nothing meaningful to put back.
    op.drop_constraint(CONSTRAINT, 'tts_configurations', type_='check')
    op.create_check_constraint(
        CONSTRAINT,
        'tts_configurations',
        "provider IN ('openai', 'elevenlabs', 'gemini', 'gemini_multi', 'edge')",
    )
