"""Explicit fifth-revision registration; contains execution metadata, never text."""
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB,UUID

from app.database.models.v2.shared import V2Base,identifier
from app.database.models.v2.processing import ProcessingRun,scoped_fk,col,check

EXECUTION_TABLES=('processing_attempt_executions',)
PHASE_CHECKS_V4={c.name:str(c.sqltext) for c in ProcessingRun.__table__.constraints
                 if isinstance(c,sa.CheckConstraint) and c.name in {'ck_run_state','ck_run_phase'}}
PHASE_CHECKS_V5={name:sql.replace("'input_verified','retry_wait'","'input_verified','executing','result_recorded','retry_wait'")
    .replace("'input_verified','cancelling'","'input_verified','executing','result_recorded','cancelling'")
    for name,sql in PHASE_CHECKS_V4.items()}
for constraint in ProcessingRun.__table__.constraints:
    if constraint.name in PHASE_CHECKS_V5:
        constraint.sqltext=sa.text(PHASE_CHECKS_V5[constraint.name])


class ProcessingExecution(V2Base):
    __table__=sa.Table('processing_attempt_executions',V2Base.metadata,
        identifier(),col('attempt_id',UUID(as_uuid=True)),col('run_id',UUID(as_uuid=True)),
        col('consultation_id',UUID(as_uuid=True)),col('source_id',UUID(as_uuid=True)),
        col('input_hash',sa.String(64)),col('execution_policy_hash',sa.String(64)),
        col('runtime_profile',JSONB),col('started_at',sa.DateTime(timezone=True)),
        col('supervisor_instance_id',UUID(as_uuid=True)),col('host_boot_id',UUID(as_uuid=True)),
        col('worker_session_id',UUID(as_uuid=True)),col('admission_id',UUID(as_uuid=True)),
        col('result_recorded_at',sa.DateTime(timezone=True),nullable=True),
        col('candidate_content_hash',sa.String(64),nullable=True),col('candidate_binding_hash',sa.String(64),nullable=True),
        scoped_fk(['attempt_id','run_id','consultation_id'],'processing_attempts',
            ['id','run_id','consultation_id'],'fk_execution_attempt'),
        scoped_fk(['source_id','consultation_id'],'transcription_sources',['id','consultation_id'],'fk_execution_source'),
        sa.UniqueConstraint('attempt_id',name='uq_execution_attempt'),
        check('ck_execution_hashes',"input_hash ~ '^[0-9a-f]{64}$' AND execution_policy_hash ~ '^[0-9a-f]{64}$'"),
        check('ck_execution_runtime',"jsonb_typeof(runtime_profile)='object' AND octet_length(runtime_profile::text)<=8192"),
        check('ck_execution_result',"(result_recorded_at IS NULL AND candidate_content_hash IS NULL AND candidate_binding_hash IS NULL) OR (result_recorded_at IS NOT NULL AND result_recorded_at>=started_at AND candidate_content_hash IS NOT NULL AND candidate_binding_hash IS NOT NULL AND candidate_content_hash ~ '^[0-9a-f]{64}$' AND candidate_binding_hash ~ '^[0-9a-f]{64}$')"),
        sa.Index('ix_execution_attempt_scope','attempt_id','run_id','consultation_id'),
        sa.Index('ix_execution_source_scope','source_id','consultation_id'))
