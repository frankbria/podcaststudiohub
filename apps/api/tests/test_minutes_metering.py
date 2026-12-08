"""Minutes-based plans (pricing review, 2026-11-30).

Generation draws on a monthly allowance of audio minutes, a premium
(ElevenLabs) minute counting four times. These tests drive the real
``/generation/.../generate`` endpoint against the database:

- a plan's voices are enforced (Free cannot generate with ElevenLabs),
- an estimate is held on the episode when generation starts and refused with
  402 when it would not fit, counting other generations still in flight,
- oversized sources are refused before anything is paid for,
- the worker bills the finished audio exactly once.
"""

import uuid
from unittest.mock import MagicMock, patch

import pytest
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import delete, select, update

from src.database import SyncSessionLocal
from src.models.billing_usage import BillingUsage
from src.models.episode import Episode
from src.models.project import Project
from src.models.user import User
from src.services.usage_service import _current_period_dates
from tests.test_generation_router import (
	ELEVENLABS_TTS_CONFIG,
	_create_template,
	_create_text_source,
	_create_tts_config,
)
from tests.test_usage_enforcement import register, seed_usage

_TEMPLATE = {
	"word_count": 300,
	"conversation_style": ["casual"],
	"roles_person1": "host",
	"roles_person2": "guest",
	"dialogue_structure": ["Introduction", "Conclusion"],
	"podcast_name": "X",
	"output_language": "en",
	"creativity": 0.7,
}


async def _project(client, headers):
	resp = await client.post("/projects", headers=headers, json={
		"name": "Minutes Project",
		"podcast_metadata": {"show_title": "S", "author": "A", "description": "D"},
	})
	assert resp.status_code == 201, resp.text
	return resp.json()["id"]


async def _episode(client, headers, project_id, number=1):
	resp = await client.post("/episodes", headers=headers, json={
		"project_id": project_id,
		"episode_number": number,
		"episode_metadata": {"title": f"Ep {number}", "description": "d"},
	})
	assert resp.status_code == 201, resp.text
	episode_id = resp.json()["id"]
	await _create_text_source(client, episode_id, headers)
	return episode_id


async def _generate(client, headers, episode_id):
	with patch("src.routers.generation.generate_podcast_task.apply_async") as dispatch:
		dispatch.return_value = MagicMock(id=f"task-{uuid.uuid4()}")
		resp = await client.post(f"/generation/episodes/{episode_id}/generate", headers=headers)
	return resp, dispatch


async def _reserved(test_db, episode_id):
	return (await test_db.execute(
		select(Episode.reserved_minutes).where(Episode.id == uuid.UUID(episode_id))
	)).scalar_one()


async def _use_elevenlabs(client, headers, episode_id, template=True):
	tts_id = await _create_tts_config(client, headers, "elevenlabs", ELEVENLABS_TTS_CONFIG)
	body = {"tts_config_id": tts_id}
	if template:
		body["template_id"] = await _create_template(client, headers, _TEMPLATE)
	resp = await client.put(f"/episodes/{episode_id}", headers=headers, json=body)
	assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Voices per plan
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_free_plan_cannot_generate_with_elevenlabs(client):
	headers, _, _ = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))
	await _use_elevenlabs(client, headers, episode_id)

	resp, dispatch = await _generate(client, headers, episode_id)

	assert resp.status_code == 403, resp.text
	assert "elevenlabs" in resp.json()["detail"]
	dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_voice_gate_holds_with_quota_enforcement_off(client, monkeypatch):
	"""Enforcement off (dev/staging) lifts quotas, never the plan's voices:
	the gate protects what a minute costs us, not a counter."""
	from src.config import settings
	monkeypatch.setattr(settings, "BILLING_ENFORCEMENT_ENABLED", False)
	headers, _, _ = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))
	await _use_elevenlabs(client, headers, episode_id, template=False)

	resp, _ = await _generate(client, headers, episode_id)

	assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_project_default_voice_is_gated_too(client):
	headers, _, _ = await register(client)
	project_id = await _project(client, headers)
	tts_id = await _create_tts_config(client, headers, "elevenlabs", ELEVENLABS_TTS_CONFIG)
	resp = await client.put(f"/projects/{project_id}", headers=headers, json={"default_tts_config_id": tts_id})
	assert resp.status_code == 200, resp.text
	episode_id = await _episode(client, headers, project_id)

	resp, _ = await _generate(client, headers, episode_id)

	assert resp.status_code == 403, resp.text


# ---------------------------------------------------------------------------
# Holding minutes when generation starts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paid_plan_holds_premium_minutes_at_four_times(client, test_db):
	headers, _, _ = await register(client)
	upgrade = await client.patch(
		"/billing/subscription", headers=headers, json={"action": "upgrade", "tier": "creator"}
	)
	assert upgrade.status_code == 200, upgrade.text
	episode_id = await _episode(client, headers, await _project(client, headers))
	await _use_elevenlabs(client, headers, episode_id)

	resp, dispatch = await _generate(client, headers, episode_id)

	assert resp.status_code == 202, resp.text
	dispatch.assert_called_once()
	# 300 words at 150 wpm = 2 minutes, x4 for ElevenLabs.
	assert await _reserved(test_db, episode_id) == 8


