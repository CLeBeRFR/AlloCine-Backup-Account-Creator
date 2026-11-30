"""Fetch the ratings of an AlloCiné profile and export them to CSV files.

AlloCiné has no export feature nor public API, so ratings are scraped from
the profile pages ``/membre-<id>/films/`` and ``/membre-<id>/series/``,
with Scrapling (https://scrapling.readthedocs.io): its HTTP fetcher by
default, and its stealth browser should Cloudflare block the requests.

Two formats are written:

* ``liste_notes_<type>.csv``: one file per media type, the backup format of
  this project, meant to be opened in a spreadsheet.
* ``import_senscritique.csv`` (optional): one file in the import format of
  SensCritique, described at
  https://www.senscritique.com/l-edito/post/comment_importer_ses_notes_sur_senscritique
"""

import base64
import binascii
import contextlib
import csv
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

from curl_cffi import CurlError
from patchright.sync_api import Error as BrowserLibraryError
from scrapling import Selector
from scrapling.engines.toolbelt.custom import Response
from scrapling.fetchers import FetcherSession, StealthySession

ALLOCINE_URL = "https://www.allocine.fr"
# URL path segments of the profile pages, also used in the CSV file names
MEDIA_TYPES = ("films", "series")
REQUEST_TIMEOUT = 30  # seconds
# The stealth browser counts in milliseconds. Scrapling asks for at least a
# minute when it may have to solve a Cloudflare challenge.
BROWSER_TIMEOUT = 60_000  # milliseconds
# Scrapling retries requests that fail at the network level (lost
# connection, timeout), but not HTTP errors, which are handled below
NETWORK_RETRIES = 3
# AlloCiné (behind Cloudflare) blocks clients for a few minutes, with 429
# responses, after about 250 requests at 15 per second. Requests are sent
# one at a time and spaced out to stay well below that rate.
MIN_REQUEST_INTERVAL = 0.5  # seconds
# Should a block happen anyway, retry with an exponential backoff (10, 20,
# 40... seconds, at most 2 minutes) or the delay the server asks for
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRIES = 6
RETRY_BACKOFF = 10  # seconds, doubled after each attempt
MAX_RETRY_DELAY = 120  # seconds

MEMBER_ID_PATTERN = re.compile(r"membre-[A-Z0-9]+")
# Each card holds the poster of the title, whose alt text is prefixed
POSTER_ALT_PREFIX = "poster de "
# The rating is encoded in a CSS class: "n35" means 3.5 stars
RATING_CLASS_PATTERN = re.compile(r"^n([0-5])([05])$")
# Some links are obfuscated: the URL is base64-encoded in a CSS class and
# interleaved with this marker
OBFUSCATED_LINK_MARKER = "ACr"

# Kept identical to the files produced by earlier versions. The BOM lets
# Excel detect UTF-8, and ";" with a decimal comma matches French locales.
ALLOCINE_CSV_HEADER = ("Nom", "Note")
ALLOCINE_CSV_ENCODING = "utf-8-sig"
ALLOCINE_CSV_DELIMITER = ";"

SENSCRITIQUE_FILE_NAME = "import_senscritique.csv"
SENSCRITIQUE_STEP = "senscritique"
SENSCRITIQUE_CSV_HEADER = (
    "universe", "title", "release_date", "rating",
    "is_wishlisted", "is_recommended", "is_done",
)
SENSCRITIQUE_UNIVERSES = {"films": "movie", "series": "tvshow"}
SENSCRITIQUE_MAX_TITLE_LENGTH = 255
# SensCritique dates titles by their original release. For films, the
# production year matches it more often than the French release date
# shown at the top of the page (e.g. 1975 rather than 1976 for "Les Dents de
# la mer"). For series, the broadcast years ("2013 - 2020") come first.
RELEASE_INFO_MARKER = 'class="meta-body-item meta-body-info"'
RELEASE_INFO_LENGTH = 600
PRODUCTION_YEAR_PATTERN = re.compile(
    r"Année de production</span>\s*<span[^>]*>\s*(\d{4})"
)
YEAR_PATTERN = re.compile(r"\b(1[89]\d\d|2\d{3})\b")


def default_browsers_path() -> Path:
    """Return the folder where Playwright stores its browsers by default."""
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home())) / (
            "ms-playwright"
        )
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / (
        "ms-playwright"
    )


