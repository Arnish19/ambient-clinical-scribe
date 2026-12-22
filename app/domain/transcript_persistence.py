"""Pure machine storage contract. Evidence is supplied by a trusted caller, not verified here."""
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime
import math
import re
from types import MappingProxyType
from uuid import UUID, uuid4

from app.domain.revisions import CONTENT_HASH_VERSION, canonical_bytes, content_hash
from app.schemas.transcript_segments import TimestampedTranscript

PROFILE = "segments-v1"
MAX_BIGINT = 2**63 - 1
MAX_SEGMENTS = 20_000
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024


def invalid():
    raise ValueError("Invalid transcript storage data.")


def integer(value, minimum=0, maximum=MAX_BIGINT):
    if type(value) is not int or not minimum <= value <= maximum:
        invalid()


def text(value, *, nonblank=False):
    if not isinstance(value, str) or "\x00" in value or (nonblank and not value.strip()):
        invalid()
    try:
        value.encode("utf-8")
    except UnicodeError:
        invalid()


def token(value):
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value) is None:
        invalid()


def freeze(value):
    if isinstance(value, Mapping):
        if any(type(key) is not str for key in value):
            invalid()
        return MappingProxyType({key: freeze(item) for key, item in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(freeze(item) for item in value)
    if value is None or type(value) in (str, bool, int) or (type(value) is float and math.isfinite(value)):
        if isinstance(value, str):
            text(value)
        return value
    invalid()


def thaw(value):
    if isinstance(value, Mapping):
        return {key: thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [thaw(item) for item in value]
    return value


@dataclass(frozen=True)
class VerifiedAudioEvidence:
    audio_id: UUID
    sha256: str
    byte_length: int
    binding_origin: str
    duration_ms: int
    duration_method: str

    def __post_init__(self):
        if not isinstance(self.audio_id, UUID) or not isinstance(self.sha256, str) or re.fullmatch(r"[0-9a-f]{64}", self.sha256) is None:
            invalid()
        integer(self.byte_length)
        integer(self.duration_ms, 1)
        token(self.binding_origin)
        token(self.duration_method)

    def binding(self):
        return dict(audio_id=str(self.audio_id), sha256=self.sha256,
                    byte_length=self.byte_length, binding_origin=self.binding_origin)


@dataclass(frozen=True)
class MachineRevisionContext:
    revision_id: UUID
    consultation_id: UUID
    sequence: int
    parent_revision_id: UUID | None
    principal_id: UUID
    provenance: Mapping
    created_at: datetime | None = None

    def __post_init__(self):
        if any(not isinstance(value, UUID) for value in (self.revision_id, self.consultation_id, self.principal_id)):
            invalid()
        if self.parent_revision_id is not None and (not isinstance(self.parent_revision_id, UUID) or self.parent_revision_id == self.revision_id):
            invalid()
        integer(self.sequence, 1)
        if self.created_at is not None and (not isinstance(self.created_at, datetime) or self.created_at.utcoffset() is None):
            invalid()
        required = {"provider", "package_version", "model", "model_digest", "configuration"}
        reserved = {"normalization_policy", "audio_identity", "duration_method", "source_verified"}
        if not isinstance(self.provenance, Mapping) or not required <= self.provenance.keys() or self.provenance.keys() - required - reserved:
            invalid()
        for name in ("provider", "package_version", "model"):
            token(self.provenance[name])
        digest = self.provenance["model_digest"]
        if digest is not None and (not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
            invalid()
        config = self.provenance["configuration"]
        if not isinstance(config, Mapping) or config.keys() - {"beam_size", "temperature", "language_hint", "vad_filter", "compute_type"}:
            invalid()
        for key, value in config.items():
            if key == "beam_size":
                integer(value, 1, 100)
            elif key == "temperature":
                if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
                    invalid()
            elif key == "vad_filter":
                if type(value) is not bool:
                    invalid()
            elif value is not None:
                token(value)
        object.__setattr__(self, "provenance", freeze(self.provenance))


@dataclass(frozen=True)
class StoredSegment:
    id: UUID
    revision_id: UUID
    consultation_id: UUID
    ordinal: int
    source_index: int
    start_ms: int
    end_ms: int
    text: str

    def __post_init__(self):
        if any(not isinstance(value, UUID) for value in (self.id, self.revision_id, self.consultation_id)):
            invalid()
        for value in (self.ordinal, self.source_index, self.start_ms):
            integer(value)
        integer(self.end_ms, 1)
        text(self.text)
        if self.end_ms <= self.start_ms or len(self.text) > 10000:
            invalid()

    def semantic(self):
        return dict(source_index=self.source_index, start_ms=self.start_ms, end_ms=self.end_ms,
                    text=self.text, timing_origin="asr", overlap=False, flags=[], quality={}, speaker_labels=[])


@dataclass(frozen=True)
class TranscriptBundle:
    revision: MachineRevisionContext
    source: VerifiedAudioEvidence
    payload: Mapping
    segments: tuple[StoredSegment, ...]
    content_hash: str
    hash_version: str = CONTENT_HASH_VERSION

    def __post_init__(self):
        object.__setattr__(self, "payload", freeze(self.payload))
        object.__setattr__(self, "segments", tuple(self.segments))


@dataclass(frozen=True)
class StoredTranscript(TranscriptBundle):
    """Complete historical content, independent of the current head and audio file."""


def profile_payload(language, duration_ms, segments):
    warnings = [dict(code="DIARIZATION_NOT_RUN", ordinals=[])]
    if not segments:
        warnings.append(dict(code="EMPTY_TRANSCRIPT", ordinals=[]))
    blank = [segment.ordinal for segment in segments if not segment.text.strip()]
    if blank:
        warnings.append(dict(code="EMPTY_SEGMENT_TEXT", ordinals=blank))
    return dict(transcript_storage=PROFILE, segment_count=len(segments), language=language,
                audio_duration_ms=duration_ms, timing_status="estimated", warnings=warnings)


def canonical_document(bundle):
    # Bound obvious oversize input before allocating/encoding the JSON document.
    integer(len(bundle.segments), maximum=MAX_SEGMENTS)
    language = bundle.payload.get("language")
    text(language, nonblank=True)
    if len(language) > MAX_DOCUMENT_BYTES or sum(len(s.text.encode("utf-8")) for s in bundle.segments) > MAX_DOCUMENT_BYTES:
        invalid()
    return dict(kind="transcript", payload=thaw(bundle.payload), audio_identity=bundle.source.binding(),
                source_transcript_id=None, source_soap_id=None,
                segments=[segment.semantic() for segment in bundle.segments], speakers=[], items=[])


def validate_bundle(bundle):
    if not isinstance(bundle, TranscriptBundle) or bundle.hash_version != CONTENT_HASH_VERSION:
        invalid()
    # Revalidate even frozen inputs at the storage boundary; no model_copy bypass.
    revision, source = bundle.revision, bundle.source
    if not isinstance(revision, MachineRevisionContext) or not isinstance(source, VerifiedAudioEvidence):
        invalid()
    replace(revision)
    replace(source)
    integer(len(bundle.segments), maximum=MAX_SEGMENTS)
    seen_ids = set()
    for ordinal, segment in enumerate(bundle.segments):
        if not isinstance(segment, StoredSegment) or not isinstance(segment.id, UUID) or segment.id in seen_ids:
            invalid()
        seen_ids.add(segment.id)
        if segment.revision_id != revision.revision_id or segment.consultation_id != revision.consultation_id:
            invalid()
        integer(segment.ordinal)
        integer(segment.source_index)
        integer(segment.start_ms)
        integer(segment.end_ms, 1, source.duration_ms)
        if segment.ordinal != ordinal or segment.end_ms <= segment.start_ms:
            invalid()
        text(segment.text)
        if len(segment.text) > 10000:
            invalid()
    if sorted(s.source_index for s in bundle.segments) != list(range(len(bundle.segments))):
        invalid()
    if any((a.start_ms, a.source_index) > (b.start_ms, b.source_index)
           for a, b in zip(bundle.segments, bundle.segments[1:])):
        invalid()
    language = bundle.payload.get("language")
    text(language, nonblank=True)
    integer(bundle.payload.get("segment_count"), maximum=MAX_SEGMENTS)
    integer(bundle.payload.get("audio_duration_ms"), 1)
    if thaw(bundle.payload) != profile_payload(language, source.duration_ms, bundle.segments):
        invalid()
    for warning in bundle.payload["warnings"]:
        for ordinal in warning["ordinals"]:
            integer(ordinal, maximum=len(bundle.segments) - 1)
    provenance = thaw(revision.provenance)
    if (provenance.get("audio_identity") != source.binding()
            or provenance.get("normalization_policy") != "outward-ms-v1"
            or provenance.get("duration_method") != source.duration_method
            or provenance.get("source_verified") is not True):
        invalid()
    document = canonical_document(bundle)
    if len(canonical_bytes(document)) > MAX_DOCUMENT_BYTES or content_hash(document) != bundle.content_hash:
        invalid()


def build_machine_bundle(transcript: TimestampedTranscript, *, revision: MachineRevisionContext,
                         source: VerifiedAudioEvidence) -> TranscriptBundle:
    if not isinstance(transcript, TimestampedTranscript) or not isinstance(revision, MachineRevisionContext) or not isinstance(source, VerifiedAudioEvidence):
        invalid()
    try:
        transcript = TimestampedTranscript.model_validate(transcript.model_dump(warnings="error"))
    except ValueError:
        invalid()
    integer(len(transcript.segments), maximum=MAX_SEGMENTS)
    if any(segment.speaker_label is not None for segment in transcript.segments):
        invalid()
    segments = tuple(StoredSegment(uuid4(), revision.revision_id, revision.consultation_id,
        ordinal, s.source_index, s.start_ms, s.end_ms, s.text) for ordinal, s in enumerate(transcript.segments))
    provenance = thaw(revision.provenance)
    additions = dict(audio_identity=source.binding(), normalization_policy="outward-ms-v1",
                     duration_method=source.duration_method, source_verified=True)
    if any(key in provenance and provenance[key] != value for key, value in additions.items()):
        invalid()
    revision = replace(revision, provenance=provenance | additions)
    payload = profile_payload(transcript.language, source.duration_ms, segments)
    candidate = TranscriptBundle(revision, source, payload, segments, "")
    candidate = replace(candidate, content_hash=content_hash(canonical_document(candidate)))
    validate_bundle(candidate)
    return candidate
