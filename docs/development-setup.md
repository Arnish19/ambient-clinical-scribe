# Development setup

For a quick walkthrough, use the [synthetic V1 demo](../README.md#try-the-synthetic-demo). The procedures below run real local inference on fictional audio. Model downloads and PostgreSQL setup are separate steps.

## Python and dependency policy

Use CPython 3.14.10 on Linux x86-64 from the repository root. The locks target binary wheels on that platform. Other platforms require separate verification. The host Python environment also provides the offline Alembic command for Compose.

```sh
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install --only-binary=:all: --require-hashes -r requirements-dev.lock
python -m pip check
```

The optional [real-model smoke test](testing.md#opt-in-postgresql-and-inference-runbooks) has separate host requirements. The Compose service names and internal ports apply only inside its network.

The application image installs `requirements.lock`. The development lock includes tests. The lock headers document the resolution commands. No cloud model key is required.

## Docker Compose V1

Use Docker Engine and the Compose plugin. The default project is `acs-portfolio`. Each project gets its own application image, default network and volumes for PostgreSQL, uploads, Ollama and Whisper. The API and UI bind to loopback ports **18000** and **18501**. PostgreSQL and Ollama have no host ports.

### 1. Prepare an isolated stack

Use a unique project name, keep it for all commands in this shell and check that the name and ports are unused. The example uses a shell function to apply the same options consistently. Use only a new private environment file in a fresh checkout. Generate a unique password locally and never share the rendered configuration.

```sh
umask 077
cp -n .env.compose.example .env.compose
# Set ACS_PORTFOLIO_DB_PASSWORD in .env.compose using a fresh hex value.
# Generate it privately with openssl rand -hex 32.
export ACS_PROJECT="acs-portfolio-$(date +%s)"
portfolio_compose() {
  docker compose --env-file .env.compose -p "$ACS_PROJECT" "$@"
}
docker ps -a --filter "label=com.docker.compose.project=$ACS_PROJECT"
docker volume ls --filter "label=com.docker.compose.project=$ACS_PROJECT"
docker network ls --filter "label=com.docker.compose.project=$ACS_PROJECT"
portfolio_compose config --quiet
```

Stop if any matching resources exist. Choose a fresh name and repeat the checks. For the complete workflow, [prepare the external ICD catalog](data-provenance.md#supply-a-local-catalog) and set its absolute path in `.env.compose`. The optional overlay mounts only this file, read-only. Keep the same project name and file selection for restarts.

### 2. Prepare the V1 database

Proceed only with an approved empty disposable target. Build the app and start just the two dependencies.

```sh
portfolio_compose build api
portfolio_compose up -d --wait postgres ollama
portfolio_compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U acs_portfolio -d acs_portfolio \
  -c "SELECT current_database(), current_user, inet_server_addr()" \
  -c "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
```

Confirm the new project's database and owner are both `acs_portfolio` and its public schema has no tables. The Compose bootstrap user is privileged. Keep it confined to this local demo.

Generate the baseline on the host using the activated environment. The two fixed arguments are identifiers required by the offline migration guard. The `--sql` flag generates SQL without opening a database connection.

```sh
V1_SQL="$(mktemp)"
ACS_MIGRATION_TEST_DATABASE_URL=postgresql+psycopg2://acs_test_v1_migration_runner@127.0.0.1/acs_test_v2_migration_disposable \
ACS_MIGRATION_TEST_CONFIRM_DATABASE=acs_test_v2_migration_disposable \
python -m alembic upgrade 002b0_v1_baseline --sql > "$V1_SQL"
```

Inspect the generated SQL. Apply it once, only after successful generation and confirmation of the empty target. Stop on any error. The V1 demo uses `002b0_v1_baseline`. Do not upgrade this demo to the V2 head.

```sh
portfolio_compose exec -T postgres psql -X -v ON_ERROR_STOP=1 \
  -U acs_portfolio -d acs_portfolio < "$V1_SQL"
portfolio_compose exec -T postgres psql -X -v ON_ERROR_STOP=1 \
  -U acs_portfolio -d acs_portfolio -c "SELECT version_num FROM public.alembic_version"
```

### 3. Prepare model caches and start V1

Each fresh project has empty model volumes. Host caches are separate. Only run these **large downloads** if approved and needed. Use authorized weights and record the Whisper snapshot and Ollama model ID. A mutable tag alone cannot identify the exact model.

```sh
portfolio_compose run --rm --no-deps -e HF_HUB_OFFLINE=0 api \
  python -c 'from faster_whisper.utils import download_model; print(download_model("base"))'
portfolio_compose exec -T ollama ollama pull mistral:latest
portfolio_compose exec -T ollama ollama list
```

With a configured catalog, start the full stack and check API liveness.

```sh
portfolio_compose -f compose.yaml -f compose.icd.yaml up -d --wait
curl --fail http://127.0.0.1:18000/api/v1/health
```

Without a catalog use `portfolio_compose up -d --wait`. ICD and original report calls then return HTTP 503. The frontend runs at [127.0.0.1:18501](http://127.0.0.1:18501). Health alone does not verify the database, weights or catalog. Follow the [real-model checklist](testing.md#real-model-acceptance).

Use `portfolio_compose -f compose.yaml -f compose.icd.yaml stop` with the overlay or `portfolio_compose stop` without it. Stop retains volumes, including uploaded audio. Keep all resources private. Restart using the same project and files without reapplying the baseline. New browser sessions do not restore V1 edits.

## Local Python V1

For an alternative host-only run, use a separate approved empty PostgreSQL database. Generate the offline V1 baseline above, verify the host, owner, database and empty schema through a read-only connection, then apply the reviewed SQL with `psql -X -v ON_ERROR_STOP=1 -f "$V1_SQL"` using explicit connection parameters.

Copy `.env.example` to a private `.env`. Set `DATABASE_URL` for that database and select a fresh writable `UPLOAD_DIRECTORY`. Keep debug disabled. Place the authorized catalog at `app/data/icd10.csv`. Start a loopback Ollama server with `mistral:latest` and cache Faster-Whisper `base` for this host. Model clients and Streamlit read process environment variables independently of the API settings file.

Run these commands in separate activated terminals from the project root.

```sh
HF_HUB_OFFLINE=1 OLLAMA_HOST=http://127.0.0.1:11434 \
  python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

```sh
ACS_V1_API_URL=http://127.0.0.1:8000/api/v1 \
  python -m streamlit run frontend/app.py --server.address 127.0.0.1 --server.port 8501 --browser.gatherUsageStats false
```

## Authenticated V2

Leave `ACS_V2_REVIEW_API_URL` unset for V1. V2 opens an existing consultation and requires a separate schema through `0030_review_icd_items`, provisioned revisions, active principals and scoped grants. A trusted external verifier must attach `VerifiedIdentity` at `acs.verified_identity`. HTTPS ingress must authenticate the Streamlit WebSocket and browser PDF requests. The application denies access without a verifier.

The synthetic browser tests provide fixture identities and temporary SQLite. Production identity integration, schema provisioning and initial ingestion are outside this project’s demonstrated setup.
