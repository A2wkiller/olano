"""Channel connectors — how a messenger gets wired to an agent, as data + code.

The registry behind the ``channel-connect`` handshake flow (and any future
setup surface): one :class:`ChannelConnector` per messenger describing how a
non-technical person connects it —

- **token** connectors (Telegram, Discord, Slack, …): which credential fields
  to show, how to *live-validate* them against the platform's API (so the page
  can say "✓ connected as @HerShopBot" before anything is saved), and how to
  build the ``agent.json5`` channel entry. Secrets placed in the entry are
  absorbed into the vault by the validated admin write path
  (``admin/agents.py:_vault_channel_secrets``) — they never persist in the file.
- **qr** connectors (WhatsApp, WeChat/Weixin): a background *pairing session*
  the page polls — it drives the existing pairing machinery (the Baileys bridge
  for WhatsApp, ``weixin.qr_login_events`` for WeChat) and exposes the current
  QR + status synchronously for the handshake flow's poll path.

Adding a messenger = subclassing :class:`ChannelConnector` (fields, a live
``validate``) and calling :func:`register_connector`. The handshake flow, page,
and mint surfaces pick it up automatically. Not offered on purpose: Signal and
SMS need server-side setup (a signal-cli daemon, Twilio environment variables),
which a person holding a link cannot do, and the OpenAI-compatible API is not a
messenger.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

logger = logging.getLogger(__name__)

# ── field + connector model ──────────────────────────────────────────────────


@dataclass(frozen=True)
class ConnectorField:
    """One credential input on a token connector's form."""

    name: str
    label: str
    secret: bool = True
    placeholder: str = ""
    help: str = ""
    #: False for a field the connector works without (the page says "optional").
    required: bool = True
    #: True when the value belongs under the entry's ``extra`` (where a platform
    #: adapter reads its plain settings). Secrets with a canonical vault key
    #: (``config/channel_secrets.py``) stay at the top level instead: that is
    #: where the save path finds them to move them into the vault.
    extra: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label if self.required else f"{self.label} (optional)",
            "secret": self.secret,
            "required": self.required,
            "placeholder": self.placeholder,
            "help": self.help,
            "options": [],
            "multiline": False,
            "value": "",
        }


class ChannelConnector:
    """Base class — one per messenger. Subclass and :func:`register_connector`."""

    #: Registry key and the page's identifier ("telegram", "whatsapp", …).
    platform: str = ""
    #: Human label ("Telegram").
    label: str = ""
    #: The ``agent.json5`` channel ``type`` this connector produces.
    channel_type: str = ""
    #: "token" (credential form) or "qr" (pairing session).
    mode: str = "token"
    #: Shown on the page — where the credential comes from, in plain words.
    instructions: str = ""
    #: Credential inputs (token mode only).
    fields: tuple[ConnectorField, ...] = ()
    #: ``extra`` keys this connector always writes (Lark is Feishu's adapter
    #: with ``domain: lark``).
    preset_extra: dict[str, Any] = {}
    #: False for a connector whose credentials cannot be checked before the
    #: agent restarts; the page then says "saved", never "connected as".
    verifies: bool = True

    async def validate(self, creds: dict[str, str]) -> str:
        """Live-check *creds* against the platform. Returns a human identity
        ("@HerShopBot") for the success message. Raises ``ValueError`` with a
        user-safe message on refusal. Token mode only."""
        raise ValueError(f"{self.label} does not take a credential form.")

    def build_entry(self, creds: dict[str, str], identity: str = "") -> dict[str, Any]:
        """The ``agent.json5`` channel entry to persist. Secret values may be
        included literally — the admin write path vaults them. *identity* is
        the paired account (QR mode) for connectors that must pin it into the
        entry; token connectors ignore it."""
        entry: dict[str, Any] = {"type": self.channel_type}
        extra: dict[str, Any] = dict(self.preset_extra)
        for f in self.fields:
            value = str(creds.get(f.name) or "").strip()
            if not value:
                continue
            if f.extra:
                extra[f.name] = value
            else:
                entry[f.name] = value
        if extra:
            entry["extra"] = extra
        return entry

    def public_fields(self) -> list[dict[str, Any]]:
        return [f.public() for f in self.fields]

    async def start_pairing(self, key: str, agent: str, extra: dict[str, Any]) -> None:
        """Begin a pairing session writing into :func:`pairing_state` under
        *key*. QR mode only. Must be idempotent per key."""
        raise ValueError(f"{self.label} does not use QR pairing.")

    def public(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "label": self.label,
            "mode": self.mode,
            "channel_type": self.channel_type,
        }


_CONNECTORS: dict[str, ChannelConnector] = {}


def register_connector(connector: ChannelConnector) -> ChannelConnector:
    if not connector.platform:
        raise ValueError("channel connector must declare a platform key")
    _CONNECTORS[connector.platform] = connector
    return connector


def get_connector(platform: str) -> ChannelConnector | None:
    return _CONNECTORS.get(str(platform or "").strip().lower())


def all_connectors() -> list[ChannelConnector]:
    return [_CONNECTORS[k] for k in sorted(_CONNECTORS)]


# ── pairing sessions (qr mode) ───────────────────────────────────────────────


