import pytest

from app.services.normalization import looks_like_law_firm

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "name",
    [
        "Müller Rechtsanwälte",
        "Müller Rechtsanwaelte",
        "Rechtsanwaltskanzlei Müller",
        "Kanzlei Schmidt",
        "Anwaltskanzlei Schmidt",
        "Rechtsanwälten Müller",
        "Schmidt & Partner",
        "Dr. Huber Partnerschaft mbB",
        "Rechtsanwältin Huber",
    ],
)
def test_law_firm_names(name):
    assert looks_like_law_firm(name)


@pytest.mark.parametrize("name", ["Erika Beispiel", "Amtsgericht München", "", None])
def test_other_names(name):
    assert not looks_like_law_firm(name)
