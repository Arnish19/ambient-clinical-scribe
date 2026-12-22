"""Synthetic bytes only; no database, network or provider calls."""
from uuid import uuid4
import errno
import os
import fcntl

import pytest

from app.services.audio.retained_source import RetainedSourceStore as Store
from app.services.audio.verified_input import LinuxAudioInputBoundary
from app.domain.processing_intent import IntentRejected
from tests.unit.test_verified_audio_input import Token, stored


def synthetic_store(root):
    # Explicit fake governance for generated test bytes only. No runtime policy
    # or production storage authorization is provided by the implementation.
    return Store(root,require_storage_policy=lambda manifest:None)


def test_retained_bytes_survive_owner_close_and_original_removal(tmp_path):
    upload, retained = tmp_path / "upload", tmp_path / "retained"
    upload.mkdir(mode=0o700)
    retained.mkdir(mode=0o700)
    reference, original, data = stored(upload)
    with synthetic_store(retained) as store, LinuxAudioInputBoundary(upload) as boundary:
        with boundary.acquire(reference, cancellation=Token()) as verified:
            with store.prepare(verified, uuid4(), uuid4(), cancellation=Token()) as prepared:
                manifest = prepared.manifest
                prepared.require_open()
                assert (retained / (str(manifest.id) + '.wav')).read_bytes() == data
        original.unlink()
        with pytest.raises(IntentRejected):
            prepared.require_open()
        with store.acquire(manifest, cancellation=Token()) as verified:
            with verified.open_reader() as reader:
                assert reader.read(len(data)) == data
        inventory = set(retained.iterdir())
        with store.reuse(manifest, cancellation=Token()) as reused:
            assert reused.manifest.id == manifest.id
            assert reused.manifest.measurement() == manifest.measurement()
        assert set(retained.iterdir()) == inventory
        with pytest.raises(IntentRejected):
            store.delete(manifest.id)


def test_retained_root_must_be_private_and_preprovisioned(tmp_path):
    with pytest.raises(TypeError):
        Store(tmp_path)
    with pytest.raises(IntentRejected,match='POLICY_REQUIRED'):
        Store(tmp_path,require_storage_policy=None)
    with pytest.raises(IntentRejected):
        synthetic_store(tmp_path / 'missing')
    tmp_path.chmod(0o750)
    with pytest.raises(IntentRejected):
        synthetic_store(tmp_path)


@pytest.mark.parametrize('fault', ['write','file_fsync','directory_fsync'])
def test_partial_preparation_never_yields_proof_and_closes_resources(tmp_path,monkeypatch,fault):
    from app.services.audio import retained_source as implementation
    upload,retained=tmp_path/'upload',tmp_path/'retained'
    upload.mkdir(mode=0o700)
    retained.mkdir(mode=0o700)
    reference,_,_=stored(upload)
    with synthetic_store(retained) as store,LinuxAudioInputBoundary(upload) as boundary:
        with boundary.acquire(reference,cancellation=Token()) as verified:
            before=len(os.listdir('/proc/self/fd'))
            real_fsync=os.fsync
            def fsync(fd):
                import stat
                is_dir=stat.S_ISDIR(os.fstat(fd).st_mode)
                if is_dir==(fault=='directory_fsync'):
                    raise OSError(errno.EIO,'SYNTHETIC_PRIVATE_DETAIL')
                real_fsync(fd)
            with monkeypatch.context() as scoped:
                if fault=='write':
                    def write(fd,view):
                        raise OSError(errno.ENOSPC,'SYNTHETIC_PRIVATE_DETAIL')
                    scoped.setattr(implementation.os,'write',write)
                else:
                    scoped.setattr(implementation.os,'fsync',fsync)
                with pytest.raises(IntentRejected) as error:
                    with store.prepare(verified,uuid4(),uuid4(),cancellation=Token()):
                        pytest.fail('Failed preparation yielded a proof')
            assert 'PRIVATE' not in str(error.value)
            assert store._active==0 and len(os.listdir('/proc/self/fd'))==before
            # Unregistered files remain; failure does not authorize deletion.
            assert list(retained.glob('*.lock'))


