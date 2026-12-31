"""Offline tests for the OnStar integration (GM is mocked)."""

from __future__ import annotations

import base64
from datetime import timedelta
import json
import re
import time
from unittest.mock import patch
from urllib.parse import parse_qs, parse_qsl, urlparse

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.onstar import api
from custom_components.onstar.const import (
    CONF_BRAND,
    CONF_DEVICE_ID,
    CONF_GM_TOKEN,
    CONF_MS_TOKENS,
    CONF_VIN,
    DOMAIN,
)

VIN = "1G1FZ6S0XL4100001"


def jwt(claims: dict) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

    return f"{b64({'alg': 'none'})}.{b64(claims)}.sig"


GM_TOKEN = {"access_token": jwt({"uid": "me@example.com", "vehs": [{"vin": VIN}]}), "expires_in": 1800}
MS_TOKEN = {
    "access_token": jwt({"email": "me@example.com"}),
    "refresh_token": "R" * 200,
    "expires_in": 3600,
}
DETAILS = {
    "vin": VIN,
    "metadata": {"metadata": {"make": "Chevrolet", "model": "Silverado", "year": "2023"}},
    "commands": {"vehicleCommands": [{"name": n} for n in ("start", "cancelStart", "lockDoor", "unlockDoor", "alert")]},
}
DIAG = {
    "status": "GOOD",
    "diagnostics": [
        {
            "name": "ODOMETER",
            "diagnosticElements": [
                {"name": "ODOMETER", "displayName": "Odometer", "value": "12345.6", "uom": "km"}
            ],
        },
        {
            "name": "TIRE_PRESSURE",
            "diagnosticElements": [
                {"name": "TIRE_PRESSURE_LF", "displayName": "Tire pressure left front", "value": "240", "uom": "kPa"},
                {"name": "TIRE_PRESSURE_STATUS", "displayName": "Tire pressure status", "value": None, "status": "GREEN", "uom": None},
            ],
        },
    ],
}
LOC = {"telemetry": {"data": {"position": {"lat": "28.5", "lng": "-81.4"}, "velocity": {"spdInKph": 0}, "session": {}}}}

S = api.SERVICE_URL


def _ignition(value: str, changed: str) -> dict:
    element = {"value": value, "cts": changed}
    return {"data": {"vehicle": {"vehicleStatus": {"commonElements": {"IGN_CYL": element}}}}}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture(autouse=True)
def fast_polling():
    with patch.object(api.OnStarClient, "__init__", _fast_init):
        yield


_orig_init = api.OnStarClient.__init__


def _fast_init(self, session, auth, vin, poll_interval=0, poll_timeout=5):
    _orig_init(self, session, auth, vin, poll_interval=0, poll_timeout=5)


def mock_gm(aioclient_mock, extra=None):
    aioclient_mock.post(api.TOKEN_URL, json=MS_TOKEN)
    aioclient_mock.post(api.GM_TOKEN_URL, json=GM_TOKEN)
    aioclient_mock.get(re.compile(r".*/vehicle-details/v1/.*"), json=DETAILS)
    aioclient_mock.get(re.compile(r".*/garage-assets/.*"), json={"vehicles": [{"vin": VIN, "year": 2023, "make": "Chevrolet", "model": "Silverado"}]})
    aioclient_mock.get(re.compile(r".*/healthstatus/.*"), json=DIAG)
    aioclient_mock.get(re.compile(r".*/digitaltwin/v1/vehicles/.*"), json=LOC)
    aioclient_mock.post(re.compile(r".*/digitaltwin/gql/.*"), json=_ignition("OFF", "2025-12-31T00:00:00Z"))
    aioclient_mock.post(re.compile(r".*/veh/cmd/v3/.*"), json={"requestId": "1", "requestTime": "2026-01-01T00:00:00Z", "status": "IN_PROGRESS", "url": f"{S}/veh/cmd/v3/status/1"})
    aioclient_mock.get(f"{S}/veh/cmd/v3/status/1", json={"requestId": "1", "requestTime": "2026-01-01T00:00:00Z", "status": "SUCCESS", "url": f"{S}/veh/cmd/v3/status/1"})


