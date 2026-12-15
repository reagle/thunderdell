#!/usr/bin/env python3
"""Process raindrop.io highlights into format accepted by `extract_dictation.py`.

Highlights come either from per-article export files or, with `--api`, straight
from the raindrop.io API: every bookmark with highlights outside the `done`
collection is logged, then (after confirmation) moved into `done`.
"""

__author__ = "Joseph Reagle"
__copyright__ = "Copyright (C) 2009-2023 Joseph Reagle"
__license__ = "GLPv3"
__version__ = "1.1"

# TODO: 2024-10-18 : add DOI ability since some papers are web pages

import argparse
import logging
import re
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any

import requests
from send2trash import send2trash  # type: ignore

import thunderdell.utils.web as uw
from thunderdell import busy
from thunderdell.change_case import sentence_case
from thunderdell.formats.scrape.nytimes import title_from_url
from thunderdell.utils.text import smart_to_markdown

HOME = Path.home()
URL_RE = re.compile(r"https?://\S+")
API_BASE = "https://api.raindrop.io/rest/v1"
DONE_COLLECTION = "done"
PER_PAGE = 50  # API maximum
# Titles of bot-check or error pages served instead of the article
BAD_TITLE_RE = re.compile(
    r"please hold|just a moment|attention required|access denied|are you a robot"
    r"|unknown title|^\W*$",
    re.IGNORECASE,
)


