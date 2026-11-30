"""Unit tests for the in-repo TTS layer (issue #542).

Provider SDKs are faked at the boundary with ``create_autospec`` against the
*real installed* method, the repo's drift guard: a call with a kwarg the vendor
does not accept fails here instead of in production.

pydub is patched rather than exercised. CI has no ffmpeg — `pytest.ini` already
carries the matching pydub warning filter — so real decoding would make these
tests pass locally and fail in CI, or vice versa.

No test here makes a network call. The opt-in live tests are in
`test_engine_tts_live.py`: this module's autouse fixtures fake the keys and
pydub, so nothing here can reach a provider (#617).
"""
from pathlib import Path
from unittest.mock import MagicMock, create_autospec, patch

import pytest

from src.config import settings
from src.engine.models import Script
from src.engine.tts import PROVIDERS, TTSError, VoiceConfig, get_backend, synthesise
from src.engine.tts.base import TTSProviderError, turns_for_synthesis
from src.engine.tts.base import batch_turns, utf8_size

SCRIPT = Script(
    title="What Retrieval-Augmented Generation Actually Fixes",
    summary="Two hosts discuss grounding a model in fetched documents.",
    turns=[
        {"speaker": "host", "text": "Welcome to The Signal Room."},
        {"speaker": "guest", "text": "Glad to be here. Let's get into it."},
        {"speaker": "host", "text": "So what does retrieval actually buy you?"},
        {"speaker": "guest", "text": "Inspectable failures, mostly."},
    ],
)

OPENAI_CONFIG = {"model": "gpt-4o-mini-tts", "voice_1": "alloy", "voice_2": "echo"}
ELEVEN_CONFIG = {"model": "eleven_v3", "voice_1_id": "voiceA", "voice_2_id": "voiceB"}
GEMINI_CONFIG = {"model": "gemini-2.5-flash-tts", "language_code": "en-US",
                 "voice_1": "Kore", "voice_2": "Charon"}
EDGE_CONFIG = {"voice_1": "en-US-AriaNeural", "voice_2": "en-US-GuyNeural"}

MP3 = b"ID3fake-mp3-bytes"


@pytest.fixture
def workdir(tmp_path) -> Path:
    return tmp_path / "run"


@pytest.fixture(autouse=True)
def _no_retry_sleep():
    """The engine retries fast provider failures in place with a 2s/8s backoff
    (#620); no test here should actually wait for it."""
    with patch("src.engine.tts.base.time.sleep") as sleep:
        yield sleep


@pytest.fixture(autouse=True)
def _fake_pydub():
    """Patch pydub so no test needs ffmpeg, and record what was exported."""
    segment = MagicMock()
    segment.__iadd__ = lambda self, other: self
    segment.__add__ = lambda self, other: self

    with patch("pydub.AudioSegment") as audio_segment:
        audio_segment.empty.return_value = segment
        audio_segment.from_file.return_value = segment

        def _export(path, **kwargs):
            Path(path).write_bytes(b"final-mp3")
            return MagicMock()

        segment.export.side_effect = _export
        yield audio_segment


@pytest.fixture(autouse=True)
def _keys():
    # GOOGLE_CLOUD_CREDENTIALS too: a dev .env copied from .env.example holds a
    # placeholder path, and _client() would try to read it before any fake.
    with patch.object(settings, "OPENAI_API_KEY", "test-openai"), patch.object(
        settings, "ELEVENLABS_API_KEY", "test-eleven"
    ), patch.object(settings, "GOOGLE_CLOUD_CREDENTIALS", None):
        yield


# --------------------------------------------------------------------------
# VoiceConfig — maps the stored tts_configurations.config JSONB
# --------------------------------------------------------------------------

def test_voice_config_accepts_the_plain_name_spelling():
    voices = VoiceConfig.from_tts_config({**OPENAI_CONFIG, "speed": 1.1})

    assert voices.host_voice == "alloy"
    assert voices.guest_voice == "echo"
    assert voices.model == "gpt-4o-mini-tts"
    assert voices.options == {"speed": 1.1}


def test_voice_config_accepts_the_voice_id_spelling():
    """ElevenLabs stores opaque ids under different keys than OpenAI's names."""
    voices = VoiceConfig.from_tts_config({**ELEVEN_CONFIG, "stability": 0.5})

    assert voices.host_voice == "voiceA"
    assert voices.guest_voice == "voiceB"
    assert voices.options == {"stability": 0.5}


def test_voice_config_maps_speakers_to_the_right_voice():
    voices = VoiceConfig.from_tts_config(OPENAI_CONFIG)

    assert voices.voice_for("host") == "alloy"
    assert voices.voice_for("guest") == "echo"


@pytest.mark.parametrize(
    "config",
    [None, {}, {"model": "x"}, {"voice_1": "alloy"}, {"voice_1_id": "a"}],
    ids=["none", "empty", "model-only", "one-name", "one-id"],
)
def test_voice_config_rejects_a_config_missing_a_speaker(config):
    """A half-configured episode must fail as configuration, not as a
    Pydantic error the Celery task cannot classify."""
    with pytest.raises(TTSError, match="missing a voice"):
        VoiceConfig.from_tts_config(config, "openai")


def test_empty_turns_are_never_sent_to_a_provider():
    """Every provider bills per request; an empty one buys silence."""
    script = Script(
        title="t",
        summary="s",
        turns=[
            {"speaker": "host", "text": "Real content."},
            {"speaker": "guest", "text": "   "},
            {"speaker": "host", "text": ""},
        ],
    )

    assert [t[2] for t in turns_for_synthesis(script)] == ["Real content."]


# --------------------------------------------------------------------------
# Factory
# --------------------------------------------------------------------------

def test_every_stored_provider_value_resolves_to_a_backend():
    """These five strings are what the schema constrains the column to; a
    provider that does not resolve is an episode that cannot generate."""
    for provider in PROVIDERS:
        assert hasattr(get_backend(provider), "synthesise")


def test_gemini_multi_keeps_its_underscore():
    """podcastfy registered it as 'geminimulti', which is the only reason the
    rename shim in routers/generation.py exists. Nothing here needs it."""
    from src.engine.tts.gemini import GeminiMultiTTS

    assert isinstance(get_backend("gemini_multi"), GeminiMultiTTS)


def test_unknown_provider_raises():
    with pytest.raises(TTSError, match="Unsupported TTS provider"):
        get_backend("festival")


# --------------------------------------------------------------------------
# OpenAI backend
# --------------------------------------------------------------------------

def _real_openai_speech_create():
    import openai

    return openai.OpenAI(api_key="test").audio.speech.create


def fake_openai_client(count: int = 8):
    client = MagicMock()
    client.audio.speech.create = create_autospec(
        _real_openai_speech_create(),
        side_effect=[MagicMock(content=MP3) for _ in range(count)],
    )
    return client


