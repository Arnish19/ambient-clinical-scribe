from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import sys

import requests
import streamlit as st

# Streamlit runs this file as a script, including when launched through its console entry point.
if not __package__:
    project_root = str(Path(__file__).resolve().parents[1])
    # Streamlit can put frontend/ before a root already present on PYTHONPATH.
    if project_root in sys.path:
        sys.path.remove(project_root)
    sys.path.insert(0, project_root)

from frontend import api
from frontend.icd_review import ICDReview, render_icd_review
from frontend.persistent_review import render_persistent_review
from frontend.reviewed_pdf import PdfBuildError, ReviewedReport, build_reviewed_pdf, reviewed_filename
from frontend.soap_review import SOAP_SECTIONS, SOAPReview, render_review
from frontend.theme import theme_css

STAGES = (
    ("upload", "Upload"),
    ("transcript", "Transcribe"),
    ("soap", "SOAP"),
    ("icd", "ICD Review"),
    ("pdf", "Export"),
)
AUDIO_FORMATS = {"mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4", "flac": "audio/flac"}


@dataclass(frozen=True)
class ReviewedExport:
    key: tuple[str, int, str, ReviewedReport]
    pdf: bytes | None = None
    error: str | None = None


@dataclass
class Consultation:
    audio_id: str | None = None
    filename: str | None = None
    uploaded_file_id: str | None = None
    transcript_id: str | None = None
    transcript: str | None = None
    soap: dict | None = None
    soap_review: SOAPReview | None = None
    icd: list | None = None
    icd_review: ICDReview | None = None
    pdf: bytes | None = None
    reviewed_export: ReviewedExport | None = None
    errors: dict = field(default_factory=dict)

    def clear_soap(self):
        self.soap_review = None
        self.soap = None
        self.icd = None
        self.icd_review = None
        self.pdf = None
        self.reviewed_export = None
        for stage in ("soap", "icd", "pdf"):
            self.errors.pop(stage, None)

    def completed(self):
        return (
            self.audio_id is not None,
            self.transcript is not None,
            self.soap is not None,
            self.icd_review is not None and self.icd_review.is_confirmed(self.soap_review.revision),
            self.pdf is not None or bool(self.reviewed_export and self.reviewed_export.pdf),
        )


def usable_text(value):
    return isinstance(value, str) and bool(value.strip())


def require(condition):
    if not condition:
        raise ValueError("Missing or unexpected response field")


def perform(consultation, stage, message, operation):
    with st.spinner(message, show_time=True):
        try:
            operation()
        except requests.Timeout:
            error = "The server took too long to respond. Try again when it is ready."
        except requests.ConnectionError:
            error = "Could not reach the documentation server. Check that it is running."
        except requests.HTTPError:
            error = "The documentation server could not complete this step. Check the input and try again."
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
            error = "The server returned an incomplete or unexpected result. Try this step again."
        else:
            consultation.errors.pop(stage, None)
            return
    consultation.errors[stage] = error


def upload(consultation, file):
    file.seek(0)
    response = api.upload_audio(file)
    require(usable_text(response["id"]))
    if response["id"] != consultation.audio_id:
        st.session_state.consultation = Consultation(
            audio_id=response["id"], filename=file.name, uploaded_file_id=file.file_id
        )
    else:
        consultation.uploaded_file_id = file.file_id


def can_upload(consultation, file):
    return file is not None and file.file_id != consultation.uploaded_file_id


def transcribe(consultation):
    consultation.transcript_id = None
    consultation.transcript = None
    consultation.clear_soap()
    response = api.generate_transcript(consultation.audio_id)
    require(response["audio_id"] == consultation.audio_id)
    require(usable_text(response["transcript"]) and usable_text(response["id"]))
    consultation.transcript_id = response["id"]
    consultation.transcript = response["transcript"]


