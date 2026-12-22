"""Short caller-owned transactions. No IO, inference, scheduler or publication.

Admission protocol: preflight transaction -> retained preparation context outside
DB -> admit transaction -> known commit/rollback -> release preparation context.
Ambiguous commit must be resolved by authorized preflight on a fresh connection;
retained bytes are never deleted. Caller owns those transaction boundaries.
"""
from typing import Protocol

import sqlalchemy as sa

from app.database.models.v2.shared import ReviewPrincipal
from app.database.models.v2.processing import ProcessingAttempt
from app.domain.processing_intent import IntentRejected, WorkerIdentity, checked_policy
from app.domain.revisions import receipt_replay
from app.repositories.shared_repository import scoped_permissions


class Authorization(Protocol):
    def requester(self, consultation, principal_id) -> None: ...
    def worker(self, consultation, run, worker) -> None: ...
    def maintenance(self, consultation, actor) -> None: ...
    def stop_owner(self, consultation, worker) -> None: ...
    def policy(self, policy) -> None: ...
    def stop_proof(self, attempt, proof) -> None: ...


class SQLIntentAuthorization:
    """Real principal/grant checks + required externally provisioned policy ports.

    Provisioning/runtime privileges are deliberately not inferred from a service
    principal kind. Callbacks must raise on denial and run without external IO
    while locks are held. No default allow or fabricated identities.
    """
    def __init__(self, session, *, require_service_scope, require_policy, require_stop_proof):
        if not all(callable(f) for f in (require_service_scope, require_policy, require_stop_proof)):
            raise IntentRejected("POLICY_REQUIRED")
        self.session = session
        self.require_service_scope, self.require_policy, self.require_stop_proof = (
            require_service_scope, require_policy, require_stop_proof)

    def principal(self, consultation, principal_id, *, service=False):
        p = self.session.scalar(sa.select(ReviewPrincipal).where(ReviewPrincipal.id == principal_id)
            .with_for_update(read=True).execution_options(populate_existing=True))
        if (p is None or p.active is not True or (p.kind == "demo" and consultation.mode != "demo")
                or (service and p.kind != "service")):
            raise IntentRejected("FORBIDDEN")
        return p

    def requester(self, consultation, principal_id):
        self.principal(consultation, principal_id)
        if not {"read", "edit"} <= scoped_permissions(self.session, consultation, principal_id):
            raise IntentRejected("FORBIDDEN")

    def worker(self, consultation, run, worker):
        if not isinstance(worker, WorkerIdentity):
            raise IntentRejected("FORBIDDEN")
        self.requester(consultation, run.requested_by)
        self.principal(consultation, worker.principal_id, service=True)
        checked_policy(self.require_service_scope, worker.principal_id, consultation.id, "transcription.execute")

    def maintenance(self, consultation, actor):
        self.principal(consultation, actor, service=True)
        checked_policy(self.require_service_scope, actor, consultation.id, "transcription.maintain")

    def stop_owner(self, consultation, worker):
        self.principal(consultation, worker.principal_id, service=True)
        checked_policy(self.require_service_scope, worker.principal_id, consultation.id, "transcription.execute")

    def policy(self, policy):
        checked_policy(self.require_policy, policy)

    def stop_proof(self, attempt, proof):
        if proof not in {"supervised_stop", "host_boot_ended"}:
            raise IntentRejected("POLICY_REQUIRED")
        checked_policy(self.require_stop_proof, attempt, proof)


