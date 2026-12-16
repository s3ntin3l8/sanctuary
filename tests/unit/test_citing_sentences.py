"""The citing-sentence helper of the relationship detector, on German samples."""

import signal

import pytest

from app.services.intelligence.citing_sentences import (
    collect_citing_sentences,
    quote_occurs,
)

LETTER = """--- PAGE 1 ---

Rechtsanwältin Muster
Telefon: 040 123456
Unser Zeichen: 8372/25
Az.: 003 F 426/25

Hamburg, den 12. März 2025

An das Amtsgericht Hamburg

Sehr geehrte Damen und Herren,

in vorbezeichneter Sache nehmen wir Bezug auf den Beschluss vom
03.02.2025. Die Gegenseite hat sich geäußert. Wie sich aus der Anlage K 3
ergibt, ist das unzutreffend. Mit Schriftsatz vom 3. Januar 2025 wurde u.a.
gem. Ziff. 2 Abs. 1 vorgetragen.

Wir bitten um Fristverlängerung.
"""


@pytest.mark.unit
def test_collects_citing_sentences_and_skips_letterhead_and_date_line():
    assert collect_citing_sentences(LETTER).split("\n") == [
        "in vorbezeichneter Sache nehmen wir Bezug auf den Beschluss vom 03.02.2025.",
        "Wie sich aus der Anlage K 3 ergibt, ist das unzutreffend.",
        "Mit Schriftsatz vom 3. Januar 2025 wurde u.a. gem. Ziff. 2 Abs. 1 vorgetragen.",
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    "sentence",
    [
        "Die Zahlung erfolgte am 01.04.2025.",
        "Wir verweisen auf das Verfahren 12 O 34/24.",
        "Ihr Schreiben vom Montag liegt vor.",
        "Die Verfügung vom gleichen Tage ist zugestellt.",
    ],
)
def test_each_signal_is_collected(sentence):
    text = f"Guten Tag.\n\n{sentence} Mit freundlichen Grüßen."
    assert collect_citing_sentences(text) == sentence


@pytest.mark.unit
def test_date_wrapped_onto_its_own_line_stays_in_its_sentence():
    text = "Wir beziehen uns auf Ihr Schreiben vom\n12.03.2025\nund widersprechen."
    assert collect_citing_sentences(text) == (
        "Wir beziehen uns auf Ihr Schreiben vom 12.03.2025 und widersprechen."
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "sentence",
    [
        "E-Mail vom 03.02.2025 liegt bei.",
        "Fax vom 03.02.2025 ging ein.",
        "Aktenzeichen 12 O 34/24 wird in Bezug genommen.",
    ],
)
def test_body_line_starting_like_a_letterhead_label_is_kept(sentence):
    assert collect_citing_sentences(sentence) == sentence


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    [
        "**Bezug: Ihr Schreiben**\n**vom 03.02.2025**",
        "| Anlage K 3 |\n| Schreiben vom 03.02.2025 |",
    ],
)
def test_quote_copied_across_markdown_line_edges_is_found(text):
    sentences = collect_citing_sentences(text)
    assert quote_occurs(sentences, text)


@pytest.mark.unit
def test_length_is_capped_at_whole_sentences():
    text = " ".join(f"Siehe Anlage {i} zum Vortrag." for i in range(100, 200))
    result = collect_citing_sentences(text, max_chars=70)
    assert result.split("\n") == [
        "Siehe Anlage 100 zum Vortrag.",
        "Siehe Anlage 101 zum Vortrag.",
    ]
    assert collect_citing_sentences("Anlage " + "x" * 200, max_chars=50) == (
        "Anlage " + "x" * 43
    )
    assert collect_citing_sentences(None) == ""


@pytest.mark.unit
def test_quote_check_ignores_whitespace_case_and_page_markers():
    content = "Bezug auf den\n--- PAGE 2 ---\nBeschluss  vom 03.02.2025."
    assert quote_occurs("den beschluss VOM 03.02.2025", content)
    assert not quote_occurs("Beschluss vom 04.02.2025", content)
    assert not quote_occurs("  ", content)
    assert not quote_occurs(None, content)


@pytest.fixture
def time_limit():
    """Fail after five seconds: a backtracking pattern must not hang the run."""

    def _expired(signum, frame):
        raise TimeoutError("the pattern backtracks")

    previous = signal.signal(signal.SIGALRM, _expired)
    signal.setitimer(signal.ITIMER_REAL, 5)
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, previous)


@pytest.mark.unit
@pytest.mark.parametrize(
    "line",
    [
        "Unser Zeichen: 12345678901234567890 bitte",
        "Az.: " + "12" * 200 + "!",
        "Az.: " + "1 " * 200 + "!",
    ],
)
def test_long_digit_run_after_a_label_does_not_hang(line, time_limit):
    result = collect_citing_sentences(f"{line}\n\nSiehe Anlage K 1.")
    assert result.endswith("Siehe Anlage K 1.")


@pytest.mark.unit
@pytest.mark.parametrize(
    "header",
    [
        "Hamburg, den\n12. März 2025",
        "Kanzlei Muster\nHamburg, den\n12. März 2025",
        "Unser Zeichen:\n8372/25",
        "Unser Zeichen:\n\n8372/25 AB",
        "Unser Zeichen:\nIhr Zeichen:\n8372/25\n99/24",
        "Az.\n12/25",
        "Hamburg, den 12.\nMärz 2025",
    ],
)
def test_wrapped_date_line_and_reference_block_are_left_out(header):
    result = collect_citing_sentences(f"{header}\n\nSiehe Anlage K 1.")
    assert result == "Siehe Anlage K 1."


@pytest.mark.unit
def test_prose_below_a_label_without_a_value_is_kept():
    text = "Telefon:\nIhr Schreiben vom 03.02.2025 liegt vor."
    assert collect_citing_sentences(text) == "Ihr Schreiben vom 03.02.2025 liegt vor."


@pytest.mark.unit
def test_number_ends_its_sentence_unless_a_month_follows():
    text = (
        "Siehe Anlage 3. Die Gegenseite schwieg. Am 3. Mai kam das Schreiben vom Amt."
    )
    assert collect_citing_sentences(text).split("\n") == [
        "Siehe Anlage 3.",
        "Am 3. Mai kam das Schreiben vom Amt.",
    ]