def test_openai_synthesises_every_turn_and_returns_one_file(workdir):
    client = fake_openai_client()

    with patch("src.engine.tts.openai.openai.OpenAI", return_value=client):
        output = synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    assert client.audio.speech.create.call_count == len(SCRIPT.turns)
    assert output.parent == workdir
    assert output.is_file()


def test_openai_never_sets_the_module_global_api_key(workdir):
    """podcastfy did `openai.api_key = api_key` (tts/providers/openai.py:22),
    which is process-wide state that clobbers any other key in the worker and
    forecloses bring-your-own-key."""
    import openai as openai_sdk

    before = openai_sdk.api_key

    with patch("src.engine.tts.openai.openai.OpenAI", return_value=fake_openai_client()):
        synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    assert openai_sdk.api_key is before


def test_openai_uses_the_configured_voice_per_speaker(workdir):
    client = fake_openai_client()

    with patch("src.engine.tts.openai.openai.OpenAI", return_value=client):
        synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    # Turns render on a thread pool, so the calls can land in any order; match
    # each call to its turn by text rather than by position.
    voice_by_text = {
        c.kwargs["input"]: c.kwargs["voice"]
        for c in client.audio.speech.create.call_args_list
    }
    assert voice_by_text == {
        turn.text: {"host": "alloy", "guest": "echo"}[turn.speaker]
        for turn in SCRIPT.turns
    }


def test_openai_missing_key_raises_before_any_call(workdir):
    client = fake_openai_client()

    with patch.object(settings, "OPENAI_API_KEY", None), patch(
        "src.engine.tts.openai.openai.OpenAI", return_value=client
    ):
        with pytest.raises(TTSError, match="OPENAI_API_KEY"):
            synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    assert client.audio.speech.create.call_count == 0


def test_openai_api_error_becomes_a_provider_error(workdir):
    import openai as openai_sdk

    client = MagicMock()
    client.audio.speech.create = create_autospec(
        _real_openai_speech_create(),
        side_effect=openai_sdk.APIConnectionError(request=MagicMock()),
    )

    with patch("src.engine.tts.openai.openai.OpenAI", return_value=client):
        with pytest.raises(TTSProviderError, match="OpenAI TTS call failed"):
            synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)


def test_turn_order_survives_concurrent_synthesis(workdir, _fake_pydub):
    """Concurrency is the whole point of the rewrite, and turn order is the one
    thing it must not disturb — a raced episode is unlistenable."""
    client = MagicMock()
    per_turn = [b"A", b"B", b"C", b"D"]
    client.audio.speech.create = create_autospec(
        _real_openai_speech_create(),
        side_effect=[MagicMock(content=blob) for blob in per_turn],
    )

    with patch.object(settings, "ENGINE_TTS_MAX_CONCURRENCY", 4), patch(
        "src.engine.tts.openai.openai.OpenAI", return_value=client
    ):
        synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    decoded = [c.args[0].read() for c in _fake_pydub.from_file.call_args_list]
    assert decoded == per_turn


def test_concurrency_is_bounded_by_the_setting(workdir):
    client = fake_openai_client()

    with patch.object(settings, "ENGINE_TTS_MAX_CONCURRENCY", 2), patch(
        "src.engine.tts.openai.ThreadPoolExecutor"
    ) as pool, patch("src.engine.tts.openai.openai.OpenAI", return_value=client):
        pool.return_value.__enter__.return_value.map.return_value = [MP3] * 4
        synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    assert pool.call_args.kwargs["max_workers"] == 2


# --------------------------------------------------------------------------
# ElevenLabs backend — Text-to-Dialogue
# --------------------------------------------------------------------------

def _real_dialogue_convert():
    from elevenlabs.client import ElevenLabs

    return ElevenLabs(api_key="test").text_to_dialogue.convert


def fake_eleven_client(batches: int = 1):
    client = MagicMock()
    client.text_to_dialogue.convert = create_autospec(
        _real_dialogue_convert(), side_effect=[iter([MP3]) for _ in range(batches)]
    )
    return client


def test_elevenlabs_sends_the_whole_conversation_in_one_dialogue_request(workdir):
    """The capability podcastfy could not reach: turns rendered together, so the
    model can time reactions, rather than one isolated call per turn."""
    client = fake_eleven_client()

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        synthesise("elevenlabs", SCRIPT, ELEVEN_CONFIG, workdir)

    assert client.text_to_dialogue.convert.call_count == 1
    kwargs = client.text_to_dialogue.convert.call_args.kwargs
    assert len(kwargs["inputs"]) == len(SCRIPT.turns)
    assert kwargs["model_id"] == "eleven_v3"


def test_elevenlabs_pairs_each_turn_with_its_speaker_voice(workdir):
    client = fake_eleven_client()

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        synthesise("elevenlabs", SCRIPT, ELEVEN_CONFIG, workdir)

    inputs = client.text_to_dialogue.convert.call_args.kwargs["inputs"]
    assert [i.voice_id for i in inputs] == ["voiceA", "voiceB", "voiceA", "voiceB"]
    assert inputs[0].text == "Welcome to The Signal Room."


def test_elevenlabs_missing_key_raises(workdir):
    with patch.object(settings, "ELEVENLABS_API_KEY", None):
        with pytest.raises(TTSError, match="ELEVENLABS_API_KEY"):
            synthesise("elevenlabs", SCRIPT, ELEVEN_CONFIG, workdir)


def test_elevenlabs_error_becomes_a_provider_error(workdir):
    client = MagicMock()
    client.text_to_dialogue.convert = create_autospec(
        _real_dialogue_convert(), side_effect=RuntimeError("429 too many requests")
    )

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        with pytest.raises(TTSProviderError, match="Text-to-Dialogue call failed"):
            synthesise("elevenlabs", SCRIPT, ELEVEN_CONFIG, workdir)


# --- the character cap ---

def _turns(*lengths):
    return [(i, "host" if i % 2 == 0 else "guest", "x" * n)
            for i, n in enumerate(lengths)]


def test_batching_keeps_each_request_under_the_character_cap():
    """The cap is the total across every input in one request. Exceeding it
    returns a validation error, or truncates a streaming response part-way."""
    batches = batch_turns(_turns(800, 800, 800, 800), 2000)

    assert len(batches) == 2
    for batch in batches:
        assert sum(len(t[2]) for t in batch) <= 2000


def test_batching_keeps_turns_together_while_they_fit():
    """Bigger batches sound better — the model only times reactions across turns
    it sees together — so the cap is the only reason to ever split."""
    batches = batch_turns(_turns(100, 100, 100), 2000)

    assert len(batches) == 1


def test_batching_preserves_turn_order_across_batches():
    batches = batch_turns(_turns(1500, 1500, 1500), 2000)
    flattened = [t[0] for batch in batches for t in batch]

    assert flattened == [0, 1, 2]


def test_a_single_turn_over_the_cap_is_sent_alone_not_split():
    """Splitting mid-sentence would sound worse than a clear provider error."""
    batches = batch_turns(_turns(5000), 2000)

    assert len(batches) == 1 and len(batches[0]) == 1


