import json
import logging
import re
from pathlib import Path
from uuid import UUID

from ollama import chat
from sqlalchemy.orm import Session

from app.database.models.soap_note import SOAPNote
from app.domain.soap_evidence import NON_OBJECTIVE as _NON_OBJECTIVE
from app.domain.soap_evidence import NOT_DOCUMENTED as _NOT_DOCUMENTED
from app.domain.soap_evidence import SECTIONS as _SECTIONS
from app.repositories.soap_repository import SOAPRepository
from app.services.soap.subjective_summary import (
    SUBJECTIVE_SCHEMA,
    Excerpt,
    compile_history,
    render_subjective,
)

_EXCERPT_BOUNDARY = re.compile(r"""(?<=[.!?])\s+|(?<=[.!?]["'”’])\s+|\n+""")
_QUOTES = {'"': '"', "'": "'", "“": "”", "‘": "’"}
_QUANTIFIED_UNIT = re.compile(r"(?<=\d)\s*([°%]?[A-Za-zµμ][A-Za-zµμ/²³]*|%)")


class SOAPGenerationError(ValueError):
    """The model did not return a usable grounded note."""


_LOG = logging.getLogger(__name__)
_SPEAKER = re.compile(r"^(patient|caregiver|p|clinician|doctor|d):\s*", re.IGNORECASE)
_ALIASES = {"p": "patient", "d": "clinician", "doctor": "clinician"}
_SECTION_HEADING = re.compile(r"(assessment):", re.IGNORECASE)
_PATIENT_CLAIM = re.compile(
    r"^(?:(?:the )?patient (?:reports|describes|denies|thinks|believes|requests)|"
    r"my (?:blood pressure|pulse|temperature|oxygen saturation)|i (?:have|feel)\b|"
    r"i (?:think|believe|suspect) i (?:have|might have|may have))\b",
    re.IGNORECASE,
)
_DIALOGUE_PREFIX = (
    r"^(?:(?:ok(?:ay)?|yeah|no worries|so|i guess|at this point|right now|"
    r"after that|um|uh|erm|ah|oh|well)[,\s]+)*"
)
_IMPRESSION = re.compile(
    _DIALOGUE_PREFIX + r"(?:it sounds like it (?:could|might|may) be|"
    r"(?:i|we) (?:suspect|am considering|are considering)|"
    r"(?:the )?clinician (?:suspects|is considering)|my assessment is)\s+\S",
    re.IGNORECASE,
)
_ACTION = re.compile(
    _DIALOGUE_PREFIX
    + r"(?:(?:i|we)(?:['’]ll| (?:will|would|plan to|am going to|are going to))|"
    r"(?:the )?clinician (?:will|plans to)) "
    r"(?:order|arrange|schedule|repeat|recheck|examine|follow up|recommend|prescribe|"
    r"do (?:a physical exam|a work[ -]?up))\b",
    re.IGNORECASE,
)
_OBSERVATION = re.compile(
    r"^(?:on (?:physical )?exam(?:ination)?|"
    r"(?:blood pressure|pulse|heart rate|temperature|respiratory rate|oxygen saturation) measured(?=\s+\d)|"
    r"(?:bp(?=\s+\d+/\d+)|(?:pulse|temperature|spo2)(?=\s+\d))|"
    r"(?:the )?abdomen is (?:soft|tender|nontender))\b",
    re.IGNORECASE,
)
_VITALS_TRANSITION = re.compile(
    _DIALOGUE_PREFIX + r"(?:(?:i|we)(?:['’]ll|\s+(?:will|would|"
    r"(?:am|are) going to))\s+|let['’]s\s+)(?:now\s+)?"
    r"(?:check|take|measure|get|record)\s+(?:(?:the|your|some)\s+)?"
    r"(?:vitals|vital signs)(?:\s+(?:now|next))?[.!]?",
    re.IGNORECASE,
)
_EXTRACTIVE_SECTIONS = ("objective", "assessment", "plan")
_NOTE_FORMAT = {
    "type": "object",
    "additionalProperties": False,
    "required": list(_SECTIONS),
    "properties": {
        "subjective": SUBJECTIVE_SCHEMA,
        **{section: {"type": "string"} for section in _EXTRACTIVE_SECTIONS},
    },
}


def _excerpts(value: str) -> list[str]:
    return [part.strip() for part in _EXCERPT_BOUNDARY.split(value.strip())]


def _excerpt_key(excerpt: str) -> str:
    value = " ".join(excerpt.lower().split())
    if len(value) > 1 and _QUOTES.get(value[0]) == value[-1]:
        value = value[1:-1].strip()
    if value.endswith((".", "!", "?")) and not value.endswith("..."):
        value = value[:-1].rstrip()
    if len(value) > 1 and _QUOTES.get(value[0]) == value[-1]:
        value = value[1:-1].strip()
    return value


def _transcript_excerpts(transcript: str) -> dict[int, Excerpt]:
    excerpts = []
    pending_section = None
    for line in transcript.splitlines():
        if not line.strip():
            continue
        heading = _SECTION_HEADING.fullmatch(line.strip())
        if heading:
            pending_section = heading[1].lower()
            continue
        role = None
        for excerpt in _excerpts(line):
            speaker = _SPEAKER.match(excerpt)
            if speaker:
                label = speaker[1].lower()
                role = _ALIASES.get(label, label)
            speech = excerpt[speaker.end() :].strip() if speaker else excerpt
            excerpts.append(Excerpt(excerpt, speech, role, pending_section))
        pending_section = None
    return dict(enumerate(excerpts, start=1))


