"""Provider dispatch for the TTS layer (issue #542).

Flat ``if provider == ...`` rather than a registry dict, matching
``src/engine/llm.py``. podcastfy used a registry (`tts/factory.py`) whose
constructor call was positional-by-convention — `provider_class(api_key, model)`
— which only worked because all its providers happened to share an argument
order. Explicit branches cannot develop that kind of coupling.

The provider strings are exactly the ones ``tts_configurations.provider`` is
constrained to. The Google pair (``gemini``, ``gemini_multi``) was removed
(migration 022): the platform never had Google credentials, so they could not
produce audio.
"""
from src.engine.tts.base import TTSBackend, TTSError


def get_backend(provider: str) -> TTSBackend:
    """The backend for a stored ``tts_configurations.provider`` value."""
    if provider == "openai":
        from src.engine.tts.openai import OpenAITTS

        return OpenAITTS()
    if provider == "elevenlabs":
        from src.engine.tts.elevenlabs import ElevenLabsTTS

        return ElevenLabsTTS()
    if provider == "edge":
        from src.engine.tts.edge import EdgeTTS

        return EdgeTTS()
    raise TTSError(
        f"Unsupported TTS provider {provider!r}; expected one of "
        "openai, elevenlabs, edge"
    )
