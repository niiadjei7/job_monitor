#!/usr/bin/env python3
"""Monitor public company job boards and approved job-search feeds."""

import hashlib
import csv
import html
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import unquote, urlparse
from xml.etree import ElementTree

import requests
import yaml

from score import contains_phrase, score_job, score_threshold, title_or_context_categories

CONFIG_PATH = Path("companies.yaml")
PROFILE_PATH = Path("profile.yaml")
STATE_PATH = Path("state.json")
TRACKER_PATH = Path("job_search_tracker.csv")
REQUEST_TIMEOUT = 20
USER_AGENT = "job-monitor-bot/2.0 (personal use)"
MCP_PROTOCOL_VERSION = "2025-03-26"
NOTIFIED_STATE_SUFFIX = "notified-v2"
# Cross-source record of delivered postings, keyed by company + title, so the
# same job seen on an ATS board and on an aggregator alerts once.
POSTING_KEYS_STATE_KEY = "notified-postings:v1"
POSTING_KEY_TTL_DAYS = 90
TRACKER_FIELDS = [
    "date_scraped",
    "source",
    "job_id",
    "title",
    "url",
    "score",
    "status",
    "date_applied",
    "follow_up_due",
]


def _env_flag(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().casefold() in {"1", "true", "yes", "on"}


US_STATE_ABBREVIATIONS = {
    "AL",
    "AK",
    "AZ",
    "AR",
    "CA",
    "CO",
    "CT",
    "DE",
    "FL",
    "GA",
    "HI",
    "ID",
    "IL",
    "IN",
    "IA",
    "KS",
    "KY",
    "LA",
    "ME",
    "MD",
    "MA",
    "MI",
    "MN",
    "MS",
    "MO",
    "MT",
    "NE",
    "NV",
    "NH",
    "NM",
    "NC",
    "ND",
    "OH",
    "OK",
    "OR",
    "PA",
    "RI",
    "SC",
    "SD",
    "TN",
    "TX",
    "UT",
    "VT",
    "VA",
    "WA",
    "WV",
    "WI",
    "WY",
    "DC",
}
OTHER_US_STATE_NAMES = {
    "alabama",
    "alaska",
    "arizona",
    "arkansas",
    "california",
    "colorado",
    "connecticut",
    "delaware",
    "florida",
    "georgia",
    "hawaii",
    "idaho",
    "illinois",
    "indiana",
    "iowa",
    "kansas",
    "kentucky",
    "louisiana",
    "maine",
    "maryland",
    "massachusetts",
    "michigan",
    "minnesota",
    "mississippi",
    "missouri",
    "montana",
    "nebraska",
    "nevada",
    "new hampshire",
    "new mexico",
    "north carolina",
    "north dakota",
    "ohio",
    "oklahoma",
    "oregon",
    "pennsylvania",
    "rhode island",
    "south carolina",
    "south dakota",
    "tennessee",
    "texas",
    "utah",
    "vermont",
    "virginia",
    "washington",
    "west virginia",
    "wisconsin",
    "wyoming",
    "district of columbia",
}
FOREIGN_REMOTE_MARKERS = {
    "apac",
    "asia",
    "australia",
    "canada",
    "emea",
    "europe",
    "european union",
    "india",
    "latin america",
    "mexico",
    "united kingdom",
    "ontario",
    "toronto",
    "mississauga",
    "vancouver",
    "british columbia",
    "montreal",
    "quebec",
    "ireland",
    "germany",
    "france",
    "spain",
    "portugal",
    "netherlands",
    "poland",
    "romania",
    "ukraine",
    "israel",
    "brazil",
    "argentina",
    "colombia",
    "chile",
    "peru",
    "costa rica",
    "philippines",
    "pakistan",
    "nigeria",
    "south africa",
    "singapore",
    "japan",
    "china",
    "vietnam",
}


def load_config():
    if not CONFIG_PATH.exists():
        print(f"ERROR: {CONFIG_PATH} not found.", file=sys.stderr)
        sys.exit(1)

    with open(CONFIG_PATH, encoding="utf-8") as config_file:
        data = yaml.safe_load(config_file) or {}

    companies = data.get("companies", [])
    searches = data.get("searches", [])
    if not isinstance(companies, list) or not isinstance(searches, list):
        raise ValueError("companies and searches must both be YAML lists")
    raw_sources = companies + searches
    source_defaults = data.get("source_defaults", {}) or {}
    if not isinstance(source_defaults, dict):
        raise ValueError("source_defaults must be a mapping")
    return [
        {**source_defaults, **source} if isinstance(source, dict) else source
        for source in raw_sources
    ]


def load_profile():
    if not PROFILE_PATH.exists():
        return {}
    with open(PROFILE_PATH, encoding="utf-8") as profile_file:
        profile = yaml.safe_load(profile_file) or {}
    if not isinstance(profile, dict):
        raise ValueError("profile.yaml must be a mapping")
    return profile


def load_state():
    if not STATE_PATH.exists():
        return {}
    with open(STATE_PATH, encoding="utf-8") as state_file:
        return json.load(state_file)


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as state_file:
        json.dump(state, state_file, indent=2, sort_keys=True)


def _source_value(source, key, default=None):
    """Allow the original fetcher('slug') calling convention in small scripts/tests."""
    if isinstance(source, str):
        return source if key == "slug" else default
    return source.get(key, default)


def _location_text(*values):
    """Flatten the common ATS location shapes into a readable string."""
    parts = []

    def add(value):
        if value is None or value is False:
            return
        if isinstance(value, dict):
            if value.get("remote") is True:
                add("Remote")
            for key in (
                "name",
                "text",
                "location",
                "city",
                "region",
                "state",
                "country",
                "country_code",
                "countryCode",
            ):
                add(value.get(key))
            return
        if isinstance(value, (list, tuple, set)):
            for item in value:
                add(item)
            return
        if value is True:
            add("Remote")
            return
        text = str(value).strip()
        if text and text.casefold() not in {part.casefold() for part in parts}:
            parts.append(text)

    for value in values:
        add(value)
    return ", ".join(parts)


def _strip_html(value):
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return html.unescape(re.sub(r"\s+", " ", text)).strip()


def _description_text(*values):
    for value in values:
        if value:
            return _strip_html(value)
    return ""


def _nested_get(data, path, default=""):
    value = data
    for key in path:
        if not isinstance(value, dict):
            return default
        value = value.get(key)
    return value if value is not None else default


def _normalize_location(value):
    return " ".join(re.findall(r"[a-z0-9]+", str(value).casefold()))


def _has_location_term(location, term):
    normalized_location = _normalize_location(location)
    normalized_term = _normalize_location(term)
    return bool(
        normalized_term
        and re.search(rf"(?<!\w){re.escape(normalized_term)}(?!\w)", normalized_location)
    )


def matches_location(location, location_filter):
    """Match a normalized ATS location against a configured metro-area filter."""
    if not location_filter:
        return True
    if not isinstance(location_filter, dict):
        raise ValueError("location_filter must be a mapping")

    location = str(location or "").strip()
    if not location:
        return bool(location_filter.get("allow_unknown", False))

    state_tokens = set(re.findall(r"\b[A-Z]{2}\b", location.upper()))
    # Unambiguous NYC-area names count as local even when the listing also
    # names other states ("Palo Alto, CA / NYC / SF / Seattle").
    has_local_region = bool(state_tokens & {"NY", "NJ"}) or any(
        _has_location_term(location, term)
        for term in (
            "new york",
            "new jersey",
            "nyc",
            "jersey city",
            "hoboken",
        )
        # Not "manhattan"/"brooklyn": Manhattan, KS and Brooklyn Park, MN exist.
    )
    has_other_state = bool(state_tokens & US_STATE_ABBREVIATIONS) or any(
        _has_location_term(location, state) for state in OTHER_US_STATE_NAMES
    )
    has_foreign_country_code = bool(
        state_tokens - US_STATE_ABBREVIATIONS - {"US", "NY", "NJ"}
    )
    has_foreign_region = has_foreign_country_code or any(
        _has_location_term(location, marker) for marker in FOREIGN_REMOTE_MARKERS
    )
    has_included_location = any(
        _has_location_term(location, term)
        for term in location_filter.get("include", [])
    )
    if has_included_location and (
        has_local_region or not (has_other_state or has_foreign_region)
    ):
        return True

    is_remote = any(
        _has_location_term(location, term)
        for term in ("remote", "work from home", "anywhere")
    )
    if not (location_filter.get("include_remote", False) and is_remote):
        return False

    remote_include = location_filter.get("remote_include", [])
    if remote_include and any(
        _has_location_term(location, term) for term in remote_include
    ):
        # A positive U.S. marker wins for multi-region postings such as
        # "Remote - US, Remote - Canada" because the role is available in the U.S.
        return True

    # A source can opt into bare/unspecified remote postings while still
    # rejecting roles that name another state or foreign region.
    return bool(location_filter.get("allow_unspecified_remote", False)) and not (
        has_foreign_region or has_other_state
    )


RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_DELAY_SECONDS = 5
MAX_RETRY_AFTER_SECONDS = 30


def _retry_delay(response):
    """Seconds to wait before a retry: the server's Retry-After, capped."""
    value = str((response.headers or {}).get("Retry-After", "")).strip()
    if value.isdigit():
        return min(int(value), MAX_RETRY_AFTER_SECONDS)
    return RETRY_DELAY_SECONDS


def _request(method, url, **kwargs):
    """Send one HTTP request, retrying once on a timeout, 429 or 5xx.

    A single retry absorbs the occasional slow ATS response and a short rate
    limit without turning a whole scheduled run red; a source that fails twice
    is still reported as failed.
    """
    send = getattr(requests, method)
    for attempt in range(2):
        try:
            response = send(url, **kwargs)
        except (requests.Timeout, requests.ConnectionError):
            if attempt:
                raise
            time.sleep(RETRY_DELAY_SECONDS)
            continue
        if response.status_code in RETRY_STATUSES and not attempt:
            time.sleep(_retry_delay(response))
            continue
        return response
    return response


def _get_json(url, **kwargs):
    response = _request(
        "get",
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT,
        **kwargs,
    )
    response.raise_for_status()
    return response.json()


def _passes_title_gates(source, title):
    """The title gates of score_job: no excluded word, and a role category."""
    for keyword in source.get("exclude_keywords", []) + source.get("non_role_title_keywords", []):
        if contains_phrase(title, keyword):
            return False
    categories = source.get("keyword_categories", source.get("keywords", []))
    return bool(title_or_context_categories(title, "", categories))


def _passes_title_and_location(source, title, location):
    """The title and location gates of score_job, without a description.

    Used to decide which postings are worth a per-posting detail request.
    """
    return _passes_title_gates(source, title) and matches_location(
        location, source.get("location_filter")
    )


def fetch_greenhouse(source):
    """Return jobs with location and department metadata."""
    slug = _source_value(source, "slug")
    data = _get_json(
        f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
        params={"content": "true"},
    )
    return [
        (
            str(job["id"]),
            job.get("title", "Untitled"),
            job.get("absolute_url", ""),
            _location_text(job.get("location")),
            _location_text(job.get("departments")),
            _description_text(job.get("content")),
        )
        for job in data.get("jobs", [])
    ]


def fetch_lever(source):
    """Return jobs with location and team/department metadata."""
    slug = _source_value(source, "slug")
    jobs = _get_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    return [
        (
            str(job["id"]),
            job.get("text", "Untitled"),
            job.get("hostedUrl", ""),
            _location_text(
                (job.get("categories") or {}).get("location"),
                job.get("allLocations"),
                job.get("workplaceType"),
            ),
            _location_text(
                (job.get("categories") or {}).get("team"),
                (job.get("categories") or {}).get("department"),
            ),
            _description_text(job.get("descriptionPlain"), job.get("description")),
        )
        for job in jobs
    ]


def fetch_ashby(source):
    """Return jobs with location and team/department metadata."""
    slug = _source_value(source, "slug")
    data = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    return [
        (
            str(job["id"]),
            job.get("title", "Untitled"),
            job.get("jobUrl", ""),
            _location_text(
                job.get("location"),
                job.get("secondaryLocations"),
                job.get("workplaceType"),
                job.get("isRemote"),
            ),
            _location_text(job.get("team"), job.get("department")),
            _description_text(job.get("descriptionPlain"), job.get("description")),
        )
        for job in data.get("jobs", [])
    ]


def fetch_smartrecruiters(source):
    """Return every public posting for a SmartRecruiters company."""
    slug = _source_value(source, "slug")
    jobs = []
    offset = 0
    limit = 100

    while True:
        data = _get_json(
            f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
            params={"limit": limit, "offset": offset},
        )
        page = data.get("content", [])
        for job in page:
            job_id = str(job.get("id") or job.get("uuid"))
            title = job.get("name", "Untitled")
            # SmartRecruiters serves an ID-only URL, so no fragile title slug is needed.
            url = f"https://jobs.smartrecruiters.com/{slug}/{job_id}"
            try:
                detail = _get_json(
                    f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{job_id}"
                )
            except Exception:
                detail = {}
            description = _description_text(
                _nested_get(detail, ("jobAd", "sections", "jobDescription", "text")),
                detail.get("description"),
            )
            jobs.append((job_id, title, url, _location_text(job.get("location")), "", description))
            time.sleep(float(_source_value(source, "request_delay", 0.25)))

        offset += len(page)
        if not page or offset >= data.get("totalFound", offset):
            break

    return jobs


def fetch_workable(source):
    """Return published jobs from Workable's documented public endpoint."""
    slug = _source_value(source, "slug")
    data = _get_json(
        f"https://www.workable.com/api/accounts/{slug}", params={"details": "true"}
    )
    return [
        (
            str(job.get("shortcode") or job.get("id")),
            job.get("title", "Untitled"),
            job.get("url") or job.get("shortlink") or job.get("application_url", ""),
            _location_text(
                job.get("location"),
                job.get("locations"),
                job.get("city"),
                job.get("state"),
                job.get("country"),
                (job.get("department") or {}).get("location")
                if isinstance(job.get("department"), dict)
                else None,
                job.get("remote"),
                job.get("telecommuting"),
            ),
            "",
            _description_text(
                job.get("description"),
                job.get("descriptionPlain"),
                job.get("job_description"),
            ),
        )
        for job in data.get("jobs", [])
    ]


def fetch_recruitee(source):
    """Return published jobs from a Recruitee careers site."""
    slug = _source_value(source, "slug")
    data = _get_json(f"https://{slug}.recruitee.com/api/offers/")
    jobs = []
    for job in data.get("offers", []):
        if job.get("status", "published") != "published":
            continue
        job_id = str(job.get("id") or job.get("guid") or job.get("slug"))
        title = job.get("title", "Untitled")
        url = job.get("careers_url") or f"https://{slug}.recruitee.com/o/{job.get('slug', '')}"
        jobs.append(
            (
                job_id,
                title,
                url,
                _location_text(
                    job.get("location"),
                    job.get("locations"),
                    job.get("city"),
                    job.get("region"),
                    job.get("country"),
                    job.get("remote"),
                ),
                "",
                _description_text(
                    job.get("description"),
                    job.get("descriptionPlain"),
                    job.get("description_html"),
                ),
            )
        )
    return jobs


def _workday_origin(source):
    base_url = _source_value(source, "base_url")
    host = _source_value(source, "host")
    if not base_url and not host:
        raise ValueError("Workday sources require base_url or host")
    if base_url:
        parsed = urlparse(base_url if "://" in base_url else f"https://{base_url}")
        return f"{parsed.scheme}://{parsed.netloc}"
    return host.rstrip("/") if "://" in host else f"https://{host.rstrip('/')}"


def fetch_workday(source, known_ids=None):
    """Return all postings from a Workday external career site.

    Descriptions need one extra request per posting, so they are fetched only
    for postings not seen on an earlier run (``known_ids``) whose title and
    location could pass the scoring gates. A known posting comes back with
    ``description=None``, meaning "already evaluated, skip it"; a new posting
    that fails the title/location gates comes back with an empty description.
    Fetching every description on every run (~1,100 requests across four
    tenants) got the GitHub Actions runners rate-limited (HTTP 429) from
    2026-11-16.
    """
    known_ids = set(known_ids or ())
    tenant = _source_value(source, "tenant") or _source_value(source, "slug")
    site = _source_value(source, "site")
    if not tenant or not site:
        raise ValueError("Workday sources require tenant/slug and site")

    origin = _workday_origin(source)
    api_url = f"{origin}/wday/cxs/{tenant}/{site}/jobs"
    career_url = _source_value(source, "career_url", f"{origin}/{site}").rstrip("/")
    page_size = int(_source_value(source, "page_size", 20))
    search_text = str(_source_value(source, "search_text", ""))
    offset = 0
    total = None
    jobs = []

    while True:
        response = _request(
            "post",
            api_url,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            json={
                "appliedFacets": {},
                "limit": page_size,
                "offset": offset,
                "searchText": search_text,
            },
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        page = data.get("jobPostings", [])
        if data.get("total"):
            total = int(data["total"])

        for job in page:
            path = job.get("externalPath", "")
            job_id = str(job.get("jobReqId") or path or job.get("title"))
            detail_path = path if str(path).startswith("/job/") else f"/job/{path}"
            location = _location_text(
                job.get("locationsText"),
                job.get("location"),
                job.get("bulletFields", [None])[0] if job.get("bulletFields") else None,
            )
            description = ""
            if job_id in known_ids:
                description = None
            elif path and _passes_title_and_location(source, job.get("title", ""), location):
                try:
                    time.sleep(float(_source_value(source, "detail_delay", 0.25)))
                    detail_response = _request(
                        "get",
                        f"{origin}/wday/cxs/{tenant}/{site}{detail_path}",
                        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
                        timeout=REQUEST_TIMEOUT,
                    )
                    if detail_response.status_code < 400:
                        detail = detail_response.json()
                        description = _description_text(
                            _nested_get(detail, ("jobPostingInfo", "jobDescription")),
                            detail.get("jobDescription"),
                        )
                except requests.RequestException:
                    description = ""
            jobs.append(
                (
                    job_id,
                    job.get("title", "Untitled"),
                    f"{career_url}{path}",
                    location,
                    "",
                    description,
                )
            )

        offset += len(page)
        if not page or (total is not None and offset >= total):
            break

    return jobs


ICIMS_JOB_PATH = re.compile(r"/jobs/(\d+)/([^/?#]+)/job")
ICIMS_LD_JSON = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I
)


def _icims_origin(source):
    host = _source_value(source, "host") or _source_value(source, "base_url")
    if not host:
        raise ValueError("iCIMS sources require host, e.g. careers-acme.icims.com")
    parsed = urlparse(host if "://" in host else f"https://{host}")
    return f"{parsed.scheme}://{parsed.netloc}"


def _icims_sitemap(origin):
    """Return [(job_id, url, slug_title)] from an iCIMS portal's sitemap.xml."""
    response = _request(
        "get",
        f"{origin}/sitemap.xml",
        headers={"Accept": "application/xml", "User-Agent": USER_AGENT},
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    postings = {}
    for element in ElementTree.fromstring(response.content).iter():
        if _local_name(element.tag) != "loc" or not element.text:
            continue
        url = element.text.strip()
        match = ICIMS_JOB_PATH.search(url)
        if match and match.group(1) not in postings:
            slug = unquote(match.group(2)).replace("-", " ")
            postings[match.group(1)] = (match.group(1), url, re.sub(r"\s+", " ", slug).strip())
    return list(postings.values())


def _icims_job_posting(page_html):
    """The schema.org JobPosting block from an iCIMS job page, or {}."""
    for block in ICIMS_LD_JSON.findall(page_html or ""):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        candidates = data if isinstance(data, list) else data.get("@graph", [data])
        for item in candidates:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return {}


def _icims_location(posting):
    places = posting.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    parts = []
    for place in places:
        address = place.get("address", {}) if isinstance(place, dict) else {}
        if isinstance(address, dict):
            parts.append(
                _location_text(
                    address.get("addressLocality"),
                    address.get("addressRegion"),
                    address.get("addressCountry"),
                )
            )
    if str(posting.get("jobLocationType", "")).upper() == "TELECOMMUTE":
        parts.append("Remote")
    return "; ".join(part for part in parts if part)


def _icims_expired(posting, today):
    valid_through = str(posting.get("validThrough") or "")[:10]
    try:
        return date.fromisoformat(valid_through) < today
    except ValueError:
        return False


def fetch_icims(source, known_ids=None, today=None):
    """Return postings from an iCIMS career portal.

    iCIMS has no public jobs API (its feed and Job Portal API are for approved
    partners). Each portal does publish, for search engines, a ``sitemap.xml``
    listing every open job and a schema.org ``JobPosting`` block on each job
    page; robots.txt allows both. This reads only those published, structured
    parts, never the page layout.

    Like Workday: the sitemap gives IDs and a title from the URL; a job page is
    requested only for a posting not in ``known_ids`` whose title passes the
    title gates. Known postings return ``description=None``. At most
    ``max_details_per_run`` pages are requested per run (default 40); new
    postings past that are left out so the next run picks them up, which keeps
    a first run against a large hospital board from becoming hundreds of
    requests at once.
    """
    known_ids = set(known_ids or ())
    today = today or date.today()
    origin = _icims_origin(source)
    budget = int(_source_value(source, "max_details_per_run", 40))
    delay = float(_source_value(source, "detail_delay", 0.5))
    jobs = []
    for job_id, url, slug_title in _icims_sitemap(origin):
        if job_id in known_ids:
            jobs.append((job_id, slug_title, url, "", "", None))
            continue
        if not _passes_title_gates(source, slug_title):
            jobs.append((job_id, slug_title, url, "", "", ""))
            continue
        if budget <= 0:
            continue
        budget -= 1
        time.sleep(delay)
        try:
            response = _request(
                "get",
                url,
                params={"in_iframe": 1},
                headers={"Accept": "text/html", "User-Agent": USER_AGENT},
                timeout=REQUEST_TIMEOUT,
            )
        except requests.RequestException:
            continue
        if response.status_code >= 400:
            continue
        posting = _icims_job_posting(response.text)
        if not posting:
            continue
        if _icims_expired(posting, today):
            # Record it so later runs don't spend a request on it again.
            jobs.append((job_id, slug_title, url, "", "", ""))
            continue
        jobs.append(
            (
                job_id,
                html.unescape(str(posting.get("title") or slug_title)),
                url,
                _icims_location(posting),
                str(posting.get("occupationalCategory") or ""),
                _description_text(posting.get("description")),
            )
        )
    return jobs


def _local_name(tag):
    return tag.rsplit("}", 1)[-1].lower().replace("_", "-")


def _first_text(values, names):
    for name in names:
        value = values.get(name)
        if value:
            return value.strip()
    return ""


def _stable_job_id(title, url):
    return hashlib.sha256(f"{title}\0{url}".encode("utf-8")).hexdigest()[:24]


def _parse_xml_jobs(content):
    root = ElementTree.fromstring(content)
    candidate_names = {"item", "entry", "job", "requisition", "position"}
    candidates = [node for node in root.iter() if _local_name(node.tag) in candidate_names]
    if not candidates and _local_name(root.tag) in candidate_names:
        candidates = [root]

    jobs = []
    for node in candidates:
        values = {}
        for child in node.iter():
            name = _local_name(child.tag)
            text = "".join(child.itertext()).strip()
            if text and name not in values:
                values[name] = text
            if name == "link" and child.attrib.get("href"):
                values.setdefault("link", child.attrib["href"])

        title = _first_text(values, ("title", "job-title", "name"))
        url = _first_text(
            values,
            ("detail-url", "posting-url", "job-url", "link", "url", "apply-url"),
        )
        job_id = _first_text(
            values,
            ("id", "guid", "requisition-id", "job-id", "jobid", "reference-number"),
        )
        location = _location_text(
            *(
                values.get(name)
                for name in (
                    "location",
                    "job-location",
                    "location-name",
                    "city",
                    "region",
                    "state",
                    "country",
                    "workplace-type",
                )
            )
        )
        description = _description_text(
            _first_text(
                values,
                (
                    "description",
                    "job-description",
                    "description-plain",
                    "summary",
                    "content",
                ),
            )
        )
        if title:
            jobs.append((job_id or _stable_job_id(title, url), title, url, location, "", description))
    return jobs


def _find_json_items(data):
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    for key in ("jobs", "results", "items", "content", "postings", "offers"):
        if isinstance(data.get(key), list):
            return data[key]
    return []


def _parse_json_jobs(data):
    jobs = []
    for item in _find_json_items(data):
        if not isinstance(item, dict):
            continue
        title = next(
            (item.get(key) for key in ("title", "name", "job_title", "jobTitle") if item.get(key)),
            "",
        )
        url = next(
            (
                item.get(key)
                for key in (
                    "url",
                    "link",
                    "job_url",
                    "jobUrl",
                    "posting_url",
                    "postingUrl",
                    "apply_url",
                    "applyUrl",
                    "redirect_url",
                )
                if item.get(key)
            ),
            "",
        )
        job_id = next(
            (
                item.get(key)
                for key in ("id", "job_id", "jobId", "guid", "requisition_id", "reference")
                if item.get(key) is not None
            ),
            "",
        )
        location = _location_text(
            *(
                item.get(key)
                for key in (
                    "location",
                    "locations",
                    "job_location",
                    "jobLocation",
                    "location_name",
                    "locationName",
                    "city",
                    "region",
                    "state",
                    "country",
                    "workplace_type",
                    "workplaceType",
                    "remote",
                    "isRemote",
                )
            )
        )
        description = _description_text(
            next(
                (
                    item.get(key)
                    for key in (
                        "description",
                        "descriptionPlain",
                        "job_description",
                        "jobDescription",
                        "content",
                        "summary",
                    )
                    if item.get(key)
                ),
                "",
            )
        )
        if title:
            jobs.append(
                (
                    str(job_id or _stable_job_id(title, url)),
                    str(title),
                    str(url),
                    location,
                    "",
                    description,
                )
            )
    return jobs


def _resolve_feed_url(source):
    url = _source_value(source, "feed_url")
    env_name = _source_value(source, "feed_url_env")
    if not url and env_name:
        url = os.environ.get(env_name)
    if not url:
        platform = _source_value(source, "platform") or _source_value(source, "ats")
        raise ValueError(
            f"{platform} requires an approved feed URL via feed_url or feed_url_env"
        )
    return url


def fetch_authorized_feed(source):
    """Read an approved RSS, Atom, XML, or JSON job feed without scraping pages."""
    url = _resolve_feed_url(source)
    try:
        response = requests.get(
            url,
            headers={"Accept": "application/json, application/xml, text/xml, */*", "User-Agent": USER_AGENT},
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code >= 400:
            raise RuntimeError(f"approved feed returned HTTP {response.status_code}")
    except requests.RequestException as exc:
        # Feed URLs can contain tokens, so do not print requests' URL-bearing exception.
        raise RuntimeError(f"approved feed request failed ({type(exc).__name__})") from None

    content_type = response.headers.get("Content-Type", "").lower()
    if "json" in content_type or response.content.lstrip().startswith((b"{", b"[")):
        return _parse_json_jobs(response.json())
    return _parse_xml_jobs(response.content)


def fetch_jobvite(source):
    """Read the customer-specific XML/JSON feed supplied by Jobvite."""
    return fetch_authorized_feed(source)


def _mcp_post(session, payload):
    response = session.post(
        "https://api.ziprecruiter.com/mcp",
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
        json=payload,
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


def _ziprecruiter_arguments(source, schema):
    configured = dict(_source_value(source, "arguments", {}) or {})
    properties = schema.get("properties", {})

    aliases = {
        "query": ("query", "search", "keywords", "search_text", "searchText", "q"),
        "location": ("location", "where", "location_text", "locationText"),
        "radius": ("radius", "radius_miles", "radiusMiles"),
        "country": ("country", "country_code", "countryCode"),
        "offset": ("offset", "start"),
    }
    for source_key, candidates in aliases.items():
        value = _source_value(source, source_key)
        if value is None:
            continue
        schema_key = next((key for key in candidates if key in properties), None)
        if schema_key:
            configured.setdefault(schema_key, value)

    unsupported = sorted(set(configured) - set(properties))
    if unsupported:
        raise ValueError(
            "unsupported ZipRecruiter argument(s): " + ", ".join(unsupported)
        )
    missing = sorted(set(schema.get("required", [])) - set(configured))
    if missing:
        raise ValueError(
            "missing required ZipRecruiter argument(s): " + ", ".join(missing)
        )
    return configured


def _collect_job_dicts(value, found):
    if isinstance(value, list):
        for item in value:
            _collect_job_dicts(item, found)
        return
    if not isinstance(value, dict):
        return

    has_title = any(value.get(key) for key in ("title", "name", "job_title", "jobTitle"))
    has_url_or_id = any(
        value.get(key)
        for key in ("url", "link", "job_url", "jobUrl", "redirect_url", "id", "job_id", "jobId")
    )
    if has_title and has_url_or_id:
        found.append(value)
        return
    for child in value.values():
        _collect_job_dicts(child, found)


def _parse_mcp_jobs(result):
    candidates = []
    _collect_job_dicts(result.get("structuredContent", {}), candidates)

    if not candidates:
        for block in result.get("content", []):
            if block.get("type") != "text":
                continue
            try:
                parsed = json.loads(block.get("text", ""))
            except (TypeError, json.JSONDecodeError):
                continue
            _collect_job_dicts(parsed, candidates)

    return _parse_json_jobs({"jobs": candidates})


def fetch_ziprecruiter(source):
    """Search jobs through ZipRecruiter's official, unauthenticated MCP server."""
    session = requests.Session()
    _mcp_post(
        session,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "job-monitor", "version": "2.0"},
            },
        },
    )
    tools_response = _mcp_post(
        session, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    )
    tools = tools_response.get("result", {}).get("tools", [])
    search_tool = next((tool for tool in tools if tool.get("name") == "search_jobs"), None)
    if not search_tool:
        raise RuntimeError("ZipRecruiter MCP server did not advertise search_jobs")

    arguments = _ziprecruiter_arguments(source, search_tool.get("inputSchema", {}))
    call_response = _mcp_post(
        session,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "search_jobs", "arguments": arguments},
        },
    )
    result = call_response.get("result", {})
    if result.get("isError"):
        message = next(
            (block.get("text") for block in result.get("content", []) if block.get("type") == "text"),
            "ZipRecruiter search failed",
        )
        raise RuntimeError(message)
    return _parse_mcp_jobs(result)


