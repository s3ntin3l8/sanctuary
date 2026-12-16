"""Regressions from a real Gmail-history ingest (docs 5, 64, 100 and the
fragmented 8441/25 case): fixtures are the strings the pipeline actually saw."""

from datetime import UTC, datetime

import pytest

from app.models.database import Case
from app.services.ai_summary import enrich_document_with_ai
from app.services.ingestion.extractors import (
    date_presence,
    extract_issued_date,
    extract_sender,
    normalize_internal_id,
)


def date_in_text(day, content):
    return date_presence(day, content) == "text"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("8441/25", "8441-25"),
        ("8441-25", "8441-25"),
        ("8441/25 L02 RS D4/2247-25", "8441-25"),  # firm's full Gz.
        ("8441-25 L02 RS D4-1811-26", "8441-25"),
        ("9418/26 L02 RS D4/2584-26", "9418-26"),
        ("ADV-024-A", "ADV-024-A"),  # an already-canonical Case.id survives
        ("8441-25-A", "8441-25-A"),  # ...including a numeric one with a suffix
        ("888520392705", None),  # a phone/ID number, not a file reference
        ("Unser Zeichen: 8441/25", "8441-25"),  # a prefixed answer
        ("Az. 9418/26 L02", "9418-26"),
        ("Aktenzeichen unbekannt", None),
        ("", None),
        (None, None),
        (8441, None),
    ],
)
def test_normalize_internal_id(raw, expected):
    assert normalize_internal_id(raw) == expected


@pytest.mark.unit
def test_date_anchor_tolerates_chandra_bold_labels():
    # doc 5: the label is bold and the date sits on the next line
    content = "**Datum**  \n23.09.2026\n\nIn der Familiensache"
    result = extract_issued_date(content, "x.pdf")
    assert result["value"] == datetime(2026, 9, 23, tzinfo=UTC)


@pytest.mark.unit
def test_birth_dates_are_never_the_letter_date():
    # doc 100: the parties block precedes the decision date
    content = (
        "Hansen Björn, geboren am 12.09.1986, Hauptstraße 23 b\n"
        "Liu Yingying, geboren am 06.09.1981, Schlossgasse 1 e\n\n"
        "Beschluss\n\nIngolstadt, 28.07.2026\n"
    )
    result = extract_issued_date(content, "x.pdf")
    assert result["value"] == datetime(2026, 7, 28, tzinfo=UTC)


@pytest.mark.unit
def test_birth_date_printed_before_its_label_is_not_the_letter_date():
    # doc 8, a Prozesskostenhilfe form: the table cell reads "06.09.1981 Geburtsdatum"
    content = (
        "| Yingying Liu Name | arbeitslos Beruf | 06.09.1981 Geburtsdatum | "
        "Scheidung Familienstand |\n"
    )
    assert extract_issued_date(content, "scan.pdf")["value"] is None


