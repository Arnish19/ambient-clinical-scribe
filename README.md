# Ambient Clinical Scribe

A student project that turns a fictional consultation recording into a transcript, a SOAP draft and a reviewer-controlled PDF. The goal is to make omissions and unsupported additions easier to spot before a draft leaves the dashboard.

**Use fictional data only.** This educational prototype has no clinical accuracy or production validation. Keep the unauthenticated V1 demo on loopback.

## Try the synthetic demo

Use CPython 3.14.10 on Linux x86-64. From the repository root, run

```sh
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install --only-binary=:all: --require-hashes -r requirements-dev.lock
python -m tests.browser.run_review --serve-v1
```

Open the printed URL and upload the generated silent WAV. The runner supplies **scripted responses** for upload, transcription, SOAP and ICD lookup. You can try the real review interface and PDF export without PostgreSQL, model weights or API keys.

1. Generate the transcript and SOAP draft. Change the Subjective text and mark the draft reviewed.
2. Request ICD suggestions. Select a code or explicitly confirm an empty selection.
3. Download the session-reviewed PDF and compare it with the original. Only the reviewed copy contains your edit. Stop the demo with Ctrl+C.

## How V1 works with real models

```mermaid
flowchart LR
    UI[Streamlit] --> API[FastAPI V1]
    API --> ASR[Faster-Whisper on CPU]
    ASR --> T[Transcript]
    T --> L[Mistral via Ollama]
    L --> G[SOAP validation]
    G --> DB[(PostgreSQL)]
    T --> DB
    DB --> ICD[ICD catalog lookup]
    DB --> O[Original draft PDF]
    G --> R[Session review]
    ICD --> R
    R --> PDF[Reviewed PDF]
```

- **Transcribe** MP3, WAV, M4A or FLAC audio with Faster-Whisper `base` on CPU.
- **Draft** Subjective, Objective, Assessment and Plan sections. Mistral selects history facts and proposes excerpts. Validation checks section eligibility and marks unsupported sections undocumented.
- **Review** advisory ICD-10-CM matches. The matcher accepts a whole catalog term after a direct introduction such as “My assessment is”. Uncertainty or extra statements can produce no match. After editing Assessment, refresh suggestions and confirm your selection again. This lookup sends the current assessment to the local API without overwriting the stored note.

Follow the [V1 setup guide](docs/development-setup.md#docker-compose-v1) to prepare a separate PostgreSQL database, cache Whisper and `mistral:latest`, and start the loopback Compose stack. Supply an [authorized local catalog](docs/data-provenance.md#supply-a-local-catalog) for ICD lookup and the original PDF. The UI uses port 18501 and [API documentation](http://127.0.0.1:18000/docs) uses 18000.

**Stack** · The locked development environment uses FastAPI 0.139.0, Streamlit 1.66.1, SQLAlchemy 2.0.51, Faster-Whisper 1.2.1, CTranslate2 4.9.2, Ollama Python client 0.6.2 and ReportLab 5.0.0. Compose pins PostgreSQL 16.16 and Ollama server 0.40.21.

## V1 API

| Method | Path | Result |
|---|---|---|
| GET | `/`, `/api/v1/health` | Service information and liveness |
| POST | `/api/v1/audio/upload` | Recording ID |
| POST | `/api/v1/transcript/{audio_id}` | Stored or newly generated transcript |
| POST | `/api/v1/soap/{audio_id}` | Four-section draft |
| POST | `/api/v1/icd/{audio_id}` | Advisory lookup from stored or [reviewer-provided assessment](docs/architecture/release-architecture.md) |
| GET | `/api/v1/report/{audio_id}` | Original draft PDF |

Streamlit builds the [reviewed PDF](frontend/REVIEWED_EXPORT.md) locally. Download it before leaving the session.

## Code and verification

| Path | Responsibility |
|---|---|
| `app/` | Routes, prompts, validation, services and repositories |
| `frontend/` | Streamlit review and export |
| `migrations/` | Guarded Alembic revisions |
| `tests/`, `frontend/tests/` | API, domain, migration and UI regressions |
| `evaluation/`, `docs/` | Synthetic metrics, setup and architecture |

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q frontend/tests tests -m 'not database and not real_models'
python -m evaluation.run --dataset synthetic --k 3 --json-output /tmp/acs-metrics.json
```

The ten examples score simulated transcripts, supplied fact labels, evidence references and ICD ranking. They measure fixture behavior. See [testing](docs/testing.md) for browser checks and separate real-model acceptance.

## Limits and V2 extension

Speech recognition errors can carry into the draft. History rules can miss unfamiliar wording, and conservative matching can miss synonyms. Use a fresh upload for a new SOAP run. The V1 schema stores one note per transcript.

[V2](docs/architecture/release-architecture.md) is a partially verified engineering extension for persistent review, evidence citations, scoped grants and finalized PDFs. Browser tests use synthetic identities and preloaded records. External authentication, ingestion and worker orchestration remain incomplete.

## Credits and distribution

The public development history is attributed to Arnish19. See [source provenance and pending licensing](NOTICE.md) for imported work and [data provenance](docs/data-provenance.md) for the simulated interviews and historical CMS catalog.
