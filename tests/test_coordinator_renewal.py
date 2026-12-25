"""Offline test of the coordinator's renewal policy (retry, reauth, confirmation).

Needs Home Assistant importable. Uber's replies and the renewal itself are faked.

Run: python3 tests/test_coordinator_renewal.py
"""
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from homeassistant.exceptions import ConfigEntryAuthFailed  # noqa: E402
from homeassistant.helpers.update_coordinator import UpdateFailed  # noqa: E402
from custom_components.uber_eats import coordinator as co  # noqa: E402
from custom_components.uber_eats.session_refresh import RefreshResult  # noqa: E402

GOOD = (200, {"status": "success", "data": {"orders": []}})
DEAD = (200, {"status": "failure", "data": {"message": "NO_USER_UUID"}})
CHALLENGE = (403, {})
RENEWED = RefreshResult("sid=NEW; uev2.id.session=S-NEW", "sid=A2; csid=C2", path="/login-redirect/")
LOGIN_PAGE = RefreshResult(None, "sid=A1; csid=C-ROTATED", error="login page")


class FakeResponse:
    def __init__(self, status, body):
        self.status, self.body, self.cookies = status, body, {}
        self.headers = {"cf-mitigated": "challenge"} if status == 403 else {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, **kwargs):
        return self.body


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        if url.startswith(co.ENDPOINT + "?"):
            return FakeResponse(*world.replies.pop(0))
        return FakeResponse(200, {"data": {}})


class World:
    """One config entry, scripted replies, and a clock."""

    def __init__(self, auth_cookie="sid=A1; csid=C1"):
        self.now = datetime.now(timezone.utc)
        self.replies, self.renewals, self.aborted = [], [], []
        flows = [{"flow_id": "reauth"}]
        self.entry = SimpleNamespace(
            data={"auth_cookie": auth_cookie},
            async_get_active_flows=lambda hass, sources: flows,
        )
        self.hass = SimpleNamespace(
            config=SimpleNamespace(latitude=0, longitude=0),
            config_entries=SimpleNamespace(
                async_get_entry=lambda entry_id: self.entry,
                async_update_entry=lambda entry, data: setattr(entry, "data", data),
                flow=SimpleNamespace(async_abort=self.aborted.append),
            ),
        )
        self.start()

    def start(self):
        """A new coordinator, as after a restart."""
        self.coordinator = co.UberEatsCoordinator(
            self.hass, "e", "OLD", "S-OLD", "Me", "UTC", "sid=OLD", self.entry.data["auth_cookie"]
        )
        self.coordinator._process_tts_events = lambda data: None

    async def poll(self, *replies, renewal=None):
        self.replies = list(replies)
        self.renewals = [renewal] if renewal else []
        try:
            await self.coordinator._async_update_data()
            outcome = "ok"
        except UpdateFailed:
            outcome = "retry"
        except ConfigEntryAuthFailed:
            outcome = "reauth"
        assert not self.replies and not self.renewals, "a scripted reply or renewal was not used"
        return outcome

    @property
    def last(self):
        return self.entry.data.get("last_session_renewal")


async def fake_refresh(eats_cookie, auth_cookie, headers):
    return world.renewals.pop(0)


async def main():
    global world
    co.DataUpdateCoordinator.__init__ = lambda self, hass, *args, **kwargs: None
    co.aiohttp = SimpleNamespace(ClientSession=FakeSession)
    co.async_refresh_session = fake_refresh
    co.dt_util = SimpleNamespace(
        utcnow=lambda: world.now, now=lambda: world.now, parse_datetime=co.dt_util.parse_datetime
    )
    half_hour = timedelta(minutes=31)
    world = None

    world = World()
    assert await world.poll(GOOD) == "ok" and world.last is None
    print("ok: a healthy poll records nothing")

    assert await world.poll(DEAD, GOOD, renewal=RENEWED) == "ok"
    assert world.last["ok"] and world.last["path"] == "/login-redirect/" and world.aborted == ["reauth"]
    assert world.entry.data["sid"] == "NEW" and world.entry.data["auth_cookie"] == RENEWED.auth_cookie
    print("ok: renewal confirmed by an accepted fetch")

    world = World()
    assert await world.poll(DEAD, CHALLENGE, renewal=RENEWED) == "ok"
    assert world.last is None and not world.aborted, world.last
    assert world.entry.data["sid"] == "NEW"
    assert await world.poll(GOOD) == "ok" and world.last["ok"] and world.aborted
    print("ok: a Cloudflare page does not confirm a renewal, the next good poll does")

    world = World()
    assert await world.poll(DEAD, DEAD, renewal=RENEWED) == "retry"
    assert world.last["failures"] == 1 and "rejected" in world.last["error"]
    print("ok: a rejected new session counts as a failure")

    world = World()
    for attempt in range(1, 6):
        assert await world.poll(DEAD, renewal=LOGIN_PAGE) == "retry"
        assert world.last["failures"] == attempt
        assert world.entry.data["auth_cookie"] == LOGIN_PAGE.auth_cookie
        assert await world.poll(DEAD) == "retry"  # inside the 30 minutes: no attempt
        world.start()
        assert await world.poll(DEAD) == "retry"  # a restart keeps streak and limiter
        world.now += half_hour
    assert await world.poll(DEAD, renewal=LOGIN_PAGE) == "reauth"
    print("ok: reauth after six failures, across restarts")

    world.start()  # the user pasted new cookies: the entry reloads
    assert await world.poll(GOOD) == "ok" and world.last["failures"] == 0 and world.aborted
    world.now += half_hour
    assert await world.poll(DEAD, renewal=LOGIN_PAGE) == "retry"
    print("ok: an accepted session ends the streak")

    world = World(auth_cookie=None)
    assert await world.poll(DEAD) == "reauth"
    print("ok: without auth.uber.com cookies an expired session asks for reauth")


if __name__ == "__main__":
    asyncio.run(main())
