from datetime import datetime, timezone
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import call, patch

from frontend.reviewed_pdf import PdfBuildError, ReviewedReport, build_reviewed_pdf

CREATED = datetime(2026, 11, 23, 9, 30, tzinfo=timezone.utc)
PDFTOTEXT = shutil.which("pdftotext")


def extract(pdf):
    return subprocess.run(
        [PDFTOTEXT, "-layout", "-", "-"], input=pdf, capture_output=True, check=True, timeout=10,
    ).stdout.decode("utf-8")


class ReviewedPdfTest(unittest.TestCase):
    @unittest.skipUnless(PDFTOTEXT, "pdftotext is unavailable")
    def test_exact_reviewed_content_and_determinism(self):
        soap = (
            ("Subjective", "Denies fever. Possible exposure (dose ≤ 5 µg)."),
            ("Objective", 'Literal <marker> & \\ path; β and ₂.'),
            ("Assessment", "Rule out finding. No confirmed diagnosis."),
            ("Plan", "First line.\nSecond line."),
        )
        report = ReviewedReport("audio-one", soap, (("A01", "Selected <literal> & exact description"),))
        pdf = build_reviewed_pdf(report, CREATED)
        self.assertEqual(build_reviewed_pdf(report, CREATED), pdf)
        text = extract(pdf)
        for heading, value in soap:
            self.assertIn(heading, text)
            self.assertIn(value, text)
        self.assertIn("A01 — Selected <literal> & exact description", text)
        self.assertIn("2026-11-23 09:30:00 UTC", text)
        self.assertIn("audio-one", text)
        self.assertNotIn("audio-two", text)
        self.assertIn("Not an authenticated clinical signature or finalized medical record.", " ".join(text.split()))

    @unittest.skipUnless(PDFTOTEXT, "pdftotext is unavailable")
    def test_long_notes_empty_codes_and_second_audio(self):
        lines = [f"Line {n:03} with uncertain finding." for n in range(160)]
        token = "ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 20
        soap = (("Subjective", "\n".join(lines) + "\n" + token),
                ("Objective", ""), ("Assessment", ""), ("Plan", "End of second report."))
        pdf = build_reviewed_pdf(ReviewedReport("audio-two", soap, ()), CREATED)
        text = extract(pdf)
        self.assertGreaterEqual(len([page for page in text.split("\f") if page.strip()]), 3)
        for line in lines:
            self.assertEqual(text.count(line), 1)
        self.assertIn(token, "".join(text.split()))
        self.assertIn("No ICD-10 codes selected during review.", text)
        self.assertIn("audio-two", text)
        self.assertNotIn("audio-one", text)

    def test_missing_dependency_and_unsupported_text_fail_clearly(self):
        report = ReviewedReport("audio-a", (("Subjective", "Synthetic"),), ())
        with patch.dict(sys.modules, {"reportlab.pdfgen.canvas": None}):
            with self.assertRaisesRegex(PdfBuildError, "PDF engine is unavailable"):
                build_reviewed_pdf(report, CREATED)
        missing_glyph = ReviewedReport("audio-a", (("Subjective", "\U0010FFFF"),), ())
        with self.assertRaisesRegex(PdfBuildError, "available fonts"):
            build_reviewed_pdf(missing_glyph, CREATED)