def test_elevenlabs_splits_a_long_script_into_several_requests(workdir):
    long_script = Script(
        title="t",
        summary="s",
        turns=[{"speaker": "host" if i % 2 == 0 else "guest", "text": "y" * 700}
               for i in range(6)],
    )
    client = fake_eleven_client(batches=3)

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        synthesise("elevenlabs", long_script, ELEVEN_CONFIG, workdir)

    assert client.text_to_dialogue.convert.call_count == 3


def test_audio_tags_reach_the_provider_untouched(workdir):
    """[laughs]-style tags are an Eleven v3 feature; stripping or escaping them
    would silently drop the expressiveness they exist for."""
    tagged = Script(
        title="t", summary="s",
        turns=[
            {"speaker": "host", "text": "[laughs] That's the whole trick."},
            {"speaker": "guest", "text": "[curious] Is it really?"},
        ],
    )
    client = fake_eleven_client()

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        synthesise("elevenlabs", tagged, ELEVEN_CONFIG, workdir)

    inputs = client.text_to_dialogue.convert.call_args.kwargs["inputs"]
    assert inputs[0].text.startswith("[laughs]")
    assert inputs[1].text.startswith("[curious]")


# --------------------------------------------------------------------------
# Google backends
# --------------------------------------------------------------------------

def _serialized_markup_bytes(call) -> int:
    """The markup's real serialized size — what Google's limit applies to.

    Summing `len(turn.text)` measures the wrong thing: each turn also carries a
    speaker alias and its protobuf framing. Asserting on the text alone is the
    same mistake the production code made, so the test would have passed while
    the request went over the cap.
    """
    markup = call.kwargs["input"].multi_speaker_markup
    return type(markup).pb(markup).ByteSize()


def fake_google_client(count: int = 8):
    client = MagicMock()
    client.synthesize_speech.side_effect = [
        MagicMock(audio_content=MP3) for _ in range(count)
    ]
    return client


def test_gemini_multi_sends_one_request_with_speaker_aliases(workdir):
    """Gemini-TTS declares speakers up front as aliases and has the markup
    reference them — podcastfy tagged turns with bare voice letters R and S on
    a Studio model it hard-enforced and that is now restricted."""
    client = fake_google_client()

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini_multi", SCRIPT, GEMINI_CONFIG, workdir)

    # One request because this script is small. A long one must split -- see
    # test_gemini_multi_splits_a_script_past_the_markup_byte_limit.
    assert client.synthesize_speech.call_count == 1
    kwargs = client.synthesize_speech.call_args.kwargs
    voice = kwargs["voice"]
    assert voice.model_name == "gemini-2.5-flash-tts"
    aliases = [c.speaker_alias for c in voice.multi_speaker_voice_config.speaker_voice_configs]
    ids = [c.speaker_id for c in voice.multi_speaker_voice_config.speaker_voice_configs]
    assert aliases == ["Host", "Guest"]
    assert ids == ["Kore", "Charon"]
    # Every turn is carried in the markup, in order.
    assert [t.text for t in kwargs["input"].multi_speaker_markup.turns] == [
        turn.text for turn in SCRIPT.turns
    ]


def test_gemini_multi_markup_speakers_match_the_declared_aliases(workdir):
    """A turn tagged with an alias that was never declared renders silently in
    the wrong voice."""
    client = fake_google_client()

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini_multi", SCRIPT, GEMINI_CONFIG, workdir)

    kwargs = client.synthesize_speech.call_args.kwargs
    declared = {
        c.speaker_alias
        for c in kwargs["voice"].multi_speaker_voice_config.speaker_voice_configs
    }
    used = {t.speaker for t in kwargs["input"].multi_speaker_markup.turns}
    assert used <= declared
    assert used == {"Host", "Guest"}


def test_gemini_single_speaker_synthesises_per_turn(workdir):
    client = fake_google_client()

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini", SCRIPT, GEMINI_CONFIG, workdir)

    assert client.synthesize_speech.call_count == len(SCRIPT.turns)
    # Turns render on a thread pool, so the calls can land in any order; match
    # each call to its turn by text rather than by position.
    voice_by_text = {
        c.kwargs["input"].text: c.kwargs["voice"].name
        for c in client.synthesize_speech.call_args_list
    }
    assert voice_by_text == {
        turn.text: {"host": "Kore", "guest": "Charon"}[turn.speaker]
        for turn in SCRIPT.turns
    }


def test_google_api_error_becomes_a_provider_error(workdir):
    from google.api_core import exceptions as google_exceptions

    client = MagicMock()
    client.synthesize_speech.side_effect = google_exceptions.ServiceUnavailable("down")

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        with pytest.raises(TTSProviderError, match="Gemini"):
            synthesise("gemini_multi", SCRIPT, GEMINI_CONFIG, workdir)


# --------------------------------------------------------------------------
# Edge backend
# --------------------------------------------------------------------------

def test_edge_writes_every_intermediate_inside_the_workdir(workdir):
    """podcastfy's multi-speaker merge wrote temp_chunk_{i}.mp3 into the process
    working directory, which collides under the prefork pool."""
    seen = []

    async def fake_save(text, voice, destination, options):
        seen.append(Path(destination))
        Path(destination).write_bytes(MP3)

    with patch("src.engine.tts.edge._save", side_effect=fake_save):
        output = synthesise("edge", SCRIPT, EDGE_CONFIG, workdir)

    assert seen, "no audio was written"
    for path in seen:
        assert workdir in path.parents
    assert output.parent == workdir


def test_edge_names_intermediates_by_turn_so_they_cannot_collide(workdir):
    seen = []

    async def fake_save(text, voice, destination, options):
        seen.append(Path(destination).name)
        Path(destination).write_bytes(MP3)

    with patch("src.engine.tts.edge._save", side_effect=fake_save):
        synthesise("edge", SCRIPT, EDGE_CONFIG, workdir)

    assert len(set(seen)) == len(seen) == len(SCRIPT.turns)


def test_edge_does_not_patch_the_global_event_loop_policy():
    """podcastfy called nest_asyncio.apply() inside the provider, a process-wide
    side effect imposed by whichever provider happened to be selected.

    Checked over the parsed AST rather than the raw text: this module's
    docstring names both `nest_asyncio` and `get_event_loop` to explain what it
    avoids, and a substring scan would flag that prose as the offence.
    """
    import ast

    tree = ast.parse(Path("src/engine/tts/edge.py").read_text())

    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in getattr(node, "names", [])
        if isinstance(node, ast.Import) or node.module
    }
    assert "nest_asyncio" not in imported, imported

    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "get_event_loop" not in called, called
    assert "run" in called, "edge backend should drive its coroutine with asyncio.run"


