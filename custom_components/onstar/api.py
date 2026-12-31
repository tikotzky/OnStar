"""Async client for GM's (unofficial) OnStar API.

Ported from BigThunderSR/OnStarJS (MIT). GM's automated login needs a stealth
browser to get past bot detection, so this client never performs a scripted
sign-in. The user signs in once in their own browser (PKCE authorization code
flow); after that this client only refreshes tokens:

    Microsoft B2C refresh token -> B2C access token -> GM API token (exchange)
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import aiohttp

_LOGGER = logging.getLogger(__name__)

# Everything the official app sends is taken from myCadillac 8.24.0 for iOS.
# --- App identity ----------------------------------------------------------
APP_VERSION = "8.24.0"
APP_BUILD = "8209"
B2C_TENANT = "https://gmb2cprod.onmicrosoft.com"


@dataclass(frozen=True)
class AppProfile:
    """One of GM's brand apps for iOS. Tokens only work with the app that got them."""

    brand: str
    app_name: str
    client_id: str

    @property
    def bundle_id(self) -> str:
        return f"com.gm.{self.app_name}"

    @property
    def redirect_uri(self) -> str:
        return f"msauth.{self.bundle_id}://auth/"

    @property
    def scope(self) -> str:
        return f"openid offline_access {B2C_TENANT}/{self.client_id}/Test.read"

    @property
    def version_header(self) -> str:
        return f"myOwner-{self.brand}-ios-{APP_VERSION}-0"

    @property
    def native_user_agent(self) -> str:
        """What iOS sends when the app doesn't set a User-Agent itself."""
        return f"{self.app_name}/{APP_BUILD} CFNetwork/3860.100.1 Darwin/25.0.0"

    @property
    def common_headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Accept-Language": LOCALE,
            "appVersion": self.version_header,
            "locale": LOCALE,
            "User-Agent": self.native_user_agent,
        }


LOCALE = "en-US"
PROFILES = {
    profile.brand: profile
    for profile in (
        AppProfile("buick", "myBuick", "eb39bf54-fdfe-46cb-8d6c-06dd8049b0a0"),
        AppProfile("cadillac", "myCadillac", "0276b681-5bc4-4b28-8aa8-cca5ddac99d8"),
        AppProfile("chevrolet", "myChevrolet", "3ff30506-d242-4bed-835b-422bf992622e"),
        AppProfile("gmc", "myGMC", "ce3bc224-cb92-4a2e-a8eb-62c39ee5e405"),
    )
}
# Sign-ins made before profiles existed, and pasted tokens, belong to this app.
DEFAULT_BRAND = "chevrolet"

# --- Microsoft B2C (GM customer login) ------------------------------------
B2C_BASE = (
    "https://custlogin.gm.com/gmb2cprod.onmicrosoft.com/"
    "b2c_1a_seamless_mobile_signuporsignin/oauth2/v2.0"
)
AUTHORIZE_URL = f"{B2C_BASE}/authorize"
TOKEN_URL = f"{B2C_BASE}/token"

# --- GM API ----------------------------------------------------------------
SERVICE_URL = "https://na-mobile-api.gm.com"
GM_TOKEN_URL = f"{SERVICE_URL}/sec/authz/v3/oauth/token"
GM_SCOPE = "onstar gmoc user_trailer user msso priv"
COMMAND_HEADERS = {
    "Content-Type": "application/json; charset=utf-8",
    "User-Agent": "myOwner App",
    "Push-Request": "allow",
}

LIVE_SOURCE = "hsvt"  # telemetry the car streams while it is being driven
LIVE_MAX_AGE = 60  # seconds

TOKEN_SKEW = 5 * 60  # refresh tokens this many seconds before they expire
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=45)


class OnStarError(Exception):
    """Base error."""


class OnStarAuthError(OnStarError):
    """Tokens are invalid; the user has to sign in again."""


