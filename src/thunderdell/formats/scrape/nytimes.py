"""Scrape NYTimes bibliographic data from its RSS feeds or the Wayback Machine.

nytimes.com returns 403 to non-browser clients, and the NYT sunset its APIs
(keys stop working 2027-01-04). So look for the article, in order, in:

1. the public RSS feeds (about a week of articles) for its URL sections and
   the homepage;
2. the newest Internet Archive snapshot's metadata (byline, date, title);
3. the date and slug in the URL itself (author UNKNOWN).

https://github.com/reagle/thunderdell
"""

__author__ = "Joseph Reagle"
__copyright__ = "Copyright (C) 2009-2026 Joseph Reagle"
__license__ = "GPLv3"
__version__ = "2.1"


import gzip
import logging
import re
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlparse

import arrow
import requests
from lxml import etree

from thunderdell.change_case import sentence_case
from thunderdell.utils.text import smart_to_markdown
from thunderdell.utils.web import unescape_entities, xpath_strings

from .default import ScrapeDefault

log = logging.getLogger(__name__)

RSS_FEED = "https://rss.nytimes.com/services/xml/rss/nyt/{}.xml"
WAYBACK_AVAILABLE = "https://archive.org/wayback/available?url="
HEADERS = {"User-Agent": "Thunderdell/BusySponge"}
URL_DATE_RE = re.compile(r"nytimes\.com/(?:[a-z]+/)?(\d{4})/(\d{2})/(\d{2})/")
DC = "{http://purl.org/dc/elements/1.1/}"


def date_from_url(url: str) -> str:
    """Return YYYYMMDD from an NYT article URL, or "" if it has none.

    >>> date_from_url("https://www.nytimes.com/2025/10/17/nyregion/x-y.html")
    '20251017'
    >>> date_from_url("https://www.nytimes.com/live/2024/11/05/us/x.html")
    '20241105'
    >>> date_from_url("https://www.nytimes.com/section/technology")
    ''
    """
    if m := URL_DATE_RE.search(url):
        return "".join(m.groups())
    return ""


def title_from_url(url: str) -> str:
    """Return a rough title from the URL slug.

    >>> title_from_url("https://www.nytimes.com/2025/10/17/nyregion/wikipedia-gunman.html")
    'Wikipedia gunman'
    """
    slug = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".html")
    return slug.replace("-", " ").capitalize() or "UNKNOWN TITLE"


def feed_names(url: str) -> list[str]:
    """Return candidate RSS feed names: URL sections, innermost first, then HomePage.

    >>> feed_names("https://www.nytimes.com/2026/03/18/business/media/x.html")
    ['Media', 'Business', 'HomePage']
    >>> feed_names("https://www.nytimes.com/2025/10/17/nyregion/x.html")
    ['Nyregion', 'HomePage']
    """
    parts = urlparse(url).path.strip("/").split("/")[:-1]  # drop the slug
    sections = [p.capitalize() for p in parts if p.isalpha() and p != "live"]
    return [*reversed(sections), "HomePage"]


def clean_byline(byline: str) -> str:
    """Turn an NYT byline into a comma-separated author list.

    >>> clean_byline("By Tiffany Hsu and Ken Bensinger")
    'Tiffany Hsu, Ken Bensinger'
    >>> clean_byline("Ann Lee, Bo Kim and Cy Park")
    'Ann Lee, Bo Kim, Cy Park'
    """
    author = byline.strip().removeprefix("By ").removeprefix("by ")
    return author.replace(" and ", ", ").strip()


def clean_title(title: str) -> str:
    """Drop the site suffix, straighten quotes, and sentence-case.

    >>> clean_title("Wikipedia Volunteers Avert Tragedy - The New York Times")
    'Wikipedia volunteers avert tragedy'
    """
    title = unescape_entities(title.strip()).removesuffix(" - The New York Times")
    return sentence_case(smart_to_markdown(title)).strip()


def ny_date(timestamp: str) -> str:
    """Return YYYYMMDD in New York time for an ISO or RFC 822 timestamp.

    NYT stamps UTC, so a late-evening article would otherwise get tomorrow.

    >>> ny_date("2025-10-18T02:28:15.000Z")
    '20251017'
    >>> ny_date("Wed, 02 Dec 2026 03:56:59 +0000")
    '20261201'
    """
    try:
        moment = arrow.get(timestamp)
    except arrow.parser.ParserError:
        moment = arrow.get(parsedate_to_datetime(timestamp))
    return moment.to("America/New_York").format("YYYYMMDD")


