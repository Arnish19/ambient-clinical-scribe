"""Local Linux retained sources. No deletion, DB access or V1-path fallback.

The root must be provisioned separately. Preparation owns a sidecar flock until
its context exits, which MUST be after registration commit/rollback is known.
On failure objects remain unregistered. Cleanup/GC is disabled pending governance.
"""
from contextlib import contextmanager
import hashlib
import os
import stat
import time
from threading import RLock

try:
    import fcntl
except ImportError:
    fcntl = None

from app.domain.audio_input import AudioBinding, TrustedAudioRef, AudioInputError, AudioInputErrorCode
from app.domain.processing_intent import SourceManifest, IntentRejected, checked_policy
from app.services.audio.verified_input import LinuxAudioInputBoundary, open_root, required_seals


def reject():
    raise IntentRejected("UNAVAILABLE") from None


def regular(fd, mode):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != mode):
        reject()
    return info.st_dev, info.st_ino, info.st_size


class PreparedSource:
    """Live retention proof. Never serialized, logged or used as a user DTO."""
    def __init__(self, manifest, root_fd, lock_fd, file_identity):
        self.manifest = manifest
        self._root_fd, self._lock_fd, self._identity = root_fd, lock_fd, file_identity
        self._open = True

    def require_open(self):
        if not self._open:
            raise IntentRejected("SOURCE_MISMATCH")
        try:
            regular(self._lock_fd, 0o600)
            info = os.stat(str(self.manifest.id) + ".wav", dir_fd=self._root_fd, follow_symlinks=False)
            if (info.st_dev, info.st_ino, info.st_size) != self._identity or not stat.S_ISREG(info.st_mode):
                reject()
        except OSError:
            reject()

    def __getstate__(self):
        raise TypeError("Live retained-source proofs cannot be serialized.")


