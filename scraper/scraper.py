from concurrent.futures import ThreadPoolExecutor, as_completed
import argparse
from datetime import datetime
from pathlib import Path
import re
import sqlite3
import time
import requests
from requests.adapters import HTTPAdapter

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "seen_jobs.db"

GREENHOUSE_BOARDS_PATH = BASE_DIR / "valid_boards.txt"
LEVER_BOARDS_PATH = BASE_DIR / "lever_boards.txt"
ASHBY_BOARDS_PATH = BASE_DIR / "ashby_boards.txt"

SIMPLIFY_FEEDS = {
    "simplify-summer2027": "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json",
    "simplify-offseason2027": "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings-off-season.json",
}

HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) job-watcher/0.2"}
MAX_WORKERS = 2

INTERN_RE = re.compile(r"\b(intern|internship|internships|co-?op)\b", re.IGNORECASE)
EXCLUDE_RE = re.compile(r"\b(phd|postdoc|master'?s only|mba)\b", re.IGNORECASE)
CS_ROLE_RE = re.compile(
    r"\b("
    r"software|swe|developer|engineer|programmer|coding|"
    r"computer science|cs|backend|frontend|full[- ]?stack|"
    r"data|analyst|machine learning|ml|ai|security|cyber|cloud|"
    r"devops|sre|systems|platform|qa|test|network|database|it\b"
    r")",
    re.IGNORECASE,
)
REMOTE_RE = re.compile(r"\b(remote|work from home|wfh|distributed)\b", re.IGNORECASE)
LOCAL_RE = re.compile(
    r"\b("
    r"galax|blacksburg|radford|christiansburg|wytheville|"
    r"marion|roanoke|salem|pulaski|floyd|new river valley|"
    r"dublin,\s*(va|virginia)|dublin\s+va"
    r")\b",
    re.IGNORECASE,
)
NON_US_RE = re.compile(
    r"\b(ireland|uk|united kingdom|england|canada|germany|india|france|netherlands|europe|australia|singapore|japan)\b",
    re.IGNORECASE,
)


def load_tokens(path: Path) -> list[str]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return list(dict.fromkeys(line.strip().lower() for line in lines if line.strip() and not line.startswith("#")))


def build_session() -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=MAX_WORKERS, pool_maxsize=MAX_WORKERS)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(HEADERS)
    return session


