"""library for communicating with a Enet Smart Home server from Jung / Gira"""

# Copyright:
# https://github.com/mnordseth/enet-homeassistant/blob/main/custom_components/enet/aioenet.py

import asyncio
import logging
import re
import ssl
import time
import aiohttp

log = logging.getLogger(__name__)

URL_MANAGEMENT = "/jsonrpc/management"
URL_VIZ = "/jsonrpc/visualization"
URL_COM = "/jsonrpc/commissioning"
URL_TELEGRAM = URL_COM + "/app_telegrams"
URL_SCENE = "/jsonrpc/visualization/app_scene"


_SENSITIVE_KEYS = ("pass", "token", "cookie", "session", "secret", "auth", "credential")
# Results of these methods are never logged, even at DEBUG level.
_SENSITIVE_METHODS = ("userLogin", "setClientRole", "getAccount")
_SECRET_TEXT = re.compile(
    r"(?i)(pass\w*|token|cookie|session\w*|secret|auth\w*)(['\"]?\s*[:=]\s*)['\"]?(?:bearer\s+)?[^\s,'\"}]+"
)

# Event stream timing. The server is documented (by other clients) to hold a
# requestEvents call for about 30 s; the bound and freshness limit below are
# conservative assumptions, not protocol guarantees. aiohttp's default total
# timeout (300 s) is longer than the long poll, so the explicit bound applies.
LONG_POLL_TIMEOUT = 60.0
STREAM_MAX_AGE = 90.0  # push counts as unhealthy without a valid response this long
EVENT_MIN_CYCLE = 1.0
EVENT_IDLE_DELAY = 5.0
EVENT_MAX_BACKOFF = 60.0


