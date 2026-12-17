# -*- coding: utf-8 -*-
import json
import random
import re
import socket
import threading
import time
from uuid import uuid4

import requests
from bottle import request, response

from resources.lib.kodi import kodilogging
from resources.lib.kodi.utils import get_device_id, get_setting_as_bool
from resources.lib.tubecast.youtube import kodibrigde
from resources.lib.tubecast.youtube.player import CastPlayer, STATUS_LOADING, STATUS_STOPPED
from resources.lib.tubecast.youtube.templates import YoutubeTemplates
from resources.lib.tubecast.youtube.utils import Command, CommandParser
from resources.lib.tubecast.youtube.volume import VolumeMonitor

import xbmc

logger = kodilogging.get_logger()
monitor = xbmc.Monitor()
templates = YoutubeTemplates()

MAX_SEND_RETRIES = 3
REQUEST_TIMEOUT = 30  # seconds for regular requests


class LoungeError(RuntimeError):
    """A Lounge setup failure whose message contains no request or response data."""


def _check_status(stage, reply):
    if not 200 <= reply.status_code < 300:
        raise LoungeError(f"Lounge {stage}: HTTP {reply.status_code}")
    if get_setting_as_bool("debug-http"):
        logger.debug("Lounge %s: HTTP %s", stage, reply.status_code)


class CastState(object):
    def __init__(self):
        self.ctt = None  # type: Optional[str]

        self.playlist_id = None  # type: Optional[str]
        self.playlist = None  # type: List[str]
        self.playlist_index = None  # type: Optional[int]

    @property
    def video_id(self):  # type: () -> Optional[str]
        if not self.has_playlist:
            return None

        return self.playlist[self.playlist_index]

    @property
    def has_playlist(self):  # type: () -> bool
        return bool(self.playlist)

    def handle_set_playlist(self, data):
        if 'ctt' in data:
            self.ctt = data["ctt"]

        self.playlist_id = data["listId"]
        self.playlist = data["videoIds"].split(",")
        self.playlist_index = int(data["currentIndex"])

    def handle_update_playlist(self, data):
        video_ids = data.get("videoIds")
        if not video_ids:
            self.playlist = None
            self.playlist_index = None
            return

        self.playlist = video_ids.split(",")
        if self.playlist_index is not None and self.playlist_index >= len(self.playlist):
            self.playlist_index = len(self.playlist) - 1

    def _change_playlist_index(self, change):  # type: (int) -> bool
        if not self.has_playlist:
            return False

        next_index = self.playlist_index + change
        if not 0 <= next_index < len(self.playlist):
            return False

        self.playlist_index = next_index
        return True

    def playlist_next(self):  # type: () -> bool
        """Advance to the next video in the playlist.

        Returns:
            Whether the operation succeeded.
            `False` if there is no playlist or we're on the last video.
        """
        return self._change_playlist_index(1)

    def playlist_prev(self):  # type: () -> bool
        """Go to the previous video in the playlist.

        Returns:
            Whether the operation succeeded.
            `False` if there is no playlist or we're on the first video.
        """
        return self._change_playlist_index(-1)

    def create_state_data(self):  # type: () -> dict
        if not self.has_playlist:
            return {}

        return {"videoId": self.video_id,
                "ctt": self.ctt,
                "listId": self.playlist_id,
                "currentIndex": self.playlist_index}


