import asyncio
from io import BytesIO
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import UploadFile
from starlette.datastructures import Headers


def audio_file(filename="fixture.wav", content=b"synthetic", mime="audio/wav"):
    return UploadFile(filename=filename, file=BytesIO(content), headers=Headers({"content-type": mime}))


@pytest.mark.parametrize("name,extension", [
    ("VOICE.WAV", ".wav"), ("voice.m4a", ".m4a"), ("voice", ""),
    ("voice.wav.exe", ".exe"), ("nested/voice.MP3", ".mp3"),
])
def test_extension_uses_final_suffix_case_insensitively(v1, name, extension):
    assert v1.files.get_file_extension(name) == extension


@pytest.mark.parametrize("name,mime,expected", [
    ("fixture.mp3", "audio/mpeg", True), ("fixture.WAV", "audio/wav", True),
    ("fixture.wav", "audio/x-wav", True), ("fixture.m4a", "audio/mp4", True),
    ("fixture.m4a", "audio/x-m4a", True), ("fixture.flac", "audio/flac", True),
    ("fixture.txt", "audio/wav", False), ("fixture.wav.exe", "audio/wav", False),
    ("fixture.wav", "application/octet-stream", False), ("fixture", "audio/wav", False),
    # Characterizes V1 allowlist behavior, not content sniffing or matched pairs.
    ("fixture.mp3", "audio/wav", True),
])
def test_audio_requires_allowlisted_extension_and_mime(v1, name, mime, expected):
    assert v1.files.is_supported_audio(audio_file(name, mime=mime)) is expected


def test_generated_filename_discards_original_path_and_preserves_extension(v1):
    names = [v1.files.generate_unique_filename("../../private-name.WAV") for _ in range(2)]
    assert names[0] != names[1]
    for name in names:
        assert Path(name).name == name
        assert name.endswith(".wav")
        assert UUID(Path(name).stem).version == 4


def test_upload_path_creates_only_the_temporary_upload_directory(v1):
    path = v1.files.get_upload_path("fixture.wav")
    assert path.parent == Path(v1.config.settings.UPLOAD_DIRECTORY)
    assert path.parent.is_dir()
    assert not path.exists()


@pytest.mark.parametrize("size,allowed", [(1024 * 1024, True), (1024 * 1024 + 1, False)])
def test_upload_limit_includes_boundary_and_rejects_larger_files(v1, monkeypatch, size, allowed):
    monkeypatch.setattr(v1.config.settings, "MAX_AUDIO_SIZE_MB", 1)
    saved = []
    service = v1.upload.AudioService(None)
    service.repository.create = lambda record: saved.append(record) or record
    if allowed:
        record = asyncio.run(service.upload_audio(audio_file(content=b"x" * size)))
        assert record.file_size == size
        assert Path(record.file_path).stat().st_size == size
        assert len(saved) == 1
    else:
        with pytest.raises(ValueError, match="File exceeds"):
            asyncio.run(service.upload_audio(audio_file(content=b"x" * size)))
        assert saved == []
        assert list(Path(v1.config.settings.UPLOAD_DIRECTORY).iterdir()) == []


@pytest.mark.parametrize("name,mime,error", [
    ("", "audio/wav", "Filename is missing"),
    ("fixture.txt", "audio/wav", "Unsupported audio format"),
    ("fixture.wav", "text/plain", "Unsupported audio format"),
])
def test_invalid_upload_never_reaches_persistence(v1, name, mime, error):
    service = v1.upload.AudioService(None)
    service.repository.create = lambda _: pytest.fail("Invalid upload reached persistence")
    with pytest.raises(ValueError, match=error):
        asyncio.run(service.upload_audio(audio_file(name, mime=mime)))
    assert not Path(v1.config.settings.UPLOAD_DIRECTORY).exists()
