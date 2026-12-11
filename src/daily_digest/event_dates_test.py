from datetime import datetime

import pytest

from daily_digest.event_dates import parse_when

SENT = datetime(2026, 12, 6, 9, 0)


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ("Dec 12", ("2026-12-12", "")),
        ("Sat Nov 21, 10 AM-12 PM", ("2026-11-21", "10:00 AM")),
        ("Wed Dec 9 at 6:00 PM", ("2026-12-09", "6:00 PM")),
        ("Tue 08 Dec", ("2026-12-08", "")),
        ("Thu 06 May 2027", ("2027-05-06", "")),
        ("Nov 22, 6pm", ("2026-11-22", "6:00 PM")),
        ("Dec 11-12", ("2026-12-11", "")),  # a two-day run starts on its first day
        ("Jan 9", ("2027-01-09", "")),  # next January, not last
        ("12/9", ("2026-12-09", "")),
        ("tonight 8pm", ("2026-12-06", "8:00 PM")),
        ("Tomorrow", ("2026-12-07", "")),
        ("Now – December 13", ("", "")),  # ongoing: no single day
        ("Nov 19 - Jan 24", ("", "")),
        ("November 26 – December 6", ("", "")),
        ("Dec 11 to Dec 13", ("", "")),
        ("Fridays through Dec 18", ("", "")),
        # Month names only as whole words: a street or a verb is not a month.
        ("Sat 7pm at 21 Marina Blvd", ("", "7:00 PM")),
        ("Dec 12, 8 PM - tickets may sell out", ("2026-12-12", "8:00 PM")),
        ("Dec 12, open until 10pm", ("2026-12-12", "10:00 PM")),
        ("Thu Dec. 10, 7:30 p.m.", ("2026-12-10", "7:30 PM")),
        ("Decatur Hall, Dec 15", ("2026-12-15", "")),
        ("Sept 3rd, 2027", ("2027-09-03", "")),
        ("", ("", "")),
        ("Feb 30", ("", "")),
    ],
)
def test_parse_when(when: str, expected: tuple[str, str]) -> None:
    assert parse_when(when, SENT) == expected


def test_without_a_sent_date_relative_days_resolve_against_now() -> None:
    today = datetime.now().date().isoformat()
    assert parse_when("Tonight 9pm", None) == (today, "9:00 PM")
