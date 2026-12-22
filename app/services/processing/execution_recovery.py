"""Read-only observation and explicit metadata-only recovery for B6."""
from dataclasses import dataclass
import math
from threading import Lock
from time import monotonic
from uuid import UUID

import sqlalchemy as sa

from app.domain.execution_recovery import (
    ExpectedAck, ExpectedStart, Observation, ObservationKind, PendingExecution,
    RecoveryStopProof, TransactionOutcome, TransactionSettlement, observe_record,
)
from app.domain.processing_intent import checked_policy
from app.domain.transcription_execution import require
from app.repositories.execution_status_repository import status_statement
from app.repositories.processing_execution_repository import VERSION


@dataclass(frozen=True, repr=False)
class StatusGrant:
    """Affirmative scoped decision from the trusted status authorization port."""
    audio_id: UUID
    revision: int
    valid_until: float

    def current(self):
        return (isinstance(self.audio_id, UUID) and type(self.revision) is int and self.revision >= 0
                and valid_deadline(self.valid_until))


def valid_deadline(value):
    return type(value) in (int, float) and math.isfinite(value) and monotonic() < value


class ExecutionStatusReader:
    """The factory yields a fresh Core connection inside a caller-owned transaction.

    Trusted composition authenticates the primary and actor, bounds transport,
    and supplies the dedicated scope policy. The policy revision must advance
    for every scope change. The reader itself never opens an engine or commits.
    """

    def __init__(self, transaction_factory, *, authorize_status, require_transaction_policy):
        require(all(callable(port) for port in (transaction_factory, authorize_status,
                                              require_transaction_policy)), 'POLICY_REQUIRED')
        self.transaction_factory = transaction_factory
        self.authorize_status = authorize_status
        self.require_transaction_policy = require_transaction_policy

    def read_start(self, actor, expected):
        require(isinstance(expected, ExpectedStart), 'POLICY_REQUIRED')
        return self._read(actor, expected)

    def read_ack(self, actor, expected):
        require(isinstance(expected, ExpectedAck), 'POLICY_REQUIRED')
        return self._read(actor, expected)

    def _grant(self, actor, key):
        try:
            if isinstance(actor, UUID):
                grant = self.authorize_status(actor, key.consultation_id, 'transcription.status')
                if isinstance(grant, StatusGrant) and grant.current():
                    return grant
        except Exception:
            return None
        return None

    def _read(self, actor, expected):
        key = expected.key
        before = self._grant(actor, key)
        if before is None:
            return Observation(ObservationKind.UNAVAILABLE)
        try:
            checked_policy(self.require_transaction_policy)
            with self.transaction_factory() as connection:
                require(connection.in_transaction() and not connection.in_nested_transaction(), 'POLICY_REQUIRED')
                connection.execute(sa.text('SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ ONLY'))
                row = connection.execute(status_statement(actor, before.audio_id, key)).one()
                if (row.revision != VERSION or row.replica is not False or row.read_only != 'on'
                        or row.isolation != 'read committed'):
                    return Observation(ObservationKind.INDETERMINATE)
                if row.authorized_attempt_id != key.attempt_id:
                    return Observation(ObservationKind.UNAVAILABLE)
                observation = observe_record(row if row.id is not None else None, expected)
        except Exception:
            return Observation(ObservationKind.INDETERMINATE)

        after = self._grant(actor, key)
        if (after is None or not before.current() or before.audio_id != after.audio_id
                or before.revision != after.revision):
            return Observation(ObservationKind.UNAVAILABLE)
        return observation


@dataclass(frozen=True)
class RecoveryResult:
    outcome: TransactionOutcome
    released: bool = False


class ExecutionRecovery:
    """Explicit recovery using trusted transport, proof and admission ports.

    submit invokes the bounded original writer once and binds it to the operation.
    It does not retain the callback or plaintext after the writer returns.
    settle returns authoritative evidence for that exact operation or None.
    submit_cleanup invokes the idempotent maintenance UOW only after establishing
    that any earlier cleanup transaction for this attempt is no longer pending.
    verify_stop validates the opaque proof and returns a monotonic validity
    deadline guaranteed through that instant. This contract needs a production
    supervisor and transport implementation before deployment.
    release_admission reauthorizes and atomically resolves the exact reservation,
    including idempotent readback if a prior release reply was lost.
    """

    def __init__(self, status, maintenance, *, submit, settle, submit_cleanup, verify_stop,
                 require_quarantined, release_admission):
        require(all(callable(port) for port in (
            getattr(status, 'read_start', None), getattr(status, 'read_ack', None),
            getattr(maintenance, 'recover_settled', None), submit, settle, submit_cleanup, verify_stop,
            require_quarantined, release_admission,
        )), 'POLICY_REQUIRED')
        self.status, self.maintenance = status, maintenance
        self.submit, self.settle, self.verify_stop = submit, settle, verify_stop
        self.submit_cleanup = submit_cleanup
        self.require_quarantined, self.release_admission = require_quarantined, release_admission
        self._lock = Lock()

    def recover(self, actor, pending, proof):
        unresolved = RecoveryResult(TransactionOutcome.UNRESOLVED)
        require(isinstance(pending, PendingExecution), 'POLICY_REQUIRED')
        if not self._lock.acquire(blocking=False):
            return unresolved
        outcome = unresolved
        try:
            checked_policy(self.require_quarantined, pending)
            settlement = self.settle(pending)
            settled = (isinstance(settlement, TransactionSettlement) and settlement.operation == pending
                       and settlement.outcome in (TransactionOutcome.COMMITTED, TransactionOutcome.ROLLED_BACK))
            start = self.status.read_start(actor, pending.start)
            if pending.ack is not None and start.kind is not ObservationKind.COMMITTED:
                return unresolved
            observed = self.status.read_ack(actor, pending.ack) if pending.ack is not None else start
            if observed.kind is ObservationKind.COMMITTED:
                outcome = RecoveryResult(TransactionOutcome.COMMITTED)
            elif (observed.kind is ObservationKind.ABSENT and settled
                  and settlement.outcome is TransactionOutcome.ROLLED_BACK):
                outcome = RecoveryResult(TransactionOutcome.ROLLED_BACK)
            if not settled or outcome == unresolved or not isinstance(proof, RecoveryStopProof):
                return outcome
            if proof.operation != pending or proof.evidence is None:
                return outcome
            deadline = self.verify_stop(pending, proof)
            if not valid_deadline(deadline):
                return outcome

            def require_valid_stop():
                require(valid_deadline(deadline), 'POLICY_REQUIRED')

            submitted = confirmed = False

            def cleanup():
                nonlocal submitted, confirmed
                require(not submitted, 'POLICY_REQUIRED')
                submitted = True
                require_valid_stop()
                self.maintenance.recover_settled(pending, outcome.outcome, proof, require_valid_stop)
                confirmed = True

            checked_policy(self.submit_cleanup, pending, cleanup)
            require(confirmed, 'EXECUTION_OUTCOME_UNKNOWN')
            if valid_deadline(self.verify_stop(pending, proof)):
                checked_policy(self.release_admission, pending, proof)
                return RecoveryResult(outcome.outcome, released=True)
            return outcome
        except Exception:
            # Raw driver, proof and policy messages must not leave this boundary.
            return outcome
        finally:
            self._lock.release()