class OnStarApiError(OnStarError):
    """The API returned an error."""

    def __init__(self, message: str, status: int | None = None, data: Any = None):
        super().__init__(message)
        self.status = status
        self.data = data


class OnStarRateLimited(OnStarApiError):
    """GM returned HTTP 429."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        data: Any = None,
        retry_after: float | None = None,
    ):
        super().__init__(message, status, data)
        self.retry_after = retry_after


class OnStarCommandFailed(OnStarApiError):
    """The vehicle reported the command as failed or it timed out."""


# --- helpers ---------------------------------------------------------------
def decode_jwt(token: str) -> dict[str, Any]:
    """Decode a JWT payload without verifying it (we only read claims)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError) as err:
        raise OnStarAuthError("Token is not a valid JWT") from err


def make_pkce() -> tuple[str, str]:
    """Return (code_verifier, code_challenge)."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def build_authorize_url(
    profile: AppProfile, code_challenge: str, state: str, device_id: str
) -> str:
    """URL the user opens in their own browser to sign in."""
    params = {
        "client_id": profile.client_id,
        "response_type": "code",
        "redirect_uri": profile.redirect_uri,
        "scope": profile.scope,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
        "brand": profile.brand,
        "ui_locales": LOCALE,
        "channel": "lightreg",
        "mode": "dark",
        "mobileDeviceId": device_id,
        "response-type": "code",
        "evar25": (
            f"mobile_{profile.app_name.lower()}_{profile.brand}_us"
            "_app_launcher_sign_in_or_create_account"
        ),
        "bundleID": profile.bundle_id,
        "prompt": "login",
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


def parse_redirect(text: str) -> str:
    """Pull the authorization code out of a pasted redirect URL (or bare code)."""
    text = text.strip().strip('"').strip("'")
    if "code=" not in text and "error" not in text and "://" not in text:
        if len(text) > 20:
            return text  # looks like a bare code
        raise OnStarAuthError("No authorization code found")
    query = urlparse(text).query or text.split("?", 1)[-1]
    params = parse_qs(query)
    if "error" in params:
        desc = params.get("error_description", params["error"])[0]
        raise OnStarAuthError(f"Sign-in returned an error: {desc}")
    if "code" not in params:
        raise OnStarAuthError("No authorization code found")
    return params["code"][0]


def parse_token_json(text: str) -> dict[str, Any]:
    """Accept a microsoft_tokens.json body or a bare refresh token."""
    text = text.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError as err:
            raise OnStarAuthError("Token JSON could not be parsed") from err
        if not data.get("refresh_token") and not data.get("access_token"):
            raise OnStarAuthError("Token JSON has no refresh_token")
        return data
    if len(text) > 100:
        return {"refresh_token": text}
    raise OnStarAuthError("That doesn't look like a token")


def _normalise_ms_tokens(data: dict[str, Any]) -> dict[str, Any]:
    now = int(time.time())
    out = {k: v for k, v in data.items() if v is not None}
    if "expires_at" not in out and "expires_in" in out:
        out["expires_at"] = now + int(out["expires_in"])
    if data.get("refresh_token"):
        out.setdefault("refresh_obtained_at", now)
    return out


# --- auth ------------------------------------------------------------------
class OnStarAuth:
    """Holds and refreshes the Microsoft + GM tokens."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        device_id: str,
        ms_tokens: dict[str, Any],
        gm_token: dict[str, Any] | None = None,
        on_tokens_updated: Callable[[dict[str, Any], dict[str, Any] | None], Awaitable[None] | None]
        | None = None,
        profile: AppProfile = PROFILES[DEFAULT_BRAND],
    ) -> None:
        self._session = session
        self.profile = profile
        self.device_id = device_id
        self.ms_tokens = ms_tokens
        self.gm_token = gm_token
        self._on_tokens_updated = on_tokens_updated
        self._lock = asyncio.Lock()

    # PKCE code -> MS tokens (used by the config flow)
    @classmethod
    async def exchange_code(
        cls, session: aiohttp.ClientSession, profile: AppProfile, code: str, verifier: str
    ) -> dict[str, Any]:
        data = {
            "grant_type": "authorization_code",
            "client_id": profile.client_id,
            "code": code,
            "redirect_uri": profile.redirect_uri,
            "code_verifier": verifier,
            "scope": profile.scope,
        }
        body = await cls._post_b2c(session, profile, data)
        return {**_normalise_ms_tokens(body), "app_scope": profile.scope}

    @staticmethod
    async def _post_b2c(
        session: aiohttp.ClientSession, profile: AppProfile, data: dict[str, str]
    ) -> dict[str, Any]:
        async with session.post(
            TOKEN_URL,
            data=data,
            headers={"Accept": "application/json", "User-Agent": profile.native_user_agent},
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            try:
                body = await resp.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError):
                body = {"error": "non_json", "error_description": (await resp.text())[:200]}
        if resp.status >= 400 or "access_token" not in body:
            desc = str(body.get("error_description") or body.get("error") or resp.status)
            if resp.status in (400, 401) or "invalid_grant" in desc or "AADB2C90080" in desc:
                raise OnStarAuthError(f"GM sign-in rejected the token: {desc[:200]}")
            raise OnStarApiError(f"GM sign-in server error: {desc[:200]}", resp.status)
        return body

    async def _refresh_ms(self) -> None:
        refresh = self.ms_tokens.get("refresh_token")
        if not refresh:
            raise OnStarAuthError("Microsoft access token expired and there is no refresh token")
        _LOGGER.debug("Refreshing Microsoft B2C access token")
        # The app repeats its scope here. Older sign-ins asked for a different one,
        # so leave it out for them rather than risk GM rejecting the refresh.
        app_scope = self.ms_tokens.get("app_scope")
        body = await self._post_b2c(
            self._session,
            self.profile,
            {
                "grant_type": "refresh_token",
                "client_id": self.profile.client_id,
                "refresh_token": refresh,
                **({"scope": app_scope} if app_scope else {}),
            },
        )
        new = _normalise_ms_tokens(body)
        new.setdefault("refresh_token", refresh)
        if new["refresh_token"] != refresh:
            new["refresh_obtained_at"] = int(time.time())
        else:
            new["refresh_obtained_at"] = self.ms_tokens.get("refresh_obtained_at", int(time.time()))
        if app_scope:
            new["app_scope"] = app_scope
        self.ms_tokens = new

    async def _exchange_gm(self) -> None:
        _LOGGER.debug("Exchanging Microsoft token for GM API token")
        async with self._session.post(
            GM_TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                "subject_token": self.ms_tokens["access_token"],
                "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
                "scope": GM_SCOPE,
                "device_id": self.device_id,
            },
            headers=self.profile.common_headers,
            timeout=REQUEST_TIMEOUT,
        ) as resp:
            try:
                body = await resp.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError):
                body = {}
            status = resp.status
        if status == 401:
            raise OnStarAuthError("GM rejected the Microsoft access token")
        if status == 429:
            raise OnStarRateLimited("GM token endpoint rate limited", status)
        if status >= 400 or "access_token" not in body:
            raise OnStarApiError(f"GM token exchange failed ({status})", status, body)
        if not decode_jwt(body["access_token"]).get("vehs"):
            # GM sometimes returns a token with no vehicles; keep the MS tokens
            # and let the next poll retry rather than forcing a new sign-in.
            raise OnStarApiError("GM API token had no vehicles; will retry", status)
        body["expires_at"] = int(time.time()) + int(body.get("expires_in", 1800))
        self.gm_token = body

    async def async_get_access_token(self, force: bool = False) -> str:
        """Return a valid GM API bearer token, refreshing as needed."""
        async with self._lock:
            now = time.time()
            if (
                not force
                and self.gm_token
                and self.gm_token.get("expires_at", 0) > now + TOKEN_SKEW
            ):
                return self.gm_token["access_token"]
            if force or self.ms_tokens.get("expires_at", 0) <= now + TOKEN_SKEW:
                await self._refresh_ms()
            try:
                await self._exchange_gm()
            except OnStarAuthError:
                # MS access token may have been revoked early; refresh once.
                await self._refresh_ms()
                await self._exchange_gm()
            if self._on_tokens_updated:
                res = self._on_tokens_updated(self.ms_tokens, self.gm_token)
                if asyncio.iscoroutine(res):
                    await res
            return self.gm_token["access_token"]

    @property
    def vins(self) -> list[str]:
        if not self.gm_token:
            return []
        return [v.get("vin", "").upper() for v in decode_jwt(self.gm_token["access_token"]).get("vehs", [])]

    @property
    def username(self) -> str | None:
        for tok in (self.ms_tokens.get("access_token"), (self.gm_token or {}).get("access_token")):
            if tok:
                claims = decode_jwt(tok)
                for key in ("email", "name", "uid"):
                    if isinstance(claims.get(key), str):
                        return claims[key]
        return None


