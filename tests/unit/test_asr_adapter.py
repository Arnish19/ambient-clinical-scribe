"""Real isolated fake processes and generated PCM only."""
import time
from uuid import uuid4

import pytest

from app.domain.transcription_execution import AdapterDescriptor,ExecutionBudget,ExecutionError
from app.services.transcript.asr_adapter import SupervisedFakeAdapter, runtime_profile
from app.services.audio.verified_input import LinuxAudioInputBoundary
from tests.unit.test_verified_audio_input import stored,Token


def test_fake_reads_exact_verified_bytes_and_returns_synthetic_result(tmp_path):
    ref,_,_=stored(tmp_path)
    profile=runtime_profile()
    with LinuxAudioInputBoundary(tmp_path) as source:
        with source.acquire(ref,cancellation=Token()) as verified:
            descriptor=AdapterDescriptor(uuid4(),verified.descriptor,profile,ExecutionBudget(time.monotonic()+10))
            with SupervisedFakeAdapter(profile) as adapter:
                adapter.prepare()
                with verified.open_reader() as reader:
                    result=adapter.transcribe(descriptor,reader,Token())
                assert result.consumed_sha256==verified.descriptor.evidence.sha256
                assert result.language=='en' and adapter.stopped


@pytest.mark.parametrize('model',['scripted-hang-v1','scripted-ignore-term-v1'])
def test_uncooperative_fake_is_stopped_at_deadline(tmp_path,model):
    ref,_,_=stored(tmp_path)
    profile=runtime_profile(model=model)
    with LinuxAudioInputBoundary(tmp_path) as source:
        with source.acquire(ref,cancellation=Token()) as verified:
            with SupervisedFakeAdapter(profile) as adapter:
                adapter.prepare()
                descriptor=AdapterDescriptor(uuid4(),verified.descriptor,profile,ExecutionBudget(time.monotonic()+0.15))
                with verified.open_reader() as reader,pytest.raises(ExecutionError,match='DEADLINE_EXCEEDED'):
                    adapter.transcribe(descriptor,reader,Token())
                assert adapter.stopped


@pytest.mark.parametrize('model',['scripted-empty-v1','scripted-blank-v1','scripted-crash-v1','scripted-memory-v1','scripted-flood-v1'])
def test_scripted_provider_outputs_and_failures_are_bounded_and_reaped(tmp_path,model):
    ref,_,_=stored(tmp_path);profile=runtime_profile(model=model)
    with LinuxAudioInputBoundary(tmp_path) as source,source.acquire(ref,cancellation=Token()) as verified:
        descriptor=AdapterDescriptor(uuid4(),verified.descriptor,profile,ExecutionBudget(time.monotonic()+5))
        with SupervisedFakeAdapter(profile) as adapter:
            adapter.prepare()
            with verified.open_reader() as reader:
                if model in {'scripted-empty-v1','scripted-blank-v1'}:
                    result=adapter.transcribe(descriptor,reader,Token(),chunk_bytes=8)
                    assert len(result.segments)==(0 if model=='scripted-empty-v1' else 1)
                else:
                    with pytest.raises(ExecutionError): adapter.transcribe(descriptor,reader,Token())
            assert adapter.stopped
            with verified.open_reader() as reader,pytest.raises(ExecutionError,match='EXECUTION_OUTCOME_UNKNOWN'):
                adapter.transcribe(descriptor,reader,Token())


def test_parked_child_has_no_go_no_source_no_inherited_secret_or_descriptor(tmp_path,monkeypatch):
    import os
    from pathlib import Path
    monkeypatch.setenv('ACS_SYNTHETIC_SECRET','test-secret-never-forwarded')
    with (tmp_path/'private-fixture').open('wb') as private:
        os.set_inheritable(private.fileno(),True)
        with SupervisedFakeAdapter(runtime_profile()) as adapter:
            adapter.prepare();pid=adapter.process.pid
            assert adapter.process.poll() is None and not adapter.dispatched
            environment=Path(f'/proc/{pid}/environ').read_bytes()
            assert b'test-secret-never-forwarded' not in environment
            assert not any('private-fixture' in os.readlink(p) for p in Path(f'/proc/{pid}/fd').iterdir())
        assert adapter.stopped


