"""Channel-connect: the connector registry and its magic-link flow.

Token connectors are tested with the HTTP hop mocked (the translation is what
matters: platform response → identity string / user-safe refusal). The flow is
tested store-less (LinkRecord fallback path) with the admin write path mocked.
"""

from __future__ import annotations

import pytest

from olano.magic_links import flows
from olano.magic_links.store import STATUS_DONE, LinkRecord
from olano.platforms import channel_setup


@pytest.fixture(autouse=True)
def public_origin(monkeypatch):
    monkeypatch.setenv("LIONCLAW_PUBLIC_URL", "https://acme.olano.run")
    import olano.core.mcp_setup as mcp_setup

    monkeypatch.setattr(mcp_setup, "_LAST_SEEN_ORIGIN", None)


class _FakeCfg:
    def __init__(self, channels=None):
        self.channels = channels or []
        self.system_prompt = ""


def _link(**params) -> LinkRecord:
    defaults = {
        "agent": "merli",
        "platforms": ["telegram", "whatsapp"],
        "active": "",
        "completed": {},
    }
    defaults.update(params)
    return LinkRecord(id="hs_conn", token_hash="x", flow="channel-connect", params=defaults)


# ── registry ─────────────────────────────────────────────────────────────────


def test_registry_covers_the_launch_platforms():
    keys = {c.platform for c in channel_setup.all_connectors()}
    assert {"telegram", "discord", "slack", "whatsapp", "wechat"} <= keys
    for connector in channel_setup.all_connectors():
        assert connector.label and connector.channel_type.startswith("platform:")
        assert connector.mode in ("token", "qr")
        if connector.mode == "token":
            assert connector.fields, f"{connector.platform} token connector needs fields"


async def test_telegram_validate_maps_the_bot_identity(monkeypatch):
    async def fake_http(method, url, **kw):
        assert "/getMe" in url
        return 200, {"ok": True, "result": {"username": "HerShopBot"}}

    monkeypatch.setattr(channel_setup, "_http_json", fake_http)
    connector = channel_setup.get_connector("telegram")
    assert await connector.validate({"token": "123:AA"}) == "@HerShopBot"


async def test_telegram_validate_rejects_bad_tokens(monkeypatch):
    connector = channel_setup.get_connector("telegram")
    with pytest.raises(ValueError, match="doesn't look like"):
        await connector.validate({"token": "no-colon"})

    async def unauthorized(method, url, **kw):
        return 401, {"ok": False}

    monkeypatch.setattr(channel_setup, "_http_json", unauthorized)
    with pytest.raises(ValueError, match="rejected"):
        await connector.validate({"token": "123:BAD"})


async def test_slack_validate_checks_both_token_shapes():
    connector = channel_setup.get_connector("slack")
    with pytest.raises(ValueError, match="xoxb"):
        await connector.validate({"bot_token": "nope", "app_token": "xapp-1"})
    with pytest.raises(ValueError, match="xapp"):
        await connector.validate({"bot_token": "xoxb-1", "app_token": "nope"})


def test_build_entry_carries_type_and_credentials():
    connector = channel_setup.get_connector("telegram")
    entry = connector.build_entry({"token": "123:AA"})
    assert entry == {"type": "platform:telegram", "token": "123:AA"}


def test_qr_svg_data_uri_encodes():
    uri = channel_setup.qr_svg_data_uri("https://wa.me/qr/abc")
    assert uri.startswith("data:image/svg+xml")
    assert channel_setup.qr_svg_data_uri("") == ""


# ── flow: mint validation ────────────────────────────────────────────────────


def test_flow_validate_normalizes_platforms(monkeypatch):
    import olano.config.loader as loader

    monkeypatch.setattr(loader, "load_agent_config", lambda name: _FakeCfg())
    flow = flows.get_flow("channel-connect")
    out = flow.validate({"agent": "merli", "platforms": "WhatsApp, wechat"})
    assert out["platforms"] == ["whatsapp", "wechat"]
    out = flow.validate({"agent": "merli", "platforms": ["telegram"]})
    assert out["platforms"] == ["telegram"]