# --- API -------------------------------------------------------------------
# The app's own lists (v1: unknown, canceled, failed, failure, initiated, inProgress,
# success; v3: PENDING, IN_PROGRESS, SUCCESS, PARTIAL_SUCCESS, CANCELLED, FAILURE).
# Anything that is not a success or a failure is polled again.
SUCCESS = {"success", "completed", "complete"}
FAILURE = {"failure", "failed", "error", "canceled", "cancelled"}

# The app waits up to 180 s for start and cancelStart, 150 s for other commands.
START_POLL_TIMEOUT = 180
# Sent with a start that extends or resets a running timer, and with cancelStart.
START_REQUEST_BODY = {"startRequest": {"delay": 0}}
IGNITION_QUERY = (
    'query ign_state{{vehicle(vin:"{vin}",auth:AUTHZ,region:NA)'
    "{{vehicleStatus{{commonElements{{IGN_CYL{{value cts}}}}}}}}}}"
)

CAR_STATE_QUERY = (
    'query car_state{{vehicle(vin:"{vin}",auth:AUTHZ,region:NA){{vehicleStatus{{'
    "diagnostics{{REMOTE_START_STATUS{{value cts}} CABIN_PRECONDITIONING_REQUEST{{value cts}}"
    " ESTIMATED_CABIN_TEMPERATURE{{value cts}} SYSTEM_POWER_MODE{{value cts}}}}"
    " ev{{CABIN_PRECOND_REQUEST{{value cts}} IGNITION_STATE{{value cts}}}}{probe}}}}}}}"
)
LIVE_PROBE = " liveProbe{requestId requestTime completionTime status}"

