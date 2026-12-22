"""Isolated stdlib-only worker, invoked by absolute script path with -I -B -S.

The bounded JSON protocol intentionally uses strings rather than importing the
application domain in an isolated interpreter. Never import app settings/models.
"""
import errno
import fcntl
import hashlib
import json
import math
import os
import re
import resource
import stat
import struct
import sys
import time
import wave


class Failure(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def fail(code):
    raise Failure(code)


def deny_external_activity(event, args):
    if event.startswith(("socket.", "subprocess.", "os.exec", "os.spawn", "os.posix_spawn")) or event in {"os.system", "os.fork", "os.forkpty"}:
        fail("WORKER_FAILED")


def fingerprint(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_nlink, info.st_mode, info.st_uid)


def check_root(fd):
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        fail("SOURCE_UNREADABLE")


def measure(stream, byte_length, limits, checkpoint):
    """Strict complete RIFF validation, then count actual bounded PCM reads."""
    if byte_length == 0:
        fail("EMPTY_AUDIO")
    header = stream.read(12)
    if len(header) < 12:
        fail("MALFORMED_AUDIO" if header.startswith(b"RIFF") else "UNSUPPORTED_AUDIO")
    if header[:4] != b"RIFF" or header[8:] != b"WAVE":
        fail("UNSUPPORTED_AUDIO")
    if struct.unpack("<I", header[4:8])[0] + 8 != byte_length:
        fail("MALFORMED_AUDIO")
    position, chunks, metadata = 12, 0, 0
    fmt = None
    data_size = None
    while position < byte_length:
        checkpoint()
        chunks += 1
        if chunks > limits["max_chunks"]:
            fail("MALFORMED_AUDIO")
        raw = stream.read(8)
        if len(raw) != 8:
            fail("MALFORMED_AUDIO")
        tag, size = struct.unpack("<4sI", raw)
        end = position + 8 + size + size % 2
        if end > byte_length:
            fail("MALFORMED_AUDIO")
        if tag == b"fmt ":
            if fmt is not None or data_size is not None:
                fail("MALFORMED_AUDIO")
            if size < 16:
                fail("MALFORMED_AUDIO")
            raw_fmt = stream.read(16)
            if len(raw_fmt) != 16:
                fail("MALFORMED_AUDIO")
            encoding, channels, rate, byte_rate, align, bits = struct.unpack("<HHIIHH", raw_fmt)
            if encoding != 1 or size != 16 or channels not in (1, 2) or bits not in (8, 16, 24, 32) or not 8000 <= rate <= 192000:
                fail("UNSUPPORTED_AUDIO")
            width = bits // 8
            if align != channels * width or byte_rate != rate * align:
                fail("MALFORMED_AUDIO")
            fmt = channels, rate, width, align
        elif tag == b"data":
            if fmt is None or data_size is not None or size % fmt[3]:
                fail("MALFORMED_AUDIO")
            data_size = size
            stream.seek(size, os.SEEK_CUR)
        elif tag in (b"JUNK", b"LIST", b"bext"):
            metadata += size
            if metadata > limits["max_metadata_bytes"]:
                fail("MALFORMED_AUDIO")
            stream.seek(size, os.SEEK_CUR)
        else:
            fail("UNSUPPORTED_AUDIO")
        if size % 2 and stream.read(1) != b"\0":
            fail("MALFORMED_AUDIO")
        position = end
    if position != byte_length or fmt is None or data_size is None:
        fail("MALFORMED_AUDIO")
    if not data_size:
        fail("EMPTY_AUDIO")
    stream.seek(0)
    channels, rate, width, align = fmt
    frames = 0
    try:
        with wave.open(stream, "rb") as audio:
            if (audio.getnchannels(), audio.getframerate(), audio.getsampwidth(), audio.getcomptype()) != (channels, rate, width, "NONE"):
                fail("MALFORMED_AUDIO")
            count = min(8192, limits["buffer_bytes"] // align)
            while True:
                checkpoint()
                block = audio.readframes(count)
                if not block:
                    break
                if len(block) % align:
                    fail("MALFORMED_AUDIO")
                frames += len(block) // align
                if frames * 1000 > limits["max_duration_ms"] * rate:
                    fail("AUDIO_TOO_LONG")
            if frames != audio.getnframes() or frames * align != data_size:
                fail("MALFORMED_AUDIO")
    except (wave.Error, EOFError, struct.error):
        fail("MALFORMED_AUDIO")
    return dict(sample_frames=frames, sample_rate_hz=rate, channels=channels, sample_width_bytes=width)


def stream_hash(fd, limits, checkpoint, destination=None):
    digest, total = hashlib.sha256(), 0
    while True:
        checkpoint()
        try:
            block = os.read(fd, min(limits["buffer_bytes"], limits["max_bytes"] + 1 - total))
        except InterruptedError:
            continue
        if not block:
            return digest.hexdigest(), total
        total += len(block)
        if total > limits["max_bytes"]:
            fail("INPUT_TOO_LARGE")
        digest.update(block)
        if destination is not None:
            view = memoryview(block)
            while view:
                checkpoint()
                try:
                    written = os.write(destination, view)
                except InterruptedError:
                    continue
                if written <= 0:
                    fail("RESOURCE_EXHAUSTED")
                view = view[written:]


def verify(root_fd, snapshot_fd, basename, limits, checkpoint):
    check_root(root_fd)
    source = os.open(basename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=root_fd)
    try:
        before = os.fstat(source)
        if not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid() or before.st_nlink != 1 or before.st_mode & 0o022:
            fail("SOURCE_UNREADABLE")
        if before.st_size == 0:
            fail("EMPTY_AUDIO")
        if before.st_size > limits["max_bytes"]:
            fail("INPUT_TOO_LARGE")
        copied = stream_hash(source, limits, checkpoint, snapshot_fd)
        if copied[1] != before.st_size:
            fail("SOURCE_CHANGED")
        os.lseek(source, 0, os.SEEK_SET)
        confirmed = stream_hash(source, limits, checkpoint)
        if copied != confirmed or fingerprint(before) != fingerprint(os.fstat(source)):
            fail("SOURCE_CHANGED")
        try:
            after_path = os.stat(basename, dir_fd=root_fd, follow_symlinks=False)
        except OSError:
            fail("SOURCE_CHANGED")
        if fingerprint(before) != fingerprint(after_path):
            fail("SOURCE_CHANGED")
        check_root(root_fd)
    finally:
        try:
            os.close(source)
        except OSError:
            fail("CLEANUP_FAILED")
    seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
    try:
        fcntl.fcntl(snapshot_fd, fcntl.F_ADD_SEALS, seals)
        if fcntl.fcntl(snapshot_fd, fcntl.F_GET_SEALS) & seals != seals:
            fail("PLATFORM_UNSUPPORTED")
    except OSError:
        fail("PLATFORM_UNSUPPORTED")
    os.lseek(snapshot_fd, 0, os.SEEK_SET)
    if stream_hash(snapshot_fd, limits, checkpoint) != copied:
        fail("SNAPSHOT_INVALID")
    os.lseek(snapshot_fd, 0, os.SEEK_SET)
    with os.fdopen(os.dup(snapshot_fd), "rb", buffering=0) as audio:
        measured = measure(audio, copied[1], limits, checkpoint)
    return dict(sha256=copied[0], byte_length=copied[1], **measured)


def apply_limits(limits):
    for kind, value in (
        (resource.RLIMIT_CORE, 0), (resource.RLIMIT_CPU, limits["cpu_seconds"]),
        (resource.RLIMIT_AS, limits["address_space_bytes"]), (resource.RLIMIT_NOFILE, limits["max_fds"]),
    ):
        current = resource.getrlimit(kind)[1]
        cap = value if current == resource.RLIM_INFINITY else min(value, current)
        resource.setrlimit(kind, (cap, cap))


def parse_request(raw):
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                fail("WORKER_FAILED")
            result[key] = value
        return result
    request = json.loads(raw, object_pairs_hook=object_pairs)
    if not isinstance(request, dict) or set(request) != {"version", "root_fd", "snapshot_fd", "basename", "limits", "deadline"}:
        fail("WORKER_FAILED")
    if type(request["version"]) is not int or request["version"] != 1:
        fail("WORKER_FAILED")
    if any(type(request[key]) is not int or request[key] < 3 for key in ("root_fd", "snapshot_fd")) or request["root_fd"] == request["snapshot_fd"]:
        fail("WORKER_FAILED")
    basename = request["basename"]
    if not isinstance(basename, str) or re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\.(wav|mp3|m4a|flac)", basename) is None:
        fail("INVALID_REFERENCE")
    bounds = dict(max_bytes=(1, 104857600), max_duration_ms=(1, 1800000),
        max_metadata_bytes=(0, 1048576), max_chunks=(2, 128), buffer_bytes=(8, 65536),
        cpu_seconds=(1, 30), address_space_bytes=(33554432, 134217728), max_fds=(16, 64))
    limits = request["limits"]
    if not isinstance(limits, dict) or set(limits) != set(bounds):
        fail("WORKER_FAILED")
    for key, (minimum, maximum) in bounds.items():
        if type(limits[key]) is not int or not minimum <= limits[key] <= maximum:
            fail("WORKER_FAILED")
    deadline = request["deadline"]
    if type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline > time.monotonic() + 60:
        fail("WORKER_FAILED")
    return request


def main():
    try:
        apply_limits(dict(cpu_seconds=30, address_space_bytes=134217728, max_fds=64))
        sys.addaudithook(deny_external_activity)
        raw = sys.stdin.buffer.read(4097)
        if len(raw) > 4096:
            fail("WORKER_FAILED")
        request = parse_request(raw)
        apply_limits(request["limits"])
        def checkpoint():
            if time.monotonic() >= request["deadline"]:
                fail("DEADLINE_EXCEEDED")
        checkpoint()
        result = dict(version=1, ok=True, **verify(request["root_fd"], request["snapshot_fd"],
            request["basename"], request["limits"], checkpoint))
    except Failure as error:
        result = dict(version=1, ok=False, code=error.code)
    except OSError as error:
        code = "SOURCE_MISSING" if error.errno == errno.ENOENT else "SOURCE_UNREADABLE"
        if error.errno in (errno.ENOMEM, errno.ENOSPC, errno.EMFILE, errno.ENFILE, errno.EFBIG):
            code = "RESOURCE_EXHAUSTED"
        result = dict(version=1, ok=False, code=code)
    except MemoryError:
        result = dict(version=1, ok=False, code="RESOURCE_EXHAUSTED")
    except Exception:
        result = dict(version=1, ok=False, code="WORKER_FAILED")
    sys.stdout.write(json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
