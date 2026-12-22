"""Run the synthetic browser checks against loopback-only services."""

import argparse
from contextlib import contextmanager
from pathlib import Path
import os
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import UUID
import wave

import requests
import uvicorn
from fastapi import FastAPI, Response

from app.utils.pdf_generator import PDFGenerator
from tests.support_review import ORIGINAL, synthetic_review
from tests.support_review_auth import SyntheticReviewCredentials

ROOT = Path(__file__).resolve().parents[2]
TRANSCRIPT = "Synthetic transcript for Task 004."


def install_v1_fixture(app, audio):
    original_pdf = PDFGenerator.generate(
        {"transcript": TRANSCRIPT, "soap": ORIGINAL, "icd": []}
    )
    app.post("/api/v1/audio/upload")(lambda: {"id": audio})
    app.post(f"/api/v1/transcript/{audio}")(
        lambda: {
            "id": "synthetic-transcript",
            "audio_id": audio,
            "transcript": TRANSCRIPT,
        }
    )
    app.post(f"/api/v1/soap/{audio}")(
        lambda: {"transcript_id": "synthetic-transcript", "soap_json": ORIGINAL}
    )

    @app.post(f"/api/v1/icd/{audio}")
    def scripted_icd(review: dict | None = None):
        # The fixture has one scripted match. Never reuse it for edited text.
        if review is not None:
            return {"assessment": review["assessment"], "recommendations": []}
        return {
            "assessment": ORIGINAL["assessment"],
            "recommendations": [
                {"code": "R51", "description": "Headache", "confidence": 100}
            ],
        }

    app.get(f"/api/v1/report/{audio}")(
        lambda: Response(original_pdf, media_type="application/pdf")
    )


@contextmanager
def api_server(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, access_log=False, log_level="warning")
        )
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            wait_for(f"http://127.0.0.1:{port}/openapi.json", thread.is_alive)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def wait_for(url, running):
    with requests.Session() as http:
        http.trust_env = False
        deadline = monotonic() + 15
        while running() and monotonic() < deadline:
            try:
                if http.get(url, timeout=0.4).ok:
                    return
            except requests.RequestException:
                pass
            sleep(0.1)
    raise RuntimeError(f"Synthetic service did not start at {url}")


@contextmanager
def streamlit_server(script, directory, environment):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    with subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-m",
            "streamlit",
            "run",
            str(script),
            "--server.address",
            "127.0.0.1",
            "--server.port",
            str(port),
            "--server.headless",
            "true",
            "--server.fileWatcherType",
            "none",
            "--browser.gatherUsageStats",
            "false",
        ],
        cwd=directory,
        env=environment,
    ) as process:
        try:
            url = f"http://127.0.0.1:{port}"
            wait_for(f"{url}/_stcore/health", lambda: process.poll() is None)
            yield url
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()


def v1_dashboard_script(directory, api):
    script = directory / "v1_fixture.py"
    script.write_text(
        "from frontend import api\nfrom frontend.app import main\n"
        f"api.API_URL = {api + '/api/v1'!r}\nmain()\n",
        encoding="utf-8",
    )
    return script


def serve_v1(directory, env):
    app = FastAPI(title="Ambient Clinical Scribe synthetic fixture")
    install_v1_fixture(app, str(UUID(int=1)))
    audio = directory / "synthetic-silence.wav"
    with wave.open(str(audio), "wb") as recording:
        recording.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        recording.writeframes(b"\x00\x00" * 16000)
    with (
        api_server(app) as api,
        streamlit_server(
            v1_dashboard_script(directory, api), directory, env
        ) as dashboard,
    ):
        print(f"Synthetic V1 demo (fixture responses) at {dashboard}", flush=True)
        print(f"Upload this generated silent WAV: {audio}", flush=True)
        print("Press Ctrl+C to stop.", flush=True)
        while True:
            sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--serve-v1",
        action="store_true",
        help="Serve the manual V1 fixture on loopback",
    )
    modes.add_argument(
        "--security",
        action="store_true",
        help="Use expiring synthetic staging credentials",
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--playwright", type=Path, help="Installed playwright-core directory"
    )
    parser.add_argument("--chromium", type=Path)
    options = parser.parse_args()
    if not options.serve_v1 and not (
        options.output and options.playwright and options.chromium
    ):
        parser.error("browser runs require --output, --playwright, and --chromium")

    with TemporaryDirectory(prefix="acs-task004-") as temporary:
        directory = Path(temporary)
        env = {
            "PATH": os.environ["PATH"],
            "LANG": "C.UTF-8",
            "HOME": temporary,
            "PYTHONPATH": str(ROOT),
            "TMPDIR": temporary,
            "NO_PROXY": "127.0.0.1,localhost",
        }
        if options.serve_v1:
            try:
                serve_v1(directory, env)
            except KeyboardInterrupt:
                pass
            return

        output = options.output.resolve()
        output.mkdir(parents=True, exist_ok=True)
        if options.security:
            run_security(directory, env, options)
            return
        with synthetic_review(directory) as fixture:
            install_v1_fixture(fixture.app, str(fixture.audio))
            with api_server(fixture.app) as api:
                demo = v1_dashboard_script(directory, api)
                with (
                    socket.socket() as unavailable_socket,
                    streamlit_server(
                        ROOT / "frontend/app.py",
                        directory,
                        env | {"ACS_V2_REVIEW_API_URL": api + "/api/v2"},
                    ) as v2,
                    streamlit_server(demo, directory, env) as v1,
                ):
                    # Bind without listening so requests fail without reaching another service.
                    unavailable_socket.bind(("127.0.0.1", 0))
                    port = unavailable_socket.getsockname()[1]
                    with streamlit_server(
                        ROOT / "frontend/app.py",
                        directory,
                        env
                        | {"ACS_V2_REVIEW_API_URL": f"http://127.0.0.1:{port}/api/v2"},
                    ) as unavailable:
                        subprocess.run(
                            [
                                "node",
                                str(Path(__file__).with_name("review.cjs")),
                                str(options.playwright.resolve()),
                                str(options.chromium.resolve()),
                                str(output),
                                v2,
                                v1,
                                unavailable,
                                api,
                                str(fixture.cid),
                            ],
                            env=env,
                            cwd=directory,
                            check=True,
                        )


def run_security(directory, env, options):
    clock = SimpleNamespace(now=100)
    credentials = SyntheticReviewCredentials(lambda: clock.now)
    expired_soon = credentials.issue("reviewer", lifetime=10)
    reviewer = credentials.issue("reviewer")
    outsider = credentials.issue("other")
    with synthetic_review(
        directory, authenticate=credentials.authenticate, evidence=True
    ) as fixture:

        @fixture.app.post("/__test__/expire-short-credential", status_code=204)
        def expire():
            clock.now = 110
            return Response(status_code=204)

        with (
            api_server(fixture.app) as api,
            streamlit_server(
                ROOT / "frontend/app.py",
                directory,
                env | {"ACS_V2_REVIEW_API_URL": api + "/api/v2"},
            ) as frontend,
        ):
            subprocess.run(
                [
                    "node",
                    str(Path(__file__).with_name("review_security.cjs")),
                    str(options.playwright.resolve()),
                    str(options.chromium.resolve()),
                    api,
                    frontend,
                    str(fixture.cid),
                    str(fixture.other),
                ],
                env=env
                | {
                    "ACS_TEST_SHORT": expired_soon,
                    "ACS_TEST_REVIEWER": reviewer,
                    "ACS_TEST_OUTSIDER": outsider,
                },
                cwd=directory,
                check=True,
            )


if __name__ == "__main__":
    main()