def test_parse_redirect():
    assert api.parse_redirect("msauth.com.gm.myChevrolet://auth?code=abc123&state=x") == "abc123"
    with pytest.raises(api.OnStarAuthError):
        api.parse_redirect("msauth.com.gm.myChevrolet://auth?error=access_denied&error_description=nope")
    assert api.parse_token_json(json.dumps(MS_TOKEN))["refresh_token"] == "R" * 200


async def test_browser_flow(hass: HomeAssistant, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "brand"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_BRAND: "cadillac"})
    assert result["type"] is FlowResultType.FORM
    auth_url = result["description_placeholders"]["auth_url"]
    assert "custlogin.gm.com" in auth_url
    with patch("custom_components.onstar.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": "msauth.com.gm.myCadillac://auth/?code=XYZ&state=s"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "2023 Chevrolet Silverado"
    assert result["data"][CONF_VIN] == VIN
    sent = [c for c in aioclient_mock.mock_calls if str(c[1]) == api.TOKEN_URL][0][2]
    assert sent["grant_type"] == "authorization_code" and sent["code"] == "XYZ" and sent["code_verifier"]

    # one coherent Cadillac identity from the sign-in link to the GM token
    cadillac = api.PROFILES["cadillac"]
    link = parse_qs(urlparse(auth_url).query)
    assert link["client_id"] == [cadillac.client_id] and sent["client_id"] == cadillac.client_id
    assert link["redirect_uri"] == ["msauth.com.gm.myCadillac://auth/"]
    assert sent["redirect_uri"] == "msauth.com.gm.myCadillac://auth/"
    assert link["bundleID"] == ["com.gm.myCadillac"]
    assert link["evar25"] == ["mobile_mycadillac_cadillac_us_app_launcher_sign_in_or_create_account"]
    exchange = [c for c in aioclient_mock.mock_calls if str(c[1]) == api.GM_TOKEN_URL][0]
    assert exchange[3]["appVersion"] == "myOwner-cadillac-ios-8.24.0-0"
    assert link["mobileDeviceId"] == [exchange[2]["device_id"]] == [result["data"][CONF_DEVICE_ID]]
    assert result["data"][CONF_BRAND] == "cadillac"


def _entry(hass) -> MockConfigEntry:
    now = int(time.time())
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=VIN,
        title="2023 Chevrolet Silverado",
        data={
            CONF_VIN: VIN,
            CONF_DEVICE_ID: "dev",
            CONF_MS_TOKENS: {**MS_TOKEN, "expires_at": now - 10},  # force refresh path
            CONF_GM_TOKEN: None,
        },
    )
    entry.add_to_hass(hass)
    return entry


