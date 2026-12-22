"""Pure intent contracts, without database/provider initialization."""
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from app.domain.processing_intent import IntentRequest, FrozenPolicy, lease_deadlines


def request(**changes):
    values = dict(consultation_id=UUID(int=1), audio_id=UUID(int=2),
                  requested_by=UUID(int=3), expected_version=1, key="one",
                  policy=FrozenPolicy("local-v1", "faster-whisper", "tiny", None))
    return IntentRequest(**(values | changes))


def test_request_identity_excludes_key_but_includes_actor_version_policy():
    a = request()
    assert a.request_hash == request(key="two").request_hash
    for changes in (dict(requested_by=UUID(int=4)), dict(expected_version=2),
                    dict(policy=FrozenPolicy("local-v2", "faster-whisper", "tiny", None))):
        assert a.request_hash != request(**changes).request_hash


@pytest.mark.parametrize("key", ["", " ", "x\n", "é", "x" * 129])
def test_invalid_keys(key):
    with pytest.raises(ValueError):
        request(key=key)


@pytest.mark.parametrize("version", [True, 0, -1, 1.0])
def test_no_version_coercion(version):
    with pytest.raises(ValueError):
        request(expected_version=version)


def test_capped_lease_and_strict_deadline():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    hard, lease = lease_deadlines(now, now + timedelta(seconds=70))
    assert hard == lease == now + timedelta(seconds=70)
    with pytest.raises(ValueError):
        lease_deadlines(now, now)


def test_request_golden_and_immutable_options():
    policy = request().policy
    assert request().request_hash == '8da2cf9b374d5bfd52a73f4920e16bc74edcaf98b0ce7ded1726c3b60fd6a451'
    options = {'beam_size': 5}
    frozen = FrozenPolicy('local-v1', 'faster-whisper', 'tiny', None, options)
    options['beam_size'] = 6
    assert frozen.configuration['beam_size'] == 5
    with pytest.raises(TypeError):
        frozen.configuration['beam_size'] = 7


@pytest.mark.parametrize('configuration', [{'unknown': 'clinical-text'}, {'beam_size': True},
    {'temperature': float('nan')}, {'vad_filter': 1}, {'compute_type': 'path/to/provider'}])
def test_policy_rejects_unsupported_or_malformed_options(configuration):
    with pytest.raises(ValueError):
        FrozenPolicy('local-v1', 'faster-whisper', 'tiny', None, configuration)


def test_input_hash_binds_full_measurements_heads_and_ignores_surrogate_ids():
    from dataclasses import replace
    from uuid import uuid4
    from app.domain.processing_intent import SourceManifest, input_hash
    from app.domain.audio_input import AudioDescriptor
    from app.domain.transcript_persistence import VerifiedAudioEvidence
    req = request()
    e = VerifiedAudioEvidence(req.audio_id, 'a'*64, 204, 'snapshot-sha256-v1', 10, 'pcm-wave-frames-v1')
    descriptor = AudioDescriptor(uuid4(), e, 'riff-pcm-v1', 8000, 1, 2, 80)
    source = SourceManifest(uuid4(), req.consultation_id, req.audio_id, descriptor)
    heads = dict(transcript=None,soap=None,icd=None)
    hashed = input_hash(req,source,heads)
    assert hashed == input_hash(req,replace(source,id=uuid4(),descriptor=replace(descriptor,snapshot_id=uuid4())),heads)
    assert hashed != input_hash(req,source,heads | {'transcript':UUID(int=4)})
    assert hashed != input_hash(req,replace(source,descriptor=replace(descriptor,evidence=replace(e,binding_origin='other-v1'))),heads)
    with pytest.raises(ValueError):
        input_hash(req,replace(source,consultation_id=uuid4()),heads)