@pytest.mark.unit
def test_sender_letterhead_loses_markdown_heading_markers():
    result = extract_sender("## Landgericht Ingolstadt\n\nAz. 22 T 342/26")
    assert result["value"] == "Landgericht Ingolstadt"
    result = extract_sender("> **Landgericht Ingolstadt** >\n\nAz. 22 T 342/26")
    assert result["value"] == "Landgericht Ingolstadt"
    result = extract_sender("**Landgericht Ingolstadt** –\n\nAz. 22 T 342/26")
    assert result["value"] == "Landgericht Ingolstadt"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("day", "content", "expected"),
    [
        (datetime(2026, 9, 23), "Datum 23.09.2026", True),
        (datetime(2026, 9, 3), "vom 3.9.2026", True),
        (datetime(2026, 9, 23), "Ingolstadt, den 23. September 2026", True),
        (datetime(2026, 9, 23), "eingegangen 2026-09-23", True),
        (datetime(2025, 9, 23), "Datum 23.09.2026", False),
        (datetime(2026, 9, 23), "23. September\n2026", True),
        # a date must stand alone: these only share digits with the real one
        (datetime(2026, 12, 9), "Datum 29.12.2026", False),
        (datetime(2026, 12, 9), "Datum 19.12.2026", False),
        (datetime(2026, 12, 9), "Datum 9.12.20261", False),
        (datetime(2026, 12, 9), "Stand: 9.12.2026.", True),
        # a birth date in the parties block is not a letter date
        (datetime(1986, 9, 12), "Hansen, geboren am 12.09.1986", False),
        (datetime(1981, 9, 6), "| 06.09.1981 Geburtsdatum | Scheidung |", False),
        (datetime(1981, 9, 6), "06.09.1981: Geburtsdatum", False),
        (datetime(1981, 9, 6), "|06.09.1981|Geburtsdatum|", False),
        # handwritten signature dates come out as dd-mm-yyyy
        (datetime(2016, 8, 28), "28-08-2016  \nOrt Datum:", True),
        (datetime(2016, 8, 28), "128-08-2016", False),
        (datetime(2016, 8, 28), "28-08-20161", False),
    ],
)
def test_date_in_text(day, content, expected):
    assert date_in_text(day, content) is expected


def _enrich(db_session, doc, summary, *, content, issued):
    doc.content = content
    doc.issued_date = issued
    doc.case_id = None
    enrich_document_with_ai(doc, {"confidence": {}, **summary}, db_session)
    return doc


@pytest.mark.unit
def test_ai_date_that_is_not_in_the_text_does_not_replace_the_regex_date(
    db_session, sample_document
):
    # doc 5: regex read 23.09.2026; the model said 2025-09-23 with "high"
    read = datetime(2026, 9, 23, tzinfo=UTC)
    doc = _enrich(
        db_session,
        sample_document,
        {"issued_date": "2025-09-23"},
        content="Datum 23.09.2026",
        issued=read,
    )
    assert doc.issued_date == read


@pytest.mark.unit
def test_ai_date_found_in_the_text_replaces_a_wrong_regex_date(
    db_session, sample_document
):
    wrong = datetime(1986, 9, 12, tzinfo=UTC)  # a birth date picked up earlier
    doc = _enrich(
        db_session,
        sample_document,
        {"issued_date": "2026-07-28"},
        content="geboren am 12.09.1986 ... Ingolstadt, 28.07.2026",
        issued=wrong,
    )
    assert doc.issued_date == datetime(2026, 7, 28, tzinfo=UTC)


@pytest.mark.unit
def test_ai_date_is_accepted_when_nothing_was_read_from_the_text(
    db_session, sample_document
):
    doc = _enrich(
        db_session,
        sample_document,
        {"issued_date": "2026-07-28"},
        content="handwritten scan, no digits",
        issued=None,
    )
    assert doc.issued_date == datetime(2026, 7, 28, tzinfo=UTC)


@pytest.mark.unit
def test_firm_reference_from_the_model_resolves_to_one_draft_case(
    db_session, sample_document
):
    """The 8441/25 matter was split across three cases because the model
    returned the firm's whole Gz. as the internal_id."""
    for raw in ("8441/25 L02 RS D4/2247-25", "8441/25 L02 RS D4/1811-26", "8441/25"):
        sample_document.case_id = "_TRIAGE"
        enrich_document_with_ai(
            sample_document,
            {"confidence": {}, "internal_id": raw, "case_title": "Hansen ./. Liu"},
            db_session,
        )
        assert sample_document.case_id == "8441-25"
    db_session.flush()
    assert db_session.query(Case).filter(Case.id.like("8441-25%")).count() == 1


@pytest.mark.unit
def test_an_unrelated_number_never_creates_a_draft_case(db_session, sample_document):
    sample_document.case_id = "_TRIAGE"
    enrich_document_with_ai(
        sample_document,
        {"confidence": {}, "internal_id": "888520392705"},
        db_session,
    )
    assert sample_document.case_id == "_TRIAGE"
    assert db_session.get(Case, "888520392705") is None