async def test_setup_and_entities(hass: HomeAssistant, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    entry = _entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    states = {s.entity_id: s for s in hass.states.async_all()}
    odo = next(s for e, s in states.items() if e.endswith("odometer"))
    assert float(odo.state) == 12345.6 and odo.attributes["unit_of_measurement"] == "km"
    tire = next(s for e, s in states.items() if e.endswith("tire_pressure_left_front"))
    assert tire.attributes["unit_of_measurement"] == "kPa"
    status = next(s for e, s in states.items() if e.endswith("tire_pressure_status"))
    assert status.state == "GREEN"
    tracker = next(s for e, s in states.items() if e.startswith("device_tracker."))
    assert tracker.attributes["latitude"] == 28.5
    assert any(e.startswith("lock.") for e in states)
    assert not any(e.endswith("remote_start_run_time") for e in states)
    # tokens were refreshed and persisted
    assert entry.data[CONF_GM_TOKEN]["access_token"] == GM_TOKEN["access_token"]

    lock = next(e for e in states if e.startswith("lock."))
    await hass.services.async_call("lock", "lock", {"entity_id": lock}, blocking=True)
    assert hass.states.get(lock).state == "locked"
    assert any("/veh/cmd/v3/lock/" in str(c[1]) for c in aioclient_mock.mock_calls)


def _cmds(aioclient_mock, name):
    return [c for c in aioclient_mock.mock_calls if c[0] == "POST" and f"/veh/cmd/v3/{name}/" in str(c[1])]


@pytest.mark.parametrize(
    ("minutes", "starts", "cancel_after"),
    [
        (5, 1, 5),      # shorter than a cycle -> cancel at 5 min
        (15, 2, 15),    # extend at 8.5 min, cancel at 15
        (30, 2, None),  # capped at 18.5 min, car shuts itself off
        (10, 1, None),  # exactly one cycle
    ],
)
async def test_remote_start_run_time(hass, aioclient_mock, freezer, minutes, starts, cancel_after) -> None:
    mock_gm(aioclient_mock)
    entry = _entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(DOMAIN, "remote_start", {"minutes": minutes}, blocking=True)
    assert len(_cmds(aioclient_mock, "start")) == 1
    ends = next(s for s in hass.states.async_all() if s.entity_id.endswith("remote_start_ends"))
    assert ends.state not in ("unknown", "unavailable")

    for _ in range(0, 21 * 60, 30):
        freezer.tick(timedelta(seconds=30))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()

    assert len(_cmds(aioclient_mock, "start")) == starts
    assert len(_cmds(aioclient_mock, "cancelStart")) == (1 if cancel_after else 0)
    ends = next(s for s in hass.states.async_all() if s.entity_id.endswith("remote_start_ends"))
    assert ends.state == "unknown"


async def test_cancel_timing(hass, aioclient_mock, freezer) -> None:
    mock_gm(aioclient_mock)
    entry = _entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await hass.services.async_call(DOMAIN, "remote_start", {"minutes": 6}, blocking=True)
    freezer.tick(timedelta(minutes=5, seconds=50))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert not _cmds(aioclient_mock, "cancelStart")
    freezer.tick(timedelta(seconds=20))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(_cmds(aioclient_mock, "cancelStart")) == 1


async def test_auth_failure_starts_reauth(hass, aioclient_mock) -> None:
    aioclient_mock.post(api.TOKEN_URL, status=400, json={"error": "invalid_grant", "error_description": "AADB2C90080 expired"})
    entry = _entry(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is config_entries.ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


async def test_reauth_flow(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    entry = _entry(hass)  # signed in before brands existed
    hass.config_entries.async_update_entry(entry, title="2026 Cadillac Escalade IQ")
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": "brand"})
    assert result["data_schema"]({}) == {CONF_BRAND: "cadillac"}  # suggested from the title
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_BRAND: "cadillac"})
    with patch("custom_components.onstar.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": "msauth.com.gm.myCadillac://auth/?code=NEW"}
        )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.data[CONF_DEVICE_ID] == "dev"
    assert entry.data[CONF_BRAND] == "cadillac"


async def test_v1_fallback(hass, aioclient_mock) -> None:
    aioclient_mock.post(re.compile(r".*/veh/cmd/v3/.*"), status=400, json={"message": "Bad Request"})
    aioclient_mock.post(re.compile(r".*/api/v1/account/vehicles/.*/commands/lockDoor"),
                        json={"commandResponse": {"status": "success", "requestTime": "x"}})
    aioclient_mock.post(api.TOKEN_URL, json=MS_TOKEN)
    aioclient_mock.post(api.GM_TOKEN_URL, json=GM_TOKEN)
    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    auth = api.OnStarAuth(async_get_clientsession(hass), "dev", {**MS_TOKEN, "expires_at": 0})
    client = api.OnStarClient(async_get_clientsession(hass), auth, VIN)
    await client.lock()
    assert client._cmd_version == "v1"


def _location_response(source: str, age: float) -> dict:
    occurred = dt_util.utcnow() - timedelta(seconds=age)
    return {
        "telemetry": {
            **LOC["telemetry"],
            "occurredTs": occurred.isoformat(),
            "lastUpdateSrc": source,
            "lastUpdateId": "id-1",
        }
    }


def _replace_location(aioclient_mock, **response) -> None:
    calls = list(aioclient_mock.mock_calls)
    aioclient_mock.clear_requests()
    aioclient_mock.mock_calls.extend(calls)
    aioclient_mock.get(re.compile(r".*/digitaltwin/.*"), **response)
    mock_gm(aioclient_mock)


