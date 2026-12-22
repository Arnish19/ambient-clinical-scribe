"""Actual Linux snapshot/worker tests, using generated nonclinical bytes only."""
from dataclasses import replace
import fcntl
import hashlib
import os
import errno
import json
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.domain.audio_input import AudioBinding, AudioInputError, AudioInputErrorCode as Code, AudioInputLimits, TrustedAudioRef
from app.services.audio.verified_input import LinuxAudioInputBoundary
from app.services.audio import verified_input as implementation
from tests.unit.test_audio_input_worker import pcm_wave


class Token:
    def __init__(self, cancelled=False):
        self.cancelled = cancelled

    def is_cancelled(self):
        return self.cancelled


def stored(tmp_path, data=None, suffix=".wav"):
    data = pcm_wave() if data is None else data
    reference = TrustedAudioRef(uuid4(), str(uuid4()) + suffix)
    path = tmp_path / reference.stored_basename
    path.write_bytes(data)
    path.chmod(0o600)
    return reference, path, data


def test_real_snapshot_hash_duration_seals_and_independent_readers(tmp_path):
    reference, path, data = stored(tmp_path)
    with LinuxAudioInputBoundary(tmp_path) as boundary:
        with boundary.acquire(reference, cancellation=Token()) as verified:
            descriptor = verified.descriptor
            assert descriptor.evidence.sha256 == hashlib.sha256(data).hexdigest()
            assert descriptor.evidence.byte_length == len(data)
            assert descriptor.evidence.duration_ms == 10
            assert descriptor.sample_frames == 80
            for operation in (
                lambda: os.write(verified._fd, b"changed"),
                lambda: os.ftruncate(verified._fd, 0),
                lambda: os.ftruncate(verified._fd, len(data) + 1),
                lambda: fcntl.fcntl(verified._fd, fcntl.F_ADD_SEALS, 0),
            ):
                with pytest.raises(OSError):
                    operation()
            with verified.open_reader() as one, verified.open_reader() as two:
                assert one.read(4) == two.read(4) == b"RIFF"
                assert one.tell() == two.tell() == 4
                assert one.read(8) == data[4:12]
                assert two.tell() == 4
            verified.revalidate()
        with pytest.raises(AudioInputError) as error:
            verified.open_reader().__enter__()
        assert error.value.code == Code.SNAPSHOT_CLOSED
    assert path.read_bytes() == data


def test_replacement_after_verification_cannot_substitute_snapshot(tmp_path):
    reference, path, data = stored(tmp_path)
    with LinuxAudioInputBoundary(tmp_path) as boundary:
        with boundary.acquire(reference, cancellation=Token()) as verified:
            path.unlink()
            path.write_bytes(b"different source")
            with verified.open_reader() as reader:
                assert reader.read(len(data)) == data
            verified.revalidate()


@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo", "hardlink", "writable"])
def test_unsafe_sources_rejected(tmp_path, kind):
    reference, path, data = stored(tmp_path)
    if kind in {"symlink", "directory", "fifo"}:
        path.unlink()
    if kind == "symlink": path.symlink_to(tmp_path / "unrelated")
    elif kind == "directory": path.mkdir()
    elif kind == "fifo": os.mkfifo(path)
    elif kind == "hardlink": os.link(path, tmp_path / "alias")
    else: path.chmod(0o666)
    with LinuxAudioInputBoundary(tmp_path) as boundary, pytest.raises(AudioInputError) as error:
        with boundary.acquire(reference, cancellation=Token()):
            pytest.fail("Unsafe source accepted")
    assert error.value.code == Code.SOURCE_UNREADABLE