# v3 name -> legacy v1 name
V1_NAMES = {
    "lock": "lockDoor",
    "unlock": "unlockDoor",
    "start": "start",
    "cancelStart": "cancelStart",
    "alert": "alert",
    "cancelAlert": "cancelAlert",
    "lockTrunk": "lockTrunk",
    "unlockTrunk": "unlockTrunk",
}


class OnStarClient:
    """Talks to GM's vehicle API for one VIN."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        auth: OnStarAuth,
        vin: str,
        poll_interval: float = 5,
        poll_timeout: float = 90,
    ) -> None:
        self._session = session
        self.auth = auth
        self.vin = vin.upper()
        self.poll_interval = poll_interval
        self.poll_timeout = poll_timeout
        self._start_timeout = START_POLL_TIMEOUT
        # The last reply GM gave for each command, for the diagnostics download.
        self.last_replies: dict[str, Any] = {}
        self._cmd_version: str | None = None  # "v3" or "v1", learned per session
        self._last_fix: LocationFix | None = None

    async def _request(
        self,
        method: str,
        url: str,
        body: Any = None,
        extra_headers: dict[str, str] | None = None,
        _retry: bool = True,
    ) -> Any:
        token = await self.auth.async_get_access_token()
        headers = {
            **self.auth.profile.common_headers,
            "Authorization": f"Bearer {token}",
            **(extra_headers or {}),
        }
        kwargs: dict[str, Any] = {"headers": headers, "timeout": REQUEST_TIMEOUT}
        if method == "POST":
            kwargs["data"] = json.dumps(body if body is not None else {})
        try:
            async with self._session.request(method, url, **kwargs) as resp:
                text = await resp.text()
                status = resp.status
                retry_after = resp.headers.get("Retry-After")
        except (aiohttp.ClientError, TimeoutError) as err:
            raise OnStarApiError(f"Network error talking to GM: {err}") from err

        try:
            data = json.loads(text) if text else ""
        except ValueError:
            data = text

        if status == 401 and _retry:
            await self.auth.async_get_access_token(force=True)
            return await self._request(method, url, body, extra_headers, _retry=False)
        if status == 401:
            raise OnStarAuthError("GM API rejected the token")
        if status == 429:
            raise OnStarRateLimited(
                f"GM rate limit hit (retry after {retry_after or '?'}s)",
                status,
                data,
                float(retry_after) if retry_after and retry_after.isdecimal() else None,
            )
        if status >= 400:
            raise OnStarApiError(f"GM API error {status} for {url.split('?')[0]}", status, data)
        return data

    # ---- data ------------------------------------------------------------
    async def get_account_vehicles(self) -> list[dict[str, Any]]:
        data = await self._request(
            "GET",
            f"{SERVICE_URL}/API-10278/mbff/garage-assets/v1/assets",
            extra_headers=self._garage_headers(),
        )
        return data.get("vehicles", []) if isinstance(data, dict) else []

    async def get_vehicle_details(self) -> dict[str, Any]:
        data = await self._request(
            "GET",
            f"{SERVICE_URL}/API-10276/mbff/vehicle-details/v1/{self.vin}/details"
            "?include=metadata%2Ccommands%2ConstarInfo",
            extra_headers=self._garage_headers(),
        )
        return data if isinstance(data, dict) else {}

    def _garage_headers(self) -> dict[str, str]:
        return {
            "X-CLIENT-REGION": "NA",
            "channel": "MOBILE",
            "app": self.auth.profile.app_name,
            "app-version": APP_VERSION,
        }

    async def diagnostics(self) -> dict[str, Any]:
        data = await self._request(
            "GET", f"{SERVICE_URL}/api/v1/vh/vehiclehealth/v1/healthstatus/{self.vin}"
        )
        return data if isinstance(data, dict) else {}

    async def location(self, refresh: bool = False) -> dict[str, Any]:
        """Digital-twin telemetry. refresh=True asks the car for a fresh fix."""
        data = await self._read_location(refresh)
        if refresh:
            deadline = time.monotonic() + self.poll_timeout
            while _pending(data) == "PENDING" and time.monotonic() < deadline:
                await asyncio.sleep(self.poll_interval)
                data = await self._read_location(False)
        return data

    async def _read_location(self, ask_car: bool) -> dict[str, Any]:
        """One read, telling GM which fix we already have, like the app does."""
        last = self._last_fix
        context = {
            "sms": "true" if ask_car else "false",
            "region": "na",
            "inContext": "true",
            "live": "1" if last and last.is_live() else "0",
            "prevSrc": last and last.source,
            "prevUTime": last and last.occurred_at and int(last.occurred_at.timestamp()),
            "prevUpdateId": last and last.update_id,
        }
        query = urlencode({key: value for key, value in context.items() if value is not None})
        data = await self._request(
            "GET", f"{SERVICE_URL}/veh/datadelivery/digitaltwin/v1/vehicles/{self.vin}?{query}"
        )
        if not isinstance(data, dict):
            return {}
        self._last_fix = LocationFix.from_response(data)
        return data

    # ---- commands --------------------------------------------------------
    async def command(
        self,
        name: str,
        v3_body: Any = None,
        v1_body: Any = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send a command (v3 first, v1 fallback) and wait for it to finish."""
        v1_body = v1_body if v1_body is not None else v3_body
        v3_url = f"{SERVICE_URL}/veh/cmd/v3/{name}/{self.vin}"
        v1_url = f"{SERVICE_URL}/api/v1/account/vehicles/{self.vin}/commands/{V1_NAMES.get(name, name)}"
        timeout = self.poll_timeout if timeout is None else timeout

        if self._cmd_version == "v1":
            return await self._run(name, v1_url, v1_body, timeout)
        try:
            result = await self._run(name, v3_url, v3_body, timeout)
            self._cmd_version = "v3"
            return result
        except OnStarApiError as err:
            if err.status != 400 or isinstance(err, OnStarCommandFailed):
                raise
            _LOGGER.debug("v3 %s returned 400, trying legacy v1 API", name)
            result = await self._run(name, v1_url, v1_body, timeout)
            self._cmd_version = "v1"
            return result

    async def _run(self, name: str, url: str, body: Any, timeout: float) -> dict[str, Any]:
        data = await self._request("POST", url, body, COMMAND_HEADERS)
        deadline = time.monotonic() + timeout
        polls = 0
        while True:
            self.last_replies[name] = {"at": datetime.now(UTC).isoformat(), "polls": polls, "reply": data}
            status, poll_url, ctype = _command_status(data)
            if status in SUCCESS:
                _LOGGER.info("OnStar %s: GM reported %s after %d polls", name, status, polls)
                return data if isinstance(data, dict) else {}
            if status in FAILURE:
                _LOGGER.warning("OnStar %s: GM reported %s after %d polls", name, status, polls)
                raise OnStarCommandFailed(_failure_reason(data), None, data)
            if status is None and not polls:
                # A first reply with no status at all: nothing to wait on.
                _LOGGER.warning("OnStar %s: GM's reply had no status; result is unconfirmed", name)
                return data if isinstance(data, dict) else {}
            if (status is not None and not poll_url) or ctype == "connect":
                _LOGGER.warning(
                    "OnStar %s: GM said %s with nothing to poll; result is unconfirmed", name, status
                )
                return data if isinstance(data, dict) else {}
            if time.monotonic() > deadline:
                raise OnStarCommandFailed("Timed out waiting for the vehicle", None, data)
            await asyncio.sleep(self.poll_interval)
            # An empty poll reply means still in progress, as in the app.
            reply = await self._request("GET", poll_url or url, extra_headers=COMMAND_HEADERS)
            polls += 1
            if isinstance(reply, dict) and _command_status(reply)[0]:
                data = reply

    async def start(
        self, extend: bool = False, cabin_fahrenheit: float | None = None
    ) -> dict[str, Any]:
        """Remote start.

        extend=True is the app's extend/reset of a running timer. cabin_fahrenheit
        is the app's start for vehicles with cabin preconditioning, and re-sent
        while running it changes the temperature.
        """
        body: Any = None
        if extend:
            body = START_REQUEST_BODY
        elif cabin_fahrenheit is not None:
            body = {"cabinTemperature": gm_celsius(cabin_fahrenheit)}
        return await self.command("start", body, timeout=self._start_timeout)

    async def cancel_start(self) -> dict[str, Any]:
        return await self.command("cancelStart", START_REQUEST_BODY, timeout=self._start_timeout)

    async def ignition(self) -> tuple[str | None, datetime | None]:
        """The ignition state GM last heard from the car, and when it changed."""
        data = await self._request(
            "POST",
            f"{SERVICE_URL}/veh/datadelivery/digitaltwin/gql/v1/graphql",
            {"query": IGNITION_QUERY.format(vin=self.vin)},
            {"Content-Type": "application/json; charset=utf-8"},
        )
        try:
            element = data["data"]["vehicle"]["vehicleStatus"]["commonElements"]["IGN_CYL"]
            return element.get("value"), _parse_time(element.get("cts"))
        except (KeyError, TypeError, AttributeError):
            return None, None

    async def car_state(self, probe: bool = False) -> dict[str, tuple[Any, datetime | None]]:
        """What GM last heard from the car: {element: (value, when)}.

        With probe, GM also asks the car to report in; the fresh values are
        there on a later read, usually within half a minute.
        """
        data = await self.graphql(CAR_STATE_QUERY.format(vin=self.vin, probe=LIVE_PROBE if probe else ""))
        state: dict[str, tuple[Any, datetime | None]] = {}
        try:
            groups = data["data"]["vehicle"]["vehicleStatus"]
        except (KeyError, TypeError):
            return state
        for group in ("diagnostics", "ev"):
            for name, element in (groups.get(group) or {}).items():
                if isinstance(element, dict):
                    state[name] = (element.get("value"), _parse_time(element.get("cts")))
        return state

    async def graphql(self, query: str) -> Any:
        """Run a read-only query against GM's vehicle state service."""
        return await self._request(
            "POST",
            f"{SERVICE_URL}/veh/datadelivery/digitaltwin/gql/v1/graphql",
            {"query": query},
            {"Content-Type": "application/json; charset=utf-8"},
        )

    async def lock(self) -> dict[str, Any]:
        return await self.command("lock", {"lockDoorRequest": {"delay": 0}})

    async def unlock(self) -> dict[str, Any]:
        return await self.command("unlock", {"unlockDoorRequest": {"delay": 0}})

    async def lock_trunk(self) -> dict[str, Any]:
        return await self.command("lockTrunk", {"lockTrunkRequest": {"delay": 0}})

    async def unlock_trunk(self) -> dict[str, Any]:
        return await self.command("unlockTrunk", {"unlockTrunkRequest": {"delay": 0}})

    async def alert(self, honk: bool = True, flash: bool = True, duration: int = 1) -> dict[str, Any]:
        action = [a for a, on in (("Honk", honk), ("Flash", flash)) if on]
        body = {
            "action": action,
            "delay": 0,
            "duration": duration,
            "override": ["DoorOpen", "IgnitionOn"],
        }
        return await self.command("alert", body, {"alertRequest": body})

    async def cancel_alert(self) -> dict[str, Any]:
        return await self.command("cancelAlert")


