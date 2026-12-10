"""Public-data fetchers — no server access required.

All inputs are derived from publicly accessible sources:
sitemap, robots.txt, a shallow site spider, and the Common Crawl index.
"""

import re
import time
from urllib.parse import urljoin, urlparse

import pandas as pd
import requests

from webapp.sitemap_parse import safe_sitemap_to_df
from webapp.ssrf import safe_get

HEADERS = {"User-Agent": "Forage/1.0 (research tool; contact@example.com)"}
TIMEOUT = 15


# ---------------------------------------------------------------------------
# Sitemap
# ---------------------------------------------------------------------------

def fetch_sitemap(site_url: str) -> pd.DataFrame:
    """Discover and fetch the sitemap, returning a flat DataFrame of URLs."""
    base = site_url.rstrip("/")
    candidates = [
        f"{base}/sitemap.xml",
        f"{base}/sitemap_index.xml",
        f"{base}/news-sitemap.xml",
    ]
    # Also check robots.txt for Sitemap: directives
    try:
        r = safe_get(f"{base}/robots.txt", headers=HEADERS, timeout=TIMEOUT)
        for line in r.text.splitlines():
            if line.lower().startswith("sitemap:"):
                candidates.insert(0, line.split(":", 1)[1].strip())
    except Exception:
        pass

    for url in candidates:
        df = safe_sitemap_to_df(url)  # SSRF + XXE safe, byte/row capped
        if not df.empty:
            return df
    return pd.DataFrame()


def sitemap_section_summary(sitemap_df: pd.DataFrame) -> pd.DataFrame:
    """Count URLs per top-level section and check lastmod freshness."""
    if sitemap_df.empty or "loc" not in sitemap_df.columns:
        return pd.DataFrame()

    def section(url):
        parts = urlparse(url).path.strip("/").split("/")
        return parts[0] if parts and parts[0] else "(root)"

    df = sitemap_df.copy()
    df["section"] = df["loc"].apply(section)
    df["depth"] = df["loc"].apply(
        lambda u: len([p for p in urlparse(u).path.strip("/").split("/") if p])
    )
    has_lastmod = "lastmod" in df.columns

    agg = df.groupby("section").agg(
        url_count=("loc", "size"),
        avg_depth=("depth", "mean"),
    )
    if has_lastmod:
        df["lastmod"] = pd.to_datetime(df["lastmod"], errors="coerce", utc=True)
        fresh = df[df["lastmod"] > pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=30)]
        agg["fresh_urls_30d"] = fresh.groupby("section")["loc"].count()
        agg["fresh_urls_30d"] = agg["fresh_urls_30d"].fillna(0).astype(int)

    return agg.sort_values("url_count", ascending=False).reset_index()


# ---------------------------------------------------------------------------
# robots.txt
# ---------------------------------------------------------------------------

def fetch_robots(site_url: str) -> dict:
    """Parse robots.txt and return key signals."""
    base = site_url.rstrip("/")
    result = {
        "has_robots": False,
        "sitemaps_declared": [],
        "disallowed_patterns": [],
        "crawl_delay": None,
        "raw": "",
    }
    try:
        r = safe_get(f"{base}/robots.txt", headers=HEADERS, timeout=TIMEOUT)
        result["has_robots"] = r.status_code == 200
        result["raw"] = r.text
        for line in r.text.splitlines():
            line = line.strip()
            if line.lower().startswith("sitemap:"):
                result["sitemaps_declared"].append(line.split(":", 1)[1].strip())
            elif line.lower().startswith("disallow:"):
                val = line.split(":", 1)[1].strip()
                if val:
                    result["disallowed_patterns"].append(val)
            elif line.lower().startswith("crawl-delay:"):
                try:
                    result["crawl_delay"] = float(line.split(":", 1)[1].strip())
                except ValueError:
                    pass
    except Exception:
        pass
    return result


def robots_issues(robots: dict) -> list:
    """Flag common robots.txt problems relevant to crawl budget."""
    issues = []
    if not robots["has_robots"]:
        issues.append(("warning", "No robots.txt found — crawlers have no guidance on what to skip."))
    if not robots["sitemaps_declared"]:
        issues.append(("warning", "robots.txt does not declare a Sitemap: URL — crawlers may miss content."))
    patterns = robots["disallowed_patterns"]
    blocks_archive = any("archive" in p.lower() for p in patterns)
    blocks_search = any("search" in p.lower() or "?" in p for p in patterns)
    if not blocks_archive:
        issues.append(("info", "robots.txt does not block /archive/ — old content may be consuming crawl budget."))
    if not blocks_search:
        issues.append(("info", "robots.txt does not block search/filter parameter URLs (?sort=, ?page=, etc.)."))
    return issues


# ---------------------------------------------------------------------------
# Common Crawl index — proxy for AI crawler coverage
# ---------------------------------------------------------------------------

CC_COLLINFO = "https://index.commoncrawl.org/collinfo.json"
CC_SNAPSHOT_TTL = 6 * 3600   # Common Crawl publishes a new crawl about monthly

_cc_cache: dict = {"at": 0.0, "snapshot": None}


