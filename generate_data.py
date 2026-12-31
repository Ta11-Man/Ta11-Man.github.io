import datetime
import json
import os
import sys
import time

import requests

try:
    from dotenv import load_dotenv

    # Load variables from .env file if it exists (local development)
    load_dotenv()
except ImportError:
    pass

# CONFIGURATION
# ---------------------------------------------------------
USERNAME = "Ta11-Man"
TOKEN = os.environ.get("GITHUB_TOKEN")  # Best practice: load from environment variable
OUTPUT_FILE = "data.json"
START_YEAR = 2023
OVERLAP_DAYS = 2  # Small overlap to catch timezone-boundary commits
MAX_RETRIES = 2
REQUEST_TIMEOUT = 20
# ---------------------------------------------------------

HEADERS = {}


def is_leap_year(year):
    return (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0)


def expected_days_in_year(year):
    return 366 if is_leap_year(year) else 365


def parse_iso_date(value):
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.date.fromisoformat(value[:10])
    except ValueError:
        return None


def load_existing_data(path):
    if not os.path.exists(path):
        return {"gitCommits": [], "publicRepos": []}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("Root JSON value is not an object")
        data.setdefault("gitCommits", [])
        data.setdefault("publicRepos", [])
        return data
    except Exception as e:
        print(f"Warning: Could not load existing {path} ({e}); starting fresh.")
        return {"gitCommits": [], "publicRepos": []}


def run_query(query, variables=None):
    payload = {"query": query}
    if variables:
        payload["variables"] = variables

    last_error = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            response = requests.post(
                "https://api.github.com/graphql",
                json=payload,
                headers=HEADERS,
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 200:
                data = response.json()
                if "errors" in data:
                    raise RuntimeError(f"GraphQL Errors: {data['errors']}")
                return data
            if response.status_code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                wait_seconds = 2 ** (attempt + 1)
                print(
                    f"Transient HTTP {response.status_code}; retrying in {wait_seconds}s..."
                )
                time.sleep(wait_seconds)
                continue
            raise RuntimeError(
                f"Query failed with HTTP {response.status_code}.\n"
                f"Response Body: {response.text}\n"
                f"Query:\n{query}"
            )
        except (requests.RequestException, ValueError) as e:
            last_error = e
            if attempt < MAX_RETRIES:
                wait_seconds = 2 ** (attempt + 1)
                print(f"Request error ({e}); retrying in {wait_seconds}s...")
                time.sleep(wait_seconds)
                continue
            raise RuntimeError(f"Query failed after {MAX_RETRIES + 1} attempts: {e}") from e

    raise RuntimeError(f"Query failed: {last_error}")


def get_contributions_range(start_date, end_date):
    # GraphQL query using 'viewer' is significantly faster and avoids 503 backend routing drops
    query = """
    query($from: DateTime!, $to: DateTime!) {
      viewer {
        contributionsCollection(from: $from, to: $to) {
          contributionCalendar {
            weeks {
              contributionDays {
                contributionCount
                date
              }
            }
          }
        }
      }
    }
    """

    variables = {
        "from": f"{start_date.isoformat()}T00:00:00Z",
        "to": f"{end_date.isoformat()}T23:59:59Z",
    }

    result = run_query(query, variables)
    calendar = result["data"]["viewer"]["contributionsCollection"][
        "contributionCalendar"
    ]

    start_str = start_date.isoformat()
    end_str = end_date.isoformat()
    daily_commits = []
    for week in calendar["weeks"]:
        for day in week["contributionDays"]:
            day_date = day["date"]
            if start_str <= day_date <= end_str:
                daily_commits.append(
                    {"date": day_date, "count": day["contributionCount"]}
                )

    return daily_commits


def plan_year_fetch(year, existing_commits, year_last_updated, global_last_updated, today):
    """Return (start_date, end_date) to fetch for `year`, or None to skip."""
    year_start = datetime.date(year, 1, 1)
    year_end = min(datetime.date(year, 12, 31), today)
    if year_start > today:
        return None

    year_prefix = f"{year}-"
    existing_by_date = {
        entry["date"]: entry["count"]
        for entry in existing_commits
        if isinstance(entry, dict)
        and isinstance(entry.get("date"), str)
        and entry["date"].startswith(year_prefix)
    }

    has_full_year = len(existing_by_date) >= expected_days_in_year(year)

    if year < today.year:
        if not has_full_year:
            return (year_start, datetime.date(year, 12, 31))

        anchor = parse_iso_date(year_last_updated) or parse_iso_date(global_last_updated)
        if anchor is not None:
            # Finalized only once fetched after Dec 31 of that year
            if anchor > datetime.date(year, 12, 31):
                return None
            fetch_start = max(year_start, anchor - datetime.timedelta(days=OVERLAP_DAYS))
            return (fetch_start, datetime.date(year, 12, 31))

        # Legacy data.json without lastUpdated:
        # Older years (and previous year once past early Jan) are treated as complete
        if year < today.year - 1 or today > datetime.date(year + 1, 1, 7):
            return None

        nonzero_dates = [d for d, c in existing_by_date.items() if c > 0]
        fallback_anchor = parse_iso_date(max(nonzero_dates)) if nonzero_dates else year_start
        fetch_start = max(
            year_start, (fallback_anchor or year_start) - datetime.timedelta(days=OVERLAP_DAYS)
        )
        return (fetch_start, datetime.date(year, 12, 31))

    # Current year
    if not existing_by_date:
        return (year_start, year_end)

    anchor = parse_iso_date(year_last_updated) or parse_iso_date(global_last_updated)
    if anchor is None:
        nonzero_dates = [d for d, c in existing_by_date.items() if c > 0]
        anchor = parse_iso_date(max(nonzero_dates)) if nonzero_dates else year_start

    if anchor is None or anchor.year < year:
        return (year_start, year_end)

    if anchor > today:
        anchor = today

    if anchor.isoformat() not in existing_by_date:
        return (year_start, year_end)

    fetch_start = max(year_start, anchor - datetime.timedelta(days=OVERLAP_DAYS))
    if fetch_start > year_end:
        return None
    return (fetch_start, year_end)


def merge_commits(existing_commits, new_commits, year):
    year_prefix = f"{year}-"
    merged = {}
    for entry in existing_commits:
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("date"), str)
            and entry["date"].startswith(year_prefix)
        ):
            merged[entry["date"]] = entry["count"]
    for entry in new_commits:
        if entry["date"].startswith(year_prefix):
            merged[entry["date"]] = entry["count"]
    return [{"date": date, "count": merged[date]} for date in sorted(merged)]