# In the PyInstaller executable, patchright looks for Chromium next to its
# driver, in the temporary folder the executable extracts itself to, which
# is deleted on exit. The usual cache folder keeps the download instead.
if getattr(sys, "frozen", False):
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH",
                          str(default_browsers_path()))

# Scrapling logs every request at the INFO level, which would flood the
# command line output
logging.getLogger("scrapling").setLevel(logging.WARNING)

LogCallback = Callable[[str], None]
# Called with the current step (a media type or SENSCRITIQUE_STEP), the
# number of items processed and the total number of items of the step
ProgressCallback = Callable[[str, int, int], None]


class AlloCineError(Exception):
    """A page of AlloCiné could not be downloaded."""


class HTTPStatusError(AlloCineError):
    """AlloCiné answered with an HTTP error."""

    def __init__(self, status: int, url: str) -> None:
        super().__init__(f"erreur HTTP {status} pour {url}")
        self.status = status
        self.url = url


class AccessDeniedError(HTTPStatusError):
    """Cloudflare's anti-bot protection blocked the request."""

    def __init__(self, status: int, url: str) -> None:
        super().__init__(status, url)
        self.args = (
            f"accès refusé par la protection anti-robots ({status}) pour "
            f"{url}",
        )


class RateLimitedError(HTTPStatusError):
    """Still rate limited (429) after every retry."""


class NetworkError(AlloCineError):
    """AlloCiné could not be reached."""


class BrowserError(AlloCineError):
    """The browser used to get past Cloudflare could not be started."""


@dataclass(frozen=True)
class RatedTitle:
    """A title listed on a profile."""

    media_type: str
    title: str
    # Rating out of 10 (one point per half star), None if not rated
    half_stars: int | None
    # Path of the AlloCiné page of the title, e.g. "/film/fichefilm_...html"
    page_path: str | None


@dataclass(frozen=True)
class ExportResult:
    """A CSV file written by an export."""

    step: str
    path: Path
    count: int


def ignore_progress(step: str, done: int, total: int) -> None:
    """Default progress callback, which does nothing."""


def is_cloudflare_block(response: Response) -> bool:
    """Tell whether Cloudflare refused a request instead of AlloCiné.

    Cloudflare marks its challenges with a ``cf-mitigated`` header, and
    answers 403 to the clients it blocks outright.
    """
    headers = {key.lower(): value for key, value in response.headers.items()}
    if "cf-mitigated" in headers:
        return True
    return (response.status == 403
            and "cloudflare" in str(headers.get("server", "")).lower())


def retry_delay(response: Response, attempt: int) -> float:
    """Return how long to wait before retrying a failed request."""
    headers = {key.lower(): value for key, value in response.headers.items()}
    retry_after = str(headers.get("retry-after", ""))
    if retry_after.isdigit():
        return min(int(retry_after), MAX_RETRY_DELAY)
    return min(RETRY_BACKOFF * 2 ** attempt, MAX_RETRY_DELAY)


def install_browser() -> None:
    """Download the Chromium build used by Scrapling's stealth browser.

    Same as ``patchright install chromium``, but through the driver bundled
    with patchright, so that it also works from the PyInstaller executable
    where there is no Python interpreter to run ``-m patchright``.
    """
    from patchright._impl._driver import (
        compute_driver_executable,
        get_driver_env,
    )

    node, cli = compute_driver_executable()
    subprocess.run(
        [node, cli, "install", "chromium"],
        env=get_driver_env(),
        check=True,
        capture_output=True,
    )