def generate_soap(consultation):
    consultation.clear_soap()
    response = api.generate_soap(consultation.audio_id)
    require(response["transcript_id"] == consultation.transcript_id)
    soap = response["soap_json"]
    require(isinstance(soap, dict) and any(section.lower() in soap for section in SOAP_SECTIONS))
    consultation.soap_review = SOAPReview.from_generated(soap)
    consultation.soap = soap


def suggest_codes(consultation):
    review = consultation.soap_review
    assessment = review.draft["Assessment"]
    if assessment == review.original["Assessment"]:
        result = api.generate_icd(consultation.audio_id)
    else:
        result = api.generate_icd(consultation.audio_id, assessment=assessment)
        require(result.get("assessment") == assessment)
    recommendations = result["recommendations"]
    require(isinstance(recommendations, list))
    consultation.icd_review = ICDReview.from_recommendations(recommendations, assessment=assessment)
    consultation.icd = recommendations


def prepare_report(consultation):
    pdf = api.download_report(consultation.audio_id)
    require(isinstance(pdf, bytes) and pdf.startswith(b"%PDF-"))
    consultation.pdf = pdf


def reviewed_export_input(consultation):
    # Both review objects are owned by this consultation and replaced on a new upload.
    if not consultation.audio_id or consultation.soap is None:
        return None, "Generate a SOAP draft for the active recording."
    soap, icd = consultation.soap_review, consultation.icd_review
    if soap is None or not soap.reviewed:
        return None, "Mark the current SOAP draft as reviewed."
    if (
        icd is None or not icd.is_confirmed(soap.revision)
        or not icd.selected <= icd.suggestions.keys()
        or (icd.selected and icd.assessment != soap.draft["Assessment"])
    ):
        return None, "Confirm the current ICD selection. An empty selection is valid."

    report = ReviewedReport(
        consultation.audio_id,
        tuple((section, soap.draft[section]) for section in SOAP_SECTIONS),
        tuple(
            (suggestion.code, suggestion.description)
            for identifier, suggestion in icd.suggestions.items()
            if identifier in icd.selected
        ),
    )
    return (soap.widget_scope, soap.revision, icd.widget_scope, report), None


def reconcile_reviewed_export(consultation, prepare=False):
    key, _ = reviewed_export_input(consultation)
    cached = consultation.reviewed_export
    if cached is not None and cached.key != key:
        consultation.reviewed_export = None
    if key is None or not prepare or (cached is not None and cached.key == key and cached.pdf):
        return

    with st.spinner("Preparing the session-reviewed PDF…"):
        try:
            pdf = build_reviewed_pdf(key[-1], datetime.now(timezone.utc))
            if not isinstance(pdf, bytes) or not pdf.startswith(b"%PDF-"):
                raise PdfBuildError("The local PDF engine returned an incomplete report.")
        except PdfBuildError as error:
            consultation.reviewed_export = ReviewedExport(key, error=str(error))
        except Exception:
            # Dependency and rendering failures must not disclose clinical input.
            consultation.reviewed_export = ReviewedExport(
                key, error="The session-reviewed PDF could not be prepared. Try again."
            )
        else:
            consultation.reviewed_export = ReviewedExport(key, pdf=pdf)


def show_error(consultation, stage):
    if stage in consultation.errors:
        st.error(consultation.errors[stage])


def queue_action(stage):
    st.session_state.pending_action = stage


def step_action(consultation, stage, label, ready, hint):
    show_error(consultation, stage)
    if not ready:
        st.caption(hint)
    st.button(label, key=stage, disabled=not ready, type="primary", width="stretch",
              on_click=queue_action, args=(stage,))


def has_assessment(consultation):
    review = consultation.soap_review
    return review is not None and (
        usable_text(review.original["Assessment"]) or usable_text(review.draft["Assessment"])
    )