class RetainedSourceStore:
    def __init__(self, root, *, require_storage_policy):
        # A checked pathname is not retention/backup/quota governance. No default
        # production admission policy is installed by this foundation.
        if not callable(require_storage_policy):
            raise IntentRejected("POLICY_REQUIRED")
        self._require_storage_policy = require_storage_policy
        self._state_lock = RLock()
        self._root_fd, self._closed = None, False
        self._quarantined, self._stranded_boundary = False, None
        self._active = 0
        self._root = os.fspath(root)
        try:
            required_seals()
            self._root_fd = open_root(root)
            if stat.S_IMODE(os.fstat(self._root_fd).st_mode) != 0o700:
                reject()
        except BaseException:
            if self._root_fd is not None:
                os.close(self._root_fd)
                self._root_fd = None
            raise IntentRejected("UNAVAILABLE") from None

    def __enter__(self):
        self._check()
        return self

    def __exit__(self, *args):
        self.close()

    def _check(self):
        if self._quarantined:
            raise IntentRejected("QUARANTINED")
        if self._closed:
            reject()
        info = os.fstat(self._root_fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            reject()

    def close(self):
        with self._state_lock:
            if self._closed:
                if self._quarantined:
                    raise IntentRejected("QUARANTINED")
                return
            if self._active:
                raise IntentRejected("QUARANTINED")
            self._closed = True
        try:
            os.close(self._root_fd)
        except OSError:
            self._quarantined = True
        if self._quarantined:
            raise IntentRejected("QUARANTINED") from None

    def checkpoint(self, cancellation, deadline):
        try:
            value = cancellation.is_cancelled()
        except Exception:
            raise AudioInputError(AudioInputErrorCode.INVALID_REFERENCE) from None
        if type(value) is not bool:
            raise AudioInputError(AudioInputErrorCode.INVALID_REFERENCE)
        if value:
            raise AudioInputError(AudioInputErrorCode.CANCELLED)
        if time.monotonic() >= deadline:
            raise AudioInputError(AudioInputErrorCode.DEADLINE_EXCEEDED)

    @contextmanager
    def prepare(self, verified, source_id, consultation_id, *, cancellation):
        with self._operation(), self._prepare(verified, source_id, consultation_id, cancellation=cancellation) as prepared:
            yield prepared

    @contextmanager
    def _operation(self):
        with self._state_lock:
            self._check()
            if self._active:
                raise IntentRejected("NOT_ELIGIBLE")
            self._active = 1
        try:
            yield
        finally:
            with self._state_lock:
                self._active = 0

    @contextmanager
    def _prepare(self, verified, source_id, consultation_id, *, cancellation):
        """Bounded exact-byte copy, exclusively created; no compensation deletes."""
        self._check()
        descriptor = verified.descriptor
        chunk_bytes = verified.reader_chunk_bytes
        if type(chunk_bytes) is not int or not 8 <= chunk_bytes <= 65536:
            raise IntentRejected("SOURCE_MISMATCH")
        manifest = SourceManifest(source_id, consultation_id, descriptor.evidence.audio_id, descriptor)
        checked_policy(self._require_storage_policy, manifest)
        deadline = time.monotonic() + 60
        self.checkpoint(cancellation, deadline)
        lock_fd, fd, prepared = None, None, None
        try:
            verified.revalidate()
            flags = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
            lock_fd = os.open(str(source_id) + ".lock", flags | os.O_RDWR, 0o600, dir_fd=self._root_fd)
            regular(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fd = os.open(str(source_id) + ".wav", flags | os.O_WRONLY, 0o600, dir_fd=self._root_fd)
            regular(fd, 0o600)
            copied, digest = 0, hashlib.sha256()
            with verified.open_reader() as reader:
                while True:
                    self.checkpoint(cancellation, deadline)
                    block = reader.read(chunk_bytes)
                    if not block:
                        break
                    copied += len(block)
                    if copied > descriptor.evidence.byte_length or copied > 104857600:
                        raise IntentRejected("SOURCE_MISMATCH")
                    digest.update(block)
                    view = memoryview(block)
                    while view:
                        self.checkpoint(cancellation, deadline)
                        count = os.write(fd, view)
                        if count <= 0:
                            reject()
                        view = view[count:]
            verified.revalidate()
            if copied != descriptor.evidence.byte_length or digest.hexdigest() != descriptor.evidence.sha256:
                raise IntentRejected("SOURCE_MISMATCH")
            os.fchmod(fd, 0o400)
            identity = regular(fd, 0o400)
            os.fsync(fd)
            closing, fd = fd, None
            try:
                os.close(closing)
            except OSError:
                self._quarantined = True
                raise IntentRejected("QUARANTINED") from None
            os.fsync(self._root_fd)
            self.checkpoint(cancellation, deadline)
            prepared = PreparedSource(manifest, self._root_fd, lock_fd, identity)
            prepared.require_open()
            yield prepared
        except OSError:
            reject()
        except AudioInputError as error:
            if error.code == AudioInputErrorCode.CLEANUP_FAILED:
                self._quarantined = True
            raise
        finally:
            if prepared is not None:
                prepared._open = False
            failed = False
            for closing in (fd, lock_fd):
                if closing is not None:
                    try:
                        os.close(closing)
                    except OSError:
                        failed = True
            if failed:
                self._quarantined = True
                raise IntentRejected("QUARANTINED") from None

    @contextmanager
    def reuse(self, registered, *, cancellation):
        with self._operation(), self._reuse(registered, cancellation=cancellation) as prepared:
            yield prepared

    @contextmanager
    def _reuse(self, registered, *, cancellation):
        """Fresh verification + live sidecar proof for another intent, no recopy."""
        self._check()
        registered.__post_init__()
        checked_policy(self._require_storage_policy, registered)
        lock_fd, prepared = None, None
        try:
            lock_fd = os.open(str(registered.id) + '.lock', os.O_RDWR | os.O_NOFOLLOW |
                os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=self._root_fd)
            regular(lock_fd, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self._acquire(registered, cancellation=cancellation) as verified:
                info = os.stat(str(registered.id) + '.wav', dir_fd=self._root_fd, follow_symlinks=False)
                manifest = SourceManifest(registered.id, registered.consultation_id,
                                          registered.audio_id, verified.descriptor)
                prepared = PreparedSource(manifest, self._root_fd, lock_fd,
                    (info.st_dev, info.st_ino, info.st_size))
                prepared.require_open()
                yield prepared
        except OSError:
            reject()
        finally:
            if prepared is not None:
                prepared._open = False
            if lock_fd is not None:
                try:
                    os.close(lock_fd)
                except OSError:
                    self._quarantined = True
                    raise IntentRejected("QUARANTINED") from None

    @contextmanager
    def acquire(self, registered, *, cancellation):
        with self._operation(), self._acquire(registered, cancellation=cancellation) as verified:
            yield verified

    @contextmanager
    def _acquire(self, registered, *, cancellation):
        """Reopen only UUID-derived retained bytes; B3 rehashes/remeasures/seals."""
        self._check()
        if not isinstance(registered, SourceManifest):
            raise IntentRejected("SOURCE_MISMATCH")
        registered.__post_init__()
        checked_policy(self._require_storage_policy, registered)
        name = str(registered.id) + ".wav"
        boundary = None
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=self._root_fd)
            try:
                regular(fd, 0o400)
            finally:
                try:
                    os.close(fd)
                except OSError:
                    self._quarantined = True
                    raise IntentRejected("QUARANTINED") from None
            e = registered.descriptor.evidence
            reference = TrustedAudioRef(e.audio_id, name, AudioBinding(e.audio_id, e.sha256, e.byte_length, e.binding_origin))
            with LinuxAudioInputBoundary(self._root) as boundary:
                # Refuse configuration-root substitution, even if replacement
                # happens to contain equal bytes. Boundary owns its own root fd.
                a, b = os.fstat(self._root_fd), os.fstat(boundary._root_fd)
                if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
                    reject()
                with boundary.acquire(reference, cancellation=cancellation) as verified:
                    measured = SourceManifest(registered.id, registered.consultation_id,
                        registered.audio_id, verified.descriptor)
                    if measured.measurement() != registered.measurement():
                        raise IntentRejected("SOURCE_MISMATCH")
                    yield verified
        except OSError:
            reject()
        except AudioInputError as error:
            if error.code == AudioInputErrorCode.CLEANUP_FAILED:
                self._quarantined = True
                self._stranded_boundary = boundary
            raise

    def delete(self, *args, **kwargs):
        """Registered deletion AND orphan GC disabled pending governance gates."""
        raise IntentRejected("POLICY_REQUIRED")