def test_exclusive_creation_lock_lifetime_short_writes_and_no_reuse(tmp_path,monkeypatch):
    from app.services.audio import retained_source as implementation
    upload,retained=tmp_path/'upload',tmp_path/'retained'
    upload.mkdir(mode=0o700)
    retained.mkdir(mode=0o700)
    reference,_,data=stored(upload)
    sid,cid=uuid4(),uuid4()
    real_write=os.write
    with synthetic_store(retained) as store,LinuxAudioInputBoundary(upload) as boundary:
        with boundary.acquire(reference,cancellation=Token()) as verified:
            with monkeypatch.context() as scoped:
                scoped.setattr(implementation.os,'write',lambda fd,view:real_write(fd,view[:7]))
                with store.prepare(verified,sid,cid,cancellation=Token()) as prepared:
                    manifest=prepared.manifest
                    lock=os.open(retained/(str(sid)+'.lock'),os.O_RDWR)
                    try:
                        with pytest.raises(BlockingIOError):
                            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                        with pytest.raises(IntentRejected,match='QUARANTINED'):
                            store.close()
                    finally:
                        os.close(lock)
            assert (retained/(str(sid)+'.wav')).read_bytes()==data
            with pytest.raises(IntentRejected):
                with store.prepare(verified,sid,cid,cancellation=Token()):
                    pytest.fail('Source ID reused')
    # A fresh owner reopens exact bytes without any old descriptor.
    with synthetic_store(retained) as restarted:
        with restarted.acquire(manifest,cancellation=Token()) as verified:
            assert verified.descriptor.evidence==manifest.descriptor.evidence


@pytest.mark.parametrize('mutation',['missing','changed','symlink','hardlink','mode'])
def test_registered_source_substitution_never_falls_back_to_upload(tmp_path,mutation):
    upload,retained=tmp_path/'upload',tmp_path/'retained'
    upload.mkdir(mode=0o700)
    retained.mkdir(mode=0o700)
    reference,original,_=stored(upload)
    with synthetic_store(retained) as store,LinuxAudioInputBoundary(upload) as boundary:
        with boundary.acquire(reference,cancellation=Token()) as verified:
            with store.prepare(verified,uuid4(),uuid4(),cancellation=Token()) as prepared:
                manifest=prepared.manifest
        path=retained/(str(manifest.id)+'.wav')
        if mutation in {'missing','changed','symlink'}:
            path.unlink()
        if mutation=='changed':
            path.write_bytes(b'changed')
            path.chmod(0o400)
        elif mutation=='symlink':
            path.symlink_to(original)
        elif mutation=='hardlink':
            os.link(path,retained/'alias')
        elif mutation=='mode':
            path.chmod(0o600)
        from app.domain.audio_input import AudioInputError
        with pytest.raises((IntentRejected,AudioInputError)):
            with store.acquire(manifest,cancellation=Token()):
                pytest.fail('Substituted retained source accepted')


def test_lower_reader_limit_and_cancellation_before_any_retention(tmp_path):
    from app.domain.audio_input import AudioInputLimits, AudioInputError, AudioInputErrorCode
    upload,retained=tmp_path/'upload',tmp_path/'retained'
    upload.mkdir(mode=0o700)
    retained.mkdir(mode=0o700)
    reference,_,data=stored(upload)
    with synthetic_store(retained) as store,LinuxAudioInputBoundary(upload,limits=AudioInputLimits(buffer_bytes=8)) as boundary:
        with boundary.acquire(reference,cancellation=Token()) as verified:
            assert verified.reader_chunk_bytes==8
            with pytest.raises(AudioInputError) as error:
                with store.prepare(verified,uuid4(),uuid4(),cancellation=Token(True)):
                    pytest.fail('Cancellation ignored')
            assert error.value.code==AudioInputErrorCode.CANCELLED
            assert not list(retained.iterdir())
            with store.prepare(verified,uuid4(),uuid4(),cancellation=Token()) as prepared:
                assert (retained/(str(prepared.manifest.id)+'.wav')).read_bytes()==data


