"""
Dahua RPC2 API Client

Auth taken and modified and added to, from https://gist.github.com/gxfxyz/48072a72be3a169bc43549e676713201
"""

import asyncio
import hashlib
import json
import logging
import sys

import aiohttp
from custom_components.dahua.digest import is_stale_pooled_connection
from custom_components.dahua.models import CoaxialControlIOStatus
from custom_components.dahua.ivs import ivs_rule_index

_LOGGER: logging.Logger = logging.getLogger(__package__)
_PARAMS_UNSET = object()

# How many files one findNextFile is asked for, and how many files are read
# before the list is given up as endless. 64 is the highest count an
# IPC-HFW2441S-S-0280B (firmware 2.840.0000000.26.R,build:2026-02-25) accepts:
# 65 and above answer a bare result=false with no error code, which looks
# identical to the end of the list (#1283). 5,000 files is a clip every
# seventeen seconds for a day.
FIND_RECORDINGS_PAGE = 64
FIND_RECORDINGS_MAX_FILES = 5000
# The same two bounds for a recorder's own list of people and vehicles (#1316).
FIND_DETECTIONS_PAGE = 100
FIND_DETECTIONS_MAX = 5000
# How long to wait for that search to be ended. The caller's own time limit may
# already have run out by then, and it only cuts in once.
STOP_DETECTIONS_TIMEOUT_SECONDS = 5

# What `mediaFileFind.findFile` is refused with when the window holds no files.
# Measured on a DHI-NVR5464 for a day in the past and one in the future, and
# the code in #1283 for days an IPC-HFW2441S-S had not recorded.
NO_RECORDINGS_CODE = 285409284

# The one method every other call depends on. Named here because a refusal of
# it has to be told apart from a refusal of whatever the caller asked for, and
# a handler comparing against its own copy of the string would drift.
RPC2_LOGIN_METHOD = "global.login"

if sys.version_info > (3, 0):
    unicode = str


class Rpc2MethodRefused(ConnectionError):
    """The device answered an RPC2 call with result=false.

    A ConnectionError subclass so existing handlers keep working, but a
    distinct type because it means something quite different: the transport
    reached the device and the device declined this particular method or
    config table. That is evidence RPC2 *works* here, not that it does not.

    The method is carried because the description alone cannot be asked a
    question. A handler that catches this is almost always a handler that
    asked for one specific thing, and "the device declined what you asked"
    and "the device would not let you in to ask" are different answers that
    arrive as the same type (#1164).
    """

    # A class default, so a handler may read the attribute off any instance
    # rather than reaching for getattr at each of the thirteen catch sites.
    method = None

    def __init__(self, description: str, code=None, message=None, method=None):
        super().__init__(description)
        self.code = code
        self.message = message
        self.method = method


class Rpc2TableAbsent(ValueError):
    """The device answered, and the table it was asked for was not in the reply.

    **A reply with no table is an answer**, and the distinction is not
    cosmetic. `_note_probe_refusal` decides whether a device answered by
    looking for an HTTP `status` or an RPC2 `code` on the exception; a bare
    `ValueError` carries neither, so it is filed as silence. A probe filed as
    silent is one that `probes_that_did_not_answer` keeps reporting for ever,
    and `migrate._entry_is_wholly_healthy` refuses to offer the leftover-rows
    card while any probe is in that set.

    Measured by @kmich on #1114, across seventeen entries: every one of them,
    VTH2421F-P, IPC and NVR alike, reported
    `cloud_upgrade: {"answered": false, "status": null, "error": "ValueError"}`
    with its retry budget spent, because no device there serves
    `_DHCloudUpgrade_`. The card could not appear on any of them, and his three
    monitors really did have leftover rows to offer.

    A ValueError subclass so existing handlers keep working, with `answered`
    saying what the bare exception could not.
    """

    answered = True


def refusal_reason(response: dict) -> tuple:
    """Where a device put its reason for answering `result: false`.

    Two shapes are in use and only one was being read. Most refusals carry a
    nested object, which is where `code` and `message` were taken from:

        {"result": false, "error": {"code": 268959743, "message": "Unknown error!"}}

    Some carry the reason at the top level instead, with no `error` object at
    all. Measured on a DHI-NVR5464 answering a 17KB `configManager.setConfig`:

        {"result": false, "errCode": 287638033, "message": "Request length error!"}

    Reading only the nested shape discarded that, so a refusal that explained
    itself precisely was reported as "returned result=false" and nothing more,
    and the reason had to be recovered by printing the raw response by hand.

    Nested is preferred when present, so nothing about the first shape changes.
    """
    error = response.get("error")
    if isinstance(error, dict):
        return error.get("code"), error.get("message")
    return response.get("errCode"), response.get("message")