@pytest.mark.asyncio
async def test_default_episode_holds_fourteen_standard_minutes(client, test_db):
	headers, _, _ = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))

	resp, _ = await _generate(client, headers, episode_id)

	assert resp.status_code == 202, resp.text
	# No template: the engine's 2000-word default, 2000/150 -> 14 minutes.
	assert await _reserved(test_db, episode_id) == 14


@pytest.mark.asyncio
async def test_episode_that_does_not_fit_is_402(client, test_db):
	headers, user_id, tenant_id = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))
	await seed_usage(test_db, uuid.UUID(user_id), uuid.UUID(tenant_id), minutes_used=10)

	resp, dispatch = await _generate(client, headers, episode_id)

	assert resp.status_code == 402, resp.text
	detail = resp.json()["detail"]
	assert "14 minutes" in detail and "10 of the Free plan's 20" in detail
	dispatch.assert_not_called()
	assert await _reserved(test_db, episode_id) is None


@pytest.mark.asyncio
async def test_generations_in_flight_count_against_the_allowance(client, test_db):
	headers, _, _ = await register(client)
	project_id = await _project(client, headers)
	first = await _episode(client, headers, project_id, 1)
	second = await _episode(client, headers, project_id, 2)

	resp, _ = await _generate(client, headers, first)
	assert resp.status_code == 202, resp.text

	# 14 held by the first leaves 6 of 20; the second needs 14.
	resp, dispatch = await _generate(client, headers, second)
	assert resp.status_code == 402, resp.text
	dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_a_failed_generation_releases_its_hold(client, test_db, set_system_fields):
	headers, _, _ = await register(client)
	project_id = await _project(client, headers)
	first = await _episode(client, headers, project_id, 1)
	second = await _episode(client, headers, project_id, 2)
	resp, _ = await _generate(client, headers, first)
	assert resp.status_code == 202, resp.text

	await set_system_fields(first, generation_status="failed")

	resp, _ = await _generate(client, headers, second)
	assert resp.status_code == 202, resp.text


async def _finish_without_billing(test_db, episode_id, started_at):
	"""Leave an episode as a run whose billing write never landed: audio made,
	hold still set."""
	result = await test_db.execute(
		update(Episode)
		.where(Episode.id == uuid.UUID(episode_id))
		.values(generation_status="complete", task_started_at=started_at)
		.execution_options(synchronize_session=False)
	)
	assert result.rowcount == 1
	await test_db.flush()


@pytest.mark.asyncio
async def test_an_unbilled_finished_run_keeps_its_hold_this_period(client, test_db):
	"""If billing fails after the audio is made, the hold stands in for the
	bill rather than freeing the minutes."""
	headers, _, _ = await register(client)
	project_id = await _project(client, headers)
	first = await _episode(client, headers, project_id, 1)
	second = await _episode(client, headers, project_id, 2)
	resp, _ = await _generate(client, headers, first)
	assert resp.status_code == 202, resp.text

	await _finish_without_billing(test_db, first, datetime.now(timezone.utc))

	resp, dispatch = await _generate(client, headers, second)
	assert resp.status_code == 402, resp.text
	dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_an_unbilled_hold_from_an_earlier_period_stops_counting(client, test_db):
	headers, _, _ = await register(client)
	project_id = await _project(client, headers)
	first = await _episode(client, headers, project_id, 1)
	second = await _episode(client, headers, project_id, 2)
	resp, _ = await _generate(client, headers, first)
	assert resp.status_code == 202, resp.text

	period_start, _ = _current_period_dates()
	last_period = datetime.combine(period_start, time.min, tzinfo=timezone.utc) - timedelta(days=1)
	await _finish_without_billing(test_db, first, last_period)

	resp, _ = await _generate(client, headers, second)
	assert resp.status_code == 202, resp.text


@pytest.mark.asyncio
async def test_regenerating_records_the_last_runs_unbilled_hold(client, test_db):
	"""Overwriting a hold that is the only record of finished audio would
	erase that usage; it is recorded first."""
	headers, user_id, _ = await register(client)
	upgrade = await client.patch(
		"/billing/subscription", headers=headers, json={"action": "upgrade", "tier": "creator"}
	)
	assert upgrade.status_code == 200, upgrade.text
	episode_id = await _episode(client, headers, await _project(client, headers))
	resp, _ = await _generate(client, headers, episode_id)
	assert resp.status_code == 202, resp.text
	await _finish_without_billing(test_db, episode_id, datetime.now(timezone.utc))

	resp, _ = await _generate(client, headers, episode_id)

	assert resp.status_code == 202, resp.text
	assert await _reserved(test_db, episode_id) == 14
	period_start, _ = _current_period_dates()
	used = (await test_db.execute(
		select(BillingUsage.minutes_used).where(
			BillingUsage.user_id == uuid.UUID(user_id), BillingUsage.period_start == period_start
		)
	)).scalar_one()
	assert used == 14


async def _minutes_used_now(test_db, user_id):
	period_start, _ = _current_period_dates()
	return (await test_db.execute(
		select(BillingUsage.minutes_used).where(
			BillingUsage.user_id == uuid.UUID(user_id), BillingUsage.period_start == period_start
		)
	)).scalar_one_or_none() or 0