def _parse_time(value: Any) -> datetime | None:
    """GM timestamps: ISO 8601 text, or epoch seconds or milliseconds."""
    if isinstance(value, str) and not value.isdecimal():
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    try:
        seconds = float(value)
        return datetime.fromtimestamp(seconds / 1000 if seconds > 1e11 else seconds, UTC)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


@dataclass(frozen=True)
class LocationFix:
    """When and how the car last reported its position."""

    source: str | None
    occurred_at: datetime | None
    update_id: str | None

    @classmethod
    def from_response(cls, data: dict[str, Any]) -> LocationFix:
        telemetry = data.get("telemetry") or {}
        return cls(
            telemetry.get("lastUpdateSrc"),
            _parse_time(telemetry.get("occurredTs")),
            telemetry.get("lastUpdateId"),
        )

    def is_live(self) -> bool:
        """True while the car is streaming its position (same rule as the app)."""
        if self.occurred_at is None or (self.source or "").lower() != LIVE_SOURCE:
            return False
        return (datetime.now(UTC) - self.occurred_at).total_seconds() < LIVE_MAX_AGE


def _pending(data: Any) -> str | None:
    try:
        return data["telemetry"]["data"]["session"]["updatePending"]
    except (KeyError, TypeError):
        return None


def _command_status(data: Any) -> tuple[str | None, str | None, str | None]:
    if not isinstance(data, dict):
        return None, None, None
    src = data.get("commandResponse") if isinstance(data.get("commandResponse"), dict) else data
    status = src.get("status")
    return (
        str(status).lower().replace(" ", "") if status else None,
        src.get("url"),
        src.get("type"),
    )


