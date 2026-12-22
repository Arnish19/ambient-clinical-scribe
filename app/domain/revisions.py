"""Pure canonical-content and version policy. No storage, authentication or IO."""
import hashlib
import json
import re
from dataclasses import dataclass
from uuid import UUID

CONTENT_HASH_VERSION = "acs-content-v1"


class VersionConflict(ValueError):
    pass


class IdempotencyConflict(ValueError):
    pass


def receipt_replay(stored_request_hash, request_hash):
    """Compare an already authorized, scoped finalized receipt; never mutate it."""
    for digest in (request_hash,) if stored_request_hash is None else (stored_request_hash, request_hash):
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ValueError("Request hashes must be SHA-256 digests.")
    if stored_request_hash is None:
        return False
    if stored_request_hash != request_hash:
        raise IdempotencyConflict("Idempotency key was used for a different request.")
    return True


@dataclass(frozen=True)
class RevisionRef:
    id: UUID
    consultation_id: UUID
    kind: str
    sequence: int
    source_transcript_id: UUID | None = None


def validate_lineage(consultation_id, kind, sequence, *, parent=None,
                     source_transcript=None, source_soap=None):
    if not isinstance(consultation_id, UUID) or kind not in {"transcript", "soap", "icd"} or type(sequence) is not int or sequence < 1:
        raise ValueError("Malformed revision identity.")
    for reference, expected in ((parent, kind), (source_transcript, "transcript"), (source_soap, "soap")):
        if reference is not None and (not isinstance(reference, RevisionRef) or not isinstance(reference.id, UUID)
                or reference.consultation_id != consultation_id or reference.kind != expected
                or type(reference.sequence) is not int or reference.sequence < 1):
            raise ValueError("Invalid typed consultation lineage.")
    if parent is not None and parent.sequence >= sequence:
        raise ValueError("Parent must precede its child.")
    if ((kind == "transcript" and (source_transcript is not None or source_soap is not None))
            or (kind == "soap" and (source_transcript is None or source_soap is not None))
            or (kind == "icd" and (source_transcript is None or source_soap is None))):
        raise ValueError("Invalid upstream revision shape.")
    if kind == "icd" and source_soap.source_transcript_id != source_transcript.id:
        raise ValueError("ICD transcript must match its SOAP source.")


def validate_authorship(origin, principal_kind, *, active, mode):
    allowed = {"ai": {"service"}, "human": {"human", "demo"},
               "legacy_import": {"human", "service", "demo"}}
    if (mode not in {"clinical", "demo"} or active is not True or principal_kind not in allowed.get(origin, set())
            or (principal_kind == "demo" and mode != "demo")):
        raise ValueError("Invalid revision author.")


def canonical_bytes(content, *, version=CONTENT_HASH_VERSION):
    """Canonical v1 semantic document; envelope/provenance metadata is excluded.

    Callers supply semantic speaker labels in links, never generated speaker IDs.
    Segment/item array order is meaningful. Future child writers must use this
    exact normalization, rather than storing children in revision payload JSON.
    """
    if version != CONTENT_HASH_VERSION or content.get("hash_version", version) != version:
        raise ValueError("Unsupported canonical hash policy.")
    kind = content["kind"]
    if kind not in {"transcript", "soap", "icd"}:
        raise ValueError("Invalid revision kind.")
    semantic = {"kind", "payload", "audio_identity", "source_transcript_id", "source_soap_id", "segments", "speakers", "items"}
    envelope = {"id", "revision_id", "consultation_id", "sequence", "parent_revision_id", "origin",
                "created_by", "created_at", "content_hash", "hash_version", "provenance", "run_id", "edit_reason", "request_id", "client_key"}
    if set(content) - semantic - envelope or not isinstance(content.get("payload"), dict):
        raise ValueError("Unknown content field or malformed payload.")
    document = {key: content.get(key) for key in (
        "kind", "payload", "audio_identity", "source_transcript_id", "source_soap_id")}
    document["hash_version"] = version
    for key in ("source_transcript_id", "source_soap_id"):
        if document[key] is not None:
            try:
                document[key] = str(UUID(str(document[key])))
            except (ValueError, TypeError, AttributeError):
                raise ValueError("Malformed source revision identity.") from None
    excluded = {"id", "client_key", "revision_id", "ordinal", "decided_by", "role_assigned_by"}
    for category in ("segments", "speakers", "items"):
        document[category] = [{k: v for k, v in item.items() if k not in excluded}
                              for item in content.get(category, ())]
    labels = [s["label"] for s in document["speakers"]]
    if len(labels) != len(set(labels)):
        raise ValueError("Speaker labels must be unique.")
    document["speakers"].sort(key=lambda speaker: speaker["label"])
    for segment in document["segments"]:
        if {"speaker_keys", "speaker_ids", "segment_id"} & set(segment):
            raise ValueError("Canonical speaker links require semantic labels.")
        for key in ("start_ms", "end_ms"):
            value = segment.get(key)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("Segment times must be integer milliseconds or null.")
        start, end = segment.get("start_ms"), segment.get("end_ms")
        if (start is None) != (end is None) or (start is not None and end <= start):
            raise ValueError("Invalid segment interval.")
        if "speaker_labels" in segment:
            linked = segment["speaker_labels"]
            if len(set(linked)) != len(linked) or not set(linked) <= set(labels):
                raise ValueError("Unknown or duplicate semantic speaker link.")
            segment["speaker_labels"] = sorted(linked)
    def check_keys(value):
        if isinstance(value, dict):
            if any(type(key) is not str for key in value):
                raise ValueError("Canonical object keys must be strings.")
            for nested in value.values():
                check_keys(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                check_keys(nested)
    check_keys(document)
    return json.dumps(document, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def content_hash(content, *, version=CONTENT_HASH_VERSION):
    return hashlib.sha256(canonical_bytes(content, version=version)).hexdigest()


def decide_save(current_version, expected_version, existing_hash, candidate_hash, *, regenerate=False):
    """Precondition precedes no-op detection; regeneration always advances."""
    if type(regenerate) is not bool:
        raise ValueError("Regeneration flag must be boolean.")
    if type(current_version) is not int or type(expected_version) is not int or min(current_version, expected_version) < 1:
        raise ValueError("Versions must be positive integers.")
    if current_version != expected_version:
        raise VersionConflict("Consultation version changed.")
    changed = regenerate or existing_hash != candidate_hash
    return changed, current_version + int(changed)
