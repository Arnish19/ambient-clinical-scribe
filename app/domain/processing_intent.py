"""Internal pre-execution contracts. No provider, database or path access."""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import json
import re
from uuid import UUID

from app.domain.audio_input import AudioDescriptor
from app.domain.transcript_persistence import thaw

REQUEST_VERSION = "acs-transcription-request-v1"
INPUT_VERSION = "acs-transcription-input-v1"
ROUTE_SCOPE = "v2.transcription-intent.v1"
NAMESPACE = "verified-audio-v1"
CLEANUP_ACTION = "processing.attempt.cleanup_confirmed"


class IntentRejected(ValueError):
    """Safe bounded category; never interpolate paths, credentials or tokens."""
    def __init__(self, code):
        if code not in {"UNAVAILABLE", "STALE_LEASE", "CLOCK_DISCONTINUITY", "QUARANTINED",
                        "NOT_ELIGIBLE", "SOURCE_MISMATCH", "POLICY_REQUIRED", "FORBIDDEN"}:
            raise ValueError("Unknown intent error category.")
        self.code = code
        super().__init__(code)


def checked_policy(check, *args):
    """Policy ports return None on success and raise on denial.

    Reject boolean/other return conventions so a mistakenly injected `False`
    decision can never be interpreted as a successful authorization check.
    """
    if check(*args) is not None:
        raise IntentRejected("POLICY_REQUIRED")


def digest(document):
    return hashlib.sha256(json.dumps(document, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def identity(value):
    if not isinstance(value, UUID):
        raise ValueError("Invalid processing identity.")
    return str(value)


def token(value):
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) is None:
        raise ValueError("Invalid processing policy token.")


@dataclass(frozen=True)
class FrozenPolicy:
    """Already allowlisted by a trusted policy port, never client configuration.

    No inference adapter consumes this policy yet. Options reuse the segment
    provenance schema rather than allowing arbitrary provider kwargs.
    """
    version: str
    provider: str
    model: str
    model_digest: str | None
    configuration: dict = field(default_factory=dict)

    def __post_init__(self):
        for value in (self.version, self.provider, self.model):
            token(value)
        if self.model_digest is not None and (not isinstance(self.model_digest, str) or
                re.fullmatch(r"[0-9a-f]{64}", self.model_digest) is None):
            raise ValueError("Invalid model digest.")
        # Reuse the accepted bounded option validators; no principal is created.
        from app.domain.transcript_persistence import MachineRevisionContext
        dummy = UUID(int=1)
        checked = MachineRevisionContext(dummy, dummy, 1, None, dummy, dict(
            provider=self.provider, model=self.model, model_digest=self.model_digest,
            package_version=self.version, configuration=thaw(self.configuration)))
        object.__setattr__(self, "configuration", checked.provenance["configuration"])
        if len(json.dumps(self.document()).encode()) > 8192:
            raise ValueError("Processing options too large.")

    def document(self):
        return dict(policy_version=self.version, provider=self.provider, model=self.model,
                    model_digest=self.model_digest, configuration=thaw(self.configuration))


@dataclass(frozen=True)
class IntentRequest:
    consultation_id: UUID
    audio_id: UUID
    requested_by: UUID
    expected_version: int
    key: str
    policy: FrozenPolicy

    def __post_init__(self):
        for value in (self.consultation_id, self.audio_id, self.requested_by):
            identity(value)
        if type(self.expected_version) is not int or not 1 <= self.expected_version < 2**63:
            raise ValueError("Invalid processing version.")
        if not isinstance(self.key, str) or re.fullmatch(r"[ -~]{1,128}", self.key) is None or not self.key.strip():
            raise ValueError("Invalid processing key.")
        if not isinstance(self.policy, FrozenPolicy):
            raise ValueError("Frozen server policy required.")

    @property
    def request_hash(self):
        return digest(dict(hash_version=REQUEST_VERSION, kind="asr", command_version=1,
            consultation_id=str(self.consultation_id), audio_id=str(self.audio_id),
            requested_by=str(self.requested_by), expected_version=self.expected_version,
            policy=self.policy.document()))


@dataclass(frozen=True)
class SourceManifest:
    id: UUID
    consultation_id: UUID
    audio_id: UUID
    descriptor: AudioDescriptor
    storage_namespace: str = NAMESPACE

    def __post_init__(self):
        for value in (self.id, self.consultation_id, self.audio_id):
            identity(value)
        if self.id.version != 4 or self.storage_namespace != NAMESPACE:
            raise ValueError("Invalid retained source identity.")
        if not isinstance(self.descriptor, AudioDescriptor):
            raise ValueError("Verified descriptor required.")
        self.descriptor.__post_init__()
        d = self.descriptor
        if (d.evidence.audio_id != self.audio_id or d.evidence.byte_length > 104857600 or
                d.sample_frames * 1000 > 1800000 * d.sample_rate_hz):
            raise ValueError("Invalid retained source measurement.")

    def measurement(self):
        d, e = self.descriptor, self.descriptor.evidence
        return dict(**e.binding(), duration_ms=e.duration_ms, duration_method=e.duration_method,
            format_profile=d.format_profile, sample_frames=d.sample_frames,
            sample_rate_hz=d.sample_rate_hz, channels=d.channels, sample_width_bytes=d.sample_width_bytes)


def input_hash(request, source, heads):
    if source.consultation_id != request.consultation_id or source.audio_id != request.audio_id:
        raise IntentRejected("SOURCE_MISMATCH")
    if set(heads) != {"transcript", "soap", "icd"}:
        raise ValueError("Exact captured heads required.")
    return digest(dict(hash_version=INPUT_VERSION, request_hash=request.request_hash,
        input_version=request.expected_version,
        heads={k: identity(v) if v is not None else None for k, v in heads.items()},
        source=source.measurement(), policy=request.policy.document()))


def instant(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Timezone-aware database instant required.")


def lease_deadlines(now, intent_deadline):
    instant(now)
    instant(intent_deadline)
    if now >= intent_deadline:
        raise ValueError("Intent deadline expired.")
    hard = min(now + timedelta(seconds=180), intent_deadline)
    return hard, min(now + timedelta(seconds=120), hard)


@dataclass(frozen=True)
class WorkerIdentity:
    principal_id: UUID
    instance_id: UUID

    def __post_init__(self):
        identity(self.principal_id)
        identity(self.instance_id)


@dataclass(frozen=True)
class WorkerLease:
    consultation_id: UUID
    run_id: UUID
    attempt_id: UUID
    worker: WorkerIdentity
    token: UUID = field(repr=False)

    def __post_init__(self):
        for value in (self.consultation_id, self.run_id, self.attempt_id, self.token):
            identity(value)
        if not isinstance(self.worker, WorkerIdentity):
            raise ValueError("Invalid worker identity.")
