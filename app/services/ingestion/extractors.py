import re
from datetime import UTC, datetime
from typing import Literal, TypedDict

from app.models.enums import CaseType, ProceedingCourtLevel
from app.services.content_text import strip_image_lines

CASE_ID_PATTERNS = [
    re.compile(r"(?:\||^|\s+)(ADV-\d{3,4}-[A-Z]{1,3})\b", re.IGNORECASE),
    re.compile(r"(?:\||^|\s+)(REF-\d{3,4}-\d{1,3})\b", re.IGNORECASE),
    re.compile(r"(?:\||^|\s+)(\d{4}-CV-\d{4,6})\b", re.IGNORECASE),
    re.compile(r"(?:\||^|\s+)(Case\s*#?\s*\d{3,6}-?[A-Z]{0,3})\b", re.IGNORECASE),
    re.compile(r"(?:\||^|\s+)(AZ[-\s]?\d{2,4}[-\s]?\w{1,3})\b", re.IGNORECASE),
    re.compile(r"(?:\||^|\s+)(CASE[-\s]?\d{3,4}[-\s]?\w{1,3})\b", re.IGNORECASE),
    # German Court ID: e.g. "003 F 426/25", "003F426/25", "003F 426/25", "003 F426/25"
    re.compile(
        r"(?:\||^|\s+)(\d{1,3}\s?[A-Z]{1,2}\s?\d{1,5}/\d{2,4})\b", re.IGNORECASE
    ),
    # German Court ID with dash: e.g. "003-F-426/25"
    re.compile(r"(?:\||^|\s+)(\d{1,3}-[A-Z]{1,2}-\d{1,5}/\d{2,4})\b", re.IGNORECASE),
    # Lawyer/Court ID: e.g. 8124/25 or 426/25
    re.compile(r"(?:\||^|\s+)(\d{1,5}/\d{2,4})\b"),
]

# Anchor-first pass for extract_case_id: Aktenzeichen / Geschäftszeichen are
# canonical labels in German court letters. Match with a wide (20k) window because
# the reference block reliably appears in the header — never in tail noise.
ANCHOR_CASE_ID_PATTERN = re.compile(
    r"(?:Aktenzeichen|Gesch(?:ä|ae)fts(?:zeichen|nummer|nr\.?)|Az\.?)\s*[:\.]?\s*"
    r"(\d{1,3}\s?[A-Z]{1,2}\s?\d{1,5}/\d{2,4}(?:\s+[A-Za-z]\b)?|\d{1,5}/\d{2,4})",
    re.IGNORECASE,
)

FILENAME_CASE_ID_PATTERNS = [
    re.compile(r"\b(ADV-\d{3,4}-[A-Z]{1,3})\b", re.IGNORECASE),
    re.compile(r"\b(AZ[-\s]?\d{2,4}[-\s]?\w{1,3})\b", re.IGNORECASE),
    re.compile(r"\b(CASE[-\s]?\d{3,4}[-\s]?\w{1,3})\b", re.IGNORECASE),
    # German Court ID: flexible spaces
    re.compile(r"\b(\d{1,3}\s?[A-Z]{1,2}\s?\d{1,5}/\d{2,4})\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,3}-[A-Z]{1,2}-\d{1,5}/\d{2,4})\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,5}/\d{2,4})\b"),
    re.compile(r"\b(REF-\d{3,4}-\d{1,3})\b", re.IGNORECASE),
    re.compile(r"\b(\d{4}-CV-\d{4,6})\b", re.IGNORECASE),
]


DatePresence = Literal["text", "birthdate", "absent"]


class ExtractionResult(TypedDict):
    value: str | None
    confidence: str


class DateExtractionResult(TypedDict):
    value: datetime | None
    confidence: str
    # Only the first date in the text or the file name's: a model date that
    # agrees with the file name may replace it.
    weak: bool


def extract_case_id(filename: str, content: str) -> ExtractionResult:
    """Extract case ID from filename and content."""
    value = None
    confidence = "low"

    # Anchor pass first: scan the full header region for Aktenzeichen/Geschäftszeichen.
    # Filename is excluded — anchor prose never appears there.
    anchor_match = ANCHOR_CASE_ID_PATTERN.search(content[:20000] if content else "")
    if anchor_match:
        return {
            "value": anchor_match.group(1).upper().replace(" ", "-"),
            "confidence": "high",
        }

    # Generic pass: keep the 5k window to avoid bare \d{1,5}/\d{2,4} false positives.
    text = content[:5000] if content else ""
    search_text = f"{filename} {text}"

    for pattern in CASE_ID_PATTERNS:
        match = pattern.search(search_text)
        if match:
            value = match.group(1).upper().replace(" ", "-")
            confidence = "high"
            break

    if not value:
        for pattern in FILENAME_CASE_ID_PATTERNS:
            match = pattern.search(filename)
            if match:
                value = match.group(1).upper().replace(" ", "-")
                confidence = "medium"
                break

    return {"value": value, "confidence": confidence}


