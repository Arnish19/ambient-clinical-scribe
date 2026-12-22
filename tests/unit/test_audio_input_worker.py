"""Synthetic RIFF fixtures and verification-worker contracts; no inference."""
from dataclasses import asdict
import hashlib
import os
import struct
import errno

import pytest

from app.services.audio import _verification_worker as worker
from app.domain.audio_input import AudioInputLimits


def chunk(tag, data):
    return tag + struct.pack("<I", len(data)) + data + (b"\0" if len(data) % 2 else b"")


def pcm_wave(*, frames=80, rate=8000, channels=1, width=2, metadata=b""):
    fmt = struct.pack("<HHIIHH", 1, channels, rate, rate * channels * width,
                      channels * width, width * 8)
    body = b"WAVE" + chunk(b"fmt ", fmt)
    if metadata:
        body += chunk(b"JUNK", metadata)
    body += chunk(b"data", bytes(frames * channels * width))
    return b"RIFF" + struct.pack("<I", len(body)) + body


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize("width", [1, 2, 3, 4])
@pytest.mark.parametrize("rate,frames", [(8000, 1), (44100, 45), (192000, 192)])
def test_measure_actual_pcm_frames_with_outward_rounding(tmp_path, channels, width, rate, frames):
    encoded = pcm_wave(channels=channels, width=width, rate=rate, frames=frames, metadata=b"safe")
    source = tmp_path / "synthetic.wav"
    source.write_bytes(encoded)
    with source.open("rb") as stream:
        result = worker.measure(stream, len(encoded), asdict(AudioInputLimits()), lambda: None)
    assert result == dict(sample_frames=frames, sample_rate_hz=rate,
                          channels=channels, sample_width_bytes=width)
    assert (frames * 1000 + rate - 1) // rate >= 1


@pytest.mark.parametrize("data,code", [
    (b"", "EMPTY_AUDIO"), (b"fLaC" + bytes(32), "UNSUPPORTED_AUDIO"),
    (pcm_wave(frames=0), "EMPTY_AUDIO"), (pcm_wave()[:-1], "MALFORMED_AUDIO"),
    (pcm_wave() + b"extra", "MALFORMED_AUDIO"),
    (pcm_wave(channels=3), "UNSUPPORTED_AUDIO"),
    (pcm_wave(width=5), "UNSUPPORTED_AUDIO"), (pcm_wave(rate=7999), "UNSUPPORTED_AUDIO"),
])
def test_invalid_or_unsupported_audio_fails_closed(tmp_path, data, code):
    path = tmp_path / "synthetic.wav"
    path.write_bytes(data)
    with path.open("rb") as stream, pytest.raises(worker.Failure) as failure:
        worker.measure(stream, len(data), asdict(AudioInputLimits()), lambda: None)
    assert failure.value.code == code


@pytest.mark.parametrize("change", ["rate", "align", "partial", "duplicate_fmt", "duplicate_data", "padding", "missing", "unknown", "extensible"])
def test_strict_riff_structure(tmp_path, change):
    data = bytearray(pcm_wave(frames=1, width=1))
    fmt = bytes(data[20:36])
    if change == "rate": struct.pack_into("<I", data, 28, 1)
    elif change == "align": struct.pack_into("<H", data, 32, 9)
    elif change == "padding": data[-1] = 1
    elif change == "extensible": struct.pack_into("<H", data, 20, 65534)
    else:
        chunks = chunk(b"fmt ", fmt) + chunk(b"data", b"\0")
        if change == "partial":
            chunks = chunk(b"fmt ", struct.pack("<HHIIHH", 1, 1, 8000, 16000, 2, 16)) + chunk(b"data", b"x")
        elif change == "duplicate_fmt": chunks += chunk(b"fmt ", fmt)
        elif change == "duplicate_data": chunks += chunk(b"data", b"\0")
        elif change == "missing": chunks = chunk(b"fmt ", fmt)
        else: chunks += chunk(b"evil", b"\0")
        body = b"WAVE" + chunks
        data = b"RIFF" + struct.pack("<I", len(body)) + body
    path = tmp_path / "synthetic.wav"
    path.write_bytes(data)
    expected = "UNSUPPORTED_AUDIO" if change in {"unknown", "extensible"} else "MALFORMED_AUDIO"
    with path.open("rb") as stream, pytest.raises(worker.Failure) as failure:
        worker.measure(stream, len(data), asdict(AudioInputLimits()), lambda: None)
    assert failure.value.code == expected


@pytest.mark.parametrize("frames,accepted", [(14_400_000-1, True), (14_400_000, True), (14_400_000+1, False)])
def test_actual_thirty_minute_limit_from_frame_count(tmp_path, frames, accepted):
    path = tmp_path / "synthetic.wav"
    data = pcm_wave(frames=frames, width=1)
    path.write_bytes(data)
    with path.open("rb") as stream:
        if accepted:
            assert worker.measure(stream, len(data), asdict(AudioInputLimits()), lambda: None)["sample_frames"] == frames
        else:
            with pytest.raises(worker.Failure) as failure:
                worker.measure(stream, len(data), asdict(AudioInputLimits()), lambda: None)
            assert failure.value.code == "AUDIO_TOO_LONG"