@pytest.mark.unit
def test_extractors_import_on_their_own():
    """A module-level import of app.core.validators made this a circular import."""
    import subprocess
    import sys

    out = subprocess.run(
        [sys.executable, "-c", "import app.services.ingestion.extractors"],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "Auszug der letzten 90 Tage von 8",
        "Miteigentumsanteil von Erika Muster an der genannten Immobilie.",
        "![A rectangular stamp from the Amtsgericht Musterstadt. It contains the text]()",
        "Seite 1\n![Stamp of the Landgericht Musterstadt dated 3. MAI 2026]()\nText",
    ],
)
def test_sender_is_none_for_prose_and_stamp_descriptions(content):
    assert extract_sender(content)["value"] is None


@pytest.mark.unit
def test_sender_skips_recipient_block():
    content = (
        "An das\nAmtsgericht Musterstadt\nMusterweg 1\n\nKanzlei Beispiel & Kollegen"
    )
    assert extract_sender(content)["value"] == "Kanzlei Beispiel & Kollegen"
    only_recipient = "**An** das Amtsgericht Musterstadt\n\nBetreff: Antrag"
    assert extract_sender(only_recipient)["value"] is None


@pytest.mark.unit
def test_sender_skips_recipient_block_across_blank_lines():
    content = "An\n\nAmtsgericht Musterstadt\n\nKanzlei Beispiel"
    assert extract_sender(content)["value"] == "Kanzlei Beispiel"


@pytest.mark.unit
def test_sender_strips_single_underscore_and_split_bold_label():
    assert extract_sender("Von: _Erika Muster_")["value"] == "Erika Muster"
    assert extract_sender("**Von**: Erika Muster")["value"] == "Erika Muster"
    assert (
        extract_sender("Amtsgericht Musterstadt _")["value"]
        == "Amtsgericht Musterstadt"
    )
    assert (
        extract_sender("_Amtsgericht Musterstadt_")["value"]
        == "Amtsgericht Musterstadt"
    )
    assert (
        extract_sender("Seite 2 __Amtsgericht Musterstadt__")["value"]
        == "Amtsgericht Musterstadt"
    )


@pytest.mark.unit
def test_sender_prose_starting_with_an_is_not_a_recipient_block():
    assert (
        extract_sender("An der Immobilie\nAmtsgericht Musterstadt")["value"]
        == "Amtsgericht Musterstadt"
    )
    assert (
        extract_sender("An Hand der vorliegenden Unterlagen\nAmtsgericht Musterstadt")[
            "value"
        ]
        == "Amtsgericht Musterstadt"
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        "An Amtsgericht Musterstadt\n\nKanzlei Beispiel",
        "An Rechtsanwalt Muster\n\nKanzlei Beispiel",
        "An Herrn Rechtsanwalt Muster\n\nKanzlei Beispiel",
        "An das Amtsgericht Musterstadt.\n\nKanzlei Beispiel",
        "An **Amtsgericht Musterstadt**\n\nKanzlei Beispiel",
        "An **Rechtsanwalt Muster**\n\nKanzlei Beispiel",
        "An _Amtsgericht Musterstadt_\n\nKanzlei Beispiel",
        "An **das Amtsgericht Musterstadt**\n\nKanzlei Beispiel",
    ],
)
def test_sender_recipient_block_without_article_is_skipped(text):
    # The addressee line and the line after it are skipped, so no recipient is returned.
    assert extract_sender(text)["value"] is None


@pytest.mark.unit
def test_sender_recipient_block_with_numbered_chamber_is_skipped():
    text = "An die 4. Zivilkammer\nAmtsgericht Musterstadt\n\nKanzlei Beispiel"
    assert extract_sender(text)["value"] == "Kanzlei Beispiel"