def _parse_date_string(date_str: str) -> datetime | None:
    """Parse various date formats."""
    import re

    date_str = date_str.strip()

    patterns = [
        (r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})", "%d.%m.%Y"),
        (r"(\d{1,2})\.(\d{1,2})\.(\d{2,4})", "%d.%m.%y"),
        (r"(\d{4})-(\d{2})-(\d{2})", "%Y-%m-%d"),
        (r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})", None),
    ]

    for pattern, fmt in patterns:
        match = re.search(pattern, date_str)
        if match:
            groups = match.groups()
            if fmt:
                try:
                    return datetime.strptime(date_str[:10], fmt)
                except ValueError:
                    pass
            else:
                try:
                    day, month, year = int(groups[0]), int(groups[1]), int(groups[2])
                    if year < 100:
                        year += 2000
                    return datetime(year, month, day)
                except ValueError:
                    pass

    return None


_DATE_NUM = r"\d{1,2}\.\d{1,2}\.\d{2,4}"

_GERMAN_MONTHS = (
    "januar",
    "februar",
    "märz",
    "april",
    "mai",
    "juni",
    "juli",
    "august",
    "september",
    "oktober",
    "november",
    "dezember",
)

# Between an anchor word and its date: whitespace, colon and the markdown the
# OCR engines wrap labels in ("**Datum**  \n23.09.2026", "## Datum: ...").
_ANCHOR_GAP = r"[\s:*#_|]*"

# A date of birth in any form ``date_presence`` reads: numeric, ISO, written month.
_BIRTH_DATE = (
    r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}[.-]\d{1,2}[.-]\d{2,4}"
    rf"|\d{{1,2}}\.?\s*(?:{'|'.join(_GERMAN_MONTHS)})\s+\d{{4}})(?!\d)"
)
_BIRTH_LABEL = (
    r"(?:geburts-?\s?datum|geburtstag|geb\.?[-\s]{0,2}datum"
    r"|date\s+of\s+birth|birth\s?date)"
    # "Geburtsdatum des Kindes", "Geburtsdatum (Kind)"
    r"(?:[ \t]+de[sr][ \t]+\w+|[ \t]*\([^)\n]{0,20}\))?"
)

# A party's date of birth in the letter's parties block ("Hansen Björn, geboren am
# 12.09.1986") is never the date of the letter. Blanked before any date scan.
_BIRTHDATE_RE = re.compile(
    rf"\b(?:geboren|geb\.?|born)(?:{_ANCHOR_GAP}(?:am|on))?{_ANCHOR_GAP}{_BIRTH_DATE}"
    rf"|\bam\s+{_BIRTH_DATE}\s+geboren\b",
    re.IGNORECASE,
)
# A labelled birth date: "Geburtsdatum: <date>", or on forms the date first and
# the label after it ("06.09.1981 Geburtsdatum").
_LABELLED_BIRTHDATE_RE = re.compile(
    rf"(?P<before>(?<![\d.]){_BIRTH_DATE}[:|\s]*)?"
    rf"(?P<label>{_BIRTH_LABEL})"
    rf"(?P<after>{_ANCHOR_GAP}(?:am\s+)?{_BIRTH_DATE})?",
    re.IGNORECASE,
)


def _blank_labelled_birthdate(match: re.Match[str]) -> str:
    before, after = match.group("before"), match.group("after")
    if before is None and after is None:
        return match.group(0)
    if before:
        text, start = match.string, match.start()
        label_end = len(text[:start].rstrip(_LABEL_SEPARATORS))
        # "Datum: 03.02.2026 Geburtsdatum ..." says whose the date in front is.
        # With no value after the birth label the date may as well be its own
        # ("Datum:\n06.09.1981 Geburtsdatum"), so then only on the same line.
        label = re.split(r"[\n|:]", text[:label_end])[-1]
        if _DOCUMENT_DATE_LABEL_RE.search(_bare_label(label)) and (
            after or "\n" not in text[label_end:start]
        ):
            return before + " "
    # "Label: <date>" says which date is meant; a date in front of it is another
    # one. Without a colon either side could be the birth date: blank both, no
    # date is better than a wrong one. So does a line break between the date in
    # front and a label on whose line the date follows.
    if before and after and (":" in after or ("\n" in before and "\n" not in after)):
        return before + " "
    return " "


# A party line prints the birth date between name and address without a label:
# "Erika Muster, 06.09.1981, Musterweg 1". Two capitalised words, the date, then an
# address: a street-type suffix + number, a capitalised street name + number ("Am
# Markt 3") or a postcode; the name and the comma stay. Label-plus-number text
# ("Tel. 08171", "Az. 3 C", "Betrag 100") is no address: a token ending in a period
# or a label noun never starts one.
_PARTY_BIRTHDATE_RE = re.compile(
    r"([A-ZÄÖÜ][\wäöüß-]+[ \t]+[A-ZÄÖÜ][\wäöüß-]+[ \t]*,[ \t]*)"
    r"\d{1,2}\.\d{1,2}\.(\d{4})"
    r"(?=[ \t]*,[ \t]*(?:"
    r"(?i:[^\n,\d]{0,40}?(?:straße|strasse|str\.|weg|platz|allee|gasse|ring|damm|ufer|stieg|pfad))[ \t]*\d"
    r"|(?!(?i:(?:tel|telefon|fax|az|aktenzeichen|nr|betrag|summe|seite|rechnung|datum|konto)\b))"
    r"(?:(?:[A-ZÄÖÜ][\wäöüß-]*|(?i:am|im|an|auf|dem|der|zum|zur|vor|in|bei))[ \t]+){0,3}"
    r"[A-ZÄÖÜ][\wäöüß-]*[ \t]+\d{1,4}[a-z]?\b"
    r"|\d{5}\b))"
)