def _calls(aioclient_mock, part: str) -> list:
    return [c for c in aioclient_mock.mock_calls if part in str(c[1])]


async def _set_up(hass, **data) -> MockConfigEntry:
    entry = _entry(hass)
    if data:
        hass.config_entries.async_update_entry(entry, data={**entry.data, **data})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_existing_sign_in_keeps_its_app_and_refresh_request(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    await _set_up(hass)
    refresh = _calls(aioclient_mock, api.TOKEN_URL)[0][2]
    assert refresh == {
        "grant_type": "refresh_token",
        "client_id": api.PROFILES["chevrolet"].client_id,
        "refresh_token": "R" * 200,
    }


async def test_new_sign_in_repeats_scope_on_every_refresh(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    cadillac = api.PROFILES["cadillac"]
    tokens = {**MS_TOKEN, "expires_at": 0, "app_scope": cadillac.scope}
    entry = await _set_up(hass, **{CONF_BRAND: "cadillac", CONF_MS_TOKENS: tokens})
    refresh = _calls(aioclient_mock, api.TOKEN_URL)[0][2]
    assert refresh["client_id"] == cadillac.client_id and refresh["scope"] == cadillac.scope
    assert entry.data[CONF_MS_TOKENS]["app_scope"] == cadillac.scope


async def test_request_headers_match_the_app(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    entry = await _set_up(hass, **{CONF_BRAND: "cadillac"})
    await entry.runtime_data.client.lock()

    location = _calls(aioclient_mock, "/digitaltwin/")[0][3]
    assert set(location) == {
        "Accept", "Accept-Language", "appVersion", "locale", "User-Agent", "Authorization"
    }
    assert location["User-Agent"].startswith("myCadillac/8209 ")

    details = _calls(aioclient_mock, "/vehicle-details/")[0][3]
    assert details["app"] == "myCadillac" and details["app-version"] == "8.24.0"
    assert details["X-CLIENT-REGION"] == "NA" and details["channel"] == "MOBILE"

    command = _calls(aioclient_mock, "/veh/cmd/v3/lock/")[0][3]
    assert command["User-Agent"] == "myOwner App" and command["Push-Request"] == "allow"
    assert command["Content-Type"] == "application/json; charset=utf-8"


async def test_location_follows_the_car(hass, aioclient_mock, freezer) -> None:
    mock_gm(aioclient_mock)
    _replace_location(aioclient_mock, json=_location_response("HSVT", age=5))
    entry = await _set_up(hass)
    coordinator = entry.runtime_data.location
    assert coordinator.update_interval == timedelta(seconds=15)
    first = _calls(aioclient_mock, "/digitaltwin/")
    assert parse_qsl(first[0][1].query_string) == [
        ("sms", "false"), ("region", "na"), ("inContext", "true"), ("live", "0"),
    ]
    diagnostics_reads = len(_calls(aioclient_mock, "/healthstatus/"))

    # still streaming: read again soon, naming the fix we already have
    occurred = int(coordinator.fix.occurred_at.timestamp())
    freezer.tick(timedelta(seconds=16))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    second = _calls(aioclient_mock, "/digitaltwin/")
    assert len(second) == len(first) + 1
    assert parse_qsl(second[-1][1].query_string)[2:] == [
        ("inContext", "true"), ("live", "1"), ("prevSrc", "HSVT"),
        ("prevUTime", str(occurred)), ("prevUpdateId", "id-1"),
    ]
    assert len(_calls(aioclient_mock, "/healthstatus/")) == diagnostics_reads

    # parked: slow down
    _replace_location(aioclient_mock, json=_location_response("HSVT", age=600))
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=60)
    tracker = next(s for s in hass.states.async_all("device_tracker"))
    assert tracker.attributes["live"] is False and tracker.attributes["source"] == "HSVT"
    assert tracker.attributes["updated"]


async def test_location_backs_off_and_recovers(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    _replace_location(aioclient_mock, json=_location_response("HSVT", age=5))
    coordinator = (await _set_up(hass)).runtime_data.location

    _replace_location(aioclient_mock, status=500)
    await coordinator.async_refresh()
    assert coordinator.last_update_success and coordinator.update_interval == timedelta(seconds=30)

    _replace_location(aioclient_mock, status=429, headers={"Retry-After": "3000"})
    await coordinator.async_refresh()
    assert coordinator.last_update_success and coordinator.update_interval == timedelta(seconds=3000)

    _replace_location(aioclient_mock, status=429)
    for _ in range(3):
        await coordinator.async_refresh()
    assert not coordinator.last_update_success

    _replace_location(aioclient_mock, json=_location_response("HSVT", age=5))
    await coordinator.async_refresh()
    assert coordinator.last_update_success and coordinator.update_interval == timedelta(seconds=15)


async def test_location_failure_does_not_block_setup(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    _replace_location(aioclient_mock, status=500)
    await _set_up(hass)
    assert any(s.entity_id.endswith("odometer") for s in hass.states.async_all("sensor"))


@pytest.mark.parametrize("value", ["2026-12-28T18:15:09Z", "2026-12-28T18:15:09", 1798481709, 1798481709000, "1798481709000"])
def test_parse_time(value) -> None:
    assert api._parse_time(value).isoformat() == "2026-12-28T18:15:09+00:00"


def test_parse_time_rejects_junk() -> None:
    assert api._parse_time(None) is None and api._parse_time("soon") is None


def _body(call) -> dict:
    return json.loads(call[2]) if isinstance(call[2], str) else call[2]


def _attrs(hass) -> dict:
    return next(s for s in hass.states.async_all() if s.entity_id.endswith("remote_start_ends")).attributes


async def _advance(hass, freezer, seconds: int, step: int = 10) -> None:
    for _ in range(0, seconds, step):
        freezer.tick(timedelta(seconds=step))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()


def test_remote_start_features() -> None:
    details = {"vehicleMetaData": {"features": {"remoteStart": {"remoteStartTimer": 60, "extensionType": "CONTINUE"}}}}
    assert api.remote_start_features(details) == (60.0, "CONTINUE")
    assert api.remote_start_features({"data": [details]}) == (60.0, "CONTINUE")
    assert api.remote_start_features(DETAILS) == (None, None)


async def test_extend_and_cancel_send_the_apps_body(hass, aioclient_mock, freezer) -> None:
    mock_gm(aioclient_mock)
    await _set_up(hass)
    await hass.services.async_call(DOMAIN, "remote_start", {"minutes": 15}, blocking=True)
    await _advance(hass, freezer, 16 * 60, 30)
    first, second = _cmds(aioclient_mock, "start")
    assert _body(first) == {}
    assert _body(second) == {"startRequest": {"delay": 0}}
    assert _body(_cmds(aioclient_mock, "cancelStart")[0]) == {"startRequest": {"delay": 0}}


async def test_run_time_comes_from_the_vehicle(hass, aioclient_mock, freezer) -> None:
    mock_gm(aioclient_mock)
    features = {"features": {"remoteStart": {"remoteStartTimer": 60, "extensionType": "NOT_SUPPORTED"}}}
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if "vehicle-details" not in str(m._url)]
    aioclient_mock.get(re.compile(r".*/vehicle-details/v1/.*"), json={**DETAILS, "vehicleMetaData": features})
    await _set_up(hass)
    assert _attrs(hass)["minutes_per_start"] == 60
    assert _attrs(hass)["max_minutes"] == 60

    await hass.services.async_call(DOMAIN, "remote_start", {"minutes": 90}, blocking=True)
    await _advance(hass, freezer, 20 * 60, 60)
    assert _attrs(hass)["running"] is True
    assert len(_cmds(aioclient_mock, "start")) == 1
    assert not _cmds(aioclient_mock, "cancelStart")


async def test_ignition_off_ends_the_run(hass, aioclient_mock, freezer) -> None:
    mock_gm(aioclient_mock)
    await _set_up(hass)
    await hass.services.async_call(DOMAIN, "remote_start", {"minutes": 10}, blocking=True)
    await _advance(hass, freezer, 30)
    assert _attrs(hass)["running"] is True
    assert _attrs(hass)["ignition"] == "OFF"

    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if "gql" not in str(m._url)]
    later = (dt_util.utcnow() + timedelta(seconds=5)).isoformat()
    aioclient_mock.post(re.compile(r".*/digitaltwin/gql/.*"), json=_ignition("OFF", later))
    await _advance(hass, freezer, 20)
    assert _attrs(hass)["running"] is False


async def test_failed_command_is_an_error(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if "/status/1" not in str(m._url)]
    aioclient_mock.get(f"{S}/veh/cmd/v3/status/1", json={"requestId": "1", "status": "FAILURE"})
    await _set_up(hass)
    with pytest.raises(Exception, match="command failed"):
        await hass.services.async_call(DOMAIN, "remote_start", {"minutes": 10}, blocking=True)
    assert _attrs(hass)["running"] is False
    assert "command failed" in _attrs(hass)["last_error"]


@pytest.mark.parametrize(("fahrenheit", "sent"), [(72, 22), (73, 22.5), (60, 16), (90, 31)])
def test_gm_celsius(fahrenheit, sent) -> None:
    assert api.gm_celsius(fahrenheit) == sent


async def test_entitled_vehicle_starts_with_a_cabin_temperature(hass, aioclient_mock, freezer) -> None:
    mock_gm(aioclient_mock)
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if "vehicle-details" not in str(m._url)]
    device = {"id": VIN, "permissions": ["LOCK", "EV_PRECONDITION_CABIN_TEMP"], "disabledPermissions": []}
    commands = {**DETAILS["commands"], "permissions": {"devicePermissions": [device]}}
    entitled = {**DETAILS, "commands": commands}
    aioclient_mock.get(re.compile(r".*/vehicle-details/v1/.*"), json=entitled)
    hass.config.units = US_CUSTOMARY_SYSTEM
    await _set_up(hass)
    assert _attrs(hass)["sends_cabin_temperature"] is True

    await hass.services.async_call(DOMAIN, "remote_start", {"minutes": 10}, blocking=True)
    assert _body(_cmds(aioclient_mock, "start")[0]) == {"cabinTemperature": 22}

    number = next(s.entity_id for s in hass.states.async_all() if s.entity_id.endswith("remote_start_temperature"))
    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 75}, blocking=True)
    assert _body(_cmds(aioclient_mock, "start")[1]) == {"cabinTemperature": 23.5}