class IntentCommands:
    def __init__(self, repository, authorization: Authorization):
        if authorization is None:
            raise IntentRejected("POLICY_REQUIRED")
        self.repo, self.auth = repository, authorization

    def preflight(self, request):
        consultation, _, _ = self.repo.lock_run(request.consultation_id)
        checked_policy(self.auth.requester, consultation, request.requested_by)
        if consultation.audio_id != request.audio_id:
            raise IntentRejected("SOURCE_MISMATCH")
        existing = self.repo.get_by_key(request.consultation_id, request.requested_by, request.key)
        if existing is not None:
            receipt_replay(existing.request_hash, request.request_hash)
        else:
            checked_policy(self.auth.policy, request.policy)
        return existing

    def admit(self, request, prepared):
        existing = self.preflight(request)
        if existing is not None:
            return existing  # replay precedes source IO and stale-version checks
        consultation, _, _ = self.repo.lock_run(request.consultation_id)
        if prepared.manifest.consultation_id != consultation.id or prepared.manifest.audio_id != consultation.audio_id:
            raise IntentRejected("SOURCE_MISMATCH")
        source = self.repo.register_source(prepared, request.requested_by)
        return self.repo.insert_intent(request, prepared.manifest, source, consultation)

    def owned(self, lease, *, cancellation=False):
        c, r, a = self.repo.lock_run(lease.consultation_id, lease.run_id)
        if cancellation:
            # Stopping a fenced owner is allowed after requester revocation;
            # executor authority itself must still be current.
            checked_policy(self.auth.stop_owner, c, lease.worker)
        else:
            checked_policy(self.auth.worker, c, r, lease.worker)
        if a is None or a.id != lease.attempt_id:
            raise IntentRejected("STALE_LEASE")
        if not cancellation and not self.repo.current_inputs(c, r):
            raise IntentRejected("NOT_ELIGIBLE")
        return c, r, a

    def claim(self, consultation_id, run_id, worker):
        c, r, _ = self.repo.lock_run(consultation_id, run_id)
        checked_policy(self.auth.worker, c, r, worker)
        return self.repo.claim(c, r, worker)

    def heartbeat(self, lease):
        _, _, a = self.owned(lease)
        return self.repo.heartbeat(lease, a)

    def mark_input_verified(self, lease, manifest, verified):
        # Acquisition/revalidation happens outside the transaction. Only immutable
        # descriptor evidence is consumed here; the owner retains the sealed input
        # until the command outcome is known. No cached flag substitutes for it.
        c, r, a = self.owned(lease)
        from app.domain.processing_intent import SourceManifest
        measured = SourceManifest(manifest.id, c.id, c.audio_id, verified.descriptor)
        if measured.measurement() != manifest.measurement():
            raise IntentRejected("SOURCE_MISMATCH")
        source = self.repo.source_for_consultation(c.id)
        if source is None or source.id != manifest.id or any(
                getattr(source, k) != v for k, v in manifest.measurement().items() if k != "audio_id"):
            raise IntentRejected("SOURCE_MISMATCH")
        self.repo.mark_input_verified(c, r, a, lease, manifest, verified.descriptor.evidence)

    def release_retry(self, lease, *, cleanup_confirmed):
        c, r, _ = self.owned(lease)
        return self.repo.release_retry(c, r, lease, cleanup_confirmed=cleanup_confirmed)

    def fail_input(self, lease, code, *, cleanup_confirmed):
        c, r, _ = self.owned(lease)
        return self.repo.fail_input(c, r, lease, code, cleanup_confirmed=cleanup_confirmed)

    def request_cancel(self, consultation_id, run_id, actor):
        c, r, _ = self.repo.lock_run(consultation_id, run_id)
        checked_policy(self.auth.requester, c, actor)
        return self.repo.request_cancel(c, r, actor)

    def acknowledge_cancel(self, lease, *, cleanup_confirmed):
        c, r, _ = self.owned(lease, cancellation=True)
        return self.repo.acknowledge_cancel(c, r, lease, cleanup_confirmed=cleanup_confirmed)

    def reconcile(self, consultation_id, run_id, actor):
        c, r, a = self.repo.lock_run(consultation_id, run_id)
        checked_policy(self.auth.maintenance, c, actor)
        try:
            checked_policy(self.auth.requester, c, r.requested_by)
            authorized = True
        except IntentRejected as error:
            if error.code != "FORBIDDEN":
                raise
            authorized = False
        return self.repo.reconcile(c, r, a, actor, requester_authorized=authorized)

    def acknowledge_cleanup(self, consultation_id, run_id, attempt_id, actor, proof):
        c, _, _ = self.repo.lock_run(consultation_id, run_id)
        a = self.repo.session.scalar(sa.select(ProcessingAttempt).where(
            ProcessingAttempt.id == attempt_id, ProcessingAttempt.run_id == run_id,
            ProcessingAttempt.consultation_id == consultation_id).with_for_update()
            .execution_options(populate_existing=True))
        checked_policy(self.auth.maintenance, c, actor)
        if a is None or a.finished_at is None:
            raise IntentRejected("NOT_ELIGIBLE")
        checked_policy(self.auth.stop_proof, a, proof)
        return self.repo.acknowledge_cleanup(c, a.id, actor, proof)
