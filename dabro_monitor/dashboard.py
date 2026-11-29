import asyncio
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNotFound
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    BufferedInputFile, CallbackQuery, EphemeralMessageParameters, InlineKeyboardButton,
    InlineKeyboardMarkup, InputRichMessage, Message, ReplyParameters, WidgetQuery,
)

from .collector_api import CollectorError, collector_query
from .config import MonitorConfig
from .crafty import ACTIONS, CraftyClient, CraftyError
from .docker_metrics import CONTAINER_ID
from .render import format_cpu, format_disk, format_ip, format_memory, format_uptime
from .snapshot import Snapshot

GROUP_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
WIDGET_HTML = Path(__file__).with_name("status_widget.html").read_text(encoding="utf-8")
# custom_emoji_id values obtained with getStickerSet("DMJTGWebAicons").
ICONS = {
    "status": ("🖥", "5983589445687841895"),
    "ps": ("🗂", "5985711305560952789"),
    "crafty": ("🎛", "5987762886884200404"),
    "vpn": ("🛡", "5985846012915224160"),
    "refresh": ("🔄", "5985452499421630065"),
    "logs": ("📜", "5985817541577019490"),
}
SECTIONS = {"status": "Система", "ps": "Контейнеры", "crafty": "Crafty", "vpn": "VPN"}
STATE = {
    "running": "Работает", "exited": "Остановлен", "created": "Создан",
    "paused": "На паузе", "restarting": "Перезапускается", "dead": "Авария",
}
LOG_SECRET = re.compile(
    r"""(?i)(\b(?:authorization|token|api[_-]?key|password|passwd|secret)\b["']?\s*[:=]\s*["']?(?:bearer\s+)?)[^\s"',;]+"""
)
BOT_TOKEN = re.compile(r"\b[0-9]{5,16}:[A-Za-z0-9_-]{25,}\b")
FORMAT_ERRORS = (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound)


def local_time(unix: float) -> str:
    try:
        zone = ZoneInfo("Europe/Moscow")
    except ZoneInfoNotFoundError:
        zone = timezone.utc
    return datetime.fromtimestamp(unix, zone).strftime("%d.%m %H:%M:%S %Z")


def snapshot_data(snapshot: Snapshot | None) -> dict:
    if snapshot is None:
        return {"rows": [], "measured": ""}
    lines = [
        *format_cpu(snapshot).splitlines(), format_memory(snapshot), format_disk(snapshot),
        format_uptime(snapshot), format_ip(snapshot),
    ]
    age = max(0, time.monotonic() - snapshot.measured_at)
    return {
        "rows": [tuple(line.split(": ", 1)) for line in lines],
        "measured": "Замер · " + local_time(time.time() - age),
    }


@dataclass
class Page:
    title: str
    section: str
    rows: list[tuple[str, ...]] = field(default_factory=list)
    headings: tuple[str, ...] = ()
    note: str = ""
    buttons: list[list[InlineKeyboardButton]] = field(default_factory=list)

    def plain(self) -> str:
        return "\n".join(filter(None, (
            f"Dabro · {self.title}", self.note,
            *(" · ".join(row) for row in self.rows),
        )))

    def rich(self, icons: bool) -> InputRichMessage:
        title = escape(f"Dabro · {self.title}")
        glyph, emoji_id = ICONS[self.section]
        icon = f'<tg-emoji emoji-id="{emoji_id}">{glyph}</tg-emoji>' if icons else glyph
        html = f"<h3>{icon} {title}</h3>"
        if self.note:
            html += f"<p>{escape(self.note)}</p>"
        if self.headings and self.rows:
            cells = "".join(f"<th>{escape(value)}</th>" for value in self.headings)
            html += f"<table><tr>{cells}</tr>"
            for row in self.rows:
                html += "<tr>" + "".join(f"<td>{escape(str(value))}</td>" for value in row) + "</tr>"
            html += "</table>"
        else:
            html += "".join(
                f"<p><b>{escape(row[0])}</b> · {escape(row[1])}</p>" for row in self.rows
            )
        return InputRichMessage(html=html)


