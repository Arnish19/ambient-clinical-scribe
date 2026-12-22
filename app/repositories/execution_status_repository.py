"""One PostgreSQL statement for scoped execution metadata and current grants."""
import sqlalchemy as sa

from app.database.models.v2.processing import ProcessingAttempt, ProcessingRun
from app.database.models.v2.processing_execution import ProcessingExecution
from app.database.models.v2.shared import AudioAccessGrant, Consultation, ConsultationGrant, ReviewPrincipal


def status_statement(actor_id, audio_id, key):
    consultation = Consultation.__table__
    run = ProcessingRun.__table__
    attempt = ProcessingAttempt.__table__
    execution = ProcessingExecution.__table__
    requester = ReviewPrincipal.__table__.alias('requester')
    service = ReviewPrincipal.__table__.alias('status_service')
    grant = ConsultationGrant.__table__
    audio_grant = AudioAccessGrant.__table__

    def consultation_permission(permission):
        return sa.exists(sa.select(grant.c.id).where(
            grant.c.consultation_id == consultation.c.id, grant.c.principal_id == requester.c.id,
            grant.c.permission == permission,
        ))

    audio_read = sa.exists(sa.select(audio_grant.c.id).where(
        audio_grant.c.audio_id == consultation.c.audio_id, audio_grant.c.principal_id == requester.c.id,
        audio_grant.c.permission == 'read',
    ))
    scoped = sa.select(
        attempt.c.id.label('authorized_attempt_id'),
        *(execution.c[name] for name in (
            'id', 'source_id', 'input_hash', 'execution_policy_hash', 'started_at',
            'supervisor_instance_id', 'host_boot_id', 'worker_session_id', 'admission_id',
            'result_recorded_at', 'candidate_content_hash', 'candidate_binding_hash',
        )),
    ).select_from(
        consultation.join(run, run.c.consultation_id == consultation.c.id)
        .join(attempt, sa.and_(attempt.c.consultation_id == consultation.c.id, attempt.c.run_id == run.c.id))
        .join(requester, requester.c.id == run.c.requested_by)
        .join(service, service.c.id == actor_id)
        .outerjoin(execution, sa.and_(execution.c.consultation_id == consultation.c.id,
                                     execution.c.run_id == run.c.id, execution.c.attempt_id == attempt.c.id))
    ).where(
        consultation.c.id == key.consultation_id, consultation.c.audio_id == audio_id,
        run.c.id == key.run_id, attempt.c.id == key.attempt_id,
        requester.c.active.is_(True),
        sa.or_(requester.c.kind != 'demo', consultation.c.mode == 'demo'),
        service.c.active.is_(True), service.c.kind == 'service',
        consultation_permission('read'), consultation_permission('edit'), audio_read,
    ).subquery()
    version = sa.select(sa.literal_column('version_num')).select_from(
        sa.table('alembic_version', schema='public'),
    ).scalar_subquery()
    # The anchor returns transaction and schema state even for a denied lookup.
    anchor = sa.select(sa.literal(1)).subquery()
    return sa.select(
        version.label('revision'), sa.func.pg_is_in_recovery().label('replica'),
        sa.func.current_setting('transaction_read_only').label('read_only'),
        sa.func.current_setting('transaction_isolation').label('isolation'), *scoped.c,
    ).select_from(anchor.outerjoin(scoped, sa.true()))
