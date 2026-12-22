"""Build a PDF from an explicit, immutable snapshot of a session review."""

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from itertools import groupby
from pathlib import Path
from threading import Lock
import re
import unicodedata

_PDF_LOCK = Lock()

TITLE = "Ambient Clinical Scribe"
SUBTITLE = "Session-Reviewed Draft Clinical Documentation"
DISCLAIMER = (
    "AI-assisted draft. Reviewed in the current application session. "
    "Not an authenticated clinical signature or finalized medical record."
)


class PdfBuildError(Exception):
    """An export failure with a message safe to display in the UI."""


@dataclass(frozen=True)
class ReviewedReport:
    audio_id: str
    soap: tuple[tuple[str, str], ...]
    icd: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class FinalizedReview:
    consultation_id: str
    revision_id: str
    mode: str


def reviewed_filename(audio_id):
    identifier = re.sub(r"[^A-Za-z0-9_-]", "_", audio_id)[:64].strip("_-") or "consultation"
    return f"session-reviewed-{identifier}.pdf"


@lru_cache(maxsize=1)
def _load_fonts():
    import reportlab
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    candidates = (
        Path("/usr/share/fonts/noto/NotoSans-Regular.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/TTF/DejaVuSans.ttf"),
        Path("/usr/share/fonts/noto/NotoSansSymbols2-Regular.ttf"),
        Path(reportlab.__file__).parent / "fonts" / "Vera.ttf",
    )
    fonts = []
    for index, path in enumerate(candidates):
        if path.is_file():
            font = TTFont(f"ScribeReview{index}", str(path))
            pdfmetrics.registerFont(font)
            fonts.append(font)
    if not fonts:
        raise PdfBuildError("No supported local PDF fonts are available.")
    return fonts


def _text_fonts(fonts, blocks):
    coverage = {}
    for character in set("".join(blocks)) - {"\r", "\n"}:
        # The local renderer uses simple left-to-right layout without shaping.
        if unicodedata.category(character)[0] in {"C", "M"} or unicodedata.bidirectional(character) in {"R", "AL", "AN"}:
            raise PdfBuildError("The available fonts cannot safely render some report text.")
        font = next((font for font in fonts if font.face.charToGlyph.get(ord(character))), None)
        if font is None:
            raise PdfBuildError("The available fonts cannot safely render some report text.")
        coverage[character] = (font.fontName, font.stringWidth(character, 1))
    return coverage


def _wrap(text, size, width, coverage):
    for line in re.split(r"\r\n|\r|\n", text):
        if not line:
            yield ""
            continue

        start = 0
        while start < len(line):
            end = start
            break_after = start
            measured = 0
            while end < len(line):
                character = line[end]
                measured += coverage[character][1] * size
                if measured > width:
                    break
                end += 1
                if character == " ":
                    break_after = end
            if end == start:
                raise PdfBuildError("The available fonts cannot fit some report text.")
            if end < len(line) and break_after > start:
                end = break_after
            yield line[start:end]
            start = end


class _Layout:
    def __init__(self, canvas, page_size, fonts, disclaimer):
        self.canvas = canvas
        self.fonts = fonts
        self.disclaimer = disclaimer
        self.page_width, self.page_height = page_size
        self.margin = 48
        self.width = self.page_width - 2 * self.margin
        self.y = self.page_height - self.margin
        self.page = 1

    def draw(self, text, y, size, color):
        line = self.canvas.beginText(self.margin, y)
        line.setFillColor(color)
        for name, characters in groupby(text, key=lambda char: self.fonts[char][0]):
            line.setFont(name, size)
            line.textOut("".join(characters))
        self.canvas.drawText(line)

    def block(self, text, size=10.5, leading=16, color="#152c42", after=8, keep=0):
        for line in _wrap(text, size, self.width, self.fonts):
            if self.y < 82 + keep:
                self.footer()
                self.canvas.showPage()
                self.page += 1
                self.y = self.page_height - self.margin
            self.draw(line, self.y, size, color)
            self.y -= leading
            keep = 0
        self.y -= after

    def footer(self):
        self.canvas.setStrokeColor("#c2cdd3")
        self.canvas.line(self.margin, 65, self.page_width - self.margin, 65)
        self.draw(f"Page {self.page}", 53, 8, "#475c70")
        for index, line in enumerate(_wrap(self.disclaimer, 8, self.width, self.fonts)):
            self.draw(line, 40 - index * 10, 8, "#475c70")


def build_reviewed_pdf(report: ReviewedReport, created_at: datetime, *, finalized: FinalizedReview | None = None) -> bytes:
    """Use explicit UTC metadata and stable layout for repeatable output."""
    # ReportLab's registered TTFont objects cannot be shared by concurrent documents.
    with _PDF_LOCK:
        return _build_pdf(report, created_at, finalized)


def _build_pdf(report, created_at, finalized):
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen.canvas import Canvas

        fonts = _load_fonts()
    except ImportError:
        raise PdfBuildError("The local PDF engine is unavailable.") from None

    if created_at.utcoffset() is None:
        raise PdfBuildError("The report creation time requires a time zone.")
    created = created_at.astimezone(timezone.utc)
    metadata = (
        f"Report created: {created:%Y-%m-%d %H:%M:%S} UTC",
        f"Audio identifier: {report.audio_id}",
    )
    subtitle, disclaimer = SUBTITLE, DISCLAIMER
    if finalized:
        subtitle = "Finalized Consultation Review"
        if finalized.mode == "demo":
            subtitle += " (Demo)"
        disclaimer = "AI-assisted documentation. Finalized for this review workflow."
        metadata += (
            f"Consultation identifier: {finalized.consultation_id}",
            f"Finalized revision: {finalized.revision_id}",
        )
    codes_heading = "Confirmed ICD-10 Selection"
    codes = tuple(f"{code} — {description}" for code, description in report.icd) or (
        "No ICD-10 codes selected during review.",
    )
    coverage = _text_fonts(fonts, (
        TITLE, subtitle, disclaimer, "Page 0123456789", *metadata,
        *(text for section in report.soap for text in section), codes_heading, *codes,
    ))

    output = BytesIO()
    canvas = Canvas(output, pagesize=A4, invariant=1, pageCompression=1, lang="en")
    canvas.setTitle(TITLE)
    canvas.setSubject(subtitle)
    canvas.setDateFormatter(lambda *_: created.strftime("D:%Y%m%d%H%M%SZ"))
    layout = _Layout(canvas, A4, coverage, disclaimer)
    layout.block(TITLE, size=24, leading=29, after=0)
    layout.block(subtitle, size=13, leading=20, color="#00685e", after=6)
    for line in metadata:
        layout.block(line, size=9, leading=13, color="#475c70", after=0)
    layout.y -= 18

    for heading, value in report.soap:
        layout.block(heading, size=13, leading=19, color="#00685e", after=2, keep=21)
        layout.block(value)

    layout.block(codes_heading, size=13, leading=19, color="#00685e", after=2, keep=21)
    for code in codes:
        layout.block(code)
    layout.footer()
    canvas.save()
    return output.getvalue()