def button(label: str, route: str, icon: str = "", style: str | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=label, callback_data="dash:" + route,
        icon_custom_emoji_id=ICONS[icon][1] if icon else None, style=style,
    )


def keyboard(page: Page, icons: bool) -> InlineKeyboardMarkup:
    navigation = [
        [button(SECTIONS[name], name, name) for name in ("status", "ps")],
        [button(SECTIONS[name], name, name) for name in ("crafty", "vpn")],
    ]
    rows = [*page.buttons, *navigation]
    if not icons:
        alternatives = {emoji_id: glyph for glyph, emoji_id in ICONS.values()}
        rows = [[
            item.model_copy(update={
                "icon_custom_emoji_id": None,
                "text": f"{alternatives[item.icon_custom_emoji_id]} {item.text}",
            }) if item.icon_custom_emoji_id else item
            for item in row
        ] for row in rows]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def redact_logs(body: str, *secrets_to_hide: str) -> str:
    for secret in secrets_to_hide:
        if secret:
            body = body.replace(secret, "[скрыто]")
    body = LOG_SECRET.sub(r"\1[скрыто]", body)
    return BOT_TOKEN.sub("[скрыто]", body)


@dataclass(frozen=True)
class CraftyConfirmation:
    user: int
    chat: int
    message: int
    server: str
    action: str
    deadline: float


