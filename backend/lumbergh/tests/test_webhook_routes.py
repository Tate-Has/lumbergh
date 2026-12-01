# ruff: noqa: PT018, PT011, S105, ARG005, RUF005
"""Per-repo webhook routes, per-route keys, migration, and secret-free settings responses."""

import json

import httpx
import pytest
from fastapi import HTTPException
from tinydb import TinyDB
from tinydb.storages import MemoryStorage

from lumbergh import session_webhook as wh
from lumbergh.routers import settings as s

TOKEN = "querytoken-ABC123"
SENTINELS = {
    "password": "pw-sentinel-111",
    "cloudToken": "cloud-sentinel-222",
    "backupPassphrase": "pass-sentinel-333",
    "openaiKey": "sk-openai-sentinel-444",
    "anthropicKey": "sk-ant-sentinel-555",
    "envKey": "env-key-sentinel-666",
    "fileKey": "file-key-sentinel-777",
}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    for name in list(__import__("os").environ):
        if name.startswith("LUMBERGH_WEBHOOK_KEY"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(wh, "KEY_FILE", tmp_path / "webhook_key")
    monkeypatch.setattr(wh, "KEY_DIR", tmp_path / "webhook_keys")
    monkeypatch.setattr(wh, "RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(wh, "_withheld_warned", set())


@pytest.fixture
def store(monkeypatch):
    table = TinyDB(storage=MemoryStorage).table("settings")
    monkeypatch.setattr(s, "settings_table", table)
    return table


def _routes(*pairs):
    return [{"name": n, "match": m, "url": f"https://{n}.example/h?t={TOKEN}"} for n, m in pairs]


# ---- matching ---------------------------------------------------------------


def test_prefix_match_and_segment_boundary():
    routes = _routes(("camp", "/a/camp"))
    assert wh.match_route(routes, "/a/camp")["name"] == "camp"
    assert wh.match_route(routes, "/a/camp/sub/dir")["name"] == "camp"
    assert wh.match_route(routes, "/a/campaign") is None


def test_trailing_slashes_normalized():
    routes = _routes(("camp", "/a/camp/"))
    assert wh.match_route(routes, "/a/camp//")["name"] == "camp"
    assert wh.match_route(routes, "/a/camp/x/")["name"] == "camp"


def test_longest_prefix_wins():
    routes = _routes(("outer", "/a"), ("inner", "/a/camp"), ("other", "/b"))
    assert wh.match_route(routes, "/a/camp/x")["name"] == "inner"
    assert wh.match_route(routes, "/a/zzz")["name"] == "outer"


def test_default_catches_the_rest():
    routes = _routes(("camp", "/a/camp")) + [{"name": "default", "match": "", "url": "https://d/h"}]
    assert wh.match_route(routes, "/elsewhere")["name"] == "default"
    assert wh.match_route(routes, "/a/camp")["name"] == "camp"


def test_no_match_no_default_is_none():
    assert wh.match_route(_routes(("camp", "/a/camp")), "/zzz") is None
    assert wh.match_route([], "/zzz") is None
    assert wh.match_route(_routes(("camp", "/a/camp")), None) is None


def test_no_match_reads_no_key_and_makes_no_network(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("key must not be looked up")

    monkeypatch.setattr(wh, "route_key", boom)
    monkeypatch.setattr(wh, "webhook_key", boom)
    monkeypatch.setattr(wh, "_client", boom)
    assert wh.select_config(_routes(("camp", "/a/camp")), "/zzz") is None


# ---- keys -------------------------------------------------------------------


def test_route_key_env_beats_file(monkeypatch):
    wh.KEY_DIR.mkdir()
    (wh.KEY_DIR / "camp").write_text(SENTINELS["fileKey"] + "\n")
    assert wh.route_key("camp") == SENTINELS["fileKey"]
    monkeypatch.setenv("LUMBERGH_WEBHOOK_KEY_CAMP", SENTINELS["envKey"])
    assert wh.route_key("camp") == SENTINELS["envKey"]


def test_env_name_sanitized(monkeypatch):
    monkeypatch.setenv("LUMBERGH_WEBHOOK_KEY_MY_REPO_2", "k")
    assert wh.route_key("my-repo-2") == "k"
    assert wh.env_var_for("my-repo.2") == "LUMBERGH_WEBHOOK_KEY_MY_REPO_2"


def test_key_file_lookup_cannot_traverse(tmp_path):
    (tmp_path / "secret").write_text("stolen")
    wh.KEY_DIR.mkdir()
    assert wh.route_key("../secret") is None
    assert wh.route_key("a/b") is None


def test_default_route_falls_back_to_legacy_key(monkeypatch):
    monkeypatch.setenv("LUMBERGH_WEBHOOK_KEY", "legacy")
    assert wh.route_key("default") == "legacy"
    assert wh.route_key("camp") is None
    monkeypatch.setenv("LUMBERGH_WEBHOOK_KEY_DEFAULT", "specific")
    assert wh.route_key("default") == "specific"


def test_select_config_carries_route_and_key(monkeypatch):
    monkeypatch.setenv("LUMBERGH_WEBHOOK_KEY_CAMP", "k")
    cfg = wh.select_config(_routes(("camp", "/a/camp")), "/a/camp/x")
    assert cfg.route == "camp" and cfg.key == "k" and cfg.url.startswith("https://camp.example")


def test_payload_has_route():
    p = wh.build_payload("s", "idle", None, {"repo_path": "/r", "branch": "b"}, route="camp")
    assert p["route"] == "camp"


async def test_withheld_warning_is_per_route_and_host_only(monkeypatch, caplog):
    import logging

    monkeypatch.setattr(
        wh,
        "_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))),
    )
    with caplog.at_level(logging.DEBUG):
        for route in ("a", "a", "b"):
            await wh.send(wh.Config(f"http://evil.example/h?t={TOKEN}", "k", route), {})
    withheld = [r for r in caplog.records if "withheld" in r.getMessage()]
    assert len(withheld) == 2  # once per (route, host)
    assert TOKEN not in caplog.text


# ---- validation -------------------------------------------------------------


def _ok(incoming, stored=()):
    return wh.resolve_route_updates(incoming, list(stored))


def test_valid_routes_roundtrip():
    out = _ok([{"name": "camp", "match": "/a/camp/", "url": "https://x/h"}])
    assert out == [{"name": "camp", "match": "/a/camp", "url": "https://x/h"}]


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "../x", "match": "/a", "url": "https://x"},
        {"name": "a/b", "match": "/a", "url": "https://x"},
        {"name": "", "match": "/a", "url": "https://x"},
        {"name": "x" * 65, "match": "/a", "url": "https://x"},
        {"name": "camp", "match": "", "url": "https://x"},
        {"name": "default", "match": "/a", "url": "https://x"},
        {"name": "camp", "match": "/a", "url": "ftp://x"},
        {"name": "camp", "match": "/a"},
    ],
)
def test_invalid_routes_rejected(bad):
    with pytest.raises(ValueError):
        _ok([bad])