@pytest.mark.asyncio
async def test_deleting_an_episode_mid_run_records_its_hold(client, test_db):
	"""The worker bills by episode id, so a deleted episode's run is never
	billed; its hold is recorded as usage instead."""
	headers, user_id, _ = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))
	resp, _ = await _generate(client, headers, episode_id)
	assert resp.status_code == 202, resp.text
	await test_db.execute(
		update(Episode)
		.where(Episode.id == uuid.UUID(episode_id))
		.values(generation_status="generating")
		.execution_options(synchronize_session=False)
	)
	await test_db.flush()

	resp = await client.delete(f"/episodes/{episode_id}", headers=headers)

	assert resp.status_code == 204, resp.text
	assert await _minutes_used_now(test_db, user_id) == 14


@pytest.mark.asyncio
async def test_deleting_an_episode_still_queued_records_nothing(client, test_db):
	"""No worker has started it, and a deleted episode's inputs can't load."""
	headers, user_id, _ = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))
	resp, _ = await _generate(client, headers, episode_id)
	assert resp.status_code == 202, resp.text

	resp = await client.delete(f"/episodes/{episode_id}", headers=headers)

	assert resp.status_code == 204, resp.text
	assert await _minutes_used_now(test_db, user_id) == 0


@pytest.mark.asyncio
async def test_deleting_an_unbilled_finished_episode_records_its_hold(client, test_db):
	headers, user_id, _ = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))
	resp, _ = await _generate(client, headers, episode_id)
	assert resp.status_code == 202, resp.text
	await _finish_without_billing(test_db, episode_id, datetime.now(timezone.utc))

	resp = await client.delete(f"/episodes/{episode_id}", headers=headers)

	assert resp.status_code == 204, resp.text
	assert await _minutes_used_now(test_db, user_id) == 14


@pytest.mark.asyncio
async def test_deleting_an_episode_with_no_live_hold_records_nothing(client, test_db):
	"""A draft, or a hold from an earlier month, is not this month's usage."""
	headers, user_id, _ = await register(client)
	project_id = await _project(client, headers)
	draft = await _episode(client, headers, project_id, 1)
	old = await _episode(client, headers, project_id, 2)
	resp, _ = await _generate(client, headers, old)
	assert resp.status_code == 202, resp.text
	period_start, _ = _current_period_dates()
	last_period = datetime.combine(period_start, time.min, tzinfo=timezone.utc) - timedelta(days=1)
	await _finish_without_billing(test_db, old, last_period)

	for episode_id in (draft, old):
		resp = await client.delete(f"/episodes/{episode_id}", headers=headers)
		assert resp.status_code == 204, resp.text

	assert await _minutes_used_now(test_db, user_id) == 0


@pytest.mark.asyncio
async def test_a_slow_voice_holds_more_minutes(client, test_db):
	"""At half speed the same script takes twice as long to say."""
	headers, _, _ = await register(client)
	upgrade = await client.patch(
		"/billing/subscription", headers=headers, json={"action": "upgrade", "tier": "creator"}
	)
	assert upgrade.status_code == 200, upgrade.text
	episode_id = await _episode(client, headers, await _project(client, headers))
	tts_id = await _create_tts_config(client, headers, "openai", {
		"model": "gpt-4o-mini-tts", "voice_1": "echo", "voice_2": "shimmer", "speed": 0.5,
	})
	resp = await client.put(f"/episodes/{episode_id}", headers=headers, json={"tts_config_id": tts_id})
	assert resp.status_code == 200, resp.text

	resp, _ = await _generate(client, headers, episode_id)

	assert resp.status_code == 202, resp.text
	# 2000 words at 75 wpm -> 27 minutes.
	assert await _reserved(test_db, episode_id) == 27


@pytest.mark.asyncio
async def test_speed_only_counts_for_voices_that_apply_it(client, test_db):
	"""ElevenLabs ignores a stored speed, so it must not shrink the hold."""
	headers, _, _ = await register(client)
	upgrade = await client.patch(
		"/billing/subscription", headers=headers, json={"action": "upgrade", "tier": "pro"}
	)
	assert upgrade.status_code == 200, upgrade.text
	episode_id = await _episode(client, headers, await _project(client, headers))
	tts_id = await _create_tts_config(
		client, headers, "elevenlabs", {**ELEVENLABS_TTS_CONFIG, "speed": 4}
	)
	resp = await client.put(f"/episodes/{episode_id}", headers=headers, json={"tts_config_id": tts_id})
	assert resp.status_code == 200, resp.text

	resp, _ = await _generate(client, headers, episode_id)

	assert resp.status_code == 202, resp.text
	assert await _reserved(test_db, episode_id) == 56  # 14 minutes x4, speed ignored


@pytest.mark.asyncio
async def test_quota_enforcement_off_still_holds_but_never_refuses(client, test_db, monkeypatch):
	from src.config import settings
	monkeypatch.setattr(settings, "BILLING_ENFORCEMENT_ENABLED", False)
	headers, user_id, tenant_id = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))
	await seed_usage(test_db, uuid.UUID(user_id), uuid.UUID(tenant_id), minutes_used=20)

	resp, _ = await _generate(client, headers, episode_id)

	assert resp.status_code == 202, resp.text
	assert await _reserved(test_db, episode_id) == 14