def test_cancelled_missing_oversized_and_pinned_binding(tmp_path):
    reference, path, data = stored(tmp_path)
    with LinuxAudioInputBoundary(tmp_path) as boundary:
        with pytest.raises(AudioInputError) as error:
            with boundary.acquire(reference, cancellation=Token(True)): pass
        assert error.value.code == Code.CANCELLED
        binding = AudioBinding(reference.audio_id, hashlib.sha256(data).hexdigest(), len(data), "original-origin")
        with boundary.acquire(replace(reference, pinned_binding=binding), cancellation=Token()) as verified:
            assert verified.descriptor.evidence.binding_origin == "original-origin"
        wrong = replace(binding, sha256="f" * 64)
        with pytest.raises(AudioInputError) as error:
            with boundary.acquire(replace(reference, pinned_binding=wrong), cancellation=Token()): pass
        assert error.value.code == Code.SOURCE_BINDING_MISMATCH
    with LinuxAudioInputBoundary(tmp_path, limits=AudioInputLimits(max_bytes=len(data)-1)) as boundary:
        with pytest.raises(AudioInputError) as error:
            with boundary.acquire(reference, cancellation=Token()): pass
        assert error.value.code == Code.INPUT_TOO_LARGE
    path.unlink()
    with LinuxAudioInputBoundary(tmp_path) as boundary, pytest.raises(AudioInputError) as error:
        with boundary.acquire(reference, cancellation=Token()): pass
    assert error.value.code == Code.SOURCE_MISSING


@pytest.mark.parametrize("value", ["../x.wav", "/tmp/x.wav", "x.wav", "a\0.wav", str(uuid4()).upper()+".wav"])
def test_references_are_strict_basenames(value):
    with pytest.raises(AudioInputError):
        TrustedAudioRef(uuid4(), value)


@pytest.mark.parametrize("changes", [
    {"max_bytes": True}, {"max_bytes": 104857601}, {"deadline_seconds": float("nan")},
    {"max_duration_ms": 1800001}, {"cpu_seconds": 0}, {"max_readers": 3},
])
def test_limits_cannot_silently_expand(changes):
    with pytest.raises(AudioInputError):
        AudioInputLimits(**changes)


def test_root_policy_symlink_ancestor_and_writable_root(tmp_path):
    root = tmp_path / "private"
    root.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    for path in (alias, alias / "child"):
        with pytest.raises(AudioInputError): LinuxAudioInputBoundary(path)
    root.chmod(0o777)
    with pytest.raises(AudioInputError): LinuxAudioInputBoundary(root)
    with pytest.raises(AudioInputError): LinuxAudioInputBoundary("relative")


def test_admission_lease_bounds_close_and_reuse(tmp_path):
    reference, _, data = stored(tmp_path)
    with LinuxAudioInputBoundary(tmp_path) as boundary:
        with boundary.acquire(reference, cancellation=Token()) as verified:
            first = verified.descriptor
            with pytest.raises(AudioInputError) as error:
                with boundary.acquire(reference, cancellation=Token()): pass
            assert error.value.code == Code.CAPACITY_EXCEEDED
            with pytest.raises(AudioInputError): boundary.close()
            with verified.open_reader() as one, verified.open_reader() as two:
                with pytest.raises(AudioInputError):
                    with verified.open_reader(): pass
                for size in (-1, True, 65537):
                    with pytest.raises(AudioInputError): one.read(size)
                for offset, whence in ((-1, 0), (1, 2), (0, True)):
                    with pytest.raises(AudioInputError): one.seek(offset, whence)
                assert one.seek(-4, 2) == len(data)-4
                assert one.read(4) == data[-4:]
            with pytest.raises(AudioInputError) as error: one.read(1)
            assert error.value.code == Code.SNAPSHOT_CLOSED
        with boundary.acquire(reference, cancellation=Token()) as other:
            assert other.descriptor.evidence == first.evidence
            assert other.descriptor.snapshot_id != first.snapshot_id


def test_owner_exit_closes_outstanding_leases(tmp_path):
    reference, _, _ = stored(tmp_path)
    with LinuxAudioInputBoundary(tmp_path) as boundary:
        with boundary.acquire(reference, cancellation=Token()) as verified:
            lease = verified.open_reader()
            reader = lease.__enter__()
        with pytest.raises(AudioInputError): reader.read(1)
        lease.__exit__(None, None, None)


def test_exact_size_duration_and_metadata_profiles(tmp_path):
    reference, path, data = stored(tmp_path, pcm_wave(frames=8, rate=8000), suffix=".mp3")
    # Actual RIFF bytes, not the locator suffix, determine the supported format.
    with LinuxAudioInputBoundary(tmp_path, limits=AudioInputLimits(max_bytes=len(data), max_duration_ms=1)) as boundary:
        with boundary.acquire(reference, cancellation=Token()) as verified:
            assert verified.descriptor.evidence.duration_ms == 1
    path.write_bytes(pcm_wave(frames=9, rate=8000))
    with LinuxAudioInputBoundary(tmp_path, limits=AudioInputLimits(max_duration_ms=1)) as boundary:
        with pytest.raises(AudioInputError) as error:
            with boundary.acquire(reference, cancellation=Token()): pass
        assert error.value.code == Code.AUDIO_TOO_LONG


