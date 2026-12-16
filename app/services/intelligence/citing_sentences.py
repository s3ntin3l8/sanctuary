"""The sentences of a document that can cite another one, and the check that a
quote really comes from the document.

The relationship detector cannot send a whole document, so it sends the sentences
that carry a date, a file number or a word such as "Schreiben vom" or "Anlage".
They are cut from the text without rewording (only whitespace is collapsed), so a
quote the model copies from them is found again by ``quote_occurs``.
"""

import re

# Upper bound on the citing sentences sent with one detection request.
CITING_SENTENCES_MAX_CHARS = 4000

_PAGE_MARK = re.compile(r"(?m)^--- PAGE \d+ ---$")

_MONTHS = (
    "Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November|Dezember"
)
_DATE = (
    r"(?:\d{1,2}\.\s?\d{1,2}\.(?:\s?\d{4}|\s?\d{2})?(?!\d)"
    rf"|\d{{1,2}}\.\s?(?:{_MONTHS})(?:\s\d{{4}})?"
    r"|\d{4}-\d{2}-\d{2})"
)

_CITING_RE = re.compile(
    rf"(?<![\d.]){_DATE}"
    # Court file number ("003 F 426/25") or firm reference ("8372/25").
    r"|\b\d{1,4}\s?[A-Z]{1,3}\s?\d{1,6}/\d{2,4}\b"
    r"|(?<![\d/])\d{2,6}/\d{2}(?![\d/])"
    r"|(?i:\b(?:Schriftsatz|Beschluss|Verfügung|Schreiben|Urteil|Antrag)(?:es|s)?\s+vom\b)"
    r"|(?i:\bbezug|\bAnlage|\bAz\.|\bAktenzeichen)"
)

# The document's own date line: a date alone, or after a place ("Hamburg, den …").
_DATE_LINE_RE = re.compile(
    rf"^(?:(?:Datum\s*:?|[A-ZÄÖÜ][\wäöüß. -]{{1,30}},)\s*)?(?:(?:den|am)\s+)?{_DATE}$"
)
# One part of a reference value: it carries a digit, or is a short register code.
# The quantifiers are possessive: document text is untrusted, and a backtracking
# repetition over a long run of digits would hang the worker.
_VALUE_TOKEN = r"(?:(?=[\w./-]*?\d)[\w./-]++|(?-i:[A-Z]{1,3})\b)"
# Letterhead and reference block: a label followed by nothing but its value.
_LETTERHEAD_LINE_RE = re.compile(
    r"^(?:(?:Aktenzeichen|Az\.?|Geschäftsnummer|Geschäfts-?Nr\.?|Geschäftszeichen"
    r"|Unser Zeichen|Ihr Zeichen|Mein Zeichen)(?:\s*\([^)]*\))?\s*:?"
    # Numbers and short register letters only: prose after the label is body text.
    rf"(?:\s*+{_VALUE_TOKEN})*+"
    # A contact line: the label is followed by ":" or a number, never by "vom".
    r"|(?:Telefon|Telefax|Tel\.|Fax|Durchwahl|E-?Mail|Internet|IBAN|BIC)"
    r"\s*(?::|\+?\(?\d).*"
    r"|\d{1,4}\s?[A-Z]{1,3}\s?\d{1,6}/\d{2,4}(?:\s[A-Za-z]{1,3})?)$",
    re.IGNORECASE,
)
# A value on its own line, below its label.
_VALUE_LINE_RE = re.compile(rf"^(?:\s*+{_VALUE_TOKEN})++$", re.IGNORECASE)
# A line ending like this continues into the next one, so a date there belongs to
# a sentence and is not a date line.
_AWAITS_DATE_RE = re.compile(r"\b(?:vom|am|bis|zum|seit|ab|den)$", re.IGNORECASE)

# A full stop followed by something that can open a sentence.
_BOUNDARY_RE = re.compile(r"[.!?][\"“”')\]]?\s+(?=[\"„“(\[]?[A-ZÄÖÜ0-9])")
# What follows the full stop of an ordinal or of a spaced date ("3. Mai", "3. 5. 2025").
_AFTER_ORDINAL_RE = re.compile(rf"(?:{_MONTHS})\b|\d{{4}}\b|\d{{1,2}}\.\s?\d{{2}}")
_ABBREVIATIONS = frozenset(
    [
        "abs",
        "anl",
        "art",
        "az",
        "beschl",
        "bl",
        "bzw",
        "ca",
        "dr",
        "evtl",
        "ff",
        "gem",
        "ggf",
        "hr",
        "fr",
        "inkl",
        "lit",
        "nr",
        "prof",
        "ra",
        "rin",
        "sog",
        "str",
        "tel",
        "urt",
        "usw",
        "vgl",
        "ziff",
        "zzgl",
    ]
)


