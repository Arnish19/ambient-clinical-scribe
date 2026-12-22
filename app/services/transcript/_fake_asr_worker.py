"""Isolated synthetic ASR protocol worker. Standard library only; never a model."""
import hashlib
import json
import os
import resource
import signal
import struct
import sys
import time
from uuid import uuid4


def frame(value):
    data=json.dumps(value,separators=(',',':'),allow_nan=False).encode('utf-8')
    pending=memoryview(struct.pack('!I',len(data))+data)
    while pending:
        count=os.write(1,pending)
        if count<=0: raise ValueError()
        pending=pending[count:]


def exact(count):
    result=bytearray()
    while len(result)<count:
        block=os.read(0,min(count-len(result),65536))
        if not block: raise ValueError()
        result.extend(block)
    return bytes(result)


def pairs(items):
    result={}
    for key,value in items:
        if key in result: raise ValueError()
        result[key]=value
    return result


def invalid_constant(value):
    raise ValueError()


def audit(event,args):
    if (event.startswith('socket.') or event in {'subprocess.Popen','os.system','os.fork','os.posix_spawn'}
            or (event=='import' and str(args[0]).split('.')[0] in {
                'faster_whisper','ctranslate2','ollama','sqlalchemy','fastapi','app','av','numpy'})):
        raise RuntimeError('Forbidden fake-worker operation.')


def main():
    resource.setrlimit(resource.RLIMIT_CORE,(0,0))
    resource.setrlimit(resource.RLIMIT_AS,(134217728,134217728))
    resource.setrlimit(resource.RLIMIT_CPU,(10,10))
    resource.setrlimit(resource.RLIMIT_NOFILE,(64,64))
    sys.addaudithook(audit)
    session=str(uuid4())
    with open(__file__,'rb') as source:
        code=hashlib.sha256(source.read(131073)).hexdigest()
    frame(dict(version=1,type='hello',worker_session_id=session,
               profile='fake-asr-stream-v1',worker_code_sha256=code))
    length=struct.unpack('!I',exact(4))[0]
    if not 1<=length<=8192: raise ValueError()
    command=json.loads(exact(length),object_pairs_hook=pairs,parse_constant=invalid_constant)
    if set(command)!={'version','type','execution_id','worker_session_id','sha256','byte_length',
                     'measurement','runtime','deadline'}: raise ValueError()
    if command['version']!=1 or command['type']!='go' or command['worker_session_id']!=session: raise ValueError()
    size=command['byte_length']
    if type(size) is not int or not 1<=size<=104857600: raise ValueError()
    runtime=command['runtime']; limits=runtime['limits']
    for key,maximum,minimum in (('cpu_seconds',10,1),('address_space_bytes',134217728,33554432),('max_fds',64,16)):
        if type(limits[key]) is not int or not minimum<=limits[key]<=maximum: raise ValueError()
    resource.setrlimit(resource.RLIMIT_CPU,(limits['cpu_seconds'],limits['cpu_seconds']))
    resource.setrlimit(resource.RLIMIT_AS,(limits['address_space_bytes'],limits['address_space_bytes']))
    resource.setrlimit(resource.RLIMIT_NOFILE,(limits['max_fds'],limits['max_fds']))
    end=command['deadline']
    if type(end) not in (int,float) or not time.monotonic()<end<=time.monotonic()+30: raise ValueError()
    digest=hashlib.sha256(); remaining=size
    while remaining:
        if time.monotonic()>=end: raise ValueError()
        block=os.read(0,min(65536,remaining))
        if not block: raise ValueError()
        digest.update(block); remaining-=len(block)
    if os.read(0,1) or digest.hexdigest()!=command['sha256']: raise ValueError()
    model=runtime['model']
    if model=='scripted-crash-v1': raise SystemExit(7)
    if model=='scripted-memory-v1': bytearray(256*1024*1024)
    if model=='scripted-cpu-v1':
        while True: pass
    if model=='scripted-ignore-term-v1': signal.signal(signal.SIGTERM,signal.SIG_IGN)
    if model in {'scripted-hang-v1','scripted-ignore-term-v1'}:
        while True: time.sleep(1)
    if model=='scripted-flood-v1':
        while True: frame(dict(version=1,type='flood',text='x'*60000))
    common=dict(version=1,execution_id=command['execution_id'])
    if model!='scripted-empty-v1':
        duration=command['measurement']['duration_ms']
        end_seconds=f'{duration//1000}.{duration%1000:03}'
        frame(dict(common,type='segment',start='NaN' if model=='scripted-malformed-v1' else '0',
            end=end_seconds,text='' if model=='scripted-blank-v1' else 'Synthetic transcription.'))
    frame(dict(common,type='end',language='en',runtime=runtime,
               consumed_sha256=digest.hexdigest(),consumed_byte_length=size))


if __name__=='__main__':
    try: main()
    except BaseException: raise SystemExit(1) from None