def init_db(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS seen_jobs (
            board TEXT NOT NULL,
            job_id TEXT NOT NULL,
            title TEXT NOT NULL,
            location TEXT NOT NULL,
            url TEXT NOT NULL,
            first_seen TEXT NOT NULL,
            PRIMARY KEY (board, job_id)
        )
        """
    )
    conn.commit()


def classify_match(title: str, location: str, mode: str) -> str | None:
    combined = f"{title} {location}"
    is_non_us = bool(NON_US_RE.search(combined))
    is_remote = bool(REMOTE_RE.search(combined)) and not is_non_us
    is_local = bool(LOCAL_RE.search(location)) and not is_non_us

    if mode == "remote":
        return "remote" if is_remote else None
    if mode == "local":
        return "local" if is_local else None
    if is_remote:
        return "remote"
    if is_local:
        return "local"
    return None


def get_json_with_retry(session: requests.Session, url: str) -> tuple[dict | list | None, str | None]:
    for attempt in range(4):
        try:
            response = session.get(url, timeout=15)
            if response.status_code == 429:
                retry_after = float(response.headers.get("Retry-After", 2 * (attempt + 1)))
                time.sleep(min(retry_after, 10))
                continue
            response.raise_for_status()
            return response.json(), None
        except requests.RequestException as exc:
            if attempt == 3:
                return None, str(exc)
            delay = 2.0 * (attempt + 1) if "NameResolutionError" in str(exc) else 0.75 * (attempt + 1)
            time.sleep(delay)
    return None, "no response"


def fetch_greenhouse(
    session: requests.Session, board_token: str, mode: str
) -> tuple[str, list[dict[str, str]], str | None]:
    data, err = get_json_with_retry(session, f"https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs")
    if err or not isinstance(data, dict):
        return f"gh:{board_token}", [], err or "invalid json"

    matches: list[dict[str, str]] = []
    for job in data.get("jobs", []):
        title = job.get("title", "")
        location = (job.get("location") or {}).get("name", "")
        if not INTERN_RE.search(title) or EXCLUDE_RE.search(title) or not CS_ROLE_RE.search(title):
            continue
        bucket = classify_match(title, location, mode)
        if not bucket:
            continue
        matches.append(
            {
                "board": f"gh:{board_token}",
                "id": str(job["id"]),
                "title": f"[{bucket}] {title}",
                "location": location,
                "url": job["absolute_url"],
            }
        )
    return f"gh:{board_token}", matches, None


def fetch_lever(
    session: requests.Session, board_token: str, mode: str
) -> tuple[str, list[dict[str, str]], str | None]:
    data, err = get_json_with_retry(session, f"https://api.lever.co/v0/postings/{board_token}?mode=json")
    if err or not isinstance(data, list):
        return f"lever:{board_token}", [], err or "invalid json"

    matches: list[dict[str, str]] = []
    for job in data:
        title = job.get("text", "")
        categories = job.get("categories") or {}
        location = categories.get("location", "")
        workplace = job.get("workplaceType", "")
        loc_combined = f"{location} {workplace}".strip()

        if not INTERN_RE.search(title) or EXCLUDE_RE.search(title) or not CS_ROLE_RE.search(title):
            continue
        bucket = classify_match(title, loc_combined, mode)
        if not bucket:
            continue
        matches.append(
            {
                "board": f"lever:{board_token}",
                "id": str(job["id"]),
                "title": f"[{bucket}] {title}",
                "location": location or workplace,
                "url": job.get("hostedUrl", ""),
            }
        )
    return f"lever:{board_token}", matches, None


def fetch_ashby(
    session: requests.Session, board_token: str, mode: str
) -> tuple[str, list[dict[str, str]], str | None]:
    data, err = get_json_with_retry(session, f"https://api.ashbyhq.com/posting-api/job-board/{board_token}")
    if err or not isinstance(data, dict):
        return f"ashby:{board_token}", [], err or "invalid json"

    matches: list[dict[str, str]] = []
    for job in data.get("jobs", []):
        if not job.get("isListed", True):
            continue
        title = job.get("title", "")
        emp_type = job.get("employmentType", "")
        location = job.get("location", "")
        workplace = job.get("workplaceType", "")
        loc_combined = f"{location} {workplace}".strip()

        is_intern = bool(INTERN_RE.search(title)) or emp_type == "Intern"
        if not is_intern or EXCLUDE_RE.search(title) or not CS_ROLE_RE.search(title):
            continue
        bucket = classify_match(title, loc_combined, mode)
        if not bucket:
            continue
        matches.append(
            {
                "board": f"ashby:{board_token}",
                "id": str(job.get("id") or job.get("jobUrl")),
                "title": f"[{bucket}] {title}",
                "location": location or workplace,
                "url": job.get("jobUrl", ""),
            }
        )
    return f"ashby:{board_token}", matches, None


def fetch_simplify_feed(
    session: requests.Session, feed_name: str, url: str, mode: str
) -> tuple[str, list[dict[str, str]], str | None]:
    data, err = get_json_with_retry(session, url)
    if err or not isinstance(data, list):
        # Off-season file is optional in case repo only maintains listings.json
        if "offseason" in feed_name and err and "404" in err:
            return feed_name, [], None
        return feed_name, [], err or "invalid json"

    matches: list[dict[str, str]] = []
    for job in data:
        if not job.get("active", False):
            continue
        company = job.get("company_name", "Unknown")
        title = job.get("title", "")
        locations = job.get("locations") or []
        location_str = ", ".join(locations) if isinstance(locations, list) else str(locations)
        degrees = " ".join(job.get("degrees") or [])

        if EXCLUDE_RE.search(title) or EXCLUDE_RE.search(degrees):
            continue
        if not CS_ROLE_RE.search(f"{title} {job.get('category', '')}"):
            continue

        bucket = classify_match(title, location_str, mode)
        if not bucket:
            continue

        job_url = job.get("url", "")
        job_id = str(job.get("id") or f"{company}:{title}:{job_url}")
        terms = ", ".join(job.get("terms") or [])
        term_suffix = f" ({terms})" if terms else ""

        matches.append(
            {
                "board": feed_name,
                "id": job_id,
                "title": f"[{bucket}] {company} — {title}{term_suffix}",
                "location": location_str,
                "url": job_url,
            }
        )
    return feed_name, matches, None


def record_new_jobs(conn: sqlite3.Connection, jobs: list[dict[str, str]]) -> list[dict[str, str]]:
    new_jobs: list[dict[str, str]] = []
    now = datetime.now().isoformat(timespec="seconds")

    for job in jobs:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO seen_jobs (board, job_id, title, location, url, first_seen)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (job["board"], job["id"], job["title"], job["location"], job["url"], now),
        )
        if cursor.rowcount == 1:
            new_jobs.append(job)

    conn.commit()
    return new_jobs


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["remote", "local", "both"], default="both")
    args = parser.parse_args()

    gh_tokens = load_tokens(GREENHOUSE_BOARDS_PATH)
    lever_tokens = load_tokens(LEVER_BOARDS_PATH)
    ashby_tokens = load_tokens(ASHBY_BOARDS_PATH)

    all_fresh: list[dict[str, str]] = []
    total_matches = 0
    errors = 0

    with sqlite3.connect(DB_PATH) as conn, build_session() as session:
        init_db(conn)

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = []
            for t in gh_tokens:
                futures.append(pool.submit(fetch_greenhouse, session, t, args.mode))
            for t in lever_tokens:
                futures.append(pool.submit(fetch_lever, session, t, args.mode))
            for t in ashby_tokens:
                futures.append(pool.submit(fetch_ashby, session, t, args.mode))
            for name, url in SIMPLIFY_FEEDS.items():
                futures.append(pool.submit(fetch_simplify_feed, session, name, url, args.mode))

            for future in as_completed(futures):
                source, matches, err = future.result()
                if err:
                    errors += 1
                    if errors <= 8:
                        print(f"[ERR] {source}: {err}")
                    continue

                total_matches += len(matches)
                fresh = record_new_jobs(conn, matches)
                all_fresh.extend(fresh)
                if matches:
                    print(f"[{source}] {len(matches)} matches, {len(fresh)} new")

    total_sources = len(gh_tokens) + len(lever_tokens) + len(ashby_tokens) + len(SIMPLIFY_FEEDS)
    print(
        f"\nMode: {args.mode} | Scanned {total_sources} sources ({errors} errors) | "
        f"Matches: {total_matches} | New saved: {len(all_fresh)}"
    )
    for job in all_fresh:
        print(f"- [{job['board']}] {job['title']} ({job['location']}): {job['url']}")


if __name__ == "__main__":
    main()
