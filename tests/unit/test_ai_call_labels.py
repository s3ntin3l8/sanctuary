"""Every AI debug label must survive ``_LABEL_RE`` and ``_resolve_run_ids``.

The regex is greedy: a stage containing ``_`` shifts the id (``doc_7_a_b`` →
scope ``7_a``), and ``int(scope_id)`` then fails after the call already ran.
"""

import re
from pathlib import Path

import pytest

from app.services.intelligence._ai_call import _LABEL_RE, _resolve_run_ids

APP = Path(__file__).resolve().parents[2] / "app"
# The label plus any concatenated suffix: ``"doc_{x}_enricher" + (f"-w{n}" if ...)``.
_LABEL_LITERAL = re.compile(
    r'debug_label\s*=\s*f?"([^"]+)"((?:\s*\+\s*\(f?"[^"]*"[^)]*\))*)'
)
_SUFFIX_LITERAL = re.compile(r'f?"([^"]*)"')


def _labels() -> list[str]:
    found = []
    for path in APP.rglob("*.py"):
        for raw, tail in _LABEL_LITERAL.findall(path.read_text()):
            label = raw + "".join(_SUFFIX_LITERAL.findall(tail))
            found.append(re.sub(r"\{[^}]+\}", "7", label))
    return found


@pytest.mark.unit
def test_labels_are_discovered():
    found = _labels()
    assert "doc_7_enricherreduce" in found
    assert "dedup_batch" in found


@pytest.mark.unit
@pytest.mark.parametrize("label", sorted(set(_labels())))
def test_label_stage_has_no_underscore_and_id_parses(label):
    m = _LABEL_RE.match(label)
    if m is None:  # not doc/batch/case scoped: logged under "misc", no id parsed
        return
    kind, scope_id, stage = m.groups()
    assert "_" not in stage
    if kind != "case":
        _resolve_run_ids(kind, scope_id, None, None)


@pytest.mark.unit
def test_window_suffixed_labels_are_discovered():
    found = _labels()
    for stage in ("enricher", "claims", "entities"):
        assert f"doc_7_{stage}-w7" in found


@pytest.mark.unit
@pytest.mark.parametrize("two_pass", ["", "-p1"])
def test_windowed_label_resolves_to_its_document(two_pass):
    kind, scope_id, _ = _LABEL_RE.match(f"doc_7_enricher-w2{two_pass}").groups()
    assert scope_id == "7"
    assert _resolve_run_ids(kind, scope_id, 3, "C-1") == (7, 3, "C-1")


@pytest.mark.unit
def test_enricher_reduce_label_resolves_to_its_document():
    kind, scope_id, _ = _LABEL_RE.match("doc_118_enricherreduce").groups()
    assert _resolve_run_ids(kind, scope_id, 44, None) == (118, 44, None)