def _strip_birthdates(content: str) -> str:
    """Blank the dates of birth in ``content`` (labelled or in a party line)."""
    content = _LABELLED_BIRTHDATE_RE.sub(_blank_labelled_birthdate, content or "")
    content = _BIRTHDATE_RE.sub(" ", content)
    # A party is an adult: "Bad Homburg, 20.02.2021, Raum 12" is a closing line, not
    # a party line, however old the letter.
    latest_birth_year = datetime.now(UTC).year - 18

    def _blank(match: re.Match[str]) -> str:
        if int(match.group(2)) > latest_birth_year:
            return match.group(0)
        return match.group(1) + " "

    return _PARTY_BIRTHDATE_RE.sub(_blank, content)


def date_presence(day: datetime, content: str) -> DatePresence:
    """How ``content`` writes ``day`` (numeric, ISO or "23. September 2026"):
    "text", only as somebody's date of birth ("birthdate"), or not at all
    ("absent"). Used to tell a date the model read from one it made up.

    Numeric forms must stand alone: ``9.12.2026`` is not found inside
    ``29.12.2026``. A party's date of birth does not count, as in
    ``extract_issued_date``.
    """
    if _date_written(day, _strip_birthdates(content)):
        return "text"
    return "birthdate" if _date_written(day, content or "") else "absent"


def _date_written(day: datetime, content: str) -> bool:
    d, m, y = day.day, day.month, day.year
    text = content.lower()
    numeric = (
        rf"(?<![\d.]){d:02d}\.{m:02d}\.{y}(?!\d)",
        rf"(?<![\d.]){d}\.{m}\.{y}(?!\d)",
        rf"(?<![\d.]){d:02d}\.{m:02d}\.{y % 100:02d}(?!\d)",
        rf"(?<!\d){y}-{m:02d}-{d:02d}(?!\d)",
        rf"(?<![\d-]){d:02d}-{m:02d}-{y}(?![\d-])",
    )
    if any(re.search(pattern, text) for pattern in numeric):
        return True
    # Only now pay for collapsing whitespace ("23. September\n2026").
    text = re.sub(r"\s+", " ", text)
    return re.search(rf"\b{d}\.? ?{_GERMAN_MONTHS[m - 1]} {y}\b", text) is not None


# A decision or letter noun: "Beschluss", "Kostenfestsetzungsbeschluss", "Urteil", ...
_DECISION_NOUN = (
    r"\w*(?:beschluss(?:es)?|urteil(?:s)?|verfügung|schreiben|bescheid|entscheidung"
    r"|anordnung|verfahren)"
)
# "Beschluss vom 10.06.2026" alone on its line (markdown marks allowed): the
# document's own heading.
_OWN_HEADING_RE = re.compile(rf"^[\s#*_|>-]*{_DECISION_NOUN}[\s*_:]*$", re.IGNORECASE)
_DECISION_NOUN_RE = re.compile(rf"\b{_DECISION_NOUN}\b", re.IGNORECASE)
_CITATION_MARK_RE = re.compile(r"\bvgl\.|\bsiehe\b|\bsiehe auch\b", re.IGNORECASE)
# A file number right after the date: "- 1 BvR 2306/96", ", Az. 3 C 12/26".
_FILE_NUMBER_AFTER_RE = re.compile(
    r"^[\s,;:–-]*(?:Az\.?\s*)?\d{1,3}\s?[A-Za-zÄÖÜäöü]{1,5}\s?\d{1,5}\s?/\s?\d{2,4}"
)

_ANCHORED_DATE_PATTERNS = (
    rf"(?:eingegangen|eingereicht|erhalten|dated|received|received on){_ANCHOR_GAP}({_DATE_NUM})",
    # "Datum" as a word of its own, or a compound naming the document's date: not
    # "Geburtsdatum" or "Eintrittsdatum".
    rf"(?:(?<![^\W_])(?<!-)|Rechnungs|Bescheid|Ausstellungs|Druck)Datum"
    rf"{_ANCHOR_GAP}({_DATE_NUM})",
)
# "hat das Amtsgericht … am 10.06.2026 folgenden ## Kostenfestsetzungsbeschluss":
# the court names its own decision's date.
_AM_FOLGENDEN_RE = re.compile(
    rf"\bam{_ANCHOR_GAP}({_DATE_NUM}){_ANCHOR_GAP}(?:den\s+)?folgende[nr]?\s*[\s#*_]*{_DECISION_NOUN}",
    re.IGNORECASE,
)
_VOM_RE = re.compile(rf"\b(?:vom|from){_ANCHOR_GAP}({_DATE_NUM})", re.IGNORECASE)


# A file number before the date: "BVerfG, 1 BvR 2306/96 vom 27.10.1998", "Az. 3 C 12/26 vom".
_DOCKET = r"\d{1,3}\s?[A-Za-zÄÖÜäöü]{1,5}\s?\d{1,5}\s?/\s?\d{2,4}"
_FILE_NUMBER_BEFORE_RE = re.compile(rf"\b{_DOCKET}\b")
# A line that is only the document's own reference ("Az. 5 C 123/26 vom ...").
_OWN_REFERENCE_RE = re.compile(
    rf"^[\s#*_|>-]*(?:Az\.?|Aktenzeichen|Geschäftszeichen|Gz\.?)[\s*_:]*{_DOCKET}[\s*_]*$",
    re.IGNORECASE,
)


