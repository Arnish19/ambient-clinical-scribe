"""Explicit guarded operations on the single designated disposable database."""
import argparse
import os

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from migrations.preflight import BASELINE, SHARED, TRANSCRIPT, PROCESSING, EXECUTION, REVIEW, ROOT, inspect_schema, verify_revision
from migrations.safety import (MigrationSafetyError, _WORKFLOW_PERMIT, engine_for,
                               target_url, verify_connection)
from migrations.diagnostics import diagnostic_mode, MODE


def configuration(connection, environment):
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes.update(connection=connection, migration_environment=environment,
                             migration_permit=_WORKFLOW_PERMIT)
    if diagnostic_mode(environment):
        config.attributes['migration_diagnostic_mode'] = MODE
    return config


def run_migration(connection, environment, operation, *, target=None):
    """The caller owns the transaction; this function never commits or cleans up."""
    destination = target if target is not None else (BASELINE if operation == "upgrade" else "base")
    if (operation, destination) not in {("upgrade", BASELINE), ("upgrade", SHARED),
                                        ("upgrade", TRANSCRIPT), ("downgrade", SHARED),
                                        ("upgrade", PROCESSING), ("downgrade", TRANSCRIPT),
                                        ("upgrade", EXECUTION), ("downgrade", PROCESSING),
                                        ("upgrade", REVIEW), ("downgrade", EXECUTION),
                                        ("downgrade", "base"), ("downgrade", BASELINE)}:
        raise MigrationSafetyError("Unsupported exact migration target.")
    target_url(environment)
    verify_connection(connection)
    verify_revision()
    connection.execute(text("SELECT pg_advisory_xact_lock(21402, 20)"))
    config = configuration(connection, environment)
    config.attributes.update(migration_diagnostic_operation=operation,
                             migration_diagnostic_target=destination)
    if operation == "upgrade":
        command.upgrade(config, destination)
    elif operation == "downgrade":
        command.downgrade(config, destination)
    else:
        raise MigrationSafetyError("Unsupported migration operation.")


def adopt_on_connection(connection, environment, *, target, confirmation,
                        revision=BASELINE, allow_legacy_audio=False):
    """Compatibility check and exact stamp share one locked transaction."""
    url = target_url(environment)
    if (target != url.database or confirmation != f"ADOPT {url.database} {BASELINE}"
            or revision != BASELINE):
        raise MigrationSafetyError("Exact adoption target, baseline and confirmation required.")
    verify_revision()
    verify_connection(connection)
    # Cooperative harness/adoption serialization; table locks also block writers.
    connection.execute(text("SELECT pg_advisory_xact_lock(21402, 20)"))
    connection.execute(text("LOCK TABLE public.audio_files, public.transcripts, public.soap_notes IN ACCESS EXCLUSIVE MODE"))
    result = inspect_schema(connection, allow_legacy_audio=allow_legacy_audio)
    config = configuration(connection, environment)
    config.attributes["adoption_permit"] = _WORKFLOW_PERMIT
    command.stamp(config, BASELINE)
    return {**result, "stamped": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", required=True)
    parser.add_argument("--confirm", required=True)
    parser.add_argument("--revision", required=True, choices=[BASELINE])
    parser.add_argument("--allow-legacy-audio", action="store_true")
    arguments = parser.parse_args()
    engine = None
    try:
        url = target_url(os.environ)
        # Confirm before engine construction, not only immediately before stamp.
        if (arguments.target != url.database
                or arguments.confirm != f"ADOPT {url.database} {BASELINE}"):
            raise MigrationSafetyError("Exact adoption confirmation required.")
        verify_revision()
        engine = engine_for(url)
        with engine.begin() as connection:
            adopt_on_connection(connection, os.environ, target=arguments.target,
                                confirmation=arguments.confirm, revision=arguments.revision,
                                allow_legacy_audio=arguments.allow_legacy_audio)
    except Exception:
        print("Adoption refused or failed; target details suppressed.")
        return 1
    finally:
        if engine is not None:
            engine.dispose()
    print(f"Adopted exact baseline {BASELINE}; existing V1 data retained.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
