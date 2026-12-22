"""Small non-pytest diagnostic; no substitute for executing the pytest suite."""

import socket
import tempfile
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.support import isolated_v1


def main():
    def denied(*args, **kwargs):
        raise AssertionError("Network blocked in bootstrap diagnostic")

    with tempfile.TemporaryDirectory(prefix="acs_test_") as directory:
        with patch.object(socket.socket, "connect", denied), isolated_v1(directory) as runtime:
            with TestClient(runtime.app, raise_server_exceptions=False) as client:
                assert client.get("/").status_code == 200
                assert client.get("/api/v1/health").status_code == 200
                paths = client.get("/openapi.json").json()["paths"]
                assert len([path for path in paths if path.startswith("/api/v1/")]) == 6
                assert client.post("/api/v1/transcript/not-a-uuid").status_code == 422
                assert client.post("/api/v1/audio/upload").status_code == 422
                assert client.post("/api/v1/audio/upload", files={
                    "file": ("unsupported.txt", b"synthetic", "text/plain")
                }).status_code == 500
                runtime.config.settings.MAX_AUDIO_SIZE_MB = 0
                assert client.post("/api/v1/audio/upload", files={
                    "file": ("fixture.wav", b"synthetic", "audio/wav")
                }).status_code == 500
            try:
                runtime.session.engine.connect()
            except AssertionError:
                pass
            else:
                raise AssertionError("Inert database engine allowed a connection")
    print("Bootstrap diagnostic passed: root/health/OpenAPI/validation and characterized upload 500s; model stubs and database/network denial active")


if __name__ == "__main__":
    main()
