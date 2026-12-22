"""Linux-only verified input. Independent of V1, database, settings and providers."""
from contextlib import contextmanager
from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import selectors
import signal
import stat
import subprocess
import sys
from threading import Lock, RLock
import time
from uuid import uuid4

try:
    import fcntl
except ImportError:  # Import remains safe on unsupported hosts; construction fails closed.
    fcntl = None

from app.domain.audio_input import (
    AudioDescriptor, AudioInputError, AudioInputErrorCode as Code,
    AudioInputLimits, TrustedAudioRef,
)
from app.domain.transcript_persistence import VerifiedAudioEvidence

_WORKER_PATH = Path(__file__).with_name("_verification_worker.py")


def reject(code):
    raise AudioInputError(code) from None


def os_error(error, default):
    return Code.RESOURCE_EXHAUSTED if error.errno in {
        errno.ENOMEM, errno.EMFILE, errno.ENFILE, errno.ENOSPC, errno.EFBIG,
    } else default


def required_seals():
    if sys.platform != "linux" or fcntl is None or any(not hasattr(os, name) for name in (
        "memfd_create", "MFD_ALLOW_SEALING", "MFD_CLOEXEC", "O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK",
    )) or any(not hasattr(fcntl, name) for name in (
        "F_ADD_SEALS", "F_GET_SEALS", "F_SEAL_WRITE", "F_SEAL_GROW", "F_SEAL_SHRINK", "F_SEAL_SEAL",
    )):
        reject(Code.PLATFORM_UNSUPPORTED)
    return fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL


def open_root(root):
    try:
        path = os.fspath(root)
        if not isinstance(path, str) or not path.startswith("/") or "\0" in path:
            reject(Code.INVALID_REFERENCE)
        parts = path.split("/")[1:]
        if not parts or any(part in {"", ".", ".."} for part in parts):
            reject(Code.INVALID_REFERENCE)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open("/", flags)
        try:
            for part in parts:
                ancestor = os.fstat(fd)
                if ancestor.st_uid not in (0, os.geteuid()) or (
                    ancestor.st_mode & 0o022 and not (ancestor.st_uid == 0 and ancestor.st_mode & stat.S_ISVTX)
                ):
                    reject(Code.SOURCE_UNREADABLE)
                child = os.open(part, flags, dir_fd=fd)
                previous, fd = fd, child
                try:
                    os.close(previous)
                except OSError:
                    reject(Code.CLEANUP_FAILED)
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() or info.st_mode & 0o022:
                reject(Code.SOURCE_UNREADABLE)
            return fd
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                reject(Code.CLEANUP_FAILED)
            raise
    except OSError as error:
        reject(os_error(error, Code.SOURCE_UNREADABLE))
    except (TypeError, ValueError) as error:
        if isinstance(error, AudioInputError):
            raise
        reject(Code.INVALID_REFERENCE)


def snapshot_identity(fd):
    try:
        info = os.fstat(fd)
    except OSError:
        reject(Code.SNAPSHOT_INVALID)
    return info.st_dev, info.st_ino, info.st_size


def check_snapshot(fd, identity, seals):
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or snapshot_identity(fd) != identity or fcntl.fcntl(fd, fcntl.F_GET_SEALS) & seals != seals:
            reject(Code.SNAPSHOT_INVALID)
    except OSError:
        reject(Code.SNAPSHOT_INVALID)


