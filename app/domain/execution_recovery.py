"""Internal metadata contracts for B6. Correlation values confer no authority."""
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import re
from uuid import UUID

from app.domain.processing_intent import WorkerLease
from app.domain.transcription_execution import require


def identifiers(*values):
    require(all(isinstance(value, UUID) for value in values), 'POLICY_REQUIRED')


def valid_digest(value):
    return type(value) is str and re.fullmatch(r'[0-9a-f]{64}', value) is not None


def valid_time(value):
    return isinstance(value, datetime) and value.utcoffset() is not None


@dataclass(frozen=True, repr=False)
class ExecutionKey:
    consultation_id: UUID
    run_id: UUID
    attempt_id: UUID
    execution_id: UUID

    def __post_init__(self):
        identifiers(self.consultation_id, self.run_id, self.attempt_id, self.execution_id)


@dataclass(frozen=True, repr=False)
class ExpectedStart:
    key: ExecutionKey
    source_id: UUID
    input_hash: str
    execution_policy_hash: str
    supervisor_instance_id: UUID
    host_boot_id: UUID
    worker_session_id: UUID
    admission_id: UUID

    def __post_init__(self):
        require(isinstance(self.key, ExecutionKey), 'POLICY_REQUIRED')
        identifiers(self.source_id, self.supervisor_instance_id, self.host_boot_id,
                    self.worker_session_id, self.admission_id)
        require(valid_digest(self.input_hash) and valid_digest(self.execution_policy_hash), 'POLICY_REQUIRED')

    def matches(self, record):
        return (
            record.id == self.key.execution_id
            and all(getattr(record, field) == getattr(self, field) for field in (
                'source_id', 'input_hash', 'execution_policy_hash', 'supervisor_instance_id',
                'host_boot_id', 'worker_session_id', 'admission_id',
            ))
        )


@dataclass(frozen=True, repr=False)
class ExpectedAck:
    key: ExecutionKey
    content_hash: str
    binding_hash: str

    def __post_init__(self):
        require(isinstance(self.key, ExecutionKey), 'POLICY_REQUIRED')
        require(valid_digest(self.content_hash) and valid_digest(self.binding_hash), 'POLICY_REQUIRED')


class ObservationKind(Enum):
    COMMITTED = 'committed'
    ABSENT = 'absent'
    CONFLICT = 'conflict'
    INDETERMINATE = 'indeterminate'
    UNAVAILABLE = 'unavailable'


@dataclass(frozen=True)
class Observation:
    kind: ObservationKind
    recorded_at: datetime | None = None

    def __post_init__(self):
        require(isinstance(self.kind, ObservationKind), 'POLICY_REQUIRED')
        require(valid_time(self.recorded_at) if self.kind is ObservationKind.COMMITTED
                else self.recorded_at is None, 'POLICY_REQUIRED')


def observe_record(record, expected):
    if record is None:
        return Observation(ObservationKind.ABSENT)
    if not isinstance(record.id, UUID) or not valid_time(record.started_at):
        return Observation(ObservationKind.INDETERMINATE)
    if record.id != expected.key.execution_id:
        return Observation(ObservationKind.CONFLICT)
    timestamp, content, binding = (record.result_recorded_at, record.candidate_content_hash,
                                   record.candidate_binding_hash)
    ack_absent = timestamp is None and content is None and binding is None
    if not ack_absent and not (valid_time(timestamp) and timestamp >= record.started_at
                               and valid_digest(content) and valid_digest(binding)):
        return Observation(ObservationKind.INDETERMINATE)
    if isinstance(expected, ExpectedStart):
        if not (valid_digest(record.input_hash) and valid_digest(record.execution_policy_hash)
                and all(isinstance(value, UUID) for value in (
                    record.source_id, record.supervisor_instance_id, record.host_boot_id,
                    record.worker_session_id, record.admission_id,
                ))):
            return Observation(ObservationKind.INDETERMINATE)
        if not expected.matches(record):
            return Observation(ObservationKind.CONFLICT)
        return Observation(ObservationKind.COMMITTED, record.started_at)
    if ack_absent:
        return Observation(ObservationKind.ABSENT)
    if (content, binding) != (expected.content_hash, expected.binding_hash):
        return Observation(ObservationKind.CONFLICT)
    return Observation(ObservationKind.COMMITTED, timestamp)


class TransactionOutcome(Enum):
    COMMITTED = 'committed'
    ROLLED_BACK = 'rolled_back'
    UNRESOLVED = 'unresolved'


@dataclass(frozen=True, repr=False)
class PendingExecution:
    """The trusted submitter associates this operation ID with one transaction."""
    operation_id: UUID
    lease: WorkerLease
    start: ExpectedStart
    ack: ExpectedAck | None = None

    def __post_init__(self):
        identifiers(self.operation_id)
        require(isinstance(self.lease, WorkerLease) and isinstance(self.start, ExpectedStart), 'POLICY_REQUIRED')
        key = self.start.key
        require((key.consultation_id, key.run_id, key.attempt_id) ==
                (self.lease.consultation_id, self.lease.run_id, self.lease.attempt_id), 'POLICY_REQUIRED')
        require(self.ack is None or (isinstance(self.ack, ExpectedAck) and self.ack.key == key),
                'POLICY_REQUIRED')


@dataclass(frozen=True, repr=False)
class TransactionSettlement:
    """Returned only by the trusted transaction-settlement port."""
    operation: PendingExecution
    outcome: TransactionOutcome


@dataclass(frozen=True, repr=False)
class RecoveryStopProof:
    """Opaque attestation checked by the mandatory independent stop verifier."""
    operation: PendingExecution
    evidence: object

    @property
    def execution_id(self):
        return self.operation.start.key.execution_id
