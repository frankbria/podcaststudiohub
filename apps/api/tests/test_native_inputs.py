"""_load_native_inputs against the real database (issue #543, PR A).

The native engine reads the stored TTS provider and the raw config from the
episode row, because the router sends podcastfy's renamed provider and nested
voice shape. Rows are committed through the sync ORM (the task's own session
cannot see the API test client's uncommitted transaction), and the user is
deleted afterwards; ON DELETE CASCADE removes the rest.
"""
import uuid

import pytest

from sqlalchemy import delete

from src.database import SyncSessionLocal
from src.engine import EngineError
from src.models.billing_subscription import BillingSubscription
from src.models.episode import Episode
from src.models.project import Project
from src.models.tts_configuration import TTSConfiguration
from src.models.user import User
from src.tasks.podcast_generation import _load_native_inputs

GEMINI_MULTI = {"model": "gemini-2.5-flash-tts", "language_code": "en-US"}
ELEVENLABS = {"model": "eleven_v3", "voice_1_id": "voiceA", "voice_2_id": "voiceB"}


@pytest.fixture
def make_episode():
    """Commit a user + project + episode, optionally with TTS configs."""
    created = []

    def make(episode_tts=None, project_tts=None, podcast_metadata=None, tier=None):
        tenant_id = uuid.uuid4()
        with SyncSessionLocal() as db:
            user = User(
                email=f"native-inputs-{uuid.uuid4()}@test.local",
                password_hash="x",
                tenant_id=tenant_id,
            )
            db.add(user)
            db.flush()
            if tier is not None:
                db.add(BillingSubscription(user_id=user.id, tenant_id=tenant_id, tier=tier))

            def tts(spec):
                if spec is None:
                    return None
                provider, config = spec
                row = TTSConfiguration(
                    user_id=user.id, tenant_id=tenant_id, name=provider,
                    provider=provider, config=config,
                )
                db.add(row)
                db.flush()
                return row.id

            project = Project(
                user_id=user.id, tenant_id=tenant_id, name="P",
                default_tts_config_id=tts(project_tts),
                podcast_metadata=podcast_metadata or {},
            )
            db.add(project)
            db.flush()
            episode = Episode(
                user_id=user.id, project_id=project.id, tenant_id=tenant_id,
                episode_number=1, episode_metadata={"title": "E"},
                tts_config_id=tts(episode_tts),
            )
            db.add(episode)
            db.commit()
            created.append(user.id)
            return str(episode.id), str(user.id)

    yield make
    with SyncSessionLocal() as db:
        for user_id in created:
            # billing_subscriptions has no FK to users, so no cascade.
            db.execute(delete(BillingSubscription).where(BillingSubscription.user_id == user_id))
            db.delete(db.get(User, user_id))
        db.commit()


def test_the_episode_config_is_read_with_its_stored_provider_name(make_episode):
    episode_id, user_id = make_episode(episode_tts=("gemini_multi", GEMINI_MULTI))

    assert _load_native_inputs(episode_id) == (user_id, "gemini_multi", GEMINI_MULTI, {})


def test_the_episode_config_wins_over_the_project_default(make_episode):
    episode_id, _ = make_episode(
        episode_tts=("gemini_multi", GEMINI_MULTI),
        project_tts=("elevenlabs", ELEVENLABS),
    )

    assert _load_native_inputs(episode_id)[1] == "gemini_multi"


def test_the_project_default_applies_when_the_episode_has_none(make_episode):
    episode_id, _ = make_episode(project_tts=("elevenlabs", ELEVENLABS), tier="creator")

    _, provider, config, _ = _load_native_inputs(episode_id)

    assert (provider, config) == ("elevenlabs", ELEVENLABS)


@pytest.mark.parametrize("tier", [None, "free"])
def test_a_voice_the_plan_does_not_include_is_refused_before_any_paid_call(make_episode, tier):
    """The API checks the voice at dispatch; the worker checks it again, because
    the episode's or project's voice (or the plan) can change while the task
    waits in the queue."""
    episode_id, _ = make_episode(episode_tts=("elevenlabs", ELEVENLABS), tier=tier)

    with pytest.raises(EngineError, match="elevenlabs"):
        _load_native_inputs(episode_id)


def test_a_paid_plan_may_use_premium_voices(make_episode):
    episode_id, _ = make_episode(episode_tts=("elevenlabs", ELEVENLABS), tier="pro")

    assert _load_native_inputs(episode_id)[1] == "elevenlabs"


def test_an_unconfigured_episode_gets_podcastfys_default_voices(make_episode):
    """Behaviour-preserving: podcastfy's own defaults were openai echo / shimmer."""
    episode_id, _ = make_episode()

    _, provider, config, _ = _load_native_inputs(episode_id)

    assert provider == "openai"
    assert (config["voice_1"], config["voice_2"]) == ("echo", "shimmer")


def test_an_unknown_episode_is_refused():
    with pytest.raises(EngineError):
        _load_native_inputs(str(uuid.uuid4()))



@pytest.mark.parametrize("review,requested,allowed", [
    ("pending", True, False),   # held: platform distribution skipped
    ("pending", False, False),  # nothing requested, nothing to hold
    ("approved", True, True),   # reviewed: released
    (None, True, True),         # clean script: untouched
])
def test_platform_distribution_is_held_while_flags_await_review(
    make_episode, review, requested, allowed
):
    """#576: the hold is a property of the episode row, read at dispatch."""
    from src.tasks.podcast_generation import _distribution_allowed

    episode_id, _ = make_episode()
    with SyncSessionLocal() as db:
        episode = db.get(Episode, uuid.UUID(episode_id))
        episode.generation_progress = {"content_flags": [], "content_review": review}
        db.commit()

    assert _distribution_allowed(episode_id, requested) is allowed


def test_the_projects_show_title_and_description_name_the_show(make_episode):
    """#621: the engine's own default name is podcastfy's 'PODCASTIFY'."""
    episode_id, _ = make_episode(
        podcast_metadata={"show_title": "The Signal Room", "description": "Retrieval, weekly.", "author": "A"}
    )

    assert _load_native_inputs(episode_id)[3] == {
        "podcast_name": "The Signal Room",
        "podcast_tagline": "Retrieval, weekly.",
    }


def test_a_project_without_a_description_names_only_the_show(make_episode):
    episode_id, _ = make_episode(podcast_metadata={"show_title": "The Signal Room"})

    assert _load_native_inputs(episode_id)[3] == {"podcast_name": "The Signal Room"}
