"""Offline V1 generation checks using a wholly fictional consultation."""

import json
import shutil
import subprocess
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.domain.soap_evidence import NOT_DOCUMENTED

_PDFTOTEXT = shutil.which("pdftotext")

BACK_PAIN = (
    "What brings you in? Uh, I, I have had low back pain since yesterday. "
    "It started after unloading groceries from my pickup truck. "
    "It's stabbing in my lower back, 2/10 while sitting still. "
    "It's much worse with movement, bending, or coughing. It aches down my right leg. "
    "It hasn't changed since yesterday. I've had milder back pain before. "
    "Any recent trauma, numbness, tingling, or weakness? No, none of those. "
    "Bowel or bladder incontinence? No. Fever, chills, or night sweats? No. "
    "I have type 2 diabetes and take insulin. Tylenol barely helps. No known allergies. "
    "I had hemorrhoid surgery three years ago. My father had prostate cancer. "
    "I am a retired schoolteacher and live alone. I've smoked about 40 pack-years. "
    "I drink occasionally. I don't use recreational drugs. "
    "Clinician: We'll measure your vital signs next."
)

# Task 012/013 baseline omitted these five facts with the ordinary model response.
RECOVERED_FACTS = (
    "unloading groceries from their pickup truck",
    "stabbing",
    "Symptoms unchanged since yesterday",
    "prior episodes of milder back pain",
    "Denies recent trauma",
)


def response(subjective=None, **sections):
    return dict.fromkeys(("objective", "assessment", "plan"), NOT_DOCUMENTED) | {
        "subjective": [] if subjective is None else subjective,
        **sections,
    }


@pytest.fixture
def generate(v1, monkeypatch):
    def run(source, output):
        service = v1.soap.SOAPService(None)
        transcript = SimpleNamespace(id=uuid4(), transcript=source)
        monkeypatch.setattr(
            service.repository, "get_transcript_by_audio", lambda _: transcript
        )
        monkeypatch.setattr(service.repository, "create", lambda note: note)
        raw = output if isinstance(output, str) else json.dumps(output)
        chat = Mock(return_value=SimpleNamespace(message=SimpleNamespace(content=raw)))
        monkeypatch.setattr(v1.soap, "chat", chat)
        note = service.generate(uuid4())
        chat.assert_called_once()
        return note.soap_json, chat.call_args.kwargs

    return run


@pytest.mark.parametrize(
    "prefix",
    ["", "What other symptoms have you noticed? None. " * 200],
    ids=["reference", "long-interview"],
)
def test_summary_keeps_material_history_and_abstains_elsewhere(generate, prefix):
    note, request = generate(
        prefix + BACK_PAIN,
        response(
            list(range(1, 22)),
            objective="BP 120/80 mmHg.",
            assessment="Lumbar radiculopathy.",
            plan="Clinician: We'll measure your vital signs next. Start physical therapy.",
        ),
    )
    subjective = note["subjective"]
    for fact in RECOVERED_FACTS + (
        "low back pain since yesterday",
        "2/10 while sitting still",
        "movement, bending, or coughing",
        "right leg",
        "Denies numbness, tingling, weakness",
        "Denies bowel or bladder incontinence",
        "Denies fever, chills, night sweats",
        "Type 2 diabetes".lower(),
        "Uses insulin",
        "Tylenol provides limited relief",
        "No known allergies",
        "hemorrhoid surgery three years ago",
        "Father with a history of prostate cancer",
        "retired schoolteacher",
        "Lives alone",
        "about 40 pack-years",
        "Occasional alcohol use",
        "Denies recreational drug use",
    ):
        assert fact.casefold() in subjective.casefold()
    assert subjective.count("insulin") == subjective.count("hemorrhoid surgery") == 1
    assert "\nSurgical History:" in subjective and "\nMedications:" in subjective
    assert "?" not in subjective and "Uh" not in subjective
    assert note == response(subjective)
    source_message = request["messages"][-1]["content"]
    assert (
        f"[{424 if prefix else 24}] Clinician: We'll measure your vital signs next."
        in source_message
    )
    assert request["options"]["temperature"] == 0
    assert request["format"]["properties"]["subjective"]["items"]["type"] == "integer"


def test_recovers_omitted_hpi_and_denials_from_verified_source(generate):
    note, _ = generate(BACK_PAIN, response([1]))
    for fact in RECOVERED_FACTS:
        assert fact in note["subjective"]


def test_documented_findings_uncertainty_and_clinician_plan_survive(generate):
    source = (
        "My blood pressure was 92/68 mmHg at home. I think I have a slipped disc. "
        "Patient: It may tingle when walking. "
        "Clinician: Blood pressure measured 118/76 mmHg. "
        "Clinician: We suspect a strain but cannot rule out nerve irritation. "
        "Patient: We should start an opioid. Clinician: I will arrange a follow-up."
    )
    note, _ = generate(
        source,
        response(
            [1],
            objective="My blood pressure was 92/68 mmHg at home. Clinician: Blood pressure measured 118/76 mmHg.",
            assessment="I think I have a slipped disc. Clinician: We suspect a strain but cannot rule out nerve irritation.",
            plan="Patient: We should start an opioid. Clinician: I will arrange a follow-up.",
        ),
    )
    assert note == {
        "subjective": "History of Present Illness: Reports possible tingling when walking.",
        "objective": "Clinician: Blood pressure measured 118/76 mmHg.",
        "assessment": "Clinician: We suspect a strain but cannot rule out nerve irritation.",
        "plan": "Clinician: I will arrange a follow-up.",
    }