FREEHIRE_SEARCH_URL = "https://freehire.me/api/v1/agent/jobs/search"


def fetch_freehire(source):
    """Search the freehire.me public aggregator API (JSON, no key).

    freehire collects postings from ~50 ATS platforms and job boards (including
    LinkedIn listings) into one schema with full descriptions. Config keys:
    ``queries`` (each up to 5 ``OR`` alternatives; ``title:`` limits a term to
    the title), ``cities`` or ``countries`` (the API ORs these together, so use
    one or the other), optional ``work_mode``, ``posted_within_days`` (default
    2), ``page_size`` (default 100) and ``max_pages`` (default 3).
    Returns 7-tuples whose last field is the posting's company.
    """
    queries = _source_value(source, "queries") or []
    if not queries:
        raise ValueError("freehire source requires queries")
    page_size = int(source.get("page_size", 100))
    max_pages = int(source.get("max_pages", 3))
    jobs = {}
    for query in queries:
        for page in range(max_pages):
            params = [
                ("q", query),
                ("limit", page_size),
                ("offset", page * page_size),
                ("posted_within_days", source.get("posted_within_days", 2)),
                ("description_format", "text"),
            ]
            params += [("cities", city) for city in source.get("cities", [])]
            params += [("countries", code) for code in source.get("countries", [])]
            if source.get("work_mode"):
                params.append(("work_mode", source["work_mode"]))
            data = _get_json(FREEHIRE_SEARCH_URL, params=params)
            if data.get("error"):
                raise RuntimeError(f"freehire API error: {data['error']}")
            batch = data.get("data") or []
            for job in batch:
                if job.get("closed_at") or not job.get("public_slug"):
                    continue
                jobs[job["public_slug"]] = (
                    str(job["public_slug"]),
                    _strip_html(job.get("title") or "Untitled"),
                    # Since 2026-11-25 freehire leaves `url` blank for most
                    # postings; `apply_url` is its redirect to the posting.
                    job.get("url") or job.get("apply_url") or "",
                    _location_text(job.get("location"), job.get("work_mode")),
                    "",
                    str(job.get("description") or ""),
                    job.get("company") or "",
                )
            total = (data.get("meta") or {}).get("total", 0)
            if len(batch) < page_size or (page + 1) * page_size >= total:
                break
            time.sleep(float(source.get("page_delay", 1)))
    return list(jobs.values())


