"""Recognize company financial events from publisher-supplied metadata and headers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from email.utils import parsedate_to_datetime
from itertools import pairwise
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

_QUARTERS = {"first": "1", "second": "2", "third": "3", "fourth": "4"}
_QUARTER = r"(?:Q[1-4]|(?:first|second|third|fourth|[1-4](?:st|nd|rd|th))[ -]+quarter)"
_FISCAL = r"(?:FY|fiscal(?:\s+year)?)\s*['’]?\s*"
_YEAR = r"(?:19\d{2}|20\d{2})"
_PERIOD_JOIN = r"[\s,/-]*(?:of\s+)?"
_PERIOD_PATTERNS = (
    re.compile(rf"\b(?P<quarter>{_QUARTER}){_PERIOD_JOIN}{_FISCAL}(?P<year>{_YEAR}|\d{{2}})\b", re.I),
    re.compile(rf"\b{_FISCAL}(?P<year>{_YEAR}|\d{{2}}){_PERIOD_JOIN}(?P<quarter>{_QUARTER})\b", re.I),
    re.compile(rf"\b(?P<quarter>{_QUARTER}){_PERIOD_JOIN}(?P<year>{_YEAR})\b", re.I),
    re.compile(rf"\b(?P<year>{_YEAR}){_PERIOD_JOIN}(?P<quarter>{_QUARTER})\b", re.I),
    re.compile(rf"\b{_FISCAL}(?P<year>{_YEAR}|\d{{2}})\b", re.I),
)
_PERIOD_SUFFIX = re.compile(rf"\b(?:{_QUARTER}|{_FISCAL}\d{{2,4}}|{_YEAR})\b", re.I)

_MONTHS = {
    name: month for month, name in enumerate(
        ("january", "february", "march", "april", "may", "june", "july", "august",
         "september", "october", "november", "december"), 1,
    )
}
_MONTH = r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
_LONG_DATE = rf"(?P<month>{_MONTH})\.?\s+(?P<day>\d{{1,2}}),?\s+(?P<year>{_YEAR})"
_DATELINE = re.compile(rf"^[^\d]{{0,120}}?(?P<stamp>{_LONG_DATE})\s*(?:\([^)]{{1,65}}\)\s*)?(?:--?|[—–])", re.I)
_ISO_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T\s]|$)")

_CALL = re.compile(r"\b(?:earnings|results)\s+(?:conference\s+)?(?:call|webcast)\b|\b(?:conference\s+call|webcast)\b.{0,85}\b(?:earnings|financial results)\b", re.I)
_RELEASE = re.compile(
    rf"\b(?:earnings release|financial results for|(?:announces?|reports?|releases?|posts?|publishes?)\s+"
    rf"(?:its\s+)?(?:(?:{_QUARTER}(?:\s+{_YEAR})?|quarterly|annual|full[ -]year|{_FISCAL}{_YEAR})\s+"
    r"(?:financial )?(?:results|earnings)|financial results|earnings))\b", re.I,
)
_FORM = re.compile(r"\b(?:form\s+10[ -]?|10-)(?P<form>q|k)\b", re.I)
_PDF_FORM = re.compile(r"\b10\s?(?P<form>q|k)\b", re.I)
_SEC_COVER = re.compile(r"\bUNITED STATES\s+SECURITIES AND EXCHANGE COMMISSION\b.{0,80}\bFORM\s+10[ -]?(?P<form>q|k)\b", re.I)
_IR_ACTION = re.compile(
    r"\b(?:cash dividend|quarterly dividend|dividend declaration|declares? (?:a )?dividend|"
    r"share(?:s| stock)? repurchase|stock buyback|(?:shareholder|stockholder) meeting|"
    r"investor (?:day|(?:relations )?(?:update|announcement|presentation))|board appointment|"
    r"appoints?\b.{0,55}\b(?:board of directors|chief executive officer|chief financial officer))\b", re.I,
)
_IR_SECTION = re.compile(r"\binvestor[ -]relations\b|\bsec filings\b", re.I)
_IR_TOPIC = re.compile(r"\b(?:corporate strategy|merger|acquisition|board|executive|shareholder|investor|capital allocation|stock split)\b", re.I)
_SECONDARY = re.compile(r"^(?:how\b|what\b|why\b|understanding\b|analyzing\b|analysis\b|tutorial\b|podcast\b)|\b(?:call|filing|earnings)\s+(?:analysis|preview|recap|review|reaction)\b", re.I)
_ISSUER_VERB = re.compile(r"\s+(?:announces|reports|releases|posts|publishes|sets|schedules|declares|files|hosts|to\s+(?:report|announce|hold|host|webcast))\b", re.I)
_MARKET_SYMBOL = re.compile(r"\(\s*(?:(?:NASDAQ(?:\s+GS)?|NYSE(?:\s+AMERICAN)?|OTC(?:QX|QB)?|TSX(?:V)?|LSE|ASX|HKEX)\s*:\s*)([A-Z0-9][A-Z0-9.\-]{0,9})\s*\)", re.I)
_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9.\-]{0,9}")
_TITLE_SYMBOL = re.compile(r"\s+\(([A-Z][A-Z.]{0,5})\)\s*$")
_ISSUER_LABEL = r"issuer|company|registrant"
_TICKER_LABEL = r"ticker(?: symbol)?|trading symbol"
_PERIOD_LABEL = r"(?:fiscal|reporting) period"
_DATE_LABEL = r"date|published(?: date)?|publication date|release date|fil(?:ed|ing date)"
_HEADER_LABELS = rf"{_ISSUER_LABEL}|{_TICKER_LABEL}|{_PERIOD_LABEL}|{_DATE_LABEL}"
_ANNUAL_COVER = re.compile(rf"\bfor the fiscal year ended\s+(?:{_LONG_DATE}|(?P<iso>{_YEAR})-\d{{2}}-\d{{2}})\b", re.I)
_REGISTRANT = re.compile(r"^\(?exact name of registrant\b", re.I)
_PUBLISHER_NAME = re.compile(r"^(.+?)\s+(?:investor relations|investor news|investor center|newsroom)(?:\s*[-|].*)?$", re.I)


def normalize_published_date(value: str) -> str:
    """Normalize explicit publisher dates without assigning a timezone or fiscal period."""
    value = value.strip()
    if not value:
        return ""
    try:
        if match := _ISO_DATE.match(value):
            return date.fromisoformat(match[1]).isoformat()
        if re.fullmatch(r"\d{8}", value):
            return date.fromisoformat(value).isoformat()
        if match := re.fullmatch(_LONG_DATE, value, re.I):
            month = next(number for name, number in _MONTHS.items() if name.startswith(match["month"].lower()))
            return date(int(match["year"]), month, int(match["day"])).isoformat()
        return parsedate_to_datetime(value).date().isoformat()
    except (ValueError, OverflowError):
        return ""


def _fiscal_period(text: str) -> str:
    periods = [match for pattern in _PERIOD_PATTERNS if (match := pattern.search(text))]
    if not periods:
        return ""
    match = min(periods, key=lambda current: (current.start(), -len(current[0])))
    year = match["year"] if len(match["year"]) == 4 else f"20{match['year']}"
    year_text = f"FY{year}" if re.search(_FISCAL, match[0], re.I) else year
    quarter = match.groupdict().get("quarter")
    if quarter:
        token = quarter.lower().split()[0].split("-")[0]
        number = _QUARTERS.get(token, token[-1] if token.startswith("q") else token[0])
        return f"Q{number} {year_text}"
    return year_text


def _metadata_value(metadata: Mapping[str, Any], *keys: str) -> str:
    return next((value.strip() for key in keys if isinstance(value := metadata.get(key), str) and value.strip()), "")


def _from_header(lines: list[str], label: str) -> str:
    pattern = re.compile(
        rf"\b(?:{label})(?:\*\*)?\s*:\s*(.+?)(?=\s+(?:(?:{_HEADER_LABELS})\s*:|for the (?:fiscal|quarterly|annual)\b)|$)", re.I,
    )
    return next((match[1].strip() for line in lines if (match := pattern.search(line))), "")


def _event(text: str) -> tuple[str, re.Match[str]] | tuple[str, None]:
    for kind, pattern in (("earnings_call", _CALL), ("earnings_release", _RELEASE), ("form", _FORM)):
        if match := pattern.search(text):
            return (f"10-{match['form'].lower()}" if kind == "form" else kind), match
    return "", None


def _company_name(candidate: str) -> str:
    candidate = _MARKET_SYMBOL.sub("", candidate)
    candidate = _TITLE_SYMBOL.sub("", candidate)
    candidate = re.sub(r"[’']s$", "", " ".join(candidate.split()).strip(" ,-:–—|"))
    publisher, separator, subject = candidate.partition(" - ")
    if separator and publisher.casefold().startswith(subject.casefold()):
        candidate = subject
    if candidate.casefold() in {"the company", "our company", "the issuer", "annual report", "quarterly report"}:
        return ""
    return candidate if re.fullmatch(r"[^\W\d_][\w .,&’'()/-]{0,90}", candidate) else ""


def _title_company(title: str, marker: re.Match[str] | None) -> str:
    issuer = _ISSUER_VERB.split(title, maxsplit=1)
    if len(issuer) == 2:
        return _company_name(issuer[0])
    if marker:
        prefix = _PERIOD_SUFFIX.split(title[:marker.start()], maxsplit=1)[0]
        prefix = re.sub(r"\s+(?:annual|quarterly) report(?: on)?\s*$", "", prefix, flags=re.I)
        if company := _company_name(prefix):
            return company
        suffix = re.split(r"\s[–—|:-]\s", title[marker.end():], maxsplit=1)
        if len(suffix) == 2:
            return _company_name(suffix[1])
    return ""


def _issuer_from_header(lines: list[str]) -> str:
    if name := _from_header(lines, _ISSUER_LABEL):
        return name
    for previous, line in pairwise(lines):
        if _REGISTRANT.match(line):
            return previous
    return ""


def extract_earnings_context(
    *, url: str, title: str, metadata: Mapping[str, Any] | None = None, body: str = "",
) -> dict[str, str] | None:
    """Classify a primary financial document and extract only attributable fields."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        parsed = urlsplit("")
    host = parsed.hostname or ""
    if host.removeprefix("www.") in {"arxiv.org", "export.arxiv.org"} or _SECONDARY.search(title):
        return None
    metadata = metadata or {}
    basename = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1])
    slug = re.sub(r"[_-]+", " ", basename)
    # Markdown front matter repeats the title and adapter URL. Use only the document header.
    if body.startswith("---\n"):
        body = body.split("\n---\n", 1)[-1]
    opening = [line.strip()[:400] for line in body[:8000].splitlines() if line.strip()][:20]
    lines = [line.lstrip(" #*-\t") for line in opening]
    headings = [line.lstrip("# ") for line in opening if line.startswith("#")]
    description = _metadata_value(metadata, "description", "shownotes")[:800]
    publisher = re.sub(r"^(?:news|press releases?)\s*[-|:]\s*", "", _metadata_value(metadata, "publisher", "site_name"), flags=re.I)
    section = _metadata_value(metadata, "section")

    event_type, marker = _event(title)
    if not event_type:
        event_type, _ = _event(slug)
    if not event_type and basename.lower().endswith(".pdf") and (form := _PDF_FORM.search(slug)):
        event_type = f"10-{form['form'].lower()}"
    if not event_type and (form := _SEC_COVER.search(" ".join(lines))):
        event_type = f"10-{form['form'].lower()}"
    if not event_type:
        for line in lines:
            if re.match(r"(?:form\s+10|earnings call|earnings release|(?:Q[1-4]|FY\d+).{0,24}(?:earnings call|earnings release))\b", line, re.I):
                event_type, _ = _event(line)
                break
    if not event_type:
        marker = _IR_ACTION.search(title)
        ir_topic = (host.startswith("ir.") or "/ir/" in parsed.path.lower()) and _IR_TOPIC.search(title)
        if marker or ((_IR_SECTION.search(section) or ir_topic) and _ISSUER_VERB.search(title)):
            event_type = "ir_release"
    if not event_type:
        return None

    market_text = next((text for text in (title, *lines, description) if _MARKET_SYMBOL.search(text)), "")
    listing = _MARKET_SYMBOL.search(market_text)
    ticker = _metadata_value(metadata, "ticker", "ticker_symbol", "trading_symbol") or _from_header(lines, _TICKER_LABEL)
    ticker = ticker.strip("$").upper()
    market_issuer = re.split(r"\s(?:--|[—–])\s", market_text[:listing.start()])[-1] if listing else ""
    title_prefix = _PERIOD_SUFFIX.split(title[:marker.start()], maxsplit=1)[0] if marker else ""
    title_symbol = _TITLE_SYMBOL.search(title_prefix.strip())
    publisher_name = _PUBLISHER_NAME.match(publisher)
    company = (
        _company_name(_metadata_value(metadata, "company", "issuer", "registrant"))
        or _company_name(_issuer_from_header(lines))
        or _title_company(title, marker)
        or _company_name(market_issuer)
        or (_company_name(publisher_name[1]) if publisher_name else "")
    )
    if not company:
        return None
    result = {"company": company, "event_type": event_type}
    if _SYMBOL.fullmatch(ticker):
        result["ticker"] = ticker
    elif listing:
        result["ticker"] = listing[1].upper()
    elif title_symbol:
        result["ticker"] = title_symbol[1]

    period_sources = (_metadata_value(metadata, "fiscal_period"), _from_header(lines, _PERIOD_LABEL), title, slug, *headings)
    if period := next((period for text in period_sources if (period := _fiscal_period(text))), ""):
        result["fiscal_period"] = period
    elif event_type == "10-k" and (annual := _ANNUAL_COVER.search("\n".join(lines))):
        result["fiscal_period"] = f"FY{annual['year'] or annual['iso']}"

    date_sources = (
        _metadata_value(metadata, "published_date", "publication_date"),
        _metadata_value(metadata, "published", "date_published", "filing_date"),
        _from_header(lines, _DATE_LABEL),
        (parse_qs(parsed.query).get("pubDate") or [""])[0],
    )
    published = next((normalized for value in date_sources if (normalized := normalize_published_date(value))), "")
    if not published:
        published = next((normalize_published_date(match["stamp"]) for line in lines if (match := _DATELINE.match(line))), "")
    if published:
        result["published_date"] = published
    return result
