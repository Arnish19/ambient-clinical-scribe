"""Supervised synthetic provider. Independent of repositories/settings/V1 models."""
import hashlib
import json
import os
from pathlib import Path
import selectors
import signal
import struct
import subprocess
import sys
from threading import RLock
import time
from uuid import UUID

from app.domain.transcription_execution import (RuntimeProfile,AdapterDescriptor,RawAsrResult,
    ExecutionError,require,canonical)

WORKER=Path(__file__).with_name('_fake_asr_worker.py')


def runtime_profile(*,model='scripted-success-v1',configuration=None,limits=None):
    values={} if limits is None else {'limits':limits}
    try:
        with WORKER.open('rb') as source: data=source.read(131073)
    except OSError:
        raise ExecutionError('EXECUTION_RUNTIME_MISMATCH') from None
    require(len(data)<=131072,'EXECUTION_RUNTIME_MISMATCH')
    return RuntimeProfile('fake-v1','fake-adapter-v1','fake-asr','builtin-fake-v1',model,None,
        {} if configuration is None else configuration,hashlib.sha256(data).hexdigest(),'fake-asr-stream-v1',**values)


def pairs(items):
    result={}
    for key,value in items:
        if key in result: raise ExecutionError('PROVIDER_OUTPUT_INVALID')
        result[key]=value
    return result


def invalid_constant(value):
    raise ExecutionError('PROVIDER_OUTPUT_INVALID')