# Fetchers that accept the previous run's inventory and skip per-posting
# detail requests for postings already evaluated.
KNOWN_ID_FETCHERS = {"workday", "icims"}

FETCHERS = {
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "workday": fetch_workday,
    "icims": fetch_icims,
    "smartrecruiters": fetch_smartrecruiters,
    "workable": fetch_workable,
    "recruitee": fetch_recruitee,
    "jobvite": fetch_jobvite,
    "ziprecruiter": fetch_ziprecruiter,
    "freehire": fetch_freehire,
    # These deliberately require an approved API/feed URL. Direct page scraping is not used.
    "linkedin": fetch_authorized_feed,
    "indeed": fetch_authorized_feed,
}


def _contains_keyword(text, keyword):
    keyword = str(keyword).strip()
    if not keyword:
        return False
    return bool(
        re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text, re.IGNORECASE)
    )


def _matches_title_terms(title, terms):
    return any(_contains_keyword(title, keyword) for keyword in terms or [])


def matches_keywords(
    title,
    keyword_categories,
    exclude_keywords=None,
    context="",
    early_career_keywords=None,
):
    """Return matching category labels after applying seniority gates.

    Category values can be flat phrase lists or mappings with separate ``title``
    and ``context`` phrase lists. A legacy flat keyword list remains supported
    and is labeled ``General``. Keywords are literal phrases, so use ``sre``
    instead of regex syntax such as ``\\bsre\\b``.
    """
    title_text = str(title)
    context_text = str(context)
    if _matches_title_terms(title_text, exclude_keywords):
        return []

    match_all_categories = not keyword_categories
    if isinstance(keyword_categories, dict):
        categories = keyword_categories
    else:
        categories = {"General": keyword_categories or []}

    combined_text = " | ".join(
        value.strip() for value in (title_text, context_text) if value.strip()
    )
    matched_categories = []
    for label, terms in categories.items():
        if isinstance(terms, dict):
            title_match = _matches_title_terms(title_text, terms.get("title", []))
            context_match = _matches_title_terms(
                context_text, terms.get("context", [])
            )
            if title_match or context_match:
                matched_categories.append(label)
        elif _matches_title_terms(combined_text, terms):
            matched_categories.append(label)

    if match_all_categories:
        matched_categories.append("General")
    if not matched_categories:
        return []
    if early_career_keywords and not _matches_title_terms(
        title_text, early_career_keywords
    ):
        return []
    return matched_categories


