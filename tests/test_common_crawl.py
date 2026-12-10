"""Common Crawl: newest crawl, said by name, and unknown never reported as zero."""
import pandas as pd
import pytest
import requests

from webapp import api, fetchers


class _Resp:
    def __init__(self, status=200, text="", data=None):
        self.status_code, self.text, self._data = status, text, data

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


CRAWLS = [
    {"id": "CC-MAIN-2025-13", "name": "March 2025 Index", "cdx-api": "https://index.commoncrawl.org/CC-MAIN-2025-13-index"},
    {"id": "CC-MAIN-2026-47", "name": "November 2026 Index", "cdx-api": "https://index.commoncrawl.org/CC-MAIN-2026-47-index"},
    {"id": "CC-MAIN-2026-40", "name": "October 2026 Index", "cdx-api": "https://index.commoncrawl.org/CC-MAIN-2026-40-index"},
]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    fetchers._cc_cache.update(at=0.0, snapshot=None)
    monkeypatch.setattr(fetchers.time, "sleep", lambda s: None)


def test_the_newest_crawl_is_used_not_one_written_into_the_code(monkeypatch):
    monkeypatch.setattr(fetchers.requests, "get", lambda url, **kw: _Resp(data=CRAWLS))
    snap = fetchers.latest_cc_snapshot()
    assert snap["id"] == "CC-MAIN-2026-47"
    assert snap["name"] == "November 2026 Index"
    assert snap["api"].endswith("CC-MAIN-2026-47-index")


def test_an_unreadable_crawl_list_gives_no_snapshot_rather_than_an_old_one(monkeypatch):
    def boom(url, **kw):
        raise requests.ConnectionError("down")
    monkeypatch.setattr(fetchers.requests, "get", boom)
    assert fetchers.latest_cc_snapshot() is None


def test_the_crawl_list_is_cached(monkeypatch):
    calls = []
    def get(url, **kw):
        calls.append(url)
        return _Resp(data=CRAWLS)
    monkeypatch.setattr(fetchers.requests, "get", get)
    fetchers.latest_cc_snapshot()
    fetchers.latest_cc_snapshot()
    assert len(calls) == 1


SNAP = {"id": "CC-MAIN-2026-47", "name": "November 2026 Index", "api": "https://cc.test/idx"}


def test_counts_come_from_the_chosen_crawl_and_404_is_a_real_zero(monkeypatch):
    seen = []
    def get(url, params=None, **kw):
        seen.append(url)
        if params["url"].endswith("/news/*"):
            return _Resp(text='{"a":1}\n{"b":2}\n{"c":3}\n')
        return _Resp(status=404, text='{"message": "No Captures found"}')
    monkeypatch.setattr(fetchers.requests, "get", get)
    df = fetchers.common_crawl_coverage("https://site.test", ["news", "opinion"], snapshot=SNAP)
    assert set(seen) == {"https://cc.test/idx"}
    assert dict(zip(df["section"], df["cc_url_count"])) == {"news": 3, "opinion": 0}


def test_errors_are_unknown_not_zero(monkeypatch):
    def get(url, params=None, **kw):
        if params["url"].endswith("/news/*"):
            return _Resp(status=503, text="busy")
        raise requests.Timeout("slow")
    monkeypatch.setattr(fetchers.requests, "get", get)
    df = fetchers.common_crawl_coverage("https://site.test", ["news", "opinion"], snapshot=SNAP)
    assert df["cc_url_count"].isna().all()


def test_without_a_snapshot_nothing_is_fetched_and_all_are_unknown(monkeypatch):
    def get(url, **kw):
        raise AssertionError("must not fetch")
    monkeypatch.setattr(fetchers.requests, "get", get)
    df = fetchers.common_crawl_coverage("https://site.test", ["news"], snapshot=None)
    assert df["cc_url_count"].isna().all()


def _main(cc, snap):
    sm = pd.DataFrame([{"section": "news", "url_count": 10, "avg_depth": 2.0, "fresh_urls_30d": 1}])
    return {"sitemap_summary": sm, "robots_issues": [], "cc": cc, "cc_snapshot": snap,
            "depth_summary": pd.DataFrame(), "robots": {}}


def test_the_briefing_names_the_crawl_it_used_and_the_sections_it_could_not_check():
    cc = pd.DataFrame([{"section": "news", "cc_url_count": 2}, {"section": "opinion", "cc_url_count": None}])
    text = api._briefing("https://site.test", _main(cc, SNAP), {"news": 1, "opinion": 2})
    assert "November 2026 Index" in text
    assert "**News** has only 2 URLs" in text
    assert "could not be checked for: opinion" in text
    assert "only 0 URLs" not in text


def test_the_briefing_says_coverage_was_not_checked_when_there_is_no_crawl_list():
    cc = pd.DataFrame([{"section": "news", "cc_url_count": None}])
    text = api._briefing("https://site.test", _main(cc, None), {"news": 1})
    assert "was not checked this time" in text
    assert "has only" not in text
