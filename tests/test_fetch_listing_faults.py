"""Only the broken product is unavailable in an otherwise readable catalogue."""

import json
from importlib import import_module

import pytest

from pineforge_data.fetch import FetchError, house, houses


@pytest.mark.parametrize("name", houses())
@pytest.mark.parametrize("broken", ["first", "last", "repeat", "bad_repeat"])
def test_fault_has_no_steps_and_cannot_be_used_as_a_market(name, broken):
    venue = house(name)
    example = import_module(f"test_{name.lower()}_catalogue")
    bases = ["GOOD", "BAD"]
    if broken == "first":
        bases.reverse()
    if "repeat" in broken:
        bases.append("BAD")
    rows = [example.listing(base) for base in bases]
    if broken != "repeat":
        example.break_listing(rows[bases.index("BAD")])

    part, payload = example.catalogue(rows)
    question, = [q for q in venue.markets() if part in q["url"]]
    data = json.dumps(payload).encode()
    assert venue.classify(question, 200, {}, data)["kind"] == "ok"
    page = venue.read_markets(question, {}, data)
    valid, = [r for r in page["items"] if "fault" not in r]
    assert (valid["price_step"], valid["size_step"]) == ("0.007", "0.02")
    fault, = [r for r in page["items"] if "fault" in r]
    assert set(fault) == {"id", "tv", "fault"}
    example.check_listings(page, valid, fault)
    detail = "duplicate" if "repeat" in broken else example.MISSING
    assert detail.lower() in fault["fault"].lower()
    with pytest.raises(FetchError, match="BADUSDT"):
        list(venue.questions(fault, "1m", 0, 60_000, True))
