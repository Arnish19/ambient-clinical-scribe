"""Compile conservative V1 history facts and render model selections."""

import re
from dataclasses import dataclass

from app.domain.soap_evidence import NOT_DOCUMENTED

_HEADINGS = {
    "chief_complaint": "Chief Complaint",
    "history_of_present_illness": "History of Present Illness",
    "relevant_review_of_systems": "Relevant Review of Systems",
    "past_medical_history": "Past Medical History",
    "medications": "Medications",
    "allergies": "Allergies",
    "surgical_history": "Surgical History",
    "family_history": "Family History",
    "social_history": "Social History",
}
_CC = "chief_complaint"
_HPI = "history_of_present_illness"
_ROS = "relevant_review_of_systems"
_MEDICAL = "past_medical_history"
_MEDS = "medications"
_SOCIAL = "social_history"
_MEDICATION = r"(?:insulin|acetaminophen|paracetamol|tylenol|ibuprofen|naproxen)"

SUBJECTIVE_SCHEMA = {"type": "array", "items": {"type": "integer", "minimum": 1}}


@dataclass(frozen=True)
class Excerpt:
    original: str
    speech: str
    role: str | None
    section: str | None = None


@dataclass(frozen=True)
class HistoryFact:
    heading: str
    text: str
    evidence: tuple[int, ...]


# Full utterance frames only. Captures preserve the source qualifiers, values,
# medication names and laterality. The model never supplies text for rendering.
_FRAMES = (
    (
        r"i(?:'ve| have) had (milder .+) before",
        ((_HPI, "Reports prior episodes of {}"),),
    ),
    # Accept a dropped verb only with explicit pain and a location.
    (
        r"i(?:'m| am) (?:(?:having|in) )?(pain in (?:my|the) .+)",
        ((_CC, "Reports {}"),),
    ),
    (
        r"it (?:started|began) (after .+|yesterday|today|last night|this morning)",
        ((_HPI, "Symptoms started {}"),),
    ),
    (r"it (?:hasn't|has not) changed (since .+)", ((_HPI, "Symptoms unchanged {}"),)),
    (
        r"it(?:'s| is) ((?:sharp|stabbing|burning|aching|dull|throbbing) .+)",
        ((_HPI, "Describes pain as {}"),),
    ),
    (r"it(?:'s| is) ((?:much )?worse with .+)", ((_HPI, "Symptoms are {}"),)),
    (r"it (aches|radiates) (down .+)", ((_HPI, "Pain {} {}"),)),
    (r"it (?:may|might) tingle (.+)", ((_HPI, "Reports possible tingling {}"),)),
    (
        rf"i have (.+?) and (?:take|use) ({_MEDICATION})",
        ((_MEDICAL, "History of {0}"), (_MEDS, "Uses {1}")),
    ),
    (
        r"i (?:had|have a history of) (.+? (?:surgery|operation)(?: .+)?)",
        (("surgical_history", "History of {}"),),
    ),
    (
        r"(?:i have a history of|medical history includes) (.+)",
        ((_MEDICAL, "History of {}"),),
    ),
    (rf"i (?:take|use) ({_MEDICATION})", ((_MEDS, "Uses {}"),)),
    (rf"({_MEDICATION}) barely helps", ((_MEDS, "{} provides limited relief"),)),
    (
        r"(?:no known allergies|i have no known allergies)",
        (("allergies", "No known allergies"),),
    ),
    (
        r"my (mother|father|sister|brother) (?:has|had) (.+)",
        (("family_history", "{} with a history of {}"),),
    ),
    (
        r"i(?:'m| am) a (.+?) and (?:i )?live (.+)",
        ((_SOCIAL, "Occupation: {}. Lives {}"),),
    ),
    (
        r"i(?:'ve| have) smoked ((?:about )?\d+(?:\.\d+)? pack[ -]years)",
        ((_SOCIAL, "Tobacco exposure: {}"),),
    ),
    (r"i drink occasionally", ((_SOCIAL, "Occasional alcohol use"),)),
    (
        r"i (?:don't|do not) use recreational drugs",
        ((_SOCIAL, "Denies recreational drug use"),),
    ),
    (
        r"(?:i(?:'ve| have) had|i (?:have|feel)|(?:the )?patient reports) (.+)",
        ((_CC, "Reports {}"),),
    ),
)
_RULES = tuple(
    (re.compile(pattern, re.IGNORECASE), frames) for pattern, frames in _FRAMES
)
_FILLER = re.compile(r"^(?:(?:uh|um|erm)[, ]+|i[, ]+(?=i\b))+", re.IGNORECASE)
_DIALOGUE = re.compile(
    r"\?|\b(?:i|my|me|you|your|we|our)\b|\b(?:patient|clinician|doctor)\s*:",
    re.IGNORECASE,
)
_NEGATIVE_ANSWER = re.compile(r"no(?:,? none of those)?[.!]?", re.IGNORECASE)
_QUESTION_TOPICS = (
    "recent trauma",
    "numbness",
    "tingling",
    "weakness",
    "bowel or bladder incontinence",
    "fever",
    "chills",
    "night sweats",
)
_TOPIC_PATTERN = "|".join(_QUESTION_TOPICS)
_TOPIC_LIST = re.compile(
    rf"(?:any )?(?:{_TOPIC_PATTERN})(?:(?:,? (?:and|or) |, )(?:{_TOPIC_PATTERN}))*",
    re.IGNORECASE,
)
_TOPICS = re.compile(_TOPIC_PATTERN, re.IGNORECASE)