async def test_other_vehicles_start_without_a_body(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    await _set_up(hass)
    assert _attrs(hass)["sends_cabin_temperature"] is False
    await hass.services.async_call(DOMAIN, "remote_start", {"minutes": 10}, blocking=True)
    assert _body(_cmds(aioclient_mock, "start")[0]) == {}
    assert not [s for s in hass.states.async_all() if s.entity_id.endswith("remote_start_temperature")]


async def test_a_start_without_minutes_runs_the_vehicles_full_time(hass, aioclient_mock, freezer) -> None:
    mock_gm(aioclient_mock)
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if "vehicle-details" not in str(m._url)]
    features = {"features": {"remoteStart": {"remoteStartTimer": 60, "extensionType": "NOT_SUPPORTED"}}}
    aioclient_mock.get(re.compile(r".*/vehicle-details/v1/.*"), json={**DETAILS, "vehicleMetaData": features})
    await _set_up(hass)
    await hass.services.async_call(DOMAIN, "remote_start", {}, blocking=True)
    await _advance(hass, freezer, 59 * 60, 60)
    assert _attrs(hass)["running"] is True
    await _advance(hass, freezer, 2 * 60, 60)
    assert _attrs(hass)["running"] is False
    assert len(_cmds(aioclient_mock, "start")) == 1
    assert not _cmds(aioclient_mock, "cancelStart")


