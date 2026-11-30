"""Peplink Router API client.

Python/aiohttp port of PeplinkApiClient.kt.
Preserves auth logic exactly: cookie-based (userpass) and token-based auth,
automatic re-authentication on HTTP 401 and API-level stat=fail/code=401.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

import aiohttp

from .const import (
    AUTH_MODE_TOKEN,
    AUTH_MODE_USERPASS,
    TOKEN_REFRESH_SECS,
)
from .bands import channel_width_mhz, sim_api_id
from .models import (
    CellBand,
    CellularBandConfig,
    CellularInfo,
    DeviceInfo,
    FanInfo,
    LocationInfo,
    SfcQuota,
    SimSlotInfo,
    SystemDiagnostics,
    WanConnection,
    WanUsage,
    WifiInfo,
)
from .const import WAN_TYPE_CELLULAR, WAN_TYPE_ETHERNET, WAN_TYPE_WIFI, WAN_TYPE_VWAN, WAN_TYPE_UNKNOWN

_LOGGER = logging.getLogger(__name__)


class PeplinkAuthError(Exception):
    """Authentication failed (wrong credentials or token)."""


class PeplinkConnectionError(Exception):
    """Network error or router unreachable."""


class PeplinkApiError(Exception):
    """Router returned an API-level error."""


def _redirect_error(resp: aiohttp.ClientResponse) -> PeplinkConnectionError | None:
    """Return an error for a redirected login, or None if it wasn't redirected.

    Login POSTs don't follow redirects: aiohttp re-sends a POST that got a 301/302
    as a GET without its body, so the router never sees the credentials and the
    real cause is lost.  The usual case is a router switched to HTTPS-only web
    admin, which answers every http:// request with a redirect to https://.
    """
    if resp.status not in (301, 302, 303, 307, 308):
        return None
    location = resp.headers.get("Location", "")
    hint = (
        "; change the router URL to https:// (Reconfigure)"
        if location.startswith("https://")
        else ""
    )
    return PeplinkConnectionError(
        f"Router redirected the login to {location or 'another URL'}{hint}"
    )


class PeplinkApiClient:
    """HTTP client for the Peplink Router REST API.

    Thread-safe via asyncio.Lock for concurrent auth operations.
    Mirrors the Kotlin OkHttpClient timeouts: 10s connect, 30s read.
    """

    def __init__(
        self,
        base_url: str,
        auth_mode: str,
        username: str = "",
        password: str = "",
        client_id: str = "",
        client_secret: str = "",
        verify_ssl: bool = True,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._auth_mode = auth_mode
        self._username = username
        self._password = password
        self._client_id = client_id
        self._client_secret = client_secret
        self._verify_ssl = verify_ssl

        self._timeout = aiohttp.ClientTimeout(connect=10, sock_read=30, sock_connect=10)
        self._session: aiohttp.ClientSession | None = None

        # USERPASS auth state
        self._auth_cookie: str | None = None
        self._auth_cookie_name: str = "bauth"   # bauth=HTTPS, pauth=HTTP
        self._is_connected: bool = False

        # TOKEN auth state
        self._access_token: str | None = None
        self._token_expires_at: float = 0.0   # time.monotonic() seconds

        self._auth_lock = asyncio.Lock()

        # Web-admin (MANGA) session state — SEPARATE from the REST auth above.
        # The /cgi-bin/MANGA/* endpoints (system diagnostics, SpeedFusion Connect
        # vars) reject the REST token AND the /api/login cookie; they require the
        # web-admin browser session obtained via api.cgi?func=login (a username
        # and password).  Kept independent so token-mode entries can still reach
        # these endpoints when admin credentials are supplied.
        self._web_cookie: str | None = None
        self._web_cookie_name: str = "bauth"   # bauth=HTTPS, pauth=HTTP
        self._web_lock = asyncio.Lock()

    # ===== SESSION MANAGEMENT =====

    def _session_obj(self) -> aiohttp.ClientSession:
        """Return (or create) the underlying aiohttp session."""
        if self._session is None or self._session.closed:
            # ssl=False disables cert verification; ssl=None uses the default
            # context (verification enabled). ssl=True is NOT a valid value.
            ssl_param: bool | None = None if self._verify_ssl else False
            connector = aiohttp.TCPConnector(ssl=ssl_param)
            self._session = aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(),  # Manage cookies manually
                timeout=self._timeout,
                connector=connector,
            )
        return self._session

    async def close(self) -> None:
        """Close the HTTP session and release resources."""
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    # ===== AUTH STATE =====

    def is_authenticated(self) -> bool:
        """Return True if we currently have a valid auth credential."""
        if self._auth_mode == AUTH_MODE_USERPASS:
            return self._is_connected and self._auth_cookie is not None
        # token mode
        return self._access_token is not None and time.monotonic() < self._token_expires_at

    def _clear_auth_state(self) -> None:
        self._auth_cookie = None
        self._is_connected = False
        self._access_token = None
        self._token_expires_at = 0.0

    # ===== AUTHENTICATION =====

    async def _ensure_connected(self, force: bool = False) -> None:
        """Ensure we have valid auth credentials. Thread-safe via lock."""
        async with self._auth_lock:
            if self._auth_mode == AUTH_MODE_USERPASS:
                if self._is_connected and self._auth_cookie is not None and not force:
                    return
                await self._login()
            else:
                if self._access_token is not None and time.monotonic() < self._token_expires_at and not force:
                    return
                await self._grant_token()

    async def _login(self) -> None:
        """POST /api/login, extract session cookie. Port of PeplinkApiClient.login().\n\n        Peplink sets 'bauth' over HTTPS and 'pauth' over plain HTTP.\n        Both are stored and replayed on subsequent requests.\n        """
        url = f"{self._base_url}/api/login"
        payload = {
            "username": self._username,
            "password": self._password,
            "challenge": "challenge",   # Required by Peplink API
        }
        try:
            async with self._session_obj().post(
                url, json=payload, allow_redirects=False
            ) as resp:
                text = await resp.text()

                if err := _redirect_error(resp):
                    self._is_connected = False
                    raise err

                if resp.status == 401:
                    self._is_connected = False
                    raise PeplinkAuthError("Authentication failed: invalid username or password")

                if not resp.ok:
                    self._is_connected = False
                    raise PeplinkConnectionError(f"Login failed: HTTP {resp.status}")

                try:
                    body = json.loads(text)
                except ValueError as err:
                    raise PeplinkConnectionError("Login failed: non-JSON response") from err

                if body.get("stat") != "ok":
                    self._is_connected = False
                    raise PeplinkAuthError(f"Login failed: {body.get('message', 'unknown error')}")

                # Extract session cookie from Set-Cookie response header.
                # Peplink uses "bauth" over HTTPS and "pauth" over plain HTTP.
                # Format: "bauth=VALUE; HttpOnly; SameSite=Strict"
                session_cookie: str | None = None
                session_cookie_name: str = "bauth"
                for hdr in resp.headers.getall("Set-Cookie", []):
                    for part in hdr.split(";"):
                        part = part.strip()
                        if part.startswith("bauth="):
                            session_cookie = part[6:]
                            session_cookie_name = "bauth"
                            break
                        if part.startswith("pauth="):
                            session_cookie = part[6:]
                            session_cookie_name = "pauth"
                            break
                    if session_cookie:
                        break

                if not session_cookie:
                    self._is_connected = False
                    raise PeplinkAuthError("Login failed: no session cookie (bauth/pauth) in response")

                self._auth_cookie = session_cookie
                self._auth_cookie_name = session_cookie_name
                self._is_connected = True
                _LOGGER.debug("Login successful (cookie obtained)")

        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            self._is_connected = False
            self._auth_cookie = None
            raise PeplinkConnectionError(f"Login connection error: {err}") from err

    async def _grant_token(self) -> None:
        """POST /api/auth.token.grant. Port of PeplinkApiClient.grantToken()."""
        if not self._client_id or not self._client_secret:
            raise PeplinkAuthError("Token auth requires client_id and client_secret")

        url = f"{self._base_url}/api/auth.token.grant"
        payload = {
            "clientId": self._client_id,
            "clientSecret": self._client_secret,
            "scope": "api",
        }
        try:
            async with self._session_obj().post(
                url, json=payload, allow_redirects=False
            ) as resp:
                text = await resp.text()

                if err := _redirect_error(resp):
                    self._clear_auth_state()
                    raise err

                if resp.status == 401:
                    self._clear_auth_state()
                    raise PeplinkAuthError("Authentication failed: invalid client ID/secret")

                if not resp.ok:
                    self._clear_auth_state()
                    raise PeplinkConnectionError(f"Token grant failed: HTTP {resp.status}")

                try:
                    body = json.loads(text)
                except ValueError as err:
                    raise PeplinkConnectionError("Token grant failed: non-JSON response") from err

                if body.get("stat") != "ok":
                    self._clear_auth_state()
                    raise PeplinkAuthError(f"Token grant failed: {body.get('message', 'unknown error')}")

                # Try response object first, then top-level (match Kotlin fallback)
                resp_obj = body.get("response") or {}
                token = resp_obj.get("accessToken") or body.get("accessToken")

                if not token:
                    self._clear_auth_state()
                    raise PeplinkAuthError("Token grant failed: no accessToken in response")

                self._access_token = token
                # Use hardcoded 46h (matches TOKEN_REFRESH_INTERVAL_MS in PeplinkApiClient.kt)
                self._token_expires_at = time.monotonic() + TOKEN_REFRESH_SECS
                _LOGGER.debug("Token grant successful (valid for ~46h)")

        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            self._clear_auth_state()
            raise PeplinkConnectionError(f"Token grant connection error: {err}") from err

    # ===== REQUEST DISPATCH =====

    def _build_url(self, path: str) -> str:
        """Append accessToken query param for token mode."""
        url = f"{self._base_url}{path}"
        if self._auth_mode == AUTH_MODE_TOKEN and self._access_token:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}accessToken={self._access_token}"
        return url

    def _auth_headers(self) -> dict[str, str]:
        """Return auth headers for userpass mode (cookie injection).

        Peplink uses 'bauth' over HTTPS and 'pauth' over plain HTTP.
        We store whichever was returned and inject it as-is.
        """
        if self._auth_mode == AUTH_MODE_USERPASS and self._auth_cookie:
            return {"Cookie": f"{self._auth_cookie_name}={self._auth_cookie}"}
        return {}

    async def _request(
        self, method: str, path: str, body: dict | None = None
    ) -> Any:
        """Authenticated request with one auto-reauth retry on 401.

        Handles both HTTP 401 and API-level {"stat":"fail","code":401}.
        Port of makeAuthenticatedRequest() in PeplinkApiClient.kt.
        """
        await self._ensure_connected()

        for _attempt in range(2):
            url = self._build_url(path)
            headers = self._auth_headers()
            kwargs: dict = {}
            if body is not None:
                kwargs["json"] = body

            try:
                async with self._session_obj().request(
                    method, url, headers=headers, **kwargs
                ) as resp:
                    text = await resp.text()

                    # HTTP 401 — session/token expired, re-auth once
                    if resp.status == 401:
                        _LOGGER.debug("HTTP 401, re-authenticating")
                        self._clear_auth_state()
                        await self._ensure_connected(force=True)
                        continue

                    if not resp.ok:
                        raise PeplinkConnectionError(f"HTTP {resp.status}")

                    # Parse JSON response
                    try:
                        data = json.loads(text)
                    except ValueError:
                        return text   # Non-JSON response (shouldn't happen normally)

                    # API-level 401: {"stat":"fail","code":401} on HTTP 200
                    if (
                        isinstance(data, dict)
                        and data.get("stat") == "fail"
                        and data.get("code") == 401
                    ):
                        _LOGGER.debug("API-level 401, re-authenticating")
                        self._clear_auth_state()
                        await self._ensure_connected(force=True)
                        continue

                    return data

            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                raise PeplinkConnectionError(f"Request failed: {err}") from err

        raise PeplinkAuthError("Authentication failed after retry")

    # ===== WEB-ADMIN (MANGA) SESSION =====

    async def _web_login(self) -> bool:
        """Establish a web-admin session cookie via api.cgi?func=login.

        The /cgi-bin/MANGA/* endpoints require the web-admin browser session,
        which is distinct from the REST /api/login session and the bearer token,
        so we log in separately here.  Requires a username/password; returns True
        if a session cookie was obtained.
        """
        if not self._username or not self._password:
            return False
        url = f"{self._base_url}/cgi-bin/MANGA/api.cgi?func=login"
        cookie: str | None = None
        name = "bauth"
        try:
            async with self._session_obj().post(
                url,
                json={"username": self._username, "password": self._password},
                allow_redirects=False,
            ) as resp:
                if err := _redirect_error(resp):
                    _LOGGER.warning("Web-admin login failed: %s", err)
                    self._web_cookie = None
                    return False
                for hdr in resp.headers.getall("Set-Cookie", []):
                    for part in hdr.split(";"):
                        part = part.strip()
                        if part.startswith("bauth="):
                            cookie, name = part[6:], "bauth"
                        elif part.startswith("pauth="):
                            cookie, name = part[6:], "pauth"
                    if cookie:
                        break
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.debug("Web-admin login failed: %s", err)
            self._web_cookie = None
            return False

        if cookie:
            self._web_cookie = cookie
            self._web_cookie_name = name
            _LOGGER.debug("Web-admin session established (cookie=%s)", name)
            return True
        self._web_cookie = None
        return False

    async def _manga_get(self, path: str) -> Any | None:
        """GET a /cgi-bin/MANGA/* endpoint using the web-admin cookie session.

        Logs in (api.cgi?func=login) if needed and re-logs-in once on an
        Unauthorized response.  Returns parsed JSON when the body is JSON, the
        raw text otherwise (e.g. the index.cgi?mode=js vars blob), or None when
        no web credentials are configured or auth ultimately fails.
        """
        async with self._web_lock:
            if self._web_cookie is None and not await self._web_login():
                return None
            for attempt in range(2):
                url = f"{self._base_url}{path}"
                headers = {"Cookie": f"{self._web_cookie_name}={self._web_cookie}"}
                try:
                    async with self._session_obj().get(url, headers=headers) as resp:
                        text = await resp.text()
                        status = resp.status
                except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                    raise PeplinkConnectionError(f"MANGA request failed: {err}") from err

                # Web session expired -> body "// Unauthorized" or API-level 401.
                stale = status == 401 or text.lstrip().startswith("// Unauthorized")
                if not stale:
                    try:
                        parsed = json.loads(text)
                    except ValueError:
                        return text   # non-JSON, e.g. the JS vars blob
                    if (
                        isinstance(parsed, dict)
                        and parsed.get("stat") == "fail"
                        and parsed.get("code") == 401
                    ):
                        stale = True
                    else:
                        return parsed

                # Stale session — drop the cookie and re-login once.
                self._web_cookie = None
                if attempt == 0 and await self._web_login():
                    continue
                return None
        return None

    # ===== API METHODS =====

    async def get_wan_status(self, conn_ids: str | None = None) -> dict[int, WanConnection]:
        """GET /api/status.wan.connection (optionally filtered by id list).

        Port of getWanStatus(). When conn_ids is provided, request includes
        ?id={space-separated ids}; otherwise the API default set is returned.
        """
        path = "/api/status.wan.connection"
        if conn_ids:
            path = f"{path}?id={conn_ids}"
        data = await self._request("GET", path)

        if data.get("stat") != "ok":
            raise PeplinkApiError(f"WAN status error: {data.get('message')}")

        response = data.get("response", {})
        connections: dict[int, WanConnection] = {}
        for key, conn_data in response.items():
            conn_id = _parse_conn_id_key(key)
            if conn_id is not None and isinstance(conn_data, dict):
                connections[conn_id] = _parse_wan_connection(conn_id, conn_data)

        return connections

    async def get_wan_usage(self) -> dict[int, WanUsage]:
        """GET /api/status.wan.connection.allowance  Port of getWanUsage()."""
        data = await self._request("GET", "/api/status.wan.connection.allowance")

        if data.get("stat") != "ok":
            raise PeplinkApiError(f"WAN usage error: {data.get('message')}")

        response = data.get("response", {})
        usage: dict[int, WanUsage] = {}
        for key, conn_data in response.items():
            conn_id = _parse_conn_id_key(key)
            if conn_id is not None and isinstance(conn_data, dict):
                usage[conn_id] = _parse_wan_usage(conn_id, conn_data)

        return usage

    async def set_wan_priority(self, conn_id: int, priority: int | None) -> None:
        """POST /api/config.wan.connection.priority  Port of setWanPriority().

        priority=None disables the WAN connection (payload uses enable:false).
        priority=1-4 sets the priority level.
        """
        item: dict[str, Any] = {"connId": conn_id}
        if priority is not None:
            item["priority"] = priority
        else:
            item["enable"] = False

        payload = {"instantActive": True, "list": [item]}
        data = await self._request("POST", "/api/config.wan.connection.priority", body=payload)

        if data.get("stat") != "ok":
            raise PeplinkApiError(f"Set priority error: {data.get('message')}")

    async def reset_cellular_modem(self, conn_id: int) -> None:
        """POST /api/cmd.cellularModule.reset  Port of resetCellularModem().

        Note: connId is sent as a STRING per the Kotlin source.
        """
        payload = {"connId": str(conn_id)}
        data = await self._request("POST", "/api/cmd.cellularModule.reset", body=payload)

        if data.get("stat") != "ok":
            raise PeplinkApiError(f"Modem reset error: {data.get('message')}")

    # ===== CELLULAR BAND SELECTION (token API; also works with userpass) =====

    async def get_cellular_band_config(self, conn_ids: list[int]) -> dict[int, CellularBandConfig]:
        """GET /api/config.wan.connection?infoType=cellular — band selection per SIM.

        ``bandSelection`` is absent (or null) when the SIM is on Auto.
        """
        ids = " ".join(str(c) for c in conn_ids)
        data = await self._request(
            "GET", f"/api/config.wan.connection?id={ids}&infoType=cellular&configType=active"
        )
        if data.get("stat") != "ok":
            raise PeplinkApiError(f"Cellular config error: {data.get('message')}")
        result: dict[int, CellularBandConfig] = {}
        for key, conn in (data.get("response") or {}).items():
            conn_id = _to_int(key)
            if conn_id is None or not isinstance(conn, dict):
                continue
            sims_raw = (conn.get("cellular") or {}).get("sim") or {}
            if not isinstance(sims_raw, dict):
                continue
            sims: dict[str, list[str] | None] = {}
            mobile: dict[str, str | None] = {}
            for sim, cfg in sims_raw.items():
                if sim == "order" or not isinstance(cfg, dict):
                    continue
                bands = cfg.get("bandSelection")
                sims[str(sim)] = [str(b) for b in bands] if isinstance(bands, list) and bands else None
                mobile[str(sim)] = cfg.get("mobileType") or None
            result[conn_id] = CellularBandConfig(conn_id=conn_id, sims=sims, mobile_types=mobile)
        return result

    async def get_band_reference(self, conn_ids: list[int]) -> dict | None:
        """GET config.wan.connection with reference=yes; returns the reference object or None.

        Holds ``bandInfo`` (the supported-band table for every modem Peplink
        supports) and ``port`` (per physical port, incl. ``cellular.moduleModel``:
        the modem profile the web UI matches the table with, which can differ
        from the status model, e.g. status "EM7511" vs profile "em7511u").
        Large (~350 KB), so callers fetch it once, not every poll. Older
        firmware may not return it. ``port`` only covers the requested
        connections' ports, so pass every cellular connection.
        """
        ids = " ".join(str(c) for c in conn_ids)
        data = await self._request(
            "GET", f"/api/config.wan.connection?id={ids}&infoType=cellular&reference=yes"
        )
        if data.get("stat") != "ok":
            raise PeplinkApiError(f"Band reference error: {data.get('message')}")
        reference = (data.get("response") or {}).get("reference")
        return reference if isinstance(reference, dict) else None

    async def set_band_selection(self, conn_id: int, sim: str, bands: list[str] | None) -> None:
        """POST /api/config.wan.connection — set one SIM's bands (None = Auto).

        The router merges the update: only bandSelection changes. carrierSelection
        is left out on purpose (sending null would clear a manual carrier choice).
        instantActive applies it at once, which restarts that modem.
        """
        payload = {
            "action": "update",
            "instantActive": True,
            "list": [
                {
                    "id": conn_id,
                    "cellular": {"sim": [{"id": sim_api_id(sim), "bandSelection": bands}]},
                }
            ],
        }
        data = await self._request("POST", "/api/config.wan.connection", body=payload)
        if data.get("stat") != "ok":
            raise PeplinkApiError(
                f"Router refused the band change: {data.get('message') or data.get('code') or data}"
            )

    async def get_firmware_version(self) -> str:
        """GET /api/info.firmware  Port of getFirmwareVersion().

        Returns the version string for the firmware entry with inUse=true,
        or falls back to entry "1".
        """
        data = await self._request("GET", "/api/info.firmware")

        if data.get("stat") != "ok":
            raise PeplinkApiError(f"Firmware info error: {data.get('message')}")

        response = data.get("response", {})
        version: str | None = None
        for _key, entry in response.items():
            if isinstance(entry, dict) and entry.get("inUse", False):
                version = entry.get("version")
                break
        if not version:
            first = response.get("1", {})
            version = first.get("version") if isinstance(first, dict) else None

        return version or "unknown"

    async def get_connected_devices_count(self) -> int:
        """GET /api/status.client  Port of getConnectedDevicesCount()."""
        data = await self._request("GET", "/api/status.client")

        if data.get("stat") != "ok":
            raise PeplinkApiError(f"Client status error: {data.get('message')}")

        resp = data.get("response", {})
        lst = resp.get("list", []) if isinstance(resp, dict) else []
        return len(lst) if isinstance(lst, list) else 0

    async def get_pep_vpn_profiles(self) -> dict[str, tuple[str, str, str]]:
        """GET /api/status.pepvpn  Port of getPepVpnProfiles().

        Returns {profile_id: (name, type, status)}.
        """
        data = await self._request("GET", "/api/status.pepvpn")

        if data.get("stat") != "ok":
            raise PeplinkApiError(f"PepVPN status error: {data.get('message')}")

        resp = data.get("response", {})
        profiles_obj = resp.get("profile", {}) if isinstance(resp, dict) else {}
        result: dict[str, tuple[str, str, str]] = {}
        if isinstance(profiles_obj, dict):
            for key, obj in profiles_obj.items():
                if not isinstance(obj, dict):
                    continue
                name = obj.get("name", key)
                vpn_type = obj.get("type", "")
                status = obj.get("status", "unknown")
                result[key] = (name, vpn_type, status)

        return result

    async def get_system_diagnostics(self) -> SystemDiagnostics:
        """GET /cgi-bin/MANGA/api.cgi?func=status.system.info&infoType=thermalSensor+fanSpeed.

        Port of getSystemDiagnostics(). Returns partial data on error (not None)
        to match the Kotlin behaviour of returning an empty SystemDiagnostics on failure.
        """
        path = "/cgi-bin/MANGA/api.cgi?func=status.system.info&infoType=thermalSensor%20fanSpeed"
        try:
            data = await self._manga_get(path)
        except PeplinkConnectionError:
            return SystemDiagnostics(temperature=None, temperature_threshold=None)

        if not isinstance(data, dict) or data.get("stat") != "ok":
            return SystemDiagnostics(temperature=None, temperature_threshold=None)

        resp = data.get("response") or data

        temperature: float | None = None
        temperature_threshold: float | None = None
        thermal_array = resp.get("thermalSensor", [])
        if isinstance(thermal_array, list) and thermal_array:
            obj = thermal_array[0]
            if isinstance(obj, dict):
                t = obj.get("temperature")
                temperature = float(t) if t is not None else None
                thr = obj.get("threshold")
                temperature_threshold = float(thr) if thr is not None else None

        fans: list[FanInfo] = []
        fan_array = resp.get("fanSpeed", [])
        if isinstance(fan_array, list):
            for i, fan_obj in enumerate(fan_array):
                if not isinstance(fan_obj, dict):
                    continue
                speed_rpm_raw = fan_obj.get("value")
                speed_rpm = int(speed_rpm_raw) if speed_rpm_raw and int(speed_rpm_raw) > 0 else None
                speed_pct_raw = fan_obj.get("percentage")
                speed_pct = int(speed_pct_raw) if speed_pct_raw and int(speed_pct_raw) > 0 else None
                active = bool(fan_obj.get("active", False))
                fans.append(FanInfo(
                    fan_id=i + 1,
                    name=f"Fan {i + 1}",
                    speed_rpm=speed_rpm,
                    speed_percent=speed_pct,
                    status="normal" if active else "off",
                ))

        return SystemDiagnostics(
            temperature=temperature,
            temperature_threshold=temperature_threshold,
            fans=fans,
        )

    async def get_device_info(self) -> DeviceInfo:
        """GET /cgi-bin/MANGA/api.cgi?func=status.system.info&infoType=device.

        Port of getDeviceInfo(). Returns partial data on error.
        """
        path = "/cgi-bin/MANGA/api.cgi?func=status.system.info&infoType=device"
        try:
            data = await self._manga_get(path)
        except PeplinkConnectionError:
            return DeviceInfo(serial_number="unknown", model="unknown")

        if not isinstance(data, dict) or data.get("stat") != "ok":
            return DeviceInfo(serial_number="unknown", model="unknown")

        resp = data.get("response") or data
        device_obj = resp.get("device") if isinstance(resp, dict) else None
        if not isinstance(device_obj, dict):
            return DeviceInfo(serial_number="unknown", model="unknown")

        return DeviceInfo(
            serial_number=device_obj.get("serialNumber", "unknown"),
            model=device_obj.get("model", "unknown"),
            hardware_version=device_obj.get("hardwareRevision") or device_obj.get("hardwareVersion"),
        )

    async def get_sfc_quota(self) -> SfcQuota:
        """Fetch SpeedFusion Connect data allowance from the web-admin vars blob.

        Source: /cgi-bin/MANGA/index.cgi?mode=js (the web-UI ``$.extend(window,…)``
        variables), which is not exposed by the REST API and needs the web-admin
        session.  Fields are pulled individually (the blob is a JS object literal,
        not strict JSON).  Returns a default SfcQuota (has_profile=False) when the
        endpoint is unavailable, the device has no SFC profile, or no web
        credentials are configured.
        """
        try:
            text = await self._manga_get("/cgi-bin/MANGA/index.cgi?mode=js")
        except PeplinkConnectionError:
            return SfcQuota()
        if not isinstance(text, str):
            return SfcQuota()

        def _num(key: str) -> int | None:
            m = re.search(rf'"{key}"\s*:\s*(\d+)', text)
            return int(m.group(1)) if m else None

        def _flag(key: str) -> bool:
            return re.search(rf'"{key}"\s*:\s*true', text) is not None

        def _txt(key: str) -> str | None:
            m = re.search(rf'"{key}"\s*:\s*"([^"]*)"', text)
            return m.group(1) if m else None

        return SfcQuota(
            has_profile=_flag("has_sfc_profile"),
            quota_mb=_num("support_sfwan_quota_mb"),
            expiry=_num("support_sfwan_expiry"),
            expiry_date=_txt("support_sfwan_expiry_date"),
            limit=_num("support_sfwan_limit"),
            license_valid=_flag("support_sfwan_license_valid"),
        )

    async def get_traffic_stats(self) -> dict[int, tuple[float, float]]:
        """GET /cgi-bin/MANGA/api.cgi?func=status.traffic  Port of getTrafficStats().

        Returns {connId: (download_mbps, upload_mbps)}.
        Source: kbps values from API converted to Mbps (÷1000).
        """
        path = "/cgi-bin/MANGA/api.cgi?func=status.traffic"
        try:
            data = await self._request("GET", path)
        except (PeplinkConnectionError, PeplinkApiError):
            return {}

        if not isinstance(data, dict) or data.get("stat") != "ok":
            return {}

        resp = data.get("response") or data
        if not isinstance(resp, dict):
            return {}

        bandwidth = resp.get("bandwidth", {})
        if not isinstance(bandwidth, dict):
            return {}

        result: dict[int, tuple[float, float]] = {}
        for key, conn_data in bandwidth.items():
            conn_id = _parse_conn_id_key(key)
            if conn_id is None or not isinstance(conn_data, dict):
                continue
            overall = conn_data.get("overall", {})
            if not isinstance(overall, dict):
                continue
            # API returns kbps, plugin converts to Mbps by dividing by 1000
            dl_mbps = (overall.get("download") or 0) / 1000.0
            ul_mbps = (overall.get("upload") or 0) / 1000.0
            result[conn_id] = (dl_mbps, ul_mbps)

        return result

    async def get_location(self) -> LocationInfo | None:
        """GET /api/info.location  Port of getLocation().

        Returns None if GPS is unavailable or has no fix (not an error).
        """
        try:
            data = await self._request("GET", "/api/info.location")
        except (PeplinkConnectionError, PeplinkApiError):
            return None

        if not isinstance(data, dict) or data.get("stat") != "ok":
            return None

        resp = data.get("response")
        if not isinstance(resp, dict):
            return None

        # Try nested "location" object, fall back to response root
        loc_obj = resp.get("location") or resp
        if not isinstance(loc_obj, dict):
            return None

        if "latitude" not in loc_obj and "longitude" not in loc_obj:
            return None

        def _opt_float(d: dict, key: str) -> float | None:
            val = d.get(key)
            if val is None:
                return None
            try:
                f = float(val)
                return None if (f != f) else f   # NaN check
            except (TypeError, ValueError):
                return None

        return LocationInfo(
            latitude=_opt_float(loc_obj, "latitude"),
            longitude=_opt_float(loc_obj, "longitude"),
            altitude=_opt_float(loc_obj, "altitude"),
            speed=_opt_float(loc_obj, "speed"),
            heading=_opt_float(loc_obj, "heading"),
            accuracy=_opt_float(loc_obj, "accuracy"),
            timestamp=loc_obj.get("timestamp"),
        )

    async def test_connection(self) -> None:
        """Attempt to authenticate. Raises PeplinkAuthError or PeplinkConnectionError on failure.

        Used by config_flow to validate credentials before saving the entry.
        """
        self._clear_auth_state()
        await self._ensure_connected(force=True)

    async def test_web_login(self) -> bool:
        """Validate the web-admin (MANGA) credentials.

        These power the /cgi-bin/MANGA/* endpoints (SpeedFusion Connect data,
        thermal/fan diagnostics) and are independent of the primary REST auth.
        Returns True if a web-admin session could be established.
        """
        self._web_cookie = None
        return await self._web_login()


# ===== PARSING HELPERS =====

def _to_int(value: Any) -> int | None:
    """Convert a string or int to int, returning None on failure."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    """Convert to float, returning None on failure."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_conn_id_key(value: Any) -> int | None:
    """Parse WAN connection ID keys.

    Normally keys are numeric strings (e.g. "5"). Some firmware variants can
    return prefixed keys (e.g. "vwan5"); in that case, use the first number.
    """
    parsed = _to_int(value)
    if parsed is not None:
        return parsed
    if not isinstance(value, str):
        return None
    match = re.search(r"\d+", value)
    return int(match.group(0)) if match else None


def _parse_wan_connection(conn_id: int, data: dict) -> WanConnection:
    """Parse a single WAN connection from the API response dict.

    Port of WanConnection.fromJson() in PeplinkModels.kt.
    """
    wan_type = _determine_wan_type(data)
    enabled = bool(data.get("enable", False))
    message = data.get("message") or data.get("status")

    cellular: CellularInfo | None = None
    if wan_type == WAN_TYPE_CELLULAR and isinstance(data.get("cellular"), dict):
        cellular = _parse_cellular_info(data["cellular"])

    wifi: WifiInfo | None = None
    if wan_type == WAN_TYPE_WIFI and isinstance(data.get("wifi"), dict):
        wifi = _parse_wifi_info(data["wifi"])

    return WanConnection(
        conn_id=conn_id,
        name=data.get("name") or f"WAN {conn_id}",
        wan_type=wan_type,
        enabled=enabled,
        message=message,
        priority=_to_int(data.get("priority")) if "priority" in data else None,
        uptime=_to_int(data.get("uptime")) if "uptime" in data else None,
        ip=data.get("ip") or None,
        status_led=data.get("statusLed") or None,
        port_id=_to_int(data.get("portId")),
        cellular=cellular,
        wifi=wifi,
    )


def _determine_wan_type(data: dict) -> str:
    """Port of WanConnection.determineWanType()."""
    if "cellular" in data:
        return WAN_TYPE_CELLULAR
    if "wifi" in data:
        return WAN_TYPE_WIFI
    name = (data.get("name") or "").lower()
    if "vwan" in name:
        return WAN_TYPE_VWAN
    if "ethernet" in name:
        return WAN_TYPE_ETHERNET
    return WAN_TYPE_UNKNOWN


def _parse_cellular_info(data: dict) -> CellularInfo:
    """Port of CellularInfo.fromJson()."""
    # Signal: prefer signalStrength, fall back to signalLevel, then signal.level
    signal: int | None = None
    if "signalStrength" in data:
        signal = _to_int(data["signalStrength"])
    elif "signalLevel" in data:
        signal = _to_int(data["signalLevel"])
    elif isinstance(data.get("signal"), dict):
        signal = _to_int(data["signal"].get("level"))

    # Carrier: may be a dict {"name": ...} or plain string
    carrier_raw = data.get("carrier")
    if isinstance(carrier_raw, dict):
        carrier = carrier_raw.get("name")
    else:
        carrier = carrier_raw or None

    network = data.get("networkType") or data.get("mobileType") or None

    # Carrier components and signal metrics from rat[].band[]
    components: list[CellBand] = []
    for rat in (data.get("rat") or []):
        if not isinstance(rat, dict):
            continue
        for band in (rat.get("band") or []):
            if not isinstance(band, dict) or not (band.get("name") or band.get("channel")):
                continue
            sig = band.get("signal") if isinstance(band.get("signal"), dict) else {}
            components.append(CellBand(
                name=str(band.get("name") or "Unknown"),
                rat=rat.get("name") or None,
                earfcn=_to_int(band.get("channel")),
                pci=_to_int(band.get("pci")),
                bandwidth_mhz=channel_width_mhz(band.get("channelWidth")),
                rssi=_to_float(sig.get("rssi")),
                rsrp=_to_float(sig.get("rsrp")),
                rsrq=_to_float(sig.get("rsrq")),
                sinr=_to_float(sig.get("sinr")),
            ))
    bands = [c.name for c in components]
    rssi = next((_to_int(c.rssi) for c in components if c.rssi is not None), None)
    rsrp = next((_to_int(c.rsrp) for c in components if c.rsrp is not None), None)

    sims = data.get("sim") if isinstance(data.get("sim"), dict) else {}
    active_sim = next(
        (str(k) for k, v in sims.items() if isinstance(v, dict) and v.get("active")), None
    )
    tower = data.get("cellTower") if isinstance(data.get("cellTower"), dict) else {}

    return CellularInfo(
        module_name=data.get("moduleName") or "Cellular Modem",
        signal_strength=signal,
        signal_quality=_to_int(data.get("signalQuality")) if "signalQuality" in data else None,
        carrier=carrier,
        network_type=network,
        band=data.get("band") or None,
        carrier_aggregation=bool(data.get("carrierAggregation", False)),
        bands=bands,
        rssi_dbm=rssi,
        rsrp_dbm=rsrp,
        components=components,
        modem_model=data.get("model") or None,
        modem_manufacturer=data.get("manufacturer") or None,
        modem_firmware=data.get("firmware") or None,
        modem_hardware=data.get("hardwareRevision") or None,
        network_mode=data.get("networkMode") or None,
        data_technology=data.get("dataTechnology") or None,
        active_sim=active_sim,
        cell_id=_to_int(tower.get("cellId")),
        tac=_to_int(tower.get("tac")),
        mcc=str(data["mcc"]) if data.get("mcc") not in (None, "") else None,
        mnc=str(data["mnc"]) if data.get("mnc") not in (None, "") else None,
    )


def _parse_wifi_info(data: dict) -> WifiInfo:
    """Port of WifiInfo.fromJson()."""
    signal: int | None = None
    if "signalStrength" in data:
        signal = _to_int(data["signalStrength"])
    elif isinstance(data.get("signal"), dict):
        signal = _to_int(data["signal"].get("level"))

    return WifiInfo(
        ssid=data.get("ssid") or None,
        frequency=data.get("frequency") or None,
        signal_strength=signal,
        channel=_to_int(data.get("channel")) if "channel" in data else None,
    )


def _parse_wan_usage(conn_id: int, data: dict) -> WanUsage:
    """Port of WanUsage.fromJson().

    Detects multi-SIM structure by checking for nested integer keys.
    """
    has_nested_sims = any(_to_int(k) is not None for k in data)

    sim_slots: dict[int, SimSlotInfo] | None = None
    if has_nested_sims:
        sim_slots = {}
        for key, slot_data in data.items():
            slot_id = _to_int(key)
            if slot_id is not None and isinstance(slot_data, dict):
                sim_slots[slot_id] = _parse_sim_slot(slot_id, slot_data)

    return WanUsage(
        conn_id=conn_id,
        enabled=bool(data.get("enable", False)),
        usage_mb=_to_int(data.get("usage")) if not has_nested_sims and "usage" in data else None,
        limit_mb=_to_int(data.get("limit")) if not has_nested_sims and "limit" in data else None,
        percent=_to_int(data.get("percent")) if not has_nested_sims and "percent" in data else None,
        unit=data.get("unit") if not has_nested_sims else None,
        start_date=data.get("start") if not has_nested_sims else None,
        sim_slots=sim_slots,
    )


def _parse_sim_slot(slot_id: int, data: dict) -> SimSlotInfo:
    """Port of SimSlotInfo.fromJson()."""
    return SimSlotInfo(
        slot_id=slot_id,
        enabled=bool(data.get("enable", False)),
        has_usage_tracking="usage" in data,
        usage_mb=_to_int(data.get("usage")) if "usage" in data else None,
        limit_mb=_to_int(data.get("limit")) if "limit" in data else None,
        percent=_to_int(data.get("percent")) if "percent" in data else None,
        start_date=data.get("start") or None,
    )