def _is_cited_vom(text: str, match: re.Match[str]) -> bool:
    """Whether a "vom <date>" names another decision instead of dating this one."""
    line_start = text.rfind("\n", 0, match.start()) + 1
    before = text[line_start : match.start()]
    if _OWN_HEADING_RE.match(before) or _OWN_REFERENCE_RE.match(before):
        return False  # the document's own heading or reference line
    if (
        _CITATION_MARK_RE.search(before)
        or _DECISION_NOUN_RE.search(before)
        or _FILE_NUMBER_BEFORE_RE.search(before)
    ):
        return True
    return bool(_FILE_NUMBER_AFTER_RE.match(text[match.end() : match.end() + 40]))


# A date right after a file number: "BVerfG, 1 BvR 2306/96, 27.10.1998". A file number
# the line opens with as its own label ("Az. 5 C 123/26, 10.06.2026") is not a citation;
# a label mid-sentence ("BVerfG, Az. 1 BvR 2306/96, 27.10.1998") is.
_DOCKET_THEN_END_RE = re.compile(
    rf"((?:Az\.?|Aktenzeichen|Geschäftszeichen|Gz\.?)[\s*_:]*)?{_DOCKET}[\s,;:–-]*$",
    re.IGNORECASE,
)


_LINE_PREFIX_RE = re.compile(r"^[\s#*_|>-]*$")


def _blank_cited_dates(line: str) -> str:
    """Blank the dates of a line that belong to a citation: any date after
    "vgl."/"siehe", a date directly followed by a file number and a date directly
    after an unlabelled file number. Other dates of the line (own reference, table
    cells, "Termin ...") stay."""
    mark = _CITATION_MARK_RE.search(line)
    mark_end = mark.end() if mark else len(line)

    def _sub(m: re.Match[str]) -> str:
        after = line[m.end() : m.end() + 40]
        if m.start() >= mark_end or _FILE_NUMBER_AFTER_RE.match(after):
            return " " * len(m.group(0))
        docket = _DOCKET_THEN_END_RE.search(line[: m.start()])
        own = (
            docket and docket.group(1) and _LINE_PREFIX_RE.match(line[: docket.start()])
        )
        if docket and not own:
            return " " * len(m.group(0))
        return m.group(0)

    return re.sub(_DATE_NUM, _sub, line)


# A date that is the value of a labelled field ("Label: <date>",
# "| Label: | <date> |", "| Label | <date> |"): the label is the text of its line or
# cell before the colon, or the table cell before it.
_DOCUMENT_DATE_LABEL_RE = re.compile(
    r"(?:(?<![^\W_])(?<!-)(?:datum|stand|(?:ausgestellt|erstellt|gedruckt|eingegangen"
    r"|eingereicht|erhalten|received)(?:\s+(?:am|on))?|dated)"
    r"|(?:rechnungs|bescheid|ausstellungs|druck)datum"
    r"|^[\s#*_>-]*date)[\s*_]*$",
    re.IGNORECASE,
)
# Markdown marks and a colon around a label, and a "(TT.MM.JJJJ)" format hint.
_LABEL_MARKS = " \t\xa0*_#:"
_FORMAT_HINT_RE = re.compile(r"\([TMJDY ./-]+\)$", re.IGNORECASE)


def _bare_label(label: str) -> str:
    return _FORMAT_HINT_RE.sub("", label.rstrip(_LABEL_MARKS)).rstrip(_LABEL_MARKS)


# The "|---|:--:|" line under a table's header row.
_TABLE_RULE_RE = re.compile(r"^[\s|:-]*-[\s|:-]*$")
# What may stand between a label and its value.
_LABEL_SEPARATORS = " \t\r\n\xa0:*#_|"


def _field_label(text: str, start: int) -> str | None:
    """The label of the field whose value begins at ``start``; ``None`` when the
    date there is not written as a field's value."""
    before = text[:start].rstrip(" \t\r\n\xa0*#_|")
    if before.endswith(":"):
        return re.split(r"[\n|:]", before[:-1])[-1]
    # A markdown table row without colons: "| Label | <date> |", on one line.
    cell_end = text[:start].rstrip(" \t\xa0*#_")
    line = cell_end[cell_end.rfind("\n") + 1 :].lstrip()
    if not (line.startswith("|") and line.endswith("|")):
        return None
    label = line[:-1].split("|")[-1]
    # A cell with a number is a value of its own (a reference, "Az. 5 C 1/26").
    if any(char.isdigit() for char in label):
        return None
    return label if any(char.isalpha() for char in label) else None


def _column_header(text: str, start: int) -> str:
    """The header cell of the markdown table column that ``start`` is in, or ""."""
    lines = text[:start].split("\n")
    if not lines[-1].lstrip().startswith("|"):
        return ""
    column = lines[-1].count("|") - 1
    first = len(lines) - 1
    while first and lines[first - 1].lstrip().startswith("|"):
        first -= 1
    table = lines[first:-1]
    if column < 0 or len(table) < 2 or not _TABLE_RULE_RE.match(table[1]):
        return ""
    cells = table[0].strip().strip("|").split("|")
    return cells[column] if column < len(cells) else ""


