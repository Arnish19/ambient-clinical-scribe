import re

from app.core.icd_cache import ICDCache


_UNCERTAINTY = re.compile(
    r"\b(?:possible|possibly|probable|probably|suspect(?:ed)?|uncertain|"
    r"questionable|may be|could be|rule[ -]out|cannot exclude|differential)\b"
)
_UNSPECIFIED = ", unspecified"
_ASSESSMENT_HEADING = re.compile(r"\Aassessment[.:]?[^\S\n]*\n", re.IGNORECASE)


def normalize_description(value: str) -> str:
    return " ".join(value.casefold().split()).rstrip(".")


def normalize_assessment(value: str) -> str:
    # Extractive SOAP can retain a standalone heading. Match the entire
    # remaining assessment so qualifiers and additional statements still count.
    term = normalize_description(_ASSESSMENT_HEADING.sub("", value.lstrip(), count=1))
    return term.removeprefix("my assessment is ")


class ICDRepository:
    """Look up one explicitly documented catalog description."""

    def __init__(self):
        self.df = ICDCache.get_dataframe()

    def search(self, diagnosis: str, limit: int = 5):
        if not isinstance(diagnosis, str) or limit <= 0:
            return []

        term = normalize_assessment(diagnosis)
        if not term or "?" in term or _UNCERTAINTY.search(term):
            return []

        descriptions = self.df["description"].map(normalize_description)
        matches = self.df.loc[descriptions.eq(term), ["code", "description"]]
        if matches.empty:
            # ICD-10 Chapter R contains symptoms, signs and abnormal findings.
            # Only the unspecified label may match a shorter documented term.
            symptom_codes = self.df["code"].str.startswith("R")
            matches = self.df.loc[
                symptom_codes & descriptions.eq(term + _UNSPECIFIED),
                ["code", "description"],
            ]

        matches = matches.drop_duplicates()
        if len(matches) != 1:
            return []

        # The legacy API field represents text similarity only.
        return [
            {**match, "confidence": 100}
            for match in matches.to_dict("records")
        ]