class SupervisedFakeAdapter:
    def __init__(self,profile):
        require(isinstance(profile,RuntimeProfile),'EXECUTION_RUNTIME_MISMATCH')
        require(runtime_profile(model=profile.model,configuration=profile.configuration,limits=profile.limits)==profile,'EXECUTION_RUNTIME_MISMATCH')
        self.profile=profile
        self.process=None
        self.worker_session_id=None
        self.supervisor_instance_id=__import__('uuid').uuid4()
        self.dispatched=False
        self.quarantined=False
        self._closed=False
        self._active=False
        self._lock=RLock()
        self._buffer=bytearray()
        self._total=0

    @property
    def stopped(self):
        return self.process is not None and self.process.poll() is not None and not self.quarantined

    def __enter__(self): return self

    def __exit__(self,*args): self.close()

    def _check(self,deadline,control=None):
        if control is not None:
            if callable(getattr(control,'checkpoint',None)):
                require(control.checkpoint() is None,'POLICY_REQUIRED')
            else:
                value=control.is_cancelled()
                require(type(value) is bool,'POLICY_REQUIRED')
                if value: raise ExecutionError('CANCELLED')
        if time.monotonic()>=deadline: raise ExecutionError('DEADLINE_EXCEEDED')

    def _frames(self,data,maximum):
        self._total+=len(data)
        require(self._total<=maximum,'PROVIDER_OUTPUT_INVALID')
        self._buffer.extend(data)
        result=[]
        while len(self._buffer)>=4:
            size=struct.unpack('!I',self._buffer[:4])[0]
            require(0<size<=self.profile.limits['max_frame_bytes'],'PROVIDER_OUTPUT_INVALID')
            if len(self._buffer)<size+4: break
            raw=bytes(self._buffer[4:4+size]); del self._buffer[:size+4]
            try: value=json.loads(raw,object_pairs_hook=pairs,parse_constant=invalid_constant)
            except (ValueError,UnicodeError,RecursionError): raise ExecutionError('PROVIDER_OUTPUT_INVALID') from None
            require(isinstance(value,dict),'PROVIDER_OUTPUT_INVALID')
            result.append(value)
        return result

    def prepare(self,control=None):
        with self._lock:
            require(not self._closed and self.process is None and not self._active,'CAPACITY_EXCEEDED')
            self._active=True
        try:
            self.process=subprocess.Popen([sys.executable,'-I','-B','-S',str(WORKER)],
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                close_fds=True,env={'LC_ALL':'C','LANG':'C'},start_new_session=True)
            os.set_blocking(self.process.stdin.fileno(),False)
            os.set_blocking(self.process.stdout.fileno(),False)
            deadline=time.monotonic()+5
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdout,selectors.EVENT_READ)
                while True:
                    self._check(deadline,control)
                    for key,_ in selector.select(0.05):
                        data=os.read(key.fd,8193-len(self._buffer))
                        require(bool(data),'PROVIDER_FAILED')
                        frames=self._frames(data,8196)
                        if frames:
                            require(len(frames)==1 and not self._buffer,'PROVIDER_OUTPUT_INVALID')
                            value=frames[0]
                            require(set(value)=={'version','type','worker_session_id','profile','worker_code_sha256'}
                                and value['version']==1 and value['type']=='hello'
                                and value['profile']==self.profile.limits_profile
                                and value['worker_code_sha256']==self.profile.worker_code_sha256,'EXECUTION_RUNTIME_MISMATCH')
                            self.worker_session_id=UUID(value['worker_session_id'])
                            require(self.worker_session_id.version==4,'PROVIDER_OUTPUT_INVALID')
                            self._total=0
                            return self
        except (OSError,ValueError,TypeError) as error:
            self._stop()
            if isinstance(error,ExecutionError): raise
            raise ExecutionError('PROVIDER_FAILED') from None
        except BaseException:
            self._stop()
            raise
        finally:
            with self._lock: self._active=False

    def transcribe(self,descriptor,reader,control,*,chunk_bytes=65536):
        require(isinstance(descriptor,AdapterDescriptor) and descriptor.runtime==self.profile,'EXECUTION_RUNTIME_MISMATCH')
        require(type(chunk_bytes) is int and 8<=chunk_bytes<=65536)
        e=descriptor.audio.evidence
        deadline=min(descriptor.budget.monotonic_deadline,time.monotonic()+30)
        command=dict(version=1,type='go',execution_id=str(descriptor.execution_id),
            worker_session_id=str(self.worker_session_id),sha256=e.sha256,byte_length=e.byte_length,
            measurement=dict(duration_ms=e.duration_ms,duration_method=e.duration_method,
                format_profile=descriptor.audio.format_profile,sample_frames=descriptor.audio.sample_frames,
                sample_rate_hz=descriptor.audio.sample_rate_hz,channels=descriptor.audio.channels,
                sample_width_bytes=descriptor.audio.sample_width_bytes),
            runtime=self.profile.document(),deadline=deadline)
        raw=canonical(command)
        require(len(raw)<=8192)
        with self._lock:
            require(not self._closed and self.process is not None and not self._active and not self.dispatched and not self.quarantined,'EXECUTION_OUTCOME_UNKNOWN')
            self.dispatched=True  # Set before any GO write, including partial writes.
            self._active=True
        pending=struct.pack('!I',len(raw))+raw
        copied=0; hashed=hashlib.sha256(); segments=[]; final=None; eof=False
        try:
            self._check(deadline,control)
            reader.seek(0)
            with selectors.DefaultSelector() as selector:
                selector.register(self.process.stdin,selectors.EVENT_WRITE)
                selector.register(self.process.stdout,selectors.EVENT_READ)
                while selector.get_map() or self.process.poll() is None:
                    self._check(deadline,control)
                    for key,_ in selector.select(0.05):
                        if key.fileobj is self.process.stdin:
                            if not pending:
                                block=reader.read(chunk_bytes)
                                if not block:
                                    require(copied==e.byte_length and hashed.hexdigest()==e.sha256,'SOURCE_MISMATCH')
                                    selector.unregister(self.process.stdin); self.process.stdin.close()
                                    continue
                                copied+=len(block); hashed.update(block)
                                require(copied<=e.byte_length,'SOURCE_MISMATCH')
                                pending=block
                            try: written=os.write(key.fd,pending)
                            except BlockingIOError: continue
                            pending=pending[written:]
                        else:
                            data=os.read(key.fd,max(1,self.profile.limits['max_frame_bytes']+4-len(self._buffer)))
                            if not data:
                                eof=True; selector.unregister(self.process.stdout)
                                continue
                            for value in self._frames(data,self.profile.limits['max_result_bytes']):
                                require(final is None and value.get('version')==1 and value.get('execution_id')==str(descriptor.execution_id),'PROVIDER_OUTPUT_INVALID')
                                if value.get('type')=='segment':
                                    require(set(value)=={'version','type','execution_id','start','end','text'}
                                        and len(segments)<self.profile.limits['max_segments'],'PROVIDER_OUTPUT_INVALID')
                                    segments.append({k:value[k] for k in ('start','end','text')})
                                elif value.get('type')=='end':
                                    require(set(value)=={'version','type','execution_id','language','runtime','consumed_sha256','consumed_byte_length'},'PROVIDER_OUTPUT_INVALID')
                                    final=value
                                else: raise ExecutionError('PROVIDER_OUTPUT_INVALID')
                require(eof and not self._buffer and final is not None and self.process.returncode==0,'PROVIDER_FAILED')
            require(final['runtime']==self.profile.document() and final['consumed_sha256']==e.sha256
                and type(final['consumed_byte_length']) is int and final['consumed_byte_length']==e.byte_length,'SOURCE_MISMATCH')
            return RawAsrResult(tuple(segments),final['language'],self.profile,e.sha256,e.byte_length)
        except (OSError,ValueError,TypeError) as error:
            if isinstance(error,ExecutionError): raise
            raise ExecutionError('PROVIDER_FAILED') from None
        finally:
            try: self._stop()
            finally:
                with self._lock: self._active=False

    def _stop(self):
        if self.process is None: return
        failed=False
        try:
            if self.process.poll() is None:
                try: os.killpg(self.process.pid,signal.SIGTERM)
                except ProcessLookupError: pass
                try: self.process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    os.killpg(self.process.pid,signal.SIGKILL)
                    self.process.wait(timeout=1)
        except (OSError,subprocess.TimeoutExpired): failed=True
        for stream in (self.process.stdin,self.process.stdout):
            if stream is not None:
                try: stream.close()
                except OSError: failed=True
        if failed:
            self.quarantined=True
            raise ExecutionError('CLEANUP_FAILED') from None

    def close(self):
        with self._lock:
            require(not self._active,'CAPACITY_EXCEEDED')
            self._closed=True
        self._stop()
        if self.quarantined: raise ExecutionError('CLEANUP_FAILED')