class AlloCineClient:
    """Downloads AlloCiné pages with Scrapling, one at a time.

    Pages are fetched with Scrapling's HTTP fetcher, which impersonates the
    TLS fingerprint and headers of Chrome: that is enough for Cloudflare
    most of the time, and fast. Should Cloudflare block it anyway, the
    client switches for good to Scrapling's stealth browser, which solves
    the Cloudflare challenge (``solve_cloudflare``). Chromium is downloaded
    the first time the browser is needed.

    Must be used as a context manager. Not thread-safe: requests must be
    sent from a single thread.
    """

    def __init__(
        self,
        min_interval: float = MIN_REQUEST_INTERVAL,
        log: LogCallback = print,
    ) -> None:
        self._min_interval = min_interval
        self._log = log
        self._next_request_time = 0.0
        self._stack = contextlib.ExitStack()
        self._http = None
        self._browser: StealthySession | None = None

    def __enter__(self) -> "AlloCineClient":
        self._http = self._stack.enter_context(FetcherSession(
            impersonate="chrome",
            timeout=REQUEST_TIMEOUT,
            retries=NETWORK_RETRIES,
            follow_redirects=True,
        ))
        return self

    def __exit__(self, *exc_info) -> None:
        self._stack.close()

    @property
    def uses_browser(self) -> bool:
        """Whether Cloudflare forced the switch to the stealth browser."""
        return self._browser is not None

    def get(self, path: str, params: dict | None = None) -> Response:
        """Download a page of AlloCiné, given its path.

        Rate limits and server errors are retried with a backoff. Returns
        the response whatever its status, except for the errors below.

        Raises AccessDeniedError if Cloudflare still blocks the request,
        RateLimitedError if AlloCiné still limits the requests after every
        retry, NetworkError if AlloCiné cannot be reached and BrowserError
        if the stealth browser cannot be started.
        """
        url = f"{ALLOCINE_URL}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        for attempt in range(MAX_RETRIES + 1):
            response = self._fetch(url)
            if response.status not in RETRY_STATUSES or attempt == MAX_RETRIES:
                break
            time.sleep(retry_delay(response, attempt))
        if response.status == 429:
            raise RateLimitedError(response.status, url)
        return response

    def _wait_turn(self) -> None:
        """Wait for the minimum interval since the previous request."""
        delay = self._next_request_time - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._next_request_time = time.monotonic() + self._min_interval

    def _fetch(self, url: str) -> Response:
        """Send one request, switching to the browser if Cloudflare blocks."""
        self._wait_turn()
        if self._browser is None:
            try:
                response = self._http.get(url)
            except CurlError as error:
                raise NetworkError(str(error)) from error
            if not is_cloudflare_block(response):
                return response
            self._log(
                "Protection Cloudflare détectée, passage au navigateur "
                "furtif..."
            )
            self._start_browser()
        return self._fetch_with_browser(url)

    def _fetch_with_browser(self, url: str) -> Response:
        """Load a page in the browser, solving the Cloudflare challenge."""
        try:
            # Solving costs a few seconds per page even when there is no
            # challenge, so it is only done when the page is blocked
            response = self._browser.fetch(url)
            if is_cloudflare_block(response):
                response = self._browser.fetch(url, solve_cloudflare=True)
        except BrowserLibraryError as error:
            raise NetworkError(str(error)) from error
        if is_cloudflare_block(response):
            raise AccessDeniedError(response.status, url)
        return response

    def _open_browser(self) -> StealthySession:
        return self._stack.enter_context(StealthySession(
            headless=True,
            # Enabled per request by _fetch_with_browser, when needed
            solve_cloudflare=False,
            timeout=BROWSER_TIMEOUT,
            disable_resources=True,
            retries=NETWORK_RETRIES,
        ))

    def _start_browser(self) -> None:
        """Start the stealth browser, downloading Chromium if needed."""
        try:
            self._browser = self._open_browser()
            return
        except BrowserLibraryError as error:
            if "Executable doesn't exist" not in str(error):
                raise BrowserError(str(error)) from error
        self._log(
            "Téléchargement du navigateur (une seule fois, environ "
            "150 Mo)..."
        )
        try:
            install_browser()
            self._browser = self._open_browser()
        except (OSError, subprocess.CalledProcessError,
                BrowserLibraryError) as error:
            raise BrowserError(str(error)) from error


def raise_for_status(response: Response) -> None:
    """Raise HTTPStatusError if the response is an HTTP error."""
    if response.status >= 400:
        raise HTTPStatusError(response.status, response.url)


def create_client(log: LogCallback = print) -> AlloCineClient:
    """Return the client used by an export."""
    return AlloCineClient(MIN_REQUEST_INTERVAL, log)


def parse_member_id(profile_url: str) -> str:
    """Return the ``membre-<id>`` part of a profile URL.

    Raises ValueError if the URL does not contain a member id.
    """
    match = MEMBER_ID_PATTERN.search(profile_url)
    if match is None:
        raise ValueError(
            "l'identifiant utilisateur n'a pas pu être récupéré, "
            "vérifiez l'URL du profil"
        )
    return match.group(0)