def test_metadata_and_chunk_limits(tmp_path):
    data = pcm_wave(metadata=b"metadata")
    path = tmp_path / "synthetic.wav"
    path.write_bytes(data)
    for limits in (AudioInputLimits(max_metadata_bytes=1), AudioInputLimits(max_chunks=2)):
        with path.open("rb") as stream, pytest.raises(worker.Failure) as failure:
            worker.measure(stream, len(data), asdict(limits), lambda: None)
        assert failure.value.code == "MALFORMED_AUDIO"


def test_stream_hash_handles_interrupted_reads_and_partial_writes(tmp_path, monkeypatch):
    data = b"synthetic bytes" * 100
    source, destination = tmp_path / "source", tmp_path / "destination"
    source.write_bytes(data)
    real_read, real_write = worker.os.read, worker.os.write
    calls = 0
    def interrupted(fd, size):
        nonlocal calls
        calls += 1
        if calls == 1: raise InterruptedError()
        return real_read(fd, min(size, 7))
    monkeypatch.setattr(worker.os, "read", interrupted)
    monkeypatch.setattr(worker.os, "write", lambda fd, block: real_write(fd, block[:3]))
    with source.open("rb") as src, destination.open("wb") as dst:
        assert worker.stream_hash(src.fileno(), asdict(AudioInputLimits()), lambda: None, dst.fileno()) == (
            hashlib.sha256(data).hexdigest(), len(data))
    assert destination.read_bytes() == data


@pytest.mark.parametrize("mutation", ["overwrite", "truncate", "grow", "replace", "remove", "mode", "link"])
def test_source_changes_between_capture_passes_fail_and_close_source(tmp_path, monkeypatch, mutation):
    from uuid import uuid4
    path = tmp_path / (str(uuid4()) + ".wav")
    path.write_bytes(pcm_wave())
    original_hash = worker.stream_hash
    calls = 0
    def mutate(*args, **kwargs):
        nonlocal calls
        result = original_hash(*args, **kwargs)
        calls += 1
        if calls == 1:
            if mutation == "overwrite": path.write_bytes(b"x" * path.stat().st_size)
            elif mutation == "truncate": path.write_bytes(b"short")
            elif mutation == "grow":
                with path.open("ab") as target: target.write(b"more")
            elif mutation == "replace":
                path.unlink(); path.write_bytes(pcm_wave())
            elif mutation == "remove": path.unlink()
            elif mutation == "mode": path.chmod(0o666)
            else: os.link(path, tmp_path / "alias")
        return result
    monkeypatch.setattr(worker, "stream_hash", mutate)
    root = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    snapshot = os.memfd_create("synthetic-test", os.MFD_ALLOW_SEALING)
    baseline = len(os.listdir("/proc/self/fd"))
    try:
        with pytest.raises(worker.Failure) as failure:
            worker.verify(root, snapshot, path.name, asdict(AudioInputLimits()), lambda: None)
        assert failure.value.code == "SOURCE_CHANGED"
        assert len(os.listdir("/proc/self/fd")) == baseline
    finally:
        os.close(root); os.close(snapshot)


def test_zero_write_and_sealing_failure_are_explicit(tmp_path, monkeypatch):
    import fcntl
    from uuid import uuid4
    path = tmp_path / (str(uuid4()) + ".wav")
    path.write_bytes(pcm_wave())
    root = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    snapshot = os.memfd_create("synthetic-test", os.MFD_ALLOW_SEALING)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(worker.os, "write", lambda *args: 0)
            with pytest.raises(worker.Failure) as failure:
                worker.verify(root, snapshot, path.name, asdict(AudioInputLimits()), lambda: None)
            assert failure.value.code == "RESOURCE_EXHAUSTED"
        def denied(*args): raise OSError(errno.EPERM, "synthetic detail")
        with monkeypatch.context() as scoped:
            scoped.setattr(fcntl, "fcntl", denied)
            with pytest.raises(worker.Failure) as failure:
                worker.verify(root, snapshot, path.name, asdict(AudioInputLimits()), lambda: None)
            assert failure.value.code == "PLATFORM_UNSUPPORTED"
    finally:
        os.close(root); os.close(snapshot)


@pytest.mark.parametrize("condition", ["owner", "device"])
def test_source_owner_and_device_classification_fail_before_read(tmp_path, monkeypatch, condition):
    import stat
    from types import SimpleNamespace
    from uuid import uuid4
    path = tmp_path / (str(uuid4()) + ".wav")
    path.write_bytes(pcm_wave())
    root = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    snapshot = os.memfd_create("synthetic-test", os.MFD_ALLOW_SEALING)
    original = os.fstat
    def classify(fd):
        info = original(fd)
        if stat.S_ISREG(info.st_mode) and fd != snapshot:
            fields = {name: getattr(info, name) for name in (
                "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_nlink", "st_mode", "st_uid")}
            fields["st_uid" if condition == "owner" else "st_mode"] = (
                os.geteuid() + 1 if condition == "owner" else stat.S_IFCHR | 0o600)
            return SimpleNamespace(**fields)
        return info
    try:
        monkeypatch.setattr(worker.os, "fstat", classify)
        with pytest.raises(worker.Failure) as failure:
            worker.verify(root, snapshot, path.name, asdict(AudioInputLimits()), lambda: pytest.fail("Unsafe source read"))
        assert failure.value.code == "SOURCE_UNREADABLE"
    finally:
        os.close(root); os.close(snapshot)