class ReviewedExportTest(unittest.TestCase):
    def test_gating_current_snapshot_and_consultation_isolation(self):
        from streamlit.testing.v1 import AppTest
        import streamlit as st
        from frontend import api

        frontend = Path(__file__).resolve().parents[1]
        soap_response = {"transcript_id": "t", "soap_json": {
            "subjective": "Original subjective.",
            "objective": "Not documented in transcript",
            "assessment": "Possible finding.",
            "plan": "Original plan.",
        }}

        def button(app, label):
            return next(button for button in app.button if button.label == label)

        with (
            patch.object(api, "upload_audio", side_effect=[{"id": "audio-one"}, {"id": "audio-two"}]),
            patch.object(api, "generate_transcript", return_value={
                "audio_id": "audio-one", "id": "t", "transcript": "Synthetic transcript.",
            }),
            patch.object(api, "generate_soap", return_value=soap_response),
            patch.object(api, "generate_icd", return_value={"recommendations": [
                {"code": "A01", "description": "Selected description & <literal>"},
                {"code": "B02", "description": "Deselected description"},
            ]}) as icd,
            patch.object(api, "download_report") as original_export,
            patch.object(st, "download_button", wraps=st.download_button) as download_button,
        ):
            app = AppTest.from_file(str(frontend / "app.py")).run()
            self.assertTrue(app.button(key="reviewed_pdf_prepare").disabled)
            app.file_uploader(key="recording").upload("sample.wav", b"fixture", "audio/wav").run()
            for step in ("upload", "transcript", "soap", "icd"):
                app.button(key=step).click().run()
            self.assertTrue(app.button(key="reviewed_pdf_prepare").disabled)

            edits = (
                "Denies symptoms. Possible exposure.",
                "No observed findings documented.",
                "Finding remains possible.",
                "Updated session-only plan.",
            )
            for editor, value in zip(app.text_area, edits):
                editor.set_value(value)
            app.run()
            button(app, "Reset Objective").click().run()
            self.assertEqual(app.text_area[1].value, "Not documented in transcript")
            app.text_area[1].set_value(edits[1]).run()
            self.assertEqual(tuple(editor.value for editor in app.text_area), edits)
            icd.assert_called_once_with("audio-one")
            icd.return_value["assessment"] = edits[2]
            app.button(key="icd_refresh").click().run()
            app.checkbox[0].check().run()
            app.checkbox[1].check().run()
            app.checkbox[1].uncheck().run()
            button(app, "Confirm ICD Selection").click().run()
            self.assertTrue(app.button(key="reviewed_pdf_prepare").disabled)
            button(app, "Mark SOAP as Reviewed").click().run()
            self.assertFalse(app.button(key="reviewed_pdf_prepare").disabled)
            self.assertFalse(app.get("download_button"))

            with patch.dict(sys.modules, {"reportlab.pdfgen.canvas": None}):
                app.button(key="reviewed_pdf_prepare").click().run()
            self.assertIn("The local PDF engine is unavailable.", [node.value for node in app.error])
            self.assertFalse(app.get("download_button"))

            app.button(key="reviewed_pdf_prepare").click().run()
            self.assertFalse(app.exception)
            args, kwargs = download_button.call_args
            self.assertEqual(args[0], "Download Session-Reviewed PDF")
            self.assertEqual(kwargs["mime"], "application/pdf")
            self.assertEqual(kwargs["file_name"], "session-reviewed-audio-one.pdf")
            pdf = app.session_state.consultation.reviewed_export.pdf
            self.assertEqual(args[1], pdf)
            if PDFTOTEXT:
                text = extract(pdf)
                for expected in (*edits, "A01 — Selected description & <literal>"):
                    self.assertIn(expected, text)
                for excluded in ("B02", "Deselected description", "Original subjective.", "Original plan."):
                    self.assertNotIn(excluded, text)

            app.segmented_control(key="theme").set_value("Light").run()
            self.assertEqual(app.session_state.consultation.reviewed_export.pdf, pdf)
            app.text_area[2].set_value("Rule out finding.").run()
            self.assertTrue(app.button(key="reviewed_pdf_prepare").disabled)
            self.assertIsNone(app.session_state.consultation.reviewed_export)
            self.assertFalse(app.get("download_button"))
            button(app, "Mark SOAP as Reviewed").click().run()
            self.assertTrue(app.button(key="reviewed_pdf_prepare").disabled)
            self.assertTrue(button(app, "Confirm ICD Selection").disabled)
            icd.return_value["assessment"] = "Rule out finding."
            app.button(key="icd_refresh").click().run()
            self.assertFalse(app.checkbox[0].value)
            app.checkbox[0].check().run()
            button(app, "Confirm ICD Selection").click().run()
            app.button(key="reviewed_pdf_prepare").click().run()
            if PDFTOTEXT:
                reexport = extract(app.session_state.consultation.reviewed_export.pdf)
                self.assertIn("Rule out finding.", reexport)
                self.assertNotIn(edits[2], reexport)
            app.checkbox[0].uncheck().run()
            self.assertIsNone(app.session_state.consultation.reviewed_export)
            self.assertTrue(app.button(key="reviewed_pdf_prepare").disabled)

            button(app, "Confirm ICD Selection").click().run()
            app.button(key="reviewed_pdf_prepare").click().run()
            if PDFTOTEXT:
                empty = extract(app.session_state.consultation.reviewed_export.pdf)
                self.assertIn("No ICD-10 codes selected during review.", empty)
                self.assertNotIn("A01", empty)

            app.file_uploader(key="recording").upload("new.wav", b"fixture", "audio/wav").run()
            app.button(key="upload").click().run()
            self.assertIsNone(app.session_state.consultation.reviewed_export)
            self.assertTrue(app.button(key="reviewed_pdf_prepare").disabled)
            self.assertFalse(app.get("download_button"))
            self.assertEqual(icd.call_args_list, [
                call("audio-one"), call("audio-one", assessment=edits[2]),
                call("audio-one", assessment="Rule out finding."),
            ])
            original_export.assert_not_called()
