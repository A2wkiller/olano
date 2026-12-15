"""The magic-link WhatsApp pairing notices a bridge that exits after it started.

A session WhatsApp revoked (the device was unlinked on the phone) makes the
bridge log "Logged out by WhatsApp" and exit a few seconds after spawn, past
the spawn path's own 1.5 s check. The pairing poll used to see only "nothing
answers", so the page stayed on "Starting WhatsApp…" with no code for ten
minutes, and "Get pairing code" surfaced a raw connection-refused error.
"""

from __future__ import annotations

import asyncio

import pytest

from olano.platforms import channel_setup
from olano.platforms.channel_setup import WhatsAppConnector, pairing_state
from olano.platforms.whatsapp import WhatsAppAdapter


class _Proc:
    def __init__(self, returncode=None):
        self.returncode = returncode
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True


@pytest.fixture
def layout(monkeypatch, tmp_path):
    session = tmp_path / "wa" / "session"
    session.mkdir(parents=True)
    (session / "creds.json").write_text("{}")
    monkeypatch.setattr(
        WhatsAppAdapter, "resolve_runtime_layout", classmethod(lambda cls, a, e: (3144, session))
    )
    monkeypatch.setattr(WhatsAppConnector, "POLL_SECONDS", 0.01)
    channel_setup._PAIRINGS.clear()
    yield session
    for key in list(channel_setup._PAIRINGS):
        channel_setup.clear_pairing(key)


async def _settle(key: str, want: set[str], tries: int = 300):
    for _ in range(tries):
        state = pairing_state(key)
        if state is not None and state.status in want:
            return state
        await asyncio.sleep(0.01)
    raise AssertionError(f"pairing never reached {want}: {pairing_state(key)}")


async def test_logged_out_session_is_cleared_and_a_fresh_qr_arrives(monkeypatch, layout):
    log = layout.parent / "bridge.log"
    log.write_text("an older run: Logged out by WhatsApp\n")  # before this spawn: ignored
    spawns: list[_Proc] = []

    def spawn(cls, agent, extra):
        if not spawns:
            with open(log, "a") as fh:
                fh.write("Logged out by WhatsApp. Delete the session dir and re-pair.\n")
            proc = _Proc(returncode=1)  # exits right after the spawn check
        else:
            proc = _Proc()
        spawns.append(proc)
        return 3144, proc, log

    async def health(port):
        if len(spawns) >= 2:
            return {"status": "qr", "qr": "2@fresh"}
        return None

    monkeypatch.setattr(WhatsAppAdapter, "spawn_pairing_bridge", classmethod(spawn))
    monkeypatch.setattr(WhatsAppConnector, "_bridge_health", staticmethod(health))

    await WhatsAppConnector().start_pairing("k1", "andrew", {})
    state = await _settle("k1", {"qr", "error"})

    assert state.status == "qr" and state.qr_data == "2@fresh"
    assert len(spawns) == 2
    assert not (layout / "creds.json").exists()  # the revoked session is gone
    assert layout.is_dir()


async def test_a_bridge_that_dies_for_another_reason_is_reported(monkeypatch, layout):
    log = layout.parent / "bridge.log"
    log.write_text("")
    spawns: list[_Proc] = []

    def spawn(cls, agent, extra):
        with open(log, "a") as fh:
            fh.write("Fatal during connect: boom\n")
        spawns.append(_Proc(returncode=1))
        return 3144, spawns[-1], log

    async def health(port):
        return None

    monkeypatch.setattr(WhatsAppAdapter, "spawn_pairing_bridge", classmethod(spawn))
    monkeypatch.setattr(WhatsAppConnector, "_bridge_health", staticmethod(health))

    await WhatsAppConnector().start_pairing("k2", "andrew", {})
    state = await _settle("k2", {"error"})

    assert "could not be started" in state.detail
    assert len(spawns) == 1
    assert (layout / "creds.json").exists()  # never wiped without the logout marker


async def test_a_second_logout_does_not_loop(monkeypatch, layout):
    log = layout.parent / "bridge.log"
    log.write_text("")
    spawns: list[_Proc] = []

    def spawn(cls, agent, extra):
        with open(log, "a") as fh:
            fh.write("Logged out by WhatsApp.\n")
        spawns.append(_Proc(returncode=1))
        return 3144, spawns[-1], log

    async def health(port):
        return None

    monkeypatch.setattr(WhatsAppAdapter, "spawn_pairing_bridge", classmethod(spawn))
    monkeypatch.setattr(WhatsAppConnector, "_bridge_health", staticmethod(health))

    await WhatsAppConnector().start_pairing("k3", "andrew", {})
    state = await _settle("k3", {"error"})
    assert len(spawns) == 2 and state.status == "error"


async def test_pair_code_before_the_bridge_answers_says_wait(monkeypatch, layout):
    log = layout.parent / "bridge.log"

    def spawn(cls, agent, extra):
        return 3144, _Proc(), log

    async def health(port):
        return None

    monkeypatch.setattr(WhatsAppAdapter, "spawn_pairing_bridge", classmethod(spawn))
    monkeypatch.setattr(WhatsAppConnector, "_bridge_health", staticmethod(health))

    with pytest.raises(ValueError) as err:
        await WhatsAppConnector().request_pair_code("k4", "andrew", "+65 8123 4567")
    assert str(err.value) == WhatsAppConnector.NOT_READY
    assert "127.0.0.1" not in str(err.value)