@pytest.mark.asyncio
async def test_usage_reports_minutes_used_and_held(client, test_db):
	headers, user_id, tenant_id = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))
	await seed_usage(test_db, uuid.UUID(user_id), uuid.UUID(tenant_id), minutes_used=3)
	resp, _ = await _generate(client, headers, episode_id)
	assert resp.status_code == 202, resp.text

	usage = (await client.get("/billing/usage", headers=headers)).json()["usage"]["minutes"]

	assert usage == {"count": 3, "reserved": 14, "limit": 20, "percent": 15.0}


# ---------------------------------------------------------------------------
# Source size cap
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oversized_source_is_refused_before_dispatch(client, monkeypatch):
	from src.config import settings
	monkeypatch.setattr(settings, "ENGINE_MAX_SOURCE_CHARS", 50)
	headers, _, _ = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))

	resp, dispatch = await _generate(client, headers, episode_id)

	assert resp.status_code == 400, resp.text
	assert "characters" in resp.json()["detail"]
	dispatch.assert_not_called()


def test_source_size_counts_the_separators_the_engine_adds(monkeypatch):
	from fastapi import HTTPException
	from src.config import settings
	from src.routers.generation import _check_source_size
	monkeypatch.setattr(settings, "ENGINE_MAX_SOURCE_CHARS", 101)

	with pytest.raises(HTTPException) as exc:
		_check_source_size(["a" * 50, "b" * 50])  # joined: 102 characters
	assert exc.value.status_code == 400
	_check_source_size(["a" * 50, "b" * 49])  # joined: 101
	# A space inside the joined text survives the engine's trim.
	with pytest.raises(HTTPException):
		_check_source_size(["a" * 50 + " ", "b" * 49])


# ---------------------------------------------------------------------------
# Billing the finished audio (worker side)
# ---------------------------------------------------------------------------


@pytest.fixture
def held_episode():
	"""A committed episode holding 14 minutes, as the API leaves it."""
	tenant = uuid.uuid4()
	with SyncSessionLocal() as db:
		user = User(email=f"minutes-{uuid.uuid4()}@test.local", password_hash="x", tenant_id=tenant)
		db.add(user)
		db.flush()
		project = Project(user_id=user.id, tenant_id=tenant, name="P")
		db.add(project)
		db.flush()
		episode = Episode(
			user_id=user.id, project_id=project.id, tenant_id=tenant, episode_number=1,
			episode_metadata={"title": "E"}, reserved_minutes=14,
		)
		db.add(episode)
		db.commit()
		user_id, episode_id = user.id, str(episode.id)
	yield user_id, episode_id
	with SyncSessionLocal() as db:
		db.execute(delete(BillingUsage).where(BillingUsage.user_id == user_id))
		db.delete(db.get(User, user_id))
		db.commit()


def _minutes_used(user_id):
	period_start, _ = _current_period_dates()
	with SyncSessionLocal() as db:
		return db.execute(
			select(BillingUsage.minutes_used).where(
				BillingUsage.user_id == user_id, BillingUsage.period_start == period_start
			)
		).scalar_one_or_none()


def test_worker_bills_the_real_length_once(held_episode):
	from src.tasks.minute_metering import bill_generation_minutes
	user_id, episode_id = held_episode

	# 12m30s of ElevenLabs audio: 13 started minutes x4.
	assert bill_generation_minutes(episode_id, 750.0, "elevenlabs") == 52
	assert _minutes_used(user_id) == 52
	with SyncSessionLocal() as db:
		assert db.get(Episode, uuid.UUID(episode_id)).reserved_minutes is None

	# A retried or redelivered task bills nothing more.
	assert bill_generation_minutes(episode_id, 750.0, "elevenlabs") == 0
	assert _minutes_used(user_id) == 52


def test_worker_adds_to_an_existing_period_row(held_episode):
	from src.tasks.minute_metering import bill_generation_minutes
	user_id, episode_id = held_episode
	period_start, period_end = _current_period_dates()
	with SyncSessionLocal() as db:
		tenant_id = db.get(Episode, uuid.UUID(episode_id)).tenant_id
		db.add(BillingUsage(
			user_id=user_id, tenant_id=tenant_id, period_start=period_start,
			period_end=period_end, minutes_used=5,
		))
		db.commit()

	assert bill_generation_minutes(episode_id, 61.0, "openai") == 2
	assert _minutes_used(user_id) == 7


def test_the_worker_retries_a_failed_usage_write(monkeypatch):
	from src.tasks import podcast_generation as pg
	calls = []

	def flaky(episode_id, duration, provider, run_id):
		calls.append(provider)
		if len(calls) < 3:
			raise RuntimeError("database blip")
		return 4

	monkeypatch.setattr(pg, "bill_generation_minutes", flaky)
	monkeypatch.setattr(pg.time, "sleep", lambda _s: None)

	pg._bill_minutes("episode", 200.0, "openai", "run-1")

	assert calls == ["openai"] * 3


def test_a_usage_write_that_keeps_failing_leaves_the_hold_and_keeps_the_audio(monkeypatch, caplog):
	"""The run still succeeds; the hold left on the episode keeps counting."""
	from src.tasks import podcast_generation as pg

	def broken(*_args):
		raise RuntimeError("database down")

	monkeypatch.setattr(pg, "bill_generation_minutes", broken)
	monkeypatch.setattr(pg.time, "sleep", lambda _s: None)

	pg._bill_minutes("episode", 200.0, "elevenlabs", "run-1")  # does not raise

	assert "hold stays counted" in caplog.text