def _is_other_field_value(text: str, start: int) -> bool:
    """Whether the date at ``start`` belongs to a field that does not date the
    document ("Beginn der Beschäftigung: 01.03.2015")."""
    label = _field_label(text, start)
    if label is not None and _DOCUMENT_DATE_LABEL_RE.search(_bare_label(label)):
        return False
    # "| Ort | Datum |" over its values: the column says what the date is, also for
    # a first cell or one after a number, which have no label of their own.
    header = _bare_label(_column_header(text, start))
    if header:
        return not _DOCUMENT_DATE_LABEL_RE.search(header)
    return label is not None


def _filename_date(filename: str) -> datetime | None:
    """The date a file name carries (ISO, or day-month-year with _ . -)."""
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", filename)
    if match:
        try:
            return datetime(
                int(match.group(1)),
                int(match.group(2)),
                int(match.group(3)),
                tzinfo=UTC,
            )
        except ValueError:
            pass
    match = re.search(
        r"(?<!\d)(?:(\d{1,2})[_.-](\d{1,2})[_.-](\d{4})|(\d{2})[_.-](\d{2})[_.-](\d{2}))(?!\d)",
        filename,
    )
    if match:
        day, month, year = map(
            int, match.groups()[:3] if match[3] else match.groups()[3:]
        )
        if year < 100:
            year += 2000 if year < 50 else 1900
        try:
            return datetime(year, month, day, tzinfo=UTC)
        except ValueError:
            pass
    return None


def plausible_filename_date(filename: str) -> datetime | None:
    """The file name's date when it could be a letter date (not before 1990, not
    after next year)."""
    found = _filename_date(filename or "")
    if found is not None and 1990 <= found.year <= datetime.now(UTC).year + 1:
        return found
    return None


def _utc_date(raw: str) -> datetime | None:
    parsed = _parse_date_string(raw)
    if parsed is None:
        return None
    if parsed.year < 100:
        parsed = parsed.replace(year=parsed.year + 2000)
    return parsed.replace(tzinfo=UTC)


def extract_issued_date(content: str, filename: str) -> DateExtractionResult:
    """Extract the date on the document itself (Datum:, Date: header, Bescheiddatum).

    ``weak`` marks a date that is only the first date in the text or the file
    name's: the METADATA stage lets a model date that agrees with the file name
    replace it.
    """
    value = None
    confidence = "low"
    weak = False

    content = _strip_birthdates(content)
    text = content[:5000]
    filename = filename or ""

    # Specific patterns — highest priority first; broad first-date scan is last resort.
    candidates: list[str] = []
    for pattern in _ANCHORED_DATE_PATTERNS:
        found = re.search(pattern, text, re.IGNORECASE)
        if found:
            candidates.append(found.group(1))
    own = _AM_FOLGENDEN_RE.search(text)
    if own:
        candidates.append(own.group(1))
    # Cited dates are blanked so the last-resort scan cannot pick them up again.
    masked = text
    own_vom_found = False
    for match in _VOM_RE.finditer(text):
        if _is_cited_vom(text, match):
            start, end = match.span(1)
            masked = masked[:start] + " " * (end - start) + masked[end:]
        elif not own_vom_found:
            candidates.append(match.group(1))
            own_vom_found = True

    # A citation ("vgl.", a date followed by a file number) dates another decision.
    masked = "\n".join(_blank_cited_dates(line) for line in masked.split("\n"))

    for raw in candidates:
        value = _utc_date(raw)
        if value:
            confidence = "medium"
            break

    # City+date closing line in document tail (e.g. "Ingolstadt, 07.08.2025").
    # Searched before the broad head-scan so Ladungsschreiben return the letter
    # date (footer) instead of the hearing date (top table).
    if not value:
        tail = content[-2000:]
        city_match = re.search(
            rf"[A-ZÄÖÜ][a-zäöü]{{2,}},\s*(?:den\s+)?({_DATE_NUM})",
            tail,
        )
        if city_match:
            value = _utc_date(city_match.group(1))
            if value:
                confidence = "medium"

    # Broad first-date fallback — grabs first date in document head, last resort.
    # A file name with a plausible date beats it: the first date of a letter is
    # often a cited decision.
    if not value:
        first = next(
            (
                found
                for found in re.finditer(rf"({_DATE_NUM})", masked)
                if not _is_other_field_value(masked, found.start())
            ),
            None,
        )
        if first:
            value = _utc_date(first.group(1))
            if value:
                confidence = "medium"
                weak = True
                from_name = plausible_filename_date(filename)
                if from_name is not None:
                    value = from_name
                    confidence = "low"

    if not value:
        value = plausible_filename_date(filename)
        if value:
            confidence = "low"
            weak = True

    return {"value": value, "confidence": confidence, "weak": weak}


def issued_date_is_weak(content: str, filename: str, current: datetime | None) -> bool:
    """Whether ``current`` is a date only a weak source gives: the first date in
    the text (no anchor, no closing line) or the file name's."""
    if current is None:
        return False
    from_name = plausible_filename_date(filename)
    if from_name is not None and from_name.date() == current.date():
        return True
    from_text = extract_issued_date(content, "")
    text_date = from_text["value"]
    return bool(
        from_text["weak"]
        and text_date is not None
        and text_date.date() == current.date()
    )