def test_edge_failure_becomes_a_provider_error(workdir):
    async def boom(text, voice, destination, options):
        raise OSError("websocket closed")

    with patch("src.engine.tts.edge._save", side_effect=boom):
        with pytest.raises(TTSProviderError, match="Edge TTS call failed"):
            synthesise("edge", SCRIPT, EDGE_CONFIG, workdir)


# --------------------------------------------------------------------------
# Retry ownership (#620): the engine retries fast failures, never the SDK
# --------------------------------------------------------------------------

def _http_response(code):
    import httpx

    return httpx.Response(code, request=httpx.Request("POST", "https://api.test"))


def test_with_retries_retries_a_fast_failure_then_gives_up(_no_retry_sleep):
    from src.engine.tts.base import with_retries

    call = MagicMock(side_effect=TTSProviderError("429", retryable=True))

    with pytest.raises(TTSProviderError):
        with_retries(call)

    assert call.call_count == 3
    first, second = (c.args[0] for c in _no_retry_sleep.call_args_list)
    # Jittered around 2s and 8s, so concurrent turns do not wake together.
    assert 1 <= first <= 3 and 4 <= second <= 12


def test_with_retries_never_retries_a_non_retryable_failure(_no_retry_sleep):
    from src.engine.tts.base import with_retries

    call = MagicMock(side_effect=TTSProviderError("timed out"))

    with pytest.raises(TTSProviderError):
        with_retries(call)

    assert call.call_count == 1
    _no_retry_sleep.assert_not_called()


def test_openai_tts_turns_off_the_sdk_retries(workdir):
    with patch("src.engine.tts.openai.openai.OpenAI", return_value=fake_openai_client()) as ctor:
        synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    assert ctor.call_args.kwargs["max_retries"] == 0


def test_openai_tts_retries_only_the_turn_that_was_rate_limited(workdir):
    """The other turns are paid for already; only the failed request repeats."""
    import openai as openai_sdk

    client = MagicMock()
    client.audio.speech.create = create_autospec(
        _real_openai_speech_create(),
        side_effect=[
            openai_sdk.RateLimitError("slow down", response=_http_response(429), body=None),
            *[MagicMock(content=MP3) for _ in SCRIPT.turns],
        ],
    )

    with patch.object(settings, "ENGINE_TTS_MAX_CONCURRENCY", 1), patch(
        "src.engine.tts.openai.openai.OpenAI", return_value=client
    ):
        synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    assert client.audio.speech.create.call_count == len(SCRIPT.turns) + 1


def test_openai_tts_does_not_retry_a_timeout_in_place(workdir):
    """A timeout has already cost the whole client timeout; retrying it in place
    is what made one slow turn cost ~6 minutes (#620)."""
    import openai as openai_sdk

    client = MagicMock()
    client.audio.speech.create = create_autospec(
        _real_openai_speech_create(),
        side_effect=openai_sdk.APITimeoutError(request=MagicMock()),
    )

    with patch.object(settings, "ENGINE_TTS_MAX_CONCURRENCY", 1), patch(
        "src.engine.tts.openai.openai.OpenAI", return_value=client
    ):
        with pytest.raises(TTSProviderError):
            synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    assert client.audio.speech.create.call_count == 1


def test_elevenlabs_turns_off_the_sdk_retries_and_retries_a_5xx_once(workdir):
    from elevenlabs.core.api_error import ApiError

    client = MagicMock()
    client.text_to_dialogue.convert = create_autospec(
        _real_dialogue_convert(),
        side_effect=[ApiError(status_code=503, body="busy"), iter([MP3])],
    )

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        synthesise("elevenlabs", SCRIPT, ELEVEN_CONFIG, workdir)

    assert client.text_to_dialogue.convert.call_count == 2
    for call in client.text_to_dialogue.convert.call_args_list:
        assert call.kwargs["request_options"] == {"max_retries": 0}


@pytest.mark.parametrize(
    "failure",
    ["timeout", "bad request"],
)
def test_elevenlabs_does_not_retry_a_timeout_or_a_rejection(workdir, failure):
    import httpx
    from elevenlabs.core.api_error import ApiError

    error = (
        httpx.ReadTimeout("read timed out")
        if failure == "timeout"
        else ApiError(status_code=400, body="bad voice")
    )
    client = MagicMock()
    client.text_to_dialogue.convert = create_autospec(_real_dialogue_convert(), side_effect=error)

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        with pytest.raises(TTSProviderError):
            synthesise("elevenlabs", SCRIPT, ELEVEN_CONFIG, workdir)

    assert client.text_to_dialogue.convert.call_count == 1