def test_flow_validate_refuses_unknown_platform_and_empty(monkeypatch):
    import olano.config.loader as loader

    monkeypatch.setattr(loader, "load_agent_config", lambda name: _FakeCfg())
    flow = flows.get_flow("channel-connect")
    with pytest.raises(ValueError, match="Unknown platform"):
        flow.validate({"agent": "merli", "platforms": ["icq"]})
    with pytest.raises(ValueError, match="at least one platform"):
        flow.validate({"agent": "merli", "platforms": []})


def test_flow_validate_keeps_operator_entry_overrides(monkeypatch):
    import olano.config.loader as loader

    monkeypatch.setattr(loader, "load_agent_config", lambda name: _FakeCfg())
    out = flows.get_flow("channel-connect").validate(
        {
            "agent": "merli",
            "platforms": ["telegram"],
            "entries": {"Telegram": {"allowed_users": [123], "default_chat_id": "-1001"}},
        }
    )
    assert out["entries"]["telegram"] == {"allowed_users": [123], "default_chat_id": "-1001"}


# ── flow: page state + actions ───────────────────────────────────────────────


def test_state_lists_platforms_with_status():
    flow = flows.get_flow("channel-connect")
    state = flow.state(_link(completed={"telegram": "connected as @HerShopBot"}))
    rows = {p["platform"]: p for p in state["platforms"]}
    assert rows["telegram"]["status"] == "done"
    assert rows["whatsapp"]["status"] == "pending"
    assert state["any_completed"] is True


async def test_open_token_platform_shows_its_form():
    flow = flows.get_flow("channel-connect")
    link = _link()
    await flow.submit(link, {"_action": "open", "platform": "telegram"})
    state = flow.state(link)
    assert state["active"]["platform"] == "telegram"
    assert state["active"]["mode"] == "token"
    assert [f["name"] for f in state["active"]["fields"]] == ["token"]


async def test_open_refuses_platforms_not_on_the_link():
    flow = flows.get_flow("channel-connect")
    with pytest.raises(ValueError, match="isn't offered"):
        await flow.submit(_link(platforms=["telegram"]), {"_action": "open", "platform": "slack"})


async def test_save_validates_persists_and_marks_completed(monkeypatch):
    import olano.admin.agents as admin_agents
    import olano.config.loader as loader

    async def fake_http(method, url, **kw):
        return 200, {"ok": True, "result": {"username": "HerShopBot"}}

    monkeypatch.setattr(channel_setup, "_http_json", fake_http)
    monkeypatch.setattr(loader, "load_agent_config", lambda name: _FakeCfg())
    written: dict = {}
    monkeypatch.setattr(
        admin_agents, "update_agent", lambda name, updates, **kw: written.update({name: updates})
    )

    flow = flows.get_flow("channel-connect")
    link = _link(active="telegram")
    await flow.submit(link, {"_action": "save", "platform": "telegram", "token": "123:AA"})

    channels = written["merli"]["channels"]
    assert channels == [{"type": "platform:telegram", "token": "123:AA"}]
    assert link.params["completed"]["telegram"] == "connected as @HerShopBot"
    assert link.params["active"] == ""


async def test_save_merges_operator_overrides_into_the_entry(monkeypatch):
    import olano.admin.agents as admin_agents
    import olano.config.loader as loader

    async def fake_http(method, url, **kw):
        return 200, {"ok": True, "result": {"username": "HerShopBot"}}

    monkeypatch.setattr(channel_setup, "_http_json", fake_http)
    monkeypatch.setattr(loader, "load_agent_config", lambda name: _FakeCfg())
    written: dict = {}
    monkeypatch.setattr(
        admin_agents, "update_agent", lambda name, updates, **kw: written.update({name: updates})
    )

    link = _link(entries={"telegram": {"allowed_users": [123456789]}})
    await flows.get_flow("channel-connect").submit(
        link, {"_action": "save", "platform": "telegram", "token": "123:AA"}
    )
    (entry,) = written["merli"]["channels"]
    assert entry["allowed_users"] == [123456789]


