from datetime import UTC, datetime

import pytest
from asof.leaks import date_from_text, later_dates, reads_as_later

SAVED = datetime(2024, 8, 3, 12, tzinfo=UTC)
CUTOFF = datetime(2026, 10, 1, tzinfo=UTC)


def test_dates_reported_after_the_cutoff_are_flagged():
    found = later_dates("On 27 October 2026 the court ruled. On November 3, 2026 it was appealed.", CUTOFF)
    assert found == {
        "later_dates": ["27 October 2026", "November 3, 2026"],
        "future_mentions": 0,
        "suspicious": True,
    }


def test_planned_dates_are_not():
    found = later_dates("The runoff will be held on 25 October 2026.", CUTOFF)
    assert not found["suspicious"] and found["future_mentions"] == 1


def test_text_with_an_unproven_timestamp_is_held_to_a_stricter_rule():
    assert reads_as_later("Will X win? Resolved · No", CUTOFF)
    assert reads_as_later("The vote is due on October 2, 2026", CUTOFF)
    assert not reads_as_later("The market opens Monday", CUTOFF)


@pytest.mark.parametrize(
    "text, date",
    [
        ("# T\n\nPosted on Aug 2nd, 2024\n\nBody", (2024, 8, 2)),
        ("# T\n\nFeatured Columnist INovember 4, 2019", (2019, 11, 4)),
        ("by X on 20 August , 2022.", (2022, 8, 20)),
        ("Related: June 22, 2023\nJuly 22, 2024 2:09 PM\nEvent on September 9, 2024", (2024, 7, 22)),
        ("New Delhi, Jan 24 (PTI) The court", (2024, 1, 24)),
        ("Dec 30 (Reuters) - text", (2023, 12, 30)),
        ("By X\n3 hours ago\nBody", (2024, 8, 3)),
        ("Judge acquits Jan. 6 riot defendant", None),
        ("No dates here.", None),
    ],
)
def test_publication_date_from_text(text, date):
    assert date_from_text(text, SAVED) == (date and datetime(*date, tzinfo=UTC))