def _normalize_job(job):
    if len(job) < 4:
        raise ValueError("job records must include job_id, title, URL, and location")
    job_id, title, url, location = job[:4]
    context = job[4] if len(job) > 4 else ""
    description = job[5] if len(job) > 5 else ""
    company = job[6] if len(job) > 6 else ""
    return (
        str(job_id),
        str(title),
        str(url),
        str(location or ""),
        str(context or ""),
        None if description is None else str(description),
        str(company or ""),
    )


COMPANY_SUFFIXES = {
    "inc", "llc", "ltd", "limited", "corp", "corporation", "co", "plc", "gmbh",
    "technologies", "technology", "holdings", "group",
}


def posting_key(company, title):
    """Stable cross-source key: normalized company + normalized title."""
    company_words = re.findall(r"[a-z0-9]+", str(company or "").casefold())
    while company_words and company_words[-1] in COMPANY_SUFFIXES:
        company_words.pop()
    title_words = re.findall(r"[a-z0-9]+", str(title or "").casefold())
    return f"{' '.join(company_words)}|{' '.join(title_words)}"


def _load_posting_keys(state, today):
    keys = state.get(POSTING_KEYS_STATE_KEY, {})
    if not isinstance(keys, dict):
        return {}
    cutoff = (today - timedelta(days=POSTING_KEY_TTL_DAYS)).isoformat()
    return {key: seen for key, seen in keys.items() if str(seen) >= cutoff}