async def test_save_requires_every_field():
    flow = flows.get_flow("channel-connect")
    with pytest.raises(ValueError, match="Missing"):
        await flow.submit(_link(), {"_action": "save", "platform": "telegram", "token": " "})


async def test_finish_requires_at_least_one_connection():
    flow = flows.get_flow("channel-connect")
    with pytest.raises(ValueError, match="Nothing is connected"):
        await flow.submit(_link(), {"_action": "finish"})
    done = await flow.submit(
        _link(completed={"telegram": "connected as @HerShopBot"}), {"_action": "finish"}
    )
    assert done["status"] == STATUS_DONE
    assert "@HerShopBot" in done["result"]


def test_persist_replaces_same_type_and_appends_new(monkeypatch):
    import olano.admin.agents as admin_agents
    import olano.config.loader as loader
    from olano.config.agent_config import ChannelConfig
    from olano.magic_links.adapters.channel_connect import _persist_channel_entry

    existing = [
        ChannelConfig(type="platform:telegram", token="old", allowed_users=[42]),
        ChannelConfig(type="platform:discord", token="d"),
    ]
    monkeypatch.setattr(loader, "load_agent_config", lambda name: _FakeCfg(channels=existing))
    written: dict = {}
    monkeypatch.setattr(
        admin_agents, "update_agent", lambda name, updates, **kw: written.update({name: updates})
    )

    _persist_channel_entry("merli", {"type": "platform:telegram", "token": "new"})
    channels = written["merli"]["channels"]
    tele = next(c for c in channels if c["type"] == "platform:telegram")
    # Replaced token, preserved the operator's other keys (allowlist!).
    assert tele["token"] == "new"
    assert tele["allowed_users"] == [42]
    assert len(channels) == 2

    _persist_channel_entry("merli", {"type": "platform:slack", "bot_token": "xoxb-1"})
    assert len(written["merli"]["channels"]) == 3


# ── the connectors beyond the first five ─────────────────────────────────────

_GOOD_CREDS: dict[str, dict[str, str]] = {
    "whatsapp_meta_api": {
        "access_token": "EAAtoken",
        "phone_number_id": "106540352242922",
        "waba_id": "102290129340398",
        "app_secret": "shh",
    },
    "whatsapp_twilio": {
        "account_sid": "AC" + "a" * 32,
        "auth_token": "tok",
        "from_number": "+14155238886",
    },
    "feishu": {"app_id": "cli_a1", "app_secret": "s"},
    "lark": {"app_id": "cli_a1", "app_secret": "s"},
    "dingtalk": {"client_id": "dingabc", "client_secret": "s"},
    "qqbot": {"app_id": "1024", "client_secret": "s"},
    "debox": {"token": "appkey", "api_secret": "s"},
    "wecom": {"bot_id": "bot1", "secret": "s"},
}


def test_registry_offers_every_whatsapp_route_and_the_other_messengers():
    keys = {c.platform for c in channel_setup.all_connectors()}
    assert {"whatsapp", "whatsapp_meta_api", "whatsapp_twilio"} <= keys
    assert set(_GOOD_CREDS) <= keys
    labels = [c.label for c in channel_setup.all_connectors()]
    assert len(labels) == len(set(labels)), "two buttons on the page would read the same"


