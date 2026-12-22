"""Streamlit workspace for a consultation-provisioned V2 review."""
from dataclasses import dataclass, field
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import requests
import streamlit as st
from pydantic import ValidationError

from app.schemas.review import ReviewResponse, ReviewState, SOAP_SECTION_LIMIT
from frontend.soap_review import SOAP_SECTIONS


ERRORS = {
    401: "Sign in through your organization's gateway to open a review.",
    403: "Your account lacks permission for this action.",
    404: "This consultation or review is unavailable.",
    409: "The review source or status changed. Reload the consultation and review the saved content.",
    412: "Another save changed this consultation. Reload it before applying your edits.",
    422: "Check the review fields and selected ICD codes.",
}
UNAVAILABLE = "The review service is unavailable. Try again."
STATUS = {"generated": "Generated", "draft": "Draft", "confirmed": "ICD confirmed", "finalized": "Finalized"}
SESSION_RECHECK_SECONDS = 5


class ReviewRequestError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class ReviewAPI:
    def __init__(self, url, authorization):
        self.url = url.rstrip("/")
        self.authorization = authorization

    def url_for(self, consultation_id, operation):
        return f"{self.url}/consultations/{consultation_id}/{operation}"

    def request(self, consultation_id, operation, *, body=None, version=None, key=None):
        headers = {"Authorization": self.authorization}
        if body is not None:
            headers.update({"If-Match": f'"{version}"', "Idempotency-Key": key})
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(
                    "GET" if body is None else "POST",
                    self.url_for(consultation_id, operation),
                    headers=headers, json=body, timeout=(4, 30), allow_redirects=False,
                )
        except requests.RequestException:
            raise ReviewRequestError(UNAVAILABLE) from None

        if response.status_code not in {200, 201}:
            message = ERRORS.get(response.status_code, UNAVAILABLE)
            if response.status_code == 422:
                try:
                    if response.json().get("error", {}).get("code") == "PDF_TEXT_UNAVAILABLE":
                        message = "The PDF renderer cannot display some saved characters. Review the text before finalizing."
                except (ValueError, AttributeError):
                    pass
            raise ReviewRequestError(message, response.status_code)
        return response

    def load(self, consultation_id):
        response = self.request(consultation_id, "review")
        try:
            state = ReviewResponse[ReviewState].model_validate_json(response.content).data
            if state.consultation_id == consultation_id:
                return state
        except ValidationError:
            pass
        raise ReviewRequestError("The review service returned an invalid consultation.")

    def pdf_url(self, consultation_id, revision):
        return self.url_for(consultation_id, f"review-finalizations/{revision}/pdf")


@dataclass
class Workspace:
    connection: tuple[str, bytes]
    open_widget_id: UUID = field(default_factory=uuid4)
    widget_id: UUID = field(default_factory=uuid4)
    state: ReviewState | None = None
    error: str | None = None
    error_operation: str | None = None
    needs_reload: bool = False
    pending: tuple | None = None

    def clear(self):
        prefix = f"review_{self.widget_id}_"
        for key in list(st.session_state):
            if key.startswith(prefix) or key == f"review_id_{self.open_widget_id}":
                del st.session_state[key]
        self.state = self.pending = None
        self.open_widget_id = uuid4()
        self.widget_id = uuid4()
        self.needs_reload = False
        self.error_operation = None

    def recheck_access(self, api):
        if self.state is None:
            return
        try:
            current = api.load(self.state.consultation_id)
        except ReviewRequestError as exc:
            self.clear()
            self.error = str(exc)
        else:
            # Keep the editing base version so the API can reject concurrent writes.
            self.state = self.state.model_copy(update={
                "can_edit": current.can_edit,
                "can_confirm": current.can_confirm,
                "can_finalize": current.can_finalize,
                "generated_evidence": (current.generated_evidence
                                       if current.generated_revision_id == self.state.generated_revision_id
                                       else None),
            })

    def open(self, api, consultation_id):
        self.state = None
        self.pending = None
        self.error_operation = None
        self.needs_reload = False
        self.widget_id = uuid4()
        try:
            self.state = api.load(consultation_id)
            self.error = None
        except ReviewRequestError as exc:
            self.error = str(exc)
            if exc.status in {401, 404}:
                self.clear()

    def save(self, api, operation, body):
        state = self.state
        identity = (operation, state.version, body)
        if self.pending is None or self.pending[0] != identity:
            self.pending = (identity, str(uuid4()))

        try:
            api.request(state.consultation_id, operation, body=body, version=state.version, key=self.pending[1])
        except ReviewRequestError as exc:
            self.error = str(exc)
            self.error_operation = operation
            self.needs_reload = exc.status in {409, 412}
            if exc.status in {401, 404}:
                self.clear()
            return
        self.open(api, state.consultation_id)

    def show_action_error(self, operation):
        if self.error and self.error_operation == operation:
            st.error(self.error)


