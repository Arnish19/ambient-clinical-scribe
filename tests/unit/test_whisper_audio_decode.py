import io
import math
import struct
import wave

import numpy as np
import pytest
from faster_whisper.audio import decode_audio


@pytest.mark.parametrize("use_file_path", [False, True], ids=["bytes", "path"])
def test_decodes_pcm_wav_without_model_weights(tmp_path, use_file_path):
    source_rate = 8_000
    duration_seconds = 0.5
    pcm = b"".join(
        struct.pack("<h", round(8192 * math.sin(2 * math.pi * 440 * i / source_rate)))
        for i in range(int(source_rate * duration_seconds))
    )
    wav = io.BytesIO()
    with wave.open(wav, "wb") as output:
        output.setparams((1, 2, source_rate, 0, "NONE", "not compressed"))
        output.writeframes(pcm)

    if use_file_path:
        path = tmp_path / "tone.wav"
        path.write_bytes(wav.getvalue())
        audio = str(path)
    else:
        audio = io.BytesIO(wav.getvalue())

    # The API returns samples only. Check the default 16 kHz rate against
    # the known fixture duration and check that the resampled tone survives.
    decoded = decode_audio(audio)
    assert decoded.shape == (8_000,)
    assert decoded.size / duration_seconds == 16_000
    assert decoded.dtype == np.float32
    assert np.isfinite(decoded).all()
    assert 0.20 < np.max(np.abs(decoded)) < 0.30
    crossings = np.count_nonzero(np.diff(np.signbit(decoded)))
    assert crossings / (2 * duration_seconds) == pytest.approx(440, abs=2)
