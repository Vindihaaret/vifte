"""Klient for socket-protokollen til vifted."""
import json
import os
import socket
import time

from .daemon import SYSTEM_SOCKET, user_paths


def default_socket():
    if os.environ.get("VIFTE_SOCKET"):
        return os.environ["VIFTE_SOCKET"]
    user = user_paths()[1]
    if not os.path.exists(SYSTEM_SOCKET) and os.path.exists(user):
        return user
    return SYSTEM_SOCKET


class DaemonError(Exception):
    pass


class Client:
    def __init__(self, path=None):
        self.path = path or default_socket()
        self.sock = None
        self.file = None

    def connect(self):
        self.close()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(self.path)
        self.sock, self.file = s, s.makefile("rwb")

    def close(self):
        # Filobjektet holder også på socketen: lukk begge, ellers blir den liggende åpen.
        for obj in (self.file, self.sock):
            if obj is not None:
                try:
                    obj.close()
                except OSError:
                    pass
        self.sock = self.file = None

    def call(self, cmd, **kw):
        from . import debuglog
        start = time.monotonic()
        try:
            resp = self._call(cmd, **kw)
        except Exception as ex:
            debuglog.call(cmd, kw, (time.monotonic() - start) * 1000, err=ex)
            raise
        debuglog.call(cmd, kw, (time.monotonic() - start) * 1000, result=resp)
        return resp

    # Kommandoer som bare leser (eller kan sendes to ganger uten virkning) kan prøves på nytt selv
    # om forbindelsen brytes etter at de er sendt. Andre prøves på nytt bare når selve sendingen feilet.
    RETRY_SAFE = {"state", "get_config", "export", "history", "mcp_tools", "cancel"}

    def _call(self, cmd, **kw):
        for attempt in (0, 1):
            reused = self.sock is not None
            sent = False
            try:
                if self.sock is None:
                    self.connect()
                self.file.write((json.dumps({"cmd": cmd, **kw}) + "\n").encode())
                self.file.flush()
                sent = True
                line = self.file.readline()
                if not line:
                    raise ConnectionError("tjenesten lukket forbindelsen")
                resp = json.loads(line)
                break
            except TimeoutError:
                # Tjenesten kan ha utført kommandoen: send den aldri en gang til.
                self.close()
                raise
            except (OSError, ConnectionError):
                self.close()
                # Bare en gammel forbindelse (tjenesten er startet på nytt) prøves én gang til, og
                # en kommando som endrer noe bare hvis den ikke rakk å bli sendt.
                if attempt or not reused or (sent and cmd not in self.RETRY_SAFE):
                    raise
        if not resp.pop("ok", False):
            raise DaemonError(resp.get("error", "ukjent feil"))
        return resp