def _ends_in_abbreviation(text: str, rest: str) -> bool:
    """True when the full stop closing ``text``, followed by ``rest``, is not the
    end of a sentence."""
    if not text.endswith("."):
        return False
    word = text[:-1].rsplit(" ", 1)[-1].lstrip('(["„')
    # Ordinals before a month ("3. Mai"); "Anlage 3." ends its sentence.
    if word.isdigit() and len(word) <= 2:
        return bool(_AFTER_ORDINAL_RE.match(rest))
    # Single letters and dotted forms ("z.B.", "i.S.d.").
    if len(word) <= 1 or re.search(r"\.[A-Za-zÄÖÜäöü]", word):
        return True
    return word.casefold() in _ABBREVIATIONS


def _split_sentences(block: str) -> list[str]:
    sentences: list[str] = []
    start = 0
    for match in _BOUNDARY_RE.finditer(block):
        end = match.start() + len(match.group().rstrip())
        if _ends_in_abbreviation(block[start:end], block[match.end() :]):
            continue
        sentences.append(block[start:end])
        start = match.end()
    sentences.append(block[start:])
    return [s.strip() for s in sentences if s.strip()]


def _blocks(text: str) -> list[str]:
    """Paragraphs with whitespace collapsed, date line and letterhead left out."""
    blocks: list[str] = []
    lines: list[str] = []
    # Set below a label without a value: its value follows on a line of its own.
    awaiting_value = False

    def _flush() -> None:
        # A date line or reference wrapped mid-date only shows once rejoined.
        bare = " ".join(line.strip("#*_| ") for line in lines)
        if lines and not (_DATE_LINE_RE.match(bare) or _LETTERHEAD_LINE_RE.match(bare)):
            blocks.append(" ".join(lines))
        lines.clear()

    for raw in text.splitlines():
        line = " ".join(raw.split())
        # Markdown edges are ignored to classify a line but kept in the output:
        # a quote across two lines must still match the text.
        bare = line.strip("#*_| ")
        if not bare:
            _flush()
            continue
        continues = bool(lines) and bool(
            _AWAITS_DATE_RE.search(lines[-1].rstrip("#*_| "))
        )
        if awaiting_value and _VALUE_LINE_RE.match(bare):
            continue
        awaiting_value = False
        # "Hamburg, den" / "12. März 2025": a date line wrapped over two lines.
        if continues and _DATE_LINE_RE.match(f"{lines[-1].strip('#*_| ')} {bare}"):
            lines.pop()
            _flush()
            continue
        if not continues and (
            _DATE_LINE_RE.match(bare) or _LETTERHEAD_LINE_RE.match(bare)
        ):
            awaiting_value = bool(_LETTERHEAD_LINE_RE.match(bare)) and not any(
                c.isdigit() for c in bare
            )
            _flush()
            continue
        lines.append(line)
    _flush()
    return blocks


def collect_citing_sentences(
    content: str | None, max_chars: int = CITING_SENTENCES_MAX_CHARS
) -> str:
    """The citing sentences of ``content`` in document order, one per line, at
    most ``max_chars`` long."""
    if not content:
        return ""
    found: list[str] = []
    seen: set[str] = set()
    used = 0
    for block in _blocks(_PAGE_MARK.sub("", content)):
        for sentence in _split_sentences(block):
            if sentence in seen or not _CITING_RE.search(sentence):
                continue
            seen.add(sentence)
            # A sentence longer than the whole budget keeps its beginning, which
            # is still a literal copy of the text.
            sentence = sentence[:max_chars]
            if used + len(sentence) + 1 > max_chars + 1:
                continue
            found.append(sentence)
            used += len(sentence) + 1
    return "\n".join(found)


def _flatten(text: str) -> str:
    return " ".join(_PAGE_MARK.sub("", text).split()).casefold()


def quote_occurs(quote: str | None, content: str | None) -> bool:
    """True when ``quote`` is copied from ``content``, ignoring whitespace and case."""
    needle = _flatten(quote or "")
    return bool(needle) and needle in _flatten(content or "")
