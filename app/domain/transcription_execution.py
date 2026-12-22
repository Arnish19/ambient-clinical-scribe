"""Pure fake-execution contracts. No IO, ORM, model initialization or publication."""
from dataclasses import dataclass, field, fields
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import math
import re
from types import SimpleNamespace
from uuid import UUID

from app.domain.audio_input import AudioDescriptor
from app.domain.processing_intent import SourceManifest, digest
from app.domain.transcript_persistence import freeze, thaw, token, profile_payload
from app.domain.revisions import canonical_bytes, content_hash
from app.schemas.transcript_segments import TimestampedTranscript
from app.services.transcript.segment_normalization import normalize_transcription

CAPS = dict(max_segments=20000,max_text_chars=10000,max_language_bytes=128,
    max_frame_bytes=65536,max_result_bytes=4194304,max_canonical_bytes=2097152,
    cpu_seconds=10,address_space_bytes=134217728,max_fds=64)
MODELS = frozenset({'scripted-success-v1','scripted-empty-v1','scripted-blank-v1',
    'scripted-malformed-v1','scripted-crash-v1','scripted-hang-v1','scripted-ignore-term-v1',
    'scripted-flood-v1','scripted-memory-v1','scripted-cpu-v1'})
INPUT_FAILURES=frozenset({'SOURCE_MISSING','SOURCE_UNREADABLE','SOURCE_CHANGED','SOURCE_BINDING_MISMATCH',
    'EMPTY_AUDIO','MALFORMED_AUDIO','UNSUPPORTED_AUDIO','INPUT_TOO_LARGE','AUDIO_TOO_LONG','PLATFORM_UNSUPPORTED'})
MIN_SEGMENT_BYTES=len(json.dumps(dict(source_index=0,start_ms=0,end_ms=1,text='',
    timing_origin='asr',overlap=False,flags=[],quality={},speaker_labels=[]),sort_keys=True,separators=(',',':')).encode())


class ExecutionError(ValueError):
    def __init__(self, code):
        allowed={'INVALID_INPUT','POLICY_REQUIRED','STALE_LEASE','CANCELLED','DEADLINE_EXCEEDED',
            'PROVIDER_FAILED','PROVIDER_OUTPUT_INVALID','EXECUTION_RUNTIME_MISMATCH',
            'EXECUTION_OUTCOME_UNKNOWN','CANDIDATE_DISCARDED','CLEANUP_FAILED',
            'SOURCE_MISMATCH','CAPACITY_EXCEEDED','CANDIDATE_CLOSED','ACK_CONFLICT'}
        if code not in allowed|INPUT_FAILURES:
            raise ValueError('Invalid execution error category.')
        self.code=code
        super().__init__(code)


def require(condition, code='INVALID_INPUT'):
    if not condition:
        raise ExecutionError(code)


def sha(value):
    require(isinstance(value,str) and re.fullmatch('[0-9a-f]{64}',value) is not None)


def uuid(value):
    require(isinstance(value,UUID))


def canonical(value):
    return json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode('utf-8')


@dataclass(frozen=True)
class ExecutionBudget:
    monotonic_deadline: float
    max_segments: int=20000
    max_text_chars: int=10000
    max_language_bytes: int=128
    max_frame_bytes: int=65536
    max_result_bytes: int=4194304
    max_canonical_bytes: int=2097152
    cpu_seconds: int=10
    address_space_bytes: int=134217728
    max_fds: int=64

    def __post_init__(self):
        require(type(self.monotonic_deadline) in (int,float) and math.isfinite(self.monotonic_deadline))
        validate_limits(self.limits())

    def limits(self):
        return {name:getattr(self,name) for name in CAPS}


def validate_limits(values):
    require(set(values)==set(CAPS))
    for name,maximum in CAPS.items():
        minimum={'max_fds':16,'address_space_bytes':33554432,'max_frame_bytes':1024}.get(name,1)
        require(type(values[name]) is int and minimum<=values[name]<=maximum)


@dataclass(frozen=True)
class RuntimeProfile:
    profile_version: str
    adapter_version: str
    provider: str
    package_version: str
    model: str
    model_digest: str | None
    configuration: object
    worker_code_sha256: str
    limits_profile: str
    limits: object=field(default_factory=lambda:dict(CAPS))

    def __post_init__(self):
        require((self.profile_version,self.adapter_version,self.provider,self.package_version,self.limits_profile)==
            ('fake-v1','fake-adapter-v1','fake-asr','builtin-fake-v1','fake-asr-stream-v1'), 'EXECUTION_RUNTIME_MISMATCH')
        require(self.model in MODELS and self.model_digest is None,'EXECUTION_RUNTIME_MISMATCH')
        sha(self.worker_code_sha256)
        config=thaw(freeze(self.configuration))
        require(isinstance(config,dict) and not config.keys()-{'beam_size','temperature','language_hint','vad_filter','compute_type'})
        for key,value in config.items():
            if key=='beam_size': require(type(value) is int and 1<=value<=100)
            elif key=='temperature': require(type(value) in (int,float) and math.isfinite(value) and 0<=value<=1)
            elif key=='vad_filter': require(type(value) is bool)
            elif value is not None: token(value)
        validate_limits(self.limits)
        object.__setattr__(self,'configuration',freeze(config))
        object.__setattr__(self,'limits',freeze(self.limits))
        require(len(canonical(self.document()))<=8192)

    def document(self):
        return {f.name:thaw(getattr(self,f.name)) for f in fields(self)}

    def policy_hash(self,input_hash):
        sha(input_hash)
        return digest(dict(hash_version='acs-execution-policy-v1',input_hash=input_hash,runtime=self.document()))

    def matches(self,policy):
        return (policy.provider,policy.model,policy.model_digest,thaw(policy.configuration))==(
            self.provider,self.model,self.model_digest,thaw(self.configuration))


