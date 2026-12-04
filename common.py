import datetime
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote, urlsplit

import requests

VERSION = "0.94.10"  # equal to the version in package.json and pyproject.toml (a test checks it)
SITE_URL = "https://ravidorr.github.io/misra/"
CONTACT = "raanan@avidor.org"
ROBOTS_TOKEN = "Misra"  # the product token that robots.txt groups name
# The one User-Agent of every request the project makes: it says who we are, where to read about us and how to write.
USER_AGENT = f"{ROBOTS_TOKEN}/{VERSION} (+{SITE_URL}; {CONTACT})"
_s = requests.Session()
_s.headers["User-Agent"] = USER_AGENT
_last: dict[str, float] = {}
_lock = threading.Lock()
DELAY = 1.0  # seconds between requests to the same host
DROP_HOLD_DAYS = 3  # a sharp drop in a browser crawl is held on this many days in a row; the next day believes it
DROP_NOTE = "sharp drop"  # crawl log note prefix of a held crawl
DROP_BELIEVED = f"drop believed after {DROP_HOLD_DAYS} held days"  # note prefix of the crawl that believed one

# robots.txt (the lawyer's answer, PLAN.md step 6.6). One switch: False logs what would be skipped and skips nothing.
ROBOTS_ENFORCED = True
DB = "data/jobs.db"  # a per-run scratch file, rebuilt from Supabase by `sync_supabase.py --pull`; never committed
PULLED = 1  # `PRAGMA user_version` of a history that a pull wrote: the sync refuses any other file
CRAWL_LOG_DAYS = 90  # Supabase keeps this many days of crawl log (the crawl reads it all back each run)
# `crawl_log.id` is Supabase's id: the pull fills it, so a row with none is one of this run (the sync still writes it).
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  company TEXT, job_id TEXT, title TEXT, team TEXT, location TEXT, url TEXT, posted TEXT,
  first_seen TEXT, last_seen TEXT, status TEXT DEFAULT 'open', reported INTEGER DEFAULT 0,
  PRIMARY KEY(company, job_id));
CREATE TABLE IF NOT EXISTS crawl_log(
  ts TEXT, company TEXT, ats TEXT, ok INTEGER, n_jobs INTEGER, note TEXT, id INTEGER);
