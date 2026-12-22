from dataclasses import dataclass, field
import re
from uuid import uuid4

import streamlit as st

ICD_CODE = re.compile(r"[A-Z][0-9][A-Z0-9](?:\.?[A-Z0-9]{1,4})?", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True)
class Suggestion:
    code: str
    description: str
    score: int | None


@dataclass
class ICDReview:
    suggestions: dict[str, Suggestion]
    assessment: str
    selected: set[str] = field(default_factory=set, init=False)
    confirmed_soap_revision: int | None = field(default=None, init=False)
    widget_scope: str = field(default_factory=lambda: uuid4().hex, init=False)

    @classmethod
    def from_recommendations(cls, recommendations, *, assessment):
        suggestions = {}
        for entry in recommendations:
            if not isinstance(entry, dict):
                continue
            code = entry.get("code")
            description = entry.get("description")
            if not (isinstance(code, str) and ICD_CODE.fullmatch(code.strip()) and
                    isinstance(description, str) and description.strip()):
                continue
            score = entry.get("confidence")
            if type(score) is not int or not 0 <= score <= 100:
                score = None
            identifier = code.strip().replace(".", "").upper()
            suggestions.setdefault(identifier, Suggestion(code, description, score))
        return cls(suggestions, assessment)

    def key(self, action):
        return f"icd_review_{self.widget_scope}_{action}"

    def selection_key(self, identifier):
        return self.key(f"select_{identifier}")

    def set_selection(self, identifiers):
        valid_selection = self.suggestions.keys() & identifiers
        if valid_selection != self.selected:
            self.selected = valid_selection
            self.confirmed_soap_revision = None

    def apply_checkbox(self, identifier):
        selected = self.selected.copy()
        if st.session_state[self.selection_key(identifier)]:
            selected.add(identifier)
        else:
            selected.discard(identifier)
        self.set_selection(selected)

    def set_all(self, selected):
        self.set_selection(self.suggestions.keys() if selected else ())
        for identifier in self.suggestions:
            st.session_state[self.selection_key(identifier)] = identifier in self.selected

    def confirm(self, soap_revision):
        if self.selected <= self.suggestions.keys():
            self.confirmed_soap_revision = soap_revision

    def is_confirmed(self, soap_revision):
        return self.confirmed_soap_revision == soap_revision


def render_icd_review(review, soap_revision, assessment):
    stale = review.assessment != assessment
    if stale:
        st.warning("Assessment changed. Refresh suggestions before confirming codes, or clear the selection to confirm no codes.")
    if not review.suggestions:
        st.info("No supported ICD-10 suggestion")
    else:
        for identifier, item in review.suggestions.items():
            key = review.selection_key(identifier)
            if key not in st.session_state:
                st.session_state[key] = identifier in review.selected
            with st.container(border=True, key=f"scribe_match_{identifier}", gap="small"):
                st.text(item.code, width="stretch")
                st.text(item.description, width="stretch")
                if item.score is not None:
                    st.caption(f"Catalog match score · {item.score}/100")
                st.checkbox(
                    f"Select {item.code.strip()}", key=key,
                    on_change=review.apply_checkbox, args=(identifier,),
                )
                st.caption("Selected" if identifier in review.selected else "Suggested")

        with st.container(horizontal=True, gap="small"):
            st.button(
                "Select All Suggestions", key=review.key("all"),
                on_click=review.set_all, args=(True,),
            )
            st.button(
                "Clear Selection", key=review.key("clear"),
                on_click=review.set_all, args=(False,),
            )

    with st.container(border=True, key="scribe_icd_selection", gap="small"):
        confirmed = review.is_confirmed(soap_revision)
        st.markdown("### Final selected codes" if confirmed else "### Selected codes")
        codes = [item.code for identifier, item in review.suggestions.items() if identifier in review.selected]
        if codes:
            st.text(", ".join(codes), width="stretch")
        else:
            st.caption("No codes selected.")
        if confirmed:
            st.success("ICD selection · Reviewed in this session")
        elif review.confirmed_soap_revision is not None:
            st.caption("SOAP changed. Review these selections again before confirming.")
        else:
            st.caption("ICD review pending")
        st.button(
            "Confirm ICD Selection", key=review.key("confirm"),
            on_click=review.confirm, args=(soap_revision,), type="primary",
            disabled=stale and bool(review.selected),
        )