def send_discord_notification(webhook_url, source_name, new_jobs):
    if not new_jobs:
        return

    total = len(new_jobs)
    for start in range(0, total, 10):
        chunk = new_jobs[start : start + 10]
        end = start + len(chunk)
        suffix = f" ({start + 1}-{end} of {total})" if total > 10 else ""
        lines = [f"**{total} new posting(s) from {source_name}{suffix}**"]
        for job in chunk:
            title, url = job[:2]
            categories = job[2] if len(job) > 2 else []
            score = job[3] if len(job) > 3 else None
            summary = job[4] if len(job) > 4 else ""
            tags = " ".join(f"[{category}]" for category in categories)
            score_tag = f"**{score}/100**" if score is not None else ""
            prefix = " ".join(part for part in (score_tag, tags) if part)
            posting = f"[{title}]({url})" if url else title
            suffix_text = f" - {summary}" if summary else ""
            lines.append(f"- {prefix} {posting}{suffix_text}" if prefix else f"- {posting}{suffix_text}")

        response = requests.post(
            webhook_url, json={"content": "\n".join(lines)}, timeout=REQUEST_TIMEOUT
        )
        if response.status_code >= 300:
            raise RuntimeError(f"Discord webhook returned HTTP {response.status_code}")
        if end < total:
            time.sleep(0.5)


