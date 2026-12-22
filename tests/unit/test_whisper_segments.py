from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest


def service_and_audio(v1, segments, *, write_audio=True):
    path = v1.files.get_upload_path("synthetic.wav")
    if write_audio:
        path.write_bytes(b"synthetic, not playable audio")
    audio = SimpleNamespace(id=uuid4(), file_path=str(path))
    service = v1.whisper.WhisperService(None)
    service.repository.get_transcript = Mock(return_value=None)
    service.repository.get_audio = Mock(return_value=audio)
    service.repository.create = Mock(side_effect=AssertionError("Unexpected persistence"))
    v1.model.transcribe.side_effect = None
    v1.model.transcribe.return_value = (iter(segments), SimpleNamespace(language="fr"))
    return service, audio


def test_timestamped_method_materializes_one_inference_without_persistence(v1):
    service, audio = service_and_audio(v1, [
        SimpleNamespace(start=1.0001, end=2.0001, text=" second "),
        SimpleNamespace(start=0, end=0.0001, text=" first\n"),
    ])
    initial_model_loads = v1.whisper.WhisperModel.call_count
    result = service.transcribe_segments(audio.id)
    assert [(segment.start_ms, segment.end_ms) for segment in result.segments] == [(0, 1), (1000, 2001)]
    assert [segment.text for segment in result.segments] == [" first\n", " second "]
    assert result.legacy_text == "second first"
    assert result.language == "fr"
    assert all(segment.speaker_label is None for segment in result.segments)
    v1.model.transcribe.assert_called_once_with(audio.file_path)
    assert v1.whisper.WhisperModel.call_count == initial_model_loads
    service.repository.create.assert_not_called()


def test_invalid_timestamped_result_is_not_persisted(v1):
    service, audio = service_and_audio(v1, [SimpleNamespace(start=0, end=0, text="synthetic")])
    with pytest.raises(ValueError):
        service.transcribe_segments(audio.id)
    service.repository.create.assert_not_called()


@pytest.mark.parametrize("method", ["transcribe", "transcribe_segments"])
def test_missing_audio_never_starts_inference(v1, method):
    service, audio = service_and_audio(v1, [])
    service.repository.get_audio.return_value = None
    with pytest.raises(ValueError, match="Audio not found"):
        getattr(service, method)(audio.id)
    v1.model.transcribe.assert_not_called()
    service.repository.create.assert_not_called()


@pytest.mark.parametrize("method", ["transcribe", "transcribe_segments"])
def test_missing_file_never_starts_inference(v1, method):
    service, audio = service_and_audio(v1, [], write_audio=False)
    with pytest.raises(FileNotFoundError, match="Audio file not found"):
        getattr(service, method)(audio.id)
    v1.model.transcribe.assert_not_called()
    service.repository.create.assert_not_called()


@pytest.mark.parametrize("method", ["transcribe", "transcribe_segments"])
def test_lazy_provider_failure_never_persists_partial_output(v1, method):
    def failing():
        yield SimpleNamespace(start=0, end=1, text=" first ")
        raise RuntimeError("Synthetic inference failure")

    service, audio = service_and_audio(v1, [])
    v1.model.transcribe.return_value = (failing(), SimpleNamespace(language="fr"))
    with pytest.raises(RuntimeError, match="Synthetic inference failure"):
        getattr(service, method)(audio.id)
    service.repository.create.assert_not_called()


@pytest.mark.parametrize("timing", [{}, {"start": 0, "end": 0}, {"start": -1, "end": 1}])
def test_legacy_transcription_does_not_add_timestamp_validation(v1, timing):
    service, audio = service_and_audio(v1, [SimpleNamespace(text=" legacy text ", **timing)])
    service.repository.create.side_effect = lambda record: record
    record = service.transcribe(audio.id)
    assert record.transcript == "legacy text"
    assert record.audio_id == audio.id
    assert record.language == "fr"
    service.repository.create.assert_called_once_with(record)


@pytest.mark.parametrize("method", ["transcribe", "transcribe_segments"])
def test_empty_inference_is_represented_without_inventing_segments(v1, method):
    service, audio = service_and_audio(v1, [])
    service.repository.create.side_effect = lambda record: record
    result = getattr(service, method)(audio.id)
    assert result.language == "fr"
    if method == "transcribe":
        assert result.transcript == ""
        service.repository.create.assert_called_once_with(result)
    else:
        assert result.segments == ()
        assert result.legacy_text == ""
        service.repository.create.assert_not_called()