def _negative_facts(question: Excerpt, evidence: tuple[int, int]) -> list[HistoryFact]:
    speech = question.speech.rstrip("?").strip()
    if (
        question.role in {"patient", "caregiver"}
        or not question.speech.endswith("?")
        or not _TOPIC_LIST.fullmatch(speech)
    ):
        return []
    topics = [match[0].lower() for match in _TOPICS.finditer(speech)]
    facts = []
    if "recent trauma" in topics:
        topics.remove("recent trauma")
        facts.append(HistoryFact(_HPI, "Denies recent trauma.", evidence))
    if topics:
        facts.append(HistoryFact(_ROS, f"Denies {', '.join(topics)}.", evidence))
    return facts


def compile_history(excerpts: dict[int, Excerpt]) -> dict[int, HistoryFact]:
    facts: dict[tuple[str, str], HistoryFact] = {}
    symptom_context = None
    for identity, excerpt in excerpts.items():
        if (
            excerpt.section is not None
            or excerpt.role == "caregiver"
            or (
                excerpt.role == "clinician"
                and not re.match(
                    r"(?:the )?patient reports\b", excerpt.speech, re.IGNORECASE
                )
            )
        ):
            symptom_context = None
            continue
        speech = _FILLER.sub("", excerpt.speech).replace("’", "'").rstrip(".")
        if not speech or "?" in speech:
            continue
        # Repeated negation is ambiguous. Do not turn it into a complaint
        # or silently certify an allergy status.
        if re.search(r"\bno no\b", speech, re.IGNORECASE):
            symptom_context = None
            continue
        needs_context = speech.casefold().startswith(("it ", "it's "))
        if needs_context and symptom_context is None and excerpt.role != "patient":
            continue
        if identity - 1 in excerpts and _NEGATIVE_ANSWER.fullmatch(speech):
            candidates = _negative_facts(
                excerpts[identity - 1], (identity - 1, identity)
            )
        else:
            candidates = []
            for rule, frames in _RULES:
                match = rule.fullmatch(speech)
                if not match:
                    continue
                values = [
                    re.sub(r"\bmy\b", "their", group, flags=re.IGNORECASE)
                    for group in match.groups()
                ]
                evidence = (
                    (symptom_context, identity)
                    if needs_context and symptom_context is not None
                    else (identity,)
                )
                for heading, template in frames:
                    text = template.format(*values)
                    candidates.append(
                        HistoryFact(heading, f"{text[0].upper()}{text[1:]}.", evidence)
                    )
                break
        for fact in candidates:
            if not _DIALOGUE.search(fact.text):
                facts.setdefault((fact.heading, fact.text.casefold()), fact)
                if fact.heading == _CC:
                    symptom_context = identity
    return dict(enumerate(facts.values(), start=1))


def render_subjective(
    selection: list, facts: dict[int, HistoryFact]
) -> tuple[str, int]:
    selected = {
        identity
        for identity in selection
        if type(identity) is int and identity in facts
    }
    rejected = sum(
        type(identity) is not int or identity not in facts for identity in selection
    )
    if not selected:
        return NOT_DOCUMENTED, rejected

    # Keep the source complaint alongside its dependent course details.
    anchors = {
        fact.evidence[0] for fact in facts.values()
        if fact.heading == _HPI and len(fact.evidence) == 2
    }
    history: dict[str, list[str]] = {heading: [] for heading in _HEADINGS}
    for identity, fact in facts.items():
        # Preserve recognized symptom details and elicited denials when the
        # model returns an incomplete but usable history selection.
        if (
            identity in selected or fact.heading in {_HPI, _ROS}
            or (fact.heading == _CC and fact.evidence[0] in anchors)
        ):
            history[fact.heading].append(fact.text)
    return "\n".join(
        f"{label}: {' '.join(history[heading])}"
        for heading, label in _HEADINGS.items()
        if history[heading]
    ), rejected