def _redact(value):
    """Return a copy of a JSON structure with credential-like fields masked."""
    if isinstance(value, dict):
        return {
            k: "***"
            if any(word in str(k).lower() for word in _SENSITIVE_KEYS)
            else _redact(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


class AuthError(Exception):
    pass


class EnetIdleTimeout(Exception):
    """requestEvents ended without events (JSON-RPC -29999, server timeout)."""


class EnetRequestError(Exception):
    """Raised when the eNet server answers a request with an error."""


class EnetCommandError(EnetRequestError):
    """Raised when the eNet server rejects or fails to accept a command."""


class EnetClient:
    """Client for communicating with a Enet Smart Home Server from Jung / Gira"""

    def __init__(self, url, user, passwd):
        self.user = user
        self.passwd = passwd
        if url.endswith("/"):
            url = url[:-1]
        # Ensure URL has a scheme
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        self.baseurl = url
        self._session = None
        self._debug_requests = False
        self._api_counter = 1
        self._cookie = ""
        self._last_telegram_ts = {}
        self._raw_json = {}
        self.devices = []
        # Push (event) support: function UID -> callbacks
        self._subscriptions = {}
        self._registered = {}  # function UID -> (login generation, monotonic time)
        self._register_failed = set()
        self._login_generation = 0
        self._login_complete = True  # False while a login is in progress/failed
        self._stream_epoch = None  # monotonic time the stream last became healthy
        self._last_stream_ok = None  # monotonic time of the last valid response
        self._stream_generation = 0  # login generation of that response
        self._events_task = None
        self._stream_listeners = []  # called when push can no longer be trusted
        self._login_lock = asyncio.Lock()
        self._long_poll_timeout = LONG_POLL_TIMEOUT

    @staticmethod
    def _build_ssl_context():
        """Build an SSL context with verification disabled.

        This performs blocking I/O (loading default certs) and must not be
        called directly from the event loop.
        """
        ssl_context = ssl.create_default_context()
        ssl_context.check_hostname = False
        ssl_context.verify_mode = ssl.CERT_NONE
        return ssl_context

    async def _get_session(self):
        """Get or create aiohttp session with SSL verification disabled."""
        if self._session is None:
            ssl_context = await asyncio.to_thread(self._build_ssl_context)
            connector = aiohttp.TCPConnector(ssl=ssl_context)
            # The Enet server is typically addressed by IP. aiohttp's default
            # cookie jar refuses to store cookies for IP-address hosts, which
            # silently drops the session cookie set by userLogin and causes
            # subsequent requests (e.g. setClientRole) to fail with AuthError.
            cookie_jar = aiohttp.CookieJar(unsafe=True)
            self._session = aiohttp.ClientSession(connector=connector, cookie_jar=cookie_jar)
        return self._session

    async def _close_session(self):
        """Close the aiohttp session."""
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _now(self):
        return time.monotonic()

    async def _sleep(self, seconds):
        await asyncio.sleep(seconds)

    def auth_if_needed(func):
        async def auth_wrapper(self, *args, **kwargs):
            generation = self._login_generation
            try:
                return await func(self, *args, **kwargs)
            except AuthError:
                # Simultaneous requests (polling, commands, event stream) may
                # all fail at once; only the first one logs in again.
                async with self._login_lock:
                    if self._login_generation == generation or not self._login_complete:
                        log.warning("Trying to re-authenticate...")
                        await self.simple_login()

            return await func(self, *args, **kwargs)

        return auth_wrapper

    @auth_if_needed
    async def request(self, url, method, params, get_raw=False):
        return await self._do_request(url, method, params, get_raw)

    async def _do_request(self, url, method, params, get_raw=False):
        req = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
            "id": str(self._api_counter),
        }
        self._api_counter += 1
        log.debug("Requesting %s%s %s", self.baseurl, url, method)
        session = await self._get_session()
        async with session.post(f"{self.baseurl}{url}", json=req) as response:
            if get_raw:
                return response
            if response.status >= 400:
                log.warning(
                    "Request to %s failed with status %s",
                    response.url,
                    response.status,
                )
                return response

            json_data = await response.json()
            if (
                "error" in json_data
                and method == "requestEvents"
                and isinstance(json_data["error"], dict)
                and json_data["error"].get("code") == -29999
            ):
                # Real hardware ends an idle long poll after ~30 s this way
                # (upstream clients treat it as a timeout as well). Only for
                # requestEvents; -29999 of other methods stays an error.
                log.debug("requestEvents ended without events (server timeout)")
                raise EnetIdleTimeout
            if "error" in json_data:
                error = _redact(json_data["error"])
                e = "-> {} {} returned error: {}".format(url, method, error)
                log.warning(
                    "eNet server returned error for %s %s: %s", url, method, error
                )
                if json_data["error"]["code"] in (-29998, -29997):
                    raise (AuthError)
                else:
                    raise EnetRequestError(e)
            else:
                if self._debug_requests:
                    if method in _SENSITIVE_METHODS:
                        log.debug("-> %s %s returned (redacted)", url, method)
                    else:
                        log.debug(
                            "-> %s %s returned: %s",
                            url,
                            method,
                            _redact(json_data["result"]),
                        )
            return json_data["result"]

    async def simple_login(self):
        """Login to the Enet Server"""
        # The old server session ends with userLogin, so its subscriptions are
        # obsolete from here on. The new session only counts as established
        # once setClientRole succeeded; a failure leaves it incomplete.
        self._login_generation += 1
        self._login_complete = False
        self._notify_stream_lost()  # events of the old session are obsolete
        params = dict(userName=self.user, userPassword=self.passwd)
        await self._do_request(URL_MANAGEMENT, "userLogin", params)
        await self._do_request(
            URL_MANAGEMENT, "setClientRole", dict(clientRole="CR_VISU")
        )
        self._login_complete = True

    # ---- push (event) support -------------------------------------------
    #
    # Protocol assumptions (taken from the eNet JSON-RPC usage of other
    # clients, NOT verified on real hardware):
    #  * registerEventOutputDeviceFunctionCalled {"deviceFunctionUID": uid}
    #    subscribes the current server session to one output function.
    #  * requestEvents (params null) is a long poll: it blocks for roughly 30 s
    #    without events and returns at once when events are queued. The
    #    result is {"events": [...]}; an empty list is a valid heartbeat.
    #  * Subscriptions belong to the login session; a new login drops them.
    # This is still plain HTTP request/response. The integration opens every
    # connection itself; the server never connects to Home Assistant.

    def async_subscribe(self, function_uid, callback):
        """Call callback(values) when the server reports a value for this
        output device function. Returns an unsubscribe function.

        The server-side registration is done by the event loop (run_events).
        """
        self._subscriptions.setdefault(function_uid, []).append(callback)

        def unsubscribe():
            callbacks = self._subscriptions.get(function_uid, [])
            if callback in callbacks:
                callbacks.remove(callback)
            if not callbacks:
                self._subscriptions.pop(function_uid, None)

        return unsubscribe

    def async_add_stream_listener(self, callback):
        """Call ``callback()`` whenever the event stream stops being trustworthy.

        That is: the stream failed or was stopped, the login session changed,
        or the stream recovered after an outage (events of the gap are lost).
        Returns a function that removes the listener.
        """
        self._stream_listeners.append(callback)

        def remove():
            if callback in self._stream_listeners:
                self._stream_listeners.remove(callback)

        return remove

    def _notify_stream_lost(self):
        for listener in list(self._stream_listeners):
            try:
                listener()
            except Exception as err:  # noqa: BLE001 - never break the stream
                log.warning(
                    "Error in eNet stream listener: %s", self._safe_error(err)
                )

    def push_since(self, function_uid):
        """Monotonic time at which events for this function became active.

        None unless the function is registered in the *current* login session
        and the event stream delivered a valid response recently. A state read
        that started after this time cannot have missed a later event.
        """
        entry = self._registered.get(function_uid)
        if (
            entry is None
            or entry[0] != self._login_generation
            or not self._login_complete
        ):
            return None
        if (
            self._last_stream_ok is None
            or self._stream_generation != self._login_generation
            or self._now() - self._last_stream_ok > STREAM_MAX_AGE
        ):
            return None
        # After a stream outage the registration time is not enough: events of
        # the gap may be lost, so a read must start after the stream recovered.
        return max(entry[1], self._stream_epoch or 0)

    def push_active(self, function_uid):
        """True while events for this function are registered and flowing."""
        return self.push_since(function_uid) is not None

    def start_events(self, create_task=None):
        """Start the background event loop (idempotent)."""
        if self._events_task is None or self._events_task.done():
            create_task = create_task or (
                lambda coro, name: asyncio.get_running_loop().create_task(
                    coro, name=name
                )
            )
            self._events_task = create_task(self.run_events(), "enet events")

    async def stop_events(self):
        """Stop the event loop; entities fall back to polling."""
        task, self._events_task = self._events_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - shutting down
                pass
        self._mark_stream_down()

    def _mark_stream_down(self):
        # Without a valid response the server session state is unknown, so
        # registrations are repeated before push is trusted again.
        self._last_stream_ok = None
        self._stream_epoch = None
        self._registered.clear()
        self._notify_stream_lost()

    def _safe_error(self, err):
        """Describe an exception without credentials, tokens or cookies."""
        text = f"{type(err).__name__}: {err}"
        for secret in (self.passwd, self._cookie):
            if secret and len(str(secret)) >= 4:  # tiny values would mangle the text
                text = text.replace(str(secret), "***")
        return _SECRET_TEXT.sub(r"\1\2***", text)

    async def _register_events(self):
        """Register every subscribed function in the current login session."""
        for _ in range(2):  # a second pass if a re-login invalidated the first
            restart = False
            for uid in list(self._subscriptions):
                entry = self._registered.get(uid)
                if entry is not None and entry[0] == self._login_generation:
                    continue
                generation = self._login_generation
                try:
                    await self.request(
                        URL_VIZ,
                        "registerEventOutputDeviceFunctionCalled",
                        {"deviceFunctionUID": uid},
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    self._registered.pop(uid, None)
                    level = (
                        logging.DEBUG if uid in self._register_failed else logging.WARNING
                    )
                    self._register_failed.add(uid)
                    log.log(
                        level,
                        "Could not register eNet event for function %s (polling "
                        "continues): %s",
                        uid,
                        self._safe_error(err),
                    )
                    continue
                if generation != self._login_generation or not self._login_complete:
                    # Logged in again meanwhile: this registration belongs to a
                    # session the server no longer knows.
                    log.debug("Discarding eNet event registration of old session")
                    restart = True
                    continue
                self._register_failed.discard(uid)
                if uid in self._subscriptions:  # not unsubscribed meanwhile
                    self._registered[uid] = (generation, self._now())
                    log.debug("Registered eNet event for function %s", uid)
            if not restart:
                return

    @staticmethod
    def _valid_events(result):
        """Return the event list of a requestEvents result.

        A valid empty response ({"events": []}) is a heartbeat; anything else
        that is not a list of events is an invalid response.
        """
        if not isinstance(result, dict) or not isinstance(result.get("events"), list):
            raise EnetRequestError("unexpected requestEvents response")
        return result["events"]

    def _dispatch_events(self, result):
        """Dispatch the events of one response; a bad event never blocks others."""
        for event in self._valid_events(result):
            try:
                self._dispatch_event(event)
            except Exception as err:  # noqa: BLE001
                log.warning("Ignoring unusable eNet event: %s", self._safe_error(err))

    def _dispatch_event(self, event):
        if not isinstance(event, dict):
            raise EnetRequestError("event is not an object")
        if event.get("event") != "outputDeviceFunctionCalled":
            log.debug("Ignoring eNet event %s", event.get("event"))
            return
        data = event.get("eventData")
        uid = data.get("deviceFunctionUID") if isinstance(data, dict) else None
        values = data.get("values") if isinstance(data, dict) else None
        if not isinstance(uid, str) or not isinstance(values, list) or not values:
            raise EnetRequestError("outputDeviceFunctionCalled without uid/values")
        log.debug("eNet event for function %s: %s", uid, _redact(values))
        for callback in list(self._subscriptions.get(uid, [])):
            try:
                callback(values)
            except Exception as err:  # noqa: BLE001
                log.warning(
                    "Error handling eNet event for function %s: %s",
                    uid,
                    self._safe_error(err),
                )

    async def _events_cycle(self):
        """Register, then one bounded long poll. Returns True on a valid response."""
        await self._register_events()
        generation = self._login_generation
        try:
            result = await asyncio.wait_for(
                self.request(URL_VIZ, "requestEvents", None), self._long_poll_timeout
            )
        except EnetIdleTimeout:
            result = {"events": []}  # idle long poll: a valid heartbeat
        events = self._valid_events(result)
        if generation != self._login_generation:
            # A re-login happened during the long poll (possibly inside the
            # request itself): this answer is not tied to our registrations.
            log.debug("Discarding eNet events of an obsolete session")
            return False
        now = self._now()
        if (
            self._last_stream_ok is None
            or self._stream_generation != generation
            or now - self._last_stream_ok > STREAM_MAX_AGE
        ):
            self._stream_epoch = now  # recovered: demand a fresh state read
            self._notify_stream_lost()  # events of the gap may be missing
        self._last_stream_ok = now
        self._stream_generation = generation
        self._dispatch_events({"events": events})
        return True

    async def run_events(self):
        """Receive events forever (requestEvents is a long poll)."""
        failures = 0
        while True:
            started = self._now()
            try:
                if not self._subscriptions:
                    await self._sleep(EVENT_IDLE_DELAY)
                    continue
                if await self._events_cycle() and failures:
                    log.info("eNet event stream recovered")
                    failures = 0
            except asyncio.CancelledError:
                self._mark_stream_down()
                raise
            except Exception as err:  # noqa: BLE001
                self._mark_stream_down()
                failures += 1
                # One warning per outage; repeats stay at DEBUG.
                (log.warning if failures == 1 else log.debug)(
                    "eNet event stream failed, falling back to polling: %s",
                    self._safe_error(err),
                )
                await self._sleep(min(2 * failures, EVENT_MAX_BACKOFF))
                continue
            if self._now() - started < EVENT_MIN_CYCLE:
                await self._sleep(EVENT_MIN_CYCLE)  # never spin on instant answers

    async def get_account(self):
        """Return the current logged in user account"""
        return await self.request(URL_MANAGEMENT, "getAccount", {})

    async def get_devices(self):
        """Get all the devices registered on the server"""
        device_locations = await self.get_device_locations()
        deviceUIDs = list(device_locations.keys())
        params = {
            "deviceUIDs": deviceUIDs,
            "filter": ".+\\\\.(SCV1|SCV2|SNA|PSN)\\\\[(.|1.|2.|3.)\\\\]+",
        }
        result = await self.request(URL_VIZ, "getDevicesWithParameterFilter", params)
        raw_devices = result["devices"]
        self._raw_json = raw_devices
        devices = []
        for raw_device in raw_devices:
            device = Device(self, raw_device)
            if not device:
                continue
            device.location = device_locations.get(device.uid, "")
            devices.append(device)

        return devices

    async def get_locations(self):
        """Get all locations"""
        params = {"locationUIDs": []}
        result = await self.request(URL_VIZ, "getLocations", params)
        return result["locations"]

    async def get_device_locations(self):
        """Return a dict of locations to device"""
        locations = await self.get_locations()
        device_to_loc = {}

        def recurse_locations(locations, parent=[], level=0):
            for location in locations:
                name = location["name"]
                # print(":".join(parent), name, level)
                hier_name = ":".join(parent) + ":" + name
                for device in location["deviceUIDs"]:
                    # print("  ", device)
                    device_to_loc[device["deviceUID"]] = hier_name
                if location["childLocations"]:
                    parent.append(name)
                    recurse_locations(location["childLocations"], parent, level + 1)
            if parent:
                parent.pop()

        recurse_locations(locations)
        return device_to_loc

    async def get_scenes(self, only_libenet=True):
        """Get all scene names and corresponding uid from the server"""
        result = await self.request(URL_SCENE, "getSceneActionUIDs", None)
        scenes = {}
        for scene in result["sceneActionUIDs"]:
            scene_uid = scene["sceneActionUID"]
            scene_name = scene["sceneActionName"]
            if only_libenet and "libenet" not in scene_name:
                continue
            scenes[scene_name] = scene_uid
        return scenes

    async def activate_scene(self, scene_uid):
        """Activate the specified scene UID"""
        params = {"actionUID": scene_uid}
        await self.request(URL_VIZ, "executeAction", params)


known_actuators = [
    "DVT_DA1M",  # Jung 1 channel dimming actuator
    "DVT_SV1M",  # Jung 1 channel 1-10V dimming actuator
    "DVT_DA4R",  # 4 channel dimming actuator rail mount
    "DVT_DA1R",  # 1 channel dimming actuator rail mount
    "DVT_SJAR",  # 8 channel switch actuator
    "DVT_SA2M",  # Gira 2-gang switching actuator https://katalog.gira.de/en/datenblatt.html?id=635918
    "DVT_S2A1",
    "DVT_SA1M",
    "DVT_SJA1",
    "DVT_UP1A",  # eNet operating top unit 5492/5493 combined with a switch insert (CT_1F0B)
    "DVT_UP1AV",  # Gira blind actuator 5495xx
    "DVT_SA1R",  # 1 channel switch actuator rail mount
    "DVT_SA1Z",  # 1 channel switch actuator intermediate plug 5448 02
    "DVT_SA1MP",  # 1 channel switch actuator mini, potential-free 5424 00
    "DVT_JA1R",  # 1 channel blind actuator rail mount
    "DVT_JA1M",  # 1 channel blind actuator mini
    "DVT_SD1M",  # 1 channel DALI control unit mini
]

known_sensors = [
    "DVT_TADO",
    "DVT_WS2BJF50",
    "DVT_WS2BJF50CL",
    "DVT_WS3BJF50",
    "DVT_WS4BJF50",
    "DVT_US2M",
    "DVT_WS1BG",
    "DVT_WS3BG",
    "DVT_RPZS",
    "DVT_HS2",
    "DVT_HS4",
    "DVT_WS3BJF50CL",
    "DVT_WS4BJF50CL",  #
    "DVT_BS1BP",  # eNet motion detector
    "DVT_SF1S",  # eNet light sensor
    "DVT_WS4BJ",
    "DVT_WS1BJ",
    "DVT_WS2BJ",
    "DVT_WS3BJ",
    "DVT_WS1BJF50",
    "DVT_WS1BJF50C",
    "DVT_WS1BJF50L",
    "DVT_HS1T",
    "DVT_ES1M",  # energy sensor 1 channel mini 5471 00
    "DVT_ES1Z",  # energy sensor 1 channel intermediate plug
    "DVT_ES4R",  # energy sensor 4 channel rail mount
]  # eNet radio transmitter module 4-gang

channelconfig = {
    "CT_1F01": {"control": "FT_INSA.SOO", "info": "FT_INSA.IOO"},  # Switch
    "CT_1F01_DUMMY": {"control": "FT_INSA.SOO", "info": "FT_INSA.IOO"},
    "CT_1F02": {"control": "FT_INDA.ASC", "info": "FT_INDA.ADV"},  # Dimmer
    "CT_1F03": {"control": "FT_INBA.SAPBP", "info": "FT_INBA.CAPBP"},  # Blinds
    "CT_1F05": {"control": "FT_INSArGO.SOO", "info": "FT_INSArGO.IOO"},
    "CT_1F08": {"control": "FT_INSAv2.SOO", "info": "FT_INSAv2.IOO"},
    "CT_1F09": {"control": "FT_INSAv3.SOO", "info": "FT_INSAv3.IOO"},
    "CT_1F0B": {"control": "FT_INLAv2_SA.SOO", "info": "FT_INLAv2_SA.IOO"},
    "CT_1F0C": {"control": "FT_INLAv2_DA.ASC", "info": "FT_INLAv2_DA.ADV"},
    "CT_1F0D": {"control": "FT_INLAv2_SAS.SOO", "info": "FT_INLAv2_SAS.IOO"},
    "CT_1F0E": {"control": "FT_INLNS3.ASC", "info": ""},
    "CT_1F0E_SA": {"control": "FT_INLNS3_SA.SOO", "info": ""},
    "CT_1F10": {"control": "FT_INBAv3.SAPBP", "info": "FT_INBAv3.CAPBP"},
    "CT_1F18": {"control": "", "info": "FT_INThScS.CAVTH1"},
    "CT_1F19": {"control": "", "info": "FT_INES.ABAE"},
    "CT_1F1B": {"control": "", "info": "FT_INMOVS.BA"},
    "CT_TADO_ZH": {"control": "FT_TADOZH.SET_OVERLAY", "info": "FT_TADOZH.INSIDE_TEMP"},
    "CT_TADO_ZAC": {
        "control": "FT_TADOZAC.SET_OVERLAY",
        "info": "FT_TADOZAC.INSIDE_TEMP",
    },
    "CT_TADO_ZHW": {
        "control": "FT_TADOZHW.SET_OVERLAY",
        "info": "FT_TADOZHW.INSIDE_TEMP",
    },
}


def Device(client, raw):
    """A factory creating a enet Actuator or Sensor depending on its type"""
    device_type = raw["typeID"]
    if device_type in known_actuators:
        log.debug("Actuator added: %s", raw["typeID"])
        return Actuator(client, raw)
    elif device_type in known_sensors:
        log.debug("Sensor added: %s", raw["typeID"])
        return Sensor(client, raw)
    else:
        log.warning(
            "Unknown device: typeID=%s name=%s", raw["typeID"], raw["installationArea"]
        )


class BaseEnetDevice:
    """The base class for all Enet Devices, both sensors and actuators"""

    def __init__(self, client, raw):
        self.client = client
        self._raw = raw
        self.channels = []
        self.location = ""
        self.uid = self._raw["uid"]
        self.name = self._raw["installationArea"]
        self.device_type = self._raw["typeID"]
        self.battery_state = self._raw["batteryState"]
        self.software_update_available = self._raw["isSoftwareUpdateAvailable"]

    def __repr__(self):
        return "{}(Name: {} Type: {})".format(
            self.__class__.__name__, self.name, self.device_type
        )


class Sensor(BaseEnetDevice):

    def __init__(self, client, raw):
        super().__init__(client, raw)
        self.create_channels()

    def create_channels(self):
        log.debug(
            "Enet Device %s type %s has the following channels:",
            self.name,
            self.device_type,
        )
        for ccg, channel_config_group in enumerate(
            self._raw["deviceChannelConfigurationGroups"]
        ):
            for dc, device_channel in enumerate(channel_config_group["deviceChannels"]):
                log.debug(
                    "  ccg: %s dc: %s Channel type: %s area: %s",
                    ccg,
                    dc,
                    device_channel["channelTypeID"],
                    device_channel["effectArea"],
                )
                log.info(
                    "Device %s type %s channel %s type %s",
                    self.name,
                    self.device_type,
                    device_channel.get("no"),
                    device_channel["channelTypeID"],
                )
                if device_channel["channelTypeID"] not in channelconfig and (
                    device_channel["channelTypeID"] != "CT_DEVICE"
                ):
                    log.warning(
                        "Unknown channel type %s on device %s (%s)",
                        device_channel["channelTypeID"],
                        self.name,
                        self.device_type,
                    )
                if device_channel["channelTypeID"] != "CT_DEVICE":
                    try:
                        c = Channel(self, device_channel)
                    except (TypeError, AttributeError):
                        continue
                    self.channels.append(c)


class Actuator(BaseEnetDevice):
    """Class representing a enet actuator, ie a dimmer, switch or blind. Each actuator has one or more channels"""

    def __init__(self, client, raw):
        super().__init__(client, raw)
        self.create_channels()

    def create_channels(self):
        log.debug(
            "Enet Device %s type %s has the following channels:",
            self.name,
            self.device_type,
        )
        for ccg, channel_config_group in enumerate(
            self._raw["deviceChannelConfigurationGroups"]
        ):
            for dc, device_channel in enumerate(channel_config_group["deviceChannels"]):
                log.debug(
                    "  ccg: %s dc: %s Channel type: %s area: %s",
                    ccg,
                    dc,
                    device_channel["channelTypeID"],
                    device_channel["effectArea"],
                )
                log.info(
                    "Device %s type %s channel %s type %s",
                    self.name,
                    self.device_type,
                    device_channel.get("no"),
                    device_channel["channelTypeID"],
                )
                if device_channel["channelTypeID"] not in channelconfig and (
                    device_channel["channelTypeID"] != "CT_DEVICE"
                ):
                    log.warning(
                        "Unknown channel type %s on device %s (%s)",
                        device_channel["channelTypeID"],
                        self.name,
                        self.device_type,
                    )
                if device_channel["channelTypeID"] != "CT_DEVICE":
                    try:
                        c = Channel(self, device_channel)
                    except (TypeError, AttributeError):
                        continue
                    self.channels.append(c)

                # for odf, output_func in enumerate(
                #    device_channel["outputDeviceFunctions"]
                # ):
                #    type_id = output_func["currentValues"][0]["valueTypeID"]
                #    value = output_func["currentValues"][0]["value"]
                #    print(f"    odf: {odf} type: {type_id} value: {value}")

    def __repr__(self):
        return "{}(Name: {} Type: {})".format(
            self.__class__.__name__, self.name, self.device_type
        )


class Channel:
    """A class representing a actuator channel that can dim or switch a load"""

    def __init__(self, device, raw_channel):
        self.device = device
        self.channel = raw_channel
        self.has_brightness = False
        self._malformed_logged = set()
        self.uid = f"{self.device.uid}-{self.channel['no']}"
        self.channel_type = self.channel["channelTypeID"]
        self._output_device_function = self._find_output_function()
        self._input_device_function = self._find_input_function()
        self._value_template = self._build_value_template()
        self.name = self.channel["effectArea"]

        self.state = 0

    def _build_value_template(self):
        if self._output_device_function is None:
            return None
        value_template = self._output_device_function["currentValues"][0]
        if "valueUID" in value_template:
            del value_template["valueUID"]
        return value_template

    def _find_output_function(self):
        main_func = None
        config = channelconfig.get(self.channel_type)
        if config is None:
            return main_func
        for odf, output_func in enumerate(self.channel["outputDeviceFunctions"]):
            type_id = output_func["typeID"]
            value_type_id = output_func["currentValues"][0]["valueTypeID"]
            value = output_func["currentValues"][0]["value"]
            main = config.get("info") == type_id

            if value_type_id == "VT_SCALING_RANGE_0_100_DEF_0":
                self.has_brightness = True
                self.state = value
            if main:
                main_func = output_func
                log.debug(
                    "    odf: %s %s value type: %s value: %s main: %s",
                    odf,
                    type_id,
                    value_type_id,
                    value,
                    main,
                )

        return main_func

    def _find_input_function(self):
        main_func = None
        config = channelconfig.get(self.channel_type)
        if config is None:
            return main_func
        for idf, input_func in enumerate(self.channel["inputDeviceFunctions"]):
            type_id = input_func["typeID"]
            main = config.get("control") == type_id
            if main:
                log.debug("    idf: %s type: %s main: %s", idf, type_id, main)
                main_func = input_func
        return main_func

    @property
    def main_function_uid(self):
        """UID of the output function that carries this channel's state."""
        if self._output_device_function is None:
            return None
        return self._output_device_function.get("uid")

    def output_function_uid(self, type_id):
        """UID of the output device function with the given typeID, or None."""
        for output_func in self.channel.get("outputDeviceFunctions", []):
            if output_func.get("typeID") == type_id:
                return output_func.get("uid")
        return None

    async def get_function_value(self, type_id):
        """Read the current value of one output device function of this channel."""
        uid = self.output_function_uid(type_id)
        if uid is None:
            return None
        current_value = await self.device.client.request(
            URL_VIZ, "getCurrentValuesFromOutputDeviceFunction", {"deviceFunctionUID": uid}
        )
        # Transport, authentication and JSON-RPC errors are raised by request().
        # A well-formed reply without a usable value means "no measurement".
        try:
            first = current_value["currentValues"][0]
            value = first["value"]
            value_type = first.get("valueTypeID")
        except (KeyError, IndexError, TypeError, AttributeError):
            if type_id not in self._malformed_logged:
                self._malformed_logged.add(type_id)
                log.warning(
                    "%s %s: response has no usable currentValues, ignoring",
                    self.name,
                    type_id,
                )
            return None
        self._malformed_logged.discard(type_id)
        log.debug("%s %s returned %s (%s)", self.name, type_id, value, value_type)
        return value

    async def get_value(self):
        params = {"deviceFunctionUID": self._output_device_function["uid"]}
        current_value = await self.device.client.request(
            URL_VIZ, "getCurrentValuesFromOutputDeviceFunction", params
        )

        value = current_value["currentValues"][0]["value"]
        log.debug("%s get_value() returned %s", self.name, value)
        self._last_value = value
        return value

    @property
    def input_function_uid(self):
        """UID of the input device function used to control this channel."""
        if self._input_device_function is None:
            return None
        return self._input_device_function.get("uid")

    async def set_value(self, value):
        input_function = self._input_device_function["uid"]
        value_param = self._value_template.copy()
        # try to cast to correct type...
        _type = type(value_param["value"])
        casted_value = _type(value)
        value_param["value"] = casted_value
        params = {
            "deviceFunctionUID": input_function,
            "values": [value_param],
        }

        log.debug("set_value() %s", params)
        result = await self.device.client.request(
            URL_VIZ, "callInputDeviceFunction", params
        )
        # request() hands back the raw response object for HTTP errors
        status = getattr(result, "status", None)
        if isinstance(status, int) and status >= 400:
            raise EnetCommandError(
                f"callInputDeviceFunction failed with HTTP status {status}"
            )
        # Only remember the value once the server accepted the command.
        self.state = casted_value

    async def turn_off(self):
        log.info("%s turn_off()", self.name)
        await self.set_value(0)

    async def turn_on(self):
        log.info("%s turn_on()", self.name)
        await self.set_value(100)

    def __repr__(self):
        return "{}(Name: {} Type: {} Value: {})".format(
            self.__class__.__name__, self.name, self.channel_type, self.state
        )