def test_google_retries_an_unavailable_service_but_not_a_deadline(workdir):
    from google.api_core import exceptions as google_exceptions

    flaky = fake_google_client()
    flaky.synthesize_speech.side_effect = [
        google_exceptions.ServiceUnavailable("down"),
        MagicMock(audio_content=MP3),
    ]
    slow = fake_google_client()
    slow.synthesize_speech.side_effect = google_exceptions.DeadlineExceeded("slow")

    for client in (flaky, slow):
        with patch("src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client):
            try:
                synthesise("gemini_multi", SCRIPT, GEMINI_CONFIG, workdir)
            except TTSProviderError:
                pass

    assert flaky.synthesize_speech.call_count == 2
    assert slow.synthesize_speech.call_count == 1


def test_edge_failures_are_not_retried_in_place(workdir):
    """Edge is free: a task retry costs nothing, so the engine does not wait."""
    calls = []

    async def boom(text, voice, destination, options):
        calls.append(text)
        raise OSError("websocket closed")

    with patch.object(settings, "ENGINE_TTS_MAX_CONCURRENCY", 1), patch(
        "src.engine.tts.edge._save", side_effect=boom
    ):
        with pytest.raises(TTSProviderError):
            synthesise("edge", SCRIPT, EDGE_CONFIG, workdir)

    assert len(calls) == 1


# --------------------------------------------------------------------------
# Audio assembly
# --------------------------------------------------------------------------

def test_audio_is_exported_at_the_repo_bitrate(workdir, _fake_pydub):
    """192k matches audio_composition.py. podcastfy was inconsistent: 320k on
    its multi-speaker path, pydub's default on the per-turn one."""
    with patch("src.engine.tts.openai.openai.OpenAI", return_value=fake_openai_client()):
        synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    export = _fake_pydub.empty.return_value.export
    assert export.call_args.kwargs["bitrate"] == "192k"
    assert export.call_args.kwargs["format"] == "mp3"


def test_a_backend_producing_no_audio_raises(workdir):
    from src.engine.tts.audio import concat_to_mp3

    with pytest.raises(TTSError, match="No audio"):
        concat_to_mp3([b"", None], workdir, "episode.mp3")


def test_workdir_is_created_if_it_does_not_exist(workdir):
    assert not workdir.exists()

    with patch("src.engine.tts.openai.openai.OpenAI", return_value=fake_openai_client()):
        output = synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    assert workdir.is_dir() and output.is_file()


# --------------------------------------------------------------------------
# The ElevenLabs window
# --------------------------------------------------------------------------

def test_the_installed_elevenlabs_sdk_has_text_to_dialogue():
    """The ElevenLabs backend is built on Text-to-Dialogue, which exists only in
    elevenlabs>=2.x. A resolver picking a 1.x release would break it at call time."""
    from elevenlabs.client import ElevenLabs

    assert hasattr(ElevenLabs(api_key="test"), "text_to_dialogue")


# --------------------------------------------------------------------------
# Edge cases across every backend
# --------------------------------------------------------------------------

EMPTY_SCRIPT = Script(
    title="t", summary="s",
    turns=[{"speaker": "host", "text": "   "}, {"speaker": "guest", "text": ""}],
)


@pytest.mark.parametrize(
    "provider,config",
    [
        ("openai", OPENAI_CONFIG),
        ("elevenlabs", ELEVEN_CONFIG),
        ("gemini", GEMINI_CONFIG),
        ("gemini_multi", GEMINI_CONFIG),
        ("edge", EDGE_CONFIG),
    ],
)
def test_a_script_of_only_blank_turns_is_refused_by_every_backend(
    provider, config, workdir
):
    """Blank turns are stripped before dispatch, so a script of nothing but
    blanks would otherwise send zero requests and assemble zero audio — every
    backend must say so rather than return an empty file."""
    with pytest.raises(TTSError, match="no speakable turns"):
        synthesise(provider, EMPTY_SCRIPT, config, workdir)


def test_serial_path_is_used_when_concurrency_is_one(workdir):
    """A bound of 1 must not pay for a thread pool it cannot use."""
    client = fake_openai_client()

    with patch.object(settings, "ENGINE_TTS_MAX_CONCURRENCY", 1), patch(
        "src.engine.tts.openai.ThreadPoolExecutor"
    ) as pool, patch("src.engine.tts.openai.openai.OpenAI", return_value=client):
        synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    pool.assert_not_called()
    assert client.audio.speech.create.call_count == len(SCRIPT.turns)


def test_gemini_single_speaker_error_becomes_a_provider_error(workdir):
    from google.api_core import exceptions as google_exceptions

    client = MagicMock()
    client.synthesize_speech.side_effect = google_exceptions.DeadlineExceeded("slow")

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        with pytest.raises(TTSProviderError, match="Gemini TTS call failed"):
            synthesise("gemini", SCRIPT, GEMINI_CONFIG, workdir)


def test_elevenlabs_accepts_bytes_as_well_as_a_chunk_iterator(workdir):
    """The SDK's return type is an iterator, but a bytes body is a shape the
    docs also describe; handling only one of them would break on the other."""
    client = MagicMock()
    client.text_to_dialogue.convert = create_autospec(
        _real_dialogue_convert(), side_effect=[MP3]
    )

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        output = synthesise("elevenlabs", SCRIPT, ELEVEN_CONFIG, workdir)

    assert output.is_file()


def test_elevenlabs_unexpected_audio_type_is_a_provider_error(workdir):
    client = MagicMock()
    client.text_to_dialogue.convert = create_autospec(
        _real_dialogue_convert(), side_effect=[object()]
    )

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        with pytest.raises(TTSProviderError, match="unexpected audio type"):
            synthesise("elevenlabs", SCRIPT, ELEVEN_CONFIG, workdir)


def test_edge_passes_rate_and_volume_through_to_the_client(tmp_path):
    """Those two live in the stored config's extras; dropping them silently
    ignores a user's pacing choice."""
    import asyncio

    from src.engine.tts.edge import _save

    communicate = MagicMock()

    async def fake_save(path):
        Path(path).write_bytes(MP3)

    communicate.save = fake_save
    destination = tmp_path / "turn.mp3"

    with patch("edge_tts.Communicate", return_value=communicate) as ctor:
        asyncio.run(
            _save("hello", "en-US-AriaNeural", destination,
                  {"rate": "+10%", "volume": "-5%"})
        )

    assert ctor.call_args.kwargs["rate"] == "+10%"
    assert ctor.call_args.kwargs["volume"] == "-5%"
    assert ctor.call_args.args == ("hello", "en-US-AriaNeural")
    assert destination.read_bytes() == MP3


# --------------------------------------------------------------------------
# Google configs legitimately carry no voices
# --------------------------------------------------------------------------

# Exactly what GEMINI_REQUIRED_KEYS permits: model + language_code, no voices.
STORED_GEMINI_CONFIG = {"model": "gemini-2.5-flash-tts", "language_code": "en-US"}


@pytest.mark.parametrize("provider", ["gemini", "gemini_multi"])
def test_a_stored_google_config_without_voices_is_accepted(provider):
    """`GEMINI_REQUIRED_KEYS` is only {model, language_code}, so a row that
    passed write-time validation legitimately has no voices. Rejecting it would
    fail every existing Gemini episode at the #543 cut-over."""
    voices = VoiceConfig.from_tts_config(STORED_GEMINI_CONFIG, provider)

    assert voices.host_voice and voices.guest_voice
    assert voices.host_voice != voices.guest_voice


@pytest.mark.parametrize("provider", ["openai", "elevenlabs", "edge"])
def test_the_other_providers_still_require_voices(provider):
    """Their schemas require voices at write time, so a missing one there is a
    genuinely broken row, not a permitted shape."""
    with pytest.raises(TTSError, match="missing a voice"):
        VoiceConfig.from_tts_config({"model": "whatever"}, provider)


def test_gemini_multi_synthesises_from_a_voiceless_stored_config(workdir):
    client = fake_google_client()

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        output = synthesise("gemini_multi", SCRIPT, STORED_GEMINI_CONFIG, workdir)

    assert output.is_file()
    configs = client.synthesize_speech.call_args.kwargs[
        "voice"
    ].multi_speaker_voice_config.speaker_voice_configs
    assert [c.speaker_id for c in configs] == [
        settings.ENGINE_GEMINI_HOST_VOICE,
        settings.ENGINE_GEMINI_GUEST_VOICE,
    ]


def test_an_explicit_voice_still_wins_over_the_fallback(workdir):
    voices = VoiceConfig.from_tts_config(GEMINI_CONFIG, "gemini_multi")

    assert (voices.host_voice, voices.guest_voice) == ("Kore", "Charon")


# --------------------------------------------------------------------------
# Stored model ids are podcastfy-era values
#
# `model` is required at write time for four of the five providers, so a plain
# `stored or default` never falls back — and the app's only config writer still
# posts values the new endpoints cannot use. These lock in the defence for rows
# already written.
# --------------------------------------------------------------------------

LEGACY_ELEVEN = {"model": "eleven_multilingual_v2",
                 "voice_1_id": "voiceA", "voice_2_id": "voiceB"}
LEGACY_GEMINI = {"model": "en-US-Studio-MultiSpeaker", "language_code": "en-US"}


def test_a_stored_non_v3_model_does_not_reach_text_to_dialogue(workdir):
    """`eleven_multilingual_v2` is what the app stores today, and
    Text-to-Dialogue does not support that family — honouring it would fail
    every real config at the #543 cut-over."""
    client = fake_eleven_client()

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        synthesise("elevenlabs", SCRIPT, LEGACY_ELEVEN, workdir)

    assert client.text_to_dialogue.convert.call_args.kwargs["model_id"] == "eleven_v3"


def test_an_explicit_v3_model_is_still_honoured(workdir):
    client = fake_eleven_client()
    config = {**ELEVEN_CONFIG, "model": "eleven_v3_conversational"}

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        synthesise("elevenlabs", SCRIPT, config, workdir)

    kwargs = client.text_to_dialogue.convert.call_args.kwargs
    assert kwargs["model_id"] == "eleven_v3_conversational"


def test_a_stored_studio_voice_name_is_not_sent_as_a_gemini_model(workdir):
    """`en-US-Studio-MultiSpeaker` is a restricted *voice* name sitting in the
    field that wants a model id — sending it asks for the wrong thing."""
    client = fake_google_client()

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini_multi", SCRIPT, LEGACY_GEMINI, workdir)

    model = client.synthesize_speech.call_args.kwargs["voice"].model_name
    assert model == settings.ENGINE_GEMINI_TTS_MODEL
    assert model.startswith("gemini-")


def test_an_explicit_gemini_tts_model_is_still_honoured(workdir):
    client = fake_google_client()
    config = {**LEGACY_GEMINI, "model": "gemini-2.5-pro-tts"}

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini_multi", SCRIPT, config, workdir)

    assert client.synthesize_speech.call_args.kwargs["voice"].model_name == (
        "gemini-2.5-pro-tts"
    )


def test_single_speaker_gemini_sends_a_model_only_when_it_is_one(workdir):
    """Classic prebuilt voices take no model at all, so a Studio voice name in
    that field must not be forwarded — but a real Gemini-TTS id must be."""
    client = fake_google_client()
    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini", SCRIPT, {**LEGACY_GEMINI, "voice_1": "a", "voice_2": "b"},
                   workdir)
    assert not client.synthesize_speech.call_args.kwargs["voice"].model_name

    client = fake_google_client()
    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini", SCRIPT,
                   {**GEMINI_CONFIG, "model": "gemini-2.5-flash-tts"}, workdir)
    assert client.synthesize_speech.call_args.kwargs["voice"].model_name == (
        "gemini-2.5-flash-tts"
    )