class DahuaRpc2Client:
    # The DHIP socket this client is read over, for a device that serves no
    # HTTP at all (#949), or None for the HTTP transport every other device
    # uses. A class default because the tests here build clients with
    # `object.__new__` and set only what the case needs: as an instance
    # attribute alone it took 28 of them down with an AttributeError on the
    # first line of `request`.
    _dhip = None

    # Called with (method, params) as each request is about to be sent, if
    # set. The shared session sets it to count what a device is asked (see
    # request_tally.py). A class default for the same reason as `_dhip`.
    on_request = None

    def __init__(
        self,
        username: str,
        password: str,
        address: str,
        port: int,
        rtsp_port: int,
        session: aiohttp.ClientSession,
        use_https: bool = None,
        dhip_transport=None,
    ) -> None:
        self._username = username
        self._password = password
        self._session = session
        self._rtsp_port = rtsp_port
        self._session_id = None
        self._ptz_objects: dict[int, int] = {}
        self._id = 0
        # An indoor monitor serves no HTTP at all, so there is no `/RPC2` to
        # POST to. The envelope is the same either way -- `_send` in dhip.py
        # builds the dict `request` builds, plus the frame -- so the whole of
        # this client works over that socket once the transport is swapped,
        # rather than needing a second client with its own copy of every
        # method (#949).
        self._dhip = dhip_transport
        if use_https is None:
            use_https = int(port) == 443
        self._use_https = use_https
        protocol = "https" if use_https else "http"
        self._base = "{0}://{1}:{2}".format(protocol, address, port)

    async def _post(self, url, data):
        """One POST, asked once more if a pooled connection had been closed.

        The same reason as DigestAuth._send, and the path #1001 was reported
        on: `rpc2.py` POSTs, the device had closed the connection this session
        was holding, and the whole poll failed on the first request afterwards
        rather than on anything the device had refused.
        """
        try:
            return await self._session.post(url, json=data)
        except (aiohttp.ClientError, OSError) as error:
            if not is_stale_pooled_connection(error):
                raise
            _LOGGER.debug(
                "RPC2 at %s closed a connection we were reusing (%s); asking again",
                url,
                error.__class__.__name__,
            )
        return await self._session.post(url, json=data)

    async def request(
        self,
        method,
        params=_PARAMS_UNSET,
        object_id=None,
        extra=None,
        url=None,
        verify_result=True,
    ):
        """Make an RPC request."""
        if self.on_request is not None:
            self.on_request(method, params)
        self._id += 1
        data = {"method": method, "id": self._id}
        if params is not _PARAMS_UNSET:
            data["params"] = params
        if object_id:
            data["object"] = object_id
        if extra is not None:
            data.update(extra)
        if self._session_id:
            data["session"] = self._session_id
        if self._dhip is not None:
            # There is no second URL over DHIP: `/RPC2_Login` is an HTTP route,
            # and the login goes down the same socket as everything else. Said
            # out loud rather than ignored, so a caller that depends on a
            # separate endpoint fails here instead of somewhere further away.
            if url is not None and not url.endswith("/RPC2_Login"):
                raise ValueError(
                    "RPC2 over DHIP has no separate URL, so {0} cannot be "
                    "requested".format(url)
                )
            resp_json = await self._dhip.exchange(data)
        else:
            if not url:
                url = "{0}/RPC2".format(self._base)

            resp = await self._post(url, data)
            try:
                resp_json = json.loads((await resp.text()).lstrip("\ufeff"))
            except ValueError as error:
                # An HTML error page, a 503 body or a truncated answer is this
                # read not coming back, not "this device does not speak RPC2".
                # Raised as a connection error so rpc2_failure_is_permanent does
                # not write the transport off for the host after two of them.
                raise aiohttp.ClientConnectionError(
                    "Dahua RPC2 answered with a body that is not JSON"
                ) from error

        if verify_result and resp_json["result"] is False:
            code, message = refusal_reason(resp_json)
            details = []
            if code is not None:
                details.append("code={0}".format(code))
            if isinstance(message, str) and message:
                display_message = message.replace("\r", " ").replace("\n", " ")
                details.append("message={0}".format(display_message[:200]))
            suffix = " ({0})".format(", ".join(details)) if details else ""
            raise Rpc2MethodRefused(
                "Dahua RPC2 method {0} returned result=false{1}".format(method, suffix),
                code=code,
                message=message,
                method=method,
            )

        return resp_json

    async def login(self):
        """Dahua RPC login.
        Reversed from rpcCore.js (login, getAuth & getAuthByType functions).
        Also referenced:
        https://gist.github.com/avelardi/1338d9d7be0344ab7f4280618930cd0d
        """

        if self._dhip is not None:
            # The DHIP client already does this handshake, against real
            # hardware, with the challenge text and the two-stage hash that
            # these monitors answer. Repeating it here with HTTP's parameter
            # names would be a second implementation of the one thing in this
            # file that cannot be tested without a device.
            return await self._login_over_dhip()

        # login1: get session, realm & random for real login
        self._session_id = None
        self._ptz_objects.clear()
        self._id = 0
        url = "{0}/RPC2_Login".format(self._base)
        method = RPC2_LOGIN_METHOD
        params = {"userName": self._username, "password": "", "clientType": "Web5.0"}
        r = await self.request(
            method=method, params=params, url=url, verify_result=False
        )

        self._session_id = r["session"]
        realm = r["params"]["realm"]
        random = r["params"]["random"]
        authority_type = r["params"].get("encryption") or "Default"

        # Password encryption algorithm. Reversed from rpcCore.getAuthByType
        pwd_phrase = self._username + ":" + realm + ":" + self._password
        if isinstance(pwd_phrase, unicode):
            pwd_phrase = pwd_phrase.encode("utf-8")
        pwd_hash = hashlib.md5(pwd_phrase).hexdigest().upper()
        pass_phrase = self._username + ":" + random + ":" + pwd_hash
        if isinstance(pass_phrase, unicode):
            pass_phrase = pass_phrase.encode("utf-8")
        pass_hash = hashlib.md5(pass_phrase).hexdigest().upper()

        # login2: the real login
        params = {
            "userName": self._username,
            "password": pass_hash,
            "clientType": "Web5.0",
            "realm": realm,
            "random": random,
            "passwordType": "Default",
            "authorityType": authority_type,
        }
        response = await self.request(method=method, params=params, url=url)
        authenticated_session = response.get("session")
        # Some firmware returns a JSON number; preserve its type in later requests.
        if type(authenticated_session) not in (str, int) or not authenticated_session:
            raise ConnectionError(
                "Dahua RPC2 authenticated login response is missing session"
            )
        self._session_id = authenticated_session
        _LOGGER.debug("RPC2 login succeeded")
        return response

    async def _login_over_dhip(self):
        """Open the DHIP connection, which logs in as part of connecting.

        The session is the socket's rather than this object's, so there is
        nothing to hash here: `DhipTransport` holds the connection and the
        login, and reconnects by logging in again. All this does is make sure
        one exists and adopt its session id, so the rest of this client sees
        the same `_session_id` it would over HTTP.

        The reply is shaped like the HTTP login's for the caller's sake:
        `async_get_rpc2_client` reads `params.keepAliveInterval` off it to
        decide the keepalive, and DHIP's own login answers in exactly that
        shape.
        """
        # A fresh shared login must replace the socket's session too. Clearing
        # only _session_id leaves exchange stamping the expired DHIP session.
        await self.close()
        self._ptz_objects.clear()
        self._id = 0
        # `exchange` fills the session in from the connection, so asking the
        # device something harmless is enough to establish one. getDeviceType
        # is the read every VTH answered in the #949 measurements, and it is
        # free of side effects.
        reply = await self._dhip.exchange(
            {"id": 1, "method": "magicBox.getDeviceType", "params": {}}
        )
        self._session_id = self._dhip.session_id
        if not self._session_id:
            raise ConnectionError("DHIP login granted no session")
        _LOGGER.debug("RPC2 login over DHIP succeeded")
        # Not the device type reply: a login's caller wants the login's shape.
        # The interval is the device's own, taken from the session that the
        # exchange above established.
        return {
            "result": reply.get("result", True),
            "session": self._session_id,
            "params": {"keepAliveInterval": self._dhip.keep_alive_interval},
        }

    async def close(self) -> None:
        """Release anything this client owns that the session does not.

        Only the DHIP connection: over HTTP the aiohttp session is the caller's
        and is closed there. Over DHIP, logout delegates here so both the
        device-side session and the socket end together.
        """
        if self._dhip is not None:
            await self._dhip.close()
            self._session_id = None
            self._ptz_objects.clear()

    async def logout(self) -> bool:
        """Logs out of the current session. Returns true if the logout was successful"""
        if self._dhip is not None:
            await self.close()
            return True
        if not self._session_id:
            self._ptz_objects.clear()
            return True
        try:
            response = await self.request(method="global.logout")
            if response["result"] is True:
                _LOGGER.debug("RPC2 logout succeeded")
                return True
            _LOGGER.debug("RPC2 logout reported result=false")
            return False
        except Exception:
            _LOGGER.debug("RPC2 logout failed", exc_info=True)
            return False
        finally:
            self._session_id = None
            self._ptz_objects.clear()

    async def async_get_ptz_object(self, channel: int) -> int:
        """Return the session-scoped PTZ object for one logical channel."""
        if channel in self._ptz_objects:
            return self._ptz_objects[channel]
        if not self._session_id:
            await self.login()
        response = await self.request(
            method="ptz.factory.instance",
            params={"channel": channel},
        )
        object_id = response.get("result")
        if (
            isinstance(object_id, bool)
            or not isinstance(object_id, int)
            or object_id <= 0
        ):
            raise ConnectionError("Dahua RPC2 returned an invalid PTZ object")
        self._ptz_objects[channel] = object_id
        _LOGGER.debug("RPC2 ptz.factory.instance succeeded channel=%d", channel)
        return object_id

    async def async_goto_preset_position(self, channel: int, position: int) -> dict:
        """Move to a preset using the exact Dahua RPC2 GotoPreset contract."""
        object_id = await self.async_get_ptz_object(channel)
        response = await self.request(
            method="ptz.start",
            object_id=object_id,
            params={
                "code": "GotoPreset",
                "arg1": position,
                "arg2": 0,
                "arg3": 0,
            },
        )
        _LOGGER.debug(
            "RPC2 GotoPreset succeeded channel=%d preset_id=%d",
            channel,
            position,
        )
        return response

    async def async_get_ptz_presets(self, channel: int) -> list[dict]:
        """Return the firmware's real presets for one dynamic PTZ object."""
        object_id = await self.async_get_ptz_object(channel)
        response = await self.request(
            method="ptz.getPresets",
            object_id=object_id,
            params=None,
        )
        params = response.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("presets"), list):
            raise ValueError("Dahua RPC2 response is missing params.presets")
        presets = params["presets"]
        _LOGGER.debug(
            "RPC2 ptz.getPresets succeeded channel=%d preset_count=%d",
            channel,
            len(presets),
        )
        return presets

    async def current_time(self):
        """Get the current time on the device."""
        response = await self.request(method="global.getCurrentTime")
        return response["params"]["time"]

    async def get_serial_number(self) -> str:
        """Gets the serial number of the device."""
        response = await self.request(method="magicBox.getSerialNo")
        return response["params"]["sn"]

    async def get_config(self, params):
        """Gets config for the supplied params"""
        response = await self.request(method="configManager.getConfig", params=params)
        return response["params"]

    async def get_cloud_upgrade_info(self) -> dict:
        """Read the device's cached cloud-upgrade record.

        The firmware keeps what its own OTA check last found in the
        ``_DHCloudUpgrade_`` config table, so reading it is local: nothing here
        contacts Dahua. A device whose firmware has no such table refuses the
        read, which is how its absence is established.

        ⚠ Two different things end here and only one is a refusal. The read
        raising is the device declining or not answering. The read SUCCEEDING
        with no usable table is the device answering that it has none, which
        is a fact about the model. That used to be a bare `ValueError`, which
        the probe bookkeeping cannot tell from silence -- see `Rpc2TableAbsent`
        for what that cost on #1114.
        """
        if not self._session_id:
            await self.login()
        params = await self.get_config({"name": "_DHCloudUpgrade_"})
        table = params.get("table")
        if not isinstance(table, list) or not table or not isinstance(table[0], dict):
            raise Rpc2TableAbsent(
                "Dahua RPC2 response is missing the _DHCloudUpgrade_ table"
            )
        return table[0]

    async def async_get_remote_ivs_rules(self, channel: int) -> list[dict]:
        """Read the complete rule table for one zero-based NVR channel."""
        if not self._session_id:
            await self.login()
        params = await self.get_config(
            {
                "name": "RemoteVideoAnalyseRule",
                "onlyLocal": False,
                "channel": channel,
            }
        )
        table = params.get("table")
        if not isinstance(table, list) or any(
            not isinstance(row, dict) for row in table
        ):
            raise ValueError(
                "Dahua RPC2 response is missing RemoteVideoAnalyseRule table"
            )
        return table

    async def async_set_remote_ivs_rule_by_id(
        self, channel: int, rule_id: str, enabled: bool
    ) -> None:
        """Resolve the rule from a fresh read, then write that one field.

        Writing the whole table back is refused by at least one recorder. A
        DHI-NVR5464 answers `errCode 287638033, "Request length error!"`, because
        the table for one channel is 9KB to 22KB depending on how many rules it
        holds: each row carries its own `EventHandler` and `TimeSection` and runs
        to 4.6KB on its own. The refusal applies in both directions, and to a
        write that changes nothing, so every switch on such a device was inert.

        Addressing the field instead makes the body 91 bytes. Measured on the
        same recorder: the disable is accepted, reads back `False`, and the
        restore reads back `True` with no other field altered.

        The read stays exactly as it was, and has to. It is what resolves
        `rule_id` to an index, the index is what addresses the row here, and the
        `Id` a rule reports differs between the whole-table and per-channel read
        shapes on this firmware, so substituting a cheaper read would silently
        write to the wrong rule.
        """
        from custom_components.dahua.client import flatten_rpc2_config

        table = await self.async_get_remote_ivs_rules(channel)
        flat = flatten_rpc2_config(
            "RemoteVideoAnalyseRule",
            table,
            f"table.RemoteVideoAnalyseRule[{channel}]",
        )
        index = ivs_rule_index(flat, channel, rule_id, "RemoteVideoAnalyseRule")
        if index is None:
            raise ValueError(
                f"Remote IVS rule {rule_id} is missing or ambiguous on channel {channel}"
            )
        await self.request(
            method="configManager.setConfig",
            params={
                "name": f"RemoteVideoAnalyseRule[{channel}][{index}].Enable",
                "table": enabled,
                "options": [],
                "channel": channel,
            },
        )

    async def set_config_field(self, name: str, value) -> dict:
        """Write one addressed config field, rather than the table it sits in.

        `name` is the address the device uses in its own answers, for example
        `VSP_PaaS.Enable`, and `value` is that field's new value.

        Addressed rather than whole-table for the reason
        `async_set_remote_ivs_rule_by_id` explains above: a DHI-NVR5464 refuses
        a 9KB to 22KB `setConfig` with `errCode 287638033, "Request length
        error!"`, so a write that sends the surrounding table back is refused
        on exactly the devices with the most to say. This sends the one field.
        """
        return await self.request(
            method="configManager.setConfig",
            params={"name": name, "table": value, "options": []},
        )

    async def set_configs(self, configs: list[tuple[str, list]]) -> dict:
        """Commit complete config tables together through system.multicall."""
        calls = []
        for name, table in configs:
            self._id += 1
            calls.append(
                {
                    "method": "configManager.setConfig",
                    "params": {"name": name, "table": table, "options": []},
                    "id": self._id,
                    "session": self._session_id,
                }
            )
        response = await self.request(method="system.multicall", params=calls)
        results = response.get("params")
        if (
            not isinstance(results, list)
            or len(results) != len(calls)
            or any(
                not isinstance(result, dict) or result.get("result") is not True
                for result in results
            )
        ):
            raise ConnectionError(
                "Dahua RPC2 system.multicall did not confirm every config write"
            )
        return response

    async def set_config(self, name: str, table, channel: int | None = None) -> dict:
        """Commit one complete config table, optionally for one channel.

        The channel-scoped form is what a recorder needs for a camera behind it:
        measured on a DHI-NVR5464-16P-EI, `configManager.setConfig` with
        `channel` and `options: []` writes LightingScheme and Lighting_V2 for
        that channel, while the channel-less form of the same tables is refused.
        One table per call, on purpose -- the caller orders the two writes and
        reads back between them, because a multicall is not a transaction here
        and would hide which half landed.
        """
        params = {"name": name, "table": table, "options": []}
        if channel is not None:
            params["channel"] = channel
        return await self.request(method="configManager.setConfig", params=params)

    async def get_device_name(self) -> str:
        """Get the device name"""
        data = await self.get_config({"name": "General"})
        return data["table"]["MachineName"]

    async def get_product_definition(
        self, name: str | None = None
    ) -> dict | list | None:
        """Read one optional ProductDefinition block without inferring support."""
        response = await self.request(
            method="magicBox.getProductDefinition",
            params={"name": name} if name is not None else _PARAMS_UNSET,
            verify_result=False,
        )
        if not isinstance(response, dict) or response.get("result") is not True:
            return None
        params = response.get("params")
        definition = params.get("definition") if isinstance(params, dict) else None
        if isinstance(definition, dict):
            return definition
        if name == "LightingControlMulti" and isinstance(definition, list):
            return definition
        return None

    async def get_coaxial_control_io_caps(self, channel: int = 0) -> dict[str, bool]:
        """Read explicit deterrence capabilities; never infer them from status."""
        response = await self.request(
            method="CoaxialControlIO.getCaps", params={"channel": channel}
        )
        params = response.get("params")
        caps = params.get("caps") if isinstance(params, dict) else None
        if not isinstance(caps, dict):
            raise ValueError("Dahua RPC2 response is missing params.caps")
        return {
            key: caps.get(key) in (1, "1")
            for key in ("SupportControlSpeaker", "SupportControlLight")
        }

    async def get_lighting_schemes(self, channel: int) -> list[str] | None:
        """Which illumination modes this channel's camera says it has.

        Returns the device's own spellings, for example
        `["WhiteMode", "InfraredMode", "AIMode"]`, or None where the channel
        does not offer the dual-light solution at all. `AIMode` is what the
        web interface calls Smart Dual Light.

        Asked rather than inferred from a model name, which is the recurring
        bug in this integration (#570, #676, #690). Measured across eight
        channels of a DHI-NVR5464-16P-EI: the answer is per camera, not
        host-wide, and it agreed with whether `LightingScheme` could actually
        be read channel-scoped on every one of them.

        **Two negative shapes, not one.** `LightingMixSolution` is absent on
        five of those channels and present with `Support: false` on two more,
        so this tests the flag's truthiness rather than the key's presence --
        the latter would arm the two cameras that say outright they cannot.

        `devVideoInput` is an object-oriented service: it hands out an
        instance, answers against it, and leaks one per call without the
        `destroy`, so that runs whatever happens.
        """
        instance = await self.request(
            method="devVideoInput.factory.instance",
            params={"channel": channel},
            verify_result=False,
        )
        object_id = instance.get("result")
        # The same test as every other instance in this client. `result: false`
        # is how a device refuses the instance, and False is an int in Python,
        # so a bare isinstance took the refusal for object 0 and went on to ask
        # getCapsEx and destroy -- with no object at all, since `request` drops
        # a falsy one.
        if (
            isinstance(object_id, bool)
            or not isinstance(object_id, int)
            or object_id <= 0
        ):
            return None
        try:
            response = await self.request(
                method="devVideoInput.getCapsEx",
                params={"channel": channel},
                object_id=object_id,
                verify_result=False,
            )
        finally:
            await self.request(
                method="devVideoInput.destroy",
                object_id=object_id,
                verify_result=False,
            )

        params = response.get("params")
        caps = params.get("caps") if isinstance(params, dict) else None
        solution = caps.get("LightingMixSolution") if isinstance(caps, dict) else None
        if not isinstance(solution, dict) or not solution.get("Support"):
            return None
        schemes = solution.get("LightingScheme")
        if not isinstance(schemes, list):
            return None
        return [scheme for scheme in schemes if isinstance(scheme, str)] or None

    async def set_coaxial_control_state(
        self, channel: int, dahua_type: int, enabled: bool, off_io: int = 2
    ) -> dict:
        """Control a directly connected camera's deterrence output."""
        return await self.request(
            method="CoaxialControlIO.control",
            params={
                "channel": channel,
                "info": [
                    {
                        "Type": dahua_type,
                        "IO": 1 if enabled else off_io,
                        "TriggerMode": 2,
                    }
                ],
            },
        )

    async def async_open_door(
        self, channel: int, door_index: int = 0, short_number: str = "HA"
    ) -> dict:
        """Open a door over RPC2, for VTOs with no accessControl CGI endpoint.

        Three calls, the way myhomeiot/DahuaVTO does it: an object from the
        factory, the action on that object, and destroy. The destroy is in a
        finally because the object is the device's, not ours -- leaking one on
        a doorbell is a real cost, and it must happen even when openDoor fails.

        `channel` is 0-based here, matching the factory's own convention.

        The caller, _async_open_door_rpc2, hands this a fresh client of its own,
        and nothing logged it in: the factory was asked without a session, which
        a device refuses. Every other RPC2 action here logs in first when it has
        no session (PTZ, vto_call), so this does too. Read from the code, not
        tried on hardware: trying it opens a door.
        """
        if not self._session_id:
            await self.login()
        made = await self.request(
            method="accessControl.factory.instance", params={"channel": channel}
        )
        object_id = made.get("result")
        if (
            isinstance(object_id, bool)
            or not isinstance(object_id, int)
            or object_id <= 0
        ):
            raise ConnectionError(
                "Dahua RPC2 accessControl.factory.instance returned no object"
            )
        try:
            return await self.request(
                method="accessControl.openDoor",
                object_id=object_id,
                params={"DoorIndex": door_index, "ShortNumber": short_number},
            )
        finally:
            try:
                await self.request(
                    method="accessControl.destroy",
                    object_id=object_id,
                    verify_result=False,
                )
            except Exception:  # pylint: disable=broad-except
                # Losing the door's result to a failed cleanup would be worse
                # than leaking the object, so this never raises.
                _LOGGER.debug("accessControl.destroy failed", exc_info=True)

    async def async_vto_call(self, number: str) -> dict:
        """Ring a room from a VTO, the way the VTO's own web page does.

        Read out of the web interface of a DHI-VTO2211G-WP-S2 on 4.810.0000000.0.R
        (the phone icon under Device Setting) and replayed against it:

            VideoTalkPhone.factory.instance   params null, result is the object
            VideoTalkPhone.beginCall          on that object

        `isTestCall: true` is added by that page to every call it makes. What it
        changes is not known: with it, the main monitor and both extensions of the
        room rang and showed the VTO's camera, the same as a press of the button.
        The object id came back as a plain integer.

        There is deliberately no destroy here, unlike openDoor. The web page
        destroys this object only once the call is over (endCall, then destroy),
        and destroying it straight after beginCall has not been tried: it may
        well hang up the call this exists to start. The caller logs out instead,
        which on that VTO left the call ringing.
        """
        if not self._session_id:
            await self.login()
        made = await self.request(method="VideoTalkPhone.factory.instance", params=None)
        object_id = made.get("result")
        if (
            isinstance(object_id, bool)
            or not isinstance(object_id, int)
            or object_id <= 0
        ):
            raise ConnectionError(
                "Dahua RPC2 VideoTalkPhone.factory.instance returned no object"
            )
        return await self.request(
            method="VideoTalkPhone.beginCall",
            object_id=object_id,
            params={"number": number, "type": "normal", "isTestCall": True},
        )

    async def get_coaxial_control_io_status(
        self, channel: int
    ) -> CoaxialControlIOStatus:
        """async_get_coaxial_control_io_status returns the the current state of the speaker and white light."""
        response = await self.request(
            method="CoaxialControlIO.getStatus", params={"channel": channel}
        )
        return CoaxialControlIOStatus(api_response=response)

    async def _async_get_privacy_mode_table(self) -> list:
        """Read the LeLensMask config table, logging in first if needed."""
        if not self._session_id:
            await self.login()
        params = await self.get_config({"name": "LeLensMask"})
        table = params.get("table")
        if not isinstance(table, list) or not table or not isinstance(table[0], dict):
            raise ValueError("Dahua RPC2 response is missing table for LeLensMask")
        return table

    async def async_get_privacy_mode(self) -> bool:
        """Return True if the lens privacy mask (LeLensMask) is enabled."""
        table = await self._async_get_privacy_mode_table()
        return bool(table[0].get("Enable", False))

    async def async_set_privacy_mode(self, enabled: bool) -> None:
        """Enable or disable the lens privacy mask (LeLensMask).

        The entry is read back and written with only Enable changed so the
        camera keeps its own TimeSection schedule.
        """
        table = await self._async_get_privacy_mode_table()
        entry = dict(table[0])
        entry["Enable"] = enabled
        await self.request(
            method="configManager.setConfig",
            params={"name": "LeLensMask", "table": [entry], "options": []},
        )
        _LOGGER.debug("RPC2 LeLensMask set to Enable=%s", enabled)

    async def async_find_smart_motion(
        self, channel: int, start_time: str, end_time: str
    ) -> list[dict]:
        """List the people and vehicles a recorder saw between two times (#1316).

        The list behind the recorder's own SMD search page. Measured on a
        DHI-NVR5464: each entry is Channel, StartTime, EndTime and a Type of
        `smdTypeHuman` or `smdTypeVehicle`. `channel` is 0-based and the times
        are Dahua's "YYYY-MM-DD HH:MM:SS".

        - A day with none answers a count of 0 and then an empty page.
        - A page asked for past the end is refused, with the code a device gives
          for anything it will not explain. So a refusal after some entries is
          the end of the list, and one before any is raised.
        - An entry that began before `start_time` is left out, even one still
          running then.
        """
        if not self._session_id:
            await self.login()
        made = await self.request(
            method="SmdDataFinder.startFind",
            params={
                "Condition": {
                    "StartTime": start_time,
                    "EndTime": end_time,
                    "Order": "descOrder",
                    "SmdType": ["smdTypeHuman", "smdTypeVehicle"],
                    "Channels": [channel],
                }
            },
        )
        token = (made.get("params") or {}).get("Token")
        if token is None:
            raise ConnectionError("Dahua RPC2 SmdDataFinder.startFind gave no token")
        found: list[dict] = []
        try:
            while len(found) < FIND_DETECTIONS_MAX:
                try:
                    got = await self.request(
                        method="SmdDataFinder.doFind",
                        params={
                            "Token": token,
                            "Offset": len(found),
                            "Count": FIND_DETECTIONS_PAGE,
                        },
                    )
                except Rpc2MethodRefused:
                    if found:
                        break
                    raise
                page = (got.get("params") or {}).get("SmdInfo")
                if not page:
                    break
                found.extend(page)
            return [
                info
                for info in found
                if isinstance(info, dict) and info.get("Channel", channel) == channel
            ]
        finally:
            try:
                async with asyncio.timeout(STOP_DETECTIONS_TIMEOUT_SECONDS):
                    await self.request(
                        method="SmdDataFinder.stopFind",
                        params={"Token": token},
                        verify_result=False,
                    )
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug("RPC2 SmdDataFinder.stopFind failed", exc_info=True)

    async def async_find_recordings(
        self,
        channel: int,
        start_time: str,
        end_time: str,
        max_results: int = 200,
        types=("dav",),
    ) -> list[dict]:
        """List recorded files for a channel between two times, over RPC2.

        The mediaFileFind object the device hands back is stateful and lives on
        the device, so the shape is the same factory/action/destroy dance as
        async_open_door, with the destroy in a finally for the same reason: the
        object is the device's, and leaking finders on an NVR is a real cost.

        `channel` is 0-based, which is what the finder's condition takes
        (measured: condition.Channel 0 returned the device's channel 0). The
        times are Dahua's own "YYYY-MM-DD HH:MM:SS" form. Returns the raw info
        records (FilePath, StartTime, EndTime, Type, Length, Flags, ...), newest
        first, capped at max_results.

        Three things a device does that this must not trust (#1265):

        - **A short page is not the last page.** One recorder answers fewer
          files than it was asked for while more remain, and stopping there
          listed 00:00 to 04:00 of a full day. Only a page with no files, or
          `result: false`, is the end.
        - **`Order` is not honoured.** A DHI-NVR5464 lists oldest first under
          both "Descent" and "Ascent" (measured), and so does the recorder in
          the report. The order returned is made here, by `StartTime`.
        - **So the cap cannot be applied while reading.** With the oldest
          first, stopping at max_results kept the oldest files and dropped
          the newest. The whole window is read, then sorted, then capped, so
          what a cap drops is the oldest.

        The read is bounded by what it has found, not by how many pages it
        took: pages of 8 are pages of 8, and a page count stopped 600 files
        at 400 (the review of #1268). A file is kept the first time it is
        listed; a repeat is dropped wherever it appears, alone or beside new
        files, so it can neither push a distinct file out of the cap nor
        count towards the limit (the second review of #1268). It stops at
        `FIND_RECORDINGS_MAX_FILES` distinct files, or on a page that adds
        none, which is a finder repeating itself. Every page that does not
        stop it adds at least one new file, so the number of pages is
        bounded too.

        A window with no files is refused at `findFile` rather than answered
        with an empty list, so that one code is an empty list here (#1283).
        Any other refusal is raised, including one given to the first page:
        `findFile` has just said there are files, so reading that refusal as
        the end of the list showed a day full of clips as an empty one.
        """
        if not self._session_id:
            await self.login()
        made = await self.request(method="mediaFileFind.factory.create")
        object_id = made.get("result")
        if (
            isinstance(object_id, bool)
            or not isinstance(object_id, int)
            or object_id <= 0
        ):
            raise ConnectionError(
                "Dahua RPC2 mediaFileFind.factory.create returned no object"
            )
        try:
            try:
                await self.request(
                    method="mediaFileFind.findFile",
                    object_id=object_id,
                    params={
                        "condition": {
                            "Channel": channel,
                            "Dirs": [],
                            "Types": list(types),
                            "Order": "Descent",
                            "Flags": ["Timing", "Event", "Manual", "Marker"],
                            "StartTime": start_time,
                            "EndTime": end_time,
                        }
                    },
                )
            except Rpc2MethodRefused as refused:
                if refused.code == NO_RECORDINGS_CODE:
                    return []
                raise
            records: list[dict] = []
            seen: set[tuple] = set()
            while True:
                # findNextFile can return a bare result=false with no more
                # files, which is the end of the list, not a device refusal;
                # do not let that raise through request's verify_result.
                got = await self.request(
                    method="mediaFileFind.findNextFile",
                    object_id=object_id,
                    params={"count": FIND_RECORDINGS_PAGE},
                    verify_result=False,
                )
                params = got.get("params") or {}
                infos = params.get("infos") or []
                if not infos:
                    code, message = refusal_reason(got)
                    if got.get("result") is False and code:
                        if not records and code != NO_RECORDINGS_CODE:
                            raise Rpc2MethodRefused(
                                "Dahua RPC2 method mediaFileFind.findNextFile "
                                "returned result=false (code={0})".format(code),
                                code=code,
                                message=message,
                                method="mediaFileFind.findNextFile",
                            )
                        # Some files did come, so they are still worth showing.
                        _LOGGER.debug(
                            "findNextFile ended with code %s after %s files",
                            code,
                            len(records),
                        )
                    elif not records:
                        # A camera that will not give this many at once answers
                        # just like an empty day (#1283). Debug, because some
                        # recorders may answer an empty day this way too.
                        _LOGGER.debug(
                            "%s accepted the recordings search for channel %s "
                            "and then returned no files (asked for %s at a "
                            "time, result=%s)",
                            self._base,
                            channel,
                            FIND_RECORDINGS_PAGE,
                            got.get("result"),
                        )
                    break
                added = 0
                for info in infos:
                    if not isinstance(info, dict):
                        continue
                    key = (
                        info.get("FilePath"),
                        info.get("StartTime"),
                        info.get("EndTime"),
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    records.append(info)
                    added += 1
                if not added:
                    _LOGGER.warning(
                        "The recorder at %s answered a page of recordings it "
                        "had already listed, so the list stops at %s files",
                        self._base,
                        len(records),
                    )
                    break
                if len(records) >= FIND_RECORDINGS_MAX_FILES:
                    _LOGGER.warning(
                        "The recorder at %s was still listing recordings after "
                        "%s files, so the list stops there and may be missing "
                        "the newest ones",
                        self._base,
                        len(records),
                    )
                    break
            # sorted() is stable, so files that start in the same second keep
            # the device's own order.
            records.sort(
                key=lambda info: str(info.get("StartTime") or ""), reverse=True
            )
            return records[:max_results]
        finally:
            for method in ("mediaFileFind.close", "mediaFileFind.destroy"):
                try:
                    await self.request(
                        method=method, object_id=object_id, verify_result=False
                    )
                except Exception:  # pylint: disable=broad-except
                    # A failed cleanup must not lose the caller the records it
                    # already has; leaking the finder is the lesser cost.
                    _LOGGER.debug("RPC2 %s failed", method, exc_info=True)