_LETTERHEAD_RE = re.compile(
    r"^.{0,120}?(?<![^\W_])("
    r"Amtsgericht|Landgericht|Oberlandesgericht|Bundesgerichtshof|"
    r"Verwaltungsgericht|Finanzgericht|Sozialgericht|Arbeitsgericht|"
    r"Rechtsanw(?:alt|ältin|älte)|Kanzlei|Notar(?:iat)?"
    r")(?![^\W_]).*$",
    re.MULTILINE | re.IGNORECASE,
)


_COURT_LEVEL_PREFIXES = (
    ("oberlandesgericht", ProceedingCourtLevel.OLG),
    ("bundesgerichtshof", ProceedingCourtLevel.BGH),
    ("landgericht", ProceedingCourtLevel.LG),
    ("amtsgericht", ProceedingCourtLevel.AG),
)


def infer_court_level(court_name: str | None) -> ProceedingCourtLevel | None:
    """Infer court level from a German court name string via prefix matching."""
    if not court_name:
        return None
    name = court_name.strip().lower()
    for prefix, level in _COURT_LEVEL_PREFIXES:
        if name.startswith(prefix) or f" {prefix}" in name:
            return level
    return None


# An addressee header ("An", "An:", "An das …", "An Amtsgericht …", "An Herrn …"), not
# prose that starts with "An der …" or "An dieser …" (lowercase word after "An").
_RECIPIENT_LINE_RE = re.compile(
    r"^[#*_>\s]*An(?:[\s*_]*:|[\s*_]*$"
    r"|[\s*_]+(?:das|den|die|dem)\b.{0,80}$"
    r"|[\s*_]+(?:Herrn?|Frau|Amtsgericht|Landgericht|Oberlandesgericht|Bundesgerichtshof|"
    r"Verwaltungsgericht|Finanzgericht|Sozialgericht|Arbeitsgericht|"
    r"Rechtsanw(?:alt|ältin|älte)|Kanzlei|Notar(?:iat)?)\b[^\n]{0,80}$)",
    re.IGNORECASE,
)
_VON_HEADER_RE = re.compile(
    r"^[ \t>*_#]*von[ \t*_#]*:[ \t*_]*([^\n\r]+)", re.IGNORECASE | re.MULTILINE
)
_SENDER_MARKUP_RE = re.compile(r"\*+|_{2,}|`+|(?<!\w)_+|_+(?!\w)")
_HAS_WORD_RE = re.compile(r"[^\W\d_]{2,}")


def _clean_sender(raw: str) -> str | None:
    """Drop inline markdown markers; None unless a word of letters is left."""
    value = _SENDER_MARKUP_RE.sub("", raw)
    value = re.sub(r"^[#>\s]+|[#>\s\-–—]+$", "", value)
    value = re.sub(r"\s+", " ", value)[:120]
    return value if _HAS_WORD_RE.search(value) else None


def _letterhead(text: str) -> str | None:
    """First court or firm line outside the recipient block ("An …" and the line after)."""
    skip_next = False
    for line in text.splitlines():
        if skip_next:
            if line.strip():  # blank lines between "An" and the addressee keep the skip
                skip_next = False
            continue
        if _RECIPIENT_LINE_RE.match(line):
            skip_next = True
            continue
        match = _LETTERHEAD_RE.match(line)
        if match:
            # Start at the name: a page number or "An" before it is not the sender.
            value = _clean_sender(line[match.start(1) :])
            if value:
                return value
    return None


def extract_sender(content: str) -> ExtractionResult:
    """Extract sender from email content or document letterhead."""
    value = None
    confidence = "low"

    # OCR image descriptions ("![Stamp of the Amtsgericht …]()") are not page text.
    content = strip_image_lines(content) if content else ""
    text = content[:3000]

    # Email patterns — highest confidence
    patterns = [
        r"(?:from|absender|sender)[\s:]*([^\n\r<>]+@[^\n\r<>]+)",
        r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})",
        r"<([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})>",
    ]

    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            value = match.group(1).strip().lower()
            confidence = "high"
            break

    # Letterhead fallback for paper documents (no email address present)
    if not value:
        value = _letterhead(content[:1500])
        if value:
            confidence = "medium"

    # A labelled header line ("Von: …"), never the word "von" in prose.
    if not value:
        match = _VON_HEADER_RE.search(text)
        if match and "@" not in match.group(1):
            value = _clean_sender(match.group(1))

    return {"value": value, "confidence": confidence if value else "low"}


def _parse_candidate_date(raw_value: str) -> datetime | None:
    """Parse date from cost candidate."""
    return _parse_date_string(raw_value)


# Provenance for a field read from the mail headers (an email-body document's
# From and Date). Like "user_set" it is not the body-text extractors' to redo.
EMAIL_HEADER_CONFIDENCE = "email_header"
# The court's delivery timestamp from a beA/court manifest, as an attachment's
# received date.
BEA_MANIFEST_CONFIDENCE = "bea_manifest"

# Compiled once — used for subject-line case matching at email ingest time.
_SUBJECT_AZ_COURT_RE = re.compile(
    r"\b(\d{1,3}\s?[A-Z]{1,2}\s?\d{1,5}/\d{2,4})\b", re.IGNORECASE
)
# Internal IDs are purely numeric: digits / digits (no embedded letters).
# Anchored to the very start of the subject so we don't pick up year-like tokens.
_SUBJECT_INTERNAL_ID_RE = re.compile(r"^\s*(\d{1,6}/\d{2,4})\b")