def test_stored_openai_speed_is_forwarded(workdir):
    """`speed` is bounded 0.25-4.0 at write time, exactly the speech API's own
    range — the field exists to be sent, not collected and dropped."""
    client = fake_openai_client()

    with patch("src.engine.tts.openai.openai.OpenAI", return_value=client):
        synthesise("openai", SCRIPT, {**OPENAI_CONFIG, "speed": 1.25}, workdir)

    assert all(
        c.kwargs["speed"] == 1.25
        for c in client.audio.speech.create.call_args_list
    )


def test_speed_is_omitted_when_not_configured(workdir):
    """It is optional; sending a default would override the model's own."""
    client = fake_openai_client()

    with patch("src.engine.tts.openai.openai.OpenAI", return_value=client):
        synthesise("openai", SCRIPT, OPENAI_CONFIG, workdir)

    assert all(
        "speed" not in c.kwargs
        for c in client.audio.speech.create.call_args_list
    )


# --------------------------------------------------------------------------
# The voiceless legacy row — where the two earlier fixes compose
# --------------------------------------------------------------------------

def test_a_voiceless_legacy_gemini_row_gets_both_fallbacks_or_neither(workdir):
    """This is the row the app actually wrote: no voices, and a Studio voice
    name in the model field.

    The voice fallback supplies Gemini-TTS prebuilt speakers; the model gate
    suppresses `model_name` because the stored value is not a model id. Applied
    independently they compose into a request pairing a Gemini-TTS-only voice
    with no Gemini-TTS model — coherent in neither mode.
    """
    client = fake_google_client()

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini", SCRIPT, LEGACY_GEMINI, workdir)

    for call in client.synthesize_speech.call_args_list:
        voice = call.kwargs["voice"]
        assert voice.name in (
            settings.ENGINE_GEMINI_HOST_VOICE,
            settings.ENGINE_GEMINI_GUEST_VOICE,
        )
        assert voice.model_name == settings.ENGINE_GEMINI_TTS_MODEL


def test_the_two_google_backends_agree_on_the_same_legacy_row(workdir):
    """`gemini` and `gemini_multi` receive identical stored rows; resolving the
    model differently between them is a bug in one of the two."""
    single, multi = fake_google_client(), fake_google_client()

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=single
    ):
        synthesise("gemini", SCRIPT, LEGACY_GEMINI, workdir)
    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=multi
    ):
        synthesise("gemini_multi", SCRIPT, LEGACY_GEMINI, workdir)

    assert (
        single.synthesize_speech.call_args.kwargs["voice"].model_name
        == multi.synthesize_speech.call_args.kwargs["voice"].model_name
    )


def test_explicitly_chosen_classic_voices_still_take_no_model(workdir):
    """A user who picked real prebuilt voices must not have a Gemini-TTS model
    forced on them — the API would reject the pairing."""
    client = fake_google_client()
    classic = {"model": "en-US-Studio-MultiSpeaker", "language_code": "en-US",
               "voice_1": "en-US-Journey-F", "voice_2": "en-US-Journey-D"}

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini", SCRIPT, classic, workdir)

    assert not client.synthesize_speech.call_args.kwargs["voice"].model_name


# --------------------------------------------------------------------------
# Type-invalid stored values
# --------------------------------------------------------------------------

@pytest.mark.parametrize(
    "config",
    [
        {"model": "gpt-4o-mini-tts", "voice_1": 42, "voice_2": "echo"},
        {"model": 7, "voice_1": "alloy", "voice_2": "echo"},
        {"model": "m", "voice_1": "alloy", "voice_2": "echo", "language_code": 9},
    ],
    ids=["numeric-voice", "numeric-model", "numeric-language"],
)
def test_a_type_invalid_stored_value_is_a_config_error_not_a_pydantic_one(config):
    """Write-time validation checks key *presence*, not type, so these rows
    exist. The Celery task has to tell a misconfigured episode apart from a bug
    in this code, and a raw `ValidationError` says the wrong one."""
    with pytest.raises(TTSError, match="unusable value"):
        VoiceConfig.from_tts_config(config, "openai")


def test_a_numeric_string_speed_is_coerced_before_sending(workdir):
    """`0.25 <= float("1.5") <= 4.0` passes write validation, and the value is
    stored as given — sent unconverted it is a JSON string and a 400."""
    client = fake_openai_client()

    with patch("src.engine.tts.openai.openai.OpenAI", return_value=client):
        synthesise("openai", SCRIPT, {**OPENAI_CONFIG, "speed": "1.5"}, workdir)

    speeds = [c.kwargs["speed"] for c in client.audio.speech.create.call_args_list]
    assert speeds == [1.5] * len(SCRIPT.turns)
    assert all(isinstance(s, float) for s in speeds)