@pytest.mark.parametrize("platform", sorted(_GOOD_CREDS))
def test_every_field_lands_where_the_adapter_can_read_it(platform):
    """A top-level key survives to a platform adapter only as ``token`` /
    ``api_key`` or as a credential the boot path re-injects from the vault and
    folds into ``extra``; anything else is dropped without a word. So every
    field is either under ``extra`` or one of those."""
    from olano.config.channel_secrets import canonical_secret_key, credential_fields

    connector = channel_setup.get_connector(platform)
    entry = connector.build_entry(_GOOD_CREDS[platform])
    assert entry["type"] == connector.channel_type
    for f in connector.fields:
        if f.extra:
            assert entry["extra"][f.name] == _GOOD_CREDS[platform][f.name]
            continue
        assert f.secret, f"{platform}.{f.name}: a plain setting belongs under extra"
        assert canonical_secret_key(connector.channel_type, f.name), (
            f"{platform}.{f.name} has no vault key: it would stay in agent.json5"
        )
        assert f.name in credential_fields(connector.channel_type)


def test_lark_is_feishu_with_the_international_domain():
    entry = channel_setup.get_connector("lark").build_entry(_GOOD_CREDS["lark"])
    assert entry["type"] == "platform:feishu"
    assert entry["extra"]["domain"] == "lark"
    feishu = channel_setup.get_connector("feishu").build_entry(_GOOD_CREDS["feishu"])
    assert feishu["extra"]["domain"] == "feishu"


async def test_meta_validate_reads_the_number_and_reports_metas_refusal(monkeypatch):
    seen: dict = {}

    async def ok(method, url, **kw):
        if "/phone_numbers?" in url:
            return 200, {"data": [{"id": "106540352242922"}]}
        seen.update(url=url, headers=kw.get("headers"))
        return 200, {
            "id": "106540352242922",
            "display_phone_number": "+65 8123 4567",
            "verified_name": "Shop",
        }

    monkeypatch.setattr(channel_setup, "_http_json", ok)
    connector = channel_setup.get_connector("whatsapp_meta_api")
    assert await connector.validate(_GOOD_CREDS["whatsapp_meta_api"]) == "+65 8123 4567"
    assert "/106540352242922?" in seen["url"]
    assert seen["headers"] == {"Authorization": "Bearer EAAtoken"}

    async def refused(method, url, **kw):
        return 400, {"error": {"message": "Unsupported get request."}}

    monkeypatch.setattr(channel_setup, "_http_json", refused)
    with pytest.raises(ValueError, match="Meta could not verify"):
        await connector.validate(_GOOD_CREDS["whatsapp_meta_api"])
    with pytest.raises(ValueError, match="digits only"):
        await connector.validate({**_GOOD_CREDS["whatsapp_meta_api"], "phone_number_id": "+65 81"})


async def test_twilio_validate_checks_shape_then_the_account(monkeypatch):
    calls: list = []

    async def http(method, url, **kw):
        calls.append((url, kw.get("basic_auth")))
        return 401, {}

    monkeypatch.setattr(channel_setup, "_http_json", http)
    connector = channel_setup.get_connector("whatsapp_twilio")
    good = _GOOD_CREDS["whatsapp_twilio"]
    with pytest.raises(ValueError, match="starts with AC"):
        await connector.validate({**good, "account_sid": "SK123"})
    with pytest.raises(ValueError, match="country code"):
        await connector.validate({**good, "from_number": "system"})
    assert calls == []  # nothing is sent to Twilio for a value that cannot be right
    with pytest.raises(ValueError, match="did not accept"):
        await connector.validate(good)
    assert calls[0][1] == (good["account_sid"], "tok")


async def test_feishu_and_lark_check_against_their_own_cloud(monkeypatch):
    urls: list[str] = []

    async def http(method, url, **kw):
        urls.append(url)
        return 200, {"code": 0, "tenant_access_token": "t"}

    monkeypatch.setattr(channel_setup, "_http_json", http)
    await channel_setup.get_connector("feishu").validate(_GOOD_CREDS["feishu"])
    await channel_setup.get_connector("lark").validate(_GOOD_CREDS["lark"])
    assert urls[0].startswith("https://open.feishu.cn/")
    assert urls[1].startswith("https://open.larksuite.com/")

    async def refused(method, url, **kw):
        return 200, {"code": 10003, "msg": "invalid param"}

    monkeypatch.setattr(channel_setup, "_http_json", refused)
    with pytest.raises(ValueError, match="did not accept"):
        await channel_setup.get_connector("lark").validate(_GOOD_CREDS["lark"])


