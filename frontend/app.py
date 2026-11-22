from dataclasses import dataclass, field
import json

import requests
import streamlit as st

import api
from theme import theme_css

STAGES = (
    ("upload", "Upload"),
    ("transcript", "Transcribe"),
    ("soap", "SOAP"),
    ("icd", "ICD Review"),
    ("pdf", "Export"),
)
SOAP_SECTIONS = ("Subjective", "Objective", "Assessment", "Plan")
AUDIO_FORMATS = {"mp3": "audio/mpeg", "wav": "audio/wav", "m4a": "audio/mp4", "flac": "audio/flac"}


@dataclass
class Consultation:
    audio_id: str | None = None
    filename: str | None = None
    transcript_id: str | None = None
    transcript: str | None = None
    soap: dict | None = None
    icd: list | None = None
    pdf: bytes | None = None
    errors: dict = field(default_factory=dict)

    def completed(self):
        return (
            self.audio_id is not None,
            self.transcript is not None,
            self.soap is not None,
            self.icd is not None,
            self.pdf is not None,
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
        st.session_state.consultation = Consultation(audio_id=response["id"], filename=file.name)


def transcribe(consultation):
    response = api.generate_transcript(consultation.audio_id)
    require(response["audio_id"] == consultation.audio_id)
    require(usable_text(response["transcript"]) and usable_text(response["id"]))
    consultation.transcript_id = response["id"]
    consultation.transcript = response["transcript"]


def generate_soap(consultation):
    response = api.generate_soap(consultation.audio_id)
    require(response["transcript_id"] == consultation.transcript_id)
    soap = response["soap_json"]
    require(isinstance(soap, dict) and any(section.lower() in soap for section in SOAP_SECTIONS))
    consultation.soap = soap


def suggest_codes(consultation):
    recommendations = api.generate_icd(consultation.audio_id)["recommendations"]
    require(isinstance(recommendations, list))
    require(all(
        isinstance(item, dict)
        and usable_text(item.get("code"))
        and usable_text(item.get("description"))
        and type(item.get("confidence")) is int
        for item in recommendations
    ))
    consultation.icd = recommendations


def prepare_report(consultation):
    pdf = api.download_report(consultation.audio_id)
    require(isinstance(pdf, bytes) and pdf.startswith(b"%PDF-"))
    consultation.pdf = pdf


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
    return consultation.soap is not None and usable_text(consultation.soap.get("assessment"))


def run_pending_action(consultation):
    stage = st.session_state.pop("pending_action", None)
    if stage is None:
        return
    file = st.session_state.get("recording")
    actions = {
        "upload": (file is not None, "Uploading consultation audio…", lambda: upload(consultation, file)),
        "transcript": (consultation.audio_id and consultation.transcript is None,
                       "Transcribing audio…", lambda: transcribe(consultation)),
        "soap": (consultation.transcript is not None and consultation.soap is None,
                 "Drafting the SOAP note…", lambda: generate_soap(consultation)),
        "icd": (has_assessment(consultation) and consultation.icd is None,
                "Matching the ICD-10 catalog…", lambda: suggest_codes(consultation)),
        "pdf": (consultation.icd is not None and consultation.pdf is None,
                "Preparing the clinical report…", lambda: prepare_report(consultation)),
    }
    ready, message, operation = actions[stage]
    if ready:
        perform(consultation, stage, message, operation)


def render_header():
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
        st.button("Upload audio", key="upload", type="primary", disabled=file is None, width="stretch",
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
        if consultation.soap is None:
            step_action(consultation, "soap", "Generate SOAP draft", consultation.transcript is not None,
                        "Generate a transcript to draft the SOAP note.")
            return
        st.success("SOAP draft generated")
        for section in SOAP_SECTIONS:
            with st.container(border=True, key=f"scribe_soap_{section.lower()}"):
                st.markdown(f"### {section}")
                value = consultation.soap.get(section.lower())
                if value is None or (isinstance(value, str) and not value.strip()):
                    st.text("Not documented in transcript")
                else:
                    st.text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2),
                            width="stretch")


def render_icd(consultation):
    with st.container(border=True, key="scribe_icd"):
        st.subheader("Unverified ICD-10 suggestions")
        st.caption("Scores measure text similarity to the ICD-10 catalog. They do not represent clinical confidence.")
        if consultation.icd is None:
            ready = has_assessment(consultation)
            step_action(consultation, "icd", "Generate ICD-10 suggestions", ready,
                        "A SOAP draft with a text assessment is required.")
        elif not consultation.icd:
            st.info("No supported ICD-10 suggestion")
        else:
            for index, item in enumerate(consultation.icd):
                with st.container(border=True, key=f"scribe_match_{index}", gap=None):
                    st.text(item["code"], width="stretch")
                    st.text(item["description"], width="stretch")
                    st.caption(f"Catalog match score · {item['confidence']}/100")


def render_export(consultation):
    with st.container(border=True, key="scribe_export"):
        st.subheader("Clinical report")
        st.caption("The server assembles the PDF and runs its own ICD-10 catalog lookup.")
        if consultation.pdf:
            st.download_button(
                "Download clinical report", consultation.pdf, file_name="clinical_report.pdf",
                mime="application/pdf", type="primary", width="stretch", on_click="ignore",
                icon=":material/download:",
            )
        else:
            step_action(consultation, "pdf", "Prepare report PDF", consultation.icd is not None,
                        "Run the ICD-10 suggestions step to prepare the report.")


def main():
    st.set_page_config(page_title="Ambient Clinical Scribe", page_icon="✚", layout="wide")
    if "theme" not in st.session_state:
        st.session_state.theme = "Dark"
    if "consultation" not in st.session_state:
        st.session_state.consultation = Consultation()

    st.html(theme_css(st.session_state.theme))
    render_header()
    run_pending_action(st.session_state.consultation)
    consultation = st.session_state.consultation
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