class YoutubeCastV1(object):

    def __init__(self, dial=None):
        self.base_url = "https://www.youtube.com"
        self.default_screen_name = get_device_id()
        self.default_screen_app = "kodi-tubecast"
        self.screen_uid = "c8277ac4-ke86-4f8b-8fe2-1236bef43397"

        # Configure session with keep-alive and connection pooling
        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=5,
            pool_maxsize=5,
            # urllib3 retries can log the entire credential-bearing bind URL.
            max_retries=0
        )
        self.session.mount('https://', adapter)
        self.session.mount('http://', adapter)
        
        self.player = None  # type: Optional[CastPlayer]
        self.volume_monitor = None  # type: Optional[VolumeMonitor]
        self.listener = None  # type: Optional[YoutubeListener]
        self._session_lock = threading.RLock()

        # Set initial state
        self._initial_app_state()

        # Register routes in the dial server if service discovery is being used
        if dial:
            self._setup_routes(dial)

    def _initial_app_state(self):
        self.__replace_listener(None)
        self.has_client = False
        if self.player is not None:
            self.player.from_yt = False
            self.player = None
        self.current_index = None
        self.screen_id = None
        self.screen_secret = None
        self._reset_lounge_session()

    def _reset_lounge_session(self):
        self.lounge_token = None
        self.ofs = 0
        self.rid = random.randint(41000, 49999)
        self.sid = None
        self.gsessionid = None
        self.connected_client = None
        self._profile_senders = {}
        self.code = -1
        self.state = CastState()

    def __replace_listener(self, listener):  # type: (Optional[YoutubeListener]) -> None
        """Replace the current listener with a new one.

        Takes care of stopping the previous listener in case there already is one.
        """
        if self.listener is not None:
            self.listener.force_stop()

        self.listener = listener
        if listener is not None:
            listener.start()

    def _setup_routes(self, dial):
        dial.route('/apps/YouTube', 'GET', self._state_listener)
        dial.route('/apps/YouTube', 'POST', self._register_listener)
        dial.route('/apps/YouTube/run', 'DELETE', self._remove_listener)

    def _state_listener(self):
        response.set_header('Content-Type', 'application/xml')
        response.set_header('Access-Control-Allow-Method', 'GET, POST, DELETE, OPTIONS')
        response.set_header('Access-Control-Expose-Headers', 'Location')
        response.set_header('Cache-control', 'no-cache, must-revalidate, no-store')
        return templates.not_connected if not self.has_client else templates.connected

    def _register_listener(self):
        logger.info("DIAL receiver start requested")
        try:
            self._pair(request.forms.get("pairingCode"))
        except LoungeError as error:
            logger.warning("DIAL start failed: %s", error)
            response.status = 502
        else:
            response.status = 201
        return ""

    def _remove_listener(self):
        logger.info("DIAL receiver stop requested")
        with self._session_lock:
            self._initial_app_state()
        response.status = 200
        return ""

    def _pair(self, pairing_code):
        """ called as part of service discovery """
        self._start_session(ssdp=True, pairing_code=pairing_code)

    def pair(self):
        """ called from external pairing_code generation script """
        return self._start_session(ssdp=False)

    def _start_session(self, ssdp, pairing_code=None):
        with self._session_lock:
            self._initial_app_state()
            try:
                self._generate_screen_id()
                self._get_lounge_token_batch()
                commands = self._bind()
                if ssdp:
                    self._register_pairing_code(pairing_code)
                else:
                    pairing_code = self._get_pairing_code()
                self._apply_bind_commands(commands)
                self.has_client = self.has_client or ssdp
            except LoungeError:
                self._initial_app_state()
                raise
            self.__replace_listener(YoutubeListener(app=self, ssdp=ssdp))
            return pairing_code

    def _lounge_request(self, stage, method, path, **kwargs):
        try:
            reply = self.session.request(
                method, f"{self.base_url}/api/lounge/{path}",
                verify=get_setting_as_bool("verify-ssl"), timeout=REQUEST_TIMEOUT, **kwargs
            )
        except requests.RequestException:
            # Requests exceptions may contain a query string with credentials.
            raise LoungeError(f"Lounge {stage}: request failed") from None
        _check_status(stage, reply)
        return reply

    def _generate_screen_id(self):
        reply = self._lounge_request(
            "screen generation", "GET", "pairing/generate_screen_id",
            params={"enable_screen_id_secret_generation": "true"},
        )
        text = reply.text.strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{26}", text):
            self.screen_id, self.screen_secret = text, None
            return
        try:
            screen = reply.json()
            screen_id, secret = screen["screenId"], screen["screenIdSecret"]
        except (ValueError, KeyError, TypeError):
            raise LoungeError("Lounge screen generation: invalid screen identity") from None
        if not all(isinstance(value, str) and value.strip() for value in (screen_id, secret)):
            raise LoungeError("Lounge screen generation: invalid screen identity")
        self.screen_id, self.screen_secret = screen_id, secret

    def _screen_secret_params(self):
        if not self.screen_secret:
            return {}
        return {"screenId": self.screen_id, "screenIdSecret": self.screen_secret,
                "enforce_screen_id_secret_validation": "true"}

    def _get_lounge_token_batch(self):
        reply = self._lounge_request(
            "token lookup", "POST", "pairing/get_lounge_token_batch",
            data={"screen_ids": self.screen_id},
        )
        try:
            token = reply.json()["screens"][0]["loungeToken"]
        except (ValueError, IndexError, KeyError, TypeError):
            raise LoungeError("Lounge token lookup: invalid token response") from None
        if not isinstance(token, str) or not token.strip():
            raise LoungeError("Lounge token lookup: invalid token response")
        self.lounge_token = token

    def _bind_params(self, *, initial=False, receive=False):
        params = templates.announcement(self.screen_uid, self.default_screen_name, self.default_screen_app)
        params.update(loungeIdToken=self.lounge_token, zx=uuid4().hex[:12], **self._screen_secret_params())
        if receive:
            params.update(RID="rpc", CI="0", TYPE="xmlhttp")
        else:
            params["RID"] = self.rid
            self.rid += 1
        if initial:
            params["CVER"] = "1"
        else:
            params.update(SID=self.sid, gsessionid=self.gsessionid, AID=max(3, self.code))
        return params

    def _bind(self):
        reply = self._lounge_request("initial bind", "POST", "bc/bind",
                                     params=self._bind_params(initial=True), data={"count": "0"})
        try:
            commands = list(self._initial_commands(reply.content.decode("utf-8")))
        except ValueError:
            raise LoungeError("Lounge initial bind: invalid session") from None
        sid = gsessionid = None
        for _, name, data in commands:
            if name == "c" and isinstance(data, tuple) and data:
                sid = data[0]
            elif name == "S":
                gsessionid = data
        if not all(isinstance(value, str) and value.strip() for value in (sid, gsessionid)):
            raise LoungeError("Lounge initial bind: invalid session")
        self.sid, self.gsessionid = sid, gsessionid
        return commands

    @staticmethod
    def _initial_commands(body):
        # BrowserChannel measures frames in JavaScript UTF-16 code units.
        body = body.encode("utf-16-le")
        while body:
            prefix, sep, payload = body.partition(b"\n\x00")
            length = prefix.decode("utf-16-le") if sep else ""
            if not re.fullmatch(r"[0-9]+", length):
                raise ValueError
            size = 2 * int(length)
            if size > len(payload):
                raise ValueError
            batch = json.loads(payload[:size].decode("utf-16-le"))
            if not isinstance(batch, list):
                raise ValueError
            for entry in batch:
                if (not isinstance(entry, list) or len(entry) != 2 or type(entry[0]) is not int
                        or not isinstance(entry[1], list) or not entry[1] or not isinstance(entry[1][0], str)):
                    raise ValueError
                code, (name, *values) = entry
                data = tuple(values) if len(values) > 1 else values[0] if values else None
                if name == "loungeStatus":
                    data = YoutubeCastV1._lounge_status_senders(data)
                elif name in ("remoteConnected", "remoteDisconnected"):
                    if (not isinstance(data, dict) or not isinstance(data.get("name"), str)
                            or (name == "remoteConnected" and not isinstance(data.get("id", ""), str))):
                        raise ValueError
                elif name in ("setPlaylist", "updatePlaylist", "seekTo", "setVolume") and not isinstance(data, dict):
                    raise ValueError
                yield Command(code, name, data)
            body = payload[size:]

    @staticmethod
    def _lounge_status_senders(data):
        if not isinstance(data, dict) or not isinstance(data.get("devices"), str):
            raise ValueError
        devices = json.loads(data["devices"])
        if not isinstance(devices, list) or not all(isinstance(device, dict) for device in devices):
            raise ValueError
        senders = {}
        for device in devices:
            if device.get("type") != "REMOTE_CONTROL":
                continue
            sender_id = device.get("id")
            if not isinstance(sender_id, str) or not sender_id.strip() or not isinstance(device.get("name"), str):
                raise ValueError
            senders[sender_id] = device
        return senders

    def _apply_bind_commands(self, commands):
        try:
            for code, name, data in commands:
                if name == "loungeStatus" and code > self.code:
                    self._profile_senders = data
                    if len(data) == 1:
                        name, data = "remoteConnected", next(iter(data.values()))
                    else:
                        self.connected_client = None
                self.handle_cmd(Command(code, name, data))
                if self.sid is None:
                    raise LoungeError("Lounge initial bind: invalid session")
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
            raise LoungeError("Lounge initial bind: invalid session") from None

    def _register_pairing_code(self, pairing_code):  # type: (str) -> None
        self._lounge_request(
            "DIAL pairing", "POST", "pairing/register_pairing_code",
            data={
                "access_type": "permanent",
                "app": self.default_screen_app,
                "pairing_code": pairing_code,
                "screen_id": self.screen_id,
                "screen_name": self.default_screen_name,
                "device_id": self.screen_uid,
                **self._screen_secret_params(),
            },
        )

    def _get_pairing_code(self):
        reply = self._lounge_request(
            "manual pairing", "POST", "pairing/get_pairing_code", params={"ctx": "pair"},
            data={
                "access_type": "permanent",
                "app": self.default_screen_app,
                "lounge_token": self.lounge_token,
                "screen_id": self.screen_id,
                "screen_name": self.default_screen_name,
                "device_id": self.screen_uid,
                **self._screen_secret_params(),
            },
        )
        code = reply.text.strip()
        if not re.fullmatch(r"[0-9]{12}", code):
            raise LoungeError("Lounge manual pairing: invalid pairing code response")
        return "-".join(code[i:i + 3] for i in range(0, len(code), 3))

    def refresh_lounge_token(self):
        """Refresh the lounge token when it expires."""
        self._reset_lounge_session()
        try:
            self._get_lounge_token_batch()
            self._apply_bind_commands(self._bind())
        except LoungeError as error:
            self._reset_lounge_session()
            logger.warning("Lounge reconnect failed: %s", error)
            return False
        logger.info("Lounge session rebound")
        return True

    def handle_cmd(self, cmd):  # type: (Command) -> None
        debug_cmds = get_setting_as_bool('debug-cmd')
        code, name, data = cmd
        if debug_cmds:
            logger.debug("Lounge command index: %d", code)

        if code <= self.code:
            if debug_cmds:
                logger.debug("Command ignored, already executed before")
            return

        self.code = code

        if name in ("c", "S"):
            return  # The initial bind validates and installs these together.
        elif name == "remoteConnected":
            logger.info("Lounge remote connected")
            self.has_client = True
            # A Lounge device ID is a pairing key, not Google account proof.
            sender_id = data.get('id')
            self._profile_senders[sender_id or ''] = dict(data)
            if not self.player:
                # The next command in this same chunk can already request playback.
                self.player = CastPlayer(cast=self)
                threading.Thread(name="Player", target=self.__watch_player, args=(self.player,)).start()
            # Start a new volume_monitor if not yet available
            if not self.volume_monitor:
                self.volume_monitor = VolumeMonitor(self)
                self.volume_monitor.start()

            # Disable automatic playback from youtube (this is kodi not youtube :))
            # TODO: see issue #15
            self._disable_autoplay()
            # Check if it is a new association
            if self.connected_client != data:
                self.connected_client = data
                kodibrigde.remote_connected(data["name"])

        elif name == "remoteDisconnected":
            logger.info("Lounge remote disconnected")
            self._initial_app_state()
            kodibrigde.remote_disconnected(data["name"])

        elif name == "getNowPlaying":
            logger.debug("getNowPlaying received")
            self.report_now_playing()

        elif name == "setPlaylist":
            logger.debug("setPlaylist received")
            self.state.handle_set_playlist(data)
            self._play_video(seek=data.get("currentTime", 0))

        elif name == "updatePlaylist":
            logger.debug("updatePlaylist received")
            self.state.handle_update_playlist(data)
            if not self.state.has_playlist and self.player and self.player.isPlaying():
                self.player.stop()

        elif name == "next":
            logger.debug("Next received")
            self._next()

        elif name == "previous":
            logger.debug("Previous received")
            self._previous()

        elif name == "pause":
            logger.debug("Pause received")
            self._pause()

        elif name == "stopVideo":
            logger.debug("stopVideo received")
            if self.player and self.player.isPlaying():
                self.player.stop()

        elif name == "seekTo":
            logger.debug("seekTo received")
            self._seek(round(float(data["newTime"])))

        elif name == "getVolume":
            logger.debug("getVolume received")
            volume = kodibrigde.get_kodi_volume()
            self.report_volume(volume)

        elif name == "setVolume":
            logger.debug("setVolume: {}".format(data))
            new_volume = data["volume"]
            # Set volume only if it differs from current volume
            if new_volume != kodibrigde.get_kodi_volume():
                self._set_volume(new_volume)

        elif name == "play":
            logger.debug("play received")
            self._resume()


    def _play_video(self, seek=0):
        senders = list(self._profile_senders.values())
        sender = senders[0] if len(senders) == 1 else None
        if (len(senders) > 1 and get_setting_as_bool('phone-profiles')
                and kodibrigde.utils.get_setting_as_int('playback-addon') == 0):
            kodibrigde.utils.notification(message=kodibrigde.utils.get_string(32020))
            return
        try:
            play_url = kodibrigde.get_youtube_plugin_path(self.state.video_id, seek=seek, sender=sender)
        except kodibrigde.ProfileRoutingError:
            kodibrigde.utils.notification(message=kodibrigde.utils.get_string(32020))
            return
        if self.player:
            self.player.play_from_youtube(play_url)

    def _resume(self):
        if not self.player:
            return
        is_playing = self.player.isPlaying()
        if is_playing and not self.player.playing:
            # Toggle playback to resume
            self.player.pause()
        elif not is_playing and self.state.has_playlist:
            # Start playing after player has been stopped
            self._play_video()

    def _seek(self, time_seek):  # type: (int) -> None
        if self.player and self.player.isPlaying():
            # Inform the app that we're loading.
            self.report_state_change(STATUS_LOADING, time_seek, self.player.getTotalTime())
            self.player.seekTime(time_seek)

    def _pause(self):
        if self.player and self.player.playing:
            self.player.pause()

    def _previous(self):
        if not self.state.playlist_prev():
            return

        self._play_video()

    def _next(self):
        if not self.state.playlist_next():
            return

        self._play_video()

    def _disable_autoplay(self):
        self.__post_bind("onAutoplayModeChanged", {"autoplayMode": "DISABLED"})

    def _set_volume(self, volume):
        kodibrigde.set_kodi_volume(int(volume))
        self.report_volume(volume)

    def report_now_playing(self):
        logger.debug("Report now playing")
        data = self.state.create_state_data()

        if self.player and self.player.isPlaying():
            data.update(currentTime=str(int(self.player.getTime())), state=str(self.player.status_code))

        self.__post_bind("nowPlaying", data)

    def report_playback_stopped(self):
        logger.debug("Report playback stopped")
        self.report_state_change(STATUS_STOPPED, 0, 0)

    def report_playback_ended(self):
        logger.debug("Report playback ended")
        self.report_state_change(STATUS_STOPPED, 0, 0)
        if self.state.playlist_next():
            self._play_video()
        else:
            self.report_now_playing()

    def report_volume(self, volume):  # type: (int) -> None
        logger.debug("Report volume")
        self.__post_bind("onVolumeChanged", {"volume": str(volume), "muted": "false"})

    def report_state_change(self, status_code, current_time, duration):  # type: (int, int, int) -> None
        self.__post_bind("onStateChange",
                         {"currentTime": str(current_time),
                          "state": str(status_code),
                          "duration": str(duration),
                          "cpn": "foo"})

    def __post_bind(self, sc, postdata):  # type: (str, dict) -> None
        with self._session_lock:
            if not self.sid or not self.gsessionid:
                return
            params = self._bind_params()
            post_data = {"count": "1", "ofs": str(self.ofs), "req0__sc": sc}
            self.ofs += 1
        for key in list(postdata.keys()):
            post_data["req0_" + key] = postdata[key]
        url = f"{self.base_url}/api/lounge/bc/bind"
        verify_ssl = get_setting_as_bool("verify-ssl")

        for i in range(MAX_SEND_RETRIES):
            try:
                reply = self.session.post(url, params=params, data=post_data,
                                          verify=verify_ssl, timeout=REQUEST_TIMEOUT)
                _check_status("send", reply)
            except (requests.ConnectionError, requests.Timeout):
                logger.info("Lounge send request failed on attempt %s/%s", i + 1, MAX_SEND_RETRIES)
                with self._session_lock:
                    if params["SID"] != self.sid or params["gsessionid"] != self.gsessionid:
                        return
            except LoungeError as error:
                logger.warning("%s", error)
                return
            except requests.RequestException:
                logger.warning("Lounge send request failed")
                return
            else:
                return
        logger.warning("Lounge send exhausted retries")

    def __watch_player(self, player):
        while self.player is player and not monitor.waitForAbort(1):
            pass
        with self._session_lock:
            if self.player is player:
                self._initial_app_state()


