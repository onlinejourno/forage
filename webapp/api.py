"""Forage — JSON API over the public-data analysis.

Runs the `fetchers` logic (sitemap, robots.txt, shallow spider, Common
Crawl) and returns ready-to-render JSON for the OnlineJourno Tools front-end.

The analysis is slow (spider + Common Crawl with polite delays), so it runs as a
background job: POST /api/analyse returns a job_id; the client polls
GET /api/analyse/{job_id} until status == "done". Job progress is held in
memory (single machine). Each finished result is also saved by webapp/store.py
to a SQLite file (FORAGE_DB_PATH, on the Fly volume), which is what the signed
Stringer endpoints read. No accounts and no personal data: only the site
analysed and its public-data result.
"""

import json
import logging
import math
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from webapp import fetchers, store
from webapp.ssrf import UnsafeURLError, host_headers, operator_door, validate_public_url
from webapp.stringer_auth import target_uri_for, verify_stringer_signature

log = logging.getLogger("forage")

app = FastAPI(title="Forage API", version="1.0.0")

# Public read-only tool; allow any origin (the front-end proxies it server-side,
# but direct calls are harmless).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


# Per-IP rate limiting — the analysis endpoint is expensive (spider + Common Crawl).
# Behind Fly's proxy the real client IP is in Fly-Client-IP / X-Forwarded-For.
def _client_ip(request: Request) -> str:
    fwd = request.headers.get("fly-client-ip") or request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() or get_remote_address(request)


limiter = Limiter(key_func=_client_ip)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

DEFAULT_PRIORITY = [
    "news", "opinion", "features", "business",
    "sport", "entertainment", "sci-tech", "archive",
]

# job_id -> {"status": "running"|"done"|"error", "step": str, "result": dict|None, "error": str|None}
# Progress only. Finished results are also written to webapp/store.py, because
# this dict is one process's memory: it is empty after a restart, and on a
# deployment with more than one machine each machine has its own.
JOBS: dict[str, dict] = {}
_jobs_lock = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=2)
JOB_TTL = 3600          # seconds — evict finished/stale jobs after an hour
MAX_COMPETITORS = 5     # cap fan-out: each competitor triggers a full crawl


def _prune_jobs() -> None:
    """Drop jobs older than JOB_TTL. Caller must hold _jobs_lock."""
    cutoff = time.time() - JOB_TTL
    for jid in [j for j, v in JOBS.items() if v.get("created_at", 0) < cutoff]:
        del JOBS[jid]


class AnalyseRequest(BaseModel):
    url: str
    competitors: list[str] = []
    priority: list[str] = DEFAULT_PRIORITY


# ---------------------------------------------------------------------------
# Serialisation helpers
# ---------------------------------------------------------------------------

def _clean(v):
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, np.floating):
        return None if np.isnan(v) else round(float(v), 2)
    if isinstance(v, float):
        return None if pd.isna(v) else round(v, 2)
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (ValueError, TypeError):
        pass
    return v


def _records(df: pd.DataFrame) -> list[dict]:
    if df is None or df.empty:
        return []
    d = df.copy()
    for c in d.columns:
        if pd.api.types.is_datetime64_any_dtype(d[c]):
            d[c] = d[c].astype(str)
    return [{k: _clean(v) for k, v in row.items()} for row in d.to_dict(orient="records")]


# ---------------------------------------------------------------------------
# Analysis (ports webapp/app.py's _run_site + the per-tab computations)
# ---------------------------------------------------------------------------

def _run_site(url: str, set_step) -> dict:
    res: dict = {}
    set_step("Fetching sitemap…")
    sm_df = fetchers.fetch_sitemap(url)
    res["sitemap_summary"] = fetchers.sitemap_section_summary(sm_df)

    set_step("Checking robots.txt…")
    res["robots"] = fetchers.fetch_robots(url)
    res["robots_issues"] = fetchers.robots_issues(res["robots"])

    set_step("Spidering the site (up to 60 pages)…")
    spider_df = fetchers.spider_depth(url, max_pages=60)
    res["depth_summary"] = fetchers.depth_by_section(spider_df)

    sm = res["sitemap_summary"]
    if not sm.empty:
        sections = sm["section"].tolist()[:10]
        set_step("Checking Common Crawl coverage…")
        res["cc_snapshot"] = fetchers.latest_cc_snapshot()
        res["cc"] = fetchers.common_crawl_coverage(url, sections, snapshot=res["cc_snapshot"])
    else:
        res["cc_snapshot"] = None
        res["cc"] = pd.DataFrame()
    return res


