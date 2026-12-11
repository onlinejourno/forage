"""GET /: a self-hosted Forage opens on a page a person can use, not a 404."""

from fastapi.testclient import TestClient

from webapp import api


def test_home_serves_the_screen():
    res = TestClient(api.app).get("/")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/html")
    assert 'id="form"' in res.text
    # The page calls the API by relative address, so it works on any host and port.
    assert 'fetch("api/analyse"' in res.text


def test_screen_never_writes_site_data_as_html():
    # Report values come from the site being checked; the page must set them as text.
    page = TestClient(api.app).get("/").text
    assert "innerHTML" not in page
    assert "insertAdjacentHTML" not in page