def extract_internal_id_from_subject(subject: str) -> str | None:
    """Return the lawyer internal reference (e.g. '8372/25') from an email subject.

    Matches a purely numeric NNN/YY token at the start of the subject — the
    conventional German law-firm file number format.  Returns None when no
    leading token is found.
    """
    m = _SUBJECT_INTERNAL_ID_RE.match(strip_reply_prefix(subject))
    if not m:
        return None
    return m.group(1).replace("/", "-")


_SUBJECT_REPLY_PREFIX_RE = re.compile(
    r"^\s*(?:(?:aw|wg|re|fw|fwd)\s*:\s*)+", re.IGNORECASE
)


def strip_reply_prefix(subject: str) -> str:
    """The subject without its leading AW:/WG:/RE:/FW: chain."""
    return _SUBJECT_REPLY_PREFIX_RE.sub("", subject)


def extract_subject_topic(subject: str) -> str | None:
    """The descriptive part of a subject once its case references are removed.

    "AW: 9418/26 - Hansen ./. Liu - wg. Sorge - 003 F 1221/26" -> "Hansen ./. Liu - wg. Sorge".
    Returns None when only references remain.
    """
    text = _SUBJECT_INTERNAL_ID_RE.sub("", strip_reply_prefix(subject))
    text = _SUBJECT_AZ_COURT_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" -–—:,;")
    return text or None


# Strict canonical AZ pattern: "N+ L{1-3} N+/N+ [L{1-3}]?"
_AZ_CANONICAL_RE = re.compile(r"^\d+\s[A-Z]{1,3}\s\d+/\d+(?:\s[A-Z]{1,3})?$")


def normalize_az_court(value: str | None) -> str | None:
    """Canonicalise a court Aktenzeichen for equality comparison.

    Strips parenthetical annotations, converts dashes around digit/letter
    boundaries to spaces, inserts missing space between digit and letter,
    strips leading zeros from the initial numeric segment, normalises
    whitespace and slash, uppercases, then validates against the canonical
    AZ format. Returns None for garbage inputs (concatenated AZs, law firm
    names, schema fragments, etc.).

    "003 F 951/25"  → "3 F 951/25"
    "003F 951/25"   → "3 F 951/25"
    "22-T-342/26"   → "22 T 342/26"
    "26 UF 288/ 26 E" → "26 UF 288/26 E"
    "26 UF 288/26e" → "26 UF 288/26 E"
    "26 UF 288/26 E (ELTERL. SORGE)" → "26 UF 288/26 E"
    "26 UF 288/26 E 003 F 951/25 AG INGOLSTADT" → None  (concatenated)
    "Funk, Haidl & Partner" → None  (not an AZ)
    "8372/25" → None  (internal ID, not an AZ)
    """
    if not value:
        return None
    # Strip parenthetical annotations
    cleaned = re.sub(r"\s*\([^)]*\)\s*", "", value)
    # Convert dashes around digit/letter boundaries to spaces
    cleaned = re.sub(r"(\d)\s*-\s*([A-Za-z])", r"\1 \2", cleaned)
    cleaned = re.sub(r"([A-Za-z])\s*-\s*(\d)", r"\1 \2", cleaned)
    # Insert space at digit→letter boundary (e.g. "003F" → "003 F")
    cleaned = re.sub(r"(\d)([A-Za-z])", r"\1 \2", cleaned)
    # Insert space at letter→digit boundary (e.g. "UF288" → "UF 288")
    cleaned = re.sub(r"([A-Za-z])(\d)", r"\1 \2", cleaned)
    # Collapse whitespace and normalise slash
    cleaned = re.sub(r"\s+", " ", cleaned.strip())
    cleaned = re.sub(r"\s*/\s*", "/", cleaned)
    # Re-check for digit→letter boundary after slash normalization (e.g. "26/e" -> "26/E" -> "26 E")
    # Actually "288/26E" -> "288/26 E" is already handled by the (\d)([A-Za-z]) rule.
    result = cleaned.upper()
    # Strip leading zeros from the initial numeric segment only
    result = re.sub(r"^0+(\d)", r"\1", result)
    # Validate — reject anything that doesn't look like a real AZ
    if not _AZ_CANONICAL_RE.match(result):
        return None
    return result


def canonical_az_court(typed: str | None) -> str | None:
    """A user-typed Aktenzeichen, stored the way extraction writes it.

    Matching is exact, so "003 F 2022/23" must become "3 F 2022/23". Numbers
    outside the standard shape (e.g. "1 DR II 1030/26") are kept as typed
    rather than rejected; blank input is None.
    """
    stripped = (typed or "").strip()
    return normalize_az_court(stripped) or stripped or None


def infer_case_type_from_az(az: str) -> CaseType | None:
    """Infer CaseType from a canonical court Aktenzeichen.

    Requires canonical form as produced by normalize_az_court() — uppercased,
    leading-zero-stripped, space-normalised.  Returns None when no mapping exists
    (unknown letter codes), preventing false positives.

    Family rule: any letter segment containing "F" maps to FAMILY.
    This covers F, UF, WF, SF, VF, EF and OLG variants conservatively.

    Examples:
        "3 F 426/25"    → FAMILY
        "26 UF 288/26"  → FAMILY
        "12 O 345/25"   → CIVIL
        "22 T 342/26"   → None  (unknown)
    """
    m = re.match(r"^\d+\s([A-Z]{1,3})\s\d+/\d+", az)
    if not m:
        return None
    code = m.group(1)  # already uppercase from normalize_az_court

    if "F" in code:
        return CaseType.FAMILY
    if code == "VG":
        return CaseType.ADMINISTRATIVE
    if code in ("CS", "KLS", "DS"):  # Cs/KLs/Ds after normalize_az_court .upper()
        return CaseType.CRIMINAL
    if code in ("O", "U"):
        return CaseType.CIVIL
    return None