def _mismatch(sm: pd.DataFrame, dd: pd.DataFrame, ranks: dict, n_priority: int) -> list[dict]:
    if sm.empty or dd.empty:
        return []
    merged = sm[["section", "url_count", "avg_depth"]].merge(
        dd[["section", "avg_depth"]].rename(columns={"avg_depth": "spider_depth"}),
        on="section", how="outer",
    )
    merged["editorial_rank"] = merged["section"].map(ranks).fillna(99).astype(int)

    def problem(r):
        rank = r["editorial_rank"]
        sd = r.get("spider_depth") or 0
        if rank <= 3 and sd > 2:
            return "High priority, deep URL"
        if rank >= n_priority - 1 and sd <= 1:
            return "Low priority but shallow"
        return "OK"

    merged["problem"] = merged.apply(problem, axis=1)
    merged = merged.sort_values("editorial_rank")
    return _records(merged[["section", "editorial_rank", "url_count", "avg_depth", "spider_depth", "problem"]])


def _competitor_rows(all_sites: dict) -> list[dict]:
    rows = []
    for url, res in all_sites.items():
        sm = res["sitemap_summary"]
        rob = res["robots"]
        rows.append({
            "site": url,
            "total_sitemap_urls": int(sm["url_count"].sum()) if not sm.empty else 0,
            "sections_in_sitemap": int(len(sm)) if not sm.empty else 0,
            "avg_url_depth": round(float(sm["avg_depth"].mean()), 1) if not sm.empty else None,
            "sitemaps_in_robots": len(rob["sitemaps_declared"]),
            "archive_blocked": any("archive" in p.lower() for p in rob["disallowed_patterns"]),
            "search_params_blocked": any("?" in p or "search" in p.lower() for p in rob["disallowed_patterns"]),
        })
    return rows


def _briefing(url: str, main: dict, ranks: dict) -> str:
    sm = main["sitemap_summary"]
    issues = main["robots_issues"]
    dd = main["depth_summary"]
    cc = main["cc"]

    lines = [
        f"# Bot Crawl Briefing — {url}",
        "",
        "## Why this matters",
        "Search engines and AI assistants don't see your site the way readers do. "
        "They follow links, read sitemaps, and decide which sections deserve attention "
        "based on your site's structure — not editorial judgment. This briefing shows "
        "where those decisions are working against you.",
        "",
        "## Sitemap health",
    ]
    if sm.empty:
        lines.append("⚠️ No sitemap found. Critical — crawlers cannot reliably discover content.")
    else:
        total = int(sm["url_count"].sum())
        lines.append(f"Total URLs in sitemap: **{total:,}** across {len(sm)} sections.")
        if "archive" in sm["section"].values:
            archive_pct = sm[sm["section"] == "archive"]["url_count"].values[0] / total * 100
            if archive_pct > 15:
                lines.append(
                    f"\n⚠️ **{archive_pct:.0f}% of sitemap URLs are archive content.** "
                    "Crawlers spending time on archive pages cannot crawl fresh editorial content instead."
                )

    lines += ["", "## URL depth by section"]
    if not dd.empty:
        for _, row in dd.sort_values("avg_depth", ascending=False).iterrows():
            rank = ranks.get(row["section"], 99)
            if rank <= 5 and row["avg_depth"] > 2:
                lines.append(
                    f"- **{str(row['section']).title()}** (priority #{rank}): avg {row['avg_depth']:.1f} "
                    "clicks from homepage — crawlers deprioritise content beyond 2 clicks."
                )

    lines += ["", "## robots.txt"]
    for level, msg in issues:
        lines.append(f"{'⚠️' if level == 'warning' else 'ℹ️'} {msg}")
    if not issues:
        lines.append("✅ No major robots.txt issues.")

    snap = main.get("cc_snapshot")
    if not cc.empty and not snap:
        lines += ["", "## AI crawler coverage (Common Crawl)",
                  "Common Crawl's list of crawls could not be read, so AI crawler coverage "
                  "was not checked this time."]
    elif not cc.empty:
        lines += ["", f"## AI crawler coverage (Common Crawl, {snap['name']})"]
        counts = pd.to_numeric(cc["cc_url_count"], errors="coerce")
        for section, n in zip(cc["section"], counts):
            if pd.isna(n) or n >= 5:
                continue
            if ranks.get(section, 99) <= 4:
                lines.append(
                    f"- **{str(section).title()}** has only {int(n)} URLs in "
                    "Common Crawl (used by AI training datasets). This content may be absent from AI answers."
                )
        unknown = [str(sec) for sec, n in zip(cc["section"], counts) if pd.isna(n)]
        if unknown:
            lines.append("- Common Crawl could not be checked for: " + ", ".join(unknown) + ".")

    lines += [
        "",
        "## What to ask the team",
        "1. **Dev team:** Flatten URL depth for high-priority sections to max 2 path segments.",
        "2. **Dev/SEO team:** Add `/archive/` Disallow to robots.txt to redirect crawl budget to fresh content.",
        "3. **SEO team:** Create section-specific sitemaps with accurate `lastmod` dates.",
        "4. **Editor:** Add 'Latest from Opinion/Features' widgets to the homepage so crawlers discover these sections.",
        "",
        "*Generated by OnlineJourno Forage — data from public sources (sitemap, robots.txt, Common Crawl).*",
    ]
    return "\n".join(lines)


