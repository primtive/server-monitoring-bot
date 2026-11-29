import json
import re
import socket
import time
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from .snapshot import ContainerSummary

DOCKER_SOCKET = Path("/host/docker.sock")
LOG_BYTES = 64 * 1024
PAGE_SIZE = 3
CONTAINER_ID = re.compile(r"[0-9a-f]{12}")


class DockerReadError(Exception):
    pass


class DockerConnection(HTTPConnection):
    def __init__(self, path: Path) -> None:
        super().__init__("localhost", timeout=3)
        self.path = path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


def docker_get(path: Path, target: str, limit: int = 4 * 1024 * 1024) -> tuple[bytes, bool]:
    try:
        with closing(DockerConnection(path)) as connection:
            connection.request("GET", target)
            with connection.getresponse() as response:
                if response.status == 404:
                    raise DockerReadError("Контейнер больше недоступен.")
                if response.status != 200:
                    raise DockerReadError("Docker не смог выполнить запрос.")
                payload = response.read(limit + 1)
    except (OSError, HTTPException) as error:
        raise DockerReadError("Docker недоступен.") from error
    return payload[:limit], len(payload) > limit


def docker_json(path: Path, target: str):
    payload, truncated = docker_get(path, target)
    if truncated:
        raise DockerReadError("Ответ Docker слишком большой.")
    try:
        return json.loads(payload)
    except ValueError as error:
        raise DockerReadError("Docker вернул некорректный ответ.") from error


def container_summary(container: dict) -> ContainerSummary:
    names = container.get("Names") or []
    return {
        "name": names[0].lstrip("/") if names else container["Id"][:12],
        "image": container["Image"],
        "status": container.get("Status") or container.get("State", ""),
    }


def docker_ps(path: Path, limit: int) -> tuple[int | None, list[ContainerSummary] | None]:
    try:
        containers = docker_json(path, "/containers/json?all=0")
        if isinstance(containers, list):
            return len(containers), [container_summary(container) for container in containers[:limit]]
    except (DockerReadError, AttributeError, KeyError, TypeError):
        pass
    return None, None


def container_page(path: Path, all_containers: bool, page: int) -> dict:
    containers = docker_json(path, f"/containers/json?all={int(all_containers)}")
    if not isinstance(containers, list):
        raise DockerReadError("Docker вернул некорректный список.")
    containers.sort(key=lambda item: (item.get("State") != "running", container_summary(item)["name"]))
    page_count = max(1, (len(containers) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(0, page), page_count - 1)
    selected = containers[PAGE_SIZE * page:PAGE_SIZE * (page + 1)]
    rows = []
    for item in selected:
        row = container_summary(item)
        ports = sorted({
            f"{value['PublicPort']}/{value['Type']}"
            for value in (item.get("Ports") or []) if value.get("PublicPort")
        })
        rows.append({
            **row, "id": item["Id"][:12], "state": item.get("State", ""), "ports": ports[:8],
        })
    return {"count": len(containers), "page": page, "pages": page_count, "rows": rows}


def container_details(path: Path, container_id: str) -> dict:
    if not CONTAINER_ID.fullmatch(container_id):
        raise DockerReadError("Некорректный контейнер.")
    item = docker_json(path, f"/containers/{container_id}/json")
    state = item["State"]
    return {
        "id": container_id,
        "name": item["Name"].lstrip("/"),
        "image": item["Config"]["Image"],
        "state": state.get("Status", ""),
        "health": (state.get("Health") or {}).get("Status"),
        "started": state.get("StartedAt"),
        "restarts": item.get("RestartCount", 0),
        "tty": item["Config"].get("Tty", False),
    }


def decode_logs(payload: bytes, tty: bool) -> str:
    if tty:
        return payload.decode("utf-8", "replace")
    decoded = bytearray()
    offset = 0
    while len(payload) - offset >= 8:
        if payload[offset] not in (0, 1, 2, 3) or payload[offset + 1:offset + 4] != b"\0\0\0":
            return payload.decode("utf-8", "replace")
        length = int.from_bytes(payload[offset + 4:offset + 8], "big")
        offset += 8
        decoded.extend(payload[offset:offset + length])
        offset += length
    return decoded.decode("utf-8", "replace")


def container_logs(path: Path, container_id: str) -> dict:
    details = container_details(path, container_id)
    payload, truncated = docker_get(
        path, f"/containers/{container_id}/logs?stdout=1&stderr=1&timestamps=1&tail=50&follow=0",
        LOG_BYTES,
    )
    text = decode_logs(payload, details["tty"])
    lines = text.splitlines()
    return {"name": details["name"], "text": "\n".join(lines[-50:]), "truncated": truncated}


def vpn_status(path: Path, name: str, proxy_url: str) -> dict:
    container_status = None
    try:
        items = docker_json(path, "/containers/json?all=1")
        match = next((item for item in items if f"/{name}" in (item.get("Names") or [])), None)
        container_status = match.get("Status") if match else "Контейнер не найден"
    except (DockerReadError, AttributeError, TypeError):
        pass
    reachable = None
    if proxy_url:
        try:
            opener = build_opener(ProxyHandler({"https": proxy_url}))
            with opener.open("https://api.telegram.org/robots.txt", timeout=3) as response:
                reachable = response.status == 200
        except (OSError, URLError, ValueError):
            reachable = False
    return {"container": container_status, "reachable": reachable, "checked_at": time.time()}