@pytest.mark.unit
def test_sender_drops_text_before_the_name_and_inline_markers():
    result = extract_sender("Seite 2 **Amtsgericht Musterstadt**\n\nAz. 1 C 2/26")
    assert result["value"] == "Amtsgericht Musterstadt"
    assert result["confidence"] == "medium"


@pytest.mark.unit
def test_sender_needs_a_word_of_letters():
    assert extract_sender("Von: 8")["value"] is None
    assert extract_sender("Von: Erika Muster")["value"] == "Erika Muster"


@pytest.mark.unit
def test_sender_von_header_line_only_at_line_start():
    result = extract_sender("Betreff: Antrag\n**Von:** Erika Muster\nAn: Hans Beispiel")
    assert result["value"] == "Erika Muster"
    assert result["confidence"] == "low"


@pytest.mark.unit
def test_sender_email_in_text_still_wins():
    result = extract_sender(
        "Bitte antworten an erika.muster@example.org\nAmtsgericht X"
    )
    assert result["value"] == "erika.muster@example.org"
    assert result["confidence"] == "high"


def _day(y, m, d):
    return datetime(y, m, d, tzinfo=UTC)


@pytest.mark.unit
def test_cited_decision_is_not_the_letter_date_filename_wins():
    content = (
        "Sehr geehrte Damen und Herren,\n\n"
        "die Rüge bleibt erfolglos (vgl. BVerfG, Beschluss vom 27.10.1998 - 1 BvR 2306/96)."
    )
    result = extract_issued_date(content, "letter_15_06_26.pdf")
    assert result["value"] == _day(2026, 6, 15)
    assert result["confidence"] == "low"
    assert result["weak"] is True


@pytest.mark.unit
def test_am_date_folgenden_decision_is_the_own_date():
    content = (
        "In dem Verfahren hat das Amtsgericht Musterstadt am 10.06.2026 folgenden "
        "## Kostenfestsetzungsbeschluss erlassen: ... nach dem Beschluss des "
        "Landgerichts Musterstadt vom 15.01.2026 sind festzusetzen."
    )
    result = extract_issued_date(content, "KFB v_ 10_06_2026.pdf")
    assert result["value"] == _day(2026, 6, 10)
    assert result["confidence"] == "medium"
    assert result["weak"] is False


@pytest.mark.unit
def test_party_line_birth_date_is_ignored():
    content = (
        "Antragstellerin: Erika Muster, 06.09.1981, Musterweg 1\n\n"
        "Der Eingangsstempel trägt den Vermerk: stamp dated 14. Nov. 2025"
    )
    assert extract_issued_date(content, "x.pdf")["value"] is None
    assert not date_in_text(_day(1981, 9, 6), content)


@pytest.mark.unit
@pytest.mark.parametrize(
    "address", ["Am Markt 3", "Markt 3", "Chaussee 4", "Am Hof 1", "Vor dem Tor 2"]
)
def test_party_line_birth_date_before_a_street_without_suffix_is_ignored(address):
    content = f"Antragstellerin: Erika Muster, 06.09.1981, {address}"
    assert extract_issued_date(content, "x.pdf")["value"] is None
    assert not date_in_text(_day(1981, 9, 6), content)


@pytest.mark.unit
@pytest.mark.parametrize(
    "line",
    [
        "Az. 5 C 123/26 vom 10.06.2026",
        "az. 5 C 123/26 vom 10.06.2026",
        "Aktenzeichen: 5 C 123/26 vom 10.06.2026",
    ],
)
def test_own_reference_line_keeps_its_date(line):
    assert extract_issued_date(line, "x.pdf")["value"] == _day(2026, 6, 10)


@pytest.mark.unit
def test_date_in_a_citation_line_is_not_picked_by_the_last_resort_scan():
    for content in (
        "Die Rüge bleibt erfolglos (vgl. BVerfG, 1 BvR 2306/96, 27.10.1998).",
        "Die Rüge bleibt erfolglos (vgl. BVerfG, 27.10.1998 - 1 BvR 2306/96).",
    ):
        assert extract_issued_date(content, "scan.pdf")["value"] is None