def test_duplicate_and_colliding_names_rejected():
    a = {"name": "a-b", "match": "/a", "url": "https://x"}
    with pytest.raises(ValueError):
        _ok([a, dict(a, match="/b")])
    with pytest.raises(ValueError):
        _ok([a, {"name": "a_b", "match": "/b", "url": "https://x"}])  # same env var


def test_blank_or_omitted_url_keeps_stored():
    stored = [{"name": "camp", "match": "/old", "url": "https://keep.example/h?t=1"}]
    out = _ok([{"name": "camp", "match": "/new"}], stored)
    assert out[0]["url"] == "https://keep.example/h?t=1" and out[0]["match"] == "/new"
    out = _ok([{"name": "camp", "match": "/new", "url": "  "}], stored)
    assert out[0]["url"] == "https://keep.example/h?t=1"


def test_default_route_may_omit_match():
    out = _ok([{"name": "default", "url": "https://x"}])
    assert out == [{"name": "default", "match": "", "url": "https://x"}]


# ---- migration --------------------------------------------------------------


def test_legacy_url_becomes_default_route_idempotently(store):
    store.insert({"installationId": "i", "webhookUrl": f"https://old.example/h?t={TOKEN}"})
    first = s.get_settings()
    assert first["webhookRoutes"] == [
        {"name": "default", "match": "", "url": f"https://old.example/h?t={TOKEN}"}
    ]
    assert "webhookUrl" not in first
    assert s.get_settings()["webhookRoutes"] == first["webhookRoutes"]
    # persisting through a PATCH keeps it
    store_after = s.get_settings()
    assert store_after["webhookRoutes"][0]["url"].startswith("https://old.example")


def test_migration_does_not_clobber_existing_routes(store):
    store.insert(
        {
            "installationId": "i",
            "webhookUrl": "https://old/h",
            "webhookRoutes": [{"name": "camp", "match": "/a", "url": "https://c/h"}],
        }
    )
    got = s.get_settings()
    assert [r["name"] for r in got["webhookRoutes"]] == ["camp"]
    assert "webhookUrl" not in got