async def test_an_unreachable_service_is_said_in_plain_words(monkeypatch):
    async def down(method, url, **kw):
        raise OSError("Cannot connect to host api.dingtalk.com:443 ssl:default")

    monkeypatch.setattr(channel_setup, "_http_json", down)
    with pytest.raises(ValueError) as err:
        await channel_setup.get_connector("dingtalk").validate(_GOOD_CREDS["dingtalk"])
    assert "Could not reach DingTalk" in str(err.value)
    assert "ssl:default" not in str(err.value)


async def test_optional_field_may_be_left_empty_and_unchecked_is_not_called_connected(
    monkeypatch,
):
    import olano.admin.agents as admin_agents
    import olano.config.loader as loader

    monkeypatch.setattr(loader, "load_agent_config", lambda name: _FakeCfg())
    written: dict = {}
    monkeypatch.setattr(
        admin_agents, "update_agent", lambda name, updates, **kw: written.update({name: updates})
    )

    async def http(method, url, **kw):
        return 200, {"ok": True, "result": {"name": "ShopBot"}}

    monkeypatch.setattr(channel_setup, "_http_json", http)
    flow = flows.get_flow("channel-connect")
    link = _link(platforms=["debox", "wecom"], active="debox")
    await flow.submit(
        link, {"_action": "save", "platform": "debox", "token": "appkey", "api_secret": ""}
    )
    assert written["merli"]["channels"] == [{"type": "platform:debox", "token": "appkey"}]
    assert link.params["completed"]["debox"] == "connected as ShopBot"

    await flow.submit(link, {"_action": "save", "platform": "wecom", "bot_id": "b", "secret": "s"})
    assert link.params["completed"]["wecom"] == "saved; checked when the agent restarts"

    fields = {f["name"]: f for f in channel_setup.get_connector("debox").public_fields()}
    assert fields["api_secret"]["required"] is False
    assert fields["api_secret"]["label"].endswith("(optional)")


def test_reconnecting_keeps_the_settings_already_under_extra(monkeypatch):
    import olano.admin.agents as admin_agents
    import olano.config.loader as loader
    from olano.config.agent_config import ChannelConfig
    from olano.magic_links.adapters.channel_connect import _persist_channel_entry

    existing = [
        ChannelConfig(
            type="platform:whatsapp_twilio",
            extra={"account_sid": "ACold", "allowed_users": ["+6581234567"]},
        )
    ]
    monkeypatch.setattr(loader, "load_agent_config", lambda name: _FakeCfg(channels=existing))
    written: dict = {}
    monkeypatch.setattr(
        admin_agents, "update_agent", lambda name, updates, **kw: written.update({name: updates})
    )
    entry = channel_setup.get_connector("whatsapp_twilio").build_entry(
        _GOOD_CREDS["whatsapp_twilio"]
    )
    _persist_channel_entry("merli", entry)
    (saved,) = written["merli"]["channels"]
    assert saved["extra"]["allowed_users"] == ["+6581234567"]
    assert saved["extra"]["account_sid"] == _GOOD_CREDS["whatsapp_twilio"]["account_sid"]


async def test_debox_validate_signs_the_request_the_way_the_adapter_does(monkeypatch):
    seen: dict = {}

    async def http(method, url, **kw):
        seen.update(url=url, headers=kw.get("headers"))
        return 200, {"ok": True, "result": {"name": "ShopBot"}}

    monkeypatch.setattr(channel_setup, "_http_json", http)
    assert await channel_setup.get_connector("debox").validate(_GOOD_CREDS["debox"]) == "ShopBot"
    assert seen["url"].endswith("/openapi/bot/getMe")
    assert seen["headers"]["X-API-KEY"] == "appkey"
    assert {"nonce", "timestamp", "signature"} <= set(seen["headers"])
