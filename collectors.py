import json
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

from deals import Evidence, PRICE, PROMO, valid_url


USER_AGENT = "AI-Deals-Monitor/1.1 (+https://github.com/Durijx/AI-Deals-Monitor)"
FEED_DAYS = 7
MAX_FEED_BYTES = 2_000_000
MAX_ENTRIES = 50
TRANSIENT = {408, 425, 500, 502, 503, 504}
BLOCKED_PAGE = re.compile(r"just a moment|access denied|verify you are human|attention required|captcha", re.I)


class SourceError(Exception):
    pass


class HTTPError(SourceError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"HTTP {status}")


class NoContent(SourceError):
    pass


class TransientSourceError(SourceError):
    pass


class TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain_text(value, limit):
    if not isinstance(value, str):
        return ""
    parser = TextParser()
    parser.feed(value[:10_000])
    parser.close()
    return " ".join(" ".join(parser.parts).split())[:limit]


def check_status(status):
    if status != 200:
        raise HTTPError(status)


def retry(operation, name, connection_errors):
    for attempt in (1, 2):
        try:
            return operation()
        except HTTPError as error:
            if attempt == 2 or error.status not in TRANSIENT:
                raise
            reason = str(error)
        except connection_errors as error:
            if attempt == 2:
                raise
            reason = type(error).__name__
        print(f"{name} RETRY {reason}")
        time.sleep(1)


def static_page(url):
    from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError, Timeout as CurlTimeout
    from scrapling.fetchers import Fetcher

    try:
        return Fetcher.get(url, timeout=10, retries=1, max_redirects=5, follow_redirects=True,
                           impersonate=None, stealthy_headers=False, headers={"User-Agent": USER_AGENT})
    except (CurlConnectionError, CurlTimeout) as error:
        raise TransientSourceError(type(error).__name__) from error


def rendered_page(url):
    from scrapling.fetchers import DynamicFetcher

    return DynamicFetcher.fetch(url, headless=True, timeout=10_000, wait=750, retries=1,
                                google_search=False, useragent=USER_AGENT)


def extract_lines(page):
    check_status(page.status)
    if any(BLOCKED_PAGE.search(node.get_all_text()) for node in page.css("title, h1")):
        raise SourceError("access challenge")
    lines = {" ".join(node.get_all_text().split())[:700] for node in page.css("h1, h2, h3, p, li, tr")}
    result = sorted(line for line in lines if PROMO.search(line) or PRICE.search(line))[:300]
    if not result:
        raise NoContent("no relevant text")
    return result


def collect_page(source, *, static=static_page, render=rendered_page):
    try:
        lines = retry(lambda: extract_lines(static(source["url"])), source["name"], (TransientSourceError,))
        return "static", lines
    except NoContent:
        if not source.get("dynamic"):
            raise
    print(f"{source['name']} FALLBACK dynamic")
    return "dynamic", extract_lines(render(source["url"]))


def fetch_bytes(url, params=None, accept="*/*", *, max_bytes=MAX_FEED_BYTES):
    import requests

    def request():
        with requests.get(url, params=params, stream=True, timeout=(5, 12),
                          headers={"User-Agent": USER_AGENT, "Accept": accept}) as response:
            check_status(response.status_code)
            body = bytearray()
            for chunk in response.iter_content(32_768):
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise SourceError("feed exceeds size limit")
            return bytes(body)

    return retry(request, urlsplit(url).hostname, (requests.ConnectionError, requests.Timeout))


def published_at(value):
    try:
        timestamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        try:
            timestamp = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    return timestamp.replace(tzinfo=timestamp.tzinfo or timezone.utc)


def rss_entries(payload):
    if re.search(rb"<!\s*(?:DOCTYPE|ENTITY)", payload, re.I):
        raise SourceError("unsupported feed declaration")
    root = ElementTree.fromstring(payload)
    namespace = "{http://www.w3.org/2005/Atom}"
    if root.tag == "rss" and root.find("channel") is not None:
        return [(item.findtext("title"), item.findtext("description"), item.findtext("link"),
                 item.findtext("pubDate"), "") for item in root.findall("channel/item")[:MAX_ENTRIES]]
    if root.tag == f"{namespace}feed":
        items = []
        for item in root.findall(f"{namespace}entry")[:MAX_ENTRIES]:
            link = next((link.get("href") for link in item.findall(f"{namespace}link")
                         if link.get("rel", "alternate") == "alternate"), None)
            items.append((item.findtext(f"{namespace}title"), item.findtext(f"{namespace}summary"), link,
                          item.findtext(f"{namespace}published") or item.findtext(f"{namespace}updated"), ""))
        return items
    raise SourceError("unrecognized RSS/Atom feed")


def api_entries(source, payload):
    if source["kind"] == "hn":
        if not isinstance(payload, dict) or not isinstance(payload.get("hits"), list):
            raise SourceError("unrecognized Hacker News response")
        entries = []
        for item in payload["hits"][:MAX_ENTRIES]:
            if isinstance(item, dict) and str(item.get("objectID", "")).isdigit():
                discussion = f"https://news.ycombinator.com/item?id={item['objectID']}"
                entries.append((item.get("title"), "", item.get("url") or discussion,
                                item.get("created_at"), discussion))
        return entries
    if not isinstance(payload, list):
        raise SourceError("unrecognized DEV response")
    return [(item.get("title"), item.get("description"), item.get("canonical_url") or item.get("url"),
             item.get("published_timestamp"), item.get("url", ""))
            for item in payload[:MAX_ENTRIES] if isinstance(item, dict)]


def collect_feed(source, now, *, fetch=fetch_bytes):
    cutoff = now - timedelta(days=FEED_DAYS)
    if source["kind"] == "rss":
        items = rss_entries(fetch(source["url"]))
    else:
        params = dict(source["params"])
        accept = "application/vnd.forem.api-v1+json" if source["kind"] == "dev" else "application/json"
        if source["kind"] == "hn":
            params["numericFilters"] = f"created_at_i>{int(cutoff.timestamp())}"
        items = api_entries(source, json.loads(fetch(source["url"], params=params, accept=accept)))

    evidence = []
    for raw_title, raw_detail, raw_url, raw_date, discussion in items:
        published = published_at(raw_date)
        if published is None or not cutoff <= published <= now + timedelta(hours=1):
            continue
        title, detail = plain_text(raw_title, 300), plain_text(raw_detail, 350)
        url = urljoin(source["url"], raw_url) if isinstance(raw_url, str) and raw_url else ""
        if title and valid_url(url) and PROMO.search(f"{title} {detail}"):
            evidence.append(Evidence(source["name"], source["type"], url, title, detail, article=True,
                                     discussion_url=discussion if valid_url(discussion) else ""))
    return evidence
