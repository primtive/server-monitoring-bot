import asyncio
import ssl
from dataclasses import dataclass
from uuid import UUID

import aiohttp

from .config import CraftyConfig

ACTIONS = {
    "start": ("Запустить", "start_server"),
    "stop": ("Остановить", "stop_server"),
    "restart": ("Перезапустить", "restart_server"),
}


class CraftyError(Exception):
    pass


@dataclass(frozen=True)
class GameServer:
    id: str
    name: str
    state: str
    players: str


def server_id(value) -> str:
    try:
        return str(UUID(str(value)))
    except ValueError as error:
        raise CraftyError("Некорректный идентификатор Minecraft-сервера.") from error


class CraftyClient:
    def __init__(self, config: CraftyConfig, session: aiohttp.ClientSession):
        self.config = config
        self.session = session
        self.ssl_context = ssl.create_default_context(cafile=config.ca_file or None) if config.url else None
        self.requests = asyncio.Semaphore(6)

    async def request(self, method: str, path: str):
        if not self.config.url or not self.config.token:
            raise CraftyError("Для Crafty нужен API-токен в конфигурации бота.")
        headers = {"Authorization": f"Bearer {self.config.token}"}
        try:
            async with asyncio.timeout(5), self.requests:
                async with self.session.request(
                    method, self.config.url + path, headers=headers, ssl=self.ssl_context,
                    allow_redirects=False,
                ) as response:
                    if response.status in (401, 403):
                        raise CraftyError("Crafty отклонил токен или у него нет нужных прав.")
                    if response.status == 404:
                        raise CraftyError("Сервер или команда недоступны в Crafty.")
                    if response.status != 200:
                        raise CraftyError("Crafty отклонил запрос. Проверьте сервер и права токена.")
                    payload = await response.json()
        except TimeoutError as error:
            message = "Crafty не ответил. Проверьте состояние сервера перед повтором." if method == "POST" else "Crafty не ответил вовремя."
            raise CraftyError(message) from error
        except (aiohttp.ClientError, ValueError) as error:
            raise CraftyError("Не удалось получить ответ Crafty.") from error
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            raise CraftyError("Crafty вернул ошибку.")
        return payload.get("data", payload)

    async def servers(self) -> list[tuple[str, str]]:
        data = await self.request("GET", "/api/v2/servers")
        rows = data.get("servers") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            raise CraftyError("Crafty вернул некорректный список серверов.")
        try:
            return sorted(
                ((server_id(row["server_id"]), str(row["server_name"])) for row in rows),
                key=lambda row: row[1].casefold(),
            )
        except (KeyError, TypeError) as error:
            raise CraftyError("Crafty вернул некорректный список серверов.") from error

    async def status(self, identity: str, name: str = "") -> GameServer:
        identity = server_id(identity)
        data = await self.request("GET", f"/api/v2/servers/{identity}/stats")
        if not isinstance(data, dict):
            raise CraftyError("Crafty вернул некорректный статус.")
        server_data = data.get("server_id")
        if isinstance(server_data, dict):
            name = name or server_data.get("server_name", "")
        name = name or data.get("server_name") or identity
        if data.get("waiting_start") or data.get("updating"):
            state = "Запускается / обновляется"
        elif data.get("running") is True:
            state = "В сети"
        elif data.get("crashed") is True:
            state = "Аварийная остановка"
        elif data.get("running") is False:
            state = "Остановлен"
        else:
            state = "Нет данных"
        online, capacity = data.get("online"), data.get("max")
        players = f"{online}/{capacity}" if online is not None and capacity is not None else "—"
        return GameServer(identity, str(name), state, players)

    async def action(self, identity: str, action: str) -> None:
        endpoint = ACTIONS[action][1]
        await self.request("POST", f"/api/v2/servers/{server_id(identity)}/action/{endpoint}")
