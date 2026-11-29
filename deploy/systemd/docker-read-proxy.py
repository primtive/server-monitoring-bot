"""Systemd inetd service for the monitoring collector's read-only Docker socket."""

import json
import re
import socket
import struct
from contextlib import closing
from http.client import HTTPConnection, HTTPException

COLLECTOR_UID = 10001
DOCKER_SOCKET = "/var/run/docker.sock"
LIST = re.compile(r"/containers/json\?all=[01]")
DETAIL = re.compile(r"/containers/[0-9a-f]{12}/json")
LOG = re.compile(
    r"/containers/[0-9a-f]{12}/logs\?stdout=1&stderr=1&timestamps=1&tail=50&follow=0"
)


class DockerConnection(HTTPConnection):
    def __init__(self):
        super().__init__("localhost", timeout=2)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(DOCKER_SOCKET)


def allowed(target):
    if LIST.fullmatch(target):
        return "list"
    if DETAIL.fullmatch(target):
        return "detail"
    if LOG.fullmatch(target):
        return "log"
    return None


def list_fields(row):
    return {key: row[key] for key in ("Id", "Names", "Image", "Status", "State", "Ports") if key in row}


def detail_fields(row):
    state, config = row["State"], row["Config"]
    return {
        "Name": row["Name"],
        "Config": {"Image": config["Image"], "Tty": bool(config.get("Tty"))},
        "State": {
            "Status": state["Status"],
            "StartedAt": state.get("StartedAt"),
            "Health": {"Status": (state.get("Health") or {}).get("Status")},
        },
        "RestartCount": row.get("RestartCount", 0),
    }


def docker_get(target, kind):
    with closing(DockerConnection()) as docker:
        docker.request("GET", target)
        with docker.getresponse() as response:
            if response.status == 404:
                return 404, "application/json", b"{}"
            if response.status != 200:
                return 503, "application/json", b"{}"
            if kind == "log":
                return 200, "application/octet-stream", response.read(64 * 1024 + 1)
            limit = 4 * 1024 * 1024
            raw = response.read(limit + 1)
    if len(raw) > limit:
        return 503, "application/json", b"{}"
    data = json.loads(raw)
    chosen = [list_fields(row) for row in data] if kind == "list" else detail_fields(data)
    return 200, "application/json", json.dumps(chosen).encode("utf-8")


def serve(connection):
    with connection.makefile("rb") as stream:
        line = stream.readline(512)
        ending = re.fullmatch(rb"GET ([^ ]+) HTTP/1\.[01]\r\n", line)
        target = ending[1].decode("ascii", "replace") if ending else ""
        kind = allowed(target)
        # Read the rest of the request so closing the socket never resets a valid response.
        for _ in range(16):
            header = stream.readline(1024)
            if header == b"\r\n":
                break
            if not header.endswith(b"\r\n"):
                return
        else:
            return
    try:
        status, content_type, payload = docker_get(target, kind) if kind else (403, "application/json", b"{}")
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        status, content_type, payload = 503, "application/json", b"{}"
    status_text = {200: "OK", 403: "Forbidden", 404: "Not Found", 503: "Service Unavailable"}[status]
    result = (
        f"HTTP/1.1 {status} {status_text}\r\nContent-Type: {content_type}\r\n"
        f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n"
    )
    connection.sendall(result.encode("ascii") + payload)


if __name__ == "__main__":
    with socket.socket(fileno=0) as connection:
        connection.settimeout(3)
        _, uid, _ = struct.unpack("3i", connection.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"),
        ))
        if uid == COLLECTOR_UID:
            try:
                serve(connection)
            except OSError:
                pass
