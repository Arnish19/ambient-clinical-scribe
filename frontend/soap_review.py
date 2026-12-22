from dataclasses import dataclass, field
import json
from uuid import uuid4

import streamlit as st

SOAP_SECTIONS = ("Subjective", "Objective", "Assessment", "Plan")


def section_text(value):
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, indent=2)


@dataclass
class SOAPReview:
    original: dict[str, str]
    draft: dict[str, str] = field(init=False)
    reviewed: bool = False
    revision: int = field(default=0, init=False)
    widget_scope: str = field(default_factory=lambda: uuid4().hex, init=False)

    def __post_init__(self):
        self.draft = self.original.copy()

    @classmethod
    def from_generated(cls, soap):
        return cls({section: section_text(soap.get(section.lower())) for section in SOAP_SECTIONS})

    def key(self, action):
        return f"soap_review_{self.widget_scope}_{action}"

    def set_section(self, section, value):
        if self.draft[section] != value:
            self.draft[section] = value
            self.reviewed = False
            self.revision += 1

    def apply_edit(self, section):
        self.set_section(section, st.session_state[self.key(section)])

    def reset(self, *sections):
        for section in sections:
            value = self.original[section]
            self.set_section(section, value)
            st.session_state[self.key(section)] = value

    def mark_reviewed(self):
        # Blank text is allowed. This checks structure only.
        self.reviewed = all(isinstance(self.draft.get(section), str) for section in SOAP_SECTIONS)


def render_section(review, section):
    original = review.original[section]
    modified = review.draft[section] != original
    key = review.key(section)
    if key not in st.session_state:
        st.session_state[key] = review.draft[section]

    with st.container(border=True, key=f"scribe_soap_{section.lower()}"):
        st.markdown(f"### {section}")
        st.caption("Modified" if modified else "Unchanged")
        st.text_area(
            f"{section} draft",
            key=key,
            height=112,
            on_change=review.apply_edit,
            args=(section,),
            label_visibility="collapsed",
        )
        if modified:
            with st.expander("Original AI-generated text"):
                if original.strip():
                    st.text(original, width="stretch")
                else:
                    st.caption("No AI-generated text for this section.")
        elif not original.strip():
            st.caption("No AI-generated text for this section.")
        st.button(
            f"Reset {section}", key=review.key(f"reset_{section}"),
            on_click=review.reset, args=(section,),
        )


def render_review(review):
    st.caption("Session-only reviewer edits")
    st.caption("Review all four sections manually. You may leave a section blank when information is unavailable.")
    if review.reviewed:
        st.success("Reviewed in this session")
    else:
        st.caption("Review pending")

    for section in SOAP_SECTIONS:
        render_section(review, section)

    with st.container(horizontal=True, vertical_alignment="center", gap="small"):
        st.button("Reset All", key=review.key("reset_all"), on_click=review.reset, args=SOAP_SECTIONS)
        st.button(
            "Mark SOAP as Reviewed", key=review.key("mark_reviewed"),
            on_click=review.mark_reviewed, type="primary",
        )
    st.markdown("[Continue to ICD Review](#icd-review)")
