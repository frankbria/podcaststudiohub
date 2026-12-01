"""Migration 022: drop the Google voice providers from tts_configurations.

Runs the migration's real SQL against the real database (superuser connection,
one transaction, rolled back at the end) through alembic's own Operations, as
test_migration_019 does. The test database is already at head, so each test
first runs 022's downgrade to restore the old constraint, which is the only way
to seed a row that still names a Google provider.
"""
import importlib.util
import json
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.exc import IntegrityError

from src.database import SyncSessionLocal

MIGRATION = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "022_remove_google_tts.py"


def _migration():
    spec = importlib.util.spec_from_file_location("migration_022", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_chains_after_021():
    module = _migration()
    assert (module.revision, module.down_revision) == ("022", "021")


@pytest.fixture
def connection():
    """A superuser connection in a transaction that is always rolled back."""
    with SyncSessionLocal() as session:
        engine = session.get_bind()
    with engine.connect() as conn:
        tx = conn.begin()
        try:
            yield conn
        finally:
            tx.rollback()


def _run(conn, step):
    with Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), step)()


def _seed(conn):
    tenant = uuid.uuid4()
    user = uuid.uuid4()
    conn.execute(sa.text(
        "INSERT INTO users (id, email, password_hash, tenant_id, created_at, updated_at) "
        "VALUES (:id, :email, 'x', :tenant, now(), now())"
    ), {"id": user, "email": f"m022-{user}@test.local", "tenant": tenant})

    ids = {}

    def config(name, provider, body, is_default=False):
        ids[name] = uuid.uuid4()
        conn.execute(sa.text(
            "INSERT INTO tts_configurations (id, user_id, tenant_id, name, provider, config, is_default) "
            "VALUES (:id, :user, :tenant, :name, :provider, CAST(:config AS jsonb), :is_default)"
        ), {"id": ids[name], "user": user, "tenant": tenant, "name": name,
            "provider": provider, "config": json.dumps(body), "is_default": is_default})

    config("single", "gemini", {"model": "en-US-Studio-MultiSpeaker", "language_code": "en-US"}, True)
    config("multi", "gemini_multi", {"model": "gemini-2.5-flash-tts", "language_code": "en-US"})
    config("eleven", "elevenlabs", {"model": "eleven_v3", "voice_1_id": "a", "voice_2_id": "b"})
    return ids


def _row(conn, config_id):
    return conn.execute(sa.text(
        "SELECT name, provider, config, is_default FROM tts_configurations WHERE id = :id"
    ), {"id": config_id}).one()


def test_google_rows_move_to_the_fallback_voice_and_keep_their_identity(connection):
    _run(connection, "downgrade")
    ids = _seed(connection)

    _run(connection, "upgrade")

    for name in ("single", "multi"):
        row = _row(connection, ids[name])
        assert row.name == name
        assert row.provider == "edge"
        assert row.config == {"voice_1": "en-US-GuyNeural", "voice_2": "en-US-JennyNeural"}
    assert _row(connection, ids["single"]).is_default
    eleven = _row(connection, ids["eleven"])
    assert (eleven.provider, eleven.config["voice_1_id"]) == ("elevenlabs", "a")


def test_offline_sql_carries_the_fallback_config():
    """`alembic upgrade --sql` renders without binding parameters, so a bound
    value would come out as NULL and the NOT NULL config column would refuse
    it when the script is applied."""
    import io

    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer}
    )
    with Operations.context(context):
        _migration().upgrade()

    sql = buffer.getvalue()
    assert "SET provider = 'edge', config = '{\"voice_1\": \"en-US-GuyNeural\"" in sql
    assert "NULL" not in sql


def test_the_narrowed_constraint_refuses_a_google_provider(connection):
    _run(connection, "downgrade")
    ids = _seed(connection)
    _run(connection, "upgrade")

    with pytest.raises(IntegrityError, match="tts_config_provider_check"):
        with connection.begin_nested():
            connection.execute(sa.text(
                "UPDATE tts_configurations SET provider = 'gemini' WHERE id = :id"
            ), {"id": ids["eleven"]})


def test_a_rerun_changes_nothing(connection):
    _run(connection, "downgrade")
    ids = _seed(connection)
    _run(connection, "upgrade")

    _run(connection, "upgrade")

    assert _row(connection, ids["multi"]).provider == "edge"
    assert _row(connection, ids["eleven"]).provider == "elevenlabs"