def run_pending_action(consultation):
    stage = st.session_state.pop("pending_action", None)
    if stage is None:
        return
    if stage == "reviewed_pdf":
        reconcile_reviewed_export(consultation, prepare=True)
        return
    file = st.session_state.get("recording")
    actions = {
        "upload": (can_upload(consultation, file), "Uploading consultation audio…", lambda: upload(consultation, file)),
        "transcript": (consultation.audio_id and consultation.transcript is None,
                       "Transcribing audio…", lambda: transcribe(consultation)),
        "soap": (consultation.transcript is not None and consultation.soap is None,
                 "Drafting the SOAP note…", lambda: generate_soap(consultation)),
        "icd": (has_assessment(consultation),
                "Matching the ICD-10 catalog…", lambda: suggest_codes(consultation)),
        "pdf": (consultation.icd is not None and consultation.pdf is None,
                "Preparing the clinical report…", lambda: prepare_report(consultation)),
    }
    ready, message, operation = actions[stage]
    if ready:
        perform(consultation, stage, message, operation)


def render_header(*, demo=True):
    with st.container(key="scribe_header"):
        brand, appearance = st.columns([4, 1], vertical_alignment="center")
        with brand:
            st.html("""
                <div class="scribe-brand">
                    <span class="scribe-mark" aria-hidden="true">✚</span>
                    <div><h1>Ambient Clinical Scribe</h1>
                    <p>AI-assisted consultation documentation</p></div>
                </div>
            """)
        with appearance:
            st.segmented_control(
                "Appearance", ("Light", "Dark"), key="theme", required=True, width="stretch"
            )
        if demo:
            st.html('<span class="scribe-demo">Demo / Draft documentation</span>')


def render_progress(consultation):
    completed = consultation.completed()
    next_stage = next((i for i, done in enumerate(completed) if not done), None)
    steps = []
    for i, ((key, label), done) in enumerate(zip(STAGES, completed)):
        if done:
            status = "Complete"
        elif key in consultation.errors:
            status = "Failed"
        elif i == next_stage:
            status = "Current"
        else:
            status = "Pending"
        current = ' aria-current="step"' if i == next_stage else ""
        steps.append(
            f'<li class="{status.lower()}"{current}><span class="scribe-step-number">'
            f'{i + 1}</span><div><strong>{label}</strong><span>{status}</span></div></li>'
        )
    with st.container(border=True, key="scribe_workflow", gap="small"):
        st.subheader("Consultation workflow")
        st.progress(sum(completed) / len(STAGES), text=f"{sum(completed)} of 5 stages complete")
        # Only fixed workflow labels and locally derived status names enter this markup.
        st.html('<ol class="scribe-steps" aria-label="Workflow stages">' + "".join(steps) + "</ol>")


def render_input(consultation):
    with st.container(border=True, key="scribe_input"):
        st.subheader("Consultation audio")
        file = st.file_uploader(
            "Choose an audio file", type=list(AUDIO_FORMATS), key="recording", max_upload_size=100
        )
        if file is not None:
            st.text(file.name, width="stretch")
            st.caption(f"Selected file · {file.size / 1024:,.1f} KB")
            st.audio(file.getvalue(), format=AUDIO_FORMATS.get(file.name.rsplit(".", 1)[-1].lower(), file.type))
        show_error(consultation, "upload")
        st.button("Upload audio", key="upload", type="primary", disabled=not can_upload(consultation, file), width="stretch",
                  on_click=queue_action, args=("upload",))
        if consultation.audio_id:
            st.success("Active recording uploaded")
            st.text(consultation.filename, width="stretch")


def render_transcript(consultation):
    with st.container(border=True, key="scribe_transcript"):
        st.subheader("Transcript")
        if consultation.transcript is not None:
            with st.container(height=240, border=True, key="scribe_transcript_text"):
                st.text(consultation.transcript, width="stretch")
        else:
            step_action(consultation, "transcript", "Generate transcript", bool(consultation.audio_id),
                        "Upload a recording to generate its transcript.")


