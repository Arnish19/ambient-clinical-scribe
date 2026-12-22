"""Flush-only processing storage. Commands must hold the documented locks.

No method commits, rolls back, performs file IO, runs ASR or publishes content.
Database errors propagate; callers roll back the entire transaction before replay.
"""
from datetime import timedelta
from uuid import uuid4

import sqlalchemy as sa

from app.database.models.v2.processing import ProcessingRun as Run, ProcessingAttempt as Attempt, TranscriptionSource as Source
from app.database.models.v2.shared import Consultation, AuditEvent, MutationReceipt
from app.domain.processing_intent import (CLEANUP_ACTION, IntentRejected, WorkerLease,
    REQUEST_VERSION, INPUT_VERSION, ROUTE_SCOPE, input_hash, lease_deadlines)
from app.domain.revisions import receipt_replay, VersionConflict


class SQLProcessingRepository:
    def __init__(self, session):
        self.session = session

    def now(self):
        """Called only after command consultation/run/attempt/auth locks."""
        return self.session.scalar(sa.select(sa.func.clock_timestamp()))

    def flush(self, *records):
        self.session.add_all(records)
        self.session.flush()

    def get_by_key(self, consultation_id, requester_id, key):
        return self.session.scalar(sa.select(Run).where(Run.consultation_id == consultation_id,
            Run.requested_by == requester_id, Run.kind == "asr", Run.idempotency_key == key))

    def source_for_consultation(self, consultation_id):
        return self.session.scalar(sa.select(Source).where(Source.consultation_id == consultation_id))

    def discover_recovery(self, *, limit=100):
        """Bounded IDs only; no ownership is implied by this unlocked discovery."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Invalid recovery batch bound.")
        due = sa.or_(Run.intent_deadline_at <= sa.func.clock_timestamp(),
            Run.input_version != Consultation.version,
            sa.exists(sa.select(Attempt.id).where(Attempt.id == Run.active_attempt_id,
                Attempt.lease_expires_at <= sa.func.clock_timestamp())))
        return tuple(self.session.execute(sa.select(Run.consultation_id, Run.id)
            .join(Consultation, Consultation.id == Run.consultation_id)
            .where(Run.status == "running", due).order_by(Run.intent_deadline_at, Run.id).limit(limit)).tuples())

    def source_manifest(self, consultation):
        """Persisted expectations, NOT a fresh verification attestation."""
        from app.domain.audio_input import AudioDescriptor
        from app.domain.transcript_persistence import VerifiedAudioEvidence
        from app.domain.processing_intent import SourceManifest
        s = self.source_for_consultation(consultation.id)
        if s is None:
            raise IntentRejected("UNAVAILABLE")
        e = VerifiedAudioEvidence(consultation.audio_id, s.sha256, s.byte_length,
            s.binding_origin, s.duration_ms, s.duration_method)
        d = AudioDescriptor(uuid4(), e, s.format_profile, s.sample_rate_hz, s.channels,
                            s.sample_width_bytes, s.sample_frames)
        return SourceManifest(s.id, consultation.id, consultation.audio_id, d, s.storage_namespace)

    def lock_run(self, consultation_id, run_id=None):
        # Refresh identity-map objects after waits; never rely on cached lifecycle.
        consultation = self.session.scalar(sa.select(Consultation).where(
            Consultation.id == consultation_id).with_for_update().execution_options(populate_existing=True))
        if consultation is None:
            raise IntentRejected("UNAVAILABLE")
        if run_id is None:
            return consultation, None, None
        run = self.session.scalar(sa.select(Run).where(Run.consultation_id == consultation_id,
            Run.id == run_id).with_for_update().execution_options(populate_existing=True))
        if run is None:
            raise IntentRejected("UNAVAILABLE")
        attempt = None
        if run.active_attempt_id is not None:
            attempt = self.session.scalar(sa.select(Attempt).where(Attempt.id == run.active_attempt_id,
                Attempt.run_id == run.id, Attempt.consultation_id == consultation_id).with_for_update()
                .execution_options(populate_existing=True))
        return consultation, run, attempt

    def registration_lock(self, source_id):
        # Explicit namespace + signed 64-bit key. Collisions only serialize.
        import hashlib
        key = int.from_bytes(hashlib.sha256(b"acs-source-v1:" + source_id.bytes).digest()[:8], "big", signed=True)
        self.session.execute(sa.select(sa.func.pg_advisory_xact_lock(key)))

    def register_source(self, prepared, actor):
        from app.services.audio.retained_source import PreparedSource
        if not isinstance(prepared, PreparedSource):
            raise IntentRejected("SOURCE_MISMATCH")
        prepared.require_open()
        manifest = prepared.manifest
        self.registration_lock(manifest.id)
        existing = self.source_for_consultation(manifest.consultation_id)
        values = {k: v for k, v in manifest.measurement().items() if k != "audio_id"}
        if existing is not None:
            if any(getattr(existing, k) != v for k, v in values.items()):
                raise IntentRejected("SOURCE_MISMATCH")
            return existing
        source = Source(id=manifest.id, consultation_id=manifest.consultation_id,
            storage_namespace=manifest.storage_namespace, created_by=actor, **values)
        self.flush(source)
        return source

    def insert_intent(self, request, manifest, source, consultation):
        existing = self.get_by_key(request.consultation_id, request.requested_by, request.key)
        if existing is not None:
            receipt_replay(existing.request_hash, request.request_hash)
            return existing
        if consultation.version != request.expected_version:
            raise VersionConflict("Consultation version changed.")
        active = self.session.scalar(sa.select(Run.id).where(Run.consultation_id == consultation.id,
            Run.status == "running"))
        if active is not None:
            raise IntentRejected("NOT_ELIGIBLE")
        now = self.now()
        heads = {k: getattr(consultation, k + "_head_id") for k in ("transcript", "soap", "icd")}
        run = Run(id=uuid4(), consultation_id=consultation.id, source_id=source.id,
            requested_by=request.requested_by, idempotency_key=request.key,
            request_hash=request.request_hash, input_hash=input_hash(request, manifest, heads),
            request_hash_version=REQUEST_VERSION, input_hash_version=INPUT_VERSION,
            options=request.policy.document(), input_version=request.expected_version,
            **{f"input_{k}_id": v for k, v in heads.items()}, created_at=now,
            intent_deadline_at=now + timedelta(seconds=600), max_attempts=3,
            status="running", phase="claimable", attempt_count=0)
        self.flush(run)
        self.event(consultation, request.requested_by, "processing.admitted", "processing_run", run.id)
        return run

    def event(self, consultation, actor, action, target_type, target_id, metadata=None):
        event = AuditEvent(id=uuid4(), consultation_id=consultation.id, actor_id=actor,
            action=action, target_type=target_type, target_id=target_id, request_id=uuid4(),
            consultation_version=consultation.version, safe_metadata=metadata or {})
        self.flush(event)
        return event

    def quarantined(self, consultation_id):
        confirmation = sa.exists(sa.select(AuditEvent.id).where(AuditEvent.target_id == Attempt.id,
            AuditEvent.action == CLEANUP_ACTION, AuditEvent.target_type == "processing_attempt"))
        return self.session.scalar(sa.select(sa.exists(sa.select(Attempt.id).where(
            Attempt.consultation_id == consultation_id, Attempt.finished_at.is_not(None), ~confirmation))))

    def current_inputs(self, consultation, run):
        return consultation.version == run.input_version and all(
            getattr(consultation, f"{k}_head_id") == getattr(run, f"input_{k}_id")
            for k in ("transcript", "soap", "icd"))

    def claim(self, consultation, run, worker):
        now = self.now()
        if (run.status != "running" or run.phase not in {"claimable", "retry_wait"}
                or run.cancel_requested_at is not None or run.attempt_count >= run.max_attempts
                or now >= run.intent_deadline_at or (run.retry_not_before is not None and now < run.retry_not_before)
                or not self.current_inputs(consultation, run)):
            raise IntentRejected("NOT_ELIGIBLE")
        if self.quarantined(consultation.id):
            raise IntentRejected("QUARANTINED")
        hard, expiry = lease_deadlines(now, run.intent_deadline_at)
        attempt = Attempt(id=uuid4(), run_id=run.id, consultation_id=consultation.id,
            number=run.attempt_count + 1, worker_principal_id=worker.principal_id,
            worker_instance_id=worker.instance_id, lease_token=uuid4(), claimed_at=now,
            hard_deadline_at=hard, state="leased", lease_expires_at=expiry, last_heartbeat_at=now)
        self.flush(attempt)
        run.attempt_count += 1
        run.active_attempt_id, run.retry_not_before, run.phase = attempt.id, None, "input_verification"
        self.flush(run)
        self.event(consultation, worker.principal_id, "processing.claimed", "processing_attempt", attempt.id)
        return WorkerLease(consultation.id, run.id, attempt.id, worker, attempt.lease_token)

    def fence_statement(self, lease, now, *, cancelling=False):
        """CAS predicates are also used for the final UPDATE, not only a prior SELECT."""
        return sa.update(Attempt).where(Attempt.id == lease.attempt_id, Attempt.run_id == lease.run_id,
            Attempt.consultation_id == lease.consultation_id,
            Attempt.worker_principal_id == lease.worker.principal_id,
            Attempt.worker_instance_id == lease.worker.instance_id, Attempt.lease_token == lease.token,
            Attempt.state == "leased", Attempt.finished_at.is_(None),
            Attempt.lease_expires_at > now, Attempt.hard_deadline_at > now,
            Attempt.last_heartbeat_at <= now, sa.exists(sa.select(Run.id).where(
                Run.id == lease.run_id, Run.consultation_id == lease.consultation_id,
                Run.active_attempt_id == lease.attempt_id, Run.status == "running", Run.intent_deadline_at > now,
                Run.phase.in_(["cancelling"] if cancelling else ["input_verification", "input_verified"]),
                Run.cancel_requested_at.is_not(None) if cancelling else Run.cancel_requested_at.is_(None))))

    def fenced_update(self, lease, now, values, *, cancelling=False):
        result = self.session.execute(self.fence_statement(lease, now, cancelling=cancelling)
            .values(**values).returning(Attempt.id).execution_options(synchronize_session=False)).scalar_one_or_none()
        if result is None:
            raise IntentRejected("STALE_LEASE")
        self.session.flush()

    def heartbeat(self, lease, attempt):
        now = self.now()
        if attempt is None or now < attempt.last_heartbeat_at:
            raise IntentRejected("CLOCK_DISCONTINUITY")
        self.fenced_update(lease, now, dict(last_heartbeat_at=now,
            lease_expires_at=min(now + timedelta(seconds=120), attempt.hard_deadline_at)))
        return lease

    def mark_input_verified(self, consultation, run, attempt, lease, manifest, evidence):
        from dataclasses import replace
        replace(evidence)
        if (manifest.consultation_id != consultation.id or evidence != manifest.descriptor.evidence):
            raise IntentRejected("SOURCE_MISMATCH")
        now = self.now()
        # Repeated marking must still prove current authority and source binding.
        self.fenced_update(lease, now, dict(input_verified_at=(attempt.input_verified_at or now),
            verified_input_hash=run.input_hash))
        if run.phase != "input_verified":
            run.phase = "input_verified"
            self.flush(run)
            self.event(consultation, lease.worker.principal_id, "processing.input_verified", "processing_attempt", lease.attempt_id)

    def acknowledge_cleanup(self, consultation, attempt_id, actor, proof):
        if proof not in {"owner_cleanup", "supervised_stop", "host_boot_ended"}:
            raise IntentRejected("POLICY_REQUIRED")
        existing = self.session.scalar(sa.select(AuditEvent).where(AuditEvent.target_id == attempt_id,
            AuditEvent.consultation_id == consultation.id, AuditEvent.action == CLEANUP_ACTION,
            AuditEvent.target_type == "processing_attempt"))
        return existing or self.event(consultation, actor, CLEANUP_ACTION, "processing_attempt", attempt_id, {"proof": proof})

    def terminal(self, consultation, run, actor, status, code, status_code, now):
        if run.status != "running" or status not in {"failed", "cancelled", "superseded"}:
            raise IntentRejected("NOT_ELIGIBLE")
        event = self.event(consultation, actor, "processing." + status, "processing_run", run.id)
        receipt = MutationReceipt(id=uuid4(), consultation_id=consultation.id, scope_key=consultation.id,
            principal_id=run.requested_by, route_scope=ROUTE_SCOPE, idempotency_key=run.idempotency_key,
            request_hash=run.request_hash, result_ids={"run_id": str(run.id)},
            resulting_version=consultation.version, status_code=status_code)
        self.flush(receipt)
        run.status, run.phase, run.finished_at, run.terminal_code = status, "terminal", now, code
        run.active_attempt_id = run.retry_not_before = None
        run.terminal_receipt_id, run.terminal_audit_id = receipt.id, event.id
        run.terminal_consultation_version = consultation.version
        self.flush(run)
        return run

    def release_retry(self, consultation, run, lease, *, cleanup_confirmed):
        if cleanup_confirmed is not True:
            raise IntentRejected("POLICY_REQUIRED")
        now = self.now()
        self.fenced_update(lease, now, dict(state="released_retry", finished_at=now, error_code="SAFE_PREEXECUTION_RELEASE"))
        self.acknowledge_cleanup(consultation, lease.attempt_id, lease.worker.principal_id, "owner_cleanup")
        if run.attempt_count >= run.max_attempts:
            return self.terminal(consultation, run, lease.worker.principal_id, "failed", "RETRY_EXHAUSTED", 503, now)
        retry_at = now + timedelta(seconds=5 if run.attempt_count == 1 else 30)
        if retry_at >= run.intent_deadline_at:
            return self.terminal(consultation, run, lease.worker.principal_id, "failed", "DEADLINE_EXCEEDED", 504, now)
        run.active_attempt_id, run.phase, run.retry_not_before = None, "retry_wait", retry_at
        self.flush(run)
        self.event(consultation, lease.worker.principal_id, "processing.retry_wait", "processing_run", run.id)
        return run

    def request_cancel(self, consultation, run, actor):
        if run.status != "running" or run.cancel_requested_at is not None:
            return run
        now = self.now()
        run.cancel_requested_at, run.cancel_requested_by = now, actor
        if run.active_attempt_id is None:
            return self.terminal(consultation, run, actor, "cancelled", "CANCELLED", 409, now)
        run.phase = "cancelling"
        self.flush(run)
        self.event(consultation, actor, "processing.cancel_requested", "processing_run", run.id)
        return run

    def acknowledge_cancel(self, consultation, run, lease, *, cleanup_confirmed):
        if cleanup_confirmed is not True:
            raise IntentRejected("POLICY_REQUIRED")
        now = self.now()
        self.fenced_update(lease, now, dict(state="cancelled", finished_at=now, error_code="CANCELLED"), cancelling=True)
        self.acknowledge_cleanup(consultation, lease.attempt_id, lease.worker.principal_id, "owner_cleanup")
        return self.terminal(consultation, run, lease.worker.principal_id, "cancelled", "CANCELLED", 409, now)

    def fail_input(self, consultation, run, lease, code, *, cleanup_confirmed):
        """Permanent pre-execution failure; no provider/output completion route."""
        from app.domain.audio_input import AudioInputErrorCode
        codes = {"SOURCE_MISSING":409, "SOURCE_CHANGED":409, "SOURCE_BINDING_MISMATCH":409,
            "SOURCE_UNREADABLE":503, "EMPTY_AUDIO":422, "MALFORMED_AUDIO":422,
            "UNSUPPORTED_AUDIO":415, "INPUT_TOO_LARGE":413, "AUDIO_TOO_LONG":413,
            "PLATFORM_UNSUPPORTED":503, "CLEANUP_FAILED":503, "DEADLINE_EXCEEDED":504}
        if not isinstance(code, AudioInputErrorCode) or code.value not in codes or type(cleanup_confirmed) is not bool:
            raise ValueError("Invalid permanent input failure.")
        if code.value == "CLEANUP_FAILED" and cleanup_confirmed:
            raise IntentRejected("POLICY_REQUIRED")
        now = self.now()
        self.fenced_update(lease, now, dict(state="failed", finished_at=now, error_code=code.value))
        if cleanup_confirmed:
            self.acknowledge_cleanup(consultation, lease.attempt_id, lease.worker.principal_id, "owner_cleanup")
        return self.terminal(consultation, run, lease.worker.principal_id, "failed", code.value, codes[code.value], now)

    def reconcile(self, consultation, run, attempt, actor, *, requester_authorized):
        if run.status != "running":
            return run
        now = self.now()
        lost = attempt is not None and now >= min(attempt.lease_expires_at, attempt.hard_deadline_at)
        expired = now >= run.intent_deadline_at
        stale = not self.current_inputs(consultation, run)
        if not (lost or expired or stale or requester_authorized is False):
            return run
        status, code, http = "failed", "WORKER_LOST", 503
        if run.cancel_requested_at is not None:
            status, code, http = "cancelled", "CANCELLED", 409
        elif requester_authorized is False:
            code, http = "AUTHORITY_REVOKED", 403
        elif stale:
            status, code, http = "superseded", "INPUT_SUPERSEDED", 409
        elif expired:
            code, http = "DEADLINE_EXCEEDED", 504
        if attempt is not None:
            attempt.state = "expired" if lost else (status if status != "failed" else "failed")
            attempt.finished_at, attempt.error_code = now, code
            self.flush(attempt)
            # Deliberately no cleanup confirmation: lease loss does not prove stop.
        return self.terminal(consultation, run, actor, status, code, http, now)
