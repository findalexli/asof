from datetime import UTC, datetime

from asof.guard import head_date

CAP = datetime(2024, 8, 3, 12, tzinfo=UTC)


def d(y, m, day):
    return datetime(y, m, day, tzinfo=UTC)


def test_byline_dates():
    assert head_date("# T\n\nPosted by on Aug 2nd, 2024\n\nBody", CAP) == d(2024, 8, 2)
    assert head_date("# T\n\nMarcus AlvesFeatured Columnist INovember 4, 2019", CAP) == d(2019, 11, 4)
    assert head_date("by X on 20 August , 2022.", CAP) == d(2022, 8, 20)


def test_latest_not_after_capture():
    # Older related-story date and a date after the capture are both ignored.
    t = "# T\nRelated: June 22, 2023\nJuly 22, 2024 2:09 PM\nEvent on September 9, 2024"
    assert head_date(t, CAP) == d(2024, 7, 22)


def test_dateline_and_relative():
    assert head_date("New Delhi, Jan 24 (PTI) The court", CAP) == d(2024, 1, 24)
    assert head_date("Dec 30 (Reuters) - text", CAP) == d(2023, 12, 30)  # would be after capture this year
    assert head_date("By X\n3 hours ago\nBody", CAP) == d(2024, 8, 3)
    assert head_date("Judge acquits Jan. 6 riot defendant", CAP) is None  # not a dateline position
    assert head_date("No dates here at all.", CAP) is None
