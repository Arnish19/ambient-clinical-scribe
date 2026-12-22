"""Opt-in real V1 workflow. Invoke as a module; see docs/testing.md.

No application imports, connections or inference happen before preflight.
This worker emits safe stage codes/counts only, including on failures.
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from tests.support import (
    ROOT, SETTING_NAMES, disposable_database_url,
    disposable_upload_directory, safe_test_engine, verify_database,
)


class SmokeFailure(Exception):
    pass


@contextlib.contextmanager
def suppress_provider_diagnostics():
    """Suppress Python and native-library stdout/stderr in this worker only."""
    with open(os.devnull, "w") as sink:
        saved = [os.dup(1), os.dup(2)]
        try:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                yield
        finally:
            for target, descriptor in zip((1, 2), saved):
                os.dup2(descriptor, target)
                os.close(descriptor)


def require(condition):
    if not condition:
        raise SmokeFailure()


def preflight(environ):
    url = disposable_database_url(environ)
    uploads = disposable_upload_directory(environ)
    schema = environ.get("ACS_SMOKE_SCHEMA", "")
    require(re.fullmatch(r"acs_test_[a-z0-9_]+", schema) is not None)
    require(environ.get("ACS_SMOKE_AUDIO_CLASSIFICATION") in {"synthetic", "deidentified"})
    source = Path(environ.get("ACS_SMOKE_AUDIO", ""))
    require(source.is_absolute() and source.is_file() and not source.is_symlink())
    require(source.stat().st_size <= 100 * 1024 * 1024)
    require(source.suffix.lower() in {".mp3", ".wav", ".m4a", ".flac"})
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    require(digest == environ.get("ACS_SMOKE_AUDIO_SHA256"))
    require((ROOT / "app" / "data" / "icd10.csv").is_file())
    return url, uploads, schema, source.suffix.lower(), data, digest


def save_manifest(path, value):
    require(not path.is_symlink())
    temporary = path.with_suffix(".pending")
    # Exclusive creation refuses stale/foreign files rather than overwriting.
    with temporary.open("x", encoding="utf-8") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def run(initialize_schema):
    stage = "preflight"
    engine = None
    lock_connection = None
    previous_cwd = Path.cwd()
    try:
        url, uploads, schema, extension, data, digest = preflight(os.environ)
        excluded = SETTING_NAMES | {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "OLLAMA_API_KEY"}
        environment = {key: value for key, value in os.environ.items()
                       if key.upper() not in excluded}
        environment.update({
            "DATABASE_URL": url.render_as_string(hide_password=False),
            "DEBUG": "false",
            "UPLOAD_DIRECTORY": str(uploads), "MAX_AUDIO_SIZE_MB": "100",
            "OLLAMA_HOST": "http://127.0.0.1:11434", "HF_HUB_OFFLINE": "1",
            "NO_PROXY": "127.0.0.1,localhost,::1",
        })
        with patch.dict(os.environ, environment, clear=True), tempfile.TemporaryDirectory(prefix="acs_test_worker_") as work:
            work = Path(work)
            prompts = work / "app" / "prompts"
            prompts.mkdir(parents=True)
            for name in ("soap_prompt.txt", "icd_prompt.txt"):
                shutil.copyfile(ROOT / "app" / "prompts" / name, prompts / name)
            os.chdir(work)
            # Do not import the production logger or expose provider tracebacks.
            logger_module = ModuleType("app.core.logger")
            logger_module.logger = Mock()
            sys.modules["app.core.logger"] = logger_module

            stage = "database_preflight"
            engine = safe_test_engine(os.environ, schema=schema)
            lock_connection = engine.connect()
            verify_database(lock_connection, url.database)
            require(lock_connection.scalar(text(
                "SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"
            ), {"key": "acs_v1_smoke:" + schema}))
            manifest_path = uploads / "smoke-manifest.json"
            require(not manifest_path.is_symlink())
            identity = {"database": url.database, "schema": schema, "audio_sha256": digest}
            if manifest_path.exists():
                manifest = json.loads(manifest_path.read_text())
                require(all(manifest.get(key) == value for key, value in identity.items()))
            else:
                require(not any(uploads.iterdir()))
                manifest = {**identity, "audio_id": None, "completed": False}
            from app.database.base import Base
            from app.database.models import Audio, SOAPNote, Transcript

            exists = lock_connection.scalar(text(
                "SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=:schema)"
            ), {"schema": schema})
            if initialize_schema:
                require(not exists)
                stage = "initialize_test_schema"
                lock_connection.execute(text(f'CREATE SCHEMA "{schema}"'))
                lock_connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
                Base.metadata.create_all(lock_connection)  # Test namespace only, never a migration.
                lock_connection.commit()
            else:
                require(exists)
                lock_connection.commit()
            require(lock_connection.scalar(text("SELECT current_schema()")) == schema)
            # Existing namespaces must already contain exactly the V1 tables.
            tables = set(lock_connection.scalars(text(
                "SELECT tablename FROM pg_tables WHERE schemaname=:schema"
            ), {"schema": schema}))
            require(tables == {"audio_files", "transcripts", "soap_notes"})
            lock_connection.commit()
            save_manifest(manifest_path, manifest)

            sessions = sessionmaker(bind=engine, expire_on_commit=False)
            db_module = ModuleType("app.database.session")
            db_module.engine = engine
            db_module.SessionLocal = sessions

            def get_db():
                with sessions() as db:
                    yield db

            db_module.get_db = get_db
            sys.modules["app.database.session"] = db_module
            stage = "cached_model_initialization"
            import faster_whisper

            real_model = faster_whisper.WhisperModel

            def cached_model(*args, **kwargs):
                kwargs["local_files_only"] = True
                return real_model(*args, **kwargs)

            faster_whisper.WhisperModel = cached_model
            from app.main import app
            from fastapi.testclient import TestClient

            original_filename = "acs_smoke_" + digest + extension
            mime = {".mp3": "audio/mpeg", ".wav": "audio/wav",
                    ".m4a": "audio/mp4", ".flac": "audio/flac"}[extension]
            completed = []
            with TestClient(app, raise_server_exceptions=False) as client:
                stage = "health"
                require(client.get("/").status_code == 200)
                require(client.get("/api/v1/health").status_code == 200)
                completed.append(stage)
                stage = "upload_or_resume"
                with sessions() as db:
                    matches = list(db.scalars(select(Audio).where(Audio.original_filename == original_filename)))
                    require(len(matches) <= 1)
                    audio = matches[0] if matches else None
                    if manifest["audio_id"] is not None:
                        require(audio is not None and str(audio.id) == manifest["audio_id"])
                    resumed = audio is not None
                if audio is None:
                    response = client.post("/api/v1/audio/upload", files={"file": (original_filename, data, mime)})
                    require(response.status_code == 200)
                    from uuid import UUID

                    audio_id = UUID(response.json()["id"])
                else:
                    audio_id = audio.id
                with sessions() as db:
                    audio = db.get(Audio, audio_id)
                    require(audio is not None)
                    stored = Path(audio.file_path)
                    require(stored.parent == uploads and stored.resolve() == stored and stored.is_file())
                    require(stored.name == audio.stored_filename)
                    require(hashlib.sha256(stored.read_bytes()).hexdigest() == digest)
                manifest["audio_id"] = str(audio_id)
                save_manifest(manifest_path, manifest)
                completed.append(stage)

                stage = "transcription"
                with sessions() as db:
                    transcript = db.scalar(select(Transcript).where(Transcript.audio_id == audio_id))
                if transcript is None:
                    response = client.post(f"/api/v1/transcript/{audio_id}")
                    require(response.status_code == 200)
                with sessions() as db:
                    transcript = db.scalar(select(Transcript).where(Transcript.audio_id == audio_id))
                    require(transcript is not None and bool(transcript.transcript.strip()))
                    transcript_id = transcript.id
                completed.append(stage)

                stage = "soap"
                with sessions() as db:
                    soap = db.scalar(select(SOAPNote).where(SOAPNote.transcript_id == transcript_id))
                if soap is None:
                    require(client.post(f"/api/v1/soap/{audio_id}").status_code == 200)
                with sessions() as db:
                    soap = db.scalar(select(SOAPNote).where(SOAPNote.transcript_id == transcript_id))
                    require(soap is not None and all(isinstance(soap.soap_json.get(key), str)
                            for key in ("subjective", "objective", "assessment", "plan")))
                completed.append(stage)

                stage = "icd"
                response = client.post(f"/api/v1/icd/{audio_id}")
                require(response.status_code == 200)
                result = response.json()
                require(isinstance(result["normalized_diagnoses"], list))
                require(bool(result["recommendations"]))
                require(all(item["code"] and item["description"] and 0 <= item["confidence"] <= 100
                            for item in result["recommendations"]))
                completed.append(stage)
                stage = "pdf"
                response = client.get(f"/api/v1/report/{audio_id}")
                require(response.status_code == 200)
                require(response.headers["content-type"].startswith("application/pdf"))
                require(response.content.startswith(b"%PDF-") and response.content.rstrip().endswith(b"%%EOF"))
                completed.append(stage)
                manifest["completed"] = True
                save_manifest(manifest_path, manifest)
                return {"status": "passed", "stages": completed, "resumed_upload": resumed,
                        "pdf_bytes": len(response.content)}
    except Exception:
        # No repr, traceback, response body, transcript or SOAP output.
        return {"status": "failed", "stage": stage}
    finally:
        os.chdir(previous_cwd)
        if lock_connection is not None:
            lock_connection.close()
        if engine is not None:
            engine.dispose()  # Closes session advisory locks; does not drop data.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-real-models", action="store_true")
    parser.add_argument("--initialize-schema", action="store_true",
                        help="Explicitly create a NEW test-only schema and V1 tables; never a database")
    args = parser.parse_args()
    if not args.run_real_models:
        print(json.dumps({"status": "refused", "reason": "explicit_real_model_opt_in_required"}))
        return 2
    # Third-party diagnostics may contain prompts/outputs. Discard them, even
    # on failure; emit only our safe summary after leaving this context.
    try:
        with suppress_provider_diagnostics():
            result = run(args.initialize_schema)
    except Exception:
        result = {"status": "failed", "stage": "worker_cleanup"}
    print(json.dumps(result))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