class YoutubeListener(threading.Thread):
    """Listens to YouTube remote events via long-polling connection.
    
    Features automatic reconnection with exponential backoff and token refresh
    when the connection fails.
    """
    
    MAX_RETRY_DELAY = 60  # Maximum delay between retries in seconds
    INITIAL_RETRY_DELAY = 2  # Initial delay between retries
    STREAM_TIMEOUT = (10, 300)  # (connect, read) - read timeout for long-polling

    def __init__(self, app, ssdp=True):
        super(YoutubeListener, self).__init__(name="YoutubeListener")
        self.app = app  # type: YoutubeCastV1
        self.stop = False
        self.ssdp = ssdp
        self.r = None  # type: Optional[requests.Response]
        self._consecutive_errors = 0
        self._last_activity = time.time()

    def __read_cmd_chunks(self, params):
        verify_ssl = get_setting_as_bool("verify-ssl")
        url = f"{self.app.base_url}/api/lounge/bc/bind"
        with self.app.session.get(url, params=params, stream=True, timeout=self.STREAM_TIMEOUT,
                                   verify=verify_ssl) as self.r:
            if self.stop:
                return
            # Check for HTTP errors
            self.r.raise_for_status()
            _check_status("receive", self.r)
            try:
                for line in self.r.iter_content(chunk_size=None):
                    if self.stop:
                        break
                    self._last_activity = time.time()
                    yield line
            except requests.exceptions.ChunkedEncodingError:
                # raised when we forcefully close the socket.
                # If we don't want to stop though, this should raise.
                if not self.stop:
                    raise

    def _listen(self):
        with self.app._session_lock:
            if self.stop:
                return
            params = self.app._bind_params(receive=True)
        parser = CommandParser()
        for chunk in self.__read_cmd_chunks(params):
            parser.write(chunk.decode("utf-8"))
            with self.app._session_lock:
                for cmd in parser.get_commands():
                    if self.stop:
                        return
                    self.app.handle_cmd(cmd)
        
        # Successfully processed - reset error counter
        self._consecutive_errors = 0

    def _calculate_retry_delay(self):
        """Calculate delay with exponential backoff."""
        delay = self.INITIAL_RETRY_DELAY * (2 ** min(self._consecutive_errors, 5))
        return min(delay, self.MAX_RETRY_DELAY)

    def run(self):
        needs_refresh = False
        while not self.stop and not monitor.abortRequested() and (not self.ssdp or self.app.has_client):
            try:
                if needs_refresh:
                    with self.app._session_lock:
                        if self.stop:
                            break
                        needs_refresh = not self.app.refresh_lounge_token()
                if needs_refresh:
                    self._consecutive_errors += 1
                else:
                    self._listen()
            except requests.exceptions.Timeout:
                logger.warning("Listener timeout, reconnecting...")
                self._consecutive_errors += 1
            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                logger.warning("Lounge receive: HTTP %s", status if status is not None else "unknown")
                self._consecutive_errors += 1
                needs_refresh = status is not None and 400 <= status < 500
            except requests.exceptions.ConnectionError:
                logger.warning("Connection error, will retry...")
                self._consecutive_errors += 1
            except Exception:
                logger.warning("Lounge receive could not process the stream")
                self._consecutive_errors += 1
            
            # Apply backoff delay before retry
            if not self.stop and self._consecutive_errors > 0:
                delay = self._calculate_retry_delay()
                logger.info("Retrying in %d seconds (attempt %d)...", delay, self._consecutive_errors)
                if monitor.waitForAbort(delay):
                    break

    def force_stop(self):
        self.stop = True

        if self.r is not None and self.r.raw is not None and not self.r.raw.closed:
            try:
                # Close the underlying socket to kill the ongoing request.
                sock = socket.fromfd(self.r.raw.fileno(), socket.AF_INET, socket.SOCK_STREAM)
                sock.shutdown(socket.SHUT_RDWR)
                sock.close()
            except Exception:
                pass  # Socket might already be closed
            # request cleanup is handled by __read_cmd_chunks