def latest_cc_snapshot() -> dict | None:
    """The newest Common Crawl index, as {"id", "name", "api"}.

    Read from Common Crawl's own list of crawls rather than written into the
    code: a fixed snapshot silently ages, and every report built on it
    describes the web as it was on that crawl's date. Returns None when the
    list cannot be read, so the caller reports "not checked" instead of
    falling back to an old crawl without saying so. Cached for a few hours.
    """
    now = time.time()
    if _cc_cache["snapshot"] and now - _cc_cache["at"] < CC_SNAPSHOT_TTL:
        return _cc_cache["snapshot"]
    try:
        r = requests.get(CC_COLLINFO, headers=HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        crawls = r.json()
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(crawls, list):
        return None
    ids = [c for c in crawls if isinstance(c, dict) and str(c.get("id", "")).startswith("CC-MAIN-")]
    if not ids:
        return None
    newest = max(ids, key=lambda c: str(c["id"]))  # CC-MAIN-YYYY-WW sorts by date
    snapshot = {
        "id": str(newest["id"]),
        "name": str(newest.get("name") or newest["id"]),
        "api": str(newest.get("cdx-api") or f"https://index.commoncrawl.org/{newest['id']}-index"),
    }
    _cc_cache.update(at=now, snapshot=snapshot)
    return snapshot


def common_crawl_coverage(site_url: str, sections: list, max_per_section: int = 100,
                          snapshot: dict | None = None) -> pd.DataFrame:
    """Check a Common Crawl index for coverage of each section.

    Returns a DataFrame with section, cc_url_count. Common Crawl is a
    reasonable proxy for which content AI crawlers (many of which are built
    on CC data) have ingested.

    cc_url_count is None where the answer is unknown -- no snapshot, a
    network error, or an error from Common Crawl -- never 0, because 0 means
    "Common Crawl has none of this section", a finding a newsroom would act on.
    Common Crawl answers 404 when it holds no captures; that is a real 0.
    """
    host = urlparse(site_url).netloc
    rows = []
    for section in sections:
        count = None
        if snapshot:
            query = f"{host}/{section}/*" if section != "(root)" else host
            try:
                r = requests.get(
                    snapshot["api"],
                    params={"url": query, "output": "json", "limit": max_per_section},
                    headers=HEADERS,
                    timeout=TIMEOUT,
                )
                if r.status_code == 404:
                    count = 0
                elif r.status_code == 200:
                    count = len([l for l in r.text.strip().splitlines() if l])
            except requests.RequestException:
                count = None
            time.sleep(0.3)  # be polite to CC API
        rows.append({"section": section, "cc_url_count": count})
    return pd.DataFrame(rows, columns=["section", "cc_url_count"])


# ---------------------------------------------------------------------------
# Shallow site spider — internal link depth from homepage
# ---------------------------------------------------------------------------

def _extract_links(html: str, base_url: str) -> list:
    hrefs = re.findall(r'href=["\']([^"\']+)["\']', html)
    host = urlparse(base_url).netloc
    links = []
    for h in hrefs:
        full = urljoin(base_url, h)
        if urlparse(full).netloc == host and not full.endswith((".css", ".js", ".png", ".jpg", ".svg")):
            links.append(full.split("#")[0].split("?")[0])
    return list(set(links))


def spider_depth(site_url: str, max_pages: int = 80) -> pd.DataFrame:
    """BFS spider from homepage, recording click depth per URL.
    Stays within the same hostname. Stops at max_pages to stay polite.
    Returns DataFrame with url, depth, section columns.
    """
    base = site_url.rstrip("/")
    # Keyed without a trailing slash, so "/" and "" (or "/a/" and "/a") are one page.
    visited = {base: 0}
    queue = [(base, 0)]
    rows = []
    fetched = 0

    # The limit counts pages FETCHED. It used to count URLs queued, so a
    # homepage linking to more than max_pages URLs filled the quota and the
    # crawl stopped at the homepage (observed 2026-11-18: 91 links, 1 page).
    while queue and fetched < max_pages:
        url, depth = queue.pop(0)
        fetched += 1
        try:
            r = safe_get(url, headers=HEADERS, timeout=TIMEOUT)
            if "text/html" not in r.headers.get("content-type", ""):
                continue
            links = _extract_links(r.text, base)
            for link in links:
                key = link.rstrip("/")
                if key not in visited:
                    visited[key] = depth + 1
                    queue.append((link, depth + 1))
            parts = urlparse(url).path.strip("/").split("/")
            section = parts[0] if parts and parts[0] else "(root)"
            rows.append({"url": url, "depth": depth, "section": section})
        except Exception:
            pass
        time.sleep(0.1)

    return pd.DataFrame(rows)


def depth_by_section(spider_df: pd.DataFrame) -> pd.DataFrame:
    if spider_df.empty:
        return pd.DataFrame()
    return (
        spider_df.groupby("section")
        .agg(pages_found=("url", "size"), avg_depth=("depth", "mean"))
        .sort_values("pages_found", ascending=False)
        .reset_index()
    )
