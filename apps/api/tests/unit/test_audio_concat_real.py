"""`concat_to_mp3` against real pydub and ffmpeg (#741).

Every other engine test patches `pydub.AudioSegment`, which is exactly why the
Python 3.13 break went unseen: pydub 0.25.1 imports the stdlib `audioop` that
3.13 removed (PEP 594), and a patched pydub never imports it. These tests decode
and join real MP3s, so they fail on any interpreter where pydub cannot load.

The join needs ffmpeg and ffprobe (pydub probes each input with ffprobe
before decoding it). Without both it skips, unless REQUIRE_FFMPEG=1, which the
"Audio join on Python 3.13" CI job sets so that a missing binary there is a
failure rather than a silent pass.
"""

import os
import shutil
import subprocess
import sys

import pytest

from src.engine.tts.audio import concat_to_mp3

_MISSING = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]

if _MISSING and os.environ.get("REQUIRE_FFMPEG") == "1":
    raise RuntimeError(f"REQUIRE_FFMPEG=1 but {', '.join(_MISSING)} not on PATH")

_needs_ffmpeg = pytest.mark.skipif(
    bool(_MISSING), reason=f"needs {', '.join(_MISSING)} on PATH"
)


def _tone_mp3(tmp_path, name: str, seconds: float, freq: int) -> bytes:
    """Encode a short sine tone, standing in for one provider's turn."""
    path = tmp_path / name
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={seconds}",
            "-ac", "1", "-ar", "24000", "-b:a", "64k", str(path),
        ],
        check=True,
        timeout=60,
    )
    return path.read_bytes()


@_needs_ffmpeg
def test_turns_join_into_one_mp3_of_their_combined_length(tmp_path):
    from pydub import AudioSegment

    turns = [
        _tone_mp3(tmp_path, "a.mp3", 0.6, 440),
        _tone_mp3(tmp_path, "b.mp3", 0.9, 660),
    ]

    out = concat_to_mp3(turns, tmp_path / "work", "episode.mp3")

    assert out == tmp_path / "work" / "episode.mp3"
    joined = AudioSegment.from_file(out)
    # MP3 frames pad each turn by a few tens of ms; the point is that both
    # turns are in the file, i.e. about 1.5 s and clearly more than either.
    assert 1.3 <= joined.duration_seconds <= 1.8, joined.duration_seconds


def test_pydub_loads_its_audioop_on_this_interpreter():
    """On 3.13+ that is the audioop-lts backport; below it, the stdlib module.

    Read through pydub rather than imported here: on 3.12 a direct `import
    audioop` raises a DeprecationWarning from this module, which pytest.ini turns
    into an error (its filter is scoped to pydub.utils).
    """
    import pydub.utils

    assert pydub.utils.audioop.__name__ == "audioop"
    if sys.version_info >= (3, 13):
        from importlib.metadata import version

        assert version("audioop-lts")
