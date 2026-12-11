"""A tiny fake of the Discord desktop app's local RPC (unix socket), enough to
test the real client: handshake, AUTHORIZE, AUTHENTICATE, channel queries,
subscriptions and speaking events."""

import json
import socket
import struct
import threading

CHANNEL = {
    "id": "900", "name": "Squad",
    "voice_states": [
        {"nick": "Me", "user": {"id": "1", "username": "me"}},
        {"nick": "Jonas", "user": {"id": "2", "username": "jonas_k"}},
        {"nick": None, "user": {"id": "3", "username": "lena", "global_name": "Lena"}},
    ],
}
OTHER = {"id": "901", "name": "Chill", "voice_states": [{"nick": "Max", "user": {"id": "4", "username": "maxi"}}]}


class FakeDiscord:
    def __init__(self, path, expected_token="tok-1", authorize_error=None):
        self.mute, self.voice_args = False, []
        self.path = path
        self.expected_token = expected_token
        self.authorize_error = authorize_error  # e.g. the real 'Missing "redirect_uri"' refusal
        self.authorize_args = []
        self.commands = []
        self.connections = 0
        if not hasattr(socket, "AF_UNIX"):  # Windows' Python: the real client uses named pipes there
            import pytest

            pytest.skip("fake Discord needs unix sockets (these tests run on Linux)")
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        self.srv.listen(1)
        self.conn = None
        self.subs = []
        self.authorize_calls = 0
        self.ready = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _send(self, op, payload):
        body = json.dumps(payload).encode()
        self.conn.sendall(struct.pack("<II", op, len(body)) + body)

    def _recv(self):
        hdr = self._read(8)
        op, n = struct.unpack("<II", hdr)
        return op, json.loads(self._read(n))

    def _read(self, n):
        data = b""
        while len(data) < n:
            chunk = self.conn.recv(n - len(data))
            if not chunk:
                raise ConnectionError
            data += chunk
        return data

    def event(self, evt, data):
        self._send(1, {"cmd": "DISPATCH", "evt": evt, "data": data})

    def _serve(self):
        while True:  # like Discord: accepts a new client after one disconnects
            try:
                self.conn, _ = self.srv.accept()
            except OSError:
                return
            self.connections += 1
            self._session()

    def _session(self):
        try:
            op, hello = self._recv()
            assert op == 0 and hello["client_id"] == "123"
            self._send(1, {"cmd": "DISPATCH", "evt": "READY", "data": {"v": 1}})
            while True:
                op, msg = self._recv()
                cmd, nonce, args = msg["cmd"], msg["nonce"], msg.get("args", {})
                self.commands.append(cmd)
                if cmd == "AUTHORIZE":
                    self.authorize_calls += 1
                    self.authorize_args.append(args)
                    assert "rpc.voice.read" in args["scopes"]
                    if self.authorize_error:
                        self._send(1, {"cmd": cmd, "evt": "ERROR", "nonce": nonce,
                                       "data": {"code": 5000, "message": self.authorize_error}})
                        continue
                    if "redirect_uri" in args:  # real Discord refuses this over IPC
                        self._send(1, {"cmd": cmd, "evt": "ERROR", "nonce": nonce, "data": {"code": 5000,
                                       "message": "Redirect URI cannot be used in the RPC OAuth2 Authorization flow"}})
                        continue
                    reply = {"code": "code-xyz"}
                elif cmd == "AUTHENTICATE":
                    if args["access_token"] != self.expected_token:
                        self._send(1, {"cmd": cmd, "evt": "ERROR", "nonce": nonce, "data": {"code": 4009, "message": "Invalid token"}})
                        continue
                    scopes = self.authorize_args[-1]["scopes"] if self.authorize_args else ["rpc", "rpc.voice.read"]
                    reply = {"user": {"id": "1", "username": "me"}, "scopes": scopes}
                elif cmd == "GET_VOICE_SETTINGS":
                    reply = {"mute": self.mute, "deaf": False}
                elif cmd == "SET_VOICE_SETTINGS":
                    self.voice_args.append(args)
                    self.mute = bool(args.get("mute", self.mute))
                    reply = {"mute": self.mute, "deaf": False}
                elif cmd == "GET_SELECTED_VOICE_CHANNEL":
                    reply = CHANNEL
                elif cmd == "GET_CHANNEL":
                    reply = OTHER if args["channel_id"] == "901" else CHANNEL
                elif cmd in ("SUBSCRIBE", "UNSUBSCRIBE"):
                    self.subs.append((cmd, msg.get("evt"), args.get("channel_id")))
                    reply = {"evt": msg.get("evt")}
                    if cmd == "SUBSCRIBE" and msg.get("evt") == "VOICE_STATE_DELETE":
                        self.ready.set()
                else:
                    reply = {}
                self._send(1, {"cmd": cmd, "nonce": nonce, "data": reply, "evt": None})
        except (ConnectionError, OSError):
            pass

    def close(self):
        try:
            self.conn and self.conn.close()
        finally:
            self.srv.close()
