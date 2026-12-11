"""Talks to the Discord app running on this PC (local RPC over IPC) to learn
WHO is speaking right now and their names. Read-only: no messages, no audio,
nothing goes through Discord's servers except the one-time login.

Discord only allows this for apps you own (or are a tester of), so you create
your own free app in the Discord Developer Portal (see README).
"""

from __future__ import annotations

import json
import queue
import logging
import os
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

log = logging.getLogger(__name__)

OP_HANDSHAKE, OP_FRAME, OP_CLOSE, OP_PING, OP_PONG = range(5)
SCOPES = ["rpc", "rpc.voice.read"]
WRITE_SCOPE = "rpc.voice.write"     # only asked for when you turn on talk-back (to mute you)
TOKEN_URL = "https://discord.com/api/oauth2/token"


class RPCError(Exception):
    pass


class AuthError(Exception):
    """Login problem the user has to fix. We never retry these on our own,
    so Discord's authorize popup can't repeat."""


# The only commands this client will ever send. They read, log in, and (only with talk-back
# turned on) mute or unmute your own microphone. QuickTalk can't change anything else:
# no messages, no other settings, nobody else's voice.
ALLOWED_COMMANDS = {"AUTHORIZE", "AUTHENTICATE", "SUBSCRIBE", "UNSUBSCRIBE", "GET_SELECTED_VOICE_CHANNEL", "GET_CHANNEL",
                    "GET_VOICE_SETTINGS", "SET_VOICE_SETTINGS"}


def _check_command(cmd: str, args: dict) -> None:
    if cmd not in ALLOWED_COMMANDS:
        raise PermissionError(f"QuickTalk never sends {cmd} to Discord")
    if cmd == "SET_VOICE_SETTINGS" and (set(args) != {"mute"} or not isinstance(args["mute"], bool)):
        raise PermissionError("QuickTalk only ever changes 'mute' in your voice settings")

PORTAL = "discord.com/developers/applications"


def explain(error_text: str, redirect_uri: str = "http://localhost") -> str:
    """Turn Discord's error into what to do about it, in the words of the settings window."""
    t = error_text.lower()
    where = "Tray icon > Settings > Discord names"
    if "missing" in t and "redirect_uri" in t:
        return (f"Discord: the redirect isn't saved in your Discord app yet. {where}: do step 4 "
                f"(add http://localhost and click Save Changes on Discord's page), then click Connect.")
    if ("invalid" in t and "redirect_uri" in t) or "redirect uri" in t:
        return (f"Discord: your app's redirect must be exactly http://localhost and the only one. "
                f"Fix it on Discord's page (step 4), then {where} > Connect.")
    if "invalid_client" in t or "401" in t:
        return f"Discord: the Client Secret is wrong. {where}: redo step 3, then click Connect."
    if "client_id" in t or "invalid client" in t or "4007" in t or "unknown application" in t:
        return f"Discord: the Client ID is wrong. {where}: redo step 2, then click Connect."
    if "access_denied" in t or "cancel" in t or "denied" in t:
        return f"Discord: the popup was cancelled. When you're ready: {where} > Connect."
    if "could not reach discord" in t:
        return f"Discord: no connection to discord.com while logging in. When the internet is back: {where} > Connect."
    if "did not answer authorize" in t or "timed out" in t:
        return f"Discord: No answer to the Discord popup. When you're ready: {where} > Connect."
    return f"Discord login failed ({error_text}). Check the steps in {where}, then click Connect."


# ------------------------------------------------------------------ transports