# --------------------------------------------------------------------------
# Google caps the request too
# --------------------------------------------------------------------------

def _long_script(turns: int = 40, chars: int = 400) -> Script:
    return Script(
        title="t", summary="s",
        turns=[{"speaker": "host" if i % 2 == 0 else "guest", "text": "y" * chars}
               for i in range(turns)],
    )


def test_gemini_multi_splits_a_script_past_the_markup_byte_limit(workdir):
    """Google measures MultiSpeakerMarkup in bytes and caps it. A long-form
    script is comfortably past that, so sending the whole conversation in one
    call would fail the entire episode — the same defect class the ElevenLabs
    backend batches to avoid."""
    script = _long_script()
    client = fake_google_client(count=32)

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini_multi", script, GEMINI_CONFIG, workdir)

    assert client.synthesize_speech.call_count > 1
    for call in client.synthesize_speech.call_args_list:
        assert _serialized_markup_bytes(call) <= (
            settings.ENGINE_GEMINI_MARKUP_BYTE_LIMIT
        )


def test_gemini_multi_preserves_turn_order_across_batches(workdir):
    script = _long_script(turns=12, chars=500)
    client = fake_google_client(count=32)

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini_multi", script, GEMINI_CONFIG, workdir)

    sent = [
        t.text
        for call in client.synthesize_speech.call_args_list
        for t in call.kwargs["input"].multi_speaker_markup.turns
    ]
    assert sent == [turn.text for turn in script.turns]


def test_every_gemini_batch_declares_the_same_speakers(workdir):
    """Each request is independent; a batch missing a speaker config would
    render that speaker's turns in the wrong voice."""
    client = fake_google_client(count=32)

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini_multi", _long_script(), GEMINI_CONFIG, workdir)

    for call in client.synthesize_speech.call_args_list:
        voice = call.kwargs["voice"]
        aliases = {
            c.speaker_alias
            for c in voice.multi_speaker_voice_config.speaker_voice_configs
        }
        used = {t.speaker for t in call.kwargs["input"].multi_speaker_markup.turns}
        assert used <= aliases
        assert voice.model_name == "gemini-2.5-flash-tts"


def test_byte_sizing_is_not_character_sizing():
    """For a non-ASCII script the two differ several times over, so measuring
    the wrong one silently overshoots Google's cap."""
    text = "日本語のテキスト"

    assert utf8_size(text) > len(text)

    turns = [(0, "host", text * 100), (1, "guest", text * 100)]
    by_bytes = batch_turns(turns, 2000, size=lambda t: utf8_size(t[2]))
    by_chars = batch_turns(turns, 2000, size=lambda t: len(t[2]))

    assert len(by_bytes) > len(by_chars)


def test_a_mid_stream_transfer_failure_is_a_provider_error(workdir):
    """`convert` returns a lazy chunk iterator, so the HTTP body transfer
    happens while collecting, not at the call. A reset part-way through would
    otherwise escape as a raw httpx error."""
    def exploding_chunks():
        yield b"ID3partial"
        raise ConnectionResetError("peer reset mid-body")

    client = MagicMock()
    client.text_to_dialogue.convert = create_autospec(
        _real_dialogue_convert(), side_effect=[exploding_chunks()]
    )

    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client):
        with pytest.raises(TTSProviderError, match="Text-to-Dialogue call failed"):
            synthesise("elevenlabs", SCRIPT, ELEVEN_CONFIG, workdir)


def test_gemini_multi_batches_a_non_ascii_script_by_bytes_not_characters(workdir):
    """The helper is byte-aware, but that only matters if the backend passes it.
    An ASCII script cannot tell the two apart — every character is one byte —
    so this uses text where they differ threefold.
    """
    # Each character is 3 bytes in UTF-8.
    text = "日本語" * 200  # 600 chars, 1800 bytes
    script = Script(
        title="t", summary="s",
        turns=[{"speaker": "host" if i % 2 == 0 else "guest", "text": text}
               for i in range(6)],
    )
    client = fake_google_client(count=32)

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini_multi", script, GEMINI_CONFIG, workdir)

    limit = settings.ENGINE_GEMINI_MARKUP_BYTE_LIMIT
    # Sized by characters these six turns would fit in one request; by bytes
    # they cannot.
    assert sum(len(t.text) for t in script.turns) <= limit
    assert client.synthesize_speech.call_count > 1

    for call in client.synthesize_speech.call_args_list:
        assert _serialized_markup_bytes(call) <= limit


def test_the_counted_size_covers_what_is_actually_serialized(workdir):
    """Regression for a defect in the cap itself: counting only turn text left
    each turn's speaker alias and field framing uncounted, and because packing
    is greedy every batch sat right at the counted limit — so the uncounted
    remainder pushed the real request over it.

    40 turns of 100 bytes counted 4,000 and serialized to 4,420.
    """
    script = Script(
        title="t", summary="s",
        turns=[{"speaker": "host" if i % 2 == 0 else "guest", "text": "y" * 100}
               for i in range(40)],
    )
    client = fake_google_client(count=32)

    with patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient", return_value=client
    ):
        synthesise("gemini_multi", script, GEMINI_CONFIG, workdir)

    for call in client.synthesize_speech.call_args_list:
        assert _serialized_markup_bytes(call) <= (
            settings.ENGINE_GEMINI_MARKUP_BYTE_LIMIT
        )


def test_missing_google_credentials_is_a_provider_error(workdir):
    """google-cloud clients resolve credentials eagerly in __init__, and
    DefaultCredentialsError is a GoogleAuthError — not a GoogleAPIError — so it
    would escape unclassified. Nothing in this repo wires up ADC, which makes
    it the likely first failure rather than an exotic one."""
    from google.auth import exceptions as google_auth_exceptions

    with patch.object(settings, "GOOGLE_CLOUD_CREDENTIALS", None), patch(
        "src.engine.tts.gemini.texttospeech.TextToSpeechClient",
        side_effect=google_auth_exceptions.DefaultCredentialsError("no ADC"),
    ):
        with pytest.raises(TTSProviderError, match="credentials are unavailable"):
            synthesise("gemini_multi", SCRIPT, GEMINI_CONFIG, workdir)


SERVICE_ACCOUNT_EMAIL = "tts@podcast-test.iam.gserviceaccount.com"


