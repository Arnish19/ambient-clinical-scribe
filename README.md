# Ambient Clinical Scribe

A local-first student project that turns fictional consultation audio into a transcript, a SOAP (Subjective, Objective, Assessment and Plan) draft, advisory ICD-10-CM suggestions and a reviewer-controlled PDF. It explores how structured extraction, evidence checks and manual review can help catch errors in AI-assisted documentation.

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
    R -->|Edited assessment| ICD
    R --> PDF[Reviewed PDF]
```

- **Transcribe** MP3, WAV, M4A or FLAC audio with Faster-Whisper `base` on CPU.
- **Draft** Subjective, Objective, Assessment and Plan sections. Mistral selects history facts and proposes excerpts. Validation checks section eligibility and marks unsupported sections undocumented.
- **Review** advisory ICD-10-CM matches. The matcher accepts a whole catalog term after a direct introduction such as “My assessment is”. Uncertainty or extra statements can produce no match. After editing Assessment, refresh suggestions and confirm your selection again. This lookup sends the current assessment to the local API without overwriting the stored note.

Follow the [V1 setup guide](docs/development-setup.md#docker-compose-v1) to prepare a separate PostgreSQL database, cache Whisper and `mistral:latest`, and start the loopback Compose stack. Supply an [authorized local catalog](docs/data-provenance.md#supply-a-local-catalog) for ICD lookup and the original PDF. The UI uses port 18501 and [API documentation](http://127.0.0.1:18000/docs) uses 18000.

**Stack** · The locked development environment uses FastAPI 0.139.0, Streamlit 1.66.1, SQLAlchemy 2.0.51, Faster-Whisper 1.2.1, CTranslate2 4.9.2, Ollama Python client 0.6.2 and ReportLab 5.0.0. Compose pins PostgreSQL 16.16 and Ollama server 0.40.21.

## Fictional workflow in screenshots

The following captures come from the verified natural-speech headache consultation. Reviewer edits used the fictional reference script.

![Dashboard with generated transcript](docs/images/dashboard-transcription.png)

*Actual Faster-Whisper transcription of fictional natural speech.*

![Reviewer correcting the missing pulse measurement](docs/images/soap-review-correction.png)

*Reviewer restores the omitted pulse measurement. The original AI-generated section remains visible.*

![Explicit ICD selection](docs/images/icd-selection-confirmation.png)

*Advisory catalog match after refreshing the assessment, with R51 explicitly selected and confirmed. The score measures catalog text similarity.*

![Session-reviewed PDF](docs/images/session-reviewed-pdf.png)

*Exported session-reviewed draft containing the corrections and confirmed ICD selection.*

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

The ten evaluation examples score simulated outputs and measure fixture behavior. See [testing](docs/testing.md) for browser checks and real-model acceptance.

Local verification on 22 December 2026 covered 944 passing offline pytest cases (200 live cases deselected), seven V1 PostgreSQL tests and six synthetic browser workflows. The rebuilt Docker image completed two fictional consultations spoken by a human, including review and PDF export. The positive ICD smoke test passed on the headache recording. These are local results for the portfolio candidate, with substantial draft errors observed in both recordings.

## Limits and V2 extension

- **Speech recognition:** the two natural-speech examples included misrecognition of anatomical location, medication and allergy wording. Incorrect source text can carry into the SOAP draft.
- **Information extraction:** a documented pulse of 72 bpm was omitted because the transcript began with “Your pulse measured”. Punctuation in “no, no allergies” also caused incorrect complaint classification. The conservative rules can miss information already present in the transcript.
- **ICD and review:** catalog matching can abstain or miss synonyms. Review the transcript, correct the draft, refresh codes after assessment edits and explicitly confirm the selection. V1 review is session-only and unauthenticated. Use a fresh upload for a new SOAP run because the schema stores one note per transcript.

[V2](docs/architecture/release-architecture.md) is a partially verified engineering extension for persistent review, evidence citations, scoped grants and finalized PDFs. Browser tests use synthetic identities and preloaded records. External authentication, ingestion and worker orchestration remain incomplete.

## Credits and distribution

Public development is credited to [Arnish19](https://github.com/Arnish19). The imported review snapshot and subsequent AI-assisted integration are described in [source provenance and contributor attribution](NOTICE.md). The owner has authorized publication of the imported source and authored synthetic fixtures. A distribution license has been deferred. See [data provenance](docs/data-provenance.md) for the simulated interviews and historical CMS catalog.