def _provider(source):
    return source.get("ats") or source.get("platform")


def _state_key(source, provider):
    identifier = (
        source.get("id")
        or source.get("slug")
        or source.get("tenant")
        or source.get("name")
    )
    if not identifier:
        raise ValueError(f"{provider} source requires id, slug, tenant, or name")
    return f"{provider}:{identifier}"


def _notified_state_key(state_key):
    return f"{state_key}:{NOTIFIED_STATE_SUFFIX}"


def _has_eligibility_signal(result):
    """Require a role category in the title or team/department.

    Description words alone never qualify a posting: oracle evaluation showed
    body-only matches ("cloud", "analytics") letting sales and operations roles
    through, and an early-career signal alone says nothing about the role.
    """
    return bool(result.get("strong_category_match"))


def evaluate_job(source, profile, threshold, title, location, context="", description=""):
    """Score one posting and decide whether it should be notified.

    This is the single notification decision used by ``main()`` and by the
    oracle evaluation, so both always measure the same rules.
    """
    location_matches_source = matches_location(location, source.get("location_filter"))
    result = score_job(
        title,
        location,
        context,
        description,
        source,
        profile,
        location_matches_source,
    )
    has_eligibility_signal = _has_eligibility_signal(result)
    is_eligible = (
        not result["veto"]
        and location_matches_source
        and result["score"] >= threshold
        and has_eligibility_signal
    )
    if (
        is_eligible
        and source.get("require_early_career")
        and "early-career" not in result["matched"]
    ):
        # Broad sources (aggregators) alert only on explicit early-career
        # postings; level-unstated roles there are too many to review.
        is_eligible = False
        result = {**result, "failed": result["failed"] + ["no early-career signal (required by source)"]}
    return is_eligible, result, has_eligibility_signal