@pytest.mark.parametrize(
    "invalid",
    [
        999,
        0,
        True,
        "1",
        None,
        [],
        {
            "heading": "past_medical_history",
            "text": "Chronic kidney disease.",
            "evidence": [1],
        },
        {
            "heading": "relevant_review_of_systems",
            "text": "Reports recent trauma.",
            "evidence": [1],
        },
    ],
)
def test_rejects_arbitrary_claims_and_invalid_selections(generate, caplog, invalid):
    note, _ = generate(
        "Patient: I have had nausea since yesterday.", response([invalid, 1])
    )
    assert note == response("Chief Complaint: Reports nausea since yesterday.")
    assert "unusable subjective summary item" in caplog.text
    assert "nausea" not in caplog.text


def test_candidate_selection_cannot_import_a_fact_from_another_consultation(generate):
    first, _ = generate("Patient: I have had headache since yesterday.", response([1]))
    second, _ = generate("Patient: I have had nausea since Monday.", response([1]))
    assert first["subjective"] == "Chief Complaint: Reports headache since yesterday."
    assert second["subjective"] == "Chief Complaint: Reports nausea since Monday."


def test_deduplicates_history_and_keeps_medical_surgical_and_medication_roles(generate):
    source = "Patient: I have type 2 diabetes and take insulin. I had cataract surgery. I had cataract surgery."
    note, _ = generate(
        source, response([3, 2, 1, 3, 2], assessment="I had cataract surgery.")
    )
    assert note == response(
        "Past Medical History: History of type 2 diabetes.\n"
        "Medications: Uses insulin.\n"
        "Surgical History: History of cataract surgery."
    )


def test_only_immediate_patient_denial_answers_eligible_questions(generate):
    source = (
        "Patient: I have had nausea. Any fever?\n"
        "Clinician: No. Any chills? I am going to check your vital signs.\n"
        "Patient: No.\n"
        "Clinician: Any night sweats?\n"
        "Patient: No."
    )
    note, _ = generate(source, response([1]))
    assert note["subjective"].splitlines() == [
        "Chief Complaint: Reports nausea.",
        "Relevant Review of Systems: Denies night sweats.",
    ]


def test_partial_response_is_observable_and_preserves_supported_sections(
    generate, caplog
):
    source = "On examination the abdomen is soft."
    note, _ = generate(
        source, {"subjective": [], "objective": source, "assessment": ""}
    )
    assert note == response(NOT_DOCUMENTED, objective=source)
    assert "missing or malformed sections" in caplog.text


def test_duplicate_json_section_is_not_used_as_generated_text(generate, caplog):
    from app.services.soap.soap_service import SOAPGenerationError

    source = "Patient: No fever."
    with pytest.raises(SOAPGenerationError):
        generate(source, '{"objective":"Patient: No fever.","objective":""}')
    assert "invalid model JSON" in caplog.text


@pytest.mark.parametrize(
    "output",
    [
        '{"subjective": [',
        response("Uh, I, I have had low back pain since yesterday."),
        response([999]),
    ],
)
def test_unusable_subjective_never_turns_into_raw_dialogue(generate, output):
    from app.services.soap.soap_service import SOAPGenerationError

    with pytest.raises(SOAPGenerationError):
        generate(BACK_PAIN, output)


def test_observation_only_survives_in_objective_and_recovers_original_wording(
    generate, v1
):
    observation = "Clinician: Blood pressure measured 118/76 mmHg."
    source = BACK_PAIN + "\n" + observation
    proposed = response(
        [1],
        objective="Blood pressure was 118/76 mmHg.",
        assessment=observation,
        plan=observation,
    )
    source_excerpts = v1.soap._transcript_excerpts(source)
    # Before Task 013, exact copies passed under Assessment and Plan and
    # the paraphrased measurement left Objective undocumented end-to-end.
    assert v1.soap._ground_sections(proposed, source_excerpts) == response(
        NOT_DOCUMENTED
    )
    exact = v1.soap._ground_sections(
        response([], objective=observation), source_excerpts
    )
    assert exact == response(NOT_DOCUMENTED, objective=observation)
    note, _ = generate(source, proposed)
    assert note == response(note["subjective"], objective=observation)


@pytest.mark.skipif(_PDFTOTEXT is None, reason="pdftotext is unavailable")
def test_pdf_exports_preserve_grounded_note_and_keep_session_edits_local(generate):
    from app.utils.pdf_generator import PDFGenerator
    from frontend.reviewed_pdf import ReviewedReport, build_reviewed_pdf

    generated, _ = generate(BACK_PAIN, response([1]))
    original = PDFGenerator.generate(
        {"transcript": BACK_PAIN, "soap": generated, "icd": []}
    )
    revision = generated | {"plan": "Fictional reviewer edit."}
    reviewed = build_reviewed_pdf(
        ReviewedReport(
            "fixture", tuple((key.title(), text) for key, text in revision.items()), ()
        ),
        datetime(2026, 12, 12, tzinfo=timezone.utc),
    )
    original_text, reviewed_text = (
        " ".join(
            subprocess.run(
                [_PDFTOTEXT, "-layout", "-", "-"],
                input=pdf,
                capture_output=True,
                check=True,
                timeout=10,
            )
            .stdout.decode()
            .split()
        )
        for pdf in (original, reviewed)
    )
    for content in (original_text, reviewed_text):
        assert "Denies recent trauma." in content
        assert "Symptoms unchanged since yesterday." in content
    assert "No supported ICD-10 suggestion" in original_text
    assert "No ICD-10 codes selected during review." in reviewed_text
    assert "Fictional reviewer edit." in reviewed_text
    assert "Fictional reviewer edit." not in original_text
    assert generated["plan"] == NOT_DOCUMENTED