@pytest.mark.unit
def test_cited_decision_is_not_picked_by_the_last_resort_scan():
    for content in (
        "Die Rüge bleibt erfolglos (vgl. BVerfG, Beschluss vom 27.10.1998 - 1 BvR 2306/96).",
        "Nach dem Urteil des BVerfG vom 27.10.1998 ist die Klage abzuweisen.",
        "BVerfG, 1 BvR 2306/96 vom 27.10.1998",
    ):
        assert extract_issued_date(content, "scan.pdf")["value"] is None


@pytest.mark.unit
def test_closing_line_with_contact_text_is_not_a_party_line():
    content = "Bad Tölz, 20.02.2026, Tel. 08171 12345"
    assert extract_issued_date(content, "x.pdf")["value"] == _day(2026, 2, 20)
    assert date_in_text(_day(2026, 2, 20), content)
    content = "Ihr Schreiben, 03.04.2026, Az. 3 C 12/26"
    assert extract_issued_date(content, "x.pdf")["value"] == _day(2026, 4, 3)


@pytest.mark.unit
def test_implausible_filename_date_is_not_used_alone():
    assert extract_issued_date("no dates", "Anlage_12_09_1981.pdf")["value"] is None


@pytest.mark.unit
def test_own_heading_beschluss_vom_keeps_working():
    content = (
        "## Beschluss vom 12.03.2026\n\nIn der Sache ... Beschluss vom 01.02.2025 ..."
    )
    assert extract_issued_date(content, "x.pdf")["value"] == _day(2026, 3, 12)


@pytest.mark.unit
def test_letterhead_datum_and_closing_line_still_win():
    assert extract_issued_date(
        "Datum: 03.04.2026\nBeschluss vom 01.02.2025 ...", "x.pdf"
    )["value"] == _day(2026, 4, 3)
    content = "Betreff: Ihr Schreiben vom 05.01.2026\n\nText\n\nMusterstadt, 20.02.2026"
    assert extract_issued_date(content, "x.pdf")["value"] == _day(2026, 2, 20)


@pytest.mark.unit
def test_hearing_notice_takes_the_closing_date_not_the_table():
    content = (
        "| Termin | 14.09.2026 09:30 |\n| Saal | 4 |\n\n"
        "Wir laden Sie zur Verhandlung.\n\nMusterstadt, den 01.08.2026"
    )
    assert extract_issued_date(content, "x.pdf")["value"] == _day(2026, 8, 1)


@pytest.mark.unit
def test_ordinary_vom_date_still_counts():
    assert extract_issued_date("Rechnung vom 03.02.2026", "x.pdf")["value"] == _day(
        2026, 2, 3
    )


def _extracted_doc(db_session, content, filename):
    from app.models.database import Document
    from app.services.ingestion.service import _apply_script_extractors

    doc = Document(
        title="t", content=content, original_filename=filename, owner_id=None
    )
    db_session.add(doc)
    db_session.flush()
    _apply_script_extractors(doc, content, db_session)
    return doc


_CITING = (
    "Die Beschwerde bleibt erfolglos (vgl. BVerfG, Beschluss vom 27.10.1998 "
    "- 1 BvR 2306/96)."
)


@pytest.mark.unit
def test_extraction_then_metadata_apply_agree_on_the_filename_date(db_session):
    doc = _extracted_doc(db_session, _CITING, "letter_15_06_26.pdf")
    assert doc.issued_date == _day(2026, 6, 15)

    # the model read 2026-06-15 (not printed in the text, but in the file name)
    enrich_document_with_ai(doc, {"issued_date": "2026-06-15"}, db_session)
    assert doc.issued_date == _day(2026, 6, 15)