def fetch_profile_page(
    client: AlloCineClient, member_id: str, media_type: str, page: int
) -> Selector:
    """Download and parse one page of the rated titles of a profile."""
    response = client.get(f"/{member_id}/{media_type}/", {"page": page})
    raise_for_status(response)
    return response


def count_pages(page: Selector) -> int:
    """Return the number of pages announced by the pagination.

    The first page always links to the last one. Profiles that fit on a
    single page have no pagination.
    """
    page_numbers = [
        int(text)
        for text in (
            item.get_all_text(strip=True)
            for item in page.css(".pagination-item-holder .item")
        )
        if text.isdigit()
    ]
    return max(page_numbers, default=1)


def css_classes(element: Selector) -> list[str]:
    """Return the CSS classes of an element."""
    return element.attrib.get("class", "").split()


def parse_half_stars(card: Selector) -> int | None:
    """Return the rating of a card out of 10, or None if missing."""
    stars = card.css(".rating-mdl.stareval-stars").first
    if stars is not None:
        for css_class in css_classes(stars):
            match = RATING_CLASS_PATTERN.match(css_class)
            if match:
                return int(match.group(1)) * 2 + (match.group(2) == "5")
    return None


def decode_obfuscated_link(css_class: str) -> str | None:
    """Decode a link hidden in a CSS class, or return None."""
    if not css_class.startswith(OBFUSCATED_LINK_MARKER):
        return None
    try:
        return base64.b64decode(
            css_class.replace(OBFUSCATED_LINK_MARKER, ""), validate=True
        ).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None


def parse_page_path(card: Selector) -> str | None:
    """Return the path of the title page linked by a card."""
    link = card.css(".meta-title-link").first
    if link is None:
        return None
    if "href" in link.attrib:
        return str(link.attrib["href"])
    for css_class in css_classes(link):
        path = decode_obfuscated_link(css_class)
        if path is not None:
            return path
    return None


def parse_ratings(page: Selector, media_type: str) -> list[RatedTitle]:
    """Return the titles listed on a profile page."""
    ratings = []
    for card in page.css("div.userprofile-entity-card-simple"):
        title = str(card.css("img::attr(alt)").get(""))
        if title.startswith(POSTER_ALT_PREFIX):
            title = title[len(POSTER_ALT_PREFIX):]
        ratings.append(RatedTitle(
            media_type, title, parse_half_stars(card), parse_page_path(card)
        ))
    return ratings


def fetch_ratings(
    client: AlloCineClient,
    member_id: str,
    media_type: str,
    log: LogCallback = print,
    on_progress: ProgressCallback = ignore_progress,
) -> list[RatedTitle]:
    """Download every rated title of one media type."""
    log(
        "Démarrage de la récupération des notes pour le type de média "
        f"{media_type}"
    )
    first_page = fetch_profile_page(client, member_id, media_type, 1)
    page_count = count_pages(first_page)
    log(f"Nombre de pages : {page_count}")
    log("Extraction des pages, le processus peut être long...")

    ratings = parse_ratings(first_page, media_type)
    on_progress(media_type, 1, page_count)
    for page_number in range(2, page_count + 1):
        page = fetch_profile_page(client, member_id, media_type,
                                  page_number)
        ratings.extend(parse_ratings(page, media_type))
        on_progress(media_type, page_number, page_count)
    log(
        f"Fin de la récupération des notes, {len(ratings)} {media_type} "
        "sauvegardés"
    )
    return ratings


def parse_production_year(html: str) -> int | None:
    """Return the production year of a title page, or None."""
    match = PRODUCTION_YEAR_PATTERN.search(html)
    return int(match.group(1)) if match else None


def parse_first_release_year(html: str) -> int | None:
    """Return the first year shown next to the title, or None.

    It is the French release date of a film, or the first broadcast year
    of a series.
    """
    start = html.find(RELEASE_INFO_MARKER)
    if start == -1:
        return None
    release_info = html[start:start + RELEASE_INFO_LENGTH]
    match = YEAR_PATTERN.search(re.sub(r"<[^>]*>", " ", release_info))
    return int(match.group(1)) if match else None


def parse_release_year(html: str, media_type: str) -> int | None:
    """Return the year SensCritique most likely uses for a title."""
    if media_type == "films":
        return parse_production_year(html) or parse_first_release_year(html)
    return parse_first_release_year(html) or parse_production_year(html)