"""
ROBOTS_NOTE = "robots.txt does not allow it"  # crawl log note prefix of a company skipped because of robots.txt
ROBOTS_MAX_PURGE_COMPANIES = 10  # the sync deletes the jobs of at most this many robots.txt-skipped companies a run
ROBOTS_TIMEOUT = 10
ROBOTS_MAX_BYTES = 500 * 1024  # RFC 9309: a parser reads at least the first 500 KiB
HTTP_OK = 200
HTTP_TOO_MANY = 429
HTTP_SERVER_ERROR = 500
# Hosts and paths a service publishes for programmatic use (an ATS's public job-board API). A blanket `Disallow: /`
# written for crawlers of pages does not cover them; a rule that names the API path does.
# The mechanism for a host that has WRITTEN permission to be called despite a blanket `Disallow: /`. A written
# permission from the host's owner is the only reason to add a host here. api.smartrecruiters.com answers
# `User-agent: *` with `Disallow: /` and allows only LinkedInBot under /v1/companies/; SmartRecruiters approved our
# reading of its public posting API in writing on 2026-11-22 (told to the maintainer), so it is listed. A rule that
# names the API path is still honoured. See CONTRIBUTING.md, "How the crawler behaves".
ROBOTS_API_EXCEPTION_HOSTS: frozenset[str] = frozenset({"api.smartrecruiters.com"})
API_HOSTS = frozenset({"boards-api.greenhouse.io", "api.lever.co", "api.eu.lever.co", "api.ashbyhq.com"}) | (
    ROBOTS_API_EXCEPTION_HOSTS
)
API_PATHS = ("/api/v1/widget/", "/wday/cxs/", "/hcmRestApi/", "/widgets")

# The one list of every company: those we crawl, those we only researched, those that asked to be removed. Its home is
# the Supabase table `companies`; this file is the scratch copy that `sync_supabase.py --pull` writes (git-ignored)
COMPANIES = "data/companies.json"
EXCLUDED_MIN_NAME = 2  # a shorter name is a typo, not a company
EXCLUDED_MAX = 200
MAX_PURGE_COMPANIES = 3  # a run deletes the data of at most this many companies; more means a mistake in the list


class ExclusionError(Exception):
    """The exclusion list cannot be read or cannot be trusted; the message says which record and why."""


def load_excluded(path: str = COMPANIES) -> list[str]:
    """The company names on the exclusion list: the records of the pulled list (data/companies.json) that have an
    `excluded` field ({reason, date_added}), stripped, in the order of the file.

    A company on the list is never crawled and its data is deleted. A file that is missing, is not a list of records,
    holds an excluded record with a blank or very short name, a name twice, a reason that is blank or a date that is
    not a date, or more than EXCLUDED_MAX excluded records raises ExclusionError: a list nobody can trust must stop
    the run, not be skipped."""
    try:
        with open(path, encoding="utf-8") as fh:
            records = json.load(fh)
    except (OSError, ValueError) as exc:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
        raise ExclusionError(f"{path}: cannot be read ({type(exc).__name__})") from None
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise ExclusionError(f"{path}: it must be a list of records")
    rows = [(number, r) for number, r in enumerate(records, start=1) if r.get("excluded") is not None]
    if len(rows) > EXCLUDED_MAX:
        raise ExclusionError(f"{path}: more than {EXCLUDED_MAX} excluded records")
    names: list[str] = []
    for number, record in rows:
        where, name = f"{path} record {number}", record.get("name")
        name = name.strip() if isinstance(name, str) else ""
        if len(name) < EXCLUDED_MIN_NAME:
            raise ExclusionError(f"{where}: the company name is blank or shorter than {EXCLUDED_MIN_NAME}")
        if name.casefold() in {n.casefold() for n in names}:
            raise ExclusionError(f"{where}: a name is on the list twice")  # not which: the log is public
        why = record["excluded"]
        if not isinstance(why, dict) or not isinstance(why.get("reason"), str) or not why["reason"].strip():
            raise ExclusionError(f"{where}: the reason is blank")
        try:
            datetime.date.fromisoformat(why["date_added"])
        except (KeyError, TypeError, ValueError):
            raise ExclusionError(f"{where}: date_added is not a YYYY-MM-DD date") from None
        names.append(name)
    return names


def open_history() -> sqlite3.Connection:
    """The scratch history written by `sync_supabase.py --pull`. A missing file stops the caller: connecting would
    create an empty one, and a crawl or a dashboard built from an empty history looks like a company that closed
    everything."""
    if not os.path.exists(DB):
        raise SystemExit(f"{DB} is missing: run `python sync_supabase.py --pull` first (it rebuilds it from Supabase)")
    return sqlite3.connect(DB)


def is_excluded(name: str, excluded: list[str]) -> bool:
    """Whether a company is on the list. Case does not matter here: skipping too much is the safe error."""
    return name.strip().casefold() in {n.casefold() for n in excluded}


def load_companies(path: str = COMPANIES) -> list[dict[str, Any]]:
    """Every record of the pulled data/companies.json, crawled or not (see `crawled_companies`)."""
    with open(path, encoding="utf-8") as fh:
        return cast("list[dict[str, Any]]", json.load(fh))


# Every key a record may have, in the order they are written: a person's fields and the discovered ones
RECORD_KEYS = (
    "name",
    "domain",
    "segment",
    "crawl",
    "careers_url",
    "ats",
    "slug",
    "source",
    "status",
    "israel_only",
    "verify",
    "links",
    "gap",
    "excluded",
)


def https_only(url: str) -> str:
    """The address with an `http://` start made `https://` (the table of companies refuses any other address)."""
    return "https://" + url[len("http://") :] if url[: len("http://")].lower() == "http://" else url


def crawled_companies(companies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The companies the pipeline crawls: `crawl` is exactly true and there is no exclusion. The others are researched
    sites kept for the coverage card (`gap`) and the companies that asked to be removed (`excluded`, a legal
    commitment): none is crawled, and none is requested except by the read-only daily recheck of the researched records
    with the gap reasons `no_openings` and `crawl_failing` (`run.recheck_targets`). A record that does not say `crawl`
    is not crawled."""
    return [c for c in companies if c.get("crawl") is True and c.get("excluded") is None]


def host_of(url: str) -> str:
    return re.sub(r"^https?://([^/]+).*", r"\1", url)


def reserve_slot(host: str) -> float:
    """Claim the next turn on a host and return the seconds to wait before using it. Every client of the project (the
    adapters' requests and the browser crawl) takes its turns here, so one host sees at most one request a DELAY."""
    with _lock:
        wait = _last.get(host, 0) + DELAY - time.time()
        _last[host] = max(time.time(), _last.get(host, 0) + DELAY)
    return wait


RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})  # a server saying "try again later", never 403 or a challenge
RETRIES = 2  # a request that opted in is repeated at most this many times, only after a transient failure
RETRY_BACKOFF = 5.0  # seconds before the first repeat without a Retry-After; doubled for the second
RETRY_AFTER_MAX = 30.0  # the longest Retry-After honoured, so one board cannot stall the run
_outcome = threading.local()  # per thread: how the last request ended, for the crawl log


@dataclass(frozen=True)
class Pace:
    """A group of hosts that one provider throttles together, by client address rather than by host."""

    gap: float  # seconds between ANY two requests of the group, whichever host they go to
    retry_after_max: float  # the longest Retry-After honoured for the group
    budget: float  # the most seconds of waiting after a refusal a run spends on the group; then no more repeats


# Workday serves every tenant (`tenant.wdN.myworkdayjobs.com`) from shared edges and answers 429 by client address, so
# the one-request-a-second rule of a host is not enough: 25 boards read by 8 threads in the daily run all got 429.
# One request every WORKDAY_GAP seconds in the whole run: about 150 requests (25 boards, a few pages each) cost 5
# minutes, spread under the 20 minute limit of the crawl step. Waiting after a 429 is at most 3 minutes in all
# (a refusal also pushes back the next turn of every board), and a board whose 429 persists is not asked again.
WORKDAY_GAP = 2.0
PACES = {"workday": Pace(gap=WORKDAY_GAP, retry_after_max=60.0, budget=180.0)}
_pool_spent: dict[str, float] = {}  # group -> seconds of waiting after a refusal spent so far
_pool_given_up: set[str] = set()  # hosts whose 429 persisted: not requested again in this run
_pool_requests: dict[str, int] = {}


def pool_report() -> str:
    """Counts only: the requests of each paced group, the seconds waited after a refusal and the boards given up."""
    with _lock:
        groups = [f"{n} {_pool_requests.get(n, 0)} requests, {_pool_spent.get(n, 0.0):.0f}s waited" for n in PACES]
        return f"{'; '.join(groups)}; {len(_pool_given_up)} hosts not asked again after a persistent 429"


def last_failure() -> str:
    """How the last request of this thread failed ("HTTP 503", "Timeout", "ConnectionError"), or '' when it answered
    200 or sent nothing. Only the status or the kind of error, never a page's text."""
    return cast("str", getattr(_outcome, "failure", ""))


def _retry_wait(r: requests.Response | None, attempt: int, cap: float = RETRY_AFTER_MAX) -> float:
    """Seconds to wait before the next try: the Retry-After the server sent (in seconds), else a doubling backoff."""
    header = r.headers.get("Retry-After", "") if r is not None else ""
    if header.isdigit():
        return min(float(header), cap)
    return float(RETRY_BACKOFF * 2**attempt)


def _cool_pool(r: requests.Response | None, attempt: int, pool: str) -> bool:
    """A transient failure of a request of the group, retried or not: push every request of the group back by the
    wait the server asked for (they take their turns after it) and charge it to the group's budget. False when the
    budget is spent: the group is then not pushed back any more, and the request gets no repeat."""
    wait = _retry_wait(r, attempt, PACES[pool].retry_after_max)
    with _lock:
        if _pool_spent.get(pool, 0.0) + wait > PACES[pool].budget:
            return False
        _pool_spent[pool] = _pool_spent.get(pool, 0.0) + wait
        _last[pool] = max(_last.get(pool, 0), time.time() + wait)
    return True


def _await_paced_turn(host: str, pool: str) -> None:
    """Wait until the host's turn AND the group's turn are both due, then take them at that same moment (it is the time
    the request is sent, in both schedules). The clocks are read again after every sleep, so a refusal that pushed the
    group back while this request slept is respected."""
    gap = PACES[pool].gap
    while True:
        with _lock:
            now = time.time()
            due = max(_last.get(host, 0) + DELAY, _last.get(pool, 0) + gap)
            if due <= now:
                _last[host] = _last[pool] = now
                _pool_requests[pool] = _pool_requests.get(pool, 0) + 1
                return
        time.sleep(due - now)


