"""Offline service contracts, magic-link writes and bridge lifecycle. Synthetic inputs only."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import tempfile
import threading
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from olano.config import channel_secrets
from olano.config.agent_config import AgentConfig
from olano.config.loader import load_agent_config, save_agent_config
from olano.magic_links import store
from olano.magic_links.adapters.channel_connect import ChannelConnectFlow
from olano.platforms import channel_setup as setup
from olano.platforms import whatsapp as wa
from olano.platforms.config import PlatformConfig
from olano.platforms.debox import DeBoxAdapter
from olano.platforms.dingtalk import DingTalkAdapter
from olano.platforms.feishu import FeishuAdapter
from olano.platforms.qqbot.adapter import QQAdapter
from olano.platforms.wecom import WeComAdapter
from olano.platforms.whatsapp_meta_api import WhatsAppMetaAPIAdapter
from olano.platforms.whatsapp_twilio import WhatsAppTwilioAdapter
from olano.runtime.server import _fold_credentials_into_extra
from olano.vault import resolver
from olano.vault.store import VaultStore

SID = "AC" + "a1" * 16
ACCOUNT = {"sid": SID, "status": "active"}
NUMBER = "+12025550130"
SENDER = {"sender_id": "whatsapp:" + NUMBER, "status": "ONLINE"}
META = {"access_token": "fake-meta-access", "phone_number_id": "123", "waba_id": "456"}
TWILIO = {"account_sid": SID, "auth_token": "fake-twilio-auth", "from_number": NUMBER}
PHONE = {"id": "123", "display_phone_number": NUMBER}
TENANT = {"code": 0, "tenant_access_token": "ephemeral"}
QQ = {"app_id": "1001", "client_secret": "fake-qq-secret"}
DING = {"client_id": "ding_test", "client_secret": "fake-ding-secret"}
WE = {"bot_id": "fixture-bot", "secret": "fake-wecom-secret"}
DEBOX = {"token": "fake-debox-key", "api_secret": "fake-debox-secret"}
BOT = {"ok": True, "success": True, "result": {"name": "Fixture", "user_id": "u1"}}


class ChannelAcceptance(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, OLANO_HOME=str(root), LIONCLAW_HOME=str(root)))
        self.vault = VaultStore.open("dummy-fixture", root / "fixture.db", use_keyring=False)
        self.enterContext(patch.object(resolver, "_vault_instance", self.vault))
        self.path = save_agent_config(AgentConfig(name="fixture"))
        self.flow = ChannelConnectFlow()
        self.link, _ = store.create(
            flow="channel-connect",
            requested_by={},
            notify={},
            ttl_minutes=15,
            pin=None,
            params={
                "agent": "fixture",
                "completed": {},
                "platforms": [c.platform for c in setup.all_connectors()],
            },
        )
        self.calls = []
        self.responses = []

        @asynccontextmanager
        async def request(method, url, **kw):
            self.calls.append((method, url, kw))
            if not self.responses:
                raise AssertionError("Unexpected HTTP request")
            reply = self.responses.pop(0)
            if isinstance(reply, Exception):
                raise reply
            status, data = reply
            yield SimpleNamespace(status=status, json=AsyncMock(return_value=data))

        self.enterContext(patch.object(aiohttp.ClientSession, "request", new=staticmethod(request)))

    async def save(self, platform, creds, *replies):
        self.responses = list(replies)
        await self.flow.submit(self.link, {"_action": "save", "platform": platform, **creds})
        self.assertFalse(self.responses)
        self.assertIn(platform, self.link.params["completed"])
        for field in setup.get_connector(platform).fields:
            if field.secret and creds.get(field.name):
                secret = creds[field.name]
                self.assertNotIn(secret, self.path.read_text())
                self.assertNotIn(secret, str(self.link.params))
                self.assertNotIn(secret, str(store.get(self.link.id)))
                self.assertNotIn(secret, str(self.flow.state(self.link)))
        return self.link.params["completed"][platform]

    async def refuse(self, platform, creds, *replies):
        before = self.path.read_bytes(), dict(self.link.params["completed"])
        with self.assertRaises(ValueError) as caught:
            await self.save(platform, creds, *replies)
        self.assertEqual(before, (self.path.read_bytes(), self.link.params["completed"]))
        self.assertFalse(self.responses)
        return str(caught.exception)

    def boot(self, kind):
        rows = [c.to_dict() for c in load_agent_config("fixture").channels]
        (row,) = [r for r in rows if r["type"] == "platform:" + kind]
        result = channel_secrets.hydrate_channel_credentials(row["type"], row, agent="fixture")
        self.assertTrue(result.ok)
        return PlatformConfig.from_dict(_fold_credentials_into_extra(kind, row))

    async def test_meta_verifies_membership_across_pages_without_following_raw_urls(self):
        first = {"data": [], "paging": {"next": "opaque", "cursors": {"after": "a+b"}}}
        creds = {**META, "app_secret": "fake-meta-signing"}
        await self.save(
            "whatsapp_meta_api", creds, (200, PHONE), (200, first), (200, {"data": [PHONE]})
        )
        one, two, three = self.calls
        self.assertIn("/123?", one[1])
        self.assertIn("/456/phone_numbers?", two[1])
        self.assertIn("after=a%2Bb", three[1])
        for method, url, kw in self.calls:
            self.assertEqual(method, "GET")
            self.assertTrue(url.startswith("https://graph.facebook.com/"))
            self.assertNotIn(creds["access_token"], url)
            self.assertNotIn(creds["app_secret"], url)
            proof = hmac.digest(b"fake-meta-signing", b"fake-meta-access", "sha256").hex()
            self.assertIn("&appsecret_proof=" + proof, url)
            self.assertEqual(kw["headers"], {"Authorization": "Bearer fake-meta-access"})
        cfg = self.boot("whatsapp_meta_api")
        adapter = WhatsAppMetaAPIAdapter(cfg, agent_name="fixture")
        self.assertEqual(adapter._access_token, creds["access_token"])
        self.assertEqual(adapter._app_secret, creds["app_secret"])
        extra = cfg.extra
        for k, value in creds.items():
            self.assertEqual(extra[k], value)

    async def test_meta_wrong_account_rejected(self):
        await self.refuse("whatsapp_meta_api", META, (200, PHONE), (200, {"data": [{"id": "9"}]}))

    async def test_meta_incomplete_number_or_error_no_echo(self):
        for data in (
            {},
            [],
            {"id": "321"},
            {"error": "oops"},
            {"error": {"message": "fake-meta-access"}},
        ):
            with self.subTest(data=data):
                msg = await self.refuse("whatsapp_meta_api", META, (200, data))
                self.assertNotIn("fake-meta-access", msg)
        await self.refuse("whatsapp_meta_api", {**META, "waba_id": "１２"})

    async def test_meta_key_only_and_unavailable_membership(self):
        await self.refuse("whatsapp_meta_api", META, (200, PHONE), (503, {}))
        await self.save("whatsapp_meta_api", META, (200, PHONE), (200, {"data": [PHONE]}))
        self.assertNotIn("app_secret", self.boot("whatsapp_meta_api").extra)
        self.assertTrue(all("appsecret_proof" not in call[1] for call in self.calls))

    async def test_twilio_checks_active_account_and_online_number_on_next_page(self):
        base = "https://messaging.twilio.com/v2/Channels/Senders"
        more = base + "?Channel=whatsapp&PageSize=50&PageToken=abc"
        first = {"senders": [], "meta": {"next_page_url": more}}
        await self.save(
            "whatsapp_twilio", TWILIO, (200, ACCOUNT), (200, first), (200, {"senders": [SENDER]})
        )
        self.assertEqual(self.calls[0][1], f"https://api.twilio.com/2010-04-01/Accounts/{SID}.json")
        self.assertTrue(self.calls[1][1].startswith(base + "?Channel=whatsapp"))
        self.assertEqual(self.calls[2][1], more)
        for method, _, kw in self.calls:
            self.assertEqual(method, "GET")
            self.assertEqual(kw["auth"], aiohttp.BasicAuth(SID, TWILIO["auth_token"]))
        adapter = WhatsAppTwilioAdapter(self.boot("whatsapp_twilio"), agent_name="fixture")
        self.assertEqual(adapter._auth_token, TWILIO["auth_token"])
        self.assertEqual(adapter._from_address, SENDER["sender_id"])

    async def test_twilio_refuses_inactive_mismatch_and_unavailable_senders(self):
        for data in ({}, {**ACCOUNT, "status": "suspended"}, {**ACCOUNT, "sid": "other"}):
            with self.subTest(data=data):
                await self.refuse("whatsapp_twilio", TWILIO, (200, data))
        for reply in (
            (200, {"senders": []}),
            (200, {"senders": [{**SENDER, "status": "OFFLINE"}]}),
            (200, {"senders": [], "meta": {"next_page_url": "https://example.invalid/page"}}),
            (429, {}),
        ):
            with self.subTest(reply=reply):
                count = len(self.calls)
                await self.refuse("whatsapp_twilio", TWILIO, (200, ACCOUNT), reply)
                self.assertEqual(len(self.calls), count + 2)

    async def test_twilio_local_format_and_sandbox_exception(self):
        await self.refuse("whatsapp_twilio", {**TWILIO, "account_sid": "AC" + "z" * 32})
        await self.refuse("whatsapp_twilio", {**TWILIO, "from_number": "+0123"})
        self.assertEqual(self.calls, [])
        await self.save(
            "whatsapp_twilio", {**TWILIO, "from_number": "+14155238886"}, (200, ACCOUNT)
        )
        self.assertEqual(len(self.calls), 1)

    async def test_lark_and_feishu_switch_cloud_and_preserve_policy(self):
        self.link.params["entries"] = {"lark": {"extra": {"allowed_users": ["test"]}}}
        for cloud, host in (
            ("lark", "open.larksuite.com"),
            ("feishu", "open.feishu.cn"),
            ("lark", "open.larksuite.com"),
        ):
            creds = {"app_id": "cli_" + cloud, "app_secret": "fake-private-" + cloud}
            await self.save(cloud, creds, (200, TENANT))
            method, url, kw = self.calls[-1]
            endpoint = f"https://{host}/open-apis/auth/v3/tenant_access_token/internal"
            self.assertEqual((method, url), ("POST", endpoint))
            self.assertEqual(kw["json"], creds)
            extra = self.boot("feishu").extra
            settings = FeishuAdapter._load_settings(extra, agent_name="fixture")
            self.assertEqual(settings.domain_name, cloud)
            self.assertEqual(settings.app_secret, creds["app_secret"])
            self.assertEqual(extra["allowed_users"], ["test"])
            self.assertEqual(extra["app_secret"], creds["app_secret"])
            self.assertEqual(list(self.link.params["completed"]), [cloud])
            self.assertNotIn("ephemeral", self.path.read_text())

    async def test_legacy_extra_secret_does_not_override_new_credentials(self):
        row = {"type": "platform:feishu", "extra": {"app_secret": "old", "domain": "lark"}}
        save_agent_config(AgentConfig(name="fixture", channels=[row]))
        creds = {"app_id": "cli_fixture", "app_secret": "new-private"}
        await self.save("feishu", creds, (200, TENANT))
        extra = self.boot("feishu").extra
        self.assertEqual((extra["domain"], extra["app_secret"]), ("feishu", "new-private"))

    async def test_regional_token_failures(self):
        for cloud in ("feishu", "lark"):
            creds = {"app_id": "cli_test", "app_secret": "bad-fixture"}
            for reply in (
                {"code": 9},
                {"code": 0},
                {**TENANT, "code": False},
                {**TENANT, "tenant_access_token": " "},
            ):
                with self.subTest(cloud=cloud, reply=reply):
                    await self.refuse(cloud, creds, (200, reply))

    async def test_dingtalk_internal_app_exchange_and_reload(self):
        await self.save("dingtalk", DING, (200, {"accessToken": "ephemeral", "expireIn": 7200}))
        method, url, kw = self.calls[-1]
        self.assertEqual(
            (method, url), ("POST", "https://api.dingtalk.com/v1.0/oauth2/accessToken")
        )
        self.assertEqual(kw["json"], {"appKey": "ding_test", "appSecret": "fake-ding-secret"})
        adapter = DingTalkAdapter(self.boot("dingtalk"), agent_name="fixture")
        self.assertEqual(adapter._client_secret, DING["client_secret"])
        self.assertEqual(adapter._client_id, DING["client_id"])

    async def test_dingtalk_failure_is_safe(self):
        for reply in (
            (200, {"access_token": "wrong"}),
            (200, {"accessToken": True}),
            (403, {}),
            (500, {}),
            TimeoutError("raw-transport"),
        ):
            with self.subTest(reply=reply):
                msg = await self.refuse("dingtalk", DING, reply)
                self.assertNotIn("raw-transport", msg)
                self.assertNotIn("fake-ding-secret", msg)

    async def test_qq_documented_host_for_both_form_and_refresh(self):
        token = {"access_token": "ephemeral", "expires_in": "7200"}
        await self.save("qqbot", QQ, (200, token))
        method, url, kw = self.calls[-1]
        self.assertEqual((method, url), ("POST", "https://api.bot.qq.com/app/getAppAccessToken"))
        self.assertEqual(kw["json"], {"appId": "1001", "clientSecret": "fake-qq-secret"})
        adapter = QQAdapter(self.boot("qqbot"), agent_name="fixture")
        response = MagicMock()
        response.json.return_value = token
        adapter._http_client = SimpleNamespace(post=AsyncMock(return_value=response))
        self.assertEqual(await adapter._ensure_token(), "ephemeral")
        call = adapter._http_client.post.await_args
        self.assertEqual((call.args[0], call.kwargs["json"]), (url, kw["json"]))
        response.json.return_value = {"url": "wss://gateway.invalid"}
        adapter._http_client.get = AsyncMock(return_value=response)
        self.assertEqual(await adapter._get_gateway_url(), "wss://gateway.invalid")
        request = adapter._http_client.get.await_args
        self.assertEqual(request.args[0], "https://api.bot.qq.com/gateway")
        self.assertEqual(request.kwargs["headers"]["Authorization"], "QQBot ephemeral")
        adapter._http_client.post.assert_awaited_once()

    async def test_qq_rejects_empty_or_malformed_tokens(self):
        for reply in ((401, {}), (200, {}), (200, {"access_token": ["wrong"]})):
            with self.subTest(reply=reply):
                await self.refuse("qqbot", QQ, reply)

    async def test_debox_get_me_key_only_and_with_signing(self):
        for creds in ({"token": DEBOX["token"]}, DEBOX):
            with (
                patch("olano.platforms.debox._secrets.randbelow", return_value=23456),
                patch("olano.platforms.debox.time", SimpleNamespace(time=lambda: 1800000000)),
            ):
                await self.save("debox", creds, (200, BOT))
            method, url, kw = self.calls[-1]
            self.assertEqual((method, url), ("POST", "https://open.debox.pro/openapi/bot/getMe"))
            headers = kw["headers"]
            self.assertEqual(headers["X-API-KEY"], DEBOX["token"])
            if "api_secret" in creds:
                # Fixed SDK vector for the legacy getMe request, not paid v2.
                self.assertEqual(headers["nonce"], "23456")
                self.assertEqual(headers["timestamp"], "1800000000")
                self.assertEqual(headers["signature"], "b244a4411554537be951143018196c1650912035")
                self.assertEqual(self.boot("debox").extra["api_secret"], creds["api_secret"])
            adapter = DeBoxAdapter(self.boot("debox"), agent_name="fixture")
            self.assertEqual(adapter._token, DEBOX["token"])
            self.assertEqual(adapter._transport, "polling")

    async def test_debox_refuses_invalid_result_and_throttling(self):
        for reply in (
            (200, {"ok": False}),
            (200, {"ok": "false"}),
            (200, {"ok": True}),
            (200, {"ok": True, "result": []}),
            (429, {}),
        ):
            with self.subTest(reply=reply):
                await self.refuse("debox", DEBOX, reply)

    async def test_wecom_deferred_save_and_finish(self):
        await self.refuse("wecom", {**WE, "secret": " "})
        await self.refuse("wecom", {**WE, "secret": "${vault:OTHER}"})
        detail = await self.save("wecom", WE)
        self.assertEqual(self.calls, [])
        self.assertIn("saved", detail)
        result = await self.flow.submit(self.link, {"_action": "finish"})
        self.assertNotIn("is connected", result["result"])
        self.assertEqual(self.boot("wecom").extra["secret"], WE["secret"])

    async def test_wecom_subscribe_ignores_unrelated_ack_and_refuses_nonzero(self):
        await self.save("wecom", WE)
        for code in (0, 40014):
            adapter = WeComAdapter(self.boot("wecom"), agent_name="fixture")
            socket = MagicMock()
            socket.closed = False

            def frame(rid, error):
                data = json.dumps({"headers": {"req_id": rid}, "errcode": error})
                return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=data)

            socket.receive = AsyncMock(side_effect=[frame("other", 0), frame("test", code)])
            session = SimpleNamespace(ws_connect=AsyncMock(return_value=socket))
            with (
                patch.object(aiohttp, "ClientSession", return_value=session),
                patch.object(adapter, "_new_req_id", return_value="test"),
                patch.object(adapter, "_send_json", new_callable=AsyncMock) as send,
            ):
                if code:
                    with self.assertRaises(RuntimeError):
                        await adapter._open_connection()
                else:
                    await adapter._open_connection()
            self.assertEqual(
                session.ws_connect.await_args.args[0], "wss://openws.work.weixin.qq.com"
            )
            payload = send.await_args.args[0]
            self.assertEqual(payload["cmd"], "aibot_subscribe")
            self.assertEqual(payload["headers"]["req_id"], "test")
            for k, v in WE.items():
                self.assertEqual(payload["body"][k], v)
            self.assertEqual(socket.receive.await_count, 2)

    async def test_wecom_requires_explicit_success_in_subscribe_ack(self):
        await self.save("wecom", WE)
        for payload in ({}, {"errcode": None}, {"errcode": False}, {"errcode": "0"}):
            with self.subTest(payload=payload):
                adapter = WeComAdapter(self.boot("wecom"), agent_name="fixture")
                session = SimpleNamespace(ws_connect=AsyncMock(return_value=MagicMock()))
                with (
                    patch.object(aiohttp, "ClientSession", return_value=session),
                    patch.object(adapter, "_send_json", new_callable=AsyncMock),
                    patch.object(adapter, "_wait_for_handshake", return_value=payload),
                    self.assertRaises(RuntimeError),
                ):
                    await adapter._open_connection()

    async def test_vault_locked_or_write_failed_no_plaintext_fallback(self):
        for vault in (None, MagicMock()):
            if vault is not None:
                vault.set.side_effect = RuntimeError("write failed")
            with (
                self.subTest(locked=vault is None),
                patch.object(channel_secrets, "_resolve_vault", return_value=vault),
            ):
                await self.refuse("wecom", WE)

    async def test_wrong_credentials_preserve_last_good_vault_and_configuration(self):
        await self.save("qqbot", QQ, (200, {"access_token": "ephemeral", "expires_in": 7200}))
        await self.refuse("qqbot", {**QQ, "client_secret": "wrong"}, (401, {}))
        self.assertEqual(self.boot("qqbot").extra["client_secret"], QQ["client_secret"])

    async def test_overrides_cannot_replace_validated_identity(self):
        self.link.params["entries"] = {
            "feishu": {
                "type": "platform:wecom",
                "extra": {"domain": "lark", "app_id": "other", "allowed_users": ["test"]},
            },
        }
        creds = {"app_id": "cli_fixture", "app_secret": "fake-private"}
        await self.save("feishu", creds, (200, TENANT))
        extra = self.boot("feishu").extra
        self.assertEqual(extra["app_id"], "cli_fixture")
        self.assertEqual(extra["domain"], "feishu")
        self.assertEqual(extra["allowed_users"], ["test"])

    async def test_qr_completion_persists_once_and_never_copies_a_pairing_code(self):
        self.link.params["active"] = "whatsapp"
        key = self.link.id + ":whatsapp"
        paired = setup.PairingState(status="done", identity="fixture", pair_code="private-code")
        with patch.dict(setup._PAIRINGS, {key: paired}):
            self.flow.state(self.link)
            self.flow.state(self.link)
        self.assertEqual(len(load_agent_config("fixture").channels), 1)
        self.assertNotIn("private-code", self.path.read_text())
        self.assertNotIn("private-code", str(store.get(self.link.id)))
        self.assertIn("whatsapp", self.link.params["completed"])

    async def test_credential_requests_do_not_follow_redirects(self):
        await self.refuse("qqbot", QQ, (307, {}))
        self.assertIs(self.calls[0][2].get("allow_redirects"), False)


class BridgeAcceptance(unittest.IsolatedAsyncioTestCase):
    """Run the real spawn helper against a fake process and a disposable session."""

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.session = root / "session"
        self.session.mkdir()
        self.creds = self.session / "creds.json"
        self.creds.write_text("{}")
        self.log = root / "bridge.log"
        self.log.write_text("previous: Logged out by WhatsApp.\n")
        script = root / "index.js"
        script.touch()
        self.connector = setup.WhatsAppConnector()
        self.connector.POLL_SECONDS = 0.001
        self.state = setup.PairingState(key="case", agent="fixture")
        self.enterContext(patch.dict(setup._PAIRINGS, {"case": self.state}))
        self.addCleanup(setup.clear_pairing, "case")
        self.enterContext(patch.object(wa, "check_whatsapp_requirements", return_value=True))
        self.enterContext(patch.object(wa, "bridge_dependencies_outdated", return_value=False))
        self.enterContext(patch.object(wa, "_kill_port_process"))
        self.enterContext(patch.object(wa, "bridge_environment", return_value={}))
        self.enterContext(patch.object(wa, "time", SimpleNamespace(sleep=lambda _: None)))
        self.enterContext(
            patch.object(wa.WhatsAppAdapter, "_default_bridge_script", return_value=script)
        )
        self.enterContext(
            patch.object(
                wa.WhatsAppAdapter, "resolve_runtime_layout", return_value=(3144, self.session)
            )
        )
        self.popen = self.enterContext(patch.object(wa.subprocess, "Popen"))
        self.health = self.enterContext(patch.object(self.connector, "_bridge_health"))
        self.health.return_value = None

    @staticmethod
    def process(exit_code):
        proc = MagicMock(returncode=exit_code)
        proc.poll.return_value = exit_code
        return proc

    async def run_pair(self):
        await asyncio.wait_for(self.connector._run(self.state), timeout=2)

    async def test_immediate_logout_recovers_and_finishes(self):
        replacement = self.process(None)

        def spawn(*args, **kwargs):
            if self.popen.call_count == 1:
                kwargs["stderr"].write("Logged out by WhatsApp.\n")
                return self.process(1)
            return replacement

        self.popen.side_effect = spawn
        self.health.side_effect = [
            None,
            None,
            {"status": "qr", "qr": "fresh"},
            {"status": "connected", "jid": "test"},
        ]
        await self.run_pair()
        self.assertEqual(self.popen.call_count, 2)
        self.assertEqual((self.state.status, self.state.identity), ("done", "test"))
        self.assertFalse(self.creds.exists())
        self.assertTrue(self.session.is_dir())
        self.assertFalse(self.state.qr_data or self.state.qr_image or self.state.pair_code)
        setup.clear_pairing("case")
        replacement.terminate.assert_called_once()

    async def test_delayed_logout_wipes_old_code_and_only_recovers_once(self):
        def spawn(*args, **kwargs):
            kwargs["stdout"].write("Logged out by WhatsApp.\n")
            proc = self.process(1)
            proc.poll.side_effect = [None, 1]
            return proc

        self.popen.side_effect = spawn
        self.state.pair_code = "STALE"
        self.state.qr_data = "old"
        self.state.qr_image = "old"
        await self.run_pair()
        self.assertEqual(self.popen.call_count, 2)
        self.assertEqual(self.state.status, "error")
        self.assertNotIn("STALE", str(self.state.public()))
        self.assertFalse(self.state.qr_data or self.state.qr_image)

    async def test_old_log_marker_does_not_clear_a_session_on_startup_crash(self):
        self.popen.return_value = self.process(1)
        await self.run_pair()
        self.assertEqual(self.popen.call_count, 1)
        self.assertTrue(self.creds.exists())
        self.assertEqual(self.state.status, "error")
        self.assertNotIn(str(self.log), self.state.detail)

    async def test_custom_session_directory_is_never_recursively_removed(self):
        self.state.extra_overrides = {"session_path": str(self.session)}

        def spawn(*args, **kwargs):
            kwargs["stdout"].write("Logged out by WhatsApp.\n")
            proc = self.process(1)
            proc.poll.side_effect = [None, 1]
            return proc

        self.popen.side_effect = spawn
        await self.run_pair()
        self.assertTrue(self.creds.exists())
        self.assertEqual(self.popen.call_count, 1)
        self.assertEqual(self.state.status, "error")

    async def test_pair_code_never_respawns_a_failed_or_absent_session(self):
        self.state.status = "error"
        self.state.detail = "Example failure"
        self.popen.return_value = self.process(None)
        with self.assertRaisesRegex(ValueError, "Example failure"):
            await self.connector.request_pair_code("case", "fixture", NUMBER)
        with self.assertRaisesRegex(ValueError, "still starting"):
            await self.connector.request_pair_code("absent", "fixture", NUMBER)
        self.popen.assert_not_called()

    async def test_code_response_and_bridge_failure_are_sanitized(self):
        self.health.return_value = {"status": "qr"}
        with patch.object(aiohttp.ClientSession, "post") as post:
            resp = post.return_value.__aenter__.return_value
            resp.status = 200
            resp.json.return_value = {"code": "A1B2C3D4"}
            await self.connector.request_pair_code("case", "fixture", NUMBER)
            self.assertEqual(self.state.pair_code, "A1B2C3D4")
            self.assertEqual(post.call_args.kwargs["json"], {"number": NUMBER[1:]})
            resp.status = 500
            resp.json.return_value = {"error": "127.0.0.1:3144 stack"}
            with self.assertRaisesRegex(ValueError, "still starting"):
                await self.connector.request_pair_code("case", "fixture", NUMBER)
            resp.status = 200
            resp.json.side_effect = ValueError("raw JSON error")
            with self.assertRaisesRegex(ValueError, "still starting"):
                await self.connector.request_pair_code("case", "fixture", NUMBER)

    async def test_reused_live_bridge_is_never_spawned_or_stopped(self):
        self.health.return_value = {"status": "connected", "jid": "test"}
        await self.run_pair()
        self.assertEqual(self.state.status, "done")
        self.popen.assert_not_called()
        self.assertIsNone(self.state.cleanup)
        self.assertTrue(self.creds.exists())

    async def test_cancel_during_spawn_reaps_late_result(self):
        started, release = threading.Event(), threading.Event()
        proc = self.process(None)

        def spawn(*args, **kwargs):
            started.set()
            release.wait(timeout=2)
            return proc

        self.popen.side_effect = spawn
        task = asyncio.create_task(self.connector._run(self.state))
        self.state.task = task
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 1))
            setup.clear_pairing("case")
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        for _ in range(100):
            if proc.terminate.called:
                break
            await asyncio.sleep(0.01)
        proc.terminate.assert_called_once()

    async def test_timeout_reaps_owned_process(self):
        self.connector.PAIR_TIMEOUT_SECONDS = 0
        proc = self.process(None)
        self.popen.return_value = proc
        await self.run_pair()
        self.assertEqual(self.state.status, "error")
        proc.terminate.assert_called_once()
        self.assertTrue(self.creds.exists())