@dataclass
class PairingState:
    """Live state of one QR pairing session, readable synchronously."""

    status: str = "starting"  # starting | qr | waiting | done | error
    qr_data: str = ""
    qr_image: str = ""  # SVG data URI, "" when no encoder is available
    pair_code: str = ""  # phone-number pairing code (WhatsApp), when requested
    detail: str = ""
    identity: str = ""  # paired account (jid / account id) once done
    updated_at: float = field(default_factory=time.time)
    task: asyncio.Task | None = None
    cleanup: Any = None  # optional callable run on clear (kill spawned bridge)
    key: str = ""  # the _PAIRINGS key this state is stored under
    agent: str = ""  # the agent being paired
    extra_overrides: dict[str, Any] = field(default_factory=dict)  # channel entry overrides
    bridge_proc: Any = None  # the bridge process this session spawned, if any
    bridge_log: Any = None  # its log file (Path)
    bridge_log_offset: int = 0  # log size before the spawn: what follows is this run's
    session_reset: bool = False  # True once a logged-out session was cleared and respawned

    def touch(self) -> None:
        self.updated_at = time.time()

    def public(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "qr_data": self.qr_data,
            "qr_image": self.qr_image,
            "pair_code": self.pair_code,
            "detail": self.detail,
            "identity": self.identity,
        }


_PAIRINGS: dict[str, PairingState] = {}

#: A finished/errored session older than this is restartable.
_PAIRING_STALE_SECONDS = 15 * 60


def pairing_state(key: str) -> PairingState | None:
    return _PAIRINGS.get(key)


def clear_pairing(key: str) -> None:
    state = _PAIRINGS.pop(key, None)
    if state is None:
        return
    if state.task is not None and not state.task.done():
        state.task.cancel()
    if callable(state.cleanup):
        with contextlib.suppress(Exception):
            state.cleanup()


def _begin(key: str) -> PairingState | None:
    """Claim *key* for a new session, or return None when one is live."""
    existing = _PAIRINGS.get(key)
    if existing is not None:
        alive = existing.task is not None and not existing.task.done()
        fresh = (time.time() - existing.updated_at) < _PAIRING_STALE_SECONDS
        if alive or (existing.status in ("done",) and fresh):
            return None
        clear_pairing(key)
    state = PairingState(key=key)
    _PAIRINGS[key] = state
    return state


def qr_svg_data_uri(data: str) -> str:
    """Encode *data* as an SVG QR data URI. Returns "" when segno is missing —
    the page then shows the copyable text form instead."""
    if not data:
        return ""
    try:
        import segno

        return str(segno.make(data, error="m").svg_data_uri(scale=4, border=1))
    except Exception:  # pragma: no cover - encoder optional by design
        return ""


# ── token connectors ─────────────────────────────────────────────────────────


