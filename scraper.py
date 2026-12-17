"""Career Pipeline job scraper.

Runs on GitHub Actions every morning. For each company in targets.json it
collects job postings, keeps the ones that look like internship, co-op or
student roles, and writes them to data/jobs.csv plus a run log.

Three ways to read a site:
  workday     - Workday careers sites (NVIDIA, TD): reads their job-search JSON
  greenhouse  - Greenhouse job boards (Stripe): reads the public board JSON
  browser     - anything else: opens the page in a headless Chrome, scrolls,
                clicks "Next"/"Load more", and collects job links
"""

import csv
import datetime
import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urljoin

from playwright.sync_api import sync_playwright

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
STUDENT = re.compile(
    r"\bintern(s|ship|ships)?\b|\bco-?op\b|\bstudent|\bsummer\s+20\d\d|\bsummer\s+(analyst|associate)|\bstagiaire\b",
    re.I,
)
JOB_LINK = re.compile(
    r"/jobs?/|/job-|/careers?/job|/position|/opening|jobid=|job_id=|/requisition",
    re.I,
)
NEXT_BUTTON = re.compile(r"^\s*(next|load more|show more|more jobs|view more)\b", re.I)
SEARCH_TERMS = ["intern"]


def fetch_json(url, body=None, tries=4):
    headers = {"User-Agent": UA, "Accept": "application/json"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == tries - 1:
                raise
            time.sleep(15 * (attempt + 1))  # rate limited: wait, then retry


def read_workday(t):
    base = f"https://{t['tenant']}.{t['wd']}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{t['tenant']}/{t['site']}/jobs"
    jobs, seen = [], set()
    for term in SEARCH_TERMS:
        offset = 0
        while offset < 300:
            data = fetch_json(
                api,
                {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": term},
            )
            posts = data.get("jobPostings", [])
            for p in posts:
                link = f"{base}/en-US/{t['site']}{p.get('externalPath', '')}"
                if link in seen:
                    continue
                seen.add(link)
                jobs.append(
                    {
                        "title": p.get("title", ""),
                        "location": p.get("locationsText", ""),
                        "posted": p.get("postedOn", ""),
                        "link": link,
                    }
                )
            if len(posts) < 20:
                break
            offset += 20
            time.sleep(2)
    return jobs


def read_greenhouse(t):
    data = fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{t['board']}/jobs")
    return [
        {
            "title": j.get("title", ""),
            "location": (j.get("location") or {}).get("name", ""),
            "posted": j.get("updated_at", ""),
            "link": j.get("absolute_url", ""),
        }
        for j in data.get("jobs", [])
    ]


def read_browser(page, url, max_pages=6):
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    page.wait_for_timeout(4000)  # give script-heavy pages time to draw their job list
    found = {}
    for _ in range(max_pages):
        for _ in range(4):
            page.mouse.wheel(0, 4000)
            page.wait_for_timeout(700)
        for a in page.query_selector_all("a[href]"):
            try:
                href = a.get_attribute("href") or ""
                text = " ".join((a.inner_text() or "").split())
            except Exception:
                continue
            if not JOB_LINK.search(href) or not 5 <= len(text) <= 200:
                continue
            link = urljoin(page.url, href)
            found.setdefault(link, {"title": text, "location": "", "posted": "", "link": link})
        button = page.get_by_role("button", name=NEXT_BUTTON).or_(
            page.get_by_role("link", name=NEXT_BUTTON)
        ).first
        try:
            if button.count() == 0 or not button.is_visible():
                break
            button.click(timeout=5000)
            page.wait_for_timeout(2500)
        except Exception:
            break
    return list(found.values())


def main():
    targets = json.loads(Path("targets.json").read_text())
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    rows, log = [], []

    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 900}).new_page()

        for t in targets:
            method, jobs, error = t["type"], [], ""
            try:
                if t["type"] == "workday":
                    jobs = read_workday(t)
                elif t["type"] == "greenhouse":
                    jobs = read_greenhouse(t)
                else:
                    jobs = read_browser(page, t["url"])
            except Exception as e:
                error = f"{type(e).__name__}: {e}"[:300]

            if not jobs and t.get("fallback_url"):
                method += " + browser fallback"
                try:
                    jobs = read_browser(page, t["fallback_url"])
                except Exception as e:
                    error += f" | fallback {type(e).__name__}: {e}"[:300]

            kept = [j for j in jobs if STUDENT.search(j["title"])]
            for j in kept:
                rows.append({"company": t["company"], **j, "source": method, "fetched_at": now})
            entry = {
                "company": t["company"],
                "method": method,
                "postings_found": len(jobs),
                "student_roles_kept": len(kept),
                "status": "ok" if jobs else "failed",
                "error": error,
                "sample_titles": [j["title"][:80] for j in jobs[:5]] if not kept else [],
            }
            log.append(entry)
            print(entry, flush=True)

        browser.close()

    unique = {r["link"]: r for r in rows}
    out = Path("data")
    out.mkdir(exist_ok=True)
    fields = ["company", "title", "location", "posted", "link", "source", "fetched_at"]
    with open(out / "jobs.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(unique.values())
    (out / "run_log.json").write_text(json.dumps({"run_at": now, "results": log}, indent=2))
    print(f"Saved {len(unique)} student roles from {len(targets)} companies.")


if __name__ == "__main__":
    main()