def fetch_rss_item(url: str) -> dict[str, str] | None:
    """Return the article's metadata from an NYT RSS feed, or None if not listed."""
    for name in feed_names(url):
        try:
            resp = requests.get(RSS_FEED.format(name), headers=HEADERS, timeout=15)
        except requests.RequestException as err:
            log.warning(f"RSS feed {name} failed: {err}")
            continue
        if resp.status_code != 200:
            log.info(f"no RSS feed named {name} ({resp.status_code})")
            continue
        try:
            channel = etree.fromstring(resp.content)
        except etree.XMLSyntaxError:
            continue
        for item in channel.iter("item"):
            if (item.findtext("link") or "").split("?")[0] == url:
                print(f"Using RSS feed {name}")
                return {
                    "title": item.findtext("title") or "",
                    "author": item.findtext(f"{DC}creator") or "",
                    "date": item.findtext("pubDate") or "",
                    "excerpt": item.findtext("description") or "",
                }
    return None


def fetch_snapshot(url: str) -> dict[str, str] | None:
    """Return the article's metadata from its newest Wayback snapshot, or None."""
    try:
        resp = requests.get(
            WAYBACK_AVAILABLE + quote(url, safe=""), headers=HEADERS, timeout=30
        )
        resp.raise_for_status()
        snap = resp.json()["archived_snapshots"].get("closest", {})
        if not snap.get("available") or str(snap.get("status")) != "200":
            return None
        # "id_" asks for the original page, without the Wayback toolbar.
        snap_url = re.sub(r"/web/(\d+)/", r"/web/\1id_/", snap["url"], count=1)
        page = requests.get(snap_url, headers=HEADERS, timeout=30)
        page.raise_for_status()
    except (requests.RequestException, ValueError, KeyError) as err:
        log.warning(f"Wayback lookup failed for {url}: {err}")
        return None
    content = page.content
    if content[:2] == b"\x1f\x8b":  # archived gzip body without a header
        content = gzip.decompress(content)
    print(f"Using Wayback snapshot {snap_url}")
    tree = etree.fromstring(content, etree.HTMLParser(encoding="utf-8"))

    def meta(*paths: str) -> str:
        for path in paths:
            if found := xpath_strings(tree, path):
                return found[0].strip()
        return ""

    return {
        "title": meta("//meta[@property='og:title']/@content", "//title/text()"),
        "author": meta("//meta[@name='byl']/@content"),
        "date": meta("//meta[@property='article:published_time']/@content"),
        "excerpt": meta(
            "//meta[@name='description']/@content",
            "//meta[@property='og:description']/@content",
        ),
    }


class ScrapeNYT(ScrapeDefault):
    """Scraper for NYT, via RSS feeds or the Wayback Machine."""

    def __init__(self, url, comment):
        print("Scraping NYT", end="\n")
        # Not ScrapeDefault.__init__: nytimes.com itself returns 403.
        self.url = url.split("?")[0]  # remove query parameters from the URL
        self.comment = comment
        self.meta = fetch_rss_item(self.url) or fetch_snapshot(self.url) or {}
        if not self.meta:
            print("WARNING: not in RSS or Wayback; author UNKNOWN, title from URL")

    def get_biblio(self):
        biblio = {
            "author": self.get_author(),
            "title": self.get_title(),
            "c_newspaper": "New York Times",
            "date": self.get_date(),
            "permalink": self.url,
            "excerpt": self.get_excerpt(),
            "comment": self.comment,
            "url": self.url,
        }
        return biblio

    def get_author(self):
        byline = self.meta.get("author", "")
        return clean_byline(byline) if byline else "UNKNOWN"

    def get_title(self):
        title = self.meta.get("title", "")
        return clean_title(title) if title else title_from_url(self.url)

    def get_date(self):
        # The URL's date is the original one; RSS pubDate changes on re-promotion.
        if url_date := date_from_url(self.url):
            return url_date
        if stamp := self.meta.get("date"):
            return ny_date(stamp)
        return arrow.now().format("YYYYMMDD")

    def get_excerpt(self):
        return self.meta.get("excerpt", "").strip()