def allowed_url(value):
    try:
        url = urlsplit(value)
        return (bool(url.hostname) and not (url.username or url.password or url.query or url.fragment)
                and (url.scheme == "https" or (url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"})))
    except ValueError:
        return False


def connected_workspace(url):
    authorization = st.context.headers.get("Authorization", "")
    valid_url = allowed_url(url)
    workspace = st.session_state.get("persistent_review")
    if not valid_url or not authorization.startswith("Bearer ") or not authorization[7:].strip():
        if workspace is not None:
            workspace.clear()
        st.session_state.pop("persistent_review", None)
        if not valid_url:
            st.error("The review API requires HTTPS or a local loopback address.")
        else:
            st.info(ERRORS[401])
        return None, None

    connection = (url, sha256(authorization.encode()).digest())
    if workspace is None or workspace.connection != connection:
        if workspace is not None:
            workspace.clear()
        workspace = Workspace(connection)
        st.session_state.persistent_review = workspace
    return workspace, ReviewAPI(url, authorization)


@st.fragment(run_every=SESSION_RECHECK_SECONDS)
def render_persistent_review(url):
    st.header("Consultation review")
    workspace, api = connected_workspace(url)
    if workspace is None:
        return

    workspace.recheck_access(api)
    with st.form("open_consultation"):
        identifier = st.text_input("Consultation ID", key=f"review_id_{workspace.open_widget_id}")
        if st.form_submit_button("Open or reload consultation"):
            try:
                consultation_id = UUID(identifier.strip())
            except ValueError:
                workspace.error = "Enter a valid consultation ID."
                workspace.state = workspace.pending = None
            else:
                workspace.open(api, consultation_id)
    if workspace.error and workspace.state is None:
        st.error(workspace.error)
    if workspace.state is not None:
        render_saved_review(workspace, api)


def render_evidence(evidence):
    if evidence is None or evidence.status == "unavailable":
        st.caption("Statement-level transcript evidence is unavailable for this draft.")
        return
    if evidence.status == "invalid":
        st.warning("The stored evidence could not be resolved for this transcript revision.")
        return
    st.caption(f"Transcript revision {evidence.transcript_revision_id}")
    st.caption("Source links identify transcript excerpts. A clinician assesses their meaning.")
    if not evidence.statements:
        st.caption("This draft contains no proposed statements.")
    for statement in evidence.statements:
        st.markdown(f"**{statement.section.title()}**")
        st.text(statement.text)
        if statement.status == "linked":
            st.caption("Linked transcript excerpt")
        elif statement.status == "invalid":
            st.warning("Invalid source reference")
        elif statement.sources:
            st.warning("Unsupported proposal. Excluded from the generated SOAP.")
        else:
            st.warning("Missing transcript evidence. Excluded from the generated SOAP.")
        for source in statement.sources:
            if source.start_ms is None:
                st.caption("Timestamp unavailable")
            else:
                st.caption(f"{source.start_ms / 1000:.3f}–{source.end_ms / 1000:.3f} s")
            st.text(source.text)


def render_saved_review(workspace, api):
    state = workspace.state
    prefix = f"review_{workspace.widget_id}"
    st.caption(f"Consultation {state.consultation_id} · Version {state.version} · {state.mode.title()}")
    with st.expander("Original generated SOAP"):
        for label in SOAP_SECTIONS:
            st.markdown(f"**{label}**")
            st.text(getattr(state.generated_soap, label.lower()))
    with st.expander("Transcript evidence"):
        render_evidence(state.generated_evidence)

    st.subheader("Review SOAP")
    saved = (state.edited_soap or state.generated_soap).model_dump()
    writable = state.can_edit and not workspace.needs_reload
    edited = {
        label.lower(): st.text_area(label, saved[label.lower()], key=f"{prefix}_{label}",
                                   max_chars=SOAP_SECTION_LIMIT, disabled=not writable)
        for label in SOAP_SECTIONS
    }
    dirty_soap = edited != saved
    if state.can_edit:
        reason = st.text_input("Reason for SOAP edit", max_chars=1000, key=f"{prefix}_reason",
                               disabled=not writable)
        workspace.show_action_error("soap-revisions")
        if st.button("Save SOAP revision", disabled=not (dirty_soap and writable and reason.strip())):
            workspace.save(api, "soap-revisions", {
                "base_revision_id": str(state.soap_revision_id),
                "generated_revision_id": str(state.generated_revision_id),
                "soap": edited, "edit_reason": reason,
            })
            st.rerun()

    st.subheader("Confirm ICD-10 selections")
    by_code = {item.code: item.description for item in state.suggestions}
    can_confirm = state.can_confirm and state.suggestion_revision_id is not None
    selected = st.multiselect(
        "Codes to include", options=list(by_code), default=state.selected_codes,
        format_func=lambda code: f"{code} — {by_code[code]}", key=f"{prefix}_codes",
        disabled=not (can_confirm and not dirty_soap and not workspace.needs_reload),
    )
    dirty_selection = set(selected) != set(state.selected_codes)
    if state.suggestion_revision_id is None:
        st.info("There are no suggestions for this generated revision.")
    elif not by_code:
        st.caption("No codes were suggested. You can confirm an empty selection.")
    workspace.show_action_error("icd-confirmations")
    if st.button("Confirm ICD selections", disabled=not can_confirm or dirty_soap or workspace.needs_reload):
        workspace.save(api, "icd-confirmations", {
            "soap_revision_id": str(state.soap_revision_id),
            "suggestion_revision_id": str(state.suggestion_revision_id),
            "selected_codes": selected,
        })
        st.rerun()

    valid = not (dirty_soap or dirty_selection or workspace.needs_reload)
    if workspace.needs_reload:
        st.warning("Reload the consultation to see its current status.")
    elif not valid:
        st.info("Unsaved changes. Save the SOAP or confirm the revised ICD selection to continue.")
    else:
        st.info(f"Review status · {STATUS[state.status]}")

    workspace.show_action_error("review-finalizations")
    if state.can_finalize and state.status == "confirmed" and valid:
        attested = st.checkbox("I confirm the saved SOAP, including any empty sections, and the ICD selections.",
                               key=f"{prefix}_attestation")
        if st.button("Finalize reviewed document", disabled=not attested):
            workspace.save(api, "review-finalizations", {
                "soap_revision_id": str(state.soap_revision_id),
                "icd_revision_id": str(state.icd_revision_id), "attestation": True,
            })
            st.rerun()

    if valid and state.finalized_revision_id:
        st.link_button("Download finalized PDF",
                       api.pdf_url(state.consultation_id, state.finalized_revision_id))