@pytest.mark.unit
def test_weak_text_date_yields_to_model_date_the_filename_confirms(db_session):
    doc = _extracted_doc(db_session, _CITING, "scan.pdf")
    assert doc.issued_date is None  # the cited date is no candidate, no file name date

    # the file is renamed (or the stored date predates the file-name rule)
    doc.original_filename = "letter_15_06_26.pdf"
    enrich_document_with_ai(doc, {"issued_date": "2026-06-15"}, db_session)
    assert doc.issued_date == _day(2026, 6, 15)


@pytest.mark.unit
def test_anchored_date_is_not_weak_and_survives_a_filename_model_pair(db_session):
    doc = _extracted_doc(db_session, "Datum: 03.04.2026\nText", "letter_15_06_26.pdf")
    enrich_document_with_ai(doc, {"issued_date": "2026-06-15"}, db_session)
    assert doc.issued_date == _day(2026, 4, 3)


@pytest.mark.unit
def test_invented_model_date_does_not_replace_weak_date(db_session):
    doc = _extracted_doc(db_session, _CITING, "letter_15_06_26.pdf")
    enrich_document_with_ai(doc, {"issued_date": "2026-07-01"}, db_session)
    assert doc.issued_date == _day(2026, 6, 15)


@pytest.mark.unit
def test_user_set_date_is_untouched_by_the_model(db_session):
    doc = _extracted_doc(db_session, _CITING, "letter_15_06_26.pdf")
    doc.issued_date = _day(2026, 5, 5)
    doc.extraction_confidence = {
        **(doc.extraction_confidence or {}),
        "issued_date": "user_set",
    }
    enrich_document_with_ai(doc, {"issued_date": "2026-06-15"}, db_session)
    assert doc.issued_date == _day(2026, 5, 5)


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        "Az. 5 C 123/26, 10.06.2026",
        "| Az. 5 C 123/26 | 10.06.2026 |",
        "Termin am 10.06.2026 (siehe Anlage)",
        "Verfahren 5 C 123/26, Termin 10.06.2026",
    ],
)
def test_own_date_on_a_line_with_a_file_number_or_citation_mark_is_kept(text):
    assert extract_issued_date(text, "x.pdf")["value"] == _day(2026, 6, 10)


@pytest.mark.unit
@pytest.mark.parametrize("label", ["Raum 12", "Haus 4", "Mobil 0171 12345", "Anlage 3"])
def test_two_word_city_closing_line_is_no_party_line(label):
    text = f"Bad Homburg, 20.02.2026, {label}"
    assert extract_issued_date(text, "x.pdf")["value"] == _day(2026, 2, 20)
    assert date_in_text(_day(2026, 2, 20), text)


@pytest.mark.unit
def test_citation_with_date_before_file_number_is_still_ignored():
    text = "vgl. BVerfG, 27.10.1998 - 1 BvR 2306/96"
    assert extract_issued_date(text, "letter_15_06_26.pdf")["value"] == _day(
        2026, 6, 15
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "Das Gericht folgt BVerfG, 1 BvR 2306/96, 27.10.1998.",
        "Die Rüge bleibt erfolglos (BVerfG, 1 BvR 2306/96, 27.10.1998).",
        "Das Gericht folgt BVerfG, Az. 1 BvR 2306/96, 27.10.1998.",
        "Die Rüge bleibt erfolglos (BVerfG, Aktenzeichen 1 BvR 2306/96, 27.10.1998).",
        "Das Gericht folgt BVerfG, Gz. 1 BvR 2306/96, 27.10.1998.",
    ],
)
def test_docket_first_citation_without_vgl_is_ignored(content):
    assert extract_issued_date(content, "scan.pdf")["value"] is None


@pytest.mark.unit
@pytest.mark.parametrize("year", [2020, 2021])
def test_old_closing_line_with_unlisted_label_is_no_party_line(year):
    text = f"Bad Homburg, 20.02.{year}, Haus 4"
    assert extract_issued_date(text, "x.pdf")["value"] == _day(year, 2, 20)
    assert date_in_text(_day(year, 2, 20), text)