def _rejection_reasons(result, threshold, has_eligibility_signal):
    reasons = [str(reason) for reason in result.get("failed", []) if reason]
    score = int(result.get("score", 0))
    if result.get("veto") and not reasons:
        reasons.append("vetoed")
    if score < threshold:
        reasons.append(f"score below threshold: {score} < {threshold}")
    if not has_eligibility_signal:
        reasons.append("no role category in title or team")
    return list(dict.fromkeys(reasons))


def update_tracker(source_name, scored_jobs):
    existing = {}
    if TRACKER_PATH.exists():
        with open(TRACKER_PATH, newline="", encoding="utf-8") as tracker_file:
            for row in csv.DictReader(tracker_file):
                existing[(row.get("source"), row.get("job_id"))] = row

    today = date.today().isoformat()
    follow_up_due = (date.today() + timedelta(days=7)).isoformat()
    for job in scored_jobs:
        job_id, title, url, result = job
        key = (source_name, job_id)
        row = existing.get(key, {})
        existing[key] = {
            "date_scraped": row.get("date_scraped") or today,
            "source": source_name,
            "job_id": job_id,
            "title": title,
            "url": url,
            "score": str(result["score"]),
            "status": row.get("status", ""),
            "date_applied": row.get("date_applied", ""),
            "follow_up_due": row.get("follow_up_due") or follow_up_due,
        }

    with open(TRACKER_PATH, "w", newline="", encoding="utf-8") as tracker_file:
        writer = csv.DictWriter(tracker_file, fieldnames=TRACKER_FIELDS)
        writer.writeheader()
        for row in sorted(existing.values(), key=lambda item: (item["source"], item["job_id"])):
            writer.writerow(row)