def render_soap(consultation):
    with st.container(border=True, key="scribe_soap"):
        st.subheader("SOAP documentation")
        st.caption("AI-generated draft — requires review")
        st.caption("Statement-level transcript evidence is unavailable in this demo.")
        if consultation.soap is None:
            step_action(consultation, "soap", "Generate SOAP draft", consultation.transcript is not None,
                        "Generate a transcript to draft the SOAP note.")
            return
        render_review(consultation.soap_review)


def render_icd(consultation):
    with st.container(border=True, key="scribe_icd"):
        st.subheader("Unverified ICD-10 suggestions", anchor="icd-review")
        st.caption("Catalog scores measure text similarity. Selecting a code does not establish a diagnosis.")
        if consultation.soap is not None:
            st.caption("Generate or refresh to send the current Assessment to the local catalog lookup. Edits are not saved to the server.")
        if consultation.icd_review is None:
            step_action(consultation, "icd", "Generate ICD-10 suggestions", has_assessment(consultation),
                        "A SOAP draft with a text assessment is required.")
            return
        review = consultation.soap_review
        render_icd_review(consultation.icd_review, review.revision, review.draft["Assessment"])
        show_error(consultation, "icd")
        st.button("Refresh suggestions", key="icd_refresh", on_click=queue_action, args=("icd",),
                  help="A successful refresh clears the current selection and confirmation.")


def render_export(consultation):
    with st.container(border=True, key="scribe_export"):
        st.subheader("Clinical report")
        st.markdown("### Session-reviewed PDF")
        st.caption("Includes this session’s reviewed SOAP and confirmed ICD selection. Review is session-only and unauthenticated.")
        key, unmet = reviewed_export_input(consultation)
        export = consultation.reviewed_export
        if export is not None and export.key != key:
            export = None
        if unmet:
            st.caption(unmet)
        if export and export.error:
            st.error(export.error)
        if export and export.pdf:
            st.download_button(
                "Download Session-Reviewed PDF", export.pdf,
                file_name=reviewed_filename(consultation.audio_id), mime="application/pdf",
                key="reviewed_pdf_download", type="primary", width="stretch",
                on_click="ignore", icon=":material/download:",
            )
        else:
            st.button(
                "Prepare Session-Reviewed PDF", key="reviewed_pdf_prepare",
                disabled=key is None, type="primary", width="stretch",
                on_click=queue_action, args=("reviewed_pdf",),
            )

        with st.expander("Original AI-Generated PDF"):
            st.caption("Includes the server-generated SOAP and its own ICD catalog matches.")
            if consultation.pdf:
                st.download_button(
                    "Download Original AI-Generated PDF", consultation.pdf,
                    file_name="original-ai-generated.pdf", mime="application/pdf",
                    width="stretch", on_click="ignore", icon=":material/download:",
                )
            else:
                step_action(consultation, "pdf", "Prepare Original AI-Generated PDF",
                            consultation.icd is not None,
                            "Run ICD suggestions to prepare the original report.")


def main():
    st.set_page_config(page_title="Ambient Clinical Scribe", page_icon="✚", layout="wide")
    if "theme" not in st.session_state:
        st.session_state.theme = "Dark"
    st.html(theme_css(st.session_state.theme))
    review_url = os.getenv("ACS_V2_REVIEW_API_URL")
    if review_url:
        render_header(demo=False)
        with st.container(key="persistent_review"):
            render_persistent_review(review_url)
        return

    if "consultation" not in st.session_state:
        st.session_state.consultation = Consultation()
    render_header()
    run_pending_action(st.session_state.consultation)
    consultation = st.session_state.consultation
    reconcile_reviewed_export(consultation)
    render_progress(consultation)
    left, right = st.columns([2, 3], gap="medium")
    with left:
        render_input(consultation)
    with right:
        render_transcript(consultation)
        render_soap(consultation)
        render_icd(consultation)
        render_export(consultation)


if __name__ == "__main__":
    main()