def test_cabin_temperature_entitlement_is_per_vehicle_and_must_be_granted() -> None:
    def details(device: dict) -> dict:
        return {"commands": {"permissions": {"devicePermissions": [device]}}}

    granted = {"id": VIN, "permissions": ["PRECONDITION_CABIN_TEMP"]}
    assert api.cabin_temperature_entitled(details(granted), VIN)
    assert not api.cabin_temperature_entitled(details({**granted, "id": "OTHERVIN"}), VIN)
    disabled = {"id": VIN, "permissions": [], "disabledPermissions": [{"code": "EV_PRECONDITION_CABIN_TEMP", "reason": "X"}]}
    assert not api.cabin_temperature_entitled(details(disabled), VIN)
    assert not api.cabin_temperature_entitled(DETAILS, VIN)


async def test_diagnostics_download_hides_the_vin(hass, aioclient_mock) -> None:
    from custom_components.onstar.diagnostics import async_get_config_entry_diagnostics

    mock_gm(aioclient_mock)
    entry = await _set_up(hass)
    await hass.services.async_call(DOMAIN, "remote_start", {"minutes": 10}, blocking=True)
    dump = await async_get_config_entry_diagnostics(hass, entry)
    assert dump["last_command_replies"]["start"]["reply"]["status"] == "SUCCESS"
    assert dump["details"]["commands"]["vehicleCommands"]
    assert VIN not in json.dumps(dump, default=str)


