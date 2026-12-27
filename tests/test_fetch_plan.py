"""A page plan must cover exactly the requested range, even on restart."""

import pytest

from pineforge_data.fetch._types import FetchError, Page, checked_pages


def test_resume_after_one_page_and_clip_the_last_page() -> None:
    pages = [Page("https://example.org/a", 60, 180), Page("https://example.org/b", 180, 240)]
    assert list(checked_pages(iter(pages), 60, 240, 60)) == pages
    assert list(checked_pages(iter(pages[1:]), 180, 240, 60)) == pages[1:]


@pytest.mark.parametrize("bounds", [
    [], [(60, 180)], [(0, 240)], [(60, 300)], [(60, 120), (180, 240)],
    [(60, 180), (120, 240)], [(60, 60), (60, 240)], [(60, 101), (101, 240)],
])
def test_a_bad_plan_cannot_count_as_a_missing_candle(bounds: list[tuple[int, int]]) -> None:
    pages = (Page(f"https://example.org/{start}", start, stop) for start, stop in bounds)
    with pytest.raises(FetchError, match="range") as caught:
        list(checked_pages(pages, 60, 240, 60))
    assert caught.value.code == "form"
