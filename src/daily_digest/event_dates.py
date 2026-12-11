"""Turn an event's free-text "when" into a calendar date and a start time.

The model writes "when" the way the email does ("Sat Nov 21, 10 AM-12 PM",
"Tue 08 Dec", "Dec 11-12", "Now - December 13"). The Events section needs a
real date to sort and group by day, so it is worked out here, against the date
the email was sent, instead of asking the model for it: asking it for more per
event made it cut long event listings short.

A run that spans days ("Now - December 13", "Nov 19 - Jan 24", "Fridays
through Dec 18") has no single day, so it is reported undated and lands under
"Date not given".
"""

import re
from datetime import date, datetime, timedelta

_MONTHS: dict[str, int] = {m: i + 1 for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split())}
# Whole month names only: "Marina" or "Decatur" are not March or December.
_MONTH = r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?(?![a-z])"
_MONTH_DAY = re.compile(_MONTH + r"\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4}))?", re.I)
_DAY_MONTH = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + _MONTH + r"(?:,?\s+(\d{4}))?", re.I)
_NUMERIC = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")
_RELATIVE = re.compile(r"\b(today|tonight|tomorrow)\b", re.I)
_TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?\b", re.I)
# A second month-and-day after a dash, "to", or "through" means a multi-day run,
# not one day ("until 10pm" alone does not, nor "- tickets may sell out").
_SPAN = re.compile(
    r"^\s*(now|through|thru|until|ongoing)\b|(?:[-–—]|\b(?:to|through|thru|until|till)\b)\s*(?:\w{3,}\s+)?" + _MONTH + r"\s*\d",
    re.I,
)


def _month(token: str) -> int:
    return _MONTHS[token.lower().rstrip(".")[:3]]


def _resolve_year(month: int, day: int, sent: date) -> date | None:
    """The occurrence of month/day nearest after the email (allowing a little past)."""
    for year in (sent.year - 1, sent.year, sent.year + 1):
        try:
            candidate = date(year, month, day)
        except ValueError:
            continue
        if (candidate - sent).days >= -60:
            return candidate
    return None


def _found_date(text: str, sent: date) -> date | None:
    m = _MONTH_DAY.search(text)
    if m:
        month, day, year = _month(m.group(1)), int(m.group(2)), m.group(3)
    else:
        m = _DAY_MONTH.search(text)
        if m:
            month, day, year = _month(m.group(2)), int(m.group(1)), m.group(3)
        else:
            m = _NUMERIC.search(text)
            if not m:
                return None
            month, day, year = int(m.group(1)), int(m.group(2)), m.group(3)
            if year and len(year) == 2:
                year = "20" + year
    if year:
        try:
            return date(int(year), month, day)
        except ValueError:
            return None
    return _resolve_year(month, day, sent)


def parse_when(when: str, sent: datetime | None) -> tuple[str, str]:
    """Return (ISO date or "", start time like "7:30 PM" or "") for an event."""
    text = (when or "").strip()
    if not text:
        return "", ""
    t = _TIME.search(text)
    start = f"{int(t.group(1))}:{t.group(2) or '00'} {t.group(3).upper()}M" if t and 1 <= int(t.group(1)) <= 12 else ""
    if _SPAN.search(text):
        return "", start
    sent_day = (sent or datetime.now()).date()
    found = _found_date(text, sent_day)
    relative = _RELATIVE.search(text) if found is None else None
    if relative:
        found = sent_day + timedelta(days=1 if relative.group(1).lower() == "tomorrow" else 0)
    return (found.isoformat() if found else ""), start
