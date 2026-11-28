import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import HTTPException

from app.config import Settings
from app.i18n import _locales, t
from app.services.ai.base import AINotConfigured, get_provider
from app.bot.middlewares.throttling import RateLimiter
from app.webapp.api import create_app, verify_init_data
from tests.conftest import TOKEN


def make_init_data(user_id: int, token: str = TOKEN, auth_date: int | None = None) -> str:
    fields = {
        "auth_date": str(auth_date or int(time.time())),
        "query_id": "AAH",
        "user": json.dumps({"id": user_id, "first_name": "T"}),
    }
    dcs = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


# --- i18n ---
def test_locales_have_same_keys():
    locs = _locales()
    assert set(locs["uk"]) == set(locs["ru"])


def test_i18n_fallback():
    assert t("de", "skip") == t("uk", "skip")
    assert t("uk", "no_such_key") == "no_such_key"


# --- config ---
def test_admin_ids_parse_from_string():
    s = Settings(_env_file=None, bot_token="1:x", admin_ids="1, 2,3")
    assert s.admin_ids == [1, 2, 3]


def test_webapp_url_must_be_https():
    with pytest.raises(ValueError):
        Settings(_env_file=None, bot_token="1:x", webapp_url="http://example.com")


# --- rate limit ---
def test_rate_limiter():
    rl = RateLimiter(limit=2, window=60)
    assert rl.allow(1, 0) and rl.allow(1, 1)
    assert not rl.allow(1, 2)
    assert rl.allow(1, 61.5)
    assert rl.allow(2, 2)


# --- AI adapter ---
async def test_ai_not_configured_is_explicit():
    with pytest.raises(AINotConfigured):
        await get_provider("none", None, None).complete([])


# --- Mini App auth ---
def test_init_data_valid():
    data = verify_init_data(make_init_data(5), TOKEN, ttl=3600)
    assert data.user.id == 5


def test_init_data_bad_signature():
    with pytest.raises(HTTPException):
        verify_init_data(make_init_data(5, token="1:OTHER"), TOKEN, ttl=3600)


def test_init_data_expired():
    old = int(time.time()) - 10_000
    with pytest.raises(HTTPException):
        verify_init_data(make_init_data(5, auth_date=old), TOKEN, ttl=3600)


async def test_webapp_profile_api(settings, sm):
    app = create_app(settings, sm)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/api/me", headers={"X-Telegram-Init-Data": "bad"})).status_code == 401
        hdr = {"X-Telegram-Init-Data": make_init_data(77)}
        r = await c.patch("/api/me", headers=hdr, json={"language": "ru", "land": "HH", "german_level": "B1",
                                                         "goal": "documents", "city": "  Hamburg "})
        assert r.status_code == 200
        me = (await c.get("/api/me", headers=hdr)).json()
        assert (me["language"], me["land"], me["city"], me["german_level"], me["is_registered"]) == \
            ("ru", "HH", "Hamburg", "B1", True)
        assert "telegram_id" not in me
        assert (await c.patch("/api/me", headers=hdr, json={"land": "XX"})).status_code == 422
        assert (await c.patch("/api/me", headers=hdr, json={"language": "fr"})).status_code == 422
        assert len((await c.get("/api/sources")).json()) > 0
        assert (await c.delete("/api/me", headers=hdr)).status_code == 200
        assert (await c.get("/api/me", headers=hdr)).json()["is_registered"] is False


def test_hosting_env_defaults(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://x.onrender.com/")
    monkeypatch.setenv("PORT", "10000")
    s = Settings(_env_file=None, bot_token="1:x", database_url="postgres://u:p@h:5432/db")
    assert s.webapp_url == "https://x.onrender.com"
    assert s.webapp_port == 10000
    assert s.database_url == "postgresql+asyncpg://u:p@h:5432/db"


async def test_webhook_endpoint_checks_secret(settings, sm):
    from aiogram import Bot
    from app.main import build_dispatcher
    from tests.conftest import FakeSession

    settings.webhook_secret = "s3cret+/="
    fake = FakeSession()
    bot = Bot(TOKEN, session=fake)
    from app.admin.handlers import router as admin_router
    from app.admin.moderation import router as moderation_router
    from app.bot.handlers import common, jobs as jobs_h, menu, settings as settings_h, start
    for r in (admin_router, moderation_router, jobs_h.router, start.router, common.router, menu.router, settings_h.router, common.fallback_router):
        r._parent_router = None
    app = create_app(settings, sm, bot=bot, dp=build_dispatcher(settings, sm), webhook=True)
    update = {"update_id": 1, "message": {"message_id": 1, "date": 0, "chat": {"id": 5, "type": "private"},
                                          "from": {"id": 5, "is_bot": False, "first_name": "T"}, "text": "/start"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        bad = await c.post("/tg/webhook", json=update, headers={"X-Telegram-Bot-Api-Secret-Token": "nope"})
        assert bad.status_code == 403
        assert all(ch.isalnum() for ch in settings.webhook_token)
        ok = await c.post("/tg/webhook", json=update, headers={"X-Telegram-Bot-Api-Secret-Token": settings.webhook_token})
        assert ok.status_code == 200
    assert fake.texts()  # bot replied to /start


async def test_housing_api(settings, sm):
    app = create_app(settings, sm)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        d = (await c.get("/api/housing")).json()
    assert {x["de"] for x in d["terms"]} >= {"Kaltmiete", "Warmmiete", "Kaution", "SCHUFA"}
    assert all(s["url"].startswith("https://") for s in d["sources"])
    assert set(d["checklist"]) == {"uk", "ru"} and set(d["safety"]) == {"uk", "ru"}
    assert d["bot"] == "wohnung_kjdev_bot"


async def test_keepalive_pings_health(monkeypatch):
    import asyncio

    from aiohttp import web

    from app import main

    hits = []

    async def health(request):
        hits.append(1)
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 8765)
    await site.start()
    real_sleep = asyncio.sleep
    monkeypatch.setattr(main.asyncio, "sleep", lambda s: real_sleep(0.01))
    task = asyncio.create_task(main.keepalive("http://127.0.0.1:8765", 1))
    await real_sleep(0.3)
    task.cancel()
    await runner.cleanup()
    assert len(hits) >= 2


async def test_app_v2_served_only_when_built(settings, sm, tmp_path, monkeypatch):
    import app.webapp.api as api

    monkeypatch.setattr(api, "V2_DIST", tmp_path / "missing")
    app = create_app(settings, sm)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/app-v2/")).status_code == 404
        assert (await c.get("/")).status_code == 200           # the old app is untouched

    (tmp_path / "index.html").write_text("<!doctype html><title>v2</title>")
    monkeypatch.setattr(api, "V2_DIST", tmp_path)
    app = create_app(settings, sm)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/app-v2/")
        assert r.status_code == 200 and "v2" in r.text


async def test_with_retry_survives_transient_errors():
    from app.main import with_retry

    calls = {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("Bad Gateway")
        return "ok"

    assert await with_retry(flaky, "flaky", attempts=5, delay=0) == "ok" and calls["n"] == 3