def _clinical_section(excerpt: Excerpt) -> str | None:
    speech = excerpt.speech
    if (
        excerpt.role in {"patient", "caregiver"}
        or "?" in speech
        or _PATIENT_CLAIM.match(speech)
        or _VITALS_TRANSITION.fullmatch(speech)
    ):
        return None
    if _IMPRESSION.match(speech):
        return "assessment"
    if _ACTION.match(speech):
        return "plan"
    if not _NON_OBJECTIVE.search(speech) and (
        _OBSERVATION.match(speech)
        or (
            excerpt.role == "clinician"
            and re.match(r"(?:i|we) measured\b", speech, re.IGNORECASE)
        )
    ):
        return "objective"
    # A standalone Assessment heading can attribute a documented impression.
    if excerpt.section == "assessment" and excerpt.role is None and speech:
        return "assessment"
    return None


def _ground_sections(response: dict, source: dict[int, Excerpt]) -> dict[str, str]:
    by_text: dict[str, set[Excerpt]] = {}
    for excerpt in source.values():
        by_text.setdefault(_excerpt_key(excerpt.original), set()).add(excerpt)

    absence_key = _excerpt_key(_NOT_DOCUMENTED)
    grounded = dict.fromkeys(_SECTIONS, _NOT_DOCUMENTED)
    for section in _EXTRACTIVE_SECTIONS:
        value = response.get(section)
        excerpts = _excerpts(value) if isinstance(value, str) else []
        supported = {}
        for excerpt in excerpts:
            key = _excerpt_key(excerpt)
            matches = by_text.get(key)
            if not key or key == absence_key or not matches or len(matches) != 1:
                continue
            (evidence,) = matches
            if _QUANTIFIED_UNIT.findall(excerpt) != _QUANTIFIED_UNIT.findall(
                evidence.original
            ):
                continue
            if _clinical_section(evidence) == section:
                supported.setdefault(key, evidence.original)
        grounded[section] = "\n".join(supported.values()) or _NOT_DOCUMENTED
    return grounded


def _extract_fallback(source: dict[int, Excerpt]) -> dict[str, str]:
    """Recover only excerpts with a documented observation, impression or action."""
    sections: dict[str, list[str]] = {}
    for excerpt in source.values():
        section = _clinical_section(excerpt)
        if section and (section != "objective" or excerpt.role == "clinician"):
            sections.setdefault(section, []).append(excerpt.original)
    return {section: "\n".join(excerpts) for section, excerpts in sections.items()}


def _parse_model_note(response_text: str) -> dict | None:
    match = re.search(r"\{[\s\S]*\}", response_text)
    if not match:
        return None
    try:
        return json.loads(match.group(), object_pairs_hook=_unique_keys)
    except ValueError:
        return None


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate model response key.")
    return result


class SOAPService:
    """
    Generates SOAP notes using a local Ollama model.
    """

    def __init__(self, db: Session):
        self.repository = SOAPRepository(db)

    def generate(self, audio_id: UUID) -> SOAPNote:

        transcript = self.repository.get_transcript_by_audio(audio_id)

        if transcript is None:
            raise ValueError("Transcript not found.")

        prompt = Path("app/prompts/soap_prompt.txt").read_text(encoding="utf-8")
        source = _transcript_excerpts(transcript.transcript)
        facts = compile_history(source)
        source_message = "\n".join(
            f"[{number}] {excerpt.original}" for number, excerpt in source.items()
        )
        candidates = "\n".join(
            f"{number} | {fact.heading} | {fact.text} | excerpts {', '.join(map(str, fact.evidence))}"
            for number, fact in facts.items()
        )

        response = chat(
            model="mistral:latest",
            format=_NOTE_FORMAT,
            options={"temperature": 0},
            messages=[
                {
                    "role": "system",
                    "content": prompt,
                },
                {
                    "role": "user",
                    "content": f"Transcript excerpts\n{source_message}\n\nHistory candidates\n{candidates}",
                },
            ],
        )

        proposed = _parse_model_note(response.message.content or "")
        grounded = _ground_sections(proposed if proposed is not None else {}, source)
        if proposed is None:
            _LOG.warning("SOAP extraction fallback: invalid model JSON")
        else:
            if (
                set(proposed) != set(_SECTIONS)
                or any(
                    not isinstance(proposed.get(section), str)
                    or not proposed[section].strip()
                    for section in _EXTRACTIVE_SECTIONS
                )
                or not isinstance(proposed.get("subjective"), list)
            ):
                _LOG.warning("SOAP generation returned missing or malformed sections")
            if isinstance(proposed.get("subjective"), list):
                grounded["subjective"], rejected = render_subjective(
                    proposed["subjective"], facts
                )
                if rejected:
                    _LOG.warning(
                        "SOAP generation discarded %d unusable subjective summary item(s)",
                        rejected,
                    )
            if all(value == _NOT_DOCUMENTED for value in grounded.values()):
                _LOG.warning("SOAP extraction fallback: no grounded model excerpts")

        if any(
            grounded[section] == _NOT_DOCUMENTED for section in _EXTRACTIVE_SECTIONS
        ):
            for section, excerpt in _ground_sections(
                _extract_fallback(source), source
            ).items():
                if grounded[section] == _NOT_DOCUMENTED:
                    grounded[section] = excerpt
        if all(value == _NOT_DOCUMENTED for value in grounded.values()):
            raise SOAPGenerationError(
                "No usable SOAP excerpts could be grounded in the transcript."
            )

        soap_note = SOAPNote(
            transcript_id=transcript.id,
            soap_json=grounded,
        )

        return self.repository.create(soap_note)
