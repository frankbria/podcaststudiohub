"""Remove the Google voice providers (gemini, gemini_multi)

The two Google Cloud Text-to-Speech backends are gone from the engine: the
platform never held Google Cloud credentials, so they could not produce audio,
and the voice picker already hid them. This drops them from the provider check
constraint, which 001 created with all five.

Rows still naming either provider would violate the narrowed constraint, so
they are first switched to Edge with the voices the web app gives a new Edge
configuration. Edge is the one provider that needs no API key, so the switch
cannot leave a deployment holding a configuration it has no credentials for
(OpenAI, the engine's no-configuration fallback, needs OPENAI_API_KEY). Each
row keeps its id, name, owner and default flag, so the episodes and projects
that point at it keep their link.

The fallback voices are US English whatever language_code a Google row held.
That is deliberate rather than a mapping table: no deployment of this platform
ever had Google Cloud credentials, so no Google row has produced audio in any
language, and the web picker no longer offered these providers. A row's owner
can pick another voice for a non-English show at any time.

The table is locked before the backfill, so a Google row written by an API
still running the old code cannot land between the backfill and the new
constraint and make the constraint fail.

Gemini for script writing (GEMINI_API_KEY, ENGINE_GEMINI_MODEL) is unaffected:
it has nothing to do with this table.

Both statements are idempotent, so a rerun is a no-op (#318).

Revision ID: 022
Revises: 021
Create Date: 2026-12-01 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '022'
down_revision: Union[str, None] = '021'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


CONSTRAINT = 'tts_config_provider_check'
# A literal rather than a bound parameter: `alembic upgrade --sql` renders
# statements without binding, and a bound value would come out as NULL.
FALLBACK_CONFIG = '{"voice_1": "en-US-GuyNeural", "voice_2": "en-US-JennyNeural"}'


def upgrade() -> None:
    # tts_configurations is under FORCE RLS for the app role. A migration runs
    # as a role that may bypass it; with row_security=off a no-bypass role
    # errors instead of silently touching only the rows of no tenant (#301).
    op.execute("SET LOCAL row_security = off")
    # Hold writes until the transaction commits (ALTER TABLE takes this lock
    # anyway; taking it first closes the gap before the backfill).
    op.execute("LOCK TABLE tts_configurations IN ACCESS EXCLUSIVE MODE")
    op.execute(
        "UPDATE tts_configurations "
        f"SET provider = 'edge', config = '{FALLBACK_CONFIG}'::jsonb "
        "WHERE provider IN ('gemini', 'gemini_multi')"
    )
    op.drop_constraint(CONSTRAINT, 'tts_configurations', type_='check')
    op.create_check_constraint(
        CONSTRAINT,
        'tts_configurations',
        "provider IN ('openai', 'elevenlabs', 'edge')",
    )


def downgrade() -> None:
    # Restores the five-provider constraint only. The converted rows stay on
    # Edge: their Google settings were overwritten and named no voice the
    # engine could use, so there is nothing meaningful to put back.
    op.drop_constraint(CONSTRAINT, 'tts_configurations', type_='check')
    op.create_check_constraint(
        CONSTRAINT,
        'tts_configurations',
        "provider IN ('openai', 'elevenlabs', 'gemini', 'gemini_multi', 'edge')",
    )
