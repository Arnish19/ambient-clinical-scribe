# Ambient Clinical Scribe runtime architecture

## V1 · Default demonstration

Streamlit sends the audio to FastAPI. PostgreSQL stores metadata, the transcript and the generated SOAP note while the upload directory holds the recording. V1 reuses an existing transcript. A new SOAP request generates a new draft, so use a fresh upload ID to avoid the one-note-per-transcript constraint.

The server builds numbered history candidates for Mistral to select. It checks excerpts for Objective, Assessment and Plan against the transcript and their intended section. The V1 catalog matcher strips a standalone Assessment heading and the leading phrase “My assessment is” before whole-term matching. It keeps qualifiers and additional statements. It never requests a diagnosis from a model.

A bodyless `POST /api/v1/icd/{audio_id}` uses the stored assessment. An optional JSON body such as `{"assessment":"My assessment is headache."}` requests a transient lookup against that consultation. An empty string produces no matches. The request accepts up to 10,000 characters. Only the original note is persisted. The original PDF always uses stored content. The [reviewed PDF](../../frontend/REVIEWED_EXPORT.md) uses the current session’s edits and explicitly confirmed codes.

## V2 · Partially verified extension

Setting `ACS_V2_REVIEW_API_URL` opens a separate workspace for an existing consultation with generated revisions. V1 uploads do not populate V2 automatically. The API enforces scoped permissions, revision preconditions and idempotency. Confirmation and finalization refer to specific revisions. The synthetic test harness exercises this path with fixture credentials.

```mermaid
flowchart TD
    User[Browser] --> UI[Streamlit dashboard]
    UI -->|V1 upload, transcript, SOAP, ICD, export| V1[FastAPI V1]
    V1 --> Media[Local audio storage]
    V1 --> ASR[Faster-Whisper base, CPU int8]
    V1 --> Mistral[Mistral via Ollama]
    V1 --> Ground[Anchored Subjective and grounded clinical excerpts]
    Mistral --> Ground
    Ground --> ICD[ICD-10 catalog search and abstention]
    V1 --> V1PDF[Stored-output ReportLab PDF]
    UI --> Session[V1 session review and reviewed PDF]
    V1 --> DB[(PostgreSQL)]
    UI -->|V2 API and forwarded Bearer credential| Identity[Compatible ingress and verified identity adapter]
    User -->|Direct download| Identity
    Identity --> V2[FastAPI V2 review and scoped grants]
    V2 --> Evidence[Statement citations to immutable transcript segments]
    V2 --> Version[SOAP and ICD revisions, receipts and current heads]
    Version --> Final[Reviewer attestation and finalization]
    Final --> PDF[Authorized exact finalization PDF]
    Evidence --> DB
    Version --> DB
    Final --> DB
    Services[Separately invoked V2 processing library] -.-> Retained[Verified retained input and durable intent]
    Retained -.-> Attempt[Fenced lease, supervised synthetic execution, ACK and recovery]
    Attempt -.-> DB
    Structured[Callable structured SOAP generation and publication] -.-> Mistral
    Structured -.-> Evidence
```

Solid edges describe the request paths with their configured dependencies. Dashed edges show separately invoked code exercised by service and PostgreSQL tests. Production orchestration for durable work and initial V2 consultation ingestion still needs wiring. The synthetic browser harness supplies fixture data and identity through an isolated FastAPI app backed by temporary SQLite. It exercises actual review repositories and the dashboard without sending audio to a model.

See [deployment and identity setup](../development-setup.md) and [the regression procedures](../testing.md).