def open_snapshot_reader(fd, identity, seals):
    check_snapshot(fd, identity, seals)
    try:
        reader = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_CLOEXEC)
    except OSError as error:
        reject(os_error(error, Code.PLATFORM_UNSUPPORTED))
    try:
        check_snapshot(reader, identity, seals)
        if fcntl.fcntl(reader, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDONLY:
            reject(Code.SNAPSHOT_INVALID)
        return reader
    except BaseException:
        try:
            os.close(reader)
        except OSError:
            reject(Code.CLEANUP_FAILED)
        raise


class _Reader:
    def __init__(self, owner, fd):
        self._owner, self._fd = owner, fd

    def _check(self):
        if self._fd is None:
            reject(Code.SNAPSHOT_CLOSED)
        self._owner.revalidate()

    def read(self, size=-1):
        with self._owner._lock:
            self._check()
            if type(size) is not int or not 0 <= size <= self._owner._buffer_bytes:
                reject(Code.INVALID_REFERENCE)
            try:
                return os.read(self._fd, size)
            except OSError:
                reject(Code.SNAPSHOT_INVALID)

    def seek(self, offset, whence=0):
        with self._owner._lock:
            self._check()
            if type(offset) is not int or type(whence) is not int or whence not in (0, 1, 2):
                reject(Code.INVALID_REFERENCE)
            try:
                base = 0 if whence == 0 else (os.lseek(self._fd, 0, os.SEEK_CUR) if whence == 1 else self._owner._identity[2])
                target = base + offset
                if not 0 <= target <= self._owner._identity[2]:
                    reject(Code.INVALID_REFERENCE)
                return os.lseek(self._fd, target, os.SEEK_SET)
            except OSError:
                reject(Code.SNAPSHOT_INVALID)

    def tell(self):
        return self.seek(0, 1)

    def _close(self):
        if self._fd is not None:
            fd, self._fd = self._fd, None
            try:
                os.close(fd)
            except OSError:
                self._owner._cleanup_failed = True
                reject(Code.CLEANUP_FAILED)


class _Snapshot:
    def __init__(self, fd, descriptor, limits, seals):
        self._fd, self._descriptor = fd, descriptor
        self._identity, self._seals = snapshot_identity(fd), seals
        self._lock, self._readers = RLock(), set()
        self._max_readers, self._buffer_bytes = limits.max_readers, limits.buffer_bytes
        self._closed = self._cleanup_failed = False

    @property
    def reader_chunk_bytes(self):
        with self._lock:
            if self._closed:
                reject(Code.SNAPSHOT_CLOSED)
            return self._buffer_bytes

    @property
    def descriptor(self):
        with self._lock:
            if self._closed:
                reject(Code.SNAPSHOT_CLOSED)
            return self._descriptor

    def revalidate(self):
        with self._lock:
            if self._closed:
                reject(Code.SNAPSHOT_CLOSED)
            check_snapshot(self._fd, self._identity, self._seals)

    @contextmanager
    def open_reader(self):
        with self._lock:
            self.revalidate()
            if len(self._readers) >= self._max_readers:
                reject(Code.CAPACITY_EXCEEDED)
            reader = _Reader(self, open_snapshot_reader(self._fd, self._identity, self._seals))
            self._readers.add(reader)
        try:
            yield reader
        finally:
            with self._lock:
                self._readers.discard(reader)
                reader._close()

    def close(self):
        with self._lock:
            if self._closed:
                if self._cleanup_failed:
                    reject(Code.CLEANUP_FAILED)
                return
            self._closed = True
            for reader in tuple(self._readers):
                try:
                    reader._close()
                except AudioInputError:
                    self._cleanup_failed = True
            self._readers.clear()
            try:
                os.close(self._fd)
            except OSError:
                self._cleanup_failed = True
            if self._cleanup_failed:
                reject(Code.CLEANUP_FAILED)


def decode_receipt(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                reject(Code.WORKER_FAILED)
            result[key] = value
        return result
    try:
        result = json.loads(raw, object_pairs_hook=pairs)
        if not isinstance(result, dict) or type(result.get("version")) is not int or result["version"] != 1 or type(result.get("ok")) is not bool:
            reject(Code.WORKER_FAILED)
        if result["ok"] is False:
            if set(result) != {"version", "ok", "code"}:
                reject(Code.WORKER_FAILED)
            code = Code(result["code"])
            reject(code)
        if set(result) != {"version", "ok", "sha256", "byte_length", "sample_frames", "sample_rate_hz", "channels", "sample_width_bytes"}:
            reject(Code.WORKER_FAILED)
        return result
    except AudioInputError:
        raise
    except (ValueError, TypeError, RecursionError):
        reject(Code.WORKER_FAILED)


class LinuxAudioInputBoundary:
    def __init__(self, root, *, limits=None):
        self._seals = required_seals()
        if limits is not None and not isinstance(limits, AudioInputLimits):
            reject(Code.INVALID_REFERENCE)
        self._limits = replace(limits) if limits is not None else AudioInputLimits()
        self._state_lock = Lock()
        self._busy = self._closed = self._quarantined = False
        self._stranded = None
        self._root_fd = open_root(root)

    def __enter__(self):
        if self._closed:
            reject(Code.SNAPSHOT_CLOSED)
        return self

    def __exit__(self, *args):
        self.close()

    def close(self):
        with self._state_lock:
            if self._closed:
                return
            if self._busy:
                reject(Code.CLEANUP_FAILED if self._quarantined else Code.CAPACITY_EXCEEDED)
            self._closed = True
            try:
                os.close(self._root_fd)
            except OSError:
                self._quarantined = True
                reject(Code.CLEANUP_FAILED)

    def _checkpoint(self, cancellation, deadline):
        try:
            cancelled = cancellation.is_cancelled()
        except Exception:
            reject(Code.INVALID_REFERENCE)
        if type(cancelled) is not bool:
            reject(Code.INVALID_REFERENCE)
        if cancelled:
            reject(Code.CANCELLED)
        if time.monotonic() >= deadline:
            reject(Code.DEADLINE_EXCEEDED)

    def _stop(self, process):
        try:
            if process.poll() is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass  # It exited between poll and signal; still reap it below.
            try:
                process.wait(timeout=self._limits.stop_grace_seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=self._limits.stop_grace_seconds)
        except (OSError, subprocess.TimeoutExpired):
            self._quarantined = True
            self._stranded = process
            reject(Code.CLEANUP_FAILED)

    def _run_worker(self, fd, reference, cancellation, deadline):
        command = dict(version=1, root_fd=self._root_fd, snapshot_fd=fd,
            basename=reference.stored_basename, limits=self._limits.worker_limits(), deadline=deadline)
        pending = json.dumps(command, separators=(",", ":")).encode("ascii")
        if len(pending) > 4096:
            reject(Code.WORKER_FAILED)
        try:
            process = subprocess.Popen([sys.executable, "-I", "-B", "-S", str(_WORKER_PATH)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                close_fds=True, pass_fds=(self._root_fd, fd), env={"LC_ALL": "C", "LANG": "C"})
        except OSError as error:
            reject(os_error(error, Code.WORKER_FAILED))
        output = bytearray()
        try:
            with selectors.DefaultSelector() as selector:
                os.set_blocking(process.stdin.fileno(), False)
                os.set_blocking(process.stdout.fileno(), False)
                selector.register(process.stdin, selectors.EVENT_WRITE)
                selector.register(process.stdout, selectors.EVENT_READ)
                while selector.get_map() or process.poll() is None:
                    self._checkpoint(cancellation, deadline)
                    for key, event in selector.select(min(self._limits.poll_seconds, max(0, deadline-time.monotonic()))):
                        if key.fileobj is process.stdin:
                            try:
                                count = os.write(process.stdin.fileno(), pending)
                            except BrokenPipeError:
                                reject(Code.WORKER_FAILED)
                            pending = pending[count:]
                            if not pending:
                                selector.unregister(process.stdin)
                                process.stdin.close()
                        else:
                            block = os.read(process.stdout.fileno(), 4097-len(output))
                            if not block:
                                selector.unregister(process.stdout)
                            else:
                                output.extend(block)
                                if len(output) > 4096:
                                    reject(Code.WORKER_FAILED)
                if process.returncode != 0:
                    reject(Code.RESOURCE_EXHAUSTED if process.returncode == -signal.SIGXCPU else Code.WORKER_FAILED)
            self._checkpoint(cancellation, deadline)
            return decode_receipt(output)
        except OSError as error:
            reject(os_error(error, Code.WORKER_FAILED))
        finally:
            try:
                self._stop(process)
            finally:
                try:
                    process.stdin.close()
                    process.stdout.close()
                except OSError:
                    self._quarantined = True
                    reject(Code.CLEANUP_FAILED)

    def _descriptor(self, receipt, reference, fd):
        try:
            evidence = VerifiedAudioEvidence(reference.audio_id, receipt["sha256"], receipt["byte_length"],
                reference.pinned_binding.binding_origin if reference.pinned_binding else "snapshot-sha256-v1",
                1, "pcm-wave-frames-v1")
            rate, frames = receipt["sample_rate_hz"], receipt["sample_frames"]
            if type(rate) is not int or type(frames) is not int or rate < 8000 or frames < 1:
                reject(Code.WORKER_FAILED)
            evidence = replace(evidence, duration_ms=(frames*1000+rate-1)//rate)
            result = AudioDescriptor(uuid4(), evidence, "riff-pcm-v1", rate,
                                    receipt["channels"], receipt["sample_width_bytes"], frames)
        except (ValueError, TypeError, KeyError):
            reject(Code.WORKER_FAILED)
        if evidence.byte_length > self._limits.max_bytes or frames*1000 > self._limits.max_duration_ms*rate:
            reject(Code.WORKER_FAILED)
        if evidence.byte_length != snapshot_identity(fd)[2]:
            reject(Code.SNAPSHOT_INVALID)
        binding = reference.pinned_binding
        if binding is not None and (binding.sha256 != evidence.sha256 or binding.byte_length != evidence.byte_length):
            reject(Code.SOURCE_BINDING_MISMATCH)
        return result

    @contextmanager
    def acquire(self, reference, *, cancellation):
        deadline = time.monotonic() + self._limits.deadline_seconds
        self._checkpoint(cancellation, deadline)
        if not isinstance(reference, TrustedAudioRef):
            reject(Code.INVALID_REFERENCE)
        replace(reference)
        with self._state_lock:
            if self._closed:
                reject(Code.SNAPSHOT_CLOSED)
            if self._busy or self._quarantined:
                reject(Code.CAPACITY_EXCEEDED)
            self._busy = True  # Charge the full cap through worker and snapshot lifetime.
        fd, snapshot = None, None
        try:
            try:
                fd = os.memfd_create("acs-audio-snapshot", os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC)
                os.fchmod(fd, 0o400)
            except OSError as error:
                reject(os_error(error, Code.PLATFORM_UNSUPPORTED))
            except MemoryError:
                reject(Code.RESOURCE_EXHAUSTED)
            receipt = self._run_worker(fd, reference, cancellation, deadline)
            descriptor = self._descriptor(receipt, reference, fd)
            identity = snapshot_identity(fd)
            reader = open_snapshot_reader(fd, identity, self._seals)
            try:
                os.close(reader)  # Prove procfs capability before yielding.
            except OSError:
                self._quarantined = True
                reject(Code.CLEANUP_FAILED)
            self._checkpoint(cancellation, deadline)
            snapshot = _Snapshot(fd, descriptor, self._limits, self._seals)
            yield snapshot
        finally:
            try:
                if snapshot is not None:
                    snapshot.close()
                elif fd is not None:
                    os.close(fd)
            except (OSError, AudioInputError):
                self._quarantined = True
                reject(Code.CLEANUP_FAILED)
            finally:
                with self._state_lock:
                    if not self._quarantined:
                        self._busy = False