def _send(method: str, url: str, retry: bool = False, pool: str = "", **kw: Any) -> requests.Response | None:
    """One request on its turn. With retry, a timeout, 429 or 5xx is tried again up to RETRIES times after a wait.
    Each try takes its turn on the host, so the one-request-a-second rule holds, and on the pace of its `pool` when it
    has one. A pooled request that was refused with a 429 for good gives its host up for the rest of the run.
    Nothing else is repeated."""
    kw.setdefault("timeout", 20)
    host = host_of(url)
    paced = pool in PACES
    if paced and host in _pool_given_up:
        _outcome.failure = "HTTP 429"
        return None
    attempt = 0
    while True:
        if paced:
            _await_paced_turn(host, pool)
        elif (wait := reserve_slot(host)) > 0:
            time.sleep(wait)
        r: requests.Response | None = None
        try:
            r = cast("requests.Response", getattr(_s, method)(url, **kw))
            _outcome.failure = "" if r.status_code == HTTP_OK else f"HTTP {r.status_code}"
            transient = r.status_code in RETRY_STATUSES
        except requests.Timeout:
            _outcome.failure, transient = "Timeout", True
        except requests.RequestException as exc:
            _outcome.failure, transient = type(exc).__name__, False
        again = retry and attempt < RETRIES
        if transient and paced:
            again = _cool_pool(r, attempt, pool) and again  # the group is pushed back whether or not this one repeats
        elif transient and again:
            time.sleep(_retry_wait(r, attempt))
        if transient and again:
            attempt += 1
            continue
        if paced and r is not None and r.status_code == HTTP_TOO_MANY:
            with _lock:
                _pool_given_up.add(host)
        return r


_Rule = tuple[bool, str]  # (allow, path pattern)
_robots: dict[str, list[_Rule] | None] = {}  # origin -> our rules; None when there is no robots.txt to follow
_robots_locks: dict[str, threading.Lock] = {}
_robots_state = threading.local()  # per thread: the host that blocked the last request, if any
ROBOTS_WOULD_BLOCK: dict[str, str] = {}  # host -> first url, filled whether or not robots.txt is enforced


def _group_rules(text: str) -> list[_Rule]:
    """The Allow and Disallow rules that apply to ROBOTS_TOKEN: the groups that name it, else the `*` groups (RFC 9309).
    Groups for the same agent add up. An empty Disallow is no rule. Lines that are not directives are ignored."""
    groups: list[tuple[set[str], list[_Rule]]] = []
    agents_open = False
    for raw in text.lstrip("﻿").splitlines():
        key, sep, value = raw.split("#", 1)[0].strip().partition(":")
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if not agents_open:
                groups.append((set(), []))
            groups[-1][0].add(value.lower())
            agents_open = True
        elif key in ("allow", "disallow"):
            agents_open = False
            if value and groups:
                groups[-1][1].append((key == "allow", value))
    ours = [rules for agents, rules in groups if ROBOTS_TOKEN.lower() in agents]
    if not ours:
        ours = [rules for agents, rules in groups if "*" in agents]
    return [rule for rules in ours for rule in rules]


def _matches(pattern: str, path: str) -> bool:
    """Does a robots.txt pattern match the start of the path? `*` is any run of characters, a final `$` anchors the
    end. The pieces between the stars are found one after the other, leftmost first: that is exact for stars alone, and
    it cannot blow up on a hostile pattern the way a regular expression with many stars can."""
    anchored = pattern.endswith("$")
    parts = unquote(pattern[:-1] if anchored else pattern).split("*")
    if not path.startswith(parts[0]):
        return False
    if len(parts) == 1:
        return path == parts[0] if anchored else True
    pos = len(parts[0])
    for part in parts[1:-1]:
        found = path.find(part, pos)
        if found < 0:
            return False
        pos = found + len(part)
    last = parts[-1]
    if anchored:
        return path.endswith(last) and len(path) - len(last) >= pos
    return path.find(last, pos) >= 0


def _api_url(url: str) -> bool:
    parts = urlsplit(url)
    return (parts.hostname or "") in API_HOSTS or parts.path.startswith(API_PATHS)