@pytest.mark.unit
def test_recent_date_in_a_party_line_is_not_blanked():
    # A date from the last 18 years is not a birth date: the party-line rule leaves it.
    text = "Antragstellerin: Lena Muster, 12.03.2023, Musterweg 1"
    assert date_in_text(_day(2023, 3, 12), text)


_PAYSLIP = (
    "| Geburtsdatum: | 12.09.1980 |\n| Beginn der Beschäftigung: | 01.03.2015 |\n"
)


@pytest.mark.unit
def test_payslip_table_has_no_issued_date():
    assert extract_issued_date(_PAYSLIP, "scan.pdf")["value"] is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "Geburtsdatum: 12.09.1980",
        "**Geburtsdatum:** 12.09.1980",
        "Geburtsdatum:\n12.09.1980",
        "| Geburtsdatum: | 12.09.1980 |",
        "Geburtstag: 12.09.1980",
        "geb. Datum: 12.09.1980",
        "Geb.-Datum: 12.09.1980",
        "Geburtstag: 12. September 1980",
        "Er wurde am 12. September 1980 geboren.",
        "Er wurde am 12.09.1980 geboren.",
    ],
)
def test_labelled_birth_date_is_not_a_document_date(content):
    assert extract_issued_date(content, "scan.pdf")["value"] is None
    assert not date_in_text(_day(1980, 9, 12), content)


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "Datum: 03.02.2026",
        "__Datum__ 03.02.2026",
        "Rechnungsdatum: 03.02.2026",
        "Bescheiddatum: 03.02.2026",
        "Ausstellungsdatum: 03.02.2026",
        "| Druckdatum: | 03.02.2026 |",
        "Datum: 03.02.2026\nGeburtsdatum: 12.09.1980",
        "Geburtsdatum: 12.09.1980\n\nDatum: 03.02.2026",
        "| Datum: | 03.02.2026 | Geburtsdatum: | 12.09.1980 |",
        "Eintrittsdatum: 01.03.2015\nDatum: 03.02.2026",
        "Beginn: 01.03.2015\nDate: 03.02.2026",
        "Beginn: 01.03.2015\nStand: 03.02.2026",
    ],
)
def test_document_date_beside_other_labelled_dates(content):
    assert extract_issued_date(content, "x.pdf")["value"] == _day(2026, 2, 3)
    assert date_in_text(_day(2026, 2, 3), content)


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "Eintrittsdatum: 01.03.2015",
        "Eintritts-Datum: 01.03.2015",
        "Familienstand: 01.03.2015",
        "Start date: 01.03.2015",
    ],
)
def test_other_labelled_date_is_not_picked(content):
    assert extract_issued_date(content, "scan.pdf")["value"] is None