def process_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command line arguments."""
    arg_parser = argparse.ArgumentParser(
        description="""Format raindrop.io annotations for use with
        extract_dictation.py in https://github.com/reagle/thunderdell
        """,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    arg_parser.add_argument(
        "-p",
        "--publish",
        action="store_true",
        default=False,
        help="Publish to social networks (can also `-p` in editor).",
    )

    # positional arguments
    arg_parser.add_argument(
        "file_names",
        nargs="*",
        type=Path,
        metavar="FILE_NAMES",
        help="One or more raindrop.io export files to process.",
    )
    # optional arguments
    arg_parser.add_argument(
        "-a",
        "--api",
        action="store_true",
        default=False,
        help=f"Fetch highlights from the raindrop.io API (token RAINDROP_TOKEN)\n"
        f"for bookmarks not in collection '{DONE_COLLECTION}', then offer\n"
        f"to move them there.",
    )
    arg_parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        default=False,
        help="With --api, print what would be logged; log and move nothing.",
    )
    arg_parser.add_argument(
        "-L",
        "--log-to-file",
        action="store_true",
        default=False,
        help="Log messages to %(prog)s.log instead of stderr.",
    )
    arg_parser.add_argument(
        "-V",
        "--verbose",
        action="count",
        default=0,
        help="Increase verbosity (can be used multiple times). -V for WARNING, -VV for INFO, -VVV for DEBUG.",
    )
    arg_parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    args = arg_parser.parse_args(argv)  # Use provided argv or sys.argv[1:]
    if not args.api and not args.file_names:
        arg_parser.error("give FILE_NAMES or --api")

    # Configure logging
    log_level = max(
        logging.CRITICAL - (args.verbose * 10), logging.DEBUG
    )  # Default: CRITICAL
    log_format = "%(levelname).4s %(funcName).10s:%(lineno)-4d| %(message)s"
    log_config = {"level": log_level, "format": log_format}
    if args.log_to_file:
        log_config["filename"] = Path(sys.argv[0]).stem + ".log"
        log_config["filemode"] = "w"
    else:
        log_config["stream"] = sys.stderr

    logging.basicConfig(**log_config)

    logging.debug(f"Log level set to: {logging.getLevelName(log_level)}")
    logging.debug(f"Parsed arguments: {args}")

    return args


def open_url_silent(url: str) -> None:
    """Open a URL in a web browser silently.

    Avoiding stderr output and blocking on macOS.
    """
    logging.info(f"Opening URL in browser: {url}")
    try:
        if sys.platform == "darwin":  # macOS
            subprocess.Popen(
                ["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        else:
            webbrowser.open(url)
    except (OSError, webbrowser.Error) as e:
        logging.error(f"Failed to open URL {url}: {e}")


def process_single_file(args: argparse.Namespace, file_path: Path) -> bool:
    """Process a single file for highlights and annotations; True if logged."""
    logging.info(f"Processing file: {file_path}")
    url = ""
    comment_lines: list[str] = [""]  # Start with an empty line for potential summary

    try:
        file_content = file_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logging.error(f"File not found: {file_path}. Skipping.")
        return False
    except Exception as e:
        logging.exception(f"Error reading file {file_path}: {e}")
        return False

    # First pass: find the URL
    for line in file_content.splitlines():
        if match := URL_RE.search(line):
            url = match.group()
            logging.info(f"URL found: {url}")
            break  # Stop after finding the first URL
    else:
        logging.error(f"No URL found in {file_path}. Skipping processing logic.")
        return False  # Cannot proceed without a URL

    # Second pass: process lines for comments/excerpts
    for line in file_content.splitlines():
        line = line.strip()
        if not line or URL_RE.search(
            line
        ):  # Skip empty lines and lines containing the URL
            continue

        # Lines starting with "- " are treated as excerpts
        if line.startswith("- "):
            comment_lines.append(line[2:].strip())
        # Other non-empty lines are treated as annotations, marked with ", "
        else:
            comment_lines.append(f", {line}")

    text = "\n".join(comment_lines)
    return log_entry(args, url, text)


def scrape_failed(title: str | None, url: str) -> bool:
    """Return True if a scraped title is missing, a bot-check page, or the slug.

    >>> scrape_failed("Please hold a moment… -", "https://x.com/a")
    True
    >>> scrape_failed("Ai college education",
    ...     "https://www.nytimes.com/2026/12/14/opinion/ai-college-education.html?x=1")
    True
    >>> scrape_failed("Forget grit", "https://x.com/forget-grit-essay")
    False
    """
    if not title or BAD_TITLE_RE.search(title):
        return True
    return title == title_from_url(url.split("?")[0])


def clean_raindrop_title(title: str) -> str:
    """Drop a section prefix and site suffix, then sentence-case.

    >>> clean_raindrop_title("Opinion | Why Students Stopped Reading - The Times")
    'Why students stopped reading'
    >>> clean_raindrop_title("Forget Grit")
    'Forget grit'
    """
    title = re.sub(r"^\w+ \| ", "", title.strip())  # "Opinion | "
    title = re.sub(r" [-|–—] [^-|–—]{1,40}$", "", title)  # " - Site Name"
    return sentence_case(smart_to_markdown(title)).strip()


def log_entry(
    args: argparse.Namespace, url: str, text: str, fallback_title: str = ""
) -> bool:
    """Scrape URL and log it with comment text to the mindmap; True if logged.

    If the scraped title looks failed, use fallback_title (e.g., raindrop.io's).
    """
    logging.debug(f"Generated comment text:\n{text}")

    # Open URL in browser and process with busy.py logic
    try:
        open_url_silent(url)
        scraper = busy.get_scraper(url, text)
        biblio = scraper.get_biblio()
        biblio["tags"] = "misc"  # default keyword
        if fallback_title and scrape_failed(biblio.get("title"), url):
            print(
                f"Scraped title {biblio.get('title')!r} looks wrong; using Raindrop's"
            )
            biblio["title"] = clean_raindrop_title(fallback_title)
        if "excerpt" in biblio:
            del biblio["excerpt"]  # remove auto excerpt if present
        busy.log2mm(args, biblio)  # Pass args for potential publish flag etc.
        logging.info(f"Successfully processed and logged to mindmap for {url}")
    except Exception as e:
        logging.exception(f"Error during scraping or mindmap logging for {url}: {e}")
        return False
    return True


def one_line(text: str | None) -> str:
    """Collapse whitespace (including newlines) so text fits on one line."""
    return " ".join((text or "").split())


def undone_raindrop_ids(
    highlights: list[dict[str, Any]], done_ids: set[int]
) -> list[int]:
    """Return IDs of bookmarks with highlights that are not in done_ids.

    Order is first appearance.

    >>> undone_raindrop_ids(
    ...     [{"raindropRef": r} for r in (2, 1, 2, 3)],
    ...     {1},
    ... )
    [2, 3]
    """
    ids: dict[int, None] = {}
    for highlight in highlights:
        if highlight["raindropRef"] not in done_ids:
            ids.setdefault(highlight["raindropRef"], None)
    return list(ids)


def raindrop_comment(raindrop: dict[str, Any]) -> str:
    r"""Turn a bookmark's note and highlights into busy comment text.

    Highlights become excerpt lines, each followed by its note as ", note";
    the bookmark's own note comes first, also as ", note".

    >>> print(raindrop_comment({
    ...     "note": "Overall\nthoughts",
    ...     "highlights": [
    ...         {"text": "second", "note": "", "created": "2024-02-02"},
    ...         {"text": "first\nline", "note": "why", "created": "2024-01-01"},
    ...     ],
    ... }))
    <BLANKLINE>
    , Overall thoughts
    first line
    , why
    second
    """
    lines = [""]  # Start with an empty line for potential summary
    if note := one_line(raindrop.get("note")):
        lines.append(f", {note}")
    highlights = sorted(
        raindrop.get("highlights") or [], key=lambda h: h.get("created", "")
    )
    for highlight in highlights:
        if text := one_line(highlight.get("text")):
            lines.append(text)
        if note := one_line(highlight.get("note")):
            lines.append(f", {note}")
    return "\n".join(lines)


def api_get(session: requests.Session, path: str, **params: Any) -> dict[str, Any]:
    """GET a raindrop.io API path and return its JSON."""
    response = session.get(f"{API_BASE}/{path}", params=params, timeout=30)
    response.raise_for_status()
    return response.json()


def fetch_highlights(
    session: requests.Session, collection_id: int | None = None
) -> list[dict[str, Any]]:
    """Return every highlight in the account (or one collection), paging."""
    path = "highlights" if collection_id is None else f"highlights/{collection_id}"
    highlights: list[dict[str, Any]] = []
    page = 0
    while True:
        items = api_get(session, path, page=page, perpage=PER_PAGE)["items"]
        highlights.extend(items)
        logging.info(f"{path} page {page}: {len(items)} items")
        if len(items) < PER_PAGE:
            return highlights
        page += 1


def find_done_collection(session: requests.Session) -> int:
    """Return the ID of the collection titled DONE_COLLECTION."""
    collections = (
        api_get(session, "collections")["items"]
        + api_get(session, "collections/childrens")["items"]
    )
    for collection in collections:
        if collection["title"].casefold() == DONE_COLLECTION:
            return collection["_id"]
    raise SystemExit(f"No raindrop.io collection named '{DONE_COLLECTION}'")


def move_to_done(session: requests.Session, raindrop_id: int, done_id: int) -> None:
    """Move a bookmark into the done collection."""
    response = session.put(
        f"{API_BASE}/raindrop/{raindrop_id}",
        json={"collection": {"$id": done_id}},
        timeout=30,
    )
    response.raise_for_status()


def process_api(args: argparse.Namespace) -> None:
    """Log highlights of bookmarks not yet done, then offer to move them to done."""
    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {uw.get_credential('RAINDROP_TOKEN')}"

    done_id = find_done_collection(session)
    highlights = fetch_highlights(session)
    done_ids = {h["raindropRef"] for h in fetch_highlights(session, done_id)}
    raindrop_ids = undone_raindrop_ids(highlights, done_ids)
    print(
        f"{len(highlights)} highlights; {len(raindrop_ids)} bookmark(s) "
        f"not in '{DONE_COLLECTION}'"
    )

    logged: list[dict[str, Any]] = []
    for raindrop_id in raindrop_ids:
        raindrop = api_get(session, f"raindrop/{raindrop_id}")["item"]
        if raindrop.get("collection", {}).get("$id") == done_id:
            continue
        url, title = raindrop["link"], raindrop.get("title", "")
        text = raindrop_comment(raindrop)
        if args.dry_run:
            count = len(raindrop.get("highlights") or [])
            print(f"\n## {title} ({count} highlights)\n{url}{text}")
            continue
        if log_entry(args, url, text, title):
            logged.append(raindrop)
        else:
            print(f"Not logged, left in place: {url} (rerun with -V for why)")
    if not logged:
        return

    answer = input(
        f"\nMove {len(logged)} bookmark(s) to '{DONE_COLLECTION}'? [y/N]: "
    ).lower()
    if answer != "y":
        return
    for raindrop in logged:
        try:
            move_to_done(session, raindrop["_id"], done_id)
        except requests.RequestException as e:
            print(f"Failed to move {raindrop['link']}: {e}")


def main(args: argparse.Namespace | None = None) -> None:
    """Parse arguments, setup logging, and run."""
    if args is None:
        args = process_arguments(sys.argv[1:])

    logging.info("==================================")
    logging.info(f"Starting processing with args: {args}")

    if args.api:
        process_api(args)
    if not args.file_names:
        return

    # Only offer to trash files whose highlights were logged; failures are logged
    # below the default level, so say so here rather than lose them silently.
    files_to_process = []
    for file_path in args.file_names:
        if process_single_file(args, file_path):
            files_to_process.append(file_path)
        else:
            print(f"Not logged, keeping: {file_path} (rerun with -V for why)")
    if not files_to_process:
        return

    # Ask user about trashing processed files *after* all files are processed
    try:
        user_input = input(
            f"\nTrash processed file(s) ({len(files_to_process)} files)? [y/N]: "
        ).lower()
        if user_input == "y":
            logging.info(
                f"Sending {len(files_to_process)} file(s) to trash: {files_to_process}"
            )
            send2trash(files_to_process)
            logging.info("File(s) sent to trash.")
        else:
            logging.info("Files were not sent to trash.")
    except Exception as e:
        logging.exception(f"Error during file trashing operation: {e}")

    logging.info("Processing finished.")


if __name__ == "__main__":
    main()
