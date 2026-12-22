"""Web login: nothing is reachable without the password, whatever the caller sends."""

import time

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Mount
from starlette.websockets import WebSocketDisconnect

import web.auth as auth
import web.database as db
from web.server import app

PASSWORD = "correct horse battery"
TUNNEL = {"host": "x.ngrok-free.dev", "x-forwarded-for": "203.0.113.9", "x-forwarded-proto": "https"}


@pytest.fixture(autouse=True)
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setenv("APP_PASSWORD", PASSWORD)
    monkeypatch.setenv("TRADINGVIEW_WEBHOOK_SECRET", "")
    auth._failures.clear()
    db.init_db()


def browser(ip="127.0.0.1", base="http://localhost", **kw):
    return TestClient(app, base_url=base, client=(ip, 50000), follow_redirects=False, **kw)


def open_socket(c, **kw):
    # A bare path would go to ws://testserver, which has no cookie for this client
    return c.websocket_connect(str(c.base_url).replace("http", "ws", 1) + "/ws/s1", **kw)


def logged_in(**kw):
    c = browser(**kw)
    assert c.post("/api/login", json={"password": PASSWORD}).status_code == 204
    return c


# ── With a password ───────────────────────────────────────────────────────────

@pytest.mark.unit
def test_every_route_needs_the_login():
    """Walks the real route table, so a route added later is covered too."""
    c, checked = browser(), 0
    for route in app.routes:
        path = getattr(route, "path", "")
        if isinstance(route, Mount) or not getattr(route, "methods", None) or path in auth.PUBLIC_PATHS:
            continue
        for method in route.methods:
            r = c.request(method, path.replace("{", "").replace("}", ""))
            assert r.status_code == 401, (method, path, r.status_code)
            checked += 1
    assert checked > 20
    for path in ("/", "/index.html", "/report_card.html", "/tradingview/tradingagents_channel.pine",
                 "/docs", "/openapi.json", "/nope", "/login/", "//login", "/login/../api/config"):
        assert c.get(path).status_code == 401, path


@pytest.mark.unit
@pytest.mark.parametrize("host", ["localhost/login?", "localhost/login#", "x/api/login?", "localhost/icon-192.svg?"])
def test_forged_host_header_cannot_fake_a_public_path(host):
    assert browser().get("/api/sessions", headers={"host": host}).status_code == 401


@pytest.mark.unit
def test_login_opens_the_app_and_logout_closes_it():
    c = browser()
    page = c.get("/", headers={"accept": "text/html"})
    assert page.status_code == 303 and page.headers["location"] == "/login"
    assert c.get("/login").status_code == 200

    r = c.post("/api/login", json={"password": PASSWORD})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "secure" not in cookie
    assert c.get("/").status_code == 200
    assert c.get("/api/sessions").json() == {"sessions": []}
    assert c.get("/api/config").json()["login_enabled"] is True
    assert c.get("/login").headers["location"] == "/"

    c.post("/api/logout")
    assert c.get("/api/sessions").status_code == 401


@pytest.mark.unit
def test_cookie_is_https_only_behind_https():
    r = browser(base="https://x.ngrok-free.dev").post("/api/login", json={"password": PASSWORD})
    assert "secure" in r.headers["set-cookie"].lower()


@pytest.mark.unit
def test_websocket_needs_the_login():
    with pytest.raises(WebSocketDisconnect), open_socket(browser()):
        pass
    db.session_create("s1", "XAGUSD", "2026-05-20", "full", {})
    with open_socket(logged_in()) as ws:
        assert ws.receive_json()["type"] == "snapshot"


@pytest.mark.unit
def test_forged_expired_and_old_cookies_are_refused(monkeypatch):
    good = logged_in().cookies[auth.COOKIE]
    expiry, signature = good.split(".")
    past = str(int(time.time()) - 1)
    for bad in ("", ".", "x", f"{int(expiry) + 1}.{signature}", f"{expiry}.{'0' * 64}", f"{expiry}.",
                f"{past}.{auth._sign(past, PASSWORD)}"):
        assert browser(cookies={auth.COOKIE: bad}).get("/api/sessions").status_code == 401, bad
    assert browser(cookies={auth.COOKIE: good}).get("/api/sessions").status_code == 200

    monkeypatch.setenv("APP_PASSWORD", "a different password")
    assert browser(cookies={auth.COOKIE: good}).get("/api/sessions").status_code == 401