def test_no_fd_or_named_artifact_leak_on_success_and_failure(tmp_path):
    reference, path, _ = stored(tmp_path)
    before = len(os.listdir("/proc/self/fd"))
    names = set(tmp_path.iterdir())
    with LinuxAudioInputBoundary(tmp_path) as boundary:
        for data in (b"malformed", pcm_wave(), b"", pcm_wave()):
            path.write_bytes(data)
            try:
                with boundary.acquire(reference, cancellation=Token()) as verified:
                    with verified.open_reader() as reader: reader.read(4)
            except AudioInputError as error:
                assert error.code in {Code.UNSUPPORTED_AUDIO, Code.EMPTY_AUDIO}
    assert set(tmp_path.iterdir()) == names
    assert len(os.listdir("/proc/self/fd")) == before


def worker_script(tmp_path, monkeypatch, text):
    path = tmp_path / "synthetic_worker.py"
    path.write_text(text)
    monkeypatch.setattr(implementation, "_WORKER_PATH", path)


@pytest.mark.parametrize("mode", ["deadline", "cancel"])
def test_supervision_stops_uncooperative_worker_and_releases_capacity(tmp_path, monkeypatch, mode):
    reference, _, _ = stored(tmp_path)
    worker_script(tmp_path, monkeypatch,
        "import sys,time,signal\nsys.stdin.buffer.read(4097)\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\nwhile True: time.sleep(1)\n")
    processes = []
    real_popen = subprocess.Popen
    def capture(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(implementation.subprocess, "Popen", capture)
    start = time.monotonic()
    class TimedToken:
        def is_cancelled(self): return mode == "cancel" and time.monotonic()-start > 0.2
    limits = AudioInputLimits(deadline_seconds=0.3 if mode == "deadline" else 3, stop_grace_seconds=0.1)
    before = len(os.listdir("/proc/self/fd"))
    with LinuxAudioInputBoundary(tmp_path, limits=limits) as boundary:
        with pytest.raises(AudioInputError) as error:
            with boundary.acquire(reference, cancellation=TimedToken()): pass
        assert error.value.code == (Code.CANCELLED if mode == "cancel" else Code.DEADLINE_EXCEEDED)
        assert not boundary._busy and not boundary._quarantined
    assert processes and processes[0].poll() is not None
    assert time.monotonic()-start < 3
    assert len(os.listdir("/proc/self/fd")) == before


@pytest.mark.parametrize("output", ["x" * 4097, "not-json", '{"version":1,"version":1,"ok":true}', '{"version":true,"ok":true}', '{"version":1,"ok":false,"code":"private unknown"}'])
def test_worker_protocol_is_bounded_and_strict(tmp_path, monkeypatch, output):
    reference, _, _ = stored(tmp_path)
    worker_script(tmp_path, monkeypatch, "import sys\nsys.stdin.buffer.read(4097)\nsys.stdout.write("+repr(output)+")\n")
    with LinuxAudioInputBoundary(tmp_path) as boundary, pytest.raises(AudioInputError) as error:
        with boundary.acquire(reference, cancellation=Token()): pass
    assert error.value.code == Code.WORKER_FAILED
    assert "private" not in str(error.value)


def test_missing_platform_guarantee_and_allocation_failure_are_closed(tmp_path, monkeypatch):
    reference, _, _ = stored(tmp_path)
    with monkeypatch.context() as scoped:
        scoped.setattr(implementation.sys, "platform", "unsupported")
        with pytest.raises(AudioInputError) as error: LinuxAudioInputBoundary(tmp_path)
        assert error.value.code == Code.PLATFORM_UNSUPPORTED
    with LinuxAudioInputBoundary(tmp_path) as boundary:
        def exhausted(*args): raise OSError(errno.EMFILE, "private sentinel")
        with monkeypatch.context() as scoped:
            scoped.setattr(implementation.os, "memfd_create", exhausted)
            with pytest.raises(AudioInputError) as error:
                with boundary.acquire(reference, cancellation=Token()): pass
            assert error.value.code == Code.RESOURCE_EXHAUSTED
            assert "sentinel" not in str(error.value)
        with boundary.acquire(reference, cancellation=Token()): pass


def test_unreaped_worker_quarantines_capacity(tmp_path):
    boundary = LinuxAudioInputBoundary(tmp_path)
    fake = Mock()
    fake.poll.return_value = None
    fake.wait.side_effect = subprocess.TimeoutExpired("synthetic", 1)
    try:
        with pytest.raises(AudioInputError) as error: boundary._stop(fake)
        assert error.value.code == Code.CLEANUP_FAILED and boundary._quarantined
        reference, _, _ = stored(tmp_path)
        with pytest.raises(AudioInputError):
            with boundary.acquire(reference, cancellation=Token()): pass
    finally:
        # No real child was created by this fault test. Release its root capability.
        boundary.close()


def test_fake_provider_to_existing_bundle_uses_verified_duration(tmp_path):
    from app.domain.transcript_persistence import MachineRevisionContext, build_machine_bundle
    from app.schemas.transcript_segments import TimestampedTranscript, TranscriptSegment
    reference, _, data = stored(tmp_path)
    with LinuxAudioInputBoundary(tmp_path) as boundary:
        with boundary.acquire(reference, cancellation=Token()) as verified:
            with verified.open_reader() as reader:
                assert reader.read(len(data)) == data
                result = TimestampedTranscript(segments=(TranscriptSegment(
                    source_index=0, start_ms=0, end_ms=10, text="synthetic"),), language="en")
            revision = MachineRevisionContext(uuid4(), uuid4(), 1, None, uuid4(), dict(
                provider="fake", package_version="synthetic", model="fake", model_digest=None, configuration={}))
            evidence = verified.descriptor.evidence
            bundle = build_machine_bundle(result, revision=revision, source=evidence)
            assert bundle.payload["audio_duration_ms"] == 10
            assert bundle.payload["timing_status"] == "estimated"
            bad = result.model_copy(update={"segments": (result.segments[0].model_copy(update={"end_ms": 11}),)})
            with pytest.raises(ValueError): build_machine_bundle(bad, revision=revision, source=evidence)


def test_isolated_worker_denies_network_spawn_and_inherited_credentials(tmp_path, monkeypatch):
    reference, _, _ = stored(tmp_path)
    real_path = implementation._WORKER_PATH
    marker = tmp_path / "synthetic-private-marker"
    marker.write_bytes(b"not audio")
    monkeypatch.setenv("DATABASE_URL", "SYNTHETIC_SECRET_SENTINEL")
    worker_script(tmp_path, monkeypatch, f'''
import importlib.util,sys,os,socket,subprocess
spec = importlib.util.spec_from_file_location("verification", {str(real_path)!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
original = module.verify
def verify(*args):
    assert "DATABASE_URL" not in os.environ
    assert not any(name.startswith(("sqlalchemy", "fastapi", "faster_whisper", "av", "app.core")) for name in sys.modules)
    assert sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode
    for fd in os.listdir("/proc/self/fd"):
        try: target = os.readlink("/proc/self/fd/" + fd)
        except OSError: continue
        assert target != {str(marker)!r}
    for attempt in (lambda: socket.socket(), lambda: subprocess.Popen([sys.executable,"-c","pass"]), lambda: os.system("true")):
        try: attempt()
        except module.Failure as error: assert error.code == "WORKER_FAILED"
        else: raise AssertionError("External activity was not denied")
    return original(*args)
module.verify = verify
module.main()
''')
    marker_fd = os.open(marker, os.O_RDONLY)
    os.set_inheritable(marker_fd, True)
    try:
        with LinuxAudioInputBoundary(tmp_path) as boundary:
            with boundary.acquire(reference, cancellation=Token()) as verified:
                assert verified.descriptor.evidence.duration_ms == 10
    finally:
        os.close(marker_fd)


def test_real_worker_address_space_limit_and_safe_error(tmp_path, monkeypatch):
    reference, _, _ = stored(tmp_path)
    real_path = implementation._WORKER_PATH
    worker_script(tmp_path, monkeypatch, f'''
import runpy,sys,json
module=runpy.run_path({str(real_path)!r})
sys.stdin.buffer.read(4097)
module["apply_limits"](dict(cpu_seconds=30,address_space_bytes=33554432,max_fds=64))
try: allocation=bytearray(256*1024*1024)
except MemoryError: print(json.dumps(dict(version=1,ok=False,code="RESOURCE_EXHAUSTED")))
else: raise AssertionError("Memory limit not enforced")
''')
    with LinuxAudioInputBoundary(tmp_path) as boundary, pytest.raises(AudioInputError) as error:
        with boundary.acquire(reference, cancellation=Token()): pass
    assert error.value.code == Code.RESOURCE_EXHAUSTED


def test_real_worker_cpu_limit_terminates_busy_loop(tmp_path, monkeypatch):
    reference, _, _ = stored(tmp_path)
    real_path = implementation._WORKER_PATH
    worker_script(tmp_path, monkeypatch, f'''
import runpy,sys
module=runpy.run_path({str(real_path)!r})
sys.stdin.buffer.read(4097)
module["apply_limits"](dict(cpu_seconds=1,address_space_bytes=134217728,max_fds=64))
while True: pass
''')
    start = time.monotonic()
    with LinuxAudioInputBoundary(tmp_path, limits=AudioInputLimits(deadline_seconds=5)) as boundary:
        with pytest.raises(AudioInputError) as error:
            with boundary.acquire(reference, cancellation=Token()): pass
        # Equal hard/soft CPU limits can yield SIGKILL, whose cause isn't guessed.
        assert error.value.code in {Code.WORKER_FAILED, Code.RESOURCE_EXHAUSTED}
        assert not boundary._quarantined and not boundary._busy
    assert time.monotonic()-start < 5


def test_cleanup_failure_closes_remaining_resources_and_quarantines(tmp_path, monkeypatch):
    reference, _, _ = stored(tmp_path)
    boundary = LinuxAudioInputBoundary(tmp_path)
    acquisition = boundary.acquire(reference, cancellation=Token())
    verified = acquisition.__enter__()
    real_close = os.close
    failed_fd = verified._fd
    def failed_close(fd):
        real_close(fd)
        if fd == failed_fd: raise OSError(errno.EIO, "SYNTHETIC_PRIVATE_DETAIL")
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(implementation.os, "close", failed_close)
            with pytest.raises(AudioInputError) as error: acquisition.__exit__(None, None, None)
            assert error.value.code == Code.CLEANUP_FAILED
            assert "PRIVATE" not in str(error.value)
        assert boundary._quarantined and boundary._busy
        with pytest.raises(AudioInputError):
            with boundary.acquire(reference, cancellation=Token()): pass
    finally:
        # The injected syscall closed the real fd before reporting failure.
        # No uncertain OS resource remains in this simulation.
        boundary._busy = False
        boundary.close()


def test_failed_procfs_capability_never_yields_snapshot(tmp_path, monkeypatch):
    reference, _, _ = stored(tmp_path)
    before = len(os.listdir("/proc/self/fd"))
    with LinuxAudioInputBoundary(tmp_path) as boundary:
        def unavailable(*args): raise AudioInputError(Code.PLATFORM_UNSUPPORTED)
        monkeypatch.setattr(implementation, "open_snapshot_reader", unavailable)
        with pytest.raises(AudioInputError) as error:
            with boundary.acquire(reference, cancellation=Token()): pass
        assert error.value.code == Code.PLATFORM_UNSUPPORTED and not boundary._busy
    assert len(os.listdir("/proc/self/fd")) == before


def test_root_construction_close_failure_does_not_leak_new_child(tmp_path, monkeypatch):
    before = len(os.listdir("/proc/self/fd"))
    real_close, real_open = os.close, os.open
    opened = []
    def capture(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd
    failed = False
    def close_once(fd):
        nonlocal failed
        real_close(fd)
        if not failed:
            failed = True
            raise OSError(errno.EIO, "SYNTHETIC_PRIVATE_DETAIL")
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(implementation.os, "open", capture)
            scoped.setattr(implementation.os, "close", close_once)
            with pytest.raises(AudioInputError) as error: LinuxAudioInputBoundary(tmp_path)
            assert error.value.code == Code.CLEANUP_FAILED
        assert len(os.listdir("/proc/self/fd")) == before
    finally:
        for fd in set(opened):
            try: real_close(fd)
            except OSError: pass