@pytest.mark.unit
def test_model_birth_date_is_not_stored_without_an_extracted_date(
    db_session, sample_document
):
    doc = _enrich(
        db_session,
        sample_document,
        {"issued_date": "2010-09-28"},
        content="Betreff: für Erika Muster, geb. 28.09.2010",
        issued=None,
    )
    assert doc.issued_date is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "Geburtsdatum des Kindes: 28.09.2010",
        "Geburtsdatum (Kind): 28.09.2010",
        "| geb. am | 28.09.2010 |",
        "geb.: 28.09.2010",
        "geboren am: 28.09.2010",
    ],
)
def test_qualified_birth_labels(content):
    assert extract_issued_date(content, "scan.pdf")["value"] is None
    assert not date_in_text(_day(2010, 9, 28), content)


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "Datum: 03.02.2026\nGeburtsdatum des Kindes: 28.09.2010",
        "| Datum | 03.02.2026 |\n| Geburtsdatum | 28.09.2010 |",
        "__Stand:__ 03.02.2026",
    ],
)
def test_document_date_survives_a_birth_date_below(content):
    assert extract_issued_date(content, "scan.pdf")["value"] == _day(2026, 2, 3)
    assert date_in_text(_day(2026, 2, 3), content)


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "Datum: 03.02.2026 Geburtsdatum 12.09.1980",
        "Rechnungsdatum: 03.02.2026 Geburtsdatum 12.09.1980",
        "Datum: 03.02.2026\nGeburtsdatum:",
        "Datum: 03.02.2026\nGeburtsdatum: 12/09/1980",
        "| Datum | 03.02.2026 | Geburtsdatum |",
        "**Datum:** 03.02.2026\nGeburtsdatum: siehe Akte",
        "Datum 03.02.2026 Geburtsdatum 12.09.1980",
        "**Datum** 03.02.2026 Geburtsdatum 12.09.1980",
        "**Datum** 03.02.2026\nGeburtsdatum",
    ],
)
def test_anchored_date_in_front_of_a_birth_label_is_kept(content):
    assert extract_issued_date(content, "x.pdf")["value"] == _day(2026, 2, 3)
    assert date_in_text(_day(2026, 2, 3), content)


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "Datum:\n06.09.1981 Geburtsdatum",
        "Name: 06.09.1981 Geburtsdatum",
        "| Geburtsdatum | 12.09.1980 |\n| Beginn der Beschäftigung | 01.03.2015 |",
        "| **Eintritt** | **01.03.2015** |",
        "| Name | Eintritt |\n|---|---|\n| Muster | 01.03.2015 |",
        "| Name | Geburtsdatum | Eintritt |\n|---|---|---|\n| Muster | 12.09.1980 | 01.03.2015 |",
        "| Eintritt | Ort |\n|---|---|\n| 01.03.2015 | Berlin |",
        "| Name | Eintritt |\n|---|---|\n| 5 | 01.03.2015 |",
    ],
)
def test_unlabelled_or_table_field_dates_are_not_picked(content):
    assert extract_issued_date(content, "scan.pdf")["value"] is None


@pytest.mark.unit
def test_date_under_a_qualified_column_header_is_skipped():
    content = "| Ort | Datum (Eintritt) |\n|---|---|\n| Berlin | 03.02.2026 |"
    assert extract_issued_date(content, "x.pdf")["value"] is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [
        "| Stand | 03.02.2026 |",
        "| Date | 03.02.2026 |",
        "| 03.02.2026 | Betrag |",
        "| Datum | Ort |\n|---|---|\n| 03.02.2026 | Berlin |",
        "| Nr | Datum |\n|---|---|\n| 5 | 03.02.2026 |",
        "| A | B |\n|---|---|\n| x | y |\nBerlin | 03.02.2026",
        "| Ort | Datum |\n|---|---|\n| Berlin | 03.02.2026 |",
        "| Zeichen | Datum |\n| :--- | ---: |\n| Mü | 03.02.2026 |",
        "| Ort | Datum: |\n|---|---|\n| Berlin | 03.02.2026 |",
        "| Ort | **Datum:** |\n|---|---|\n| Berlin | 03.02.2026 |",
        "| Ort | **Datum**: |\n|---|---|\n| Berlin | 03.02.2026 |",
        "| Ort | Datum (TT.MM.JJJJ) |\n|---|---|\n| Berlin | 03.02.2026 |",
        "| Ort | **Rechnungsdatum (TT.MM.JJJJ):** |\n|---|---|\n| Berlin | 03.02.2026 |",
        "| Datum (TT.MM.JJJJ) | 03.02.2026 |",
        "| Datum (TT.MM.JJJJ): | 03.02.2026 |",
        "Datum (TT.MM.JJJJ): 03.02.2026",
    ],
)
def test_table_cell_date_still_picked(content):
    assert extract_issued_date(content, "x.pdf")["value"] == _day(2026, 2, 3)


@pytest.mark.unit
def test_date_presence():
    text = "Geburtsdatum: 12.09.1980\nDatum: 03.02.2026"
    assert date_presence(_day(2026, 2, 3), text) == "text"
    assert date_presence(_day(1980, 9, 12), text) == "birthdate"
    assert date_presence(_day(2001, 1, 1), text) == "absent"