def test_child_audit_hook_itself_denies_network_processes_and_models():
    import subprocess,sys
    from app.services.transcript.asr_adapter import WORKER
    code='''import runpy,sys,socket,subprocess
namespace=runpy.run_path(sys.argv[1],run_name="audit_fixture")
sys.addaudithook(namespace["audit"])
for operation in (lambda:socket.socket(),lambda:subprocess.Popen([sys.executable,"-c","pass"]),lambda:__import__("faster_whisper")):
    try: operation()
    except RuntimeError: pass
    else: raise SystemExit(7)
'''
    result=subprocess.run([sys.executable,'-I','-B','-S','-c',code,str(WORKER)],
        stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=5,env={'LC_ALL':'C'})
    assert result.returncode==0 and not result.stdout and not result.stderr


def test_protocol_rejects_duplicate_keys_and_oversized_frames():
    import struct
    adapter=SupervisedFakeAdapter(runtime_profile())
    for payload in (b'{"version":1,"version":1}',b'{"x":NaN}'):
        with pytest.raises(ExecutionError): adapter._frames(struct.pack('!I',len(payload))+payload,4194304)
    adapter._buffer.clear()
    with pytest.raises(ExecutionError): adapter._frames(struct.pack('!I',65537),4194304)


def test_partial_writes_and_original_path_replacement_keep_exact_snapshot(tmp_path,monkeypatch):
    import os
    ref,path,data=stored(tmp_path)
    profile=runtime_profile()
    with LinuxAudioInputBoundary(tmp_path) as source,source.acquire(ref,cancellation=Token()) as verified:
        # The sealed snapshot remains authoritative after the source is replaced.
        path.write_bytes(b'changed synthetic source')
        descriptor=AdapterDescriptor(uuid4(),verified.descriptor,profile,ExecutionBudget(time.monotonic()+5))
        original=os.write
        monkeypatch.setattr(os,'write',lambda fd,block:original(fd,block[:7]))
        with SupervisedFakeAdapter(profile) as adapter:
            adapter.prepare()
            with verified.open_reader() as reader:
                result=adapter.transcribe(descriptor,reader,Token(),chunk_bytes=8)
            assert result.consumed_sha256==verified.descriptor.evidence.sha256 and adapter.stopped


def test_reader_bytes_must_match_descriptor_digest(tmp_path):
    from dataclasses import replace
    ref,_,_=stored(tmp_path);profile=runtime_profile()
    with LinuxAudioInputBoundary(tmp_path) as source,source.acquire(ref,cancellation=Token()) as verified:
        audio=replace(verified.descriptor,evidence=replace(verified.descriptor.evidence,sha256='0'*64))
        descriptor=AdapterDescriptor(uuid4(),audio,profile,ExecutionBudget(time.monotonic()+5))
        with SupervisedFakeAdapter(profile) as adapter:
            adapter.prepare()
            with verified.open_reader() as reader,pytest.raises(ExecutionError,match='SOURCE_MISMATCH'):
                adapter.transcribe(descriptor,reader,Token())
            assert adapter.stopped


def test_unreapable_fake_handle_requires_quarantine_without_claiming_stop(monkeypatch):
    import subprocess,os
    from unittest.mock import Mock
    adapter=SupervisedFakeAdapter(runtime_profile())
    process=Mock();process.poll.return_value=None;process.pid=123456789
    process.wait.side_effect=subprocess.TimeoutExpired('synthetic',1)
    adapter.process=process
    signals=[]
    monkeypatch.setattr(os,'killpg',lambda pid,signal:signals.append((pid,signal)))
    with pytest.raises(ExecutionError,match='CLEANUP_FAILED'): adapter.close()
    assert adapter.quarantined and not adapter.stopped and len(signals)==2
    process.stdin.close.assert_called_once();process.stdout.close.assert_called_once()


@pytest.mark.parametrize('model',['scripted-success-v1','scripted-crash-v1','scripted-flood-v1'])
def test_known_stop_paths_restore_parent_descriptor_count(tmp_path,model):
    from pathlib import Path
    before=len(tuple(Path('/proc/self/fd').iterdir()))
    ref,_,_=stored(tmp_path);profile=runtime_profile(model=model)
    with LinuxAudioInputBoundary(tmp_path) as source,source.acquire(ref,cancellation=Token()) as verified:
        with SupervisedFakeAdapter(profile) as adapter:
            adapter.prepare()
            descriptor=AdapterDescriptor(uuid4(),verified.descriptor,profile,ExecutionBudget(time.monotonic()+5))
            with verified.open_reader() as reader:
                try: adapter.transcribe(descriptor,reader,Token())
                except ExecutionError: assert model!='scripted-success-v1'
    assert len(tuple(Path('/proc/self/fd').iterdir()))==before