def extract_az_court_from_subject(subject: str) -> str | None:
    """Return the court Aktenzeichen (e.g. '003 F 426/25') from an email subject.

    Searches anywhere in the subject — court AZ often appears after a dash or
    later in the subject line.  Returns None when no AZ is found.
    """
    m = _SUBJECT_AZ_COURT_RE.search(subject)
    return normalize_az_court(m.group(1)) if m else None


# "Unser Zeichen" / "Unser Az." is the standard German heading for a law firm's own
# internal file number. "Geschäftsnummer" is also used by some courts for their
# internal tracking number (distinct from Aktenzeichen), so we include it.
_INTERNAL_ID_ANCHOR_RE = re.compile(
    r"(?:Unser\s+(?:Zeichen|Az\.?)|Gesch(?:ä|ae)ftsnummer)\s*[:\.]?\s*"
    r"(\d{1,6}/\d{2,4})",
    re.IGNORECASE,
)


# The lawyer's file number as the prompt defines it ("1234/25"): digits, a
# separator, a two- to four-digit year, at the start of the value. Firm
# references carry trailing department/clerk codes ("8441/25 L02 RS D4/2247-25");
# only the leading number identifies the matter.
_LAWYER_REF_RE = re.compile(
    r"^\s*(?:(?:unser\s+zeichen|aktenzeichen|geschäftszeichen|az\.?|gz\.?)\s*:?\s*)?"
    r"(\d{1,6})\s*[/-]\s*(\d{2,4})(?!\d)",
    re.IGNORECASE,
)


_NOTE_INTERNAL_ID_RE = re.compile(r"\b\d{1,6}\s*[/-]\s*\d{2,4}\b")

# AZ as it appears in a validation note: the subject pattern plus the register
# suffix that is part of the number ("3 F 1221/26 eA" is not "3 F 1221/26").
# The suffix is a case-sensitive whitelist so prose after the number ("… 26 an
# das Gericht", "… 26 beA") is never swallowed. Kept out of the shared subject
# regex, which deliberately stops at the year.
_NOTE_AZ_RE = re.compile(
    r"\b(\d{1,3}\s?[A-Z]{1,2}\s?\d{1,5}/\d{2,4}(?-i:\s?(?:eA|EA|e|E|B))?)\b",
    re.IGNORECASE,
)


def reference_format_only(note: str) -> bool:
    """True when ``note`` only differs in how one reference is written.

    A "contradiction" such as ``Hint '3 F 1221/26' vs document '003 F 1221/26'``
    names the same Aktenzeichen twice: every AZ (or internal id) token in it
    normalises to a single value, so nothing substantive is in dispute.
    """
    az_tokens = [m.group(1) for m in _NOTE_AZ_RE.finditer(note)]
    # Mask the AZ spans so their "1221/26" tails aren't read as internal ids.
    rest = _NOTE_AZ_RE.sub(" ", note)
    id_tokens = _NOTE_INTERNAL_ID_RE.findall(rest)

    collapsed = False
    for tokens, normalize in (
        (az_tokens, normalize_az_court),
        (id_tokens, normalize_internal_id),
    ):
        if not tokens:
            continue
        values = {normalize(t) or t.strip().upper() for t in tokens}
        if len(values) != 1:
            return False
        collapsed = collapsed or len(tokens) > 1
    return collapsed


def normalize_internal_id(raw: object) -> str | None:
    """Canonical Case.id candidate from an AI-extracted ``internal_id``.

    A value that already is a valid Case.id (``8441/25``, ``8441-25-A``,
    ``ADV-024-A``) is kept as-is; a firm reference with trailing department or
    clerk codes (``"8441/25 L02 RS D4/2247-25"``) is cut to its leading file
    number (``"8441-25"``). Anything else (a bare 12-digit number, prose) is
    ``None``, so it can never create a draft case.
    """
    # Imported here: app.core.validators -> app.models.enums -> app.models ->
    # (database) -> app.core.validators, so a module-level import makes this
    # module unimportable on its own.
    from app.core.validators import CASE_ID_PATTERN, normalize_case_id

    if not raw or not isinstance(raw, str):
        return None
    candidate = normalize_case_id(raw)
    if candidate and CASE_ID_PATTERN.match(candidate):
        return candidate
    match = _LAWYER_REF_RE.match(raw)
    return f"{match.group(1)}-{match.group(2)}" if match else None


def extract_internal_id(content: str) -> ExtractionResult:
    """Extract the lawyer's internal file reference (e.g. '8124/25') from body text.

    Uses "Unser Zeichen" / "Unser Az." anchors — the standard German heading for a
    law firm's own reference number. Returns ExtractionResult for shape parity with
    the other extractors.
    """
    text = content[:20000] if content else ""
    match = _INTERNAL_ID_ANCHOR_RE.search(text)
    if match:
        return {"value": match.group(1).replace("/", "-"), "confidence": "high"}
    return {"value": None, "confidence": "low"}