def _build_result(req: AnalyseRequest, set_step) -> dict:
    priority = [s.strip().lower() for s in req.priority if s.strip()] or DEFAULT_PRIORITY
    ranks = {s: i + 1 for i, s in enumerate(priority)}

    main = _run_site(req.url, set_step)

    comp_results = {}
    for i, cu in enumerate(req.competitors):
        set_step(f"Analysing competitor {i + 1}/{len(req.competitors)}…")
        comp_results[cu] = _run_site(cu, lambda s: None)

    all_sites = {req.url: main, **comp_results}

    return {
        "site": req.url,
        "priority": priority,
        "sitemap_summary": _records(main["sitemap_summary"]),
        "depth_summary": _records(main["depth_summary"]),
        "mismatch": _mismatch(main["sitemap_summary"], main["depth_summary"], ranks, len(priority)),
        "robots": main["robots"],
        "robots_issues": [{"level": lv, "message": m} for lv, m in main["robots_issues"]],
        "cc": _records(main["cc"]),
        # Which Common Crawl the coverage figures come from, so the report
        # can say how old they are. None: the list of crawls could not be read.
        "cc_snapshot": main.get("cc_snapshot"),
        "competitors": _competitor_rows(all_sites) if req.competitors else [],
        "briefing": _briefing(req.url, main, ranks),
    }


def _run_job(job_id: str, req: AnalyseRequest):
    def set_step(step: str):
        with _jobs_lock:
            if job_id in JOBS:
                JOBS[job_id]["step"] = step

    try:
        result = _build_result(req, set_step)
        with _jobs_lock:
            if job_id in JOBS:
                JOBS[job_id].update({"status": "done", "step": "Done", "result": result, "error": None})
        # After the job is marked done, so a store fault cannot cost the person
        # who ran the analysis their result. It costs the hub its "latest",
        # which /api/health reports and the log records.
        try:
            store.save_result(req.url, result)
        except (store.StoreUnavailable, OSError) as exc:
            log.error("result for %s not persisted: %s", req.url, exc)
    except Exception as exc:  # noqa: BLE001 — surface any analysis failure to the client
        with _jobs_lock:
            if job_id in JOBS:
                JOBS[job_id].update({"status": "error", "step": None, "result": None, "error": str(exc)})


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

SCREEN = Path(__file__).parent / "static" / "index.html"


@app.get("/", include_in_schema=False)
def screen():
    # The one-page screen, so a self-hosted Forage opens on something a person
    # can use. It calls this API by relative address, so any host or port works.
    return FileResponse(SCREEN, media_type="text/html")


@app.get("/api/health")
def health():
    # "ok" is the process; "db" is whether a finished analysis has anywhere to
    # go. A volume that failed to mount is a green process with a missing
    # store, and the first symptom would otherwise be an empty hub screen.
    return {"ok": True, "db": store.check()}


@app.post("/api/analyse")
@limiter.limit("10/minute")
def analyse(request: Request, req: AnalyseRequest):
    if not req.url.strip():
        raise HTTPException(status_code=400, detail="url is required")
    url = req.url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        validate_public_url(url)
    except UnsafeURLError as exc:
        raise HTTPException(status_code=400, detail=f"refused: {exc}")
    req.url = url

    # Cap fan-out and drop any competitor that isn't a safe public URL.
    safe_competitors = []
    for comp in req.competitors[:MAX_COMPETITORS]:
        comp = comp.strip()
        if not comp:
            continue
        if not comp.startswith(("http://", "https://")):
            comp = "https://" + comp
        try:
            validate_public_url(comp)
        except UnsafeURLError:
            continue
        safe_competitors.append(comp)
    req.competitors = safe_competitors

    job_id = uuid.uuid4().hex
    with _jobs_lock:
        _prune_jobs()
        JOBS[job_id] = {"status": "running", "step": "Starting…", "result": None, "error": None, "created_at": time.time()}
    _pool.submit(_run_job, job_id, req)
    return {"job_id": job_id, "status": "running"}


