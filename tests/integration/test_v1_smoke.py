import json
import subprocess
import sys

import pytest

from tests.support import ROOT

pytestmark = [pytest.mark.database, pytest.mark.real_models]


def test_real_v1_workflow():
    # Initialization is deliberately a separate explicit CLI action. This test
    # only resumes a provisioned private schema and approved upload directory.
    try:
        result = subprocess.run(
            [sys.executable, "-m", "tests.integration.v1_smoke", "--run-real-models"],
            cwd=ROOT, capture_output=True, text=True, timeout=1200,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("Real V1 smoke deadline exceeded; inspect safe resume state.", pytrace=False)
    try:
        summary = json.loads(result.stdout)
    except (ValueError, TypeError):
        pytest.fail("Smoke worker returned no safe summary.", pytrace=False)
    if result.returncode != 0 or summary.get("status") != "passed":
        stage = summary.get("stage")
        allowed = {"preflight", "database_preflight", "initialize_test_schema",
                   "cached_model_initialization", "health", "upload_or_resume",
                   "transcription", "soap", "icd", "pdf"}
        pytest.fail("Real V1 smoke failed at " + (stage if stage in allowed else "worker startup"), pytrace=False)
    assert summary["stages"] == ["health", "upload_or_resume", "transcription", "soap", "icd", "pdf"]