# ---------------------------------------------------------------------------
# Worker: the hold must still cover the voice when the task runs
# ---------------------------------------------------------------------------


def test_the_worker_refuses_a_voice_slowed_after_the_hold(held_episode):
	"""The hold (14 minutes) was sized at normal speed; half speed needs 27."""
	from src.engine import EngineError
	from src.tasks.podcast_generation import _check_hold_covers_voice
	_, episode_id = held_episode
	with pytest.raises(EngineError, match="start the generation again"):
		_check_hold_covers_voice(episode_id, "openai", {"speed": 0.5}, {})


def test_the_worker_runs_when_the_hold_still_covers_the_voice(held_episode):
	from src.tasks.podcast_generation import _check_hold_covers_voice
	_, episode_id = held_episode
	_check_hold_covers_voice(episode_id, "openai", {"speed": 1.0}, {})
	_check_hold_covers_voice(episode_id, "edge", {"speed": 0.25}, {})  # edge ignores speed


def test_the_worker_does_not_check_a_run_with_no_hold():
	"""Runs queued before minute metering carry no hold."""
	from src.tasks.podcast_generation import _check_hold_covers_voice
	_check_hold_covers_voice(str(uuid.uuid4()), "elevenlabs", {}, {})


# ---------------------------------------------------------------------------
# Refunding a run that failed after it was billed (billing gap, Dec 2026)
# ---------------------------------------------------------------------------


# The generation task that billed; a refund names it.
RUN = "run-1"


def _billed(episode_id):
	with SyncSessionLocal() as db:
		episode = db.get(Episode, uuid.UUID(episode_id))
		return episode.billed_minutes, episode.billed_period_start, episode.billed_run_id


def _refund(episode_id, run_id=RUN):
	from src.tasks.minute_metering import refund_billed_minutes
	with SyncSessionLocal() as db:
		refunded = refund_billed_minutes(db, episode_id, run_id)
		db.commit()
	return refunded


def test_billing_records_what_the_run_billed(held_episode):
	from src.tasks.minute_metering import bill_generation_minutes
	_, episode_id = held_episode

	bill_generation_minutes(episode_id, 61.0, "openai", RUN)

	assert _billed(episode_id) == (2, _current_period_dates()[0], RUN)


def test_a_refund_takes_back_the_runs_minutes_once(held_episode):
	from src.tasks.minute_metering import bill_generation_minutes
	user_id, episode_id = held_episode
	bill_generation_minutes(episode_id, 750.0, "elevenlabs", RUN)
	assert _minutes_used(user_id) == 52

	assert _refund(episode_id) == 52
	assert _minutes_used(user_id) == 0
	assert _billed(episode_id) == (None, None, None)

	# A second failure write for the same run refunds nothing more.
	assert _refund(episode_id) == 0
	assert _minutes_used(user_id) == 0


def test_a_refund_never_takes_usage_below_zero(held_episode):
	from src.tasks.minute_metering import bill_generation_minutes
	user_id, episode_id = held_episode
	bill_generation_minutes(episode_id, 61.0, "openai", RUN)
	period_start, _ = _current_period_dates()
	with SyncSessionLocal() as db:
		db.execute(
			update(BillingUsage)
			.where(BillingUsage.user_id == user_id, BillingUsage.period_start == period_start)
			.values(minutes_used=1)
		)
		db.commit()

	assert _refund(episode_id) == 2
	assert _minutes_used(user_id) == 0


def test_a_run_that_was_never_billed_refunds_nothing(held_episode):
	user_id, episode_id = held_episode
	assert _refund(episode_id) == 0
	assert _minutes_used(user_id) is None


@pytest.mark.parametrize("run_id", ["an-earlier-run", None])
def test_a_refund_for_another_run_takes_nothing(held_episode, run_id):
	"""A late or redelivered callback from an earlier run, or one that names
	no run, must never refund the run that billed."""
	from src.tasks.minute_metering import bill_generation_minutes
	user_id, episode_id = held_episode
	bill_generation_minutes(episode_id, 61.0, "openai", RUN)

	assert _refund(episode_id, run_id) == 0
	assert _minutes_used(user_id) == 2
	assert _billed(episode_id) == (2, _current_period_dates()[0], RUN)


def _billed_episode(held_episode):
	from src.tasks.minute_metering import bill_generation_minutes
	user_id, episode_id = held_episode
	bill_generation_minutes(episode_id, 61.0, "openai", RUN)
	assert _minutes_used(user_id) == 2
	return user_id, episode_id


def _status(episode_id):
	with SyncSessionLocal() as db:
		return db.get(Episode, uuid.UUID(episode_id)).generation_status


def test_a_failed_upload_in_finalize_refunds_the_run(held_episode, tmp_path):
	from src.tasks import podcast_generation as pg
	user_id, episode_id = _billed_episode(held_episode)
	audio = tmp_path / "a.mp3"
	audio.write_bytes(b"ID3")

	with patch.object(pg.settings, "AWS_S3_BUCKET", "bucket"), patch.object(
		pg, "_upload_to_s3_with_retries",
		return_value={"status": "failed", "error": "AccessDenied"},
	), patch.object(pg.finalize_episode_generation_task, "update_state"):
		result = pg.finalize_episode_generation_task.run(
			episode_id=episode_id,
			generation_result={
				"status": "success", "audio_file_path": str(audio),
				"duration_seconds": 61.0, "file_size_bytes": 3, "run_id": RUN,
			},
		)

	assert result["status"] == "failed"
	assert _status(episode_id) == "failed"
	assert _minutes_used(user_id) == 0


