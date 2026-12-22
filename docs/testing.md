# Testing and evaluation

Use the pinned development environment in [Development setup](development-setup.md). Run from the repository root.

## Offline pytest and frontend tests

```sh
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q frontend/tests tests -m "not database and not real_models"
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q frontend/tests
python -m alembic heads
python -c "from migrations.preflight import verify_revision; verify_revision()"
```

The first command exercises the V1 HTTP contract, V2 review and evidence, durable processing through fakes, Streamlit interactions, PDF generation, and static migration checks. Ordinary backend tests guard Python socket connections and stub the V1 model and database boundaries. The two root database launchers require explicit interactive approval. Their unit tests import them without starting a database. The frontend-only selection uses Streamlit AppTest and fixtures for the HTTP transport.

The WAV regressions decode a generated tone without model weights. The evaluator runs ten authored examples with simulated outputs. Use its scores to check metric calculations and regression behavior. Real-model performance and clinical accuracy require different evidence.

The migration graph check expects the single head `0030_review_icd_items`. Test cases additionally cover guards, offline SQL output and reviewed metadata. Online PostgreSQL and real-model tests have explicit opt-in and target guards. Run database-backed tests only with separately approved commands and a disposable target.

## Chromium regressions

Use Node.js 24.22.2, npm, Chromium, and `pdftotext` (provided by Poppler). To install the matching Playwright package and Chromium for local synthetic runs:

```sh
ACS_BROWSER_DIR="$(mktemp -d)"
npm install --ignore-scripts --no-audit --no-fund --prefix "$ACS_BROWSER_DIR" playwright-core@1.63.0
"$ACS_BROWSER_DIR/node_modules/.bin/playwright-core" install chromium
PLAYWRIGHT_CORE_DIR="$ACS_BROWSER_DIR/node_modules/playwright-core"
CHROMIUM_BIN="$(node -p "require(process.argv[1]).chromium.executablePath()" "$PLAYWRIGHT_CORE_DIR")"
ACS_BROWSER_OUTPUT="$(mktemp -d)"
python -m tests.browser.run_review --playwright "$PLAYWRIGHT_CORE_DIR" \
  --chromium "$CHROMIUM_BIN" --output "$ACS_BROWSER_OUTPUT"
python -m tests.browser.run_review --security --playwright "$PLAYWRIGHT_CORE_DIR" \
  --chromium "$CHROMIUM_BIN" --output "$ACS_BROWSER_OUTPUT"
```

Install the Chromium system libraries if they are missing. The hosted workflow uses the Playwright `--with-deps` option. An existing compatible Chromium executable can also be supplied. The default run verifies V1 upload and export, both themes, desktop and narrow V2 review, session restoration, finalization and PDF text. The security run verifies linked transcript evidence, the expiring fixture identity, stale access, and direct PDF authorization. Both use temporary loopback services. The default run writes synthetic screenshots to the chosen temporary output directory.

## Static checks and dependency audit

```sh
python -m compileall -q app frontend evaluation migrations tests
ruff check --select E9,F63,F7,F82 app frontend evaluation migrations tests
ruff format --check frontend/config.py tests/browser/run_review.py
node --check tests/browser/review.cjs
node --check tests/browser/review_security.cjs
git diff --check
pip-audit --disable-pip --require-hashes -r requirements.lock
pip-audit --disable-pip --require-hashes -r requirements-dev.lock
```

Use Ruff 0.16.2 and pip-audit 2.10.1. Formatting is enforced on the release’s touched Python runtime and harness files. Static error checks cover the application and test packages. pip-audit queries the advisory service for locked packages and includes the runtime dependency pins. It does not scan system packages, base images or model files.

## GitHub Actions

The [local workflow definition](../.github/workflows/ci.yml) specifies the offline suite and migration graph, the two Chromium runs, the Python advisory audit, and Compose validation plus an application image build. Pull requests use read-only repository permissions and require no project secrets. CI installs dependencies and Chromium from public registries. CI uses no real model weights, live PostgreSQL, identity provider, release publishing, or deployment jobs. Hosted execution is unverified. Docker runtime validation and external V2 ingress are separate acceptance checks.

## Opt-in PostgreSQL and inference runbooks