def command_completion_time(data: Any) -> datetime | None:
    """When GM says a command finished on the car."""
    if not isinstance(data, dict):
        return None
    src = data.get("commandResponse") if isinstance(data.get("commandResponse"), dict) else data
    return _parse_time(src.get("completionTime"))


INVALID_VEHICLE_STATE = "ONS-211"


def command_error(data: Any) -> dict[str, Any]:
    """GM's error object from a failed command reply."""
    if not isinstance(data, dict):
        return {}
    src = data.get("commandResponse") if isinstance(data.get("commandResponse"), dict) else data
    error = src.get("error")
    return error if isinstance(error, dict) else {}


def _failure_reason(data: Any) -> str:
    error = command_error(data)
    reason = error.get("internalDescription") or error.get("description")
    if not reason:
        return "Vehicle reported the command failed"
    code = error.get("code")
    return f"Vehicle refused the command: {reason}" + (f" ({code})" if code else "")


def command_payload(data: Any) -> dict[str, Any]:
    """What the car reported back with a finished command.

    A start on an EV carries cabinPreconditioningStatus (ACTIVE while the
    climate runs) and estimatedCabinTemperature in Celsius.
    """
    if not isinstance(data, dict):
        return {}
    src = data.get("commandResponse") if isinstance(data.get("commandResponse"), dict) else data
    payload = src.get("payload")
    return payload if isinstance(payload, dict) else {}