@pytest.mark.parametrize('closing_kind',['writer','lock'])
def test_uncertain_close_quarantines_owner_and_closes_other_descriptors(tmp_path,monkeypatch,closing_kind):
    from app.services.audio import retained_source as implementation
    upload,retained=tmp_path/'upload',tmp_path/'retained'
    upload.mkdir(mode=0o700)
    retained.mkdir(mode=0o700)
    reference,_,_=stored(upload)
    store=synthetic_store(retained)
    with LinuxAudioInputBoundary(upload) as boundary:
        with boundary.acquire(reference,cancellation=Token()) as verified:
            before=len(os.listdir('/proc/self/fd'))
            real_close=os.close
            failed=False
            def close(fd):
                nonlocal failed
                import stat
                info=os.fstat(fd)
                writer=(fcntl.fcntl(fd,fcntl.F_GETFL)&os.O_ACCMODE)==os.O_WRONLY
                target=writer if closing_kind=='writer' else stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode)==0o600
                real_close(fd)
                if target and not failed:
                    failed=True
                    raise OSError(errno.EIO,'SYNTHETIC_PRIVATE_DETAIL')
            with monkeypatch.context() as scoped:
                scoped.setattr(implementation.os,'close',close)
                with pytest.raises(IntentRejected,match='QUARANTINED'):
                    with store.prepare(verified,uuid4(),uuid4(),cancellation=Token()):
                        pass
            assert failed and len(os.listdir('/proc/self/fd'))==before
            with pytest.raises(IntentRejected,match='QUARANTINED'):
                with store.prepare(verified,uuid4(),uuid4(),cancellation=Token()):
                    pytest.fail('Quarantined store reused')
    with pytest.raises(IntentRejected,match='QUARANTINED'):
        store.close()


def test_storage_governance_denial_precedes_file_creation(tmp_path):
    upload,retained=tmp_path/'upload',tmp_path/'retained'
    upload.mkdir(mode=0o700)
    retained.mkdir(mode=0o700)
    reference,_,_=stored(upload)
    def denied(manifest):
        raise IntentRejected('POLICY_REQUIRED')
    with Store(retained,require_storage_policy=denied) as store,LinuxAudioInputBoundary(upload) as boundary:
        with boundary.acquire(reference,cancellation=Token()) as verified:
            with pytest.raises(IntentRejected,match='POLICY_REQUIRED'):
                with store.prepare(verified,uuid4(),uuid4(),cancellation=Token()):
                    pytest.fail('Missing governance allowed retention')
    assert not list(retained.iterdir())


def test_store_cannot_close_during_policy_check_before_first_file_open(tmp_path):
    upload,retained=tmp_path/'upload',tmp_path/'retained'
    upload.mkdir(mode=0o700)
    retained.mkdir(mode=0o700)
    reference,_,_=stored(upload)
    def policy(manifest):
        with pytest.raises(IntentRejected,match='QUARANTINED'):
            store.close()
    with Store(retained,require_storage_policy=policy) as store,LinuxAudioInputBoundary(upload) as boundary:
        with boundary.acquire(reference,cancellation=Token()) as verified:
            with store.prepare(verified,uuid4(),uuid4(),cancellation=Token()) as prepared:
                prepared.require_open()


def test_separate_process_reopens_only_durable_manifest_and_bytes(tmp_path):
    import json
    import subprocess
    import sys
    upload,retained=tmp_path/'upload',tmp_path/'retained'
    upload.mkdir(mode=0o700)
    retained.mkdir(mode=0o700)
    reference,original,_=stored(upload)
    with synthetic_store(retained) as store,LinuxAudioInputBoundary(upload) as boundary:
        with boundary.acquire(reference,cancellation=Token()) as verified:
            with store.prepare(verified,uuid4(),uuid4(),cancellation=Token()) as prepared:
                m=prepared.manifest
                document=dict(id=str(m.id),consultation_id=str(m.consultation_id),measurement=m.measurement())
    original.unlink()
    # A new interpreter receives no snapshot/retention descriptors. It must
    # reconstruct measured expectations and acquire a new B3 sealed snapshot.
    script='''
import json,sys
from uuid import UUID,uuid4
from app.domain.processing_intent import SourceManifest
from app.domain.audio_input import AudioDescriptor
from app.domain.transcript_persistence import VerifiedAudioEvidence
from app.services.audio.retained_source import RetainedSourceStore
class Token:
    def is_cancelled(self): return False
d=json.loads(sys.argv[2]); m=d['measurement']; aid=UUID(m['audio_id'])
e=VerifiedAudioEvidence(aid,m['sha256'],m['byte_length'],m['binding_origin'],m['duration_ms'],m['duration_method'])
a=AudioDescriptor(uuid4(),e,m['format_profile'],m['sample_rate_hz'],m['channels'],m['sample_width_bytes'],m['sample_frames'])
s=SourceManifest(UUID(d['id']),UUID(d['consultation_id']),aid,a)
with RetainedSourceStore(sys.argv[1],require_storage_policy=lambda m:None) as store:
    with store.acquire(s,cancellation=Token()) as verified:
        assert verified.descriptor.evidence==e
print('verified')
'''
    result=subprocess.run([sys.executable,'-B','-c',script,str(retained),json.dumps(document)],
        close_fds=True,capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stderr
    assert result.stdout.strip()=='verified'