def fetch_release_year(
    client: AlloCineClient, page_path: str, media_type: str
) -> int | None:
    """Return the release year of a title, or None if it is unknown.

    A missing page (404) is not an error: AlloCiné sometimes removes
    titles. Other failures, such as a lost connection, are raised.
    """
    response = client.get(page_path)
    if response.status == 404:
        return None
    raise_for_status(response)
    return parse_release_year(str(response.html_content), media_type)


def fetch_release_years(
    client: AlloCineClient,
    ratings: list[RatedTitle],
    on_progress: ProgressCallback = ignore_progress,
) -> dict[str, int | None]:
    """Fetch the release year of each title, keyed by page path."""
    media_types = {
        rating.page_path: rating.media_type
        for rating in ratings if rating.page_path
    }
    years: dict[str, int | None] = {}
    on_progress(SENSCRITIQUE_STEP, 0, len(media_types))
    for path, media_type in media_types.items():
        years[path] = fetch_release_year(client, path, media_type)
        on_progress(SENSCRITIQUE_STEP, len(years), len(media_types))
    return years


def format_allocine_rating(half_stars: int | None) -> str:
    """Format a rating as stars with a decimal comma, e.g. ``"3,5"``."""
    if half_stars is None:
        return ""
    return f"{half_stars // 2},{5 if half_stars % 2 else 0}"


def write_allocine_csv(path: Path, ratings: Iterable[RatedTitle]) -> None:
    """Write ratings in the backup format, overwriting any existing file."""
    with open(path, "w", encoding=ALLOCINE_CSV_ENCODING, newline="") as file:
        writer = csv.writer(
            file, delimiter=ALLOCINE_CSV_DELIMITER, lineterminator="\n"
        )
        writer.writerow(ALLOCINE_CSV_HEADER)
        writer.writerows(
            (rating.title, format_allocine_rating(rating.half_stars))
            for rating in ratings
        )


def write_senscritique_csv(
    path: Path,
    ratings: Iterable[RatedTitle],
    years: dict[str, int | None],
) -> int:
    """Write ratings in the SensCritique import format.

    Every title of the profile has been seen, hence ``is_done``. Returns
    the number of rows written.
    """
    count = 0
    with open(path, "w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(SENSCRITIQUE_CSV_HEADER)
        for rating in ratings:
            title = rating.title.strip()[:SENSCRITIQUE_MAX_TITLE_LENGTH]
            if not title:
                continue
            year = years.get(rating.page_path) if rating.page_path else None
            writer.writerow((
                SENSCRITIQUE_UNIVERSES[rating.media_type],
                title,
                year or "",
                rating.half_stars or "",
                "false",
                "false",
                "true",
            ))
            count += 1
    return count


def export_profile(
    profile_url: str,
    output_dir: Path,
    senscritique: bool = False,
    log: LogCallback = print,
    on_progress: ProgressCallback = ignore_progress,
) -> list[ExportResult]:
    """Export the film and series ratings of a profile.

    With ``senscritique``, the release year of every title is also fetched
    to write the SensCritique import file, which takes one request per
    title.

    Raises ValueError for an invalid profile URL, AlloCineError when a
    page cannot be downloaded and OSError when a file cannot be written.
    The backup files are written before the release years are fetched, so
    they are kept if that step fails.
    """
    member_id = parse_member_id(profile_url)
    results = []
    all_ratings: list[RatedTitle] = []
    with create_client(log) as client:
        for media_type in MEDIA_TYPES:
            ratings = fetch_ratings(
                client, member_id, media_type, log, on_progress
            )
            path = output_dir / f"liste_notes_{media_type}.csv"
            write_allocine_csv(path, ratings)
            results.append(ExportResult(media_type, path, len(ratings)))
            all_ratings.extend(ratings)

        if senscritique:
            log(
                "Récupération des années de sortie pour SensCritique "
                f"({len(all_ratings)} titres), le processus peut être "
                "long..."
            )
            years = fetch_release_years(client, all_ratings, on_progress)
            path = output_dir / SENSCRITIQUE_FILE_NAME
            count = write_senscritique_csv(path, all_ratings, years)
            missing = sum(
                1 for rating in all_ratings
                if years.get(rating.page_path) is None
            )
            log(
                f"Fichier SensCritique créé, {count} titres dont {missing} "
                "sans année de sortie"
            )
            results.append(ExportResult(SENSCRITIQUE_STEP, path, count))
    return results
