from importlib import import_module
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError


def unique_error(sqlstate="23505", constraint="transcripts_audio_id_key",
                 table="transcripts", schema="public"):
    original = Exception("synthetic integrity failure")
    original.pgcode = sqlstate
    original.diag = SimpleNamespace(
        constraint_name=constraint, table_name=table, schema_name=schema,
    )
    return IntegrityError(None, None, original)


@pytest.mark.parametrize("winner_exists", [True, False])
def test_duplicate_race_rolls_back_before_reading_in_a_new_session(v1, monkeypatch, winner_exists):
    module = import_module("app.repositories.transcript_repository")
    db = Mock()
    error = unique_error()
    db.commit.side_effect = error
    pending = SimpleNamespace(audio_id=uuid4())
    winner = object() if winner_exists else None
    clean_session = MagicMock()
    fresh_db = clean_session.__enter__.return_value
    fresh_db.query.return_value.filter.return_value.one_or_none.return_value = winner

    def open_clean_session(**kwargs):
        db.rollback.assert_called_once_with()
        assert kwargs == {"bind": db.get_bind.return_value}
        return clean_session

    monkeypatch.setattr(module, "Session", open_clean_session)
    repository = module.TranscriptRepository(db)

    if winner_exists:
        assert repository.create(pending) is winner
    else:
        with pytest.raises(IntegrityError) as caught:
            repository.create(pending)
        assert caught.value is error

    db.add.assert_called_once_with(pending)
    db.commit.assert_called_once_with()
    db.query.assert_not_called()
    db.refresh.assert_not_called()
    fresh_db.query.return_value.filter.return_value.one_or_none.assert_called_once_with()
    predicate, = fresh_db.query.return_value.filter.call_args.args
    assert predicate.right.value == pending.audio_id
    clean_session.__exit__.assert_called_once()


@pytest.mark.parametrize("detail", [
    {"sqlstate": "23503"},
    {"constraint": "transcripts_pkey"},
    {"table": "soap_notes"},
    {"schema": "other"},
])
def test_unrelated_integrity_errors_propagate(v1, monkeypatch, detail):
    module = import_module("app.repositories.transcript_repository")
    db = Mock()
    error = unique_error(**detail)
    db.commit.side_effect = error
    clean_session = Mock(side_effect=AssertionError("Unexpected recovery session"))
    monkeypatch.setattr(module, "Session", clean_session)

    with pytest.raises(IntegrityError) as caught:
        module.TranscriptRepository(db).create(SimpleNamespace(audio_id=uuid4()))

    assert caught.value is error
    clean_session.assert_not_called()