class _PipeTransport:
    """Windows named pipe. Synchronous pipe handles can't read and write at the
    same time from two threads, so we never block on read: PeekNamedPipe first."""

    def __init__(self, path: str):
        import ctypes
        import msvcrt
        from ctypes import wintypes

        self._fh = open(path, "r+b", buffering=0)
        self._handle = msvcrt.get_osfhandle(self._fh.fileno())
        self._peek = ctypes.windll.kernel32.PeekNamedPipe
        self._peek.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        self._avail = wintypes.DWORD()
        self._ctypes = ctypes

    def available(self) -> int:
        if not self._peek(self._handle, None, 0, None, self._ctypes.byref(self._avail), None):
            raise ConnectionError("Discord pipe closed")
        return self._avail.value

    def read(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self._fh.read(n - len(data))
            if not chunk:
                raise ConnectionError("Discord pipe closed")
            data += chunk
        return data

    def write(self, data: bytes) -> None:
        self._fh.write(data)

    def close(self) -> None:
        self._fh.close()


class _SocketTransport:
    """Unix socket (Linux/macOS Discord, and the tests)."""

    def __init__(self, path: str):
        self._s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._s.connect(path)

    def available(self) -> int:
        import select

        r, _, _ = select.select([self._s], [], [], 0)
        return 8 if r else 0

    def read(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self._s.recv(n - len(data))
            if not chunk:
                raise ConnectionError("Discord socket closed")
            data += chunk
        return data

    def write(self, data: bytes) -> None:
        self._s.sendall(data)

    def close(self) -> None:
        self._s.close()


def ipc_paths() -> list[str]:
    if sys.platform == "win32":
        return [rf"\\?\pipe\discord-ipc-{i}" for i in range(10)]
    base = next((os.environ[k] for k in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP") if os.environ.get(k)), "/tmp")
    dirs = [base, os.path.join(base, "app/com.discordapp.Discord"), os.path.join(base, "snap.discord")]
    return [os.path.join(d, f"discord-ipc-{i}") for d in dirs for i in range(10)]


def open_transport(paths: list[str] | None = None):
    last = None
    for path in paths or ipc_paths():
        try:
            return _PipeTransport(path) if sys.platform == "win32" and path.startswith("\\\\") else _SocketTransport(path)
        except OSError as exc:
            last = exc
    raise ConnectionError(f"Discord app not found (is it running?) {last or ''}")


# ------------------------------------------------------------------ token storage

def data_dir() -> Path:
    """%APPDATA%\\QuickTalk: the only place outside the program folder we write to."""
    base = Path(os.environ.get("APPDATA") or Path.home() / ".config")
    return base / "QuickTalk"


class TokenStore:
    """OAuth token for YOUR Discord app, encrypted with Windows DPAPI
    (only your Windows account can decrypt it)."""

    def __init__(self, path: Path | None = None, enabled: bool = True):
        if path is None:
            path = data_dir() / "discord_token.bin"
        self.path = path
        self.enabled = enabled

    @staticmethod
    def _protect(data: bytes, encrypt: bool) -> bytes:
        if sys.platform != "win32":
            return data
        import ctypes
        from ctypes import wintypes

        class BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        buf = ctypes.create_string_buffer(data, len(data))
        blob_in, blob_out = BLOB(len(data), buf), BLOB()
        fn = ctypes.windll.crypt32.CryptProtectData if encrypt else ctypes.windll.crypt32.CryptUnprotectData
        if encrypt:
            ok = fn(ctypes.byref(blob_in), "QuickTalk", None, None, None, 0, ctypes.byref(blob_out))
        else:
            ok = fn(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
        if not ok:
            raise OSError("DPAPI failed")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(blob_out.pbData)

    def load(self) -> dict | None:
        if not self.enabled or not self.path.exists():
            return None
        try:
            return json.loads(self._protect(self.path.read_bytes(), encrypt=False))
        except Exception:
            return None

    def save(self, token: dict) -> None:
        if not self.enabled:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(self._protect(json.dumps(token).encode(), encrypt=True))
        if sys.platform != "win32":
            os.chmod(self.path, 0o600)

    def clear(self) -> None:
        if self.path.exists():
            self.path.unlink()


# ------------------------------------------------------------------ Client Secret, encrypted
# The Client Secret is like a password for your Discord app, so it is never kept in
# config.toml. It lives next to the login token, encrypted with your Windows account.

def _secret_store() -> TokenStore:
    return TokenStore(data_dir() / "app_secret.bin")


def get_client_secret(cfg) -> str:
    saved = _secret_store().load()
    if saved and saved.get("client_secret"):
        return saved["client_secret"]
    return str(cfg.discord.get("client_secret", "") or "").strip()  # old configs only


def set_client_secret(secret: str) -> None:
    secret = (secret or "").strip()
    store = _secret_store()
    if secret:
        store.save({"client_secret": secret})
    else:
        store.clear()


def has_client_secret(cfg) -> bool:
    return bool(get_client_secret(cfg))


def _oauth_post(form: dict) -> dict:
    req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(form).encode(), method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("User-Agent", "QuickTalk (local voice translator)")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            tok = json.loads(resp.read())
    except urllib.error.HTTPError as exc:  # Discord explains why in the body
        try:
            body = json.loads(exc.read())
            detail = f"{body.get('error', '')}: {body.get('error_description', '')}".strip(": ")
        except Exception:
            detail = ""
        raise AuthError(f"token exchange HTTP {exc.code} {detail}") from None
    tok["expires_at"] = time.time() + float(tok.get("expires_in", 604800)) - 60
    return tok


def revoke_tokens(client_id: str, client_secret: str, token: dict, post=None) -> int:
    """Tell Discord to cancel this app's access (removes it from Authorized Apps).
    Returns how many tokens Discord accepted for revocation."""
    def _post(form):
        req = urllib.request.Request(TOKEN_URL + "/revoke", data=urllib.parse.urlencode(form).encode(), method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        req.add_header("User-Agent", "QuickTalk (local voice translator)")
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status

    post = post or _post
    done = 0
    for kind in ("refresh_token", "access_token"):
        if token.get(kind):
            try:
                post({"token": token[kind], "token_type_hint": kind,
                      "client_id": client_id, "client_secret": client_secret})
                done += 1
            except Exception as exc:
                log.info("revoke %s failed: %s", kind, exc)
    return done


def forget_discord(cfg, store: "TokenStore | None" = None, post=None) -> str:
    """Revoke and delete the saved Discord login. Safe to run any number of times."""
    store = store or TokenStore()
    tok = store.load()
    msg = "No saved Discord login."
    if tok:
        d = cfg.discord
        secret = get_client_secret(cfg)
        if d.client_id and secret:
            n = revoke_tokens(d.client_id, secret, tok, post)
            msg = "Discord access revoked." if n else "Could not reach Discord to revoke, the token is deleted anyway."
        else:
            msg = "No Client ID/Secret in config.toml to revoke with, the token is deleted anyway."
    store.clear()
    try:
        store.path.parent.rmdir()  # only removes the folder if it is empty
    except OSError:
        pass
    return msg


# ------------------------------------------------------------------ client

def display_name(voice_state: dict) -> str:
    user = voice_state.get("user") or {}
    return voice_state.get("nick") or user.get("global_name") or user.get("username") or str(user.get("id", "?"))


def _safe(fn, what: str):
    if fn is None:
        return lambda *a: None

    def call(*args):
        try:
            return fn(*args)
        except Exception:
            log.exception("handling Discord %s event failed", what)
    return call


class DiscordVoiceWatcher(threading.Thread):
    """Background thread. Calls:
      on_speaking(user_id, started: bool, t_monotonic)
      on_members(dict user_id -> name)
      on_status(text)
    """

    def __init__(self, client_id: str, client_secret: str, redirect_uri: str = "http://localhost",
                 token_store: TokenStore | None = None, on_speaking=None, on_members=None, on_status=None,
                 paths: list[str] | None = None, oauth_post=_oauth_post, write_voice: bool = False):
        super().__init__(name="discord-rpc", daemon=True)
        self.client_id = str(client_id).strip()
        self.client_secret = client_secret.strip()
        self.redirect_uri = redirect_uri
        self.tokens = token_store or TokenStore()
        # a mistake in what the app does with an event must never look like "Discord is gone"
        # (that would drop the connection and reconnect over and over): log it and carry on
        self.on_speaking = _safe(on_speaking, "speaking")
        self.on_members = _safe(on_members, "members")
        self.on_status = _safe(on_status, "status")
        self.paths = paths
        self._oauth_post = oauth_post
        self._halt = threading.Event()  # not "_stop": threading.Thread uses that name itself (breaks on Python 3.12)
        self.scopes = SCOPES + ([WRITE_SCOPE] if write_voice else [])
        self.can_mute = False           # Discord gave us the mute permission
        self._calls: "queue.Queue" = queue.Queue()
        self._t = None
        self.self_id: str | None = None
        self.channel_id: str | None = None
        self.members: dict[str, str] = {}
        self.connected = threading.Event()
        self.auth_problem: str | None = None
        self._said_offline = False

    # -- framing
    def _send(self, op: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self._t.write(struct.pack("<II", op, len(body)) + body)

    def _recv(self, timeout: float) -> dict | None:
        deadline = time.monotonic() + timeout
        while True:
            if self._t.available() >= 8:
                op, length = struct.unpack("<II", self._t.read(8))
                data = json.loads(self._t.read(length)) if length else {}
                if op == OP_PING:
                    self._send(OP_PONG, data)
                    continue
                if op == OP_CLOSE:
                    raise ConnectionError(f"Discord closed the connection: {data.get('message', data)}")
                return data
            if time.monotonic() >= deadline or self._halt.is_set():
                return None
            time.sleep(0.01)

    def _request(self, cmd: str, args: dict | None = None, evt: str | None = None, timeout: float = 10) -> dict:
        _check_command(cmd, args or {})
        nonce = str(uuid.uuid4())
        payload = {"cmd": cmd, "args": args or {}, "nonce": nonce}
        if evt:
            payload["evt"] = evt
        self._send(OP_FRAME, payload)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self._recv(deadline - time.monotonic())
            if msg is None:
                break
            if msg.get("nonce") == nonce:
                if msg.get("evt") == "ERROR":
                    data = msg.get("data") or {}
                    raise RPCError(f"{cmd}: {data.get('message')} (code {data.get('code')})")
                return msg.get("data") or {}
            self._dispatch(msg)
        raise TimeoutError(f"Discord did not answer {cmd}")

    # -- auth
    def _has_scopes(self, tok: dict | None) -> bool:
        if not tok:
            return False
        have = set(str(tok.get("scope", "")).split())
        return set(self.scopes) <= have if have else self.scopes == SCOPES  # old tokens: read-only

    def _access_token(self) -> str:
        tok = self.tokens.load()
        if tok and not self._has_scopes(tok):
            tok = None  # talk-back was turned on: Discord has to OK the mute permission once
        if tok and tok.get("expires_at", 0) > time.time():
            return tok["access_token"]
        if tok and tok.get("refresh_token"):
            try:
                tok = self._oauth_post({
                    "client_id": self.client_id, "client_secret": self.client_secret,
                    "grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                })
                self.tokens.save(tok)
                return tok["access_token"]
            except Exception as exc:
                log.info("token refresh failed (%s), asking again", exc)
        self.on_status("Discord: click Authorize in the Discord popup (asked once)" if WRITE_SCOPE not in self.scopes else
                       "Discord: click Authorize in the Discord popup, it now also lets QuickTalk mute you for talk-back")
        # No redirect_uri here: over IPC Discord refuses it and uses the app's saved redirect instead.
        try:
            code = self._request("AUTHORIZE", {"client_id": self.client_id, "scopes": self.scopes, "response_type": "code"},
                                 timeout=180)["code"]
        except (RPCError, TimeoutError) as exc:
            raise AuthError(str(exc)) from None
        # After the popup, every failure needs the user: never loop back into another popup.
        try:
            tok = self._oauth_post({
                "client_id": self.client_id, "client_secret": self.client_secret,
                "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            })
        except AuthError:
            raise
        except Exception as exc:
            raise AuthError(f"could not reach Discord to finish the login ({exc})") from None
        if not tok.get("access_token"):
            raise AuthError(f"Discord sent no access token ({tok.get('error', 'unknown reason')})")
        self.tokens.save(tok)
        return tok["access_token"]

    def _connect(self) -> None:
        self._t = open_transport(self.paths)
        self._send(OP_HANDSHAKE, {"v": 1, "client_id": self.client_id})
        ready = self._recv(10)
        if not ready or ready.get("evt") != "READY":
            raise ConnectionError(f"unexpected handshake reply: {ready}")
        had_saved = self.tokens.load() is not None
        token = self._access_token()
        try:
            auth = self._request("AUTHENTICATE", {"access_token": token})
        except RPCError as exc:
            self.tokens.clear()  # revoked or from another app
            if not had_saved:
                raise AuthError(str(exc)) from None
            token = self._access_token()  # one fresh login, still at most one popup
            try:
                auth = self._request("AUTHENTICATE", {"access_token": token})
            except RPCError as exc2:
                self.tokens.clear()
                raise AuthError(str(exc2)) from None
        self.self_id = str((auth.get("user") or {}).get("id"))
        granted = auth.get("scopes")
        self.can_mute = WRITE_SCOPE in (granted if isinstance(granted, list) else self.scopes)
        self._request("SUBSCRIBE", {}, evt="VOICE_CHANNEL_SELECT")
        chan = self._request("GET_SELECTED_VOICE_CHANNEL")
        self._switch_channel(chan or None)
        self.connected.set()

    # -- channel tracking
    def _switch_channel(self, chan: dict | None) -> None:
        old = self.channel_id
        new = str(chan["id"]) if chan and chan.get("id") else None
        if old and old != new:
            for evt in ("SPEAKING_START", "SPEAKING_STOP", "VOICE_STATE_CREATE", "VOICE_STATE_UPDATE", "VOICE_STATE_DELETE"):
                try:
                    self._request("UNSUBSCRIBE", {"channel_id": old}, evt=evt)
                except Exception:
                    pass
        self.channel_id = new
        self.members = {}
        if new:
            if "voice_states" not in (chan or {}):
                chan = self._request("GET_CHANNEL", {"channel_id": new})
            for vs in chan.get("voice_states", []):
                self.members[str(vs["user"]["id"])] = display_name(vs)
            for evt in ("SPEAKING_START", "SPEAKING_STOP", "VOICE_STATE_CREATE", "VOICE_STATE_UPDATE", "VOICE_STATE_DELETE"):
                self._request("SUBSCRIBE", {"channel_id": new}, evt=evt)
            self.on_status(f"Discord: in '{chan.get('name') or 'call'}' with {max(0, len(self.members) - 1)} others")
        else:
            self.on_status("Discord: connected, not in a voice channel")
        self.on_members(dict(self.members))

    # -- commands from other threads (talk-back), sent from this thread
    def call(self, cmd: str, args: dict | None = None, timeout: float = 4.0) -> dict:
        """Send one command and wait for Discord's answer (any thread)."""
        _check_command(cmd, args or {})
        if not self.connected.is_set():
            raise ConnectionError("not connected to Discord")
        done, box = threading.Event(), {}
        self._calls.put((cmd, args or {}, done, box))
        if not done.wait(timeout):
            raise TimeoutError(f"Discord did not answer {cmd}")
        if "error" in box:
            raise box["error"]
        return box.get("result") or {}

    def _serve_calls(self) -> None:
        while True:
            try:
                cmd, args, done, box = self._calls.get_nowait()
            except queue.Empty:
                return
            try:
                box["result"] = self._request(cmd, args, timeout=3)
            except Exception as exc:
                box["error"] = exc
            finally:
                done.set()

    def is_muted(self) -> bool:
        return bool(self.call("GET_VOICE_SETTINGS").get("mute"))

    def set_mute(self, mute: bool) -> None:
        if not self.can_mute:
            raise PermissionError("Discord hasn't allowed QuickTalk to mute you yet")
        self.call("SET_VOICE_SETTINGS", {"mute": bool(mute)})

    def _dispatch(self, msg: dict) -> None:
        evt, data = msg.get("evt"), msg.get("data") or {}
        now = time.monotonic()
        if evt in ("SPEAKING_START", "SPEAKING_STOP"):
            uid = str(data.get("user_id"))
            if uid != self.self_id:
                self.on_speaking(uid, evt == "SPEAKING_START", now)
        elif evt == "VOICE_CHANNEL_SELECT":
            cid = data.get("channel_id")
            self._pending_channel = {"id": cid} if cid else None
        elif evt in ("VOICE_STATE_CREATE", "VOICE_STATE_UPDATE"):
            uid = str((data.get("user") or {}).get("id"))
            self.members[uid] = display_name(data)
            self.on_members(dict(self.members))
        elif evt == "VOICE_STATE_DELETE":
            uid = str((data.get("user") or {}).get("id"))
            self.members.pop(uid, None)
            self.on_speaking(uid, False, now)  # left while talking
            self.on_members(dict(self.members))

    # -- main loop
    def run(self) -> None:
        backoff = 2
        while not self._halt.is_set():
            try:
                self._pending_channel = False
                self._connect()
                backoff = 2
                self._said_offline = False
                while not self._halt.is_set():
                    msg = self._recv(0.1 if not self._calls.empty() else 0.5)
                    if msg is not None:
                        self._dispatch(msg)
                    self._serve_calls()
                    if self._pending_channel is not False:
                        pending, self._pending_channel = self._pending_channel, False
                        self._switch_channel(pending)
            except AuthError as exc:
                # needs the user: say what to fix and stop. No retry = no repeated popups.
                self.connected.clear()
                if self._halt.is_set():  # we were stopped on purpose (settings changed): no message
                    break
                self.auth_problem = explain(str(exc), self.redirect_uri)
                log.warning("discord login: %s", exc)
                self.on_status(self.auth_problem)
                break
            except Exception as exc:
                self.connected.clear()
                if self._halt.is_set():
                    break
                if not self._said_offline:  # say it once, keep quietly reconnecting
                    self.on_status(f"Discord names: waiting for the Discord app ({exc})")
                    self._said_offline = True
                log.info("discord rpc: %s", exc)
            finally:
                if self._t is not None:
                    try:
                        self._t.close()
                    except Exception:
                        pass
                    self._t = None
            self._halt.wait(backoff)
            backoff = min(backoff * 2, 30)

    def stop(self) -> None:
        self._halt.set()
