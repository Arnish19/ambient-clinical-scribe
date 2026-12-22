import unittest
from pathlib import Path
from unittest.mock import call, patch

from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.errors import AppTestError

from frontend import api

FRONTEND = Path(__file__).resolve().parents[1]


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
            self.assertEqual(app.text_area[0].value, soap["subjective"])
            self.assertEqual(app.text_area[1].value, "Not documented in transcript")
            self.assertIn("Fixture plan", app.text_area[3].value)

            app.button(key="icd").click().run()
            self.assertIn("No supported ICD-10 suggestion", [node.value for node in app.info])
            next(button for button in app.button if button.label == "Confirm ICD Selection").click().run()
            self.assertIn("ICD selection · Reviewed in this session", [node.value for node in app.success])
            api.download_report.assert_not_called()
            app.button(key="pdf").click().run()
            self.assertTrue(app.error)
            self.assertFalse(app.get("download_button"))
            app.button(key="pdf").click().run()
            self.assertTrue(app.get("download_button"))
            self.assertEqual(app.get("progress")[0].proto.value, 100)

            previous_editor_key = app.text_area[0].key
            app.text_area[0].set_value("Session-only text for audio-1").run()
            next(button for button in app.button if button.label == "Mark SOAP as Reviewed").click().run()
            app.file_uploader(key="recording").upload("second.wav", b"new fixture", "audio/wav").run()
            app.button(key="upload").click().run()
            self.assertIn("Could not reach", app.error[0].value)
            self.assertEqual(app.text_area[0].value, "Session-only text for audio-1")
            self.assertIn("Reviewed in this session", [node.value for node in app.success])
            self.assertIn(transcript, [node.value for node in app.text])
            self.assertTrue(app.get("download_button"))
            app.button(key="upload").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertNotIn(transcript, [node.value for node in app.text])
            self.assertFalse(app.text_area)
            self.assertNotIn(previous_editor_key, app.session_state)
            self.assertIsNone(app.session_state.consultation.soap_review)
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
                    {"code": "A00", "description": "<b>Fixture match</b>", "confidence": 71},
                ],
            }),
        ):
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            app.file_uploader(key="recording").upload("sample.wav", b"fixture", "audio/wav").run()
            for stage in ("upload", "transcript", "soap", "icd"):
                app.button(key=stage).click().run()
            content = [node.value for node in app.text]
            self.assertEqual([editor.value for editor in app.text_area], ["", "", "Fixture assessment", ""])
            self.assertEqual([node.value for node in app.caption].count("No AI-generated text for this section."), 3)
            self.assertIn("A00", content)
            self.assertIn("<b>Fixture match</b>", content)
            self.assertIn("Catalog match score · 71/100", [node.value for node in app.caption])
            self.assertTrue(all("<b>Fixture match</b>" not in item.proto.body for item in app.get("html")))

    def test_soap_review_edits_resets_and_requires_explicit_action(self):
        original = {
            "subjective": "Denies fever. Possible exposure.\n<img id='soap-fixture' src=x>",
            "objective": "Not documented in transcript",
            "assessment": "Uncertain finding.",
            "plan": "Review at follow-up.",
        }
        with (
            patch.object(api, "upload_audio", return_value={"id": "a"}) as upload,
            patch.object(api, "generate_transcript", return_value={
                "audio_id": "a", "id": "t", "transcript": "Fixture transcript",
            }) as transcribe,
            patch.object(api, "generate_soap", return_value={
                "transcript_id": "t", "soap_json": original,
            }) as generate,
            patch.object(api, "generate_icd") as icd,
            patch.object(api, "download_report") as pdf,
        ):
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            app.file_uploader(key="recording").upload("sample.wav", b"fixture", "audio/wav").run()
            for stage in ("upload", "transcript", "soap"):
                app.button(key=stage).click().run()

            self.assertEqual([editor.value for editor in app.text_area], list(original.values()))
            self.assertIn("Review pending", [caption.value for caption in app.caption])
            self.assertTrue(all("soap-fixture" not in el.proto.body for el in app.get("html")))

            app.text_area[0].set_value("Reviewer text").run()
            app.text_area[1].set_value("").run()
            self.assertEqual(app.session_state.consultation.soap, original)
            self.assertIn("Modified", [caption.value for caption in app.caption])
            self.assertIn(original["subjective"], [node.value for node in app.text])
            app.segmented_control(key="theme").set_value("Light").run()
            self.assertEqual(app.text_area[0].value, "Reviewer text")
            self.assertEqual(app.text_area[1].value, "")
            self.assertNotIn("Reviewed in this session", [node.value for node in app.success])

            next(button for button in app.button if button.label == "Mark SOAP as Reviewed").click().run()
            self.assertIn("Reviewed in this session", [node.value for node in app.success])
            app.run()
            self.assertIn("Reviewed in this session", [node.value for node in app.success])
            app.text_area[2].set_value("Edited assessment").run()
            self.assertIn("Review pending", [caption.value for caption in app.caption])

            next(button for button in app.button if button.label == "Reset Subjective").click().run()
            self.assertEqual(app.text_area[0].value, original["subjective"])
            self.assertEqual(app.text_area[2].value, "Edited assessment")
            next(button for button in app.button if button.label == "Reset All").click().run()
            self.assertEqual([editor.value for editor in app.text_area], list(original.values()))
            self.assertFalse(app.exception)
            upload.assert_called_once()
            transcribe.assert_called_once_with("a")
            generate.assert_called_once_with("a")
            icd.assert_not_called()
            pdf.assert_not_called()

    def test_accepted_replacement_invalidates_review_and_rotates_editor_keys(self):
        from frontend.app import generate_soap

        with (
            patch.object(api, "upload_audio", return_value={"id": "a"}),
            patch.object(api, "generate_transcript", return_value={
                "audio_id": "a", "id": "t", "transcript": "Fixture transcript",
            }),
            patch.object(api, "generate_soap", side_effect=[
                {"transcript_id": "t", "soap_json": {"assessment": "First generation"}},
                {"transcript_id": "t", "soap_json": {"assessment": "Replacement generation"}},
            ]) as generate,
            patch.object(api, "generate_icd", return_value={"recommendations": []}) as icd,
            patch.object(api, "download_report", return_value=b"%PDF-1.4\nfixture") as pdf,
        ):
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            app.file_uploader(key="recording").upload("sample.wav", b"fixture", "audio/wav").run()
            for stage in ("upload", "transcript", "soap", "icd", "pdf"):
                app.button(key=stage).click().run()
            previous_key = app.text_area[2].key
            app.text_area[2].set_value("Reviewer assessment").run()
            next(button for button in app.button if button.label == "Mark SOAP as Reviewed").click().run()
            self.assertTrue(app.get("download_button"))

            # Exercise the accepted-generation path without exposing an unsupported V1 regenerate button.
            generate_soap(app.session_state.consultation)
            app.run()

            self.assertFalse(app.exception)
            self.assertEqual(app.text_area[2].value, "Replacement generation")
            self.assertNotEqual(app.text_area[2].key, previous_key)
            self.assertNotIn(previous_key, app.session_state)
            self.assertIn("Review pending", [caption.value for caption in app.caption])
            self.assertFalse(app.get("download_button"))
            self.assertEqual(generate.call_count, 2)
            icd.assert_called_once_with("a")
            pdf.assert_called_once_with("a")

    def test_icd_selection_and_confirmation_follow_the_current_soap(self):
        with (
            patch.object(api, "upload_audio", return_value={"id": "a"}) as upload,
            patch.object(api, "generate_transcript", return_value={
                "audio_id": "a", "id": "t", "transcript": "Fixture transcript",
            }) as transcript,
            patch.object(api, "generate_soap", return_value={
                "transcript_id": "t", "soap_json": {"assessment": "Possible finding"},
            }) as soap,
            patch.object(api, "generate_icd", return_value={
                "recommendations": [
                    {"code": "A01", "description": "<img id='fixture'> Catalog text", "confidence": 74},
                    {"code": "B02", "description": "Second catalog result"},
                    {"code": "A01", "description": "Duplicate entry", "confidence": 99},
                    {"description": "Missing code"},
                    {"code": "<img>", "description": "Malformed code"},
                    {"code": "X00", "description": []},
                    False,
                ],
            }) as icd,
            patch.object(api, "download_report") as pdf,
        ):
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            app.file_uploader(key="recording").upload("sample.wav", b"fixture", "audio/wav").run()
            for stage in ("upload", "transcript", "soap", "icd"):
                app.button(key=stage).click().run()

            self.assertFalse(app.exception)
            self.assertEqual([box.value for box in app.checkbox], [False, False])
            self.assertIn("<img id='fixture'> Catalog text", [node.value for node in app.text])
            self.assertNotIn("Duplicate entry", [node.value for node in app.text])
            self.assertEqual(
                [node.value for node in app.caption if "Catalog match score" in node.value],
                ["Catalog match score · 74/100"],
            )

            app.checkbox[0].check().run()
            self.assertEqual([box.value for box in app.checkbox], [True, False])
            app.checkbox[1].check().run()
            self.assertIn("A01, B02", [node.value for node in app.text])
            next(button for button in app.button if button.label == "Confirm ICD Selection").click().run()
            self.assertIn("ICD selection · Reviewed in this session", [node.value for node in app.success])
            app.segmented_control(key="theme").set_value("Light").run()
            self.assertEqual([box.value for box in app.checkbox], [True, True])
            self.assertIn("ICD selection · Reviewed in this session", [node.value for node in app.success])

            app.text_area[2].set_value("Finding still uncertain").run()
            self.assertEqual([box.value for box in app.checkbox], [True, True])
            self.assertNotIn("ICD selection · Reviewed in this session", [node.value for node in app.success])
            self.assertTrue(next(b for b in app.button if b.label == "Confirm ICD Selection").disabled)
            icd.assert_called_once_with("a")
            icd.return_value["assessment"] = "Finding still uncertain"
            app.button(key="icd_refresh").click().run()
            self.assertEqual([box.value for box in app.checkbox], [False, False])
            app.checkbox[0].check().run()
            app.checkbox[1].check().run()
            next(button for button in app.button if button.label == "Confirm ICD Selection").click().run()
            self.assertIn("ICD selection · Reviewed in this session", [node.value for node in app.success])
            app.checkbox[1].uncheck().run()
            self.assertNotIn("ICD selection · Reviewed in this session", [node.value for node in app.success])
            next(button for button in app.button if button.label == "Clear Selection").click().run()
            self.assertEqual([box.value for box in app.checkbox], [False, False])
            next(button for button in app.button if button.label == "Confirm ICD Selection").click().run()
            self.assertIn("No codes selected.", [node.value for node in app.caption])
            self.assertIn("ICD selection · Reviewed in this session", [node.value for node in app.success])
            next(button for button in app.button if button.label == "Select All Suggestions").click().run()
            self.assertEqual([box.value for box in app.checkbox], [True, True])
            self.assertNotIn("ICD selection · Reviewed in this session", [node.value for node in app.success])

            upload.assert_called_once()
            transcript.assert_called_once_with("a")
            soap.assert_called_once_with("a")
            self.assertEqual(icd.call_args_list, [
                call("a"), call("a", assessment="Finding still uncertain"),
            ])
            pdf.assert_not_called()

    def test_icd_refresh_and_upload_isolate_selections(self):
        first = {"code": "A00", "description": "First fixture"}
        second = {"code": "B00", "description": "Replacement fixture"}
        with (
            patch.object(api, "upload_audio", side_effect=[
                {"id": "a"}, api.requests.ConnectionError(), {"id": "b"},
            ]) as upload,
            patch.object(api, "generate_transcript", return_value={
                "audio_id": "a", "id": "t", "transcript": "Fixture transcript",
            }),
            patch.object(api, "generate_soap", return_value={
                "transcript_id": "t", "soap_json": {"assessment": "Possible finding"},
            }),
            patch.object(api, "generate_icd", side_effect=[
                {"recommendations": [first]}, api.requests.HTTPError(), {"recommendations": [second]},
            ]) as icd,
            patch.object(api, "download_report") as pdf,
        ):
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            app.file_uploader(key="recording").upload("first.wav", b"fixture", "audio/wav").run()
            for stage in ("upload", "transcript", "soap", "icd"):
                app.button(key=stage).click().run()
            first_key = app.checkbox[0].key
            app.checkbox[0].check().run()
            next(button for button in app.button if button.label == "Confirm ICD Selection").click().run()

            app.button(key="icd_refresh").click().run()
            self.assertTrue(app.checkbox[0].value)
            self.assertIn("ICD selection · Reviewed in this session", [node.value for node in app.success])
            self.assertTrue(app.error)
            app.button(key="icd_refresh").click().run()
            self.assertFalse(app.checkbox[0].value)
            self.assertNotIn(first_key, app.session_state)
            self.assertEqual(app.checkbox[0].label, "Select B00")
            self.assertNotIn("ICD selection · Reviewed in this session", [node.value for node in app.success])

            app.checkbox[0].check().run()
            next(button for button in app.button if button.label == "Confirm ICD Selection").click().run()
            app.file_uploader(key="recording").upload("second.wav", b"fixture", "audio/wav").run()
            app.button(key="upload").click().run()
            self.assertTrue(app.checkbox[0].value)
            self.assertIn("ICD selection · Reviewed in this session", [node.value for node in app.success])
            app.button(key="upload").click().run()
            self.assertFalse(app.checkbox)
            self.assertIsNone(app.session_state.consultation.icd_review)
            self.assertFalse(app.exception)
            self.assertEqual(upload.call_count, 3)
            self.assertEqual(icd.call_count, 3)
            pdf.assert_not_called()

    def test_repeated_upload_click_does_not_create_another_consultation(self):
        with patch.object(api, "upload_audio", return_value={"id": "a"}) as upload:
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            app.file_uploader(key="recording").upload("sample.wav", b"fixture", "audio/wav").run()
            app.button(key="upload").click().run()
            self.assertTrue(app.button(key="upload").disabled)
            with self.assertRaisesRegex(AppTestError, "disabled button"):
                app.button(key="upload").click()
            app.run()
            upload.assert_called_once()

    def test_timeout_empty_transcript_and_invalid_soap_allow_explicit_retry(self):
        with (
            patch.object(api, "upload_audio", return_value={"id": "a"}),
            patch.object(api, "generate_transcript", side_effect=[
                api.requests.Timeout("private fixture"), {"audio_id": "a", "id": "t", "transcript": "  "},
                {"audio_id": "a", "id": "t", "transcript": "Synthetic transcript."},
            ]) as transcript,
            patch.object(api, "generate_soap", side_effect=[
                {"transcript_id": "t", "soap_json": ["unexpected"]},
                {"transcript_id": "t", "soap_json": {"assessment": "Possible finding."}},
            ]) as soap,
            patch.object(api, "generate_icd", side_effect=[
                {"recommendations": {}}, {"recommendations": []},
            ]) as icd,
        ):
            app = AppTest.from_file(str(FRONTEND / "app.py")).run()
            app.file_uploader(key="recording").upload("sample.wav", b"fixture", "audio/wav").run()
            app.button(key="upload").click().run()
            app.button(key="transcript").click().run()
            self.assertIn("too long", app.error[0].value)
            self.assertNotIn("private fixture", app.error[0].value)
            app.run()
            transcript.assert_called_once()
            app.button(key="transcript").click().run()
            self.assertIn("unexpected result", app.error[0].value)
            self.assertTrue(app.button(key="soap").disabled)

            app.button(key="transcript").click().run()
            app.button(key="soap").click().run()
            self.assertIn("unexpected result", app.error[0].value)
            self.assertFalse(app.text_area)
            self.assertTrue(app.button(key="icd").disabled)
            app.button(key="soap").click().run()
            app.button(key="icd").click().run()
            self.assertIn("unexpected result", app.error[0].value)
            self.assertFalse(app.checkbox)
            app.button(key="icd").click().run()
            self.assertIn("No supported ICD-10 suggestion", [info.value for info in app.info])
            self.assertFalse(app.exception)
            self.assertEqual(transcript.call_count, 3)
            self.assertEqual(soap.call_count, 2)
            self.assertEqual(icd.call_count, 2)