def rules_allow(rules: list[_Rule], url: str, api: bool = False) -> bool:
    """RFC 9309 matching: the longest matching pattern wins, Allow wins a tie, no match means allowed. For an API url a
    rule that blocks the whole site (`/` or `/*`) is left out: it is written for pages, and the API is published for
    programs. /robots.txt itself is always allowed."""
    parts = urlsplit(url)
    path = unquote((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
    if path == "/robots.txt":
        return True
    best_length, allowed = -1, True
    for allow, pattern in rules:
        if api and not allow and pattern in ("/", "/*"):
            continue
        if _matches(pattern, path) and (len(pattern) > best_length or (len(pattern) == best_length and allow)):
            best_length, allowed = len(pattern), allow
    return allowed


def _load_robots(origin: str) -> list[_Rule] | None:
    """Fetch and parse origin/robots.txt. A request that fails, a 404 or any other 4xx, and a 5xx all mean "no rules"
    (a failure and a 5xx are logged). The fetch takes its turn like any request, so it is as polite as a crawl."""
    r = _send("get", f"{origin}/robots.txt", timeout=ROBOTS_TIMEOUT)
    if r is None:
        print(f"robots.txt: {origin} did not answer, treating everything as allowed")
        return None
    if r.status_code >= HTTP_SERVER_ERROR:
        print(f"robots.txt: {origin} answered HTTP {r.status_code}, treating everything as allowed")
        return None
    if r.status_code != HTTP_OK:
        return None
    return _group_rules(r.text[:ROBOTS_MAX_BYTES])


def robots_allows(url: str) -> bool:
    """May we fetch this url under its host's robots.txt? Fetched once per host and run. Never raises."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return True
    origin = f"{parts.scheme}://{parts.netloc}"
    with _lock:
        guard = _robots_locks.setdefault(origin, threading.Lock())
    with guard:  # one fetch per host even when several threads ask at once
        if origin not in _robots:
            _robots[origin] = _load_robots(origin)
    rules = _robots[origin]
    if rules is None:
        return True
    allowed = rules_allow(rules, url, api=_api_url(url))
    if not allowed:
        ROBOTS_WOULD_BLOCK.setdefault(parts.netloc, url)
    return allowed


def robots_gate(url: str) -> bool:
    """True when the request may go ahead. A disallowed url is refused only while ROBOTS_ENFORCED, and then the thread
    is marked so the caller can tell a skip from a failure (see robots_blocked)."""
    if robots_allows(url):
        return True
    if not ROBOTS_ENFORCED:
        return True
    _robots_state.host = host_of(url)
    return False


def reset_robots_block() -> None:
    _robots_state.host = ""
    _outcome.failure = ""


def robots_blocked() -> str:
    """The host whose robots.txt refused a request of this thread since reset_robots_block, or ''."""
    return cast("str", getattr(_robots_state, "host", ""))


def _request(method: str, url: str, **kw: Any) -> requests.Response | None:
    # the address that is actually fetched, query parameters included, is the one robots.txt is asked about
    full = requests.Request(method, url, params=kw.get("params")).prepare().url or url
    if not robots_gate(full):
        return None
    return _send(method, url, **kw)


def get(url: str, **kw: Any) -> requests.Response | None:
    return _request("get", url, **kw)


def post(url: str, **kw: Any) -> requests.Response | None:
    return _request("post", url, **kw)


def slug_candidates(name: str, domain: str) -> list[str]:
    base = domain.split(".", 1)[0].lower()
    n = re.sub(r"[^a-z0-9]+", "", name.lower())
    nd = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    out: list[str] = []
    for s in (base, n, nd, base + "hq", base + "inc"):
        if s and s not in out:
            out.append(s)
    return out


_PLACES = re.compile(
    r"israel|tel[ -]?aviv|jerusalem|haifa|herzliya|ra'?anana|petah|petach|\bramat|netanya|rehovot|yokneam|kfar"
    r"|be'?er[ -]?sheva|holon|rishon|hod hasharon|airport city|migdal|\bISR\b"
    r"|ash(?:k|q)elon|ashdod|[kq]iryat|yoqneam|dimona|nes[ -]ziona|\blod\b|modi'?in|caesarea|misgav|karmiel|eilat"
    r"|ramat[ -]gan|givatayim|bnei[ -]brak|bat[ -]yam|rosh[ -]ha'?ayin|hadera|afula|tiberias",
    re.I,
)
_US_WORDS = re.compile(
    r"united states|\busa\b|illinois|chicago|naperville|schaumburg|springfield|oak brook|rosemont", re.I
)
_US_CODES = re.compile(
    r"\bUS\b|,\s*(?:AL|AK|AZ|AR|CA|CO|CT|DC|DE|FL|GA|HI|IA|ID|IN|KS|KY|LA|MA|MD|ME|MI|MN|MO|MS|MT|NC|ND|NE|NH|NJ|NM|NV"
    r"|NY|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VA|VT|WA|WI|WV|WY)\b"
)
_BARE_IL = re.compile(r"\bIL\b")


class _IsraelMatcher:
    """True for locations in Israel. A place name decides. The bare country code `IL` also counts ("Caesarea, IL",
    "IL: Tel Aviv") unless the location points to the US, where `IL` is Illinois ("Chicago, IL", "US-IL-Remote")."""

    def names_a_place(self, text: str) -> bool:
        """True when text names an Israeli place or the country itself, never on the bare code `IL` alone."""
        return bool(_PLACES.search(text))

    def search(self, text: str) -> bool:
        if _PLACES.search(text):
            return True
        if not _BARE_IL.search(text):
            return False
        return not (_US_WORDS.search(text) or _US_CODES.search(text))


ISRAEL = _IsraelMatcher()