def test_a_permanently_failed_upload_that_removes_the_audio_still_refunds(held_episode, tmp_path):
	"""A permanent S3 error (AccessDenied) deletes the local audio before the
	upload reports failure. Nothing was stored, so the run is refunded."""
	from src.tasks import podcast_generation as pg
	user_id, episode_id = _billed_episode(held_episode)
	audio = tmp_path / "a.mp3"
	audio.write_bytes(b"ID3")

	def denied(**kwargs):
		audio.unlink()
		return {"status": "failed", "error": "AccessDenied"}

	with patch.object(pg.settings, "AWS_S3_BUCKET", "bucket"), patch.object(
		pg, "_upload_to_s3_with_retries", side_effect=denied,
	), patch.object(pg.finalize_episode_generation_task, "update_state"):
		result = pg.finalize_episode_generation_task.run(
			episode_id=episode_id,
			generation_result={
				"status": "success", "audio_file_path": str(audio),
				"duration_seconds": 61.0, "file_size_bytes": 3, "run_id": RUN,
			},
		)

	assert result["status"] == "failed"
	assert not audio.exists()
	assert _minutes_used(user_id) == 0


def test_a_failed_finalize_whose_audio_already_left_keeps_the_bill(held_episode, tmp_path):
	"""A successful upload deletes the local file. If a later step of an
	earlier attempt failed, a retry finds the file gone: the audio may be
	stored, so the run keeps its bill."""
	from src.tasks import podcast_generation as pg
	user_id, episode_id = _billed_episode(held_episode)

	with patch.object(pg.settings, "AWS_S3_BUCKET", "bucket"), patch.object(
		pg, "_upload_to_s3_with_retries",
		return_value={"status": "failed", "error": "missing file"},
	), patch.object(pg.finalize_episode_generation_task, "update_state"):
		result = pg.finalize_episode_generation_task.run(
			episode_id=episode_id,
			generation_result={
				"status": "success", "audio_file_path": str(tmp_path / "gone.mp3"),
				"duration_seconds": 61.0, "file_size_bytes": 3, "run_id": RUN,
			},
		)

	assert result["status"] == "failed"
	assert _minutes_used(user_id) == 2


@pytest.mark.parametrize("cause", ["broker_down", "no_user"])
def test_a_run_whose_chain_was_never_queued_fails_and_refunds(held_episode, tmp_path, cause):
	"""Nothing was queued that could deliver the audio, so the episode can
	never finish: it is failed and its minutes go back."""
	from src.tasks import podcast_generation as pg
	user_id, episode_id = _billed_episode(held_episode)
	audio = tmp_path / "a.mp3"
	audio.write_bytes(b"ID3")
	chain = MagicMock()
	chain.apply_async.side_effect = ConnectionError("Redis unavailable")
	resolved = (None, None) if cause == "no_user" else (user_id, None)

	with patch.object(pg, "_persist_generation_metadata", return_value=resolved), patch.object(
		pg, "_timeline_for", return_value=None
	), patch.object(pg, "build_generation_workflow", return_value=chain):
		pg._dispatch_workflow_chain(
			episode_id,
			{"status": "success", "audio_file_path": str(audio), "run_id": RUN},
			enable_composition=False, composition_timeline=None,
			enable_distribution=False, platforms=None,
		)

	assert _status(episode_id) == "failed"
	assert _minutes_used(user_id) == 0
	# With no user nothing was published, so nothing will read the audio and
	# it is removed. A failed publish may still have reached the broker, so
	# the audio stays for the upload it may have queued.
	assert audio.exists() == (cause == "broker_down")


def test_a_retry_after_a_rolled_back_refund_still_refunds(held_episode, tmp_path):
	"""A permanent S3 error removes the audio, then the failure write (and its
	refund) is rolled back. The retry is told nothing was stored, so it
	refunds even though the file is gone."""
	from src.tasks import podcast_generation as pg
	user_id, episode_id = _billed_episode(held_episode)
	audio = tmp_path / "a.mp3"
	audio.write_bytes(b"ID3")
	task = pg.finalize_episode_generation_task
	result_in = {
		"status": "success", "audio_file_path": str(audio),
		"duration_seconds": 61.0, "file_size_bytes": 3, "run_id": RUN,
	}

	def denied(**kwargs):
		audio.unlink(missing_ok=True)
		return {"status": "failed", "error": "AccessDenied"}

	class Retry(Exception):
		pass

	with patch.object(pg.settings, "AWS_S3_BUCKET", "bucket"), patch.object(
		pg, "_upload_to_s3_with_retries", side_effect=denied,
	), patch.object(task, "update_state"), patch.object(
		pg, "_refund_if_never_stored", side_effect=RuntimeError("database down"),
	), patch.object(task, "retry", side_effect=Retry) as retry:
		with pytest.raises(Retry):
			task.run(episode_id=episode_id, generation_result=result_in)

	assert _minutes_used(user_id) == 2
	assert retry.call_args.kwargs["kwargs"]["audio_unstored"] is True

	with patch.object(pg.settings, "AWS_S3_BUCKET", "bucket"), patch.object(
		pg, "_upload_to_s3_with_retries", side_effect=denied,
	), patch.object(task, "update_state"):
		result = task.run(episode_id=episode_id, generation_result=result_in, audio_unstored=True)

	assert result["status"] == "failed"
	assert _minutes_used(user_id) == 0