The V1 database tests use a separately provisioned database, with isolated test schemas rolled back after each case. Set `ACS_TEST_DATABASE_URL` to the approved loopback `postgresql+psycopg2` URL and `ACS_TEST_DISPOSABLE_DATABASE` to the exact confirmed name beginning `acs_test_`. Guarded migration and committed-concurrency suites have additional target and mode checks. Review the target and identity checks in `migrations/safety.py` and the harness before approving live tests.

The existing V1 real-model harness additionally requires a synthetic spoken recording and its SHA-256, a new or reserved disposable schema and an isolated upload directory. Set `ACS_SMOKE_AUDIO`, `ACS_SMOKE_AUDIO_SHA256`, `ACS_SMOKE_AUDIO_CLASSIFICATION=synthetic`, `ACS_SMOKE_SCHEMA`, `ACS_TEST_UPLOAD_DIRECTORY`, and the matching `ACS_TEST_DISPOSABLE_UPLOAD_DIRECTORY`. Supply cached Whisper `base` and local Ollama `mistral:latest` before running. Configure the [local ICD catalog](data-provenance.md#supply-a-local-catalog) and review the guard in `tests/integration/v1_smoke.py` before approving a real run. The harness refuses mismatched targets and resumes only with the same database, schema and audio hash.

The V1 smoke worker expects Ollama at `127.0.0.1:11434` and reads `app/data/icd10.csv` from the host. The pytest entry point resumes an initialized schema. Only the separate CLI with `--initialize-schema` creates it, and that command also attempts the workflow. The smoke assertion requires a **nonempty ICD result**. A valid abstention fails this particular test before its PDF check. The browser workflow accepts an explicitly confirmed empty selection.

Run the committed V2 review test separately from the empty-catalog groups. It needs a verified disposable migration database at `0030_review_icd_items`. The guarded upgrade requires `002b5_attempt_execution` immediately before the review revision. Verify that head and use the dedicated review opt-in plus `ACS_MIGRATION_TEST_DIAGNOSTICS=category-v1` for that test. Its downgrade-refusal assertion checks the sanitized SQLSTATE. Keep the application database at the V1 baseline.

## Real-model acceptance

This is a separate manual V1 check. The smoke harness above targets its own guarded test environment. Do not point it at the Compose database.

1. Confirm authorization for a fresh disposable [Compose project](development-setup.md#docker-compose-v1), its empty database and baseline SQL, and any model provisioning. Verify project labels, database identity, network, four new volumes and free loopback ports. Never mount existing database or upload storage. Keep the local catalog read-only. Use separate copies of authorized model caches or approved downloads into the new model volumes.
2. Record the application revision, prompt digest, CPU settings, Whisper snapshot, Mistral model ID and catalog year. Start only this project. Check the API at `http://127.0.0.1:18000/api/v1/health` and the dashboard at `http://127.0.0.1:18501`.
3. Create a fresh spoken fictional consultation with a written reference. Include a symptom, a denial, a completed measurement, an explicit impression and a follow-up. Use a second example without findings or a plan to check abstention. Never upload patient audio. Use a new upload ID per case.
4. Upload through Streamlit. Run real Faster-Whisper transcription and compare the words, numbers, attribution and negation against the reference before asking Mistral to generate SOAP. Record transcription errors separately.
5. Compare each generated section with the transcript and original reference. Check the saved four strings against the UI using read-only inspection of the isolated database. Count omitted and unsupported facts. Missing evidence should produce `Not documented in transcript`. A completely unusable draft may return HTTP 502.
6. With an authorized catalog, compare ICD suggestions against the stored assessment. Edit Assessment, mark the note reviewed and verify that a previous code cannot be confirmed until refresh. Refresh suggestions, check the new result against the edited assessment and confirm a supported suggestion or explicitly select no codes. Compare the session PDF with the unchanged original. Without a catalog record the ICD and dependent export steps as blocked. An unavailable catalog differs from a valid empty match.
7. Download the original and reviewed PDFs privately. Use `pdftotext -layout` to compare the text and identifiers, check that only the reviewed copy has the edit and confirmed codes, and confirm both are labeled as drafts. Close the browser and stop just this project. Keep recordings, outputs, database contents and logs out of Git.

Report the exact inputs and observed limits of any approved run without publishing private text or credentials. A completed workflow alone cannot establish model accuracy.