def test_load_routes_after_migration(store):
    store.insert({"installationId": "i", "webhookUrl": "https://old.example/h"})
    assert [r["name"] for r in wh.load_routes()] == ["default"]


# ---- API shape --------------------------------------------------------------


def _seed(store, monkeypatch):
    store.insert(
        {
            "installationId": "i",
            "password": SENTINELS["password"],
            "cloudToken": SENTINELS["cloudToken"],
            "backupPassphrase": SENTINELS["backupPassphrase"],
            "ai": {
                "provider": "openai",
                "providers": {
                    "openai": {"apiKey": SENTINELS["openaiKey"], "model": "m"},
                    "anthropic": {"apiKey": SENTINELS["anthropicKey"], "model": "m"},
                },
            },
            "webhookRoutes": _routes(("camp", "/a/camp"), ("default", "")),
        }
    )
    monkeypatch.setenv("LUMBERGH_WEBHOOK_KEY_CAMP", SENTINELS["envKey"])
    wh.KEY_DIR.mkdir(exist_ok=True)
    (wh.KEY_DIR / "other").write_text(SENTINELS["fileKey"])


def _assert_clean(payload):
    blob = json.dumps(payload, default=str)
    for label, value in SENTINELS.items():
        assert value not in blob, label
    assert TOKEN not in blob
    assert "?t=" not in blob


async def test_get_and_patch_never_contain_secrets(store, monkeypatch):
    _seed(store, monkeypatch)
    got = await s.read_settings()
    _assert_clean(got)
    patched = await s.update_settings(s.SettingsUpdate(showSessionDots=False))
    _assert_clean(patched)
    for body in (got, patched):
        assert body["cloudTokenSet"] is True
        assert body["backupPassphraseSet"] is True
        assert body["passwordSet"] is True
        assert "password" not in body and "cloudToken" not in body
        assert "backupPassphrase" not in body
        assert body["ai"]["providers"]["openai"]["apiKeySet"] is True
        assert body["ai"]["providers"]["openai"]["apiKey"] == ""
        for gone in ("webhookUrl", "webhookUrlSet", "webhookHost", "webhookKeySet"):
            assert gone not in body


async def test_route_response_shape(store, monkeypatch):
    _seed(store, monkeypatch)
    got = await s.read_settings()
    assert got["webhookRoutes"] == [
        {
            "name": "camp",
            "match": "/a/camp",
            "urlSet": True,
            "host": "camp.example",
            "keySet": True,
        },
        {
            "name": "default",
            "match": "",
            "urlSet": True,
            "host": "default.example",
            "keySet": False,
        },
    ]


async def test_patch_routes_keep_url_when_omitted(store, monkeypatch):
    _seed(store, monkeypatch)
    out = await s.update_settings(
        s.SettingsUpdate(webhookRoutes=[s.WebhookRouteUpdate(name="camp", match="/a/camp2")])
    )
    assert out["webhookRoutes"] == [
        {
            "name": "camp",
            "match": "/a/camp2",
            "urlSet": True,
            "host": "camp.example",
            "keySet": True,
        }
    ]
    assert wh.load_routes()[0]["url"].endswith(f"?t={TOKEN}")
    _assert_clean(out)


async def test_patch_rejects_bad_route(store, monkeypatch):
    _seed(store, monkeypatch)
    with pytest.raises(HTTPException) as e:
        await s.update_settings(
            s.SettingsUpdate(
                webhookRoutes=[s.WebhookRouteUpdate(name="../x", match="/a", url="https://x")]
            )
        )
    assert e.value.status_code == 400


async def test_ai_blank_key_on_patch_keeps_stored_key(store, monkeypatch):
    _seed(store, monkeypatch)
    await s.update_settings(
        s.SettingsUpdate(
            ai=s.AISettings(providers={"openai": s.AIProviderConfig(apiKey="", model="m2")})
        )
    )
    stored = store.all()[0]["ai"]["providers"]["openai"]
    assert stored["apiKey"] == SENTINELS["openaiKey"] and stored["model"] == "m2"
    await s.update_settings(
        s.SettingsUpdate(ai=s.AISettings(providers={"openai": s.AIProviderConfig(apiKey="new")}))
    )
    assert store.all()[0]["ai"]["providers"]["openai"]["apiKey"] == "new"


def test_backup_strips_routes_and_legacy_url():
    from lumbergh import backup

    stripped = backup._strip_settings(
        {
            "webhookRoutes": _routes(("camp", "/a")),
            "webhookUrl": "https://x",
            "showSessionDots": True,
        },
        include_api_keys=True,
    )
    assert stripped == {"showSessionDots": True}
