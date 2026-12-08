"""Dreo provider (Dreo's cloud "open API") — tower, pedestal, circulation and ceiling fans.

Device ids are `dreo:<deviceSn>`, the serial number Dreo assigns the device. It survives renames.

Dreo devices have no local API, so everything goes through Dreo's cloud, the same API Dreo's own
Home Assistant integration (hass-dreoverse / pydreo-cloud) uses. Credentials are your Dreo app login,
DREO_USERNAME and DREO_PASSWORD in .env. The password is sent MD5-hashed, as the API requires.

Supported: power, fan speed (the model's own levels, e.g. 1-6 or 1-12), oscillation where the fan has it, and
the model's own modes (config.preset_modes, e.g. Normal / Natural / Sleep / Auto).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time

import aiohttp

from errors import DeviceError, ProviderError

log = logging.getLogger("dreo")

BASE_URL = "https://open-api-us.dreo-tech.com"
EU_BASE_URL = "https://open-api-eu.dreo-tech.com"
# Public client credentials of Dreo's open API (shipped in Dreo's pydreo-cloud library).
CLIENT_ID = "89ef537b2202481aaaf9077068bcb0c9"
CLIENT_SECRET = "41b20a1f60e9499e89c8646c31f93ea1"
HEADERS = {"Content-Type": "application/json", "UA": "openapi/1.0.0"}
TIMEOUT = aiohttp.ClientTimeout(total=8)

FAN_TYPES = {"fan", "circulation_fan", "ceiling_fan", "rgblight_ceiling_fan"}
DEVICE_LIST_MAX_AGE = 600  # s
STATUS_MAX_AGE = 8  # s; the cloud rate-limits, so don't poll every fan on every refresh
DEFAULT_SPEED_RANGE = (1, 6)
# Modes Dreo's cloud lists for some models that the Dreo app doesn't offer (e.g. "Custom" on the DR-HAF001S).
# Hidden unless the fan is in one right now; they can still be set through the API.
HIDDEN_MODES = {"custom"}


class DreoAuthError(ProviderError):
    pass


class DreoProvider:
    name = "dreo"

    def __init__(self, username: str, password: str, session: aiohttp.ClientSession):
        self.username = (username or "").strip()
        self.password = password or ""
        self.session = session
        self.token: str | None = None
        self.endpoint = BASE_URL
        self.devices: dict[str, dict] = {}  # deviceSn -> entry from /api/device/list
        self.states: dict[str, tuple[float, dict]] = {}  # deviceSn -> (monotonic, state)
        self.listed = 0.0
        self.last_error: str | None = None
        self._login_lock = asyncio.Lock()
        self._login_failed: tuple[float, str] | None = None  # don't retry a rejected login on every refresh
        self._list_lock = asyncio.Lock()

    @property
    def has_credentials(self) -> bool:
        return bool(self.username and self.password)

    # ---------- HTTP ----------
    @staticmethod
    def _ts() -> int:
        return int(time.time() * 1000)

    async def _call(self, method: str, url: str, params: dict | None = None, body: dict | None = None,
                    token: str | None = None):
        headers = dict(HEADERS)
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with self.session.request(method, url, params={"timestamp": self._ts(), **(params or {})},
                                            json=body, headers=headers, timeout=TIMEOUT) as r:
                status = r.status
                data = await r.json(content_type=None) if status == 200 else None
        except asyncio.TimeoutError:
            raise ProviderError("Dreo cloud timed out")
        except (aiohttp.ClientError, ValueError) as e:
            raise ProviderError(f"Dreo cloud unreachable: {e}")
        if status == 401:
            raise DreoAuthError("Dreo rejected the login (check DREO_USERNAME / DREO_PASSWORD in .env)")
        if status == 429:
            raise ProviderError("Dreo cloud rate limit hit; try again in a minute")
        if status != 200:
            raise ProviderError(f"Dreo cloud error (HTTP {status})")
        if not isinstance(data, dict):
            raise ProviderError("Dreo cloud returned an unexpected response")
        if data.get("code") != 0:
            msg = data.get("msg") or f"error {data.get('code')}"
            if "token" in str(msg).lower() or data.get("code") in (401, 10001, 10002):
                raise DreoAuthError(f"Dreo: {msg}")
            raise ProviderError(f"Dreo: {msg}")
        return data.get("data")

    async def _login(self):
        if not self.has_credentials:
            raise ProviderError("Add DREO_USERNAME and DREO_PASSWORD to .env (Settings → Dreo)")
        if self._login_failed and time.monotonic() - self._login_failed[0] < 300:
            raise DreoAuthError(self._login_failed[1])
        try:
            await self._login_once()
            self._login_failed = None
        except DreoAuthError as e:
            self._login_failed = (time.monotonic(), str(e))
            raise

    async def _login_once(self):
        body = {
            "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "openapi", "scope": "all",
            "email": self.username, "password": hashlib.md5(self.password.encode()).hexdigest(),  # noqa: S324
        }
        try:
            data = await self._call("POST", BASE_URL + "/api/oauth/login", body=body)
        except DreoAuthError:
            raise
        except ProviderError as e:
            if "Dreo:" in str(e):  # a business error on login means bad credentials
                raise DreoAuthError(f"{e} (check DREO_USERNAME / DREO_PASSWORD in .env)")
            raise
        token = (data or {}).get("access_token")
        if not token:
            raise DreoAuthError("Dreo login returned no token")
        # The token carries its region as a suffix ("<token>:EU"), which picks the API host.
        token, _, region = token.partition(":")
        self.endpoint = EU_BASE_URL if region.upper() == "EU" else BASE_URL
        self.token = token
        log.info("logged in to Dreo cloud (%s)", region.upper() or "US")

    async def _api(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        """Authenticated call; logs in first and once more if the token expired."""
        for attempt in range(2):
            if not self.token:
                async with self._login_lock:
                    if not self.token:
                        await self._login()
            token = self.token
            try:
                return await self._call(method, self.endpoint + path, params, body, token=token)
            except DreoAuthError:
                if attempt or self.token != token:
                    raise
                self.token = None  # expired: log in again and retry

    # ---------- devices ----------
    async def _list_devices(self, max_age: float = DEVICE_LIST_MAX_AGE):
        async with self._list_lock:
            if self.devices and time.monotonic() - self.listed < max_age:
                return
            data = await self._api("GET", "/api/device/list")
            rows = data if isinstance(data, list) else (data or {}).get("list") or []
            new = {}
            for d in rows:
                sn = d.get("deviceSn")
                if sn and d.get("deviceType") in FAN_TYPES:
                    new[sn] = d
                    if isinstance(d.get("state"), dict):
                        self.states[sn] = (time.monotonic(), d["state"])
            self.devices, self.listed = new, time.monotonic()
            log.info("dreo: %d fans (%d devices on the account)", len(new), len(rows))

    async def _state(self, sn: str, max_age: float = STATUS_MAX_AGE) -> dict:
        cached = self.states.get(sn)
        if cached and time.monotonic() - cached[0] < max_age:
            return cached[1]
        state = await self._api("GET", "/api/device/state", params={"deviceSn": sn})
        state = state if isinstance(state, dict) else {}
        self.states[sn] = (time.monotonic(), state)
        return state

    @staticmethod
    def _speed_range(d: dict, state: dict | None = None) -> tuple[int, int]:
        """The model's speed levels. Dreo's device list carries them as config.speed_range (e.g. [1, 4] for
        the small DR-HAF001S, [1, 12] for tower fans); newer models nest them under config.fan_entity_config."""
        conf = d.get("config") or {}
        for r in (conf.get("speed_range"), (conf.get("fan_entity_config") or {}).get("speed_range")):
            if isinstance(r, (list, tuple)) and len(r) >= 2:
                try:
                    lo, hi = int(r[0]), int(r[1])
                    if hi > lo:
                        return lo, hi
                except (TypeError, ValueError):
                    pass
        # Unknown model: assume the default, but never less than the speed the fan reports.
        speed = (state or {}).get("speed")
        hi = max(DEFAULT_SPEED_RANGE[1], int(speed) if isinstance(speed, (int, float)) else 0)
        return DEFAULT_SPEED_RANGE[0], hi

    @staticmethod
    def _modes(d: dict) -> list[str]:
        """The model's modes, as the device list gives them: config.preset_modes (e.g. ["Normal", "Natural",
        "Sleep", "Auto"]), or config.fan_entity_config.preset_modes on newer models. Empty if it has none."""
        conf = d.get("config") or {}
        for m in (conf.get("preset_modes"), (conf.get("fan_entity_config") or {}).get("preset_modes")):
            if isinstance(m, (list, tuple)) and m:
                return [str(x) for x in m if isinstance(x, (str, int)) and str(x)]
        return []

    @staticmethod
    def _power_key(state: dict) -> str:
        """Older fans report/accept power as `poweron`, newer ones as `power_switch`."""
        return "power_switch" if "power_switch" in state else "poweron"

    def _describe(self, sn: str, state: dict | None) -> dict:
        d = self.devices.get(sn, {})
        state = state or {}
        lo, hi = self._speed_range(d, state)
        online = bool(state.get("connected", False))
        on = bool(state.get(self._power_key(state), False)) and online
        speed = state.get("speed")
        mode = state.get("mode")
        modes = [m for m in self._modes(d)
                 if m.lower() not in HIDDEN_MODES or m.lower() == str(mode or "").lower()]
        return {
            "id": f"dreo:{sn}",
            "provider": "dreo",
            "name": d.get("deviceName") or d.get("model") or sn,
            "kind": "fan",
            "model": d.get("model"),
            "online": online,
            "on": on,
            "brightness": None,
            "color": None,
            "color_temp": None,
            "speed": int(speed) if isinstance(speed, (int, float)) else None,
            "oscillating": bool(state["oscillate"]) if "oscillate" in state else None,
            "mode": str(mode) if modes and mode not in (None, "") else None,
            "capabilities": {
                "dimmable": False, "color": False, "color_temp": False, "color_temp_range": None, "rename": False,
                "speed": "speed" in state or "speed_range" in (d.get("config") or {})
                         or "fan_entity_config" in (d.get("config") or {}),
                "speed_range": [lo, hi],
                "oscillate": "oscillate" in state,
                "modes": modes or None,
            },
            "native_id": sn,
        }

    async def list(self) -> list[dict]:
        if not self.has_credentials:
            return []
        try:
            await self._list_devices()
        except ProviderError as e:
            self.last_error = str(e)
            raise
        sns = list(self.devices)
        res = await asyncio.gather(*(self._state(sn) for sn in sns), return_exceptions=True)
        out, errs = [], []
        for sn, r in zip(sns, res):
            if isinstance(r, BaseException):
                errs.append(str(r))
                cached = self.states.get(sn)
                out.append(self._describe(sn, cached[1] if cached else {"connected": False}))
            else:
                out.append(self._describe(sn, r))
        self.last_error = errs[0] if errs else None
        return out

    async def set(self, dev_id: str, cmd: dict) -> dict:
        sn = dev_id.removeprefix("dreo:")
        await self._list_devices()
        if sn not in self.devices:
            await self._list_devices(max_age=0)  # maybe a newly added fan
        if sn not in self.devices:
            raise DeviceError("Dreo fan not found on your account", status=404)
        d = self.devices[sn]
        name = d.get("deviceName") or sn
        if cmd.get("name"):
            raise DeviceError("Dreo fans are renamed in the Dreo app")
        for k, label in (("brightness", "is a fan, not a light"), ("color", "does not support color"),
                         ("color_temp", "does not support color temperature")):
            if cmd.get(k) not in (None, ""):
                raise DeviceError(f"{name} {label}")

        state = await self._state(sn, max_age=0 if cmd.get("toggle") else STATUS_MAX_AGE)
        if not state.get("connected", False):
            raise DeviceError(f"{name} is offline (unplugged or off Wi-Fi?)", status=503)
        power = self._power_key(state)
        desired: dict = {}
        if cmd.get("toggle"):
            desired[power] = not bool(state.get(power))
        if cmd.get("on") is not None:
            desired[power] = bool(cmd["on"])
        if desired.get(power) is not False:
            if cmd.get("speed") not in (None, ""):
                lo, hi = self._speed_range(d, state)
                desired["speed"] = max(lo, min(hi, int(math.ceil(float(cmd["speed"])))))
            if cmd.get("oscillate") is not None:
                if "oscillate" not in state:
                    raise DeviceError(f"{name} does not oscillate")
                desired["oscillate"] = bool(cmd["oscillate"])
            if cmd.get("mode") not in (None, ""):
                modes = self._modes(d)
                # Match case-insensitively but send the spelling the model uses.
                mode = next((m for m in modes if m.lower() == str(cmd["mode"]).strip().lower()), None)
                if not modes:
                    raise DeviceError(f"{name} has no modes")
                if mode is None:
                    raise DeviceError(f"{name} has no mode \"{cmd['mode']}\" (it has {', '.join(modes)})")
                desired["mode"] = mode
            if any(k in desired for k in ("speed", "oscillate", "mode")) and not state.get(power):
                desired[power] = True  # settings only stick while the fan runs
        if desired:
            try:
                await self._api("POST", "/api/device/control", body={"devicesn": sn, "desired": desired})
            except ProviderError as e:
                raise DeviceError(f"{name}: {e}", status=503)
            # The cloud reports the new state a moment later; show what we asked for meanwhile.
            self.states[sn] = (time.monotonic(), {**state, **desired})
        return self._describe(sn, self.states[sn][1])

    async def test(self) -> dict:
        t0 = time.perf_counter()
        if not self.has_credentials:
            return {"ok": False, "has_credentials": False, "latency_ms": 0, "device_count": 0, "online_count": 0,
                    "devices": [], "error": "Add DREO_USERNAME and DREO_PASSWORD to .env"}
        self.token, self._login_failed = None, None
        self.states.clear()
        try:
            await self._list_devices(max_age=0)
            devices = await self.list()
        except ProviderError as e:
            return {"ok": False, "has_credentials": True, "latency_ms": round((time.perf_counter() - t0) * 1000),
                    "device_count": 0, "online_count": 0, "devices": [], "error": str(e)}
        online = [d for d in devices if d["online"]]
        return {
            "ok": True,
            "has_credentials": True,
            "latency_ms": round((time.perf_counter() - t0) * 1000),
            "device_count": len(devices),
            "online_count": len(online),
            "devices": sorted(d["name"] for d in devices),
            "error": self.last_error,
        }