class Dashboard:
    def __init__(self, config: MonitorConfig, read_metrics, crafty: CraftyClient | None):
        self.config = config
        self.read_metrics = read_metrics
        self.crafty = crafty
        self.confirmations: dict[str, CraftyConfirmation] = {}
        self.docker_requests = asyncio.Semaphore(4)
        self.crafty_busy: set[str] = set()

    def private(self, chat, user: int) -> bool:
        return chat.type == ChatType.PRIVATE and chat.id == user and user in self.config.allowed_user_ids

    def allowed(self, chat, user: int) -> bool:
        return self.private(chat, user) or chat.type in GROUP_TYPES and chat.id == self.config.group_chat_id

    async def docker(self, operation: str, **parameters) -> dict:
        async with asyncio.timeout(9), self.docker_requests:
            return await collector_query(operation, **parameters)

    def status_page(self) -> Page:
        data = snapshot_data(self.read_metrics())
        return Page(
            "Система", "status", data["rows"], note=data["measured"] or "Нет свежих данных",
            buttons=[[button("Обновить", "status", "refresh")]],
        )

    def vpn_page(self) -> Page:
        snapshot = self.read_metrics()
        data = (snapshot.vpn if snapshot else None) or {}
        value = data.get("reachable")
        probe = {True: "Доступен", False: "Ошибка связи", None: "Нет данных"}[value]
        stamp = data.get("checked_at")
        return Page("VPN", "vpn", [
            ("Контейнер", str(data.get("container") or "Нет данных")), ("Telegram через VPN", probe),
        ], note="Проверка · " + local_time(stamp) if isinstance(stamp, (int, float)) else "",
            buttons=[[button("Обновить", "vpn", "refresh")]])

    async def docker_page(self, route: str, message: Message, user: int) -> Page:
        if route.startswith("container:"):
            identity = route.split(":")[1]
            data = await self.docker("details", id=identity)
            rows = [
                ("Образ", data["image"]),
                ("Состояние", STATE.get(data["state"], data["state"])),
                ("Проверка здоровья", data["health"] or "—"),
                ("Запущен", data["started"][:19].replace("T", " ") + " UTC"
                 if data["started"] and not data["started"].startswith("0001-") else "—"),
                ("Рестартов", str(data["restarts"])),
            ]
            if self.private(message.chat, user):
                logs = button("Логи", f"logs:{identity}", "logs")
            else:
                me = await message.bot.me()
                logs = InlineKeyboardButton(text="Логи в личке", url=f"https://t.me/{me.username}?start=logs_{identity}")
            return Page(data["name"], "ps", rows, buttons=[[
                logs, button("Обновить", route, "refresh"),
            ]])

        parts = route.split(":")
        all_containers = len(parts) == 3 and parts[1] == "all"
        view = "all" if all_containers else "running"
        index = int(parts[2]) if len(parts) == 3 and parts[2].isascii() and parts[2].isdigit() else 0
        data = await self.docker("list", all=all_containers, page=index)
        number, pages = data["page"], data["pages"]
        rows = [(row["name"][:32], STATE.get(row["state"], row.get("status") or "—")[:32],
                 ", ".join(row["ports"][:3]) or "—") for row in data["rows"]]
        selectors = [button(row["name"][:25], "container:" + row["id"]) for row in data["rows"]]
        pages_row = [
            button("Назад", f"ps:{view}:{number - 1}") if number else None,
            button("Далее", f"ps:{view}:{number + 1}") if number + 1 < pages else None,
            button("Запущенные" if all_containers else "Все", f"ps:{'running' if all_containers else 'all'}:0"),
            button("Обновить", f"ps:{view}:{number}", "refresh"),
        ]
        return Page("Контейнеры", "ps", rows, ("Имя", "Статус", "Порты"),
                    f"{data['count']} контейнеров · {number + 1}/{pages}",
                    [selectors[index:index + 2] for index in range(0, len(selectors), 2)]
                    + [[item for item in pages_row if item is not None]])

    async def crafty_page(self, route: str, message: Message, user: int) -> Page:
        if self.crafty is None:
            raise CraftyError("Crafty пока не подключён.")
        servers = await self.crafty.servers()
        if route.startswith("mc:"):
            identity = route.split(":")[1]
            name = dict(servers).get(identity)
            if name is None:
                raise CraftyError("У бота нет доступа к этому серверу.")
            server = await self.crafty.status(identity, name)
            actions = []
            if self.private(message.chat, user) and user in self.config.crafty.operators:
                keys = ("stop", "restart") if server.state == "В сети" else ("start",)
                if server.state not in ("Запускается / обновляется", "Нет данных"):
                    actions = [button(ACTIONS[key][0], f"act:{key}:{identity}") for key in keys]
            rows = [("Состояние", server.state), ("Игроки", server.players)]
            return Page(server.name, "crafty", rows, buttons=([actions] if actions else []) + [[
                button("Обновить", route, "refresh"),
                InlineKeyboardButton(text="Открыть Crafty", url=self.config.crafty.url),
            ]])

        parts = route.split(":")
        requested = int(parts[1]) if len(parts) == 2 and parts[1].isascii() and parts[1].isdigit() else 0
        count = max(1, (len(servers) + 5) // 6)
        index = min(requested, count - 1)
        shown = servers[index * 6:index * 6 + 6]

        async def safe_status(identity, name):
            try:
                return await self.crafty.status(identity, name)
            except CraftyError:
                return None

        states = await asyncio.gather(*(safe_status(identity, name) for identity, name in shown))
        rows = [(name[:40], state.state if state else "Нет данных", state.players if state else "—")
                for (_, name), state in zip(shown, states)]
        selectors = [button(name[:24], "mc:" + identity) for identity, name in shown]
        pager = [button("Обновить", f"crafty:{index}", "refresh")]
        if index:
            pager.insert(0, button("Назад", f"crafty:{index - 1}"))
        if index + 1 < count:
            pager.insert(0, button("Далее", f"crafty:{index + 1}"))
        return Page("Crafty", "crafty", rows, ("Minecraft", "Статус", "Игроки"),
                    f"{len(servers)} серверов · {index + 1}/{count}",
                    [selectors[pos:pos + 2] for pos in range(0, len(selectors), 2)] + [pager])

    async def page(self, route: str, message: Message, user: int) -> Page:
        section = route.split(":")[0]
        section = {"container": "ps", "mc": "crafty"}.get(section, section)
        try:
            if section == "status":
                return self.status_page()
            if section == "ps":
                return await self.docker_page(route, message, user)
            if section == "crafty":
                return await self.crafty_page(route, message, user)
            if section == "vpn":
                return self.vpn_page()
        except (CollectorError, CraftyError, TimeoutError) as error:
            note = str(error) or "Сервис не ответил вовремя."
            buttons = [[button("Обновить", route, "refresh")]]
            if section == "crafty" and self.config.crafty.url:
                buttons[0].append(InlineKeyboardButton(text="Открыть Crafty", url=self.config.crafty.url))
            return Page(SECTIONS[section], section, note=note, buttons=buttons)
        return self.status_page()

    async def send_page(self, message: Message, user: int, page: Page, callback: CallbackQuery | None = None):
        bot = message.bot
        if message.chat.type in GROUP_TYPES:
            if callback:
                target = {"ephemeral_message_parameters": EphemeralMessageParameters(
                    callback_query_id=callback.id,
                    replace_callback_query_message=bool(message.ephemeral_message_id),
                )}
            elif message.ephemeral_message_id:
                target = {
                    "chat_id": message.chat.id,
                    "ephemeral_message_parameters": EphemeralMessageParameters(receiver_user_id=user),
                    "reply_parameters": ReplyParameters(ephemeral_message_id=message.ephemeral_message_id),
                }
            else:
                launcher = page.section
                return await message.answer(
                    "Открыть Dabro", reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[[button(SECTIONS[launcher], launcher)]],
                    ),
                )
        else:
            target = {"chat_id": message.chat.id}
            if message.is_topic_message:
                target["message_thread_id"] = message.message_thread_id

        for icons in (True, False):
            markup = keyboard(page, icons)
            try:
                if callback and self.private(message.chat, user) and not message.widget:
                    edit = {"chat_id": message.chat.id, "message_id": message.message_id}
                    return await bot.edit_message_text(**edit, rich_message=page.rich(icons), reply_markup=markup)
                return await bot.send_rich_message(**target, rich_message=page.rich(icons), reply_markup=markup)
            except FORMAT_ERRORS as error:
                if "message is not modified" in str(error).lower():
                    return None
        try:
            return await bot.send_message(**target, text=page.plain(), reply_markup=keyboard(page, False))
        except FORMAT_ERRORS:
            if message.chat.type not in GROUP_TYPES:
                raise
            return None

    async def show(self, message: Message, user: int, route: str, callback: CallbackQuery | None = None):
        if message.chat.type in GROUP_TYPES and not callback and not message.ephemeral_message_id:
            return await self.send_page(message, user, Page(SECTIONS.get(route, "Система"), route))
        if route == "status" and self.private(message.chat, user):
            page = self.status_page()
            if callback and message.widget:
                try:
                    return await message.bot.edit_message_widget_data(
                        chat_id=message.chat.id, message_id=message.message_id,
                        chat_data=json.dumps(snapshot_data(self.read_metrics()), ensure_ascii=False),
                    )
                except FORMAT_ERRORS:
                    pass
            for icons in (True, False):
                try:
                    return await message.bot.send_widget(
                        chat_id=message.chat.id, html=WIDGET_HTML, height=290, allow_queries=True,
                        caption=page.plain(), chat_data=json.dumps(snapshot_data(self.read_metrics()), ensure_ascii=False),
                        reply_markup=keyboard(page, icons),
                    )
                except FORMAT_ERRORS:
                    continue
        return await self.send_page(message, user, await self.page(route, message, user), callback)

    async def logs(self, message: Message, user: int, identity: str):
        if not self.private(message.chat, user) or not CONTAINER_ID.fullmatch(identity):
            return
        try:
            data = await self.docker("logs", id=identity)
        except (CollectorError, TimeoutError) as error:
            return await message.answer(str(error) or "Сборщик не ответил вовремя.")
        safe = redact_logs(data["text"], message.bot.token, self.config.crafty.token)
        title = f"Логи · {data['name']}"
        if data["truncated"]:
            title += " · вывод обрезан"
        markup = InlineKeyboardMarkup(inline_keyboard=[[
            button("Обновить", f"logs:{identity}"), button("Контейнер", f"container:{identity}"),
        ]])
        if len(safe.encode()) < 2800:
            return await message.answer(
                f"<b>{escape(title)}</b>\n<pre>{escape(safe or 'Нет строк')}</pre>",
                parse_mode="HTML", protect_content=True, reply_markup=markup,
            )
        return await message.answer_document(
            BufferedInputFile(safe.encode()[:65536].decode("utf-8", "ignore").encode(), filename=f"{identity}.txt"),
            caption=title, protect_content=True, reply_markup=markup,
        )

    async def prompt_action(self, message: Message, user: int, action: str, identity: str):
        if (not self.private(message.chat, user) or user not in self.config.crafty.operators
                or action not in ACTIONS or self.crafty is None):
            return
        try:
            name = dict(await self.crafty.servers()).get(identity)
        except CraftyError as error:
            return await message.answer(str(error))
        if name is None:
            return await message.answer("У бота нет доступа к этому серверу.")
        now = time.monotonic()
        self.confirmations = {key: value for key, value in self.confirmations.items()
                              if value.deadline > now and value.user != user}
        nonce = secrets.token_urlsafe(12)
        prompt = await message.answer(
            f"{ACTIONS[action][0]} «{name}»? Подтверждение действует 60 секунд.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                button("Подтвердить", f"confirm:{nonce}", style="danger"),
                button("Отмена", f"cancel:{nonce}"),
            ]]),
        )
        self.confirmations[nonce] = CraftyConfirmation(user, message.chat.id, prompt.message_id, identity, action, time.monotonic() + 60)

    async def confirm(self, message: Message, user: int, operation: str, nonce: str):
        if not self.private(message.chat, user) or user not in self.config.crafty.operators:
            return
        pending = self.confirmations.get(nonce)
        if (pending is None or pending.deadline <= time.monotonic()
                or (pending.user, pending.chat, pending.message) != (user, message.chat.id, message.message_id)):
            return await message.answer("Подтверждение недействительно. Откройте карточку сервера ещё раз.")
        del self.confirmations[nonce]
        if operation == "cancel":
            return await message.edit_text("Действие отменено.")
        if self.crafty is None or pending.server in self.crafty_busy:
            return await message.edit_text("Обновите статус сервера перед новой командой.")
        self.crafty_busy.add(pending.server)
        try:
            await self.crafty.action(pending.server, pending.action)
        except CraftyError as error:
            return await message.edit_text(str(error))
        finally:
            self.crafty_busy.discard(pending.server)
        page = await self.page("mc:" + pending.server, message, user)
        page.note = "Crafty принял команду. Ниже показано текущее состояние."
        try:
            return await message.bot.edit_message_text(
                chat_id=message.chat.id, message_id=message.message_id,
                rich_message=page.rich(False), reply_markup=keyboard(page, False),
            )
        except FORMAT_ERRORS:
            return await message.edit_text(page.plain(), reply_markup=keyboard(page, False))

    def router(self) -> Router:
        router = Router()

        @router.message(Command("start", *SECTIONS, ignore_case=True))
        async def route_command(message: Message, command: CommandObject):
            if not message.from_user or not self.allowed(message.chat, message.from_user.id):
                return
            user = message.from_user.id
            if command.command.lower() == "start" and command.args and command.args.startswith("logs_"):
                return await self.logs(message, user, command.args.removeprefix("logs_"))
            return await self.show(message, user, command.command.lower().replace("start", "status"))

        @router.callback_query(F.data.startswith("dash:"))
        async def route_callback(query: CallbackQuery):
            message = query.message
            user = query.from_user.id
            if not isinstance(message, Message) or not self.allowed(message.chat, user):
                return await query.answer("Доступ закрыт.")
            route = query.data.removeprefix("dash:")
            parts = route.split(":")
            operation = parts[0]
            await query.answer()
            if operation == "logs" and len(parts) == 2:
                return await self.logs(message, user, parts[1])
            if operation == "act" and len(parts) == 3:
                return await self.prompt_action(message, user, parts[1], parts[2])
            if operation in ("confirm", "cancel") and len(parts) == 2:
                return await self.confirm(message, user, operation, parts[1])
            if operation in (*SECTIONS, "container", "mc") and (operation not in ("container", "mc") or len(parts) == 2):
                return await self.show(message, user, route, query)

        @router.widget_query()
        async def refresh_widget(query: WidgetQuery, bot: Bot):
            if (query.chat is None or not self.private(query.chat, query.from_user.id)
                    or query.message_id is None or query.data != "status:refresh"):
                return await bot.answer_widget_query(query.id)
            data = json.dumps(snapshot_data(self.read_metrics()), ensure_ascii=False)
            return await bot.answer_widget_query(query.id, data=data)

        return router