def get_public_repos():
    # Query to fetch public repos ordered by most recently updated
    query = """
    query($userName: String!) {
      user(login: $userName) {
        repositories(first: 100, privacy: PUBLIC, orderBy: {field: UPDATED_AT, direction: DESC}) {
          nodes {
            name
            primaryLanguage {
              name
            }
          }
        }
      }
    }
    """
    variables = {"userName": USERNAME}
    result = run_query(query, variables)

    repos_data = []
    nodes = result["data"]["user"]["repositories"]["nodes"]

    for repo in nodes:
        lang = "Unknown"
        if repo["primaryLanguage"]:
            lang = repo["primaryLanguage"]["name"]

        repos_data.append({"extension": repo["name"], "language": lang})

    return repos_data


def write_json_atomic(path, data):
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


def main():
    global HEADERS
    if not TOKEN:
        raise ValueError(
            "GITHUB_TOKEN is missing or empty! Check your .env file or GH_PAT secret."
        )

    HEADERS = {
        "Authorization": f"Bearer {TOKEN}",
        "User-Agent": f"{USERNAME}-Stats-Generator",
        "Accept": "application/vnd.github+json",
    }

    today = datetime.datetime.now(datetime.timezone.utc).date()
    today_str = today.isoformat()

    existing_data = load_existing_data(OUTPUT_FILE)
    existing_by_year = {
        str(entry["year"]): entry.get("commits", [])
        for entry in existing_data.get("gitCommits", [])
        if isinstance(entry, dict) and "year" in entry
    }
    global_last_updated = existing_data.get("lastUpdated")
    last_updated_by_year = dict(existing_data.get("lastUpdatedByYear") or {})

    # Preserve all existing years and include START_YEAR through current UTC year
    all_years = sorted(
        set(range(START_YEAR, max(today.year, 2026) + 1))
        | {int(y) for y in existing_by_year if str(y).isdigit()}
    )

    final_commits = []
    attempted_requests = 0
    succeeded_requests = 0
    failed_requests = 0
    any_data_changed = False

    print(f"Fetching incremental data for user: {USERNAME} (as of {today_str} UTC)")

    # 1. Fetch only missing or recent contribution windows
    for year in all_years:
        year_str = str(year)
        existing_commits = existing_by_year.get(year_str, [])
        fetch_window = plan_year_fetch(
            year,
            existing_commits,
            last_updated_by_year.get(year_str),
            global_last_updated,
            today,
        )

        if fetch_window is None:
            print(f"Skipping year {year_str} (already complete).")
            final_commits.append({"year": year_str, "commits": existing_commits})
            continue

        start_date, end_date = fetch_window
        day_count = (end_date - start_date).days + 1
        print(
            f"Processing year {year_str}: fetching {start_date} to {end_date} ({day_count} day(s))..."
        )
        attempted_requests += 1
        try:
            new_commits = get_contributions_range(start_date, end_date)
            merged_commits = merge_commits(existing_commits, new_commits, year)
            final_commits.append({"year": year_str, "commits": merged_commits})
            last_updated_by_year[year_str] = today_str
            succeeded_requests += 1
            any_data_changed = True
        except Exception as e:
            failed_requests += 1
            print(f"Error fetching {year_str}: {e} (preserving existing data)")
            if existing_commits:
                final_commits.append({"year": year_str, "commits": existing_commits})

    # 2. Fetch Public Repos (preserve existing list on failure)
    public_repos = existing_data.get("publicRepos", [])
    print("Fetching repositories...")
    attempted_requests += 1
    try:
        public_repos = get_public_repos()
        succeeded_requests += 1
        any_data_changed = True
    except Exception as e:
        failed_requests += 1
        print(f"Error fetching repositories: {e} (preserving existing data)")

    if attempted_requests > 0 and succeeded_requests == 0:
        print("All API requests failed; leaving existing data.json untouched.", file=sys.stderr)
        sys.exit(1)

    if any_data_changed or not os.path.exists(OUTPUT_FILE):
        final_data = {
            "lastUpdated": today_str if failed_requests == 0 else (global_last_updated or today_str),
            "lastUpdatedByYear": last_updated_by_year,
            "gitCommits": final_commits,
            "publicRepos": public_repos,
        }
        write_json_atomic(OUTPUT_FILE, final_data)
        print(
            f"Successfully wrote data to {OUTPUT_FILE} "
            f"({succeeded_requests} succeeded, {failed_requests} failed)"
        )
    else:
        print("No updates needed.")


if __name__ == "__main__":
    main()