@dataclass(frozen=True)
class AdapterDescriptor:
    execution_id: UUID
    audio: AudioDescriptor
    runtime: RuntimeProfile
    budget: ExecutionBudget

    def __post_init__(self):
        uuid(self.execution_id)
        require(isinstance(self.audio,AudioDescriptor) and isinstance(self.runtime,RuntimeProfile) and isinstance(self.budget,ExecutionBudget))
        self.audio.__post_init__()
        require(self.budget.limits()==thaw(self.runtime.limits))
        require(self.audio.evidence.byte_length<=104857600 and self.audio.sample_frames*1000<=1800000*self.audio.sample_rate_hz)


@dataclass(frozen=True)
class CandidateBinding:
    consultation_id: UUID
    run_id: UUID
    attempt_id: UUID
    execution_id: UUID
    source_id: UUID
    request_hash: str
    input_hash: str
    execution_policy_hash: str

    def __post_init__(self):
        for name in ('consultation_id','run_id','attempt_id','execution_id','source_id'): uuid(getattr(self,name))
        for name in ('request_hash','input_hash','execution_policy_hash'): sha(getattr(self,name))

    def document(self):
        return {f.name:str(getattr(self,f.name)) for f in fields(self)}


@dataclass(frozen=True,repr=False)
class RawAsrResult:
    segments: tuple
    language: str
    runtime: RuntimeProfile
    consumed_sha256: str
    consumed_byte_length: int

    def __post_init__(self):
        object.__setattr__(self,'segments',tuple(freeze(item) for item in self.segments))


@dataclass(frozen=True,repr=False)
class UnpublishedCandidate:
    binding: CandidateBinding
    source: SourceManifest
    transcript: TimestampedTranscript
    runtime: RuntimeProfile
    content_hash: str
    binding_hash: str

    def __repr__(self):
        return 'UnpublishedCandidate(<redacted>)'


def seconds(value,bound):
    require(isinstance(value,str) and len(value)<=64 and re.fullmatch(r'[0-9]+(?:\.[0-9]+)?',value) is not None,'PROVIDER_OUTPUT_INVALID')
    result=Decimal(value)
    require(result<=bound,'PROVIDER_OUTPUT_INVALID')
    return result


class _SemanticSegments:
    """Repeatable projection; canonical v1 owns the sole semantic dict array."""
    def __init__(self,segments): self.segments=segments

    def __iter__(self):
        for s in self.segments:
            yield dict(source_index=s.source_index,start_ms=s.start_ms,end_ms=s.end_ms,text=s.text,
                timing_origin='asr',overlap=False,flags=[],quality={},speaker_labels=[])


def build_candidate(binding,source,runtime,segments,language):
    """Validate untrusted bounded wire output; generate no clinical row identities."""
    require(isinstance(binding,CandidateBinding) and isinstance(source,SourceManifest) and isinstance(runtime,RuntimeProfile))
    require(binding.source_id==source.id and binding.consultation_id==source.consultation_id,'SOURCE_MISMATCH')
    require(binding.execution_policy_hash==runtime.policy_hash(binding.input_hash),'EXECUTION_RUNTIME_MISMATCH')
    require(isinstance(language,str) and bool(language.strip()) and '\0' not in language,'PROVIDER_OUTPUT_INVALID')
    try: require(len(language.encode('utf-8'))<=runtime.limits['max_language_bytes'],'PROVIDER_OUTPUT_INVALID')
    except UnicodeError: raise ExecutionError('PROVIDER_OUTPUT_INVALID') from None
    require(type(segments) in (list,tuple) and len(segments)<=runtime.limits['max_segments'],'PROVIDER_OUTPUT_INVALID')
    raw=[]; aggregate=0; minimum_bytes=0
    bound=Decimal(source.descriptor.evidence.duration_ms)/1000
    for item in segments:
        require(isinstance(item,Mapping) and set(item)=={'start','end','text'},'PROVIDER_OUTPUT_INVALID')
        value=item['text']
        require(isinstance(value,str) and '\0' not in value and len(value)<=runtime.limits['max_text_chars'],'PROVIDER_OUTPUT_INVALID')
        try: aggregate+=len(value.encode('utf-8'))
        except UnicodeError: raise ExecutionError('PROVIDER_OUTPUT_INVALID') from None
        require(aggregate<=runtime.limits['max_canonical_bytes'],'PROVIDER_OUTPUT_INVALID')
        # A conservative lower bound rejects documents that cannot possibly fit
        # before allocating normalized/semantic copies. This changes no accepted
        # content or hash: actual encoding is always at least this large.
        minimum_bytes+=MIN_SEGMENT_BYTES+len(value.encode('utf-8'))
        require(minimum_bytes<=runtime.limits['max_canonical_bytes'],'PROVIDER_OUTPUT_INVALID')
        raw.append(SimpleNamespace(start=seconds(item['start'],bound),end=seconds(item['end'],bound),text=value))
    try: transcript=normalize_transcription(raw,language=language)
    except (ValueError,TypeError,ArithmeticError): raise ExecutionError('PROVIDER_OUTPUT_INVALID') from None
    raw.clear()
    return _from_transcript(binding,source,runtime,transcript)