async def _http_json(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
    json_body: dict[str, Any] | None = None,
    form: dict[str, str] | None = None,
    basic_auth: tuple[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    import aiohttp

    auth = aiohttp.BasicAuth(*basic_auth) if basic_auth else None
    async with aiohttp.ClientSession() as session:
        async with session.request(
            method,
            url,
            headers=headers,
            json=json_body,
            data=form,
            auth=auth,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            try:
                body = await resp.json(content_type=None)
            except Exception:
                body = {}
            return resp.status, body if isinstance(body, dict) else {}


async def _check(service: str, method: str, url: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
    """:func:`_http_json`, with a failure to reach *service* said in plain
    words. Without it a timeout reached the page as a raw client exception."""
    try:
        status, body = await _http_json(method, url, **kwargs)
    except Exception as exc:
        logger.warning("channel connect: could not reach %s: %s", service, type(exc).__name__)
        raise ValueError(
            f"Could not reach {service} to check these details. Nothing was saved; "
            "try again in a moment."
        ) from exc
    if status in (408, 429) or status >= 500:
        raise ValueError(
            f"{service} is temporarily unavailable. Nothing was saved. Try again later."
        )
    return status, body


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _need(creds: dict[str, str], name: str, message: str) -> str:
    value = str(creds.get(name) or "").strip()
    if not value:
        raise ValueError(message)
    return value


class TelegramConnector(ChannelConnector):
    platform = "telegram"
    label = "Telegram"
    channel_type = "platform:telegram"
    mode = "token"
    instructions = (
        "In Telegram, message @BotFather, send /newbot, and copy the token it "
        "gives you (it looks like 123456789:AA…). Paste it below."
    )
    fields = (
        ConnectorField(
            name="token",
            label="Bot token",
            placeholder="123456789:AA…",
            help="From @BotFather. Stored encrypted in the vault.",
        ),
    )

    async def validate(self, creds: dict[str, str]) -> str:
        token = str(creds.get("token") or "").strip()
        if not token or ":" not in token:
            raise ValueError("That doesn't look like a Telegram bot token (123456789:AA…).")
        status, body = await _http_json("GET", f"https://api.telegram.org/bot{token}/getMe")
        if status == 401 or not body.get("ok"):
            raise ValueError("Telegram rejected that token. Copy it again from @BotFather.")
        username = str((body.get("result") or {}).get("username") or "your bot")
        return f"@{username}"


class DiscordConnector(ChannelConnector):
    platform = "discord"
    label = "Discord"
    channel_type = "platform:discord"
    mode = "token"
    instructions = (
        "In the Discord Developer Portal, open your application → Bot → Reset "
        "Token, and paste the token below."
    )
    fields = (
        ConnectorField(
            name="token",
            label="Bot token",
            placeholder="Paste the bot token",
            help="From the Discord Developer Portal. Stored encrypted in the vault.",
        ),
    )

    async def validate(self, creds: dict[str, str]) -> str:
        token = str(creds.get("token") or "").strip()
        if not token:
            raise ValueError("Paste the Discord bot token.")
        status, body = await _http_json(
            "GET",
            "https://discord.com/api/v10/users/@me",
            headers={"Authorization": f"Bot {token}"},
        )
        if status == 401:
            raise ValueError("Discord rejected that token. Reset and copy it again.")
        return str(body.get("username") or "your bot")


class SlackConnector(ChannelConnector):
    platform = "slack"
    label = "Slack"
    channel_type = "platform:slack"
    mode = "token"
    instructions = (
        "From your Slack app (api.slack.com/apps): the Bot User OAuth Token "
        "(xoxb-…) under OAuth & Permissions, and the App-Level Token (xapp-…) "
        "with connections:write under Basic Information → App-Level Tokens."
    )
    fields = (
        ConnectorField(
            name="bot_token",
            label="Bot token (xoxb-…)",
            placeholder="xoxb-…",
            help="OAuth & Permissions → Bot User OAuth Token.",
        ),
        ConnectorField(
            name="app_token",
            label="App-level token (xapp-…)",
            placeholder="xapp-…",
            help="Basic Information → App-Level Tokens (scope connections:write).",
        ),
    )

    async def validate(self, creds: dict[str, str]) -> str:
        bot_token = str(creds.get("bot_token") or "").strip()
        app_token = str(creds.get("app_token") or "").strip()
        if not bot_token.startswith("xoxb-"):
            raise ValueError("The bot token should start with xoxb-…")
        if not app_token.startswith("xapp-"):
            raise ValueError("The app-level token should start with xapp-…")
        status, body = await _http_json(
            "POST",
            "https://slack.com/api/auth.test",
            headers={"Authorization": f"Bearer {bot_token}"},
        )
        if status != 200 or not body.get("ok"):
            raise ValueError("Slack rejected the bot token (auth.test failed).")
        who = str(body.get("user") or "your app")
        team = str(body.get("team") or "")
        return f"{who} in {team}" if team else who


class WhatsAppMetaConnector(ChannelConnector):
    """WhatsApp Business on Meta's own Cloud API (``platforms/whatsapp_meta_api.py``).

    Nothing is pasted into Meta afterwards: the adapter points the number's
    webhooks at this agent when it connects."""

    platform = "whatsapp_meta_api"
    label = "WhatsApp Business (Meta Cloud API)"
    channel_type = "platform:whatsapp_meta_api"
    mode = "token"
    instructions = (
        "For a WhatsApp Business number set up in Meta's developer tools. In the "
        "Meta App Dashboard (developers.facebook.com/apps) open your app, then "
        "WhatsApp, API Setup: the two IDs are listed there. Use a system user "
        "token from Business settings and check its expiration setting. The "
        "temporary token on the setup page expires after 24 hours."
    )
    fields = (
        ConnectorField(
            name="access_token",
            label="Access token",
            placeholder="EAA…",
            help=(
                "A system user token with the whatsapp_business_messaging and "
                "whatsapp_business_management permissions. Stored encrypted in the vault."
            ),
        ),
        ConnectorField(
            name="phone_number_id",
            label="Phone number ID",
            secret=False,
            extra=True,
            placeholder="106540352242922",
            help=(
                "The long number shown under your WhatsApp number as Phone number "
                "ID. It is not the phone number itself."
            ),
        ),
        ConnectorField(
            name="waba_id",
            label="WhatsApp Business Account ID",
            secret=False,
            extra=True,
            placeholder="102290129340398",
            help="Digits only. Listed on the same API Setup page.",
        ),
        ConnectorField(
            name="app_secret",
            label="App secret",
            required=False,
            placeholder="Paste the app secret",
            help=(
                "Meta App Dashboard, App settings, Basic, App secret. Without it "
                "the agent can send but receives nothing. Stored encrypted in the vault."
            ),
        ),
    )

    async def validate(self, creds: dict[str, str]) -> str:
        from olano.platforms.whatsapp_meta_graph import (
            DEFAULT_GRAPH_VERSION,
            GRAPH_BASE,
            appsecret_proof,
        )

        token = _need(creds, "access_token", "Paste the access token.")
        number_id = _need(creds, "phone_number_id", "Enter the phone number ID.")
        waba_id = _need(creds, "waba_id", "Enter the WhatsApp Business Account ID.")
        if not re.fullmatch(r"[0-9]+", number_id):
            raise ValueError(
                "The phone number ID is digits only (it is not the phone number itself)."
            )
        if not re.fullmatch(r"[0-9]+", waba_id):
            raise ValueError("The WhatsApp Business Account ID is digits only.")
        base = f"{GRAPH_BASE}/{DEFAULT_GRAPH_VERSION}"
        secret = _text(creds.get("app_secret"))
        proof = f"&appsecret_proof={appsecret_proof(token, secret)}" if secret else ""
        headers = {"Authorization": f"Bearer {token}"}
        status, body = await _check(
            "Meta",
            "GET",
            f"{base}/{number_id}?fields=id,display_phone_number,verified_name{proof}",
            headers=headers,
        )
        identity = _text(body.get("display_phone_number")) or _text(body.get("verified_name"))
        if status != 200 or "error" in body or body.get("id") != number_id or not identity:
            raise ValueError("Meta could not verify that access token and phone number ID.")

        # Reading a phone alone proves nothing about the supplied WABA. Rebuild
        # the next request from its cursor so the bearer stays on Graph.
        edge = f"{base}/{waba_id}/phone_numbers?fields=id&limit=100{proof}"
        url = edge
        for _ in range(10):
            status, page = await _check("Meta", "GET", url, headers=headers)
            rows = page.get("data")
            if status != 200 or "error" in page or not isinstance(rows, list):
                break
            if any(isinstance(row, dict) and row.get("id") == number_id for row in rows):
                return identity
            paging = page.get("paging")
            if not isinstance(paging, dict) or not paging.get("next"):
                break
            cursors = paging.get("cursors")
            after = _text(cursors.get("after")) if isinstance(cursors, dict) else ""
            if not after:
                break
            url = f"{edge}&after={quote(after, safe='')}"
        raise ValueError(
            "Meta could not confirm this phone on that WhatsApp Business Account. "
            "Check both IDs and the token's access to the account."
        )


class WhatsAppTwilioConnector(ChannelConnector):
    """WhatsApp Business through Twilio (``platforms/whatsapp_twilio.py``). The
    adapter registers the runtime's own address with Twilio when it connects."""

    platform = "whatsapp_twilio"
    label = "WhatsApp Business (Twilio)"
    channel_type = "platform:whatsapp_twilio"
    mode = "token"
    instructions = (
        "For a WhatsApp number registered as a sender in Twilio. The Account SID "
        "and Auth Token are on the Twilio Console home page (console.twilio.com), "
        "in the Account Info panel. The number is one of the account's WhatsApp "
        "senders (Messaging, Senders, WhatsApp senders)."
    )
    fields = (
        ConnectorField(
            name="account_sid",
            label="Account SID",
            secret=False,
            extra=True,
            placeholder="ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
            help="Starts with AC, followed by 32 hexadecimal characters.",
        ),
        ConnectorField(
            name="auth_token",
            label="Auth token",
            placeholder="Paste the Auth Token",
            help="Click Show next to Auth Token and copy it. Stored encrypted in the vault.",
        ),
        ConnectorField(
            name="from_number",
            label="WhatsApp number",
            secret=False,
            extra=True,
            placeholder="+14155238886",
            help="The sender number with its country code, e.g. +14155550123.",
        ),
    )

    async def validate(self, creds: dict[str, str]) -> str:
        from olano.platforms.sms import TWILIO_API_BASE
        from olano.platforms.twilio_content import SENDERS_API
        from olano.platforms.whatsapp_twilio import SANDBOX_ADDRESSES, normalize_whatsapp_address

        sid = _need(creds, "account_sid", "Enter the Account SID.")
        token = _need(creds, "auth_token", "Paste the Auth Token.")
        number = _need(creds, "from_number", "Enter the WhatsApp number.")
        if not re.fullmatch(r"AC[0-9a-fA-F]{32}", sid):
            raise ValueError(
                "The Account SID starts with AC followed by 32 hexadecimal characters."
            )
        address = normalize_whatsapp_address(number)
        if not re.fullmatch(r"whatsapp:[+][1-9][0-9]{1,14}", address):
            raise ValueError("Enter the WhatsApp number with its country code, e.g. +14155550123.")
        status, body = await _check(
            "Twilio", "GET", f"{TWILIO_API_BASE}/{sid}.json", basic_auth=(sid, token)
        )
        if status in (401, 403, 404):
            raise ValueError(
                "Twilio did not accept that Account SID and Auth Token. Copy both "
                "again from the Twilio Console home page."
            )
        if status != 200:
            raise ValueError(f"Twilio could not check the account right now (HTTP {status}).")
        if body.get("sid") != sid or body.get("status") != "active":
            raise ValueError("Twilio did not confirm an active account for that SID.")
        if address in SANDBOX_ADDRESSES:
            return number  # Shared sandbox numbers are absent from the sender list.

        url = f"{SENDERS_API}?Channel=whatsapp&PageSize=50"
        for _ in range(10):
            status, page = await _check("Twilio", "GET", url, basic_auth=(sid, token))
            senders = page.get("senders")
            if status != 200 or not isinstance(senders, list):
                break
            for sender in senders:
                if isinstance(sender, dict) and sender.get("sender_id") == address:
                    if sender.get("status") != "ONLINE":
                        raise ValueError("This WhatsApp sender is not online in Twilio.")
                    return number
            meta = page.get("meta")
            url = _text(meta.get("next_page_url")) if isinstance(meta, dict) else ""
            if not url.startswith(SENDERS_API + "?"):
                break
        raise ValueError("Twilio could not confirm that WhatsApp sender on this account.")


class FeishuConnector(ChannelConnector):
    platform = "feishu"
    label = "Feishu"
    channel_type = "platform:feishu"
    mode = "token"
    #: Which cloud the app lives in; the adapter reads ``extra.domain``.
    preset_extra = {"domain": "feishu"}
    api_base = "https://open.feishu.cn"
    console = "the Feishu Open Platform (open.feishu.cn/app)"
    instructions = (
        "In the Feishu Open Platform (open.feishu.cn/app) open your custom app, "
        "then Credentials & Basic Info, and copy the App ID and App Secret."
    )
    fields = (
        ConnectorField(
            name="app_id",
            label="App ID",
            secret=False,
            extra=True,
            placeholder="cli_…",
            help="Starts with cli_. Only one agent can use a given app.",
        ),
        ConnectorField(
            name="app_secret",
            label="App Secret",
            placeholder="Paste the App Secret",
            help="From the same Credentials & Basic Info page.",
        ),
    )

    async def validate(self, creds: dict[str, str]) -> str:
        app_id = _need(creds, "app_id", "Enter the App ID.")
        secret = _need(creds, "app_secret", "Paste the App Secret.")
        status, body = await _check(
            self.label,
            "POST",
            f"{self.api_base}/open-apis/auth/v3/tenant_access_token/internal",
            json_body={"app_id": app_id, "app_secret": secret},
        )
        code = body.get("code")
        if (
            status != 200
            or isinstance(code, bool)
            or code != 0
            or not _text(body.get("tenant_access_token"))
        ):
            raise ValueError(
                f"{self.label} did not accept that App ID and App Secret. Copy both "
                f"again from {self.console}."
            )
        return app_id


class LarkConnector(FeishuConnector):
    """Lark is the Feishu adapter pointed at the international cloud, so it
    writes the same channel type: connecting one replaces the other."""

    platform = "lark"
    label = "Lark"
    api_base = "https://open.larksuite.com"
    console = "the Lark Developer Console (open.larksuite.com/app)"
    preset_extra = {"domain": "lark"}
    instructions = (
        "In the Lark Developer Console (open.larksuite.com/app) open your custom "
        "app, then Credentials & Basic Info, and copy the App ID and App Secret."
    )


class DingTalkConnector(ChannelConnector):
    platform = "dingtalk"
    label = "DingTalk"
    channel_type = "platform:dingtalk"
    mode = "token"
    instructions = (
        "In the DingTalk Open Platform (open-dev.dingtalk.com) open your app, "
        "then Credentials, and copy the Client ID (also called AppKey) and the "
        "Client Secret (AppSecret). No public address is needed."
    )
    fields = (
        ConnectorField(
            name="client_id",
            label="Client ID (AppKey)",
            secret=False,
            extra=True,
            placeholder="ding…",
            help="From your app's Credentials page.",
        ),
        ConnectorField(
            name="client_secret",
            label="Client Secret (AppSecret)",
            placeholder="Paste the Client Secret",
            help="From the same Credentials page.",
        ),
    )

    async def validate(self, creds: dict[str, str]) -> str:
        client_id = _need(creds, "client_id", "Enter the Client ID.")
        secret = _need(creds, "client_secret", "Paste the Client Secret.")
        status, body = await _check(
            "DingTalk",
            "POST",
            "https://api.dingtalk.com/v1.0/oauth2/accessToken",
            json_body={"appKey": client_id, "appSecret": secret},
        )
        if status != 200 or not _text(body.get("accessToken")):
            raise ValueError(
                "DingTalk did not accept that Client ID and Client Secret. Copy "
                "both again from your app's Credentials page."
            )
        return client_id


class QQBotConnector(ChannelConnector):
    platform = "qqbot"
    label = "QQ bot"
    channel_type = "platform:qqbot"
    mode = "token"
    instructions = (
        "In the QQ Open Platform (q.qq.com) open your bot in the developer "
        "console and copy its AppID and Client Secret."
    )
    fields = (
        ConnectorField(
            name="app_id",
            label="AppID",
            secret=False,
            extra=True,
            placeholder="102…",
            help="The bot's AppID from the developer console.",
        ),
        ConnectorField(
            name="client_secret",
            label="Client Secret",
            placeholder="Paste the Client Secret",
            help="From the same page. Stored encrypted in the vault.",
        ),
    )

    async def validate(self, creds: dict[str, str]) -> str:
        from olano.platforms.qqbot.constants import TOKEN_URL

        app_id = _need(creds, "app_id", "Enter the AppID.")
        secret = _need(creds, "client_secret", "Paste the Client Secret.")
        status, body = await _check(
            "QQ", "POST", TOKEN_URL, json_body={"appId": app_id, "clientSecret": secret}
        )
        if status != 200 or not _text(body.get("access_token")):
            raise ValueError(
                "QQ did not accept that AppID and Client Secret. Copy both again "
                "from the developer console."
            )
        return app_id


class DeBoxConnector(ChannelConnector):
    platform = "debox"
    label = "DeBox"
    channel_type = "platform:debox"
    mode = "token"
    instructions = (
        "In DeBox, open BotMother, then your bot's management page, Credentials, "
        "and copy the App Key (also called API Key). Never paste the bot's "
        "wallet private key anywhere: it is not used here."
    )
    fields = (
        ConnectorField(
            name="token",
            label="App Key",
            placeholder="Paste the App Key",
            help="The one key this connection needs. Stored encrypted in the vault.",
        ),
        ConnectorField(
            name="api_secret",
            label="App Secret",
            required=False,
            placeholder="Paste the App Secret",
            help="Optional. The bot identity check only verifies the App Key.",
        ),
    )

    async def validate(self, creds: dict[str, str]) -> str:
        from types import SimpleNamespace

        from olano.platforms.debox import _BOT_GET_ME, DEFAULT_API_BASE, DeBoxAdapter

        token = _need(creds, "token", "Paste the App Key.")
        api_secret = str(creds.get("api_secret") or "").strip()
        # The adapter's own request signing, so DeBox's scheme has one definition.
        # It reads only these two attributes.
        headers = DeBoxAdapter._auth_headers(
            SimpleNamespace(_token=token, _api_secret=api_secret)  # type: ignore[arg-type]
        )
        status, body = await _check(
            "DeBox", "POST", f"{DEFAULT_API_BASE}/openapi/{_BOT_GET_ME}", headers=headers
        )
        result = body.get("result")
        if (
            status != 200
            or body.get("ok") is not True
            or body.get("success") is False
            or not isinstance(result, dict)
            or not (_text(result.get("name")) or _text(result.get("user_id")))
        ):
            raise ValueError(
                "DeBox did not accept that App Key. Copy it again from BotMother, "
                "your bot's management page, Credentials."
            )
        return _text(result.get("name")) or _text(result.get("user_id"))


class WeComConnector(ChannelConnector):
    """WeCom's AI Bot signs in over a WebSocket handshake, so there is no
    request to check the pair with before the agent restarts."""

    platform = "wecom"
    label = "WeCom"
    channel_type = "platform:wecom"
    mode = "token"
    verifies = False
    instructions = (
        "For WeCom (Enterprise WeChat), not the personal WeChat app. In the WeCom "
        "admin console open your AI Bot and copy its Bot ID and Secret. They are "
        "checked when the agent restarts, right after you finish."
    )
    fields = (
        ConnectorField(
            name="bot_id",
            label="Bot ID",
            secret=False,
            extra=True,
            placeholder="Paste the Bot ID",
            help="Identifies which AI Bot this agent connects as.",
        ),
        ConnectorField(
            name="secret",
            label="Secret",
            placeholder="Paste the Secret",
            help="From the same page. Stored encrypted in the vault.",
        ),
    )

    async def validate(self, creds: dict[str, str]) -> str:
        _need(creds, "bot_id", "Enter the Bot ID.")
        _need(creds, "secret", "Paste the Secret.")
        return ""


# ── qr connectors ────────────────────────────────────────────────────────────


class WhatsAppConnector(ChannelConnector):
    platform = "whatsapp"
    label = "WhatsApp"
    channel_type = "platform:whatsapp"
    mode = "qr"
    instructions = (
        "On your phone: WhatsApp → Settings → Linked devices → Link a device, "
        "then scan the code. Or tap 'Link with phone number instead' and use "
        "the pairing code option below."
    )

    #: How long a pairing session keeps running without success.
    PAIR_TIMEOUT_SECONDS = 600

    #: Seconds between health polls while pairing.
    POLL_SECONDS = 2.0

    #: Shown when the bridge is not answering yet. Never the raw socket error.
    NOT_READY = "WhatsApp is still starting. Wait a few seconds and try again."

    #: What the bridge writes before it exits on a session WhatsApp revoked.
    LOGGED_OUT_MARKER = "Logged out by WhatsApp"

    async def start_pairing(self, key: str, agent: str, extra: dict[str, Any]) -> None:
        state = _begin(key)
        if state is None:
            return
        state.agent = agent
        state.extra_overrides = dict(extra or {})
        state.task = asyncio.create_task(self._run(state))

    async def request_pair_code(self, key: str, agent: str, number: str) -> str:
        """Ask the bridge for a phone-number pairing code (digits only)."""
        from olano.platforms.whatsapp import WhatsAppAdapter

        digits = "".join(ch for ch in str(number or "") if ch.isdigit())
        if len(digits) < 8:
            raise ValueError(
                "Enter the full phone number including the country code — digits only, "
                "e.g. 15551234567 (the + is not needed)."
            )
        state = pairing_state(key)
        if state is None or state.agent != agent:
            raise ValueError(self.NOT_READY)
        if state.status == "error":
            raise ValueError(state.detail or "WhatsApp could not be started.")
        if state.status == "done":
            raise ValueError("WhatsApp is already paired.")
        # Only the background poll owns the process. A phone request must never
        # spawn an untracked bridge, including during cancellation or recovery.
        port, _ = WhatsAppAdapter.resolve_runtime_layout(agent, state.extra_overrides)
        generation = state.bridge_proc
        health = await self._bridge_health(port)
        if not health or health.get("status") not in ("qr", "connecting"):
            raise ValueError(self.NOT_READY)
        import aiohttp

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    f"http://127.0.0.1:{port}/pair-code",
                    json={"number": digits},
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    body = await resp.json(content_type=None)
                    status = resp.status
        except Exception as exc:
            logger.warning("whatsapp pair-code (%s) failed: %s", key, type(exc).__name__)
            raise ValueError(self.NOT_READY) from exc
        if status == 409:
            raise ValueError("WhatsApp is already paired.")
        code = _text(body.get("code")) if isinstance(body, dict) else ""
        if (
            status != 200
            or not code
            or pairing_state(key) is not state
            or generation is not state.bridge_proc
            or state.status in ("error", "done")
        ):
            raise ValueError(self.NOT_READY)
        state.pair_code = code
        state.touch()
        return code

    @staticmethod
    def _forget_codes(state: PairingState) -> None:
        state.qr_data = state.qr_image = state.pair_code = ""

    async def _run(self, state: PairingState) -> None:
        try:
            await self._pair(state)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("whatsapp pairing (%s) failed: %s", state.key, type(exc).__name__)
            state.status = "error"
            state.detail = (
                str(exc) if isinstance(exc, ValueError) else "WhatsApp could not be started."
            )
            state.touch()
            if callable(state.cleanup):
                state.cleanup()
                state.cleanup = None
        finally:
            self._forget_codes(state)

    @staticmethod
    async def _bridge_health(port: int) -> dict[str, Any] | None:
        import aiohttp

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"http://127.0.0.1:{port}/health",
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=2),
                ) as resp:
                    if resp.status == 200:
                        body = await resp.json(content_type=None)
                        return body if isinstance(body, dict) else None
        except Exception:
            return None
        return None

    async def _spawn(self, state: PairingState) -> None:
        """Only the pairing task spawns. Record an early exit for the same poll logic."""
        from olano.platforms.whatsapp import BridgeStartupExit, WhatsAppAdapter

        agent, extra = state.agent, dict(state.extra_overrides)
        _, session_path = WhatsAppAdapter.resolve_runtime_layout(agent, extra)
        log_path = session_path.parent / "bridge.log"
        try:
            offset = log_path.stat().st_size
        except FileNotFoundError:
            offset = 0

        def _spawn_bridge() -> tuple[Any, Any]:
            try:
                _, process, path = WhatsAppAdapter.spawn_pairing_bridge(agent, extra)
                return process, path
            except BridgeStartupExit as exc:
                return exc.process, exc.log

        # Cancelling a to_thread await cannot stop Popen in the worker. Reap
        # its eventual result even when the link disappears during npm install.
        task = asyncio.create_task(asyncio.to_thread(_spawn_bridge))
        try:
            proc, log = await asyncio.shield(task)
        except asyncio.CancelledError:

            def _reap(finished: asyncio.Task) -> None:
                if not finished.cancelled():
                    with contextlib.suppress(Exception):
                        finished.result()[0].terminate()

            task.add_done_callback(_reap)
            raise
        except Exception as exc:
            raise ValueError(
                "WhatsApp could not be started. Ask the operator to check the bridge."
            ) from exc

        state.bridge_proc = proc
        state.bridge_log = log
        state.bridge_log_offset = offset

        def _kill() -> None:
            with contextlib.suppress(Exception):
                proc.terminate()

        state.cleanup = _kill

    @staticmethod
    def _log_since_spawn(state: PairingState) -> str:
        try:
            with open(state.bridge_log, "rb") as fh:
                fh.seek(state.bridge_log_offset)
                return fh.read().decode("utf-8", "replace")
        except Exception:
            return ""

    async def _recover_exited_bridge(self, state: PairingState) -> None:
        """The bridge this session spawned has exited. A session WhatsApp revoked
        (the device was unlinked on the phone) makes the bridge exit a few
        seconds after it starts, which used to leave the page on "Starting
        WhatsApp…" with no code until the link expired. Clear that session and
        start again, once; anything else is reported."""
        import shutil

        from olano.platforms.whatsapp import WhatsAppAdapter

        proc = state.bridge_proc
        logged_out = self.LOGGED_OUT_MARKER in self._log_since_spawn(state)
        if not logged_out or state.session_reset or getattr(proc, "returncode", None) != 1:
            raise ValueError(
                "WhatsApp could not be started on the server "
                f"(the bridge stopped with code {getattr(proc, 'returncode', '?')}). "
                "Open a fresh link to try again; if it keeps happening, ask the "
                "person who runs this deployment to check the WhatsApp bridge log."
            )
        _, session_path = WhatsAppAdapter.resolve_runtime_layout(state.agent, state.extra_overrides)
        if state.extra_overrides.get("session_path") is not None or session_path.is_symlink():
            raise ValueError("WhatsApp logged out. Ask the operator to check the custom session.")
        state.session_reset = True
        self._forget_codes(state)
        state.cleanup = None
        state.bridge_proc = None

        def _clear() -> None:
            if session_path.exists():
                shutil.rmtree(session_path)
            session_path.mkdir(parents=True, exist_ok=True)

        await asyncio.to_thread(_clear)
        logger.info("whatsapp pairing (%s): cleared a logged-out session, respawning", state.key)
        state.status = "waiting"
        state.detail = "The old WhatsApp link had expired. Preparing a new code…"
        state.touch()
        await self._spawn(state)

    async def _pair(self, state: PairingState) -> None:
        from olano.platforms.whatsapp import WhatsAppAdapter

        agent, extra = state.agent, dict(state.extra_overrides)
        port, _ = WhatsAppAdapter.resolve_runtime_layout(agent, extra)

        async def health() -> dict[str, Any] | None:
            return await self._bridge_health(port)

        # A running adapter belongs to the runtime. Only inspect or reset a
        # process started by this pairing, never one we merely discovered.
        if await health() is None:
            await self._spawn(state)

        deadline = time.monotonic() + self.PAIR_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            body = await health()
            if body is not None:
                status = str(body.get("status") or "")
                if status == "connected":
                    state.status = "done"
                    state.identity = str(body.get("jid") or "")
                    state.detail = "WhatsApp linked."
                    state.touch()
                    return
                if status == "qr":
                    qr = str(body.get("qr") or "")
                    if qr and qr != state.qr_data:
                        state.qr_data = qr
                        state.qr_image = qr_svg_data_uri(qr)
                    state.status = "qr"
                    state.detail = "Scan with WhatsApp → Linked devices."
                    state.touch()
                elif status == "logged_out":
                    if state.bridge_proc is None:
                        raise ValueError("WhatsApp logged out. Ask the operator to re-pair it.")
                    # The bridge reports logout just before exiting. Wait for
                    # the exit and log evidence before touching session data.
                    self._forget_codes(state)
                    state.status = "waiting"
                    state.detail = "Checking the WhatsApp session."
                    state.touch()
                else:
                    state.status = "waiting"
                    state.detail = "Starting WhatsApp…"
                    state.touch()
            if (
                (body is None or body.get("status") == "logged_out")
                and state.bridge_proc is not None
                and state.bridge_proc.poll() is not None
            ):
                await self._recover_exited_bridge(state)
            await asyncio.sleep(self.POLL_SECONDS)
        raise ValueError("Pairing timed out — open a fresh link to try again.")


class WeixinConnector(ChannelConnector):
    platform = "wechat"
    label = "WeChat"
    channel_type = "platform:weixin"
    mode = "qr"
    instructions = "Open WeChat on your phone, tap Scan (扫一扫), and scan the code."

    PAIR_TIMEOUT_SECONDS = 480

    def build_entry(self, creds: dict[str, str], identity: str = "") -> dict[str, Any]:
        """Pin the paired login into the entry. The QR credential store is
        server-global, so a blank entry would ride whatever login resolution
        picks — with several agents each linking their own WeChat account, the
        entry must say which one is THIS agent's (identity = the minted
        iLink account_id, set by the pairing session on confirm)."""
        entry = super().build_entry(creds, identity)
        if identity:
            entry["extra"] = {**(entry.get("extra") or {}), "bot_id": identity}
        return entry

    async def start_pairing(self, key: str, agent: str, extra: dict[str, Any]) -> None:
        state = _begin(key)
        if state is None:
            return
        state.agent = agent
        state.task = asyncio.create_task(self._run(state))

    async def _run(self, state: PairingState) -> None:
        try:
            from olano.config.home import get_olano_home
            from olano.platforms.weixin import check_weixin_requirements, qr_login_events

            if not check_weixin_requirements():
                raise ValueError("WeChat support needs the aiohttp and cryptography packages.")
            async for event in qr_login_events(
                str(get_olano_home()), timeout_seconds=self.PAIR_TIMEOUT_SECONDS
            ):
                kind = event.get("event")
                if kind == "qr":
                    qr = str(event.get("qr") or "")
                    state.qr_data = qr
                    state.qr_image = qr_svg_data_uri(qr)
                    state.status = "qr"
                    state.detail = "Scan with WeChat (扫一扫)."
                elif kind == "status":
                    if str(event.get("status")) == "scanned":
                        state.status = "waiting"
                        state.detail = "Scanned — confirm on your phone."
                elif kind == "confirmed":
                    # Credentials are persisted server-side by qr_login_events;
                    # the token never enters this state object.
                    state.status = "done"
                    state.identity = str(event.get("account_id") or "")
                    state.detail = "WeChat linked."
                elif kind == "error":
                    raise ValueError(str(event.get("reason") or "QR login failed."))
                state.touch()
        except asyncio.CancelledError:  # pragma: no cover - teardown
            raise
        except Exception as exc:
            logger.warning("weixin pairing (%s) failed: %s", state.key, exc)
            state.status = "error"
            state.detail = f"Pairing failed: {exc}"
            state.touch()


register_connector(TelegramConnector())
register_connector(DiscordConnector())
register_connector(SlackConnector())
register_connector(WhatsAppConnector())
register_connector(WeixinConnector())
register_connector(WhatsAppMetaConnector())
register_connector(WhatsAppTwilioConnector())
register_connector(FeishuConnector())
register_connector(LarkConnector())
register_connector(DingTalkConnector())
register_connector(QQBotConnector())
register_connector(DeBoxConnector())
register_connector(WeComConnector())