def remote_start_features(details: Any) -> tuple[float | None, str | None]:
    """(run minutes per start, extension type) from the vehicle details, as the app reads them.

    The app takes vehicleMetaData.features.remoteStart.remoteStartTimer (minutes)
    and .extensionType (EXTEND, CONTINUE or NOT_SUPPORTED).
    """
    found = _find_key(details, "remoteStart")
    if not isinstance(found, dict):
        return None, None
    try:
        timer = float(found.get("remoteStartTimer"))
    except (TypeError, ValueError):
        timer = None
    kind = found.get("extensionType")
    return (timer if timer and timer > 0 else None), (str(kind) if kind else None)


def _find_key(data: Any, key: str, depth: int = 0) -> Any:
    if depth > 6:
        return None
    if isinstance(data, dict):
        if isinstance(data.get(key), dict):
            return data[key]
        for value in data.values():
            if (hit := _find_key(value, key, depth + 1)) is not None:
                return hit
    elif isinstance(data, list):
        for value in data:
            if (hit := _find_key(value, key, depth + 1)) is not None:
                return hit
    return None


CABIN_TEMPERATURE_ENTITLEMENTS = {"EV_PRECONDITION_CABIN_TEMP", "PRECONDITION_CABIN_TEMP"}


def cabin_temperature_entitled(details: Any, vin: str | None = None) -> bool:
    """True if the vehicle may be started with a cabin temperature.

    The app builds its entitlements from the details' commands section: every
    string in commands.permissions.devicePermissions[id == vin].permissions is
    an eligible entitlement. It sends a temperature when one of the two cabin
    preconditioning entitlements is there.
    """
    devices = _find_list(details, "devicePermissions")
    for device in devices:
        if not isinstance(device, dict) or (vin and device.get("id") not in (None, vin)):
            continue
        granted = device.get("permissions")
        if isinstance(granted, list) and CABIN_TEMPERATURE_ENTITLEMENTS.intersection(
            item for item in granted if isinstance(item, str)
        ):
            return True
    return False


def _find_list(data: Any, key: str, depth: int = 0) -> list[Any]:
    if depth > 6:
        return []
    if isinstance(data, dict):
        if isinstance(data.get(key), list):
            return data[key]
        for value in data.values():
            if hit := _find_list(value, key, depth + 1):
                return hit
    elif isinstance(data, list):
        for value in data:
            if hit := _find_list(value, key, depth + 1):
                return hit
    return []


def gm_celsius(fahrenheit: float) -> float | int:
    """The app's own Fahrenheit to Celsius map (not a real conversion): 60-90 F -> 16-31 C."""
    value = fahrenheit / 2 - 14
    return int(value) if value == int(value) else value