@app.get("/api/analyse/{job_id}")
def job_status(job_id: str):
    with _jobs_lock:
        job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    return job


# ---------------------------------------------------------------------------
# Stringer capability — signed, read-only
# ---------------------------------------------------------------------------

STRINGER_KEY_ENV = "FORAGE_STRINGER_KEY"
# When set (empty included), a v2 signature must name exactly this keyid.
STRINGER_KEY_ID_ENV = "FORAGE_STRINGER_KEY_ID"
# Set by the hub from its own configuration for the tenant it verified. Forage
# never learns which newsroom asked; it is told which site to report on.
SITE_HEADER = "x-forage-site"


def _mismatch_summary(row: dict) -> dict:
    """The hub's view of a stored run: mismatch and robots findings, nothing heavy.

    Recomputed under DEFAULT_PRIORITY rather than read back from the run.
    Anyone can run Forage on any site with any priority list, and that run
    becomes "latest" -- the hub's view must not inherit a stranger's ranking.
    The raw section summaries are facts about the site; the ranking is not.
    """
    result = row["result"]
    ranks = {s: i + 1 for i, s in enumerate(DEFAULT_PRIORITY)}
    sm = pd.DataFrame(result.get("sitemap_summary") or [])
    dd = pd.DataFrame(result.get("depth_summary") or [])
    return {
        "state": "ok",
        "site": row["site"],
        "analysed_at": row["analysed_at"],
        "priority": DEFAULT_PRIORITY,
        "mismatch": _mismatch(sm, dd, ranks, len(DEFAULT_PRIORITY)),
        "robots_issues": result.get("robots_issues") or [],
    }


@app.get("/stringer/forage/mismatch")
@limiter.limit("60/minute")
def stringer_mismatch(request: Request):
    """Latest stored analysis of the site the hub names, as a summary.

    Read-only by design. An analysis spiders sixty pages and queries Common
    Crawl with polite delays, and the hub polls capabilities on a sixty-second
    hint -- an endpoint that ran one would turn a status card into a cost sink
    and a way for anyone holding a signature to crawl on this install's behalf.
    Running Forage stays an explicit action a person takes.

    Rate-limited although every rejected call is cheap: it is reachable
    unauthenticated, and each one still costs an HMAC.
    """
    target = target_uri_for(
        request.headers,
        request.url.scheme,
        request.url.netloc,
        request.url.path + (f"?{request.url.query}" if request.url.query else ""),
    )
    if not verify_stringer_signature(
        "GET",
        target,
        b"",
        request.headers,
        os.environ.get(STRINGER_KEY_ENV, ""),
        keyid=os.environ.get(STRINGER_KEY_ID_ENV),
    ):
        raise HTTPException(status_code=401, detail="unauthorized")

    site = (request.headers.get(SITE_HEADER) or "").strip()
    if not site:
        raise HTTPException(status_code=400, detail=f"{SITE_HEADER} header is required")

    try:
        row = store.latest_result(site)
    except (store.StoreUnavailable, OSError) as exc:
        # Not exc: this endpoint is reachable from outside and the message
        # carries the database path.
        log.error("stringer mismatch: store unavailable: %s", exc)
        raise HTTPException(status_code=500, detail="internal")

    if row is None:
        # 200, not 404: the hub renders any non-2xx as a fault. Nothing stored
        # is not a fault, it is an instruction -- go run Forage on this site.
        return {"state": "no_analysis", "site": site, "mismatch": []}
    return _mismatch_summary(row)


# ---------------------------------------------------------------------------
# Operator run from the hub — signed, starts work
# ---------------------------------------------------------------------------
#
# Lets the hub start what `python -m webapp.operator_run` does, so an
# admin presses a button instead of opening a shell. The run sends the site's
# FETCH_HOST_HEADERS, so every guard is about who may open that door:
#
#   - The hub's signature with a signed `created` (stringer-v2), so a captured
#     request cannot be replayed. The old member alone is refused here.
#   - The host must be one FETCH_HOST_HEADERS names. The request picks the URL
#     but never widens the table, even with the hub's key in hand.
#   - One run at a time, and none within the cooldown of the last start.
#
# Nothing the run reads comes back here: it is stored like any operator run and
# the hub reads it through the signed `mismatch` endpoint. Runs live in memory:
# a restart ends any run in flight, and the cooldown restarts with it.