def test_a_retry_after_a_stored_upload_keeps_the_bill(held_episode, tmp_path):
	"""The upload stored the audio but the commit failed: the retry is told
	the audio may be stored, and keeps the bill when its own upload fails."""
	from src.tasks import podcast_generation as pg
	user_id, episode_id = _billed_episode(held_episode)
	audio = tmp_path / "a.mp3"
	audio.write_bytes(b"ID3")
	task = pg.finalize_episode_generation_task

	def stored(**kwargs):
		audio.unlink()
		return {"status": "success", "s3_url": "https://s3/x", "s3_key": "podcasts/x"}

	class Retry(Exception):
		pass

	with patch.object(pg.settings, "AWS_S3_BUCKET", "bucket"), patch.object(
		pg, "_upload_to_s3_with_retries", side_effect=stored,
	), patch.object(task, "update_state"), patch.object(
		pg, "refresh_project_rss_feed", side_effect=AssertionError("not reached"),
	), patch("sqlalchemy.orm.Session.commit", side_effect=[None, RuntimeError("database down")]), patch.object(
		task, "retry", side_effect=Retry,
	) as retry:
		with pytest.raises(Retry):
			task.run(
				episode_id=episode_id,
				generation_result={
					"status": "success", "audio_file_path": str(audio),
					"duration_seconds": 61.0, "file_size_bytes": 3, "run_id": RUN,
				},
			)

	assert retry.call_args.kwargs["kwargs"]["audio_unstored"] is False
	assert _minutes_used(user_id) == 2


def test_a_last_attempt_that_stored_the_audio_keeps_the_bill(held_episode, tmp_path):
	"""The final allowed attempt uploads the audio, then its completion
	commit fails: the audio is stored, so the run keeps its bill."""
	from src.tasks import podcast_generation as pg
	user_id, episode_id = _billed_episode(held_episode)
	audio = tmp_path / "a.mp3"
	audio.write_bytes(b"ID3")
	task = pg.finalize_episode_generation_task

	def stored(**kwargs):
		audio.unlink()
		return {"status": "success", "s3_url": "https://s3/x", "s3_key": "podcasts/x"}

	commits = iter([None, RuntimeError("database down")])

	def commit(self):
		outcome = next(commits, None)
		if outcome is not None:
			raise outcome
		return real_commit(self)

	from sqlalchemy.orm import Session
	real_commit = Session.commit
	task.push_request(retries=task.max_retries)
	try:
		with patch.object(pg.settings, "AWS_S3_BUCKET", "bucket"), patch.object(
			pg, "_upload_to_s3_with_retries", side_effect=stored,
		), patch.object(task, "update_state"), patch.object(Session, "commit", commit):
			with pytest.raises(RuntimeError):
				task.run(
					episode_id=episode_id,
					generation_result={
						"status": "success", "audio_file_path": str(audio),
						"duration_seconds": 61.0, "file_size_bytes": 3, "run_id": RUN,
					},
				)
	finally:
		task.pop_request()

	assert _status(episode_id) == "failed"
	assert _minutes_used(user_id) == 2


def test_a_successful_upload_keeps_the_bill(held_episode, tmp_path):
	from src.tasks import podcast_generation as pg
	user_id, episode_id = _billed_episode(held_episode)
	audio = tmp_path / "a.mp3"
	audio.write_bytes(b"ID3")

	with patch.object(pg.settings, "AWS_S3_BUCKET", "bucket"), patch.object(
		pg, "_upload_to_s3_with_retries",
		return_value={"status": "success", "s3_url": "https://s3/x", "s3_key": "podcasts/x"},
	), patch.object(pg.finalize_episode_generation_task, "update_state"), patch.object(
		pg, "refresh_project_rss_feed"
	):
		result = pg.finalize_episode_generation_task.run(
			episode_id=episode_id,
			generation_result={
				"status": "success", "audio_file_path": str(audio),
				"duration_seconds": 61.0, "file_size_bytes": 3, "run_id": RUN,
			},
		)

	assert result["status"] == "success"
	assert _minutes_used(user_id) == 2


@pytest.mark.parametrize("task_name", ["upload_to_s3", "merge_audio_snippets"])
def test_a_workflow_stage_failing_before_the_audio_is_stored_refunds_the_run(held_episode, task_name):
	from src.tasks.callbacks import on_workflow_failure
	user_id, episode_id = _billed_episode(held_episode)

	on_workflow_failure.run(
		"task-id", exc=RuntimeError("boom"), episode_id=episode_id, task_name=task_name,
		run_id=RUN,
	)

	assert _status(episode_id) == "failed"
	assert _minutes_used(user_id) == 0


