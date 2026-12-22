from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer


TITLE = "Ambient Clinical Scribe Report"
SUBJECT = "Original AI-generated draft"


class PDFGenerator:
    """
    Generates a clinical report PDF.
    """

    @staticmethod
    def generate(report: dict) -> bytes:

        buffer = BytesIO()

        document = SimpleDocTemplate(buffer, title=TITLE, subject=SUBJECT)

        styles = getSampleStyleSheet()

        elements = []

        elements.append(
            Paragraph(
                f"<b>{TITLE}</b>",
                styles["Title"],
            )
        )

        elements.append(Paragraph(SUBJECT, styles["BodyText"]))
        if audio_id := report.get("audio_id"):
            elements.append(Paragraph(f"Audio identifier: {escape(audio_id)}", styles["BodyText"]))

        elements.append(Spacer(1, 20))

        elements.append(
            Paragraph("<b>Transcript</b>", styles["Heading2"])
        )

        elements.append(
            Paragraph(escape(report["transcript"]), styles["BodyText"])
        )

        elements.append(Spacer(1, 20))

        soap = report["soap"]

        elements.append(
            Paragraph("<b>SOAP Note</b>", styles["Heading2"])
        )

        for section in [
            "subjective",
            "objective",
            "assessment",
            "plan",
        ]:

            elements.append(
                Paragraph(
                    f"<b>{section.title()}</b>",
                    styles["Heading3"],
                )
            )

            elements.append(
                Paragraph(
                    escape(soap.get(section, "")),
                    styles["BodyText"],
                )
            )

            elements.append(Spacer(1, 10))

        elements.append(
            Paragraph(
                "<b>Unverified ICD-10 suggestions</b>",
                styles["Heading2"],
            )
        )

        if not report["icd"]:
            elements.append(
                Paragraph("No supported ICD-10 suggestion", styles["BodyText"])
            )

        for recommendation in report["icd"]:

            elements.append(
                Paragraph(
                    escape(f"{recommendation['code']} - {recommendation['description']}"),
                    styles["BodyText"],
                )
            )

        document.build(elements)

        pdf = buffer.getvalue()

        buffer.close()

        return pdf
