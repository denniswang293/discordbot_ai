"""Read the public Google Finance quote page for 0050."""

import datetime as dt
import re
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup


QUOTE_URL = "https://www.google.com/finance/quote/0050:TPE"
TAIPEI = ZoneInfo("Asia/Taipei")


def _number(value: str) -> float:
    cleaned = value.replace("NT$", "").replace(",", "").replace("−", "-").strip()
    match = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)([KMB]?)", cleaned)
    if match is None:
        raise ValueError(f"Invalid quote value: {value}")
    number, suffix = match.groups()
    scale = {"": 1, "K": 1_000, "M": 1_000_000, "B": 1_000_000_000}
    return float(number) * scale[suffix]


def parse_quote(html: str, now: dt.datetime) -> dict:
    page = BeautifulSoup(html, "html.parser")
    header = page.select_one(".zhtAvb")
    if header is None:
        raise ValueError("Google Finance quote header missing")
    price_element = header.select_one('[jsname="Pdsbrc"]')
    change_element = header.select_one('[jsname="xnruHf"]')
    time_element = header.select_one(".jZZ2de")
    if price_element is None or change_element is None or time_element is None:
        raise ValueError("Google Finance quote fields missing")

    timestamp = " ".join(time_element.get_text().split())
    match = re.fullmatch(
        r"([A-Za-z]{3} \d{1,2}), (?:(\d{4}), )?(\d{1,2}:\d{2}:\d{2} [AP]M) GMT\+8\s*·\s*TWD",
        timestamp,
    )
    if match is None:
        raise ValueError("Google Finance quote timestamp format changed")
    day, year, clock = match.groups()
    now = now.astimezone(TAIPEI)
    quote_time = dt.datetime.strptime(f"{year or now.year} {day} {clock}", "%Y %b %d %I:%M:%S %p")
    quote_time = quote_time.replace(tzinfo=TAIPEI)
    if year is None and quote_time.month == 12 and now.month == 1:
        quote_time = quote_time.replace(year=now.year - 1)

    stats = {}
    for row in page.select(".KxsRFb"):
        label = row.select_one(".SwQK7")
        value = row.select_one(".dO6ijd")
        if label is not None and value is not None:
            stats.setdefault(label.get_text(strip=True), value.get_text(strip=True))

    price = _number(price_element.get_text(strip=True))
    previous_close = price - _number(change_element.get_text(strip=True))
    day_open, day_high, day_low, volume = (
        _number(stats[label]) for label in ("Open", "High", "Low", "Volume")
    )
    if previous_close <= 0 or volume < 0 or not (
        0 < day_low <= min(price, day_open) <= max(price, day_open) <= day_high
    ):
        raise ValueError("Google Finance quote values are inconsistent")
    return {
        "price": price, "previous_close": previous_close, "quote_time": quote_time,
        "open": day_open, "high": day_high, "low": day_low, "volume": volume,
    }


def fetch_quote(now: dt.datetime) -> dict:
    response = requests.get(QUOTE_URL, params={"hl": "en"}, timeout=(3, 8))
    response.raise_for_status()
    return parse_quote(response.text, now)
