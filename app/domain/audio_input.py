"""Pure verified-input contracts. References are trusted selections, not authorization."""
from contextlib import AbstractContextManager
from dataclasses import dataclass, fields
from enum import StrEnum
import math
import re
from typing import Protocol
from uuid import UUID

from app.domain.transcript_persistence import VerifiedAudioEvidence


class AudioInputErrorCode(StrEnum):
    INVALID_REFERENCE = "INVALID_REFERENCE"
    SOURCE_MISSING = "SOURCE_MISSING"
    SOURCE_UNREADABLE = "SOURCE_UNREADABLE"
    SOURCE_CHANGED = "SOURCE_CHANGED"
    SOURCE_BINDING_MISMATCH = "SOURCE_BINDING_MISMATCH"
    EMPTY_AUDIO = "EMPTY_AUDIO"
    MALFORMED_AUDIO = "MALFORMED_AUDIO"
    UNSUPPORTED_AUDIO = "UNSUPPORTED_AUDIO"
    INPUT_TOO_LARGE = "INPUT_TOO_LARGE"
    AUDIO_TOO_LONG = "AUDIO_TOO_LONG"
    CAPACITY_EXCEEDED = "CAPACITY_EXCEEDED"
    CANCELLED = "CANCELLED"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
    RESOURCE_EXHAUSTED = "RESOURCE_EXHAUSTED"
    WORKER_FAILED = "WORKER_FAILED"
    PLATFORM_UNSUPPORTED = "PLATFORM_UNSUPPORTED"
    SNAPSHOT_CLOSED = "SNAPSHOT_CLOSED"
    SNAPSHOT_INVALID = "SNAPSHOT_INVALID"
    CLEANUP_FAILED = "CLEANUP_FAILED"


class AudioInputError(ValueError):
    def __init__(self, code: AudioInputErrorCode):
        self.code = AudioInputErrorCode(code)
        super().__init__("Audio input rejected: " + self.code.value)


def require(condition):
    if not condition:
        raise AudioInputError(AudioInputErrorCode.INVALID_REFERENCE)


def bounded_int(value, minimum, maximum):
    require(type(value) is int and minimum <= value <= maximum)


@dataclass(frozen=True)
class AudioBinding:
    audio_id: UUID
    sha256: str
    byte_length: int
    binding_origin: str

    def __post_init__(self):
        require(isinstance(self.audio_id, UUID))
        require(isinstance(self.sha256, str) and re.fullmatch(r"[0-9a-f]{64}", self.sha256) is not None)
        bounded_int(self.byte_length, 1, 2**63 - 1)
        require(isinstance(self.binding_origin, str) and
                re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", self.binding_origin) is not None)


@dataclass(frozen=True)
class TrustedAudioRef:
    audio_id: UUID
    stored_basename: str
    pinned_binding: AudioBinding | None = None

    def __post_init__(self):
        require(isinstance(self.audio_id, UUID))
        require(isinstance(self.stored_basename, str) and re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\.(wav|mp3|m4a|flac)",
            self.stored_basename) is not None)
        if self.pinned_binding is not None:
            require(isinstance(self.pinned_binding, AudioBinding))
            self.pinned_binding.__post_init__()
            require(self.pinned_binding.audio_id == self.audio_id)


@dataclass(frozen=True)
class AudioInputLimits:
    max_bytes: int = 100 * 1024 * 1024
    max_duration_ms: int = 1_800_000
    max_metadata_bytes: int = 1024 * 1024
    max_chunks: int = 128
    buffer_bytes: int = 65536
    cpu_seconds: int = 30
    address_space_bytes: int = 128 * 1024 * 1024
    max_fds: int = 64
    deadline_seconds: float = 60.0
    poll_seconds: float = 0.05
    stop_grace_seconds: float = 1.0
    max_readers: int = 2

    def __post_init__(self):
        for name, lower, upper in (
            ("max_bytes", 1, 100 * 1024 * 1024), ("max_duration_ms", 1, 1_800_000),
            ("max_metadata_bytes", 0, 1024 * 1024), ("max_chunks", 2, 128),
            ("buffer_bytes", 8, 65536), ("cpu_seconds", 1, 30),
            ("address_space_bytes", 32 * 1024 * 1024, 128 * 1024 * 1024),
            ("max_fds", 16, 64), ("max_readers", 1, 2),
        ):
            bounded_int(getattr(self, name), lower, upper)
        for name, maximum in (("deadline_seconds", 60), ("poll_seconds", 0.05), ("stop_grace_seconds", 1)):
            value = getattr(self, name)
            require(type(value) in (int, float) and math.isfinite(value) and 0 < value <= maximum)

    def worker_limits(self):
        return {f.name: getattr(self, f.name) for f in fields(self)
                if f.name not in {"deadline_seconds", "poll_seconds", "stop_grace_seconds", "max_readers"}}


@dataclass(frozen=True)
class AudioDescriptor:
    snapshot_id: UUID
    evidence: VerifiedAudioEvidence
    format_profile: str
    sample_rate_hz: int
    channels: int
    sample_width_bytes: int
    sample_frames: int

    def __post_init__(self):
        require(isinstance(self.snapshot_id, UUID) and isinstance(self.evidence, VerifiedAudioEvidence))
        self.evidence.__post_init__()
        require(self.format_profile == "riff-pcm-v1")
        bounded_int(self.sample_rate_hz, 8000, 192000)
        bounded_int(self.channels, 1, 2)
        bounded_int(self.sample_width_bytes, 1, 4)
        bounded_int(self.sample_frames, 1, 2**63 - 1)
        require(self.sample_frames * self.channels * self.sample_width_bytes < self.evidence.byte_length)
        require(self.evidence.duration_ms == (self.sample_frames * 1000 + self.sample_rate_hz - 1) // self.sample_rate_hz)
        require(self.evidence.duration_method == "pcm-wave-frames-v1")


class Cancellation(Protocol):
    def is_cancelled(self) -> bool: ...


class AudioReader(Protocol):
    def read(self, size: int) -> bytes: ...
    def seek(self, offset: int, whence: int = 0) -> int: ...
    def tell(self) -> int: ...


class VerifiedAudioInput(Protocol):
    @property
    def descriptor(self) -> AudioDescriptor: ...
    @property
    def reader_chunk_bytes(self) -> int: ...
    def open_reader(self) -> AbstractContextManager[AudioReader]: ...
    def revalidate(self) -> None: ...


class AudioInputBoundary(Protocol):
    def acquire(self, reference: TrustedAudioRef, *, cancellation: Cancellation
                ) -> AbstractContextManager[VerifiedAudioInput]: ...