@pytest.fixture(scope="module")
def service_account_info() -> dict:
    """A structurally real service-account key. Building a client from it makes
    no network call — tokens are only minted on the first request."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return {
        "type": "service_account",
        "project_id": "podcast-test",
        "private_key_id": "0" * 40,
        "private_key": pem,
        "client_email": SERVICE_ACCOUNT_EMAIL,
        "client_id": "1",
        "token_uri": "https://oauth2.googleapis.com/token",
    }


@pytest.fixture
def no_adc(monkeypatch):
    """A host with no Application Default Credentials at all."""
    from google.auth import exceptions as google_auth_exceptions

    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    with patch(
        "google.auth.default",
        side_effect=google_auth_exceptions.DefaultCredentialsError("no ADC"),
    ):
        yield


@pytest.mark.parametrize("form", ["json", "path"])
@pytest.mark.parametrize("provider", ["gemini", "gemini_multi"])
def test_google_credentials_setting_synthesises_without_adc(
    provider, form, service_account_info, no_adc, workdir, tmp_path
):
    """#578: the setting was declared and read by nothing, so both Google
    backends depended on ADC that nothing in the repo provisions. The client is
    constructed for real here; only the network call is faked."""
    import json

    from google.cloud import texttospeech

    value = json.dumps(service_account_info)
    if form == "path":
        key_file = tmp_path / "sa.json"
        key_file.write_text(value)
        value = str(key_file)

    built = []
    real_init = texttospeech.TextToSpeechClient.__init__

    def recording_init(self, *args, **kwargs):
        real_init(self, *args, **kwargs)
        built.append(self)

    with patch.object(settings, "GOOGLE_CLOUD_CREDENTIALS", value), patch.object(
        texttospeech.TextToSpeechClient, "__init__", recording_init
    ), patch.object(
        texttospeech.TextToSpeechClient,
        "synthesize_speech",
        autospec=True,
        return_value=MagicMock(audio_content=MP3),
    ):
        path = synthesise(provider, SCRIPT, GEMINI_CONFIG, workdir)

    assert path.parent == workdir
    assert built[0].transport._credentials.service_account_email == (
        SERVICE_ACCOUNT_EMAIL
    )


@pytest.mark.parametrize(
    "value, file_body",
    [
        ("{not json", None),
        ("{}", None),
        ("/nonexistent/sa.json", None),
        ("FILE", "not json"),
        ("FILE", "[]"),  # valid JSON, not an object: google-auth raises AttributeError
        # Required fields present but private_key null (an unrendered secrets
        # template). google-auth 2.55 raises ValueError here; this pins it so a
        # bump that turns it into an AttributeError fails CI (PR #613 review).
        ('{"type": "service_account", "client_email": "a@b.iam.gserviceaccount.com",'
         ' "token_uri": "https://oauth2.googleapis.com/token", "private_key": null}',
         None),
    ],
)
def test_an_unusable_google_credentials_setting_is_a_provider_error(
    value, file_body, no_adc, workdir, tmp_path
):
    """A typo in the setting must fail like missing ADC does — a classified
    TTSProviderError — and must not fall back to ADC, which would mask it."""
    if file_body is not None:
        key_file = tmp_path / "sa.json"
        key_file.write_text(file_body)
        value = str(key_file)
    with patch.object(settings, "GOOGLE_CLOUD_CREDENTIALS", value):
        with pytest.raises(TTSProviderError, match="GOOGLE_CLOUD_CREDENTIALS"):
            synthesise("gemini", SCRIPT, GEMINI_CONFIG, workdir)


def test_a_sentry_event_for_a_bad_credential_carries_no_key_material(
    service_account_info, no_adc, workdir
):
    """Sentry attaches frame locals by default, and the setting is a private
    key. The event is built by the real SDK through init_sentry()'s own config;
    only the transport is swapped so nothing leaves the process."""
    import json

    import sentry_sdk
    from sentry_sdk.transport import Transport

    from src.logging_config import init_sentry

    class Capture(Transport):
        def __init__(self, options=None):
            super().__init__(options)
            self.payloads = []

        def capture_envelope(self, envelope):
            self.payloads.extend(item.get_bytes() for item in envelope.items)

    transport = Capture()
    real_init = sentry_sdk.init
    broken = dict(service_account_info)
    broken.pop("client_email")  # a usable-looking key google-auth still rejects
    try:
        with patch.object(settings, "SENTRY_DSN", "https://k@example.com/1"), patch(
            "sentry_sdk.init",
            lambda **kw: real_init(
                **kw, transport=transport, default_integrations=False,
                auto_enabling_integrations=False,
            ),
        ), patch.object(settings, "GOOGLE_CLOUD_CREDENTIALS", json.dumps(broken)):
            assert init_sentry() is True
            try:
                synthesise("gemini", SCRIPT, GEMINI_CONFIG, workdir)
            except TTSProviderError:
                sentry_sdk.capture_exception()
            sentry_sdk.flush()
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)

    event = b"".join(transport.payloads).decode()
    assert "TTSProviderError" in event
    assert "PRIVATE KEY" not in event
    assert broken["private_key"][40:80] not in event


def test_the_provider_error_never_echoes_the_credential(
    service_account_info, no_adc, workdir
):
    """The setting holds a private key; the error lands in task logs and the
    episode's error field."""
    import json

    broken = dict(service_account_info, token_uri=None)
    broken.pop("client_email")
    value = json.dumps(broken)
    with patch.object(settings, "GOOGLE_CLOUD_CREDENTIALS", value):
        with pytest.raises(TTSProviderError) as excinfo:
            synthesise("gemini", SCRIPT, GEMINI_CONFIG, workdir)

    assert "PRIVATE KEY" not in str(excinfo.value)
    # The chained google-auth / JSONDecodeError (whose .doc is the whole
    # credential) must not ride along on the traceback either.
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


def test_a_present_but_empty_language_code_falls_back_to_the_default():
    """Write validation checks key presence only, so this row stores cleanly —
    and an empty language code is an INVALID_ARGUMENT at synthesis. Every
    neighbouring field already treats present-empty as absent."""
    voices = VoiceConfig.from_tts_config(
        {"model": "gemini-2.5-flash-tts", "language_code": ""}, "gemini_multi"
    )

    assert voices.language_code == "en-US"


def test_elevenlabs_closes_its_http_client_after_synthesis(workdir):
    """The SDK client has no close(); the backend owns the httpx client it is
    given, so its connection pool is closed, not left for the GC (#653)."""
    client = MagicMock()
    client.text_to_dialogue.convert.return_value = iter([MP3])
    with patch("src.engine.tts.elevenlabs.ElevenLabs", return_value=client) as factory:
        synthesise("elevenlabs", SCRIPT, ELEVEN_CONFIG, workdir)

    http = factory.call_args.kwargs["httpx_client"]
    assert http.is_closed


def test_the_exported_file_handle_is_closed(workdir, _fake_pydub):
    """pydub's export returns the file it opened for the path, still open (#653)."""
    handle = MagicMock()
    _fake_pydub.empty.return_value.export.side_effect = None
    _fake_pydub.empty.return_value.export.return_value = handle

    from src.engine.tts.audio import concat_to_mp3

    concat_to_mp3([MP3], workdir, "episode.mp3")

    handle.close.assert_called_once_with()