async def test_start_reply_shows_what_the_car_reported(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if "status/1" not in str(m._url)]
    payload = {"cabinPreconditioningStatus": "ACTIVE", "estimatedCabinTemperature": 12.5}
    done = {"requestId": "1", "completionTime": "2026-01-01T00:00:05Z", "status": "SUCCESS", "payload": payload}
    aioclient_mock.get(f"{S}/veh/cmd/v3/status/1", json=done)
    await _set_up(hass)
    await hass.services.async_call(DOMAIN, "remote_start", {}, blocking=True)
    assert _attrs(hass)["cabin_preconditioning"] == "ACTIVE"
    assert _attrs(hass)["cabin_temperature_at_start_c"] == 12.5
    await hass.services.async_call(DOMAIN, "cancel_remote_start", {}, blocking=True)
    assert _attrs(hass)["cabin_preconditioning"] is None


async def test_cancel_refused_because_the_car_is_driven_ends_the_run(hass, aioclient_mock) -> None:
    mock_gm(aioclient_mock)
    await _set_up(hass)
    await hass.services.async_call(DOMAIN, "remote_start", {}, blocking=True)
    assert _attrs(hass)["running"] is True
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if "status/1" not in str(m._url)]
    error = {"code": "ONS-211", "internalDescription": "The Vehicle is not in Park or Neutral state"}
    aioclient_mock.get(f"{S}/veh/cmd/v3/status/1", json={"requestId": "1", "status": "FAILURE", "error": error})
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "cancel_remote_start", {}, blocking=True)
    assert _attrs(hass)["running"] is False
    assert "not in Park" in _attrs(hass)["last_error"]


def _car(remote: str, cabin: str) -> dict:
    when = "2099-01-01T00:00:00Z"
    diagnostics = {
        "REMOTE_START_STATUS": {"value": remote, "cts": when},
        "CABIN_PRECONDITIONING_REQUEST": {"value": cabin, "cts": when},
    }
    return {"data": {"vehicle": {"vehicleStatus": {"diagnostics": diagnostics, "ev": {}}}}}


def _car_says(aioclient_mock, remote: str, cabin: str) -> None:
    aioclient_mock._mocks = [m for m in aioclient_mock._mocks if "digitaltwin/gql" not in str(m._url)]
    aioclient_mock.post(re.compile(r".*/digitaltwin/gql/.*"), json=_car(remote, cabin))


async def test_a_start_made_elsewhere_shows_and_clears(hass, aioclient_mock, freezer) -> None:
    mock_gm(aioclient_mock)
    await _set_up(hass)
    assert _attrs(hass)["running"] is False

    _car_says(aioclient_mock, "TRUE", "ACTIVE")
    await _advance(hass, freezer, 16 * 60, 30)
    assert _attrs(hass)["running"] is True
    assert _attrs(hass)["started_elsewhere"] is True
    assert not _cmds(aioclient_mock, "start")

    _car_says(aioclient_mock, "FALSE", "INACTIVE")
    await _advance(hass, freezer, 3 * 60, 30)
    assert _attrs(hass)["running"] is False
    assert not _cmds(aioclient_mock, "cancelStart")