@pytest.mark.parametrize("completed", [False, True])
def test_a_redelivered_upload_that_finds_its_audio_gone_keeps_the_bill(held_episode, completed):
	"""An upload stored the audio and removed the file, then its worker died
	unacked. The redelivery fails on the missing file: that run keeps its
	bill, and an episode the first delivery completed stays complete."""
	from src.tasks.callbacks import on_workflow_failure
	user_id, episode_id = _billed_episode(held_episode)
	if completed:
		with SyncSessionLocal() as db:
			db.get(Episode, uuid.UUID(episode_id)).generation_status = "complete"
			db.commit()

	on_workflow_failure.run(
		"task-id", exc=FileNotFoundError("/tmp/podcastfy-run-x/a.mp3"),
		episode_id=episode_id, task_name="upload_to_s3", run_id=RUN,
	)

	assert _minutes_used(user_id) == 2
	assert _status(episode_id) == ("complete" if completed else "failed")


def test_a_redelivered_failure_from_an_earlier_run_keeps_the_new_runs_bill(held_episode):
	"""An upload-failure callback redelivered after the customer regenerated
	names the earlier run, so the new run's minutes stay billed."""
	from src.tasks.callbacks import on_workflow_failure
	user_id, episode_id = _billed_episode(held_episode)

	on_workflow_failure.run(
		"task-id", exc=RuntimeError("boom"), episode_id=episode_id,
		task_name="upload_to_s3", run_id="an-earlier-run",
	)

	assert _minutes_used(user_id) == 2


@pytest.mark.parametrize("task_name", ["distribute_to_platform:spotify", "generate_podcast"])
def test_other_workflow_failures_keep_the_bill(held_episode, task_name):
	"""Distribution runs after the upload, so the audio exists. The generation
	task refunds in its own failure path, which knows whether it had already
	handed the audio on (a finalization that then completes keeps the bill)."""
	from src.tasks.callbacks import on_workflow_failure
	user_id, episode_id = _billed_episode(held_episode)

	on_workflow_failure.run(
		"task-id", exc=RuntimeError("boom"), episode_id=episode_id, task_name=task_name,
		run_id=RUN,
	)

	assert _status(episode_id) == "failed"
	assert _minutes_used(user_id) == 2


def test_a_workflow_that_ends_without_a_recorded_upload_keeps_the_bill(held_episode):
	"""The chain only completes after its upload stage succeeded, so the audio
	is stored; only recording it failed. No credit for stored audio."""
	from src.tasks.callbacks import on_workflow_complete
	user_id, episode_id = _billed_episode(held_episode)

	on_workflow_complete.run({"status": "success"}, episode_id=episode_id)

	assert _status(episode_id) == "failed"
	assert _minutes_used(user_id) == 2


def test_workflow_completion_records_an_upload_its_callback_has_not_yet(held_episode):
	"""When the upload ends the chain, this callback can run before
	on_upload_complete; the upload's own result is the object."""
	from src.tasks.callbacks import on_workflow_complete
	user_id, episode_id = _billed_episode(held_episode)

	with patch("src.tasks.callbacks.refresh_project_rss_feed"):
		on_workflow_complete.run(
			{"status": "success", "s3_url": "https://s3/x", "s3_key": "podcasts/x"},
			episode_id=episode_id,
		)

	with SyncSessionLocal() as db:
		episode = db.get(Episode, uuid.UUID(episode_id))
		assert (episode.generation_status, episode.s3_url, episode.s3_key) == (
			"complete", "https://s3/x", "podcasts/x"
		)
	assert _minutes_used(user_id) == 2


@pytest.mark.asyncio
async def test_starting_a_new_run_settles_what_the_last_one_billed(client, test_db):
	"""A new run's failure must refund only its own minutes, never the last
	(finished) run's."""
	headers, _, _ = await register(client)
	episode_id = await _episode(client, headers, await _project(client, headers))
	await test_db.execute(
		update(Episode)
		.where(Episode.id == uuid.UUID(episode_id))
		.values(
			generation_status="complete", billed_minutes=9,
			billed_period_start=date.today(), billed_run_id="an-earlier-run",
		)
		.execution_options(synchronize_session=False)
	)
	await test_db.flush()

	resp, _ = await _generate(client, headers, episode_id)

	assert resp.status_code == 202, resp.text
	row = (await test_db.execute(
		select(Episode.billed_minutes, Episode.billed_period_start, Episode.billed_run_id)
		.where(Episode.id == uuid.UUID(episode_id))
		.execution_options(populate_existing=True)
	)).one()
	assert tuple(row) == (None, None, None)


@pytest.mark.parametrize("handed_off, refunded", [(False, True), (True, False)])
def test_a_generation_that_runs_out_of_retries_refunds_only_before_hand_off(
	held_episode, handed_off, refunded
):
	from src.tasks import podcast_generation as pg
	user_id, episode_id = _billed_episode(held_episode)
	task = MagicMock()
	task.request.retries = task.max_retries = 3

	with pytest.raises(RuntimeError):
		pg._retry_or_fail(
			task, RuntimeError("boom"), episode_id, RUN, None, False, handed_off
		)

	assert _status(episode_id) == "failed"
	assert _minutes_used(user_id) == (0 if refunded else 2)


@pytest.mark.parametrize("handed_off, refunded", [(False, True), (True, False)])
def test_a_generation_soft_timeout_refunds_only_before_hand_off(held_episode, handed_off, refunded):
	from src.tasks import podcast_generation as pg
	user_id, episode_id = _billed_episode(held_episode)

	pg._fail_on_soft_timeout(MagicMock(), episode_id, RUN, None, False, handed_off)

	assert _status(episode_id) == "failed"
	assert _minutes_used(user_id) == (0 if refunded else 2)
