"""Authorization/replay boundary tests; no clinical identities or IO."""
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.domain.processing_intent import IntentRejected
from app.domain.revisions import IdempotencyConflict
from app.services.processing.intent_commands import IntentCommands, SQLIntentAuthorization
from tests.unit.test_processing_intent import request


def commands():
    req = request()
    consultation = SimpleNamespace(id=req.consultation_id, audio_id=req.audio_id, version=200)
    repo, auth = Mock(), Mock()
    for name in ('requester','worker','maintenance','stop_owner','policy','stop_proof'):
        getattr(auth,name).return_value=None
    repo.lock_run.return_value = (consultation, None, None)
    repo.get_by_key.return_value = None
    return req, repo, auth, IntentCommands(repo, auth)


def test_authorized_replay_precedes_source_access_stale_version_and_current_policy():
    req, repo, auth, command = commands()
    existing = SimpleNamespace(request_hash=req.request_hash, status='failed')
    repo.get_by_key.return_value = existing
    assert command.admit(req, None) is existing
    auth.requester.assert_called_once()
    auth.policy.assert_not_called()
    repo.register_source.assert_not_called()
    repo.insert_intent.assert_not_called()


def test_same_key_with_different_hash_conflicts_without_source_work():
    req, repo, _, command = commands()
    repo.get_by_key.return_value = SimpleNamespace(request_hash='f'*64)
    with pytest.raises(IdempotencyConflict):
        command.admit(req, None)
    repo.register_source.assert_not_called()


def test_revoked_actor_cannot_replay_or_discover_run():
    req, repo, auth, command = commands()
    auth.requester.side_effect = IntentRejected('FORBIDDEN')
    with pytest.raises(IntentRejected, match='FORBIDDEN'):
        command.preflight(req)
    repo.get_by_key.assert_not_called()


def test_cross_audio_binding_rejected_before_any_source_registration():
    req, repo, _, command = commands()
    repo.lock_run.return_value[0].audio_id = uuid4()
    with pytest.raises(IntentRejected, match='SOURCE_MISMATCH'):
        command.admit(req, None)
    repo.get_by_key.assert_not_called()


def test_authorization_ports_have_no_default_allow():
    with pytest.raises(IntentRejected, match='POLICY_REQUIRED'):
        IntentCommands(Mock(), None)
    with pytest.raises(TypeError):
        SQLIntentAuthorization(Mock())
    with pytest.raises(IntentRejected, match='POLICY_REQUIRED'):
        SQLIntentAuthorization(Mock(), require_service_scope=None, require_policy=None, require_stop_proof=None)


@pytest.mark.parametrize('principal', [None, SimpleNamespace(active=False,kind='human'),
    SimpleNamespace(active=True,kind='demo')])
def test_inactive_missing_or_mode_invalid_principals_are_rejected(principal):
    session=Mock()
    session.scalar.return_value = principal
    auth=SQLIntentAuthorization(session, require_service_scope=Mock(), require_policy=Mock(), require_stop_proof=Mock())
    with pytest.raises(IntentRejected, match='FORBIDDEN'):
        auth.requester(SimpleNamespace(mode='clinical'), uuid4())


@pytest.mark.parametrize('permissions,source', [(['read'],uuid4()), (['edit'],uuid4()), (['read','edit'],None)])
def test_requester_requires_both_consultation_permissions_and_audio_read(permissions,source):
    session=Mock()
    session.scalar.side_effect=[SimpleNamespace(active=True,kind='human'),source]
    session.scalars.return_value=permissions
    auth=SQLIntentAuthorization(session, require_service_scope=Mock(), require_policy=Mock(), require_stop_proof=Mock())
    with pytest.raises(IntentRejected,match='FORBIDDEN'):
        auth.requester(SimpleNamespace(id=uuid4(), audio_id=uuid4(),mode='clinical'),uuid4())


def test_positive_grants_are_scoped_and_held_against_revocation():
    session=Mock()
    session.scalar.side_effect=[SimpleNamespace(active=True,kind='human'),uuid4()]
    session.scalars.return_value=['read','edit']
    auth=SQLIntentAuthorization(session, require_service_scope=Mock(), require_policy=Mock(), require_stop_proof=Mock())
    c, actor=SimpleNamespace(id=uuid4(),audio_id=uuid4(),mode='clinical'),uuid4()
    auth.requester(c,actor)
    from sqlalchemy.dialects import postgresql
    sql='\n'.join(str(call.args[0].compile(dialect=postgresql.dialect(), compile_kwargs={'literal_binds':True}))
                  for call in session.scalar.call_args_list+session.scalars.call_args_list)
    assert str(c.id) in sql and str(c.audio_id) in sql and str(actor) in sql
    assert sql.count('FOR SHARE')==3


def test_maintenance_can_fail_revoked_request_without_requiring_requester_authority():
    _,repo,auth,command=commands()
    c,r,a=SimpleNamespace(id=uuid4()),SimpleNamespace(requested_by=uuid4()),None
    repo.lock_run.return_value=(c,r,a)
    auth.requester.side_effect=IntentRejected('FORBIDDEN')
    command.reconcile(c.id,uuid4(),uuid4())
    assert repo.reconcile.call_args.kwargs=={'requester_authorized':False}
    auth.maintenance.assert_called_once()


@pytest.mark.parametrize('invalid_result',[False,True])
def test_boolean_policy_adapters_cannot_accidentally_authorize(invalid_result):
    req,repo,auth,command=commands()
    auth.requester.return_value=invalid_result
    with pytest.raises(IntentRejected,match='POLICY_REQUIRED'):
        command.preflight(req)
    repo.get_by_key.assert_not_called()


@pytest.mark.parametrize('invalid_result',[False,True])
def test_service_scope_adapter_must_obey_raise_on_denial_contract(invalid_result):
    from app.domain.processing_intent import WorkerIdentity
    session=Mock()
    session.scalar.return_value=SimpleNamespace(active=True,kind='service')
    auth=SQLIntentAuthorization(session,require_service_scope=lambda *args:invalid_result,
        require_policy=lambda p:None,require_stop_proof=lambda *args:None)
    with pytest.raises(IntentRejected,match='POLICY_REQUIRED'):
        auth.stop_owner(SimpleNamespace(id=uuid4(),mode='clinical'),WorkerIdentity(uuid4(),uuid4()))