def main():
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook_url:
        print("ERROR: DISCORD_WEBHOOK_URL environment variable not set.", file=sys.stderr)
        sys.exit(1)

    sources = load_config()
    profile = load_profile()
    threshold = score_threshold(profile)
    debug_rejections = _env_flag("DEBUG_REJECTIONS")
    state = load_state()
    today = date.today()
    posting_keys = _load_posting_keys(state, today)
    any_errors = False

    for source in sources:
        if source.get("enabled", True) is False:
            continue

        provider = _provider(source)
        name = source.get("name", source.get("slug", "unknown"))
        fetcher = FETCHERS.get(provider)

        if not fetcher:
            print(f"WARN: unknown platform '{provider}' for {name}, skipping.", file=sys.stderr)
            any_errors = True
            continue

        try:
            state_key = _state_key(source, provider)
            notified_state_key = _notified_state_key(state_key)
            notified_ids = set(state.get(notified_state_key, []))
            if provider in KNOWN_ID_FETCHERS:
                jobs = fetcher(source, known_ids=state.get(state_key, []))
            else:
                jobs = fetcher(source)
        except Exception as exc:
            print(f"WARN: failed to fetch {name} ({provider}): {exc}", file=sys.stderr)
            any_errors = True
            continue

        normalized_jobs = [_normalize_job(job) for job in jobs]
        current_ids = {job[0] for job in normalized_jobs}
        source_company = source.get("company") or name
        excluded_companies = {
            posting_key(item, "") for item in source.get("exclude_companies", [])
        }
        eligible_jobs = []
        scored_jobs = []
        rejection_counts = Counter()
        for job_id, title, url, location, context, description, company in normalized_jobs:
            if description is None:
                # Evaluated on an earlier run; the fetcher skipped its detail.
                continue
            is_eligible, result, has_eligibility_signal = evaluate_job(
                source, profile, threshold, title, location, context, description
            )
            company = company or source_company
            if is_eligible and posting_key(company, "") in excluded_companies:
                is_eligible = False
                result = {**result, "failed": result["failed"] + [f"excluded company: {company}"]}
            scored_jobs.append((job_id, title, url, result))
            if is_eligible:
                if source.get("aggregator") and company:
                    display_title = f"{title} @ {company}"
                else:
                    display_title = title
                eligible_jobs.append(
                    (job_id, display_title, url, result, posting_key(company, title))
                )
            elif debug_rejections:
                reasons = _rejection_reasons(
                    result, threshold, has_eligibility_signal
                )
                rejection_counts.update(reasons)
                print(
                    f"DEBUG REJECT [{name}] id={job_id!r} title={title!r} "
                    f"location={(location or '<unknown>')!r} "
                    f"score={result['score']}/{threshold} "
                    f"failed={json.dumps(reasons, ensure_ascii=False)}"
                )
        update_tracker(name, scored_jobs)
        new_jobs = []
        new_keys = []
        duplicate_ids = set()
        for job_id, title, url, result, key in eligible_jobs:
            if job_id in notified_ids:
                # Delivered on an earlier run: make sure its key is on record.
                posting_keys.setdefault(key, today.isoformat())
            elif key in posting_keys or key in new_keys:
                # Same company + title already delivered by another source or
                # earlier in this batch (e.g. one role posted in several cities).
                duplicate_ids.add(job_id)
            else:
                new_jobs.append(
                    (title, url, result["categories"], result["score"], result["summary"])
                )
                new_keys.append(key)
        notified_ids.update(duplicate_ids)

        if debug_rejections:
            already_notified = sum(
                job[0] in notified_ids for job in eligible_jobs
            )
            reason_summary = ", ".join(
                f"{reason}={count}"
                for reason, count in rejection_counts.most_common()
            ) or "none"
            print(
                f"DEBUG SUMMARY [{name}] fetched={len(normalized_jobs)} "
                f"eligible={len(eligible_jobs)} rejected={len(normalized_jobs) - len(eligible_jobs)} "
                f"already_notified={already_notified} new_eligible={len(new_jobs)} "
                f"cross_source_duplicates={len(duplicate_ids)} "
                f"reasons: {reason_summary}"
            )

        first_run = notified_state_key not in state
        if new_jobs and first_run and source.get("quiet_first_run"):
            # A newly added broad source would otherwise flood Discord with its
            # whole backlog. Record the backlog as seen and alert from next run.
            print(f"{name}: first run, recorded {len(new_jobs)} existing posting(s) without alerting.")
            notified_ids.update(job[0] for job in eligible_jobs)
            for key in new_keys:
                posting_keys[key] = today.isoformat()
        elif new_jobs:
            print(f"{name}: {len(new_jobs)} new matching posting(s).")
            try:
                send_discord_notification(webhook_url, name, new_jobs)
            except Exception as exc:
                print(f"WARN: failed to notify for {name}: {exc}", file=sys.stderr)
                any_errors = True
            else:
                notified_ids.update(job[0] for job in eligible_jobs)
                for key in new_keys:
                    posting_keys[key] = today.isoformat()
        else:
            print(f"{name}: no new matching postings.")

        # Keep a complete inventory for auditing while tracking delivered matches
        # separately. The v2 key creates one catch-up pass for eligible jobs that
        # the old all-jobs state marked seen before location/seniority fixes.
        state[state_key] = sorted(current_ids)
        state[notified_state_key] = sorted(notified_ids)
        time.sleep(float(source.get("request_delay", 1)))

    state[POSTING_KEYS_STATE_KEY] = dict(sorted(posting_keys.items()))
    save_state(state)
    if any_errors:
        sys.exit(2)


if __name__ == "__main__":
    main()