OPERATOR_COOLDOWN_ENV = "OPERATOR_RUN_COOLDOWN_MINUTES"
_DEFAULT_COOLDOWN_MINUTES = 10
_SECONDS_PER_MINUTE = 60

_operator_runs: dict[str, dict] = {}
_operator_state: dict = {"last_start": None, "in_flight": False}
_operator_lock = threading.Lock()
_operator_clock = time.time


def _operator_cooldown_seconds() -> float:
    raw = os.environ.get(OPERATOR_COOLDOWN_ENV, "").strip()
    minutes = float(raw) if raw else _DEFAULT_COOLDOWN_MINUTES
    if minutes < 0:
        raise ValueError(f"{OPERATOR_COOLDOWN_ENV} must be a number of minutes")
    return minutes * _SECONDS_PER_MINUTE


def _operator_run_site(url: str) -> str:
    """What `python -m webapp.operator_run <url>` does; its last line, or raise."""
    from webapp import operator_run  # imports this module

    lines: list[str] = []
    code = operator_run.main([url], say=lines.append)
    last = lines[-1] if lines else f"exit {code}"
    if code != 0:
        raise RuntimeError(last)
    return last


def _signed_v2(request: Request, method: str, body: bytes) -> bool:
    if not re.search(r"(?:^|,\s*)stringer-v2=", request.headers.get("signature-input", "")):
        return False
    target = target_uri_for(
        request.headers,
        request.url.scheme,
        request.url.netloc,
        request.url.path + (f"?{request.url.query}" if request.url.query else ""),
    )
    return verify_stringer_signature(
        method,
        target,
        body,
        request.headers,
        os.environ.get(STRINGER_KEY_ENV, ""),
        keyid=os.environ.get(STRINGER_KEY_ID_ENV),
    )


def _operator_finish(entry: dict, url: str) -> None:
    try:
        entry["message"] = _operator_run_site(url)
        entry["state"] = "stored"
    except Exception as exc:  # noqa: BLE001 - every failure is reported on the status
        entry["message"] = str(exc)
        entry["state"] = "failed"
        log.error("operator run failed: %s", exc)
    finally:
        entry["finished_at"] = _operator_clock()
        with _operator_lock:
            _operator_state["in_flight"] = False


@app.post("/stringer/forage/operator-run", status_code=202)
@limiter.limit("10/minute")
async def stringer_operator_run(request: Request):
    body = await request.body()
    if not _signed_v2(request, "POST", body):
        raise HTTPException(status_code=401, detail="unauthorized")
    try:
        url = str(json.loads(body or b"{}").get("url") or "").strip()
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="expected {\"url\": \"...\"}")
    with operator_door():
        if not host_headers(url):
            raise HTTPException(status_code=400, detail="Forage has no key for that site.")

    with _operator_lock:
        if _operator_state["in_flight"]:
            raise HTTPException(status_code=409, detail="A run is already going. Wait for it to finish.")
        last = _operator_state["last_start"]
        wait = 0 if last is None else last + _operator_cooldown_seconds() - _operator_clock()
        if wait > 0:
            raise HTTPException(
                status_code=429,
                detail=f"Checked recently. Try again in {math.ceil(wait / _SECONDS_PER_MINUTE)} minutes.",
                headers={"Retry-After": str(math.ceil(wait))},
            )
        run_id = str(uuid.uuid4())
        entry = {"state": "running", "started_at": _operator_clock(), "finished_at": None, "message": None}
        _operator_runs[run_id] = entry
        _operator_state.update(last_start=_operator_clock(), in_flight=True)
    # A plain thread: operator_run opens the door inside it, and a public job's
    # pool thread never inherits it.
    threading.Thread(target=_operator_finish, args=(entry, url), daemon=True).start()
    return {"id": run_id}


@app.get("/stringer/forage/operator-run/{run_id}")
@limiter.limit("60/minute")
def stringer_operator_run_status(run_id: str, request: Request):
    if not _signed_v2(request, "GET", b""):
        raise HTTPException(status_code=401, detail="unauthorized")
    entry = _operator_runs.get(run_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="No such run.")
    return entry