def _from_transcript(binding,source,runtime,transcript):
    evidence=source.descriptor.evidence
    language=transcript.language
    require(all(s.end_ms<=evidence.duration_ms for s in transcript.segments),'PROVIDER_OUTPUT_INVALID')
    ordinal_text=tuple(SimpleNamespace(ordinal=i,text=s.text) for i,s in enumerate(transcript.segments))
    document=dict(kind='transcript',payload=profile_payload(language,evidence.duration_ms,ordinal_text),
        audio_identity=evidence.binding(),source_transcript_id=None,source_soap_id=None,
        segments=_SemanticSegments(transcript.segments),speakers=[],items=[])
    del ordinal_text
    require(len(canonical_bytes(document))<=runtime.limits['max_canonical_bytes'],'PROVIDER_OUTPUT_INVALID')
    content=content_hash(document)
    bound_hash=digest(dict(hash_version='acs-transcription-candidate-v1',binding=binding.document(),
        source=source.measurement(),content_hash=content,runtime=runtime.document()))
    return UnpublishedCandidate(binding,source,transcript,runtime,content,bound_hash)


def validate_candidate(candidate):
    """Recheck semantic digests at the durable ACK boundary, without ASR replay."""
    require(isinstance(candidate,UnpublishedCandidate),'PROVIDER_OUTPUT_INVALID')
    candidate.binding.__post_init__()
    candidate.source.__post_init__()
    candidate.runtime.__post_init__()
    transcript=candidate.transcript
    require(isinstance(transcript,TimestampedTranscript),'PROVIDER_OUTPUT_INVALID')
    require(len(transcript.segments)<=candidate.runtime.limits['max_segments'],'PROVIDER_OUTPUT_INVALID')
    require(isinstance(transcript.language,str) and bool(transcript.language.strip())
        and '\0' not in transcript.language
        and len(transcript.language.encode('utf-8'))<=candidate.runtime.limits['max_language_bytes'],'PROVIDER_OUTPUT_INVALID')
    require(sorted(s.source_index for s in transcript.segments)==list(range(len(transcript.segments))),
        'PROVIDER_OUTPUT_INVALID')
    previous=-1
    for s in transcript.segments:
        require(type(s.start_ms) is int and type(s.end_ms) is int and previous<=s.start_ms<s.end_ms
            and s.end_ms<=candidate.source.descriptor.evidence.duration_ms and s.speaker_label is None
            and isinstance(s.text,str) and '\0' not in s.text and len(s.text)<=candidate.runtime.limits['max_text_chars'],
            'PROVIDER_OUTPUT_INVALID')
        previous=s.start_ms
    require(candidate.binding.source_id==candidate.source.id
        and candidate.binding.consultation_id==candidate.source.consultation_id,'SOURCE_MISMATCH')
    require(candidate.binding.execution_policy_hash==candidate.runtime.policy_hash(candidate.binding.input_hash),
        'EXECUTION_RUNTIME_MISMATCH')
    checked=_from_transcript(candidate.binding,candidate.source,candidate.runtime,transcript)
    require((checked.content_hash,checked.binding_hash)==(candidate.content_hash,candidate.binding_hash),'ACK_CONFLICT')


@dataclass(frozen=True)
class LeaseObservation:
    database_now: datetime
    lease_expires_at: datetime
    hard_deadline_at: datetime
    intent_deadline_at: datetime

    def stop_at(self,request_started):
        for f in fields(self):
            value=getattr(self,f.name)
            require(isinstance(value,datetime) and value.utcoffset() is not None)
        return request_started+min((self.lease_expires_at-self.database_now).total_seconds(),
            (self.hard_deadline_at-self.database_now).total_seconds(),
            (self.intent_deadline_at-self.database_now).total_seconds())-2
