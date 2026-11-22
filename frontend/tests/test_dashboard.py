import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

FRONTEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FRONTEND))
import api


class DashboardTest(unittest.TestCase):
    def test_initial_actions_and_theme(self):
        with patch.object(api, "upload_audio") as upload:
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            self.assertFalse(app.exception)
            self.assertEqual(app.segmented_control(key="theme").value, "Dark")
            self.assertTrue(app.button(key="transcript").disabled)
            self.assertTrue(app.button(key="soap").disabled)
            self.assertTrue(app.button(key="icd").disabled)
            self.assertTrue(app.button(key="pdf").disabled)
            self.assertFalse(app.get("download_button"))
            self.assertTrue(any("color-scheme:dark;--scribe-page:#101923" in item.proto.body for item in app.get("html")))
            app.segmented_control(key="theme").set_value("Light").run()
            self.assertTrue(any("color-scheme:light;--scribe-page:#f6f5f0" in item.proto.body for item in app.get("html")))
            app.run()
            self.assertEqual(app.segmented_control(key="theme").value, "Light")
            upload.assert_not_called()

    def test_v1_flow_and_consultation_isolation(self):
        transcript = "<script>alert('test')</script>\nFixture text"
        soap = {
            "subjective": "<img src=x onerror=alert(1)>",
            "objective": "Not documented in transcript",
            "assessment": "Fixture assessment",
            "plan": {"details": ["Fixture plan"]},
        }
        responses = {
            "upload_audio": [
                {"id": "audio-1"},
                api.requests.ConnectionError("private server details"),
                {"id": "audio-2"},
            ],
            "generate_transcript": [
                {"audio_id": "other-audio", "id": "t-other", "transcript": "stale fixture"},
                {"audio_id": "audio-1", "id": "t-1", "transcript": transcript},
            ],
            "generate_soap": [
                api.requests.HTTPError("private SOAP details"),
                {"transcript_id": "t-1", "soap_json": soap},
            ],
            "generate_icd": [{"assessment": "Fixture assessment", "normalized_diagnoses": [], "recommendations": []}],
            "download_report": [b"", b"%PDF-1.4\nfixture"],
        }
        with patch.multiple(api, **{
            name: unittest.mock.Mock(side_effect=results) for name, results in responses.items()
        }):
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            for name in responses:
                getattr(api, name).assert_not_called()
            app.segmented_control(key="theme").set_value("Light").run()
            app.file_uploader(key="recording").upload("first.wav", b"fixture", "audio/wav").run()
            api.upload_audio.assert_not_called()
            app.button(key="upload").click().run()
            self.assertFalse(app.exception)
            self.assertEqual(app.get("progress")[0].proto.value, 20)
            self.assertFalse(app.button(key="transcript").disabled)
            self.assertTrue(app.button(key="soap").disabled)

            app.button(key="transcript").click().run()
            self.assertTrue(app.error)
            self.assertNotIn("stale fixture", [node.value for node in app.text])
            app.run()
            self.assertEqual(api.generate_transcript.call_count, 1)
            app.button(key="transcript").click().run()
            self.assertIn(transcript, [node.value for node in app.text])
            self.assertNotIn("transcript", [button.key for button in app.button])
            self.assertFalse(app.button(key="soap").disabled)
            self.assertTrue(app.button(key="icd").disabled)

            app.button(key="soap").click().run()
            self.assertTrue(app.error)
            self.assertNotIn("private SOAP details", app.error[0].value)
            self.assertTrue(app.button(key="icd").disabled)
            app.button(key="soap").click().run()
            for section in ("Subjective", "Objective", "Assessment", "Plan"):
                self.assertIn(f"### {section}", [node.value for node in app.markdown])
            self.assertIn(soap["subjective"], [node.value for node in app.text])
            self.assertIn("Not documented in transcript", [node.value for node in app.text])
            self.assertTrue(any("Fixture plan" in node.value for node in app.text))

            app.button(key="icd").click().run()
            self.assertIn("No supported ICD-10 suggestion", [node.value for node in app.info])
            api.download_report.assert_not_called()
            app.button(key="pdf").click().run()
            self.assertTrue(app.error)
            self.assertFalse(app.get("download_button"))
            app.button(key="pdf").click().run()
            self.assertTrue(app.get("download_button"))
            self.assertEqual(app.get("progress")[0].proto.value, 100)

            app.file_uploader(key="recording").upload("second.wav", b"new fixture", "audio/wav").run()
            app.button(key="upload").click().run()
            self.assertIn("Could not reach", app.error[0].value)
            self.assertIn(transcript, [node.value for node in app.text])
            self.assertTrue(app.get("download_button"))
            app.button(key="upload").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertNotIn(transcript, [node.value for node in app.text])
            self.assertFalse(app.get("download_button"))
            self.assertTrue(app.button(key="soap").disabled)
            self.assertEqual(app.get("progress")[0].proto.value, 20)
            self.assertEqual(app.segmented_control(key="theme").value, "Light")
            self.assertEqual(api.upload_audio.call_count, 3)
            api.generate_icd.assert_called_once_with("audio-1")

    def test_loading_wraps_intentional_action(self):
        from contextlib import contextmanager

        events = []

        @contextmanager
        def spinner(message, **kwargs):
            events.append(message)
            try:
                yield
            finally:
                events.append("finished")

        def upload(file):
            events.append(file.name)
            return {"id": "audio-fixture"}

        with patch("streamlit.spinner", spinner), patch.object(api, "upload_audio", upload):
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            app.file_uploader(key="recording").upload("sample.wav", b"fixture", "audio/wav").run()
            self.assertEqual(events, [])
            app.button(key="upload").click().run()
            self.assertEqual(events, ["Uploading consultation audio…", "sample.wav", "finished"])

    def test_missing_soap_section_and_catalog_match_are_displayed_as_text(self):
        with (
            patch.object(api, "upload_audio", return_value={"id": "a"}),
            patch.object(api, "generate_transcript", return_value={
                "audio_id": "a", "id": "t", "transcript": "Fixture transcript",
            }),
            patch.object(api, "generate_soap", return_value={
                "transcript_id": "t", "soap_json": {"assessment": "Fixture assessment"},
            }),
            patch.object(api, "generate_icd", return_value={
                "recommendations": [
                    {"code": "FIXTURE", "description": "<b>Fixture match</b>", "confidence": 71},
                ],
            }),
        ):
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            app.file_uploader(key="recording").upload("sample.wav", b"fixture", "audio/wav").run()
            for stage in ("upload", "transcript", "soap", "icd"):
                app.button(key=stage).click().run()
            content = [node.value for node in app.text]
            self.assertEqual(content.count("Not documented in transcript"), 3)
            self.assertIn("FIXTURE", content)
            self.assertIn("<b>Fixture match</b>", content)
            self.assertIn("Catalog match score · 71/100", [node.value for node in app.caption])
            self.assertTrue(all("<b>Fixture match</b>" not in item.proto.body for item in app.get("html")))
