import asyncio
import json
import socketserver
from pathlib import Path
from threading import Thread

from .docker_metrics import DOCKER_SOCKET, DockerReadError, container_details, container_logs, container_page

CONTROL_SOCKET = Path("/run/dabro/docker-control.sock")
MAX_RESPONSE = 512 * 1024


class CollectorError(Exception):
    pass


def handle_request(request: dict, docker_socket: Path) -> dict:
    operation = request.get("operation")
    if operation == "list":
        page = request.get("page", 0)
        if type(page) is not int or page < 0:
            raise DockerReadError("Некорректный номер страницы.")
        return container_page(docker_socket, request.get("all") is True, page)

    container_id = request.get("id")
    if not isinstance(container_id, str):
        raise DockerReadError("Некорректный контейнер.")
    if operation == "details":
        return container_details(docker_socket, container_id)
    if operation == "logs":
        return container_logs(docker_socket, container_id)
    raise DockerReadError("Неизвестная операция.")


class CollectorHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(3)
        try:
            request = json.loads(self.rfile.readline(512))
            result = {"data": handle_request(request, self.server.docker_socket)}
        except DockerReadError as error:
            result = {"error": str(error)}
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            result = {"error": "Сборщик Docker не смог обработать запрос."}
        try:
            self.wfile.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")
        except OSError:
            pass


class CollectorServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, path: Path = CONTROL_SOCKET, docker_socket: Path = DOCKER_SOCKET):
        self.path = path
        self.docker_socket = docker_socket
        if path.is_socket():
            path.unlink()
        super().__init__(str(path), CollectorHandler)
        path.chmod(0o600)

    def __enter__(self):
        Thread(target=self.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.shutdown()
        self.server_close()
        self.path.unlink(missing_ok=True)


async def collector_query(operation: str, **parameters) -> dict:
    try:
        async with asyncio.timeout(7):
            reader, writer = await asyncio.open_unix_connection(CONTROL_SOCKET, limit=MAX_RESPONSE)
            try:
                writer.write(json.dumps({"operation": operation, **parameters}).encode() + b"\n")
                await writer.drain()
                response = json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()
    except (OSError, ValueError) as error:
        raise CollectorError("Сборщик Docker недоступен.") from error
    if "error" in response:
        raise CollectorError(response["error"])
    return response["data"]