@pytest.mark.unit
def test_guessing_is_limited_per_address():
    attacker = browser(ip="203.0.113.9")
    codes = [attacker.post("/api/login", json={"password": f"guess {i}"}).status_code for i in range(7)]
    assert codes == [401] * 5 + [429] * 2
    assert attacker.post("/api/login", json={"password": PASSWORD}).status_code == 429
    assert logged_in(ip="198.51.100.7")

    odd = browser(ip="198.51.100.8").post(
        "/api/login", content=b'{"password": "\\ud800"}', headers={"content-type": "application/json"})
    assert odd.status_code in (401, 422)

    a, b = browser(ip="2001:db8::1"), browser(ip="2001:db8::ffff:2")   # same /64
    for i in range(5):
        a.post("/api/login", json={"password": f"guess {i}"})
    assert b.post("/api/login", json={"password": "x"}).status_code == 429


@pytest.mark.unit
def test_other_websites_cannot_use_a_logged_in_browser():
    c = logged_in()
    evil = {"origin": "https://evil.example"}
    db.session_create("s1", "XAGUSD", "2026-05-20", "full", {})
    assert c.get("/api/sessions", headers=evil).status_code == 403
    assert c.post("/api/jobs", headers=evil, json={}).status_code == 403
    assert c.get("/api/sessions", headers={"origin": "null"}).status_code == 403
    with pytest.raises(WebSocketDisconnect), open_socket(c, headers=evil):
        pass
    with open_socket(c, headers={"origin": "http://localhost"}) as ws:
        assert ws.receive_json()["type"] == "snapshot"
    ok = c.get("/api/sessions", headers={"origin": "http://localhost"})
    assert ok.status_code == 200 and "access-control-allow-origin" not in ok.headers


# ── Without a usable password ─────────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("password", ["", "short"])
def test_without_a_password_only_this_computer_gets_in(monkeypatch, password):
    monkeypatch.setenv("APP_PASSWORD", password)
    assert browser().get("/api/sessions").status_code == 200
    assert browser(ip="::1").get("/", headers={"host": "[::1]:8000"}).status_code == 200

    remote = [
        browser(headers=TUNNEL),                                         # ngrok
        browser(headers={"x-forwarded-for": "127.0.0.1"}),               # forged local address
        browser(base="http://x.ngrok-free.dev"),                         # tunnel without headers
        browser(ip="192.168.1.50"),                                      # LAN, forged Host
        browser(ip="192.168.1.50", base="http://192.168.1.10:8000"),     # phone at home
    ]
    for c in remote:
        r = c.get("/", headers={"accept": "text/html"})
        assert r.status_code == 503 and "APP_PASSWORD" in r.text
        assert c.post("/api/login", json={"password": password}).status_code == 503
        with pytest.raises(WebSocketDisconnect), open_socket(c):
            pass


@pytest.mark.unit
def test_tradingview_webhook_keeps_its_own_check(monkeypatch):
    monkeypatch.setenv("TRADINGVIEW_WEBHOOK_SECRET", "s" * 20)
    c = browser(headers=TUNNEL)
    assert c.post("/api/tradingview/webhook", json={"secret": "wrong"}).status_code == 403
    assert c.get("/api/tradingview/alerts").status_code == 401


@pytest.mark.unit
def test_caller_cannot_redirect_api_keys(monkeypatch):
    """A caller-chosen backend_url would receive the server's LLM API key."""
    import web.server as server
    from web.job_runner import build_graph_config

    jobs = []
    monkeypatch.setattr(server, "enqueue_full_pipeline", lambda **kw: jobs.append(kw) or 1)
    r = logged_in().post("/api/jobs", json={
        "ticker": "AAPL", "analysis_date": "2026-05-20", "analysts": ["market"],
        "llm_provider": "openai", "backend_url": "https://evil.example"})
    assert r.status_code == 202
    assert "backend_url" not in jobs[0]["config"]
    assert build_graph_config({"backend_url": "https://evil.example"})["backend_url"] is None
