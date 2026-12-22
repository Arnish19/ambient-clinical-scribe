"""Synthetic candidate contracts; no provider/database initialization."""
from dataclasses import replace
from uuid import uuid4

import pytest

from app.domain.transcription_execution import RuntimeProfile, CandidateBinding, build_candidate, ExecutionError
from app.domain.audio_input import AudioDescriptor
from app.domain.processing_intent import SourceManifest
from app.domain.transcript_persistence import VerifiedAudioEvidence


def inputs():
    audio,cid=uuid4(),uuid4()
    evidence=VerifiedAudioEvidence(audio,'a'*64,204,'snapshot-sha256-v1',10,'pcm-wave-frames-v1')
    source=SourceManifest(uuid4(),cid,audio,AudioDescriptor(uuid4(),evidence,'riff-pcm-v1',8000,1,2,80))
    runtime=RuntimeProfile('fake-v1','fake-adapter-v1','fake-asr','builtin-fake-v1',
        'scripted-success-v1',None,{},'b'*64,'fake-asr-stream-v1')
    binding=CandidateBinding(cid,uuid4(),uuid4(),uuid4(),source.id,'c'*64,'d'*64,runtime.policy_hash('d'*64))
    return source,runtime,binding


def test_content_and_binding_are_stable_without_snapshot_identity():
    source,runtime,binding=inputs()
    raw=[dict(start='0.001',end='0.009',text=' synthetic ')]
    first=build_candidate(binding,source,runtime,raw,'en')
    second=build_candidate(binding,replace(source,descriptor=replace(source.descriptor,snapshot_id=uuid4())),runtime,raw,'en')
    assert first.content_hash==second.content_hash and first.binding_hash==second.binding_hash
    assert 'synthetic' not in repr(first)
    assert first.binding_hash!=build_candidate(replace(binding,attempt_id=uuid4()),source,runtime,raw,'en').binding_hash


@pytest.mark.parametrize('start,end',[('0','0'),('-1','1'),('NaN','1'),('0','0.011'),(True,'0.01'),('1e-9','0.01')])
def test_malformed_times_reject_whole_candidate(start,end):
    source,runtime,binding=inputs()
    with pytest.raises(ExecutionError):
        build_candidate(binding,source,runtime,[dict(start=start,end=end,text='synthetic')],'en')


@pytest.mark.parametrize('language',['','  ','x\0y','é'*65,'\ud800'])
def test_language_rejected_without_coercion(language):
    source,runtime,binding=inputs()
    with pytest.raises(ExecutionError,match='PROVIDER_OUTPUT_INVALID'):
        build_candidate(binding,source,runtime,[],language)


@pytest.mark.parametrize('segments',[
    [{'start':'0','end':'0.001','text':'x','speaker':'invented'}],
    [{'start':'0','end':'0.001','text':'\0'}],
    [{'start':'0','end':'0.001','text':'x'*10001}],
    [{'start':'0','end':'0.001','text':False}],
    [{'start':'0','end':'0.001','text':'\ud800'}],
])
def test_malformed_segment_fields_fail_as_a_whole(segments):
    source,runtime,binding=inputs()
    with pytest.raises(ExecutionError): build_candidate(binding,source,runtime,segments,'en')


def test_ack_recomputes_digest_and_rejects_forgery():
    from app.domain.transcription_execution import validate_candidate
    source,runtime,binding=inputs()
    candidate=build_candidate(binding,source,runtime,[],'en')
    validate_candidate(candidate)
    with pytest.raises(ExecutionError,match='ACK_CONFLICT'):
        validate_candidate(replace(candidate,content_hash='0'*64))


def test_order_gaps_overlaps_blank_and_empty_are_preserved():
    source,runtime,binding=inputs()
    raw=[dict(start='0.006',end='0.009',text=' late '),
         dict(start='0.0011',end='0.0041',text='  '),
         dict(start='0.003',end='0.005',text='overlap')]
    c=build_candidate(binding,source,runtime,raw,' en ')
    assert [(s.source_index,s.start_ms,s.end_ms,s.text,s.speaker_label) for s in c.transcript.segments]==[
        (1,1,5,'  ',None),(2,3,5,'overlap',None),(0,6,9,' late ',None)]
    assert c.transcript.language==' en '
    assert not build_candidate(binding,source,runtime,[],'en').transcript.segments


@pytest.mark.parametrize('change',[{'provider':'faster-whisper'}, {'model':'tiny'}, {'model_digest':'a'*64},
    {'worker_code_sha256':'INVALID'}, {'configuration':{'password':'hidden'}},
    {'configuration':{'beam_size':True}}, {'configuration':{'temperature':float('nan')}}])
def test_runtime_is_fake_only_strict_and_frozen(change):
    source,runtime,binding=inputs()
    with pytest.raises(ValueError): replace(runtime,**change)
    with pytest.raises(TypeError): runtime.configuration['new']='value'


def test_candidate_content_hash_equals_real_b2_bundle_projection():
    from app.domain.transcript_persistence import MachineRevisionContext,build_machine_bundle
    source,runtime,binding=inputs()
    c=build_candidate(binding,source,runtime,[dict(start='0.001',end='0.009',text='synthetic')],'en')
    context=MachineRevisionContext(binding.consultation_id,uuid4(),1,None,uuid4(),dict(
        provider=runtime.provider,package_version=runtime.package_version,model=runtime.model,
        model_digest=None,configuration={}))
    bundle=build_machine_bundle(c.transcript,source=source.descriptor.evidence,revision=context)
    assert bundle.content_hash==c.content_hash


@pytest.mark.parametrize('count',[14000,20000])
def test_worst_case_candidate_allocation_stays_within_reserved_32_mib(count):
    import tracemalloc
    from app.domain.transcription_execution import RawAsrResult
    source,runtime,binding=inputs()
    tracemalloc.start()
    try:
        wire=[dict(start='0',end='0.001',text='') for _ in range(count)]
        raw=RawAsrResult(tuple(wire),'en',runtime,'a'*64,204)
        del wire
        try: candidate=build_candidate(binding,source,runtime,raw.segments,raw.language)
        except ExecutionError as error: assert error.code=='PROVIDER_OUTPUT_INVALID'
        else: assert len(candidate.transcript.segments)==count
        assert tracemalloc.get_traced_memory()[1]<=32*1024*1024
    finally: tracemalloc.stop()
