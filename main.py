from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
import uuid
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import (
    At,
    AtAll,
    Face,
    File,
    Forward,
    Image,
    Plain,
    Poke,
    Record,
    Reply,
    Video,
)
from astrbot.api.platform import MessageType
from astrbot.api.star import Context, Star, register
from astrbot.core.message.components import BaseMessageComponent
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.tencent_record_helper import tencent_silk_to_wav

from .runtime_patches import apply_runtime_patches


TELEGRAM_SOURCE_PLATFORMS = {"telegram", "telethon_userbot"}
SUPPORTED_SOURCE_PLATFORMS = {"aiocqhttp", *TELEGRAM_SOURCE_PLATFORMS}
DEFAULT_PREFIX_TEMPLATE = "╭─ {source_platform_label} · {source_group_name}\n╰─ {sender_name}\n"
STICKER_TEXT_RE = re.compile(r"^Sticker:\s*(?P<label>.+?)?\s*$", re.IGNORECASE)
MAX_MESSAGE_CACHE_SIZE = 2000


@dataclass(frozen=True)
class BridgeRule:
    qq_platform_id: str
    qq_group_id: str
    telegram_platform_id: str
    telegram_group_id: str


@dataclass(frozen=True)
class QQStickerHint:
    is_sticker: bool = False
    prefer_gif_file: bool = False


@dataclass
class CachedBridgeMessage:
    sender_id: str
    sender_name: str
    summary: str
    updated_at: float
    target_message_ids: dict[str, list[int]] | None = None


@dataclass(frozen=True)
class DailyHeaderRef:
    message_id: int
    header_text: str


@dataclass(frozen=True)
class MirrorMessageRef:
    source_platform_id: str
    source_group_id: str
    source_message_id: str
    cached: CachedBridgeMessage


@register(
    "astrbot_plugin_qq_tg_bridge",
    "Copilot",
    "QQ 群与 Telegram 群双向互通插件",
    "0.2.0",
)
class QQTelegramBridgePlugin(Star):
    """双向转发 QQ 群与 Telegram 群消息。

    配置 `bridge_rules` 后即可按映射进行转发。
    使用 `/bridgeid` 可以查看当前群的 platform_id / group_id / session_id。
    """

    def __init__(self, context: Context, config=None) -> None:
        super().__init__(context, config)
        self.config = config
        self._recent_relays: dict[str, float] = {}
        self._message_cache: dict[str, CachedBridgeMessage] = {}
        self._mtproto_message_aliases: dict[str, str] = {}
        self._pending_mtproto_messages: dict[str, list[dict[str, Any]]] = {}
        self._daily_header_cache: dict[str, DailyHeaderRef] = {}
        self._dynamic_bridge_rule_lines: list[str] = []
        self._disabled_static_bridge_rule_lines: set[str] = set()
        self._disabled_bridge_groups: set[str] = set()
        self._mtproto_delete_sync_override: bool | None = None
        self._mtproto_client: Any | None = None
        self._mtproto_task: asyncio.Task | None = None
        self._background_tasks: set[asyncio.Task] = set()

    async def initialize(self) -> None:
        apply_runtime_patches()
        await self._load_persistent_state()
        await self._start_mtproto_delete_watcher()

    async def terminate(self) -> None:
        await self._stop_mtproto_delete_watcher()
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()

    @filter.command("bridgeid")
    async def bridgeid(self, event: AstrMessageEvent) -> None:
        """显示当前群的桥接标识，方便填写 bridge_rules。"""
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            await self._send_command_notice(event, "该命令只能在群聊中使用。")
            return

        platform_type = event.get_platform_name()
        platform_id = event.get_platform_id()
        group_id = event.get_group_id()
        sender_name = event.get_sender_name() or event.get_sender_id() or "unknown"

        if platform_type == "aiocqhttp":
            example = f"{platform_id}|{group_id}|telegram平台ID|telegram群ID"
        elif self._is_telegram_platform(platform_type):
            example = f"qq平台ID|qqQQ群号|{platform_id}|{group_id}"
        else:
            example = "当前平台不是本插件支持的桥接源。"

        await self._send_command_notice(
            event,
            "\n".join(
                [
                    "当前桥接标识：",
                    f"- 平台类型: {platform_type}",
                    f"- 平台实例 ID: {platform_id}",
                    f"- 群 ID: {group_id}",
                    f"- 会话 ID: {event.unified_msg_origin}",
                    f"- 当前发送者: {sender_name}",
                    f"- 规则示例: {example}",
                ]
            )
        )

    @filter.command("namerefresh")
    async def namerefresh(self, event: AstrMessageEvent) -> None:
        if not self._ensure_group_chat(event):
            await self._send_command_notice(event, "该命令只能在桥接群中使用。")
            return

        refreshed = 0
        for target_platform_id, target_group_id in self._resolve_targets(event, self._load_bridge_rules()):
            refreshed += await self._refresh_daily_header_for_target(
                event,
                target_platform_id,
                target_group_id,
                force=True,
            )
        if refreshed:
            await self._send_command_notice(event, f"已刷新昵称引用，共更新 {refreshed} 个对端群。")
            return
        await self._send_command_notice(event, "当前群还没有可刷新的桥接引用。")

    @filter.command_group("bridge")
    def bridge(self) -> None:
        """桥接管理"""

    @bridge.command("help")
    async def bridge_help(self, event: AstrMessageEvent) -> None:
        await self._send_command_notice(event, self._bridge_help_text())

    @bridge.command("list")
    async def bridge_list(self, event: AstrMessageEvent) -> None:
        if not self._ensure_group_chat(event):
            await self._send_command_notice(event, "该命令只能在群聊中使用。")
            return

        rules = self._load_bridge_rules()
        targets = self._resolve_targets(event, rules)
        if not targets:
            await self._send_command_notice(event, "当前群还没有绑定任何桥接目标。")
            return

        lines = ["当前群桥接绑定："]
        for target_platform_id, target_group_id in targets:
            lines.append(f"- {target_platform_id} | {target_group_id}")
        await self._send_command_notice(event, "\n".join(lines))

    @bridge.command("status")
    async def bridge_status(self, event: AstrMessageEvent) -> None:
        if not self._ensure_group_chat(event):
            await self._send_command_notice(event, "该命令只能在群聊中使用。")
            return
        rules = self._load_bridge_rules()
        targets = self._resolve_targets(event, rules)
        mtproto_ready = bool(
            self.config
            and self.config.get("mtproto_api_id")
            and str(self.config.get("mtproto_api_hash", "") or "").strip()
            and str(self.config.get("mtproto_session_string", "") or "").strip()
        )
        lines = [
            f"当前群绑定数：{len(targets)}",
            f"当前群转发：{'开启' if self._is_bridge_group_enabled(event.get_platform_id(), event.get_group_id()) else '临时关闭'}",
            f"MTProto 撤回同步：{'开启' if self._mtproto_delete_sync_enabled() else '关闭'}",
            f"MTProto 凭据：{'已配置' if mtproto_ready else '未配置'}",
            f"MTProto 监听器：{'运行中' if self._mtproto_client is not None else '未运行'}",
            "帮助：/bridge help",
        ]
        for target_platform_id, target_group_id in targets:
            lines.append(f"- {target_platform_id} | {target_group_id}")
        await self._send_command_notice(event, "\n".join(lines))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bridge.command("on")
    async def bridge_on(self, event: AstrMessageEvent) -> None:
        await self._set_current_group_bridge_enabled(event, True)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bridge.command("off")
    async def bridge_off(self, event: AstrMessageEvent) -> None:
        await self._set_current_group_bridge_enabled(event, False)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bridge.command("toggle")
    async def bridge_toggle(self, event: AstrMessageEvent, action: str = "status") -> None:
        normalized = str(action or "status").strip().lower()
        if normalized not in {"on", "off", "status"}:
            await self._send_command_notice(
                event,
                "用法：/bridge toggle on|off|status",
            )
            return
        if normalized == "status":
            await self.bridge_status(event)
            return
        await self._set_current_group_bridge_enabled(event, normalized == "on")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bridge.command("recall")
    async def bridge_recall(self, event: AstrMessageEvent, action: str = "status") -> None:
        normalized = str(action or "status").strip().lower()
        if normalized not in {"on", "off", "status"}:
            await self._send_command_notice(
                event,
                "用法：/bridge recall on|off|status",
            )
            return

        if normalized == "status":
            await self.bridge_status(event)
            return

        mtproto_ready = bool(
            self.config
            and self.config.get("mtproto_api_id")
            and str(self.config.get("mtproto_api_hash", "") or "").strip()
            and str(self.config.get("mtproto_session_string", "") or "").strip()
        )
        if normalized == "on" and not mtproto_ready:
            await self._send_command_notice(
                event,
                "MTProto 凭据未配置，无法开启撤回同步。请先填写 api_id/api_hash/session_string。",
            )
            return

        await self._set_mtproto_delete_sync_enabled(normalized == "on")
        await self._send_command_notice(
            event,
            f"MTProto 撤回同步已{'开启' if normalized == 'on' else '关闭'}。",
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bridge.command("bind")
    async def bridge_bind(
        self,
        event: AstrMessageEvent,
        target_platform_id: str = "",
        target_group_id: str = "",
    ) -> None:
        if not self._ensure_group_chat(event):
            await self._send_command_notice(event, "该命令只能在群聊中使用。")
            return
        if not target_platform_id or not target_group_id:
            await self._send_command_notice(
                event,
                "用法：/bridge bind <target_platform_id> <target_group_id>",
            )
            return

        rule = self._build_rule_from_current_group(event, target_platform_id, target_group_id)
        if not rule:
            await self._send_command_notice(event, "当前平台不支持桥接绑定。")
            return
        normalized = self._format_rule(rule)
        if normalized not in self._dynamic_bridge_rule_lines:
            self._dynamic_bridge_rule_lines.append(normalized)
        self._disabled_static_bridge_rule_lines.discard(normalized)
        await self._persist_rule_state()
        await self._send_command_notice(
            event,
            f"已绑定：{target_platform_id} | {target_group_id}",
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bridge.command("unbind")
    async def bridge_unbind(
        self,
        event: AstrMessageEvent,
        target_platform_id: str = "",
        target_group_id: str = "",
    ) -> None:
        if not self._ensure_group_chat(event):
            await self._send_command_notice(event, "该命令只能在群聊中使用。")
            return
        if not target_platform_id or not target_group_id:
            await self._send_command_notice(
                event,
                "用法：/bridge unbind <target_platform_id> <target_group_id>",
            )
            return

        rule = self._build_rule_from_current_group(event, target_platform_id, target_group_id)
        if not rule:
            await self._send_command_notice(event, "当前平台不支持桥接解绑。")
            return
        normalized = self._format_rule(rule)
        removed = False
        if normalized in self._dynamic_bridge_rule_lines:
            self._dynamic_bridge_rule_lines = [
                line for line in self._dynamic_bridge_rule_lines if line != normalized
            ]
            removed = True
        if normalized in self._get_static_bridge_rule_lines():
            self._disabled_static_bridge_rule_lines.add(normalized)
            removed = True
        if not removed:
            await self._send_command_notice(event, "没有找到对应的桥接绑定。")
            return
        await self._persist_rule_state()
        await self._send_command_notice(
            event,
            f"已解绑：{target_platform_id} | {target_group_id}",
        )

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bridge.command("clear")
    async def bridge_clear(self, event: AstrMessageEvent) -> None:
        if not self._ensure_group_chat(event):
            await self._send_command_notice(event, "该命令只能在群聊中使用。")
            return

        removed = 0
        current_platform_id = event.get_platform_id()
        current_group_id = event.get_group_id()
        current_platform_name = event.get_platform_name()
        kept_dynamic: list[str] = []
        for line in self._dynamic_bridge_rule_lines:
            rule = self._parse_bridge_rule_line(line, 0, "dynamic")
            if not rule:
                continue
            if self._rule_matches_source(rule, current_platform_name, current_platform_id, current_group_id):
                removed += 1
                continue
            kept_dynamic.append(line)
        self._dynamic_bridge_rule_lines = kept_dynamic
        for line in self._get_static_bridge_rule_lines():
            rule = self._parse_bridge_rule_line(line, 0, "static")
            if rule and self._rule_matches_source(rule, current_platform_name, current_platform_id, current_group_id):
                self._disabled_static_bridge_rule_lines.add(line)
                removed += 1
        if not removed:
            await self._send_command_notice(event, "当前群没有可清空的桥接绑定。")
            return
        await self._persist_rule_state()
        await self._send_command_notice(event, f"已清空当前群的 {removed} 条桥接绑定。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bridge.command("mute")
    async def bridge_mute(
        self,
        event: AstrMessageEvent,
        arg1: str = "",
        arg2: str = "",
        arg3: str = "",
    ) -> None:
        await self._handle_admin_command(event, "mute", arg1, arg2, arg3)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bridge.command("unmute")
    async def bridge_unmute(
        self,
        event: AstrMessageEvent,
        arg1: str = "",
        arg2: str = "",
    ) -> None:
        await self._handle_admin_command(event, "unmute", arg1, arg2)

    @filter.permission_type(filter.PermissionType.ADMIN)
    @bridge.command("kick")
    async def bridge_kick(
        self,
        event: AstrMessageEvent,
        arg1: str = "",
        arg2: str = "",
    ) -> None:
        await self._handle_admin_command(event, "kick", arg1, arg2)

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def relay_group_message(self, event: AstrMessageEvent):
        """监听 QQ/TG 群消息并按规则桥接到对端群。"""
        if not self._is_enabled():
            return
        if event.get_platform_name() not in SUPPORTED_SOURCE_PLATFORMS:
            return
        if not self._is_bridge_group_enabled(event.get_platform_id(), event.get_group_id()):
            return
        if self._should_ignore_message(event):
            return
        self._prune_recent_relays()

        incoming_key = self._recent_key(
            platform_id=event.get_platform_id(),
            session_id=event.get_group_id(),
            digest=self._digest_components(event.get_messages()),
        )
        if incoming_key in self._recent_relays:
            logger.debug(
                "[qq_tg_bridge] skip relayed echo: %s %s",
                event.get_platform_id(),
                event.get_group_id(),
            )
            return

        rules = self._load_bridge_rules()
        if not rules:
            return

        bridge_event = str(event.get_extra("bridge_event", "") or "")
        if event.get_platform_name() == "aiocqhttp" and self._is_notice_event(event):
            await self._relay_qq_notice(event, rules)
            return
        if bridge_event == "message_reaction":
            await self._relay_telegram_reaction(event, rules)
            return
        if bridge_event == "edited_message":
            await self._relay_edited_message(event, rules)
            self._remember_source_message(event)
            return

        self._remember_source_message(event)

        for target_platform_id, target_group_id in self._resolve_targets(event, rules):
            target_platform = self.context.get_platform_inst(target_platform_id)
            if not target_platform:
                logger.warning(
                    "[qq_tg_bridge] target platform not found: %s",
                    target_platform_id,
                )
                continue

            target_platform_type = self._get_platform_type(target_platform)
            content_chain = await self._build_content_chain(event, target_platform_type)
            if not content_chain:
                continue

            await self._relay_regular_message(
                event,
                target_platform_id,
                target_group_id,
                content_chain,
            )

    @filter.event_message_type(filter.EventMessageType.OTHER_MESSAGE)
    async def relay_notice_event(self, event: AstrMessageEvent):
        if not self._is_enabled():
            return
        if event.get_platform_name() not in SUPPORTED_SOURCE_PLATFORMS:
            return
        if not self._is_bridge_group_enabled(event.get_platform_id(), event.get_group_id()):
            return

        rules = self._load_bridge_rules()
        if not rules:
            return

        bridge_event = str(event.get_extra("bridge_event", "") or "")
        if event.get_platform_name() == "aiocqhttp":
            await self._relay_qq_notice(event, rules)
            return
        if self._is_telegram_platform(event.get_platform_name()) and bridge_event == "message_reaction":
            await self._relay_telegram_reaction(event, rules)
            return

    def _is_enabled(self) -> bool:
        if not self.config:
            return True
        return bool(self.config.get("enabled", True))

    def _loop_guard_ttl(self) -> int:
        if not self.config:
            return 90
        ttl = self.config.get("loop_guard_ttl_seconds", 90)
        return ttl if isinstance(ttl, int) and ttl > 0 else 90

    def _is_telegram_platform(self, platform_name: str) -> bool:
        return platform_name in TELEGRAM_SOURCE_PLATFORMS

    def _mtproto_delete_sync_enabled(self) -> bool:
        if self._mtproto_delete_sync_override is not None:
            return self._mtproto_delete_sync_override
        if not self.config:
            return False
        return bool(self.config.get("mtproto_delete_sync_enabled", False))

    async def _load_persistent_state(self) -> None:
        dynamic_rules = await self.get_kv_data("dynamic_bridge_rules", [])
        disabled_static_rules = await self.get_kv_data("disabled_static_bridge_rules", [])
        disabled_groups = await self.get_kv_data("disabled_bridge_groups", [])
        mtproto_override = await self.get_kv_data("mtproto_delete_sync_enabled", None)
        if isinstance(dynamic_rules, list):
            self._dynamic_bridge_rule_lines = [
                str(line).strip() for line in dynamic_rules if str(line).strip()
            ]
        if isinstance(disabled_static_rules, list):
            self._disabled_static_bridge_rule_lines = {
                str(line).strip() for line in disabled_static_rules if str(line).strip()
            }
        if isinstance(disabled_groups, list):
            self._disabled_bridge_groups = {
                str(group_key).strip() for group_key in disabled_groups if str(group_key).strip()
            }
        if isinstance(mtproto_override, bool):
            self._mtproto_delete_sync_override = mtproto_override

    async def _persist_rule_state(self) -> None:
        await self.put_kv_data("dynamic_bridge_rules", self._dynamic_bridge_rule_lines)
        await self.put_kv_data(
            "disabled_static_bridge_rules",
            sorted(self._disabled_static_bridge_rule_lines),
        )
        await self.put_kv_data(
            "disabled_bridge_groups",
            sorted(self._disabled_bridge_groups),
        )

    async def _set_mtproto_delete_sync_enabled(self, enabled: bool) -> None:
        self._mtproto_delete_sync_override = enabled
        await self.put_kv_data("mtproto_delete_sync_enabled", enabled)
        if enabled:
            await self._start_mtproto_delete_watcher()
            return
        await self._stop_mtproto_delete_watcher()

    def _create_background_task(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _get_mtproto_alias_platform_id(self, rules: list[BridgeRule]) -> str:
        if self.config:
            alias = str(self.config.get("mtproto_platform_id_alias", "") or "").strip()
            if alias:
                return alias
        telegram_platform_ids = sorted({rule.telegram_platform_id for rule in rules})
        return telegram_platform_ids[0] if len(telegram_platform_ids) == 1 else ""

    def _get_mtproto_watch_chat_ids(
        self,
        alias_platform_id: str,
        rules: list[BridgeRule],
    ) -> list[int]:
        chat_ids: list[int] = []
        for rule in rules:
            if rule.telegram_platform_id != alias_platform_id:
                continue
            chat_id = rule.telegram_group_id.split("#", 1)[0].strip()
            try:
                chat_ids.append(int(chat_id))
            except ValueError:
                logger.warning(
                    "[qq_tg_bridge] invalid telegram group id for MTProto watch: %s",
                    rule.telegram_group_id,
                )
        return list(dict.fromkeys(chat_ids))

    def _build_mtproto_client_kwargs(self) -> dict[str, Any]:
        if not self.config:
            return {}
        proxy_type = str(self.config.get("mtproto_proxy_type", "") or "").strip().lower()
        if proxy_type == "mtproxy":
            proxy_type = "mtproto"
        if not proxy_type:
            return {}

        proxy_host = str(self.config.get("mtproto_proxy_host", "") or "").strip()
        proxy_port = self.config.get("mtproto_proxy_port", 0)
        proxy_port = proxy_port if isinstance(proxy_port, int) else int(str(proxy_port or 0))
        if not proxy_host or proxy_port <= 0:
            raise ValueError("启用 MTProto 删除监听代理时，必须填写 mtproto_proxy_host / mtproto_proxy_port。")

        if proxy_type in {"socks5", "socks4", "http"}:
            try:
                from python_socks import ProxyType
            except ImportError as exc:
                raise RuntimeError("缺少 python-socks，无法启用 MTProto 代理。") from exc

            proxy_type_map = {
                "socks5": ProxyType.SOCKS5,
                "socks4": ProxyType.SOCKS4,
                "http": ProxyType.HTTP,
            }
            return {
                "proxy": (
                    proxy_type_map[proxy_type],
                    proxy_host,
                    proxy_port,
                    True,
                    str(self.config.get("mtproto_proxy_username", "") or "").strip() or None,
                    str(self.config.get("mtproto_proxy_password", "") or "") or None,
                )
            }

        if proxy_type == "mtproto":
            proxy_secret = str(self.config.get("mtproto_proxy_secret", "") or "").strip()
            if not proxy_secret:
                raise ValueError("使用 MTProto 代理时，必须填写 mtproto_proxy_secret。")
            from telethon.network import connection

            mtproto_connection = getattr(
                connection, "ConnectionTcpMTProxyRandomizedIntermediate", None
            ) or getattr(connection, "ConnectionTcpMTProxyIntermediate", None)
            if mtproto_connection is None:
                raise RuntimeError("当前 Telethon 版本不支持 MTProto 代理连接。")
            return {
                "connection": mtproto_connection,
                "proxy": (proxy_host, proxy_port, proxy_secret),
            }

        raise ValueError("不支持的 mtproto_proxy_type，可选值: socks5, socks4, http, mtproto。")

    async def _start_mtproto_delete_watcher(self) -> None:
        if not self._mtproto_delete_sync_enabled():
            return
        if self._mtproto_client is not None:
            return
        if not self.config:
            return

        rules = self._load_bridge_rules()
        alias_platform_id = self._get_mtproto_alias_platform_id(rules)
        if not alias_platform_id:
            logger.warning(
                "[qq_tg_bridge] mtproto enabled but no mtproto_platform_id_alias configured"
            )
            return

        watch_chat_ids = self._get_mtproto_watch_chat_ids(alias_platform_id, rules)
        if not watch_chat_ids:
            logger.warning(
                "[qq_tg_bridge] mtproto enabled but no telegram groups mapped for alias %s",
                alias_platform_id,
            )
            return

        api_id = self.config.get("mtproto_api_id", 0)
        api_hash = str(self.config.get("mtproto_api_hash", "") or "").strip()
        session_string = str(self.config.get("mtproto_session_string", "") or "").strip()
        if not isinstance(api_id, int) or api_id <= 0 or not api_hash or not session_string:
            logger.warning(
                "[qq_tg_bridge] mtproto enabled but api_id/api_hash/session_string incomplete"
            )
            return

        try:
            from telethon import TelegramClient, events
            from telethon.sessions import StringSession
        except ImportError:
            logger.exception(
                "[qq_tg_bridge] Telethon 未安装，请先安装插件依赖后再启用 MTProto 删除监听"
            )
            return

        try:
            client = TelegramClient(
                StringSession(session_string),
                api_id,
                api_hash,
                **self._build_mtproto_client_kwargs(),
            )
            await client.connect()
            if not await client.is_user_authorized():
                logger.warning(
                    "[qq_tg_bridge] mtproto session_string 未授权，请重新生成后再试"
                )
                await client.disconnect()
                return

            @client.on(events.MessageDeleted())
            async def _handle_deleted(event):
                await self._on_mtproto_message_deleted(alias_platform_id, event)

            @client.on(events.NewMessage(chats=watch_chat_ids))
            async def _handle_new_message(event):
                await self._on_mtproto_new_message(alias_platform_id, event)

            @client.on(events.Raw())
            async def _handle_raw_update(event):
                await self._on_mtproto_raw_update(alias_platform_id, event)

            self._mtproto_client = client
            self._mtproto_task = asyncio.create_task(client.run_until_disconnected())
            logger.info(
                "[qq_tg_bridge] MTProto delete watcher started: alias=%s chats=%s",
                alias_platform_id,
                watch_chat_ids,
            )
        except Exception:
            logger.exception("[qq_tg_bridge] failed to start MTProto delete watcher")
            if self._mtproto_client is not None:
                try:
                    await self._mtproto_client.disconnect()
                except Exception:
                    logger.exception("[qq_tg_bridge] failed to close MTProto client after error")
            self._mtproto_client = None
            self._mtproto_task = None

    async def _stop_mtproto_delete_watcher(self) -> None:
        if self._mtproto_client is not None:
            try:
                await self._mtproto_client.disconnect()
            except Exception:
                logger.exception("[qq_tg_bridge] failed to stop MTProto delete watcher")
        if self._mtproto_task is not None and not self._mtproto_task.done():
            self._mtproto_task.cancel()
            try:
                await self._mtproto_task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("[qq_tg_bridge] mtproto watcher task ended with error")
        self._mtproto_client = None
        self._mtproto_task = None

    def _load_bridge_rules(self) -> list[BridgeRule]:
        rules: list[BridgeRule] = []
        seen: set[str] = set()
        static_lines = self._get_static_bridge_rule_lines()
        for line_no, raw_line in enumerate(static_lines, start=1):
            normalized = raw_line.strip()
            if normalized in self._disabled_static_bridge_rule_lines:
                continue
            rule = self._parse_bridge_rule_line(raw_line, line_no, "static")
            if not rule:
                continue
            key = self._format_rule(rule)
            if key in seen:
                continue
            seen.add(key)
            rules.append(rule)
        for line_no, raw_line in enumerate(self._dynamic_bridge_rule_lines, start=1):
            rule = self._parse_bridge_rule_line(raw_line, line_no, "dynamic")
            if not rule:
                continue
            key = self._format_rule(rule)
            if key in seen:
                continue
            seen.add(key)
            rules.append(rule)
        return rules

    def _get_static_bridge_rule_lines(self) -> list[str]:
        if not self.config:
            return []
        raw_rules = self.config.get("bridge_rules", "")
        if not isinstance(raw_rules, str) or not raw_rules.strip():
            return []
        return [
            line.strip()
            for line in raw_rules.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]

    def _parse_bridge_rule_line(
        self,
        raw_line: str,
        line_no: int,
        source_name: str,
    ) -> BridgeRule | None:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            return None
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 4 or not all(parts):
            logger.warning(
                "[qq_tg_bridge] invalid %s bridge rule at line %s: %s",
                source_name,
                line_no,
                raw_line,
            )
            return None
        return BridgeRule(
            qq_platform_id=parts[0],
            qq_group_id=parts[1],
            telegram_platform_id=parts[2],
            telegram_group_id=parts[3],
        )

    def _format_rule(self, rule: BridgeRule) -> str:
        return (
            f"{rule.qq_platform_id}|{rule.qq_group_id}|"
            f"{rule.telegram_platform_id}|{rule.telegram_group_id}"
        )

    def _resolve_targets(
        self,
        event: AstrMessageEvent,
        rules: list[BridgeRule],
    ) -> list[tuple[str, str]]:
        return self._resolve_targets_by_source(
            event.get_platform_name(),
            event.get_platform_id(),
            event.get_group_id(),
            rules,
        )

    def _resolve_targets_by_source(
        self,
        source_platform_name: str,
        source_platform_id: str,
        source_group_id: str,
        rules: list[BridgeRule],
    ) -> list[tuple[str, str]]:
        if not self._is_bridge_group_enabled(source_platform_id, source_group_id):
            return []
        targets: list[tuple[str, str]] = []

        for rule in rules:
            if (
                source_platform_name == "aiocqhttp"
                and source_platform_id == rule.qq_platform_id
                and source_group_id == rule.qq_group_id
                and self._is_bridge_group_enabled(
                    rule.telegram_platform_id,
                    rule.telegram_group_id,
                )
            ):
                targets.append((rule.telegram_platform_id, rule.telegram_group_id))
            elif (
                self._is_telegram_platform(source_platform_name)
                and source_platform_id == rule.telegram_platform_id
                and source_group_id == rule.telegram_group_id
                and self._is_bridge_group_enabled(
                    rule.qq_platform_id,
                    rule.qq_group_id,
                )
            ):
                targets.append((rule.qq_platform_id, rule.qq_group_id))

        return targets

    def _group_bridge_key(self, platform_id: str, group_id: str) -> str:
        return f"{platform_id}:{group_id}"

    def _is_bridge_group_enabled(self, platform_id: str, group_id: str) -> bool:
        return self._group_bridge_key(platform_id, group_id) not in self._disabled_bridge_groups

    async def _set_current_group_bridge_enabled(
        self,
        event: AstrMessageEvent,
        enabled: bool,
    ) -> None:
        if not self._ensure_group_chat(event):
            await self._send_command_notice(event, "该命令只能在群聊中使用。")
            return

        group_key = self._group_bridge_key(event.get_platform_id(), event.get_group_id())
        if enabled:
            self._disabled_bridge_groups.discard(group_key)
        else:
            self._disabled_bridge_groups.add(group_key)
        await self._persist_rule_state()
        await self._send_command_notice(
            event,
            f"当前群桥接转发已{'开启' if enabled else '临时关闭'}。",
        )

    def _rule_matches_source(
        self,
        rule: BridgeRule,
        source_platform_name: str,
        source_platform_id: str,
        source_group_id: str,
    ) -> bool:
        if source_platform_name == "aiocqhttp":
            return (
                source_platform_id == rule.qq_platform_id
                and source_group_id == rule.qq_group_id
            )
        if self._is_telegram_platform(source_platform_name):
            return (
                source_platform_id == rule.telegram_platform_id
                and source_group_id == rule.telegram_group_id
            )
        return False

    def _build_rule_from_current_group(
        self,
        event: AstrMessageEvent,
        target_platform_id: str,
        target_group_id: str,
    ) -> BridgeRule | None:
        if event.get_platform_name() == "aiocqhttp":
            return BridgeRule(
                qq_platform_id=event.get_platform_id(),
                qq_group_id=event.get_group_id(),
                telegram_platform_id=target_platform_id,
                telegram_group_id=target_group_id,
            )
        if self._is_telegram_platform(event.get_platform_name()):
            return BridgeRule(
                qq_platform_id=target_platform_id,
                qq_group_id=target_group_id,
                telegram_platform_id=event.get_platform_id(),
                telegram_group_id=event.get_group_id(),
            )
        return None

    def _ensure_group_chat(self, event: AstrMessageEvent) -> bool:
        return event.get_message_type() == MessageType.GROUP_MESSAGE and bool(event.get_group_id())

    def _command_cleanup_seconds(self) -> int:
        return 90

    async def _send_command_notice(self, event: AstrMessageEvent, text: str) -> None:
        sent_ids = await self._send_chain_to_target(
            None,
            event.get_platform_id(),
            event.get_group_id(),
            [Plain(text)],
            remember_mapping=False,
        )
        delete_ids = sent_ids + self._extract_sent_message_ids(
            getattr(event.message_obj, "message_id", None)
        )
        if delete_ids:
            self._create_background_task(
                self._delete_after_delay(
                    event.get_platform_id(),
                    event.get_group_id(),
                    delete_ids,
                    self._command_cleanup_seconds(),
                )
            )

    async def _delete_after_delay(
        self,
        platform_id: str,
        group_id: str,
        message_ids: list[int],
        delay_seconds: int,
    ) -> None:
        try:
            await asyncio.sleep(delay_seconds)
            await self._delete_platform_messages(platform_id, group_id, message_ids)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[qq_tg_bridge] failed delayed delete: %s %s", platform_id, group_id)

    async def _delete_platform_messages(
        self,
        platform_id: str,
        group_id: str,
        message_ids: list[int],
    ) -> None:
        platform = self.context.get_platform_inst(platform_id)
        if not platform:
            return
        platform_type = self._get_platform_type(platform)
        if platform_type == "aiocqhttp":
            await self._delete_qq_messages(platform_id, group_id, message_ids)
            return
        if platform_type in TELEGRAM_SOURCE_PLATFORMS:
            await self._delete_telegram_messages(platform_id, group_id, message_ids)

    async def _refresh_daily_header_for_target(
        self,
        event: AstrMessageEvent,
        target_platform_id: str,
        target_group_id: str,
        force: bool = False,
    ) -> int:
        header_text = self._build_header_text(event)
        cache_key = self._get_daily_header_key(event, target_platform_id, target_group_id)
        cached = self._daily_header_cache.get(cache_key)
        if cached and not force and cached.header_text == header_text:
            return 0
        if cached:
            await self._delete_platform_messages(
                target_platform_id,
                target_group_id,
                [cached.message_id],
            )
            self._daily_header_cache.pop(cache_key, None)
        header_ids = await self._send_chain_to_target(
            event,
            target_platform_id,
            target_group_id,
            [Plain(header_text)],
            remember_mapping=False,
        )
        if not header_ids:
            return 0
        self._daily_header_cache[cache_key] = DailyHeaderRef(
            message_id=header_ids[0],
            header_text=header_text,
        )
        return 1

    async def _handle_admin_command(
        self,
        event: AstrMessageEvent,
        action: str,
        arg1: str = "",
        arg2: str = "",
        arg3: str = "",
    ) -> None:
        if not self._ensure_group_chat(event):
            await self._send_command_notice(event, "该命令只能在群聊中使用。")
            return

        target = self._resolve_admin_target(event, action, arg1, arg2, arg3)
        if not target:
            usage = {
                "mute": "用法：回复镜像消息后 `/bridge mute 10m`，或 `/bridge mute <qq|telegram> <user_id> <10m>`",
                "unmute": "用法：回复镜像消息后 `/bridge unmute`，或 `/bridge unmute <qq|telegram> <user_id>`",
                "kick": "用法：回复镜像消息后 `/bridge kick`，或 `/bridge kick <qq|telegram> <user_id>`",
            }
            await self._send_command_notice(event, usage[action])
            return

        ok = 0
        errors: list[str] = []
        for target_platform_id, target_group_id in target["targets"]:
            try:
                await self._execute_admin_action(
                    action,
                    target_platform_id,
                    target_group_id,
                    target["user_id"],
                    target.get("duration_seconds"),
                )
                ok += 1
            except Exception as exc:
                errors.append(f"{target_platform_id}|{target_group_id}: {exc}")

        if ok and not errors:
            suffix = (
                f" {self._format_duration(target.get('duration_seconds'))}"
                if action == "mute" and target.get("duration_seconds")
                else ""
            )
            await self._send_command_notice(
                event,
                f"{action} 已执行，目标 {target['user_id']}，命中 {ok} 个群{suffix}。",
            )
            return
        if ok:
            await self._send_command_notice(
                event,
                f"{action} 部分成功，成功 {ok} 个，失败：\n" + "\n".join(errors[:6]),
            )
            return
        await self._send_command_notice(
            event,
            f"{action} 执行失败：\n" + ("\n".join(errors[:6]) if errors else "未找到可操作的目标。"),
        )

    def _resolve_admin_target(
        self,
        event: AstrMessageEvent,
        action: str,
        arg1: str = "",
        arg2: str = "",
        arg3: str = "",
    ) -> dict[str, Any] | None:
        mirrored = self._get_replied_mirror_target(event)
        if mirrored:
            duration_seconds = None
            if action == "mute":
                duration_seconds = self._parse_duration_seconds(arg1)
                if duration_seconds is None:
                    return None
            return {
                "user_id": mirrored.cached.sender_id,
                "targets": [(mirrored.source_platform_id, mirrored.source_group_id)],
                "duration_seconds": duration_seconds,
            }

        platform_name = str(arg1 or "").strip().lower()
        user_id = str(arg2 or "").strip()
        duration_text = str(arg3 or "").strip()
        if action in {"unmute", "kick"}:
            duration_text = ""
        if action == "mute":
            if not (platform_name and user_id and duration_text):
                return None
            duration_seconds = self._parse_duration_seconds(duration_text)
            if duration_seconds is None:
                return None
        else:
            if not (platform_name and user_id):
                return None
            duration_seconds = None

        desired_type = "aiocqhttp" if platform_name == "qq" else "telegram" if platform_name in {"telegram", "tg"} else ""
        if not desired_type:
            return None
        targets = [
            (platform_id, group_id)
            for platform_id, group_id in self._resolve_targets(event, self._load_bridge_rules())
            if self._get_platform_type(self.context.get_platform_inst(platform_id)) == desired_type
        ]
        if not targets:
            return None
        return {
            "user_id": user_id,
            "targets": targets,
            "duration_seconds": duration_seconds,
        }

    def _get_replied_mirror_target(self, event: AstrMessageEvent) -> MirrorMessageRef | None:
        raw_message = getattr(event.message_obj, "raw_message", None)
        reply_message_id = ""
        if event.get_platform_name() == "aiocqhttp":
            reply_message_id = str(self._extract_onebot_reply_id(raw_message) or "")
        elif self._is_telegram_platform(event.get_platform_name()):
            telegram_message = getattr(raw_message, "effective_message", None) or getattr(raw_message, "message", None) or raw_message
            reply_to = getattr(telegram_message, "reply_to_message", None)
            reply_message_id = str(getattr(reply_to, "message_id", "") or "")
        if not reply_message_id:
            return None
        return self._find_mirror_by_target_message(
            event.get_platform_id(),
            event.get_group_id(),
            reply_message_id,
        )

    def _find_mirror_by_target_message(
        self,
        target_platform_id: str,
        target_group_id: str,
        target_message_id: str,
    ) -> MirrorMessageRef | None:
        cache_key = f"{target_platform_id}:{target_group_id}"
        for source_key, cached in self._message_cache.items():
            target_ids = (cached.target_message_ids or {}).get(cache_key, [])
            if int(target_message_id) not in [int(x) for x in target_ids]:
                continue
            source_platform_id, source_group_id, source_message_id = source_key.split(":", 2)
            return MirrorMessageRef(
                source_platform_id=source_platform_id,
                source_group_id=source_group_id,
                source_message_id=source_message_id,
                cached=cached,
            )
        return None

    def _extract_onebot_reply_id(self, raw_message) -> str:
        segments = getattr(raw_message, "message", None)
        if segments is None:
            return ""
        for segment in segments:
            seg_type = segment.get("type") if isinstance(segment, dict) else getattr(segment, "type", "")
            if str(seg_type).lower() != "reply":
                continue
            data = segment.get("data", {}) if isinstance(segment, dict) else getattr(segment, "data", {}) or {}
            if isinstance(data, dict) and data.get("id"):
                return str(data.get("id"))
        return ""

    def _parse_duration_seconds(self, text: str) -> int | None:
        normalized = str(text or "").strip().lower()
        match = re.fullmatch(r"(\d+)(s|m|h|d)?", normalized)
        if not match:
            return None
        value = int(match.group(1))
        unit = match.group(2) or "m"
        factor = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        seconds = value * factor
        return seconds if seconds > 0 else None

    def _format_duration(self, seconds: int | None) -> str:
        if not seconds:
            return ""
        if seconds % 86400 == 0:
            return f"{seconds // 86400}d"
        if seconds % 3600 == 0:
            return f"{seconds // 3600}h"
        if seconds % 60 == 0:
            return f"{seconds // 60}m"
        return f"{seconds}s"

    async def _execute_admin_action(
        self,
        action: str,
        target_platform_id: str,
        target_group_id: str,
        user_id: str,
        duration_seconds: int | None = None,
    ) -> None:
        target_platform = self.context.get_platform_inst(target_platform_id)
        if not target_platform:
            raise RuntimeError("target platform not found")
        target_platform_type = self._get_platform_type(target_platform)
        if target_platform_type == "aiocqhttp":
            client = target_platform.get_client()
            if action == "mute":
                await client.call_action(
                    action="set_group_ban",
                    group_id=int(target_group_id),
                    user_id=int(user_id),
                    duration=int(duration_seconds or 0),
                )
                return
            if action == "unmute":
                await client.call_action(
                    action="set_group_ban",
                    group_id=int(target_group_id),
                    user_id=int(user_id),
                    duration=0,
                )
                return
            if action == "kick":
                await client.call_action(
                    action="set_group_kick",
                    group_id=int(target_group_id),
                    user_id=int(user_id),
                    reject_add_request=False,
                )
                return
        if target_platform_type in TELEGRAM_SOURCE_PLATFORMS:
            from telegram import ChatPermissions

            client = target_platform.get_client()
            chat_id = int(target_group_id.split("#", 1)[0])
            telegram_user_id = int(user_id)
            if action == "mute":
                await client.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=telegram_user_id,
                    permissions=ChatPermissions(),
                    until_date=int(time.time()) + int(duration_seconds or 0),
                    use_independent_chat_permissions=True,
                )
                return
            if action == "unmute":
                await client.restrict_chat_member(
                    chat_id=chat_id,
                    user_id=telegram_user_id,
                    permissions=ChatPermissions.all_permissions(),
                    use_independent_chat_permissions=True,
                )
                return
            if action == "kick":
                await client.ban_chat_member(chat_id=chat_id, user_id=telegram_user_id)
                await client.unban_chat_member(chat_id=chat_id, user_id=telegram_user_id, only_if_banned=True)
                return
        raise RuntimeError(f"unsupported admin action target: {target_platform_type}")

    def _should_ignore_message(self, event: AstrMessageEvent) -> bool:
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            return True

        sender_id = str(event.get_sender_id() or "").strip()
        self_id = str(event.get_self_id() or "").strip()
        if sender_id and self_id and sender_id == self_id:
            return True

        text = (event.get_message_str() or "").strip()
        if not text:
            return False

        if self.config and self.config.get("ignore_commands", True) and text.startswith("/"):
            return True
        if text.startswith("#"):
            return True
        return False

    async def _build_forward_chain(
        self,
        event: AstrMessageEvent,
        target_platform_type: str,
    ) -> list[BaseMessageComponent]:
        result: list[BaseMessageComponent] = []
        qq_sticker_hint = self._get_qq_sticker_hint(event)

        prefix = self._render_prefix(event)
        if prefix:
            result.append(Plain(prefix))

        for component in event.get_messages():
            converted = await self._convert_component(
                event, component, target_platform_type, qq_sticker_hint
            )
            if converted:
                result.extend(converted)

        result = self._compact_chain(result)
        if self.config and self.config.get("skip_empty_messages", True):
            if not self._has_meaningful_content(result):
                return []

        return result

    async def _build_content_chain(
        self,
        event: AstrMessageEvent,
        target_platform_type: str,
    ) -> list[BaseMessageComponent]:
        result: list[BaseMessageComponent] = []
        qq_sticker_hint = self._get_qq_sticker_hint(event)
        for component in event.get_messages():
            converted = await self._convert_component(
                event, component, target_platform_type, qq_sticker_hint
            )
            if converted:
                result.extend(converted)
        return self._compact_chain(result)

    async def _relay_regular_message(
        self,
        event: AstrMessageEvent,
        target_platform_id: str,
        target_group_id: str,
        content_chain: list[BaseMessageComponent],
    ) -> None:
        if self._event_has_reply(event):
            await self._send_chain_to_target(
                event,
                target_platform_id,
                target_group_id,
                content_chain,
            )
            return
        mirrored_reply_message_id = self._get_target_reply_message_id(
            event,
            target_platform_id,
            target_group_id,
        )
        if self._is_voice_only_chain(content_chain):
            sent_ids = await self._send_chain_to_target(
                event,
                target_platform_id,
                target_group_id,
                content_chain,
                reply_to_message_id=mirrored_reply_message_id,
            )
            target_platform = self.context.get_platform_inst(target_platform_id)
            target_platform_type = self._get_platform_type(target_platform) if target_platform else ""
            should_send_header_reply = target_platform_type == "aiocqhttp" or (
                event.get_platform_name() == "aiocqhttp"
                and target_platform_type in TELEGRAM_SOURCE_PLATFORMS
            )
            if should_send_header_reply and sent_ids:
                await self._send_chain_to_target(
                    event,
                    target_platform_id,
                    target_group_id,
                    [Plain(self._build_header_text(event))],
                    reply_to_message_id=sent_ids[0],
                    remember_mapping=False,
                )
            return
        if mirrored_reply_message_id is not None:
            await self._send_chain_to_target(
                event,
                target_platform_id,
                target_group_id,
                content_chain,
                reply_to_message_id=mirrored_reply_message_id,
            )
            return
        await self._refresh_daily_header_for_target(
            event,
            target_platform_id,
            target_group_id,
            force=False,
        )
        reply_to_message_id = self._get_daily_header_message_id(
            event,
            target_platform_id,
            target_group_id,
        )
        if reply_to_message_id is None:
            return
        await self._send_chain_to_target(
            event,
            target_platform_id,
            target_group_id,
            content_chain,
            reply_to_message_id=reply_to_message_id,
        )

    async def _relay_edited_message(
        self,
        event: AstrMessageEvent,
        rules: list[BridgeRule],
    ) -> None:
        old_summary = self._get_cached_message_summary(event) or "（旧内容未知）"
        for target_platform_id, target_group_id in self._resolve_targets(event, rules):
            target_platform = self.context.get_platform_inst(target_platform_id)
            if not target_platform:
                continue
            target_platform_type = self._get_platform_type(target_platform)
            content_chain = await self._build_content_chain(event, target_platform_type)
            notice_chain: list[BaseMessageComponent] = []
            prefix = self._render_prefix(event)
            if prefix:
                notice_chain.append(Plain(prefix))
            notice_chain.append(
                Plain(f"[编辑消息]\n[原消息] {self._summarize_text(old_summary, 120)}\n[新内容]\n")
            )
            notice_chain.extend(content_chain)
            if not self._has_meaningful_content(notice_chain):
                continue
            await self._send_chain_to_target(
                event,
                target_platform_id,
                target_group_id,
                notice_chain,
            )

    async def _relay_qq_notice(
        self,
        event: AstrMessageEvent,
        rules: list[BridgeRule],
    ) -> None:
        raw_message = getattr(event.message_obj, "raw_message", None)
        notice_type = str(self._get_raw_value(raw_message, "notice_type", "") or "")
        if notice_type != "group_recall":
            return

        recalled_user_id = str(self._get_raw_value(raw_message, "user_id", "") or "")
        operator_id = str(self._get_raw_value(raw_message, "operator_id", "") or "")
        self_id = str(self._get_raw_value(raw_message, "self_id", "") or event.get_self_id() or "")
        if (recalled_user_id and recalled_user_id == self_id) or (
            operator_id and operator_id == self_id
        ):
            logger.debug("[qq_tg_bridge] skip bot recall notice: self_id=%s", self_id)
            return
        message_id = str(self._get_raw_value(raw_message, "message_id", "") or "")
        cached = self._get_cached_message(
            event.get_platform_id(),
            event.get_group_id(),
            message_id,
        )
        if cached and cached.target_message_ids:
            for target_platform_id, target_group_id in self._resolve_targets(event, rules):
                target_platform = self.context.get_platform_inst(target_platform_id)
                if not target_platform or self._get_platform_type(target_platform) not in TELEGRAM_SOURCE_PLATFORMS:
                    continue
                target_ids = cached.target_message_ids.get(
                    f"{target_platform_id}:{target_group_id}",
                    [],
                )
                if not target_ids:
                    continue
                await self._delete_telegram_messages(target_platform_id, target_group_id, target_ids)
            return
        sender_name = cached.sender_name if cached else recalled_user_id or "未知用户"
        summary = cached.summary if cached else "（原消息内容未知）"
        operator_name = operator_id or sender_name
        if operator_id and recalled_user_id and operator_id != recalled_user_id:
            body = (
                f"[撤回通知] {operator_name} 撤回了 {sender_name} 的消息\n"
                f"[原消息] {self._summarize_text(summary, 120)}"
            )
        else:
            body = (
                f"[撤回通知] {sender_name} 撤回了一条消息\n"
                f"[原消息] {self._summarize_text(summary, 120)}"
            )
        await self._send_notice_to_targets(event, rules, body)

    async def _relay_telegram_reaction(
        self,
        event: AstrMessageEvent,
        rules: list[BridgeRule],
    ) -> None:
        raw_message = getattr(event.message_obj, "raw_message", None)
        reaction_update = getattr(raw_message, "message_reaction", None)
        if not reaction_update:
            return

        message_id = str(getattr(reaction_update, "message_id", "") or "")
        cached = self._get_cached_message(
            event.get_platform_id(),
            event.get_group_id(),
            message_id,
        )
        summary = cached.summary if cached else "（原消息内容未知）"
        old_reaction = self._render_telegram_reactions(
            getattr(reaction_update, "old_reaction", ()) or ()
        )
        new_reaction = self._render_telegram_reactions(
            getattr(reaction_update, "new_reaction", ()) or ()
        )
        if new_reaction:
            body = (
                f"[消息反应] {self._get_sender_display_name(event)} 添加/更新了反应 {new_reaction}\n"
                f"[原消息] {self._summarize_text(summary, 120)}"
            )
        elif old_reaction:
            body = (
                f"[消息反应] {self._get_sender_display_name(event)} 取消了反应 {old_reaction}\n"
                f"[原消息] {self._summarize_text(summary, 120)}"
            )
        else:
            return
        await self._send_notice_to_targets(event, rules, body)

    async def _send_notice_to_targets(
        self,
        event: AstrMessageEvent,
        rules: list[BridgeRule],
        body: str,
    ) -> None:
        notice_chain = [Plain(self._render_prefix(event)), Plain(body)]
        for target_platform_id, target_group_id in self._resolve_targets(event, rules):
            await self._send_chain_to_target(
                event,
                target_platform_id,
                target_group_id,
                notice_chain,
            )

    async def _convert_component(
        self,
        event: AstrMessageEvent,
        component: BaseMessageComponent,
        target_platform_type: str,
        qq_sticker_hint: QQStickerHint,
    ) -> list[BaseMessageComponent]:
        if isinstance(component, Plain):
            text = self._normalize_plain_text(component.text)
            if not text:
                return []
            return [Plain(text)]

        if isinstance(component, Image):
            if self.config and not self.config.get("relay_images", True):
                return [Plain("[图片]")]
            source = component.url or component.file
            if (
                source
                and target_platform_type in TELEGRAM_SOURCE_PLATFORMS
                and qq_sticker_hint.prefer_gif_file
            ):
                return [self._build_file_segment(component, source, force_gif_extension=True)]
            if source:
                return [Image(file=source, url=component.url or source)]
            else:
                try:
                    return [Image.fromBase64(await component.convert_to_base64())]
                except Exception as exc:
                    logger.warning("[qq_tg_bridge] image fallback used: %s", exc)
                    return [Plain("[图片]")]

        if isinstance(component, Reply):
            replied_sender = component.sender_nickname or component.sender_id or "未知用户"
            summary = self._summarize_text(
                (component.message_str or "").strip()
                or self._extract_plain_text(component.chain or [])
                or "原消息"
            )
            replier_sender = self._get_sender_display_name(event)
            separator = "----------"
            if target_platform_type in TELEGRAM_SOURCE_PLATFORMS:
                separator = "- - - - - - - - - - - "
            return [Plain(f"[{replied_sender}]{summary}\n{separator}\n[{replier_sender}]")]

        if isinstance(component, AtAll):
            return [Plain("@全体成员 ")]

        if isinstance(component, At):
            target = component.name or str(component.qq)
            return [Plain(f"@{target} ")]

        if isinstance(component, Face):
            return [Plain(self._render_face(component.id, target_platform_type))]

        if isinstance(component, File):
            name = getattr(component, "name", None) or "文件"
            try:
                file_source = await component.get_file(allow_return_url=True)
                if file_source:
                    if file_source.startswith(("http://", "https://")):
                        return [File(name=name, url=file_source)]
                    return [File(name=name, file=file_source)]
            except Exception as exc:
                logger.warning("[qq_tg_bridge] file fallback used: %s", exc)
            return [Plain(f"[文件:{name}]")]

        if isinstance(component, Record):
            if target_platform_type == "aiocqhttp":
                try:
                    local_path = await component.convert_to_file_path()
                    return [Record.fromFileSystem(local_path, url=local_path)]
                except Exception as exc:
                    logger.warning("[qq_tg_bridge] voice fallback used: %s", exc)
                    return [Plain("[语音]")]
            qq_record_source = self._resolve_qq_record_source(event)
            if qq_record_source:
                if qq_record_source.startswith(("http://", "https://")):
                    return [Record.fromURL(qq_record_source, text=getattr(component, "text", None))]
                if os.path.exists(qq_record_source):
                    if event.get_platform_name() == "aiocqhttp" and target_platform_type == "telegram":
                        qq_record_source = await self._convert_qq_voice_for_telegram(qq_record_source)
                    return [Record.fromFileSystem(qq_record_source, text=getattr(component, "text", None))]
            path_value = str(getattr(component, "path", "") or "").strip()
            url_value = str(getattr(component, "url", "") or "").strip()
            file_value = str(getattr(component, "file", "") or "").strip()
            for candidate in (path_value, url_value, file_value):
                if not candidate:
                    continue
                if candidate.startswith(("http://", "https://")):
                    return [Record.fromURL(candidate, text=getattr(component, "text", None))]
                if candidate.startswith("file:///"):
                    local_path = candidate[8:]
                    if os.path.exists(local_path):
                        if event.get_platform_name() == "aiocqhttp" and target_platform_type == "telegram":
                            local_path = await self._convert_qq_voice_for_telegram(local_path)
                        return [Record.fromFileSystem(local_path, url=url_value or candidate, text=getattr(component, "text", None))]
                ready_candidate = await self._wait_for_qq_media_local_path(candidate)
                if ready_candidate:
                    if event.get_platform_name() == "aiocqhttp" and target_platform_type == "telegram":
                        ready_candidate = await self._convert_qq_voice_for_telegram(ready_candidate)
                    return [Record.fromFileSystem(ready_candidate, url=url_value or ready_candidate, text=getattr(component, "text", None))]
                resolved_candidate = self._resolve_qq_media_local_path(candidate)
                if resolved_candidate:
                    if event.get_platform_name() == "aiocqhttp" and target_platform_type == "telegram":
                        resolved_candidate = await self._convert_qq_voice_for_telegram(resolved_candidate)
                    return [Record.fromFileSystem(resolved_candidate, url=url_value or resolved_candidate, text=getattr(component, "text", None))]
                if os.path.exists(candidate):
                    if event.get_platform_name() == "aiocqhttp" and target_platform_type == "telegram":
                        candidate = await self._convert_qq_voice_for_telegram(candidate)
                    return [Record.fromFileSystem(candidate, url=url_value or candidate, text=getattr(component, "text", None))]
                if candidate.startswith("/") or candidate.startswith("file:///"):
                    local_candidate = candidate[8:] if candidate.startswith("file:///") else candidate
                    if event.get_platform_name() == "aiocqhttp" and target_platform_type == "telegram":
                        local_candidate = await self._convert_qq_voice_for_telegram(local_candidate)
                    return [Record.fromFileSystem(local_candidate, url=url_value or local_candidate, text=getattr(component, "text", None))]
            try:
                local_path = await component.convert_to_file_path()
                if event.get_platform_name() == "aiocqhttp" and target_platform_type == "telegram":
                    local_path = await self._convert_qq_voice_for_telegram(local_path)
                return [Record.fromFileSystem(local_path, url=url_value or local_path, text=getattr(component, "text", None))]
            except Exception as exc:
                logger.warning(
                    "[qq_tg_bridge] voice fallback used: %s; file=%r path=%r url=%r raw_source=%r",
                    exc,
                    getattr(component, "file", None),
                    getattr(component, "path", None),
                    getattr(component, "url", None),
                    qq_record_source,
                )
                return [Plain("[语音]")]

        if isinstance(component, Video):
            source = getattr(component, "file", None) or getattr(component, "path", None)
            if source and target_platform_type == "aiocqhttp":
                try:
                    local_path = await component.convert_to_file_path()
                    return [Video(file=local_path, path=local_path)]
                except Exception as exc:
                    logger.warning("[qq_tg_bridge] video fallback used: %s", exc)
                    return [Plain("[视频]")]
            if source:
                return [Video(file=source, path=getattr(component, "path", None) or source)]
            return [Plain("[视频]")]

        if isinstance(component, Forward):
            return [Plain("[转发消息]")]

        if isinstance(component, Poke):
            return [Plain("[戳一戳]")]

        return [Plain(f"[{component.__class__.__name__}]")]

    def _render_prefix(self, event: AstrMessageEvent) -> str:
        template = DEFAULT_PREFIX_TEMPLATE
        if self.config:
            conf_template = self.config.get("prefix_template", template)
            if isinstance(conf_template, str) and conf_template.strip():
                template = conf_template

        group_name = getattr(getattr(event.message_obj, "group", None), "group_name", "")
        sender_name = self._get_sender_display_name(event)
        values = {
            "source_platform_type": event.get_platform_name(),
            "source_platform_label": self._get_platform_label(event.get_platform_name()),
            "source_platform_id": event.get_platform_id(),
            "source_group_id": event.get_group_id(),
            "source_group_name": group_name or event.get_group_id(),
            "sender_id": event.get_sender_id(),
            "sender_name": sender_name,
        }
        try:
            rendered = template.format_map(values)
        except KeyError as exc:
            logger.warning("[qq_tg_bridge] invalid prefix_template key: %s", exc)
            rendered = DEFAULT_PREFIX_TEMPLATE.format_map(values)

        return rendered

    def _get_platform_label(self, platform_name: str) -> str:
        return {
            "aiocqhttp": "QQ",
            "telegram": "Telegram",
            "telethon_userbot": "Telegram",
        }.get(platform_name, platform_name or "未知平台")

    def _get_sender_display_name(self, event: AstrMessageEvent) -> str:
        if self._is_telegram_platform(event.get_platform_name()):
            telegram_name = self._get_telegram_sender_name(event)
            if telegram_name:
                return telegram_name
        elif event.get_platform_name() == "aiocqhttp":
            qq_name = self._get_qq_sender_name(event)
            if qq_name:
                return qq_name
        return event.get_sender_name() or event.get_sender_id() or "未知用户"

    def _get_telegram_sender_name(self, event: AstrMessageEvent) -> str:
        raw_message = getattr(event.message_obj, "raw_message", None)
        telegram_message = getattr(raw_message, "effective_message", None) or getattr(
            raw_message,
            "message",
            None,
        )
        from_user = getattr(telegram_message, "from_user", None)
        if not from_user:
            return ""

        first_name = str(getattr(from_user, "first_name", "") or "").strip()
        last_name = str(getattr(from_user, "last_name", "") or "").strip()
        username = str(getattr(from_user, "username", "") or "").strip()

        full_name = " ".join(part for part in (first_name, last_name) if part).strip()
        if full_name and username:
            return f"{full_name} (@{username})"
        if full_name:
            return full_name
        if username:
            return f"@{username}"
        return ""

    def _get_qq_sender_name(self, event: AstrMessageEvent) -> str:
        raw_message = getattr(event.message_obj, "raw_message", None)
        sender = getattr(raw_message, "sender", None)
        if not isinstance(sender, dict):
            return ""

        card = str(sender.get("card", "") or "").strip()
        nickname = str(sender.get("nickname", "") or "").strip()
        if card and nickname and card != nickname:
            return f"{card} ({nickname})"
        return card or nickname

    def _resolve_qq_media_local_path(self, candidate: str) -> str:
        value = str(candidate or "").strip()
        if not value:
            return ""
        if os.path.exists(value):
            return value
        if value.startswith("file:///"):
            local_path = value[8:]
            if os.path.exists(local_path):
                return local_path
        basename = Path(value.replace("\\", "/")).name.strip()
        if basename and os.path.exists(basename):
            return os.path.abspath(basename)
        if "/" in value or "\\" in value:
            value = basename
        else:
            value = basename or value
        if not value:
            return ""
        qq_config_dir = Path.home() / ".config" / "QQ"
        if not qq_config_dir.exists():
            return ""
        for matched in qq_config_dir.rglob(value):
            if matched.is_file():
                return str(matched)
        return ""

    async def _wait_for_qq_media_local_path(
        self, candidate: str, attempts: int = 10, delay: float = 0.2
    ) -> str:
        for _ in range(attempts):
            resolved = self._resolve_qq_media_local_path(candidate)
            if resolved:
                return resolved
            await asyncio.sleep(delay)
        return ""

    async def _convert_qq_voice_for_telegram(self, source_path: str) -> str:
        if not source_path:
            return source_path
        suffix = Path(source_path).suffix.lower()
        if suffix == ".ogg":
            return source_path
        output_dir = Path(get_astrbot_temp_path()) / "qq_tg_bridge_voice"
        output_dir.mkdir(parents=True, exist_ok=True)
        normalized_source = source_path
        try:
            with open(source_path, "rb") as source_file:
                header = source_file.read(16)
            if header.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")):
                wav_path = output_dir / f"{Path(source_path).stem}_{uuid.uuid4().hex}.wav"
                normalized_source = await tencent_silk_to_wav(source_path, str(wav_path))
        except Exception as exc:
            logger.warning(
                "[qq_tg_bridge] silk detection failed: source=%s error=%s",
                source_path,
                exc,
            )
        output_path = output_dir / f"{Path(source_path).stem}_{uuid.uuid4().hex}.ogg"
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            "-i",
            normalized_source,
            "-vn",
            "-c:a",
            "libopus",
            "-ar",
            "48000",
            "-ac",
            "1",
            "-b:a",
            "48k",
            str(output_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()
        if process.returncode != 0:
            logger.warning(
                "[qq_tg_bridge] ffmpeg voice transcode failed: source=%s normalized=%s stderr=%s",
                source_path,
                normalized_source,
                stderr.decode("utf-8", errors="ignore")[-500:],
            )
            return source_path
        return str(output_path)

    def _resolve_qq_record_source(self, event: AstrMessageEvent) -> str:
        if event.get_platform_name() != "aiocqhttp":
            return ""
        raw_message = getattr(event.message_obj, "raw_message", None)
        segments = getattr(raw_message, "message", None)
        if not isinstance(segments, list):
            return ""
        for segment in segments:
            if not isinstance(segment, dict):
                continue
            if str(segment.get("type", "") or "").strip().lower() != "record":
                continue
            data = segment.get("data", {})
            if not isinstance(data, dict):
                continue
            for key in ("path", "url", "file"):
                value = str(data.get(key, "") or "").strip()
                if not value:
                    continue
                if value.startswith(("http://", "https://", "file:///")):
                    return value
                resolved_value = self._resolve_qq_media_local_path(value)
                if resolved_value:
                    return resolved_value
        return ""

    async def _send_chain_to_target(
        self,
        event: AstrMessageEvent | None,
        target_platform_id: str,
        target_group_id: str,
        chain: list[BaseMessageComponent],
        reply_to_message_id: int | None = None,
        remember_mapping: bool = True,
    ) -> list[int]:
        target_platform = self.context.get_platform_inst(target_platform_id)
        if not target_platform:
            logger.warning("[qq_tg_bridge] target platform not found: %s", target_platform_id)
            return []

        outgoing_chain = list(chain)
        if reply_to_message_id is not None:
            outgoing_chain.insert(0, Reply(id=str(reply_to_message_id)))
        message_chain = MessageChain(chain=outgoing_chain)
        message_chain.squash_plain()
        digest = self._digest_components(message_chain.chain)
        self._remember_relay(target_platform_id, target_group_id, digest)

        try:
            target_platform_type = self._get_platform_type(target_platform)
            if target_platform_type == "aiocqhttp" and any(
                isinstance(component, (Video, Record)) for component in message_chain.chain
            ):
                sent_ids: list[int] = []
                reply_components = [
                    component for component in message_chain.chain if isinstance(component, Reply)
                ]
                text_components = [
                    component
                    for component in message_chain.chain
                    if not isinstance(component, (Video, Record, Reply))
                ]
                media_components = [
                    component
                    for component in message_chain.chain
                    if isinstance(component, (Video, Record))
                ]
                sent_text = False
                if self._has_meaningful_content(text_components):
                    text_chain = [*reply_components, *text_components]
                    text_result = await target_platform.send_by_session(
                        MessageSession(
                            platform_name=target_platform_id,
                            message_type=MessageType.GROUP_MESSAGE,
                            session_id=target_group_id,
                        ),
                        MessageChain(chain=text_chain),
                    )
                    sent_ids.extend(self._extract_sent_message_ids(text_result))
                    sent_text = True
                for index, media_component in enumerate(media_components):
                    media_chain = [media_component]
                    if index == 0 and reply_components and not sent_text:
                        media_chain = [*reply_components, media_component]
                    media_result = await target_platform.send_by_session(
                        MessageSession(
                            platform_name=target_platform_id,
                            message_type=MessageType.GROUP_MESSAGE,
                            session_id=target_group_id,
                        ),
                        MessageChain(chain=media_chain),
                    )
                    sent_ids.extend(self._extract_sent_message_ids(media_result))
                if event and sent_ids and remember_mapping:
                    self._remember_target_message_ids(
                        event,
                        target_platform_id,
                        target_group_id,
                        sent_ids,
                    )
                return sent_ids
            result = await target_platform.send_by_session(
                MessageSession(
                    platform_name=target_platform_id,
                    message_type=MessageType.GROUP_MESSAGE,
                    session_id=target_group_id,
                ),
                message_chain,
            )
            sent_ids = self._extract_sent_message_ids(result)
            if event and sent_ids and remember_mapping:
                self._remember_target_message_ids(
                    event,
                    target_platform_id,
                    target_group_id,
                    sent_ids,
                )
            return sent_ids
        except Exception:
            logger.exception(
                "[qq_tg_bridge] failed to relay -> %s:%s",
                target_platform_id,
                target_group_id,
            )
            return []

    def _extract_sent_message_ids(self, result) -> list[int]:
        candidates: list[Any] = []
        if isinstance(result, list):
            candidates.extend(result)
        elif isinstance(result, dict):
            candidates.append(result.get("message_id"))
        elif result is not None:
            candidates.append(result)

        sent_ids: list[int] = []
        for candidate in candidates:
            try:
                normalized = int(candidate)
            except (TypeError, ValueError):
                continue
            sent_ids.append(normalized)
        return list(dict.fromkeys(sent_ids))

    def _remember_source_message(self, event: AstrMessageEvent) -> None:
        message_id = str(getattr(event.message_obj, "message_id", "") or "")
        if not message_id:
            return
        summary = self._summarize_event_message(event)
        timestamp = time.time()
        key = self._message_cache_key(
            event.get_platform_id(),
            event.get_group_id(),
            message_id,
        )
        self._message_cache[key] = CachedBridgeMessage(
            sender_id=event.get_sender_id(),
            sender_name=self._get_sender_display_name(event),
            summary=summary,
            updated_at=timestamp,
            target_message_ids=existing.target_message_ids if (existing := self._message_cache.get(key)) else {},
        )
        if event.get_platform_name() in TELEGRAM_SOURCE_PLATFORMS:
            logger.info(
                "[qq_tg_bridge] cached telegram source: %s:%s:%s summary=%s",
                event.get_platform_id(),
                event.get_group_id(),
                message_id,
                self._summarize_text(summary, 80),
            )
            pending_key = f"{event.get_platform_id()}:{event.get_group_id()}"
            pending = self._pending_mtproto_messages.get(pending_key, [])
            matched_pending: list[dict[str, Any]] = []
            for item in pending:
                pending_sender_id = str(item.get("sender_id", "") or "")
                if pending_sender_id and str(event.get_sender_id() or "") != pending_sender_id:
                    continue
                if item.get("summary") != summary:
                    continue
                if abs(timestamp - float(item.get("updated_at", 0.0) or 0.0)) > 30:
                    continue
                self._remember_mtproto_alias(
                    event.get_platform_id(),
                    event.get_group_id(),
                    str(item.get("mtproto_message_id", "") or ""),
                    message_id,
                )
                logger.info(
                    "[qq_tg_bridge] mtproto alias backfilled: %s:%s:%s -> %s",
                    event.get_platform_id(),
                    event.get_group_id(),
                    str(item.get("mtproto_message_id", "") or ""),
                    message_id,
                )
                matched_pending.append(item)
            if matched_pending:
                self._pending_mtproto_messages[pending_key] = [
                    item for item in pending if item not in matched_pending
                ]
        while len(self._message_cache) > MAX_MESSAGE_CACHE_SIZE:
            self._message_cache.pop(next(iter(self._message_cache)))

    def _remember_target_message_ids(
        self,
        event: AstrMessageEvent,
        target_platform_id: str,
        target_group_id: str,
        target_message_ids: list[int],
    ) -> None:
        message_id = str(getattr(event.message_obj, "message_id", "") or "")
        if not message_id:
            return
        key = self._message_cache_key(
            event.get_platform_id(),
            event.get_group_id(),
            message_id,
        )
        cached = self._message_cache.get(key)
        if not cached:
            return
        target_map = dict(cached.target_message_ids or {})
        cache_key = f"{target_platform_id}:{target_group_id}"
        target_map[cache_key] = list(dict.fromkeys((target_map.get(cache_key) or []) + target_message_ids))
        cached.target_message_ids = target_map

    def _mtproto_alias_key(
        self,
        platform_id: str,
        group_id: str,
        mtproto_message_id: str,
    ) -> str:
        return f"{platform_id}:{group_id}:{mtproto_message_id}"

    def _remember_mtproto_alias(
        self,
        platform_id: str,
        group_id: str,
        mtproto_message_id: str,
        bot_message_id: str,
    ) -> None:
        if not mtproto_message_id or not bot_message_id:
            return
        self._mtproto_message_aliases[
            self._mtproto_alias_key(platform_id, group_id, mtproto_message_id)
        ] = bot_message_id
        while len(self._mtproto_message_aliases) > MAX_MESSAGE_CACHE_SIZE * 2:
            self._mtproto_message_aliases.pop(next(iter(self._mtproto_message_aliases)))

    def _get_mtproto_alias_message_id(
        self,
        platform_id: str,
        group_id: str,
        mtproto_message_id: str,
    ) -> str:
        if not mtproto_message_id:
            return ""
        return self._mtproto_message_aliases.get(
            self._mtproto_alias_key(platform_id, group_id, mtproto_message_id),
            "",
        )

    def _iter_cached_messages_for_group(
        self,
        platform_id: str,
        group_id: str,
    ) -> list[tuple[str, CachedBridgeMessage]]:
        prefix = f"{platform_id}:{group_id}:"
        result: list[tuple[str, CachedBridgeMessage]] = []
        for key, cached in self._message_cache.items():
            if not key.startswith(prefix):
                continue
            result.append((key.rsplit(":", 1)[-1], cached))
        return result

    def _message_cache_key(
        self,
        platform_id: str,
        group_id: str,
        message_id: str,
    ) -> str:
        return f"{platform_id}:{group_id}:{message_id}"

    def _get_cached_message(
        self,
        platform_id: str,
        group_id: str,
        message_id: str,
    ) -> CachedBridgeMessage | None:
        if not message_id:
            return None
        return self._message_cache.get(
            self._message_cache_key(platform_id, group_id, message_id)
        )

    def _get_cached_message_summary(self, event: AstrMessageEvent) -> str:
        message_id = str(getattr(event.message_obj, "message_id", "") or "")
        cached = self._get_cached_message(
            event.get_platform_id(),
            event.get_group_id(),
            message_id,
        )
        return cached.summary if cached else ""

    def _summarize_event_message(self, event: AstrMessageEvent) -> str:
        parts: list[str] = []
        for component in event.get_messages():
            if isinstance(component, Plain):
                text = self._normalize_plain_text(component.text).strip()
                if text:
                    parts.append(text)
            elif isinstance(component, Image):
                parts.append("[图片]")
            elif isinstance(component, Video):
                parts.append("[视频]")
            elif isinstance(component, Record):
                parts.append("[语音]")
            elif isinstance(component, File):
                parts.append(f"[文件:{getattr(component, 'name', None) or '文件'}]")
            elif isinstance(component, Reply):
                summary = self._summarize_text(
                    (component.message_str or "").strip()
                    or self._extract_plain_text(component.chain or [])
                    or "原消息"
                )
                parts.append(f"[回复 {summary}]")
            elif isinstance(component, Face):
                parts.append("[QQ表情]")
            elif isinstance(component, At):
                parts.append(f"@{component.name or component.qq}")
            elif isinstance(component, AtAll):
                parts.append("@全体成员")
            elif isinstance(component, Poke):
                parts.append("[戳一戳]")
            else:
                parts.append(f"[{component.__class__.__name__}]")
        if not parts:
            return "（空消息）"
        return self._summarize_text(" ".join(parts), 120)

    def _summarize_mtproto_message(self, message: Any) -> str:
        text = self._normalize_plain_text(str(getattr(message, "raw_text", "") or "")).strip()
        if text:
            return text
        if getattr(message, "sticker", None):
            return "[贴纸]"
        if getattr(message, "photo", None):
            return "[图片]"
        if getattr(message, "video", None):
            return "[视频]"
        if getattr(message, "gif", None):
            return "[GIF]"
        if getattr(message, "voice", None):
            return "[语音]"
        if getattr(message, "audio", None):
            return "[音频]"
        if getattr(message, "file", None) or getattr(message, "document", None):
            return "[文件]"
        return "（空消息）"

    def _render_telegram_reactions(self, reactions) -> str:
        rendered: list[str] = []
        for reaction in reactions:
            emoji = getattr(reaction, "emoji", None)
            if emoji:
                rendered.append(str(emoji))
                continue
            custom_emoji_id = getattr(reaction, "custom_emoji_id", None)
            if custom_emoji_id:
                rendered.append(f"[自定义表情:{custom_emoji_id}]")
                continue
            reaction_type = str(getattr(reaction, "type", "") or "").strip()
            if reaction_type:
                rendered.append(f"[{reaction_type}]")
        return " ".join(rendered)

    def _build_header_text(self, event: AstrMessageEvent) -> str:
        sender = self._get_sender_display_name(event)
        return sender

    def _bridge_help_text(self) -> str:
        return "\n".join(
            [
                "QQ TG Bridge 使用说明",
                "",
                "查询与帮助：",
                "/bridge help",
                "/bridgeid",
                "/bridge status",
                "/bridge list",
                "/bridge toggle status",
                "",
                "绑定管理：",
                "/bridge bind <target_platform_id> <target_group_id>",
                "/bridge unbind <target_platform_id> <target_group_id>",
                "/bridge clear",
                "/bridge on",
                "/bridge off",
                "/bridge toggle on|off|status",
                "/namerefresh",
                "",
                "撤回同步：",
                "/bridge recall on",
                "/bridge recall off",
                "/bridge recall status",
                "",
                "管理员动作：",
                "回复镜像消息后：/bridge mute 10m",
                "回复镜像消息后：/bridge unmute",
                "回复镜像消息后：/bridge kick",
                "或显式写法：/bridge mute qq|telegram <user_id> <10m>",
                "",
                "转发规则：",
                "- 以 # 开头的内容不转发",
                "- 纯语音会先发语音，再按当前格式补昵称/回复",
                "- 文件会尽量直接转发；QQ 侧文件依赖 NapCat packetBackend",
                "",
                "README：data/plugins/astrbot_plugin_qq_tg_bridge/README.md",
            ]
        )

    def _get_daily_header_key(
        self,
        event: AstrMessageEvent,
        target_platform_id: str,
        target_group_id: str,
    ) -> str:
        day_key = datetime.now().strftime("%Y-%m-%d")
        sender_id = event.get_sender_id() or "unknown"
        return (
            f"{day_key}:{event.get_platform_id()}:{event.get_group_id()}:{sender_id}:"
            f"{target_platform_id}:{target_group_id}"
        )

    def _get_daily_header_message_id(
        self,
        event: AstrMessageEvent,
        target_platform_id: str,
        target_group_id: str,
    ) -> int | None:
        cached = self._daily_header_cache.get(
            self._get_daily_header_key(event, target_platform_id, target_group_id)
        )
        return cached.message_id if cached else None

    def _get_target_reply_message_id(
        self,
        event: AstrMessageEvent,
        target_platform_id: str,
        target_group_id: str,
    ) -> int | None:
        mirrored = self._get_replied_mirror_target(event)
        if not mirrored:
            return None
        target_ids = (mirrored.cached.target_message_ids or {}).get(
            f"{target_platform_id}:{target_group_id}",
            [],
        )
        if not target_ids:
            return None
        try:
            return int(target_ids[-1])
        except (TypeError, ValueError):
            return None

    async def _delete_telegram_messages(
        self,
        target_platform_id: str,
        target_group_id: str,
        message_ids: list[int],
    ) -> None:
        target_platform = self.context.get_platform_inst(target_platform_id)
        if not target_platform:
            return
        client = target_platform.get_client()
        chat_id, _, thread_id = target_group_id.partition("#")
        for message_id in message_ids:
            try:
                await client.delete_message(chat_id=chat_id, message_id=message_id)
            except Exception:
                logger.exception(
                    "[qq_tg_bridge] failed to delete telegram message %s in %s",
                    message_id,
                    target_group_id,
                )

    async def _delete_qq_messages(
        self,
        target_platform_id: str,
        target_group_id: str,
        message_ids: list[int],
    ) -> None:
        target_platform = self.context.get_platform_inst(target_platform_id)
        if not target_platform:
            return
        client = target_platform.get_client()
        for message_id in list(dict.fromkeys(message_ids)):
            try:
                await client.call_action(action="delete_msg", message_id=int(message_id))
            except Exception:
                logger.exception(
                    "[qq_tg_bridge] failed to delete qq message %s in %s",
                    message_id,
                    target_group_id,
                )

    def _get_mtproto_source_group_ids(
        self,
        alias_platform_id: str,
        rules: list[BridgeRule],
    ) -> list[str]:
        source_group_ids: list[str] = []
        for rule in rules:
            if rule.telegram_platform_id != alias_platform_id:
                continue
            source_group_ids.append(rule.telegram_group_id.split("#", 1)[0].strip())
        return list(dict.fromkeys(group_id for group_id in source_group_ids if group_id))

    async def _on_mtproto_new_message(self, alias_platform_id: str, event) -> None:
        message = getattr(event, "message", None)
        source_group_id = str(getattr(event, "chat_id", "") or "")
        mtproto_message_id = str(getattr(message, "id", "") or "")
        sender_id = str(getattr(event, "sender_id", "") or "")
        if not source_group_id or not mtproto_message_id:
            return
        summary = self._summarize_mtproto_message(message)
        logger.info(
            "[qq_tg_bridge] mtproto new message: %s:%s:%s sender=%s summary=%s",
            alias_platform_id,
            source_group_id,
            mtproto_message_id,
            sender_id or "?",
            self._summarize_text(summary, 80),
        )
        now = time.time()
        for bot_message_id, cached in self._iter_cached_messages_for_group(
            alias_platform_id,
            source_group_id,
        ):
            if cached.sender_id and sender_id and str(cached.sender_id) != sender_id:
                continue
            if cached.summary != summary:
                continue
            if abs(now - cached.updated_at) > 30:
                continue
            self._remember_mtproto_alias(
                alias_platform_id,
                source_group_id,
                mtproto_message_id,
                bot_message_id,
            )
            logger.info(
                "[qq_tg_bridge] mtproto alias mapped: %s:%s:%s -> %s",
                alias_platform_id,
                source_group_id,
                mtproto_message_id,
                bot_message_id,
            )
            return
        pending_key = f"{alias_platform_id}:{source_group_id}"
        pending = self._pending_mtproto_messages.get(pending_key, [])
        pending.append(
            {
                "mtproto_message_id": mtproto_message_id,
                "sender_id": sender_id,
                "summary": summary,
                "updated_at": now,
            }
        )
        self._pending_mtproto_messages[pending_key] = pending[-100:]

    async def _on_mtproto_message_deleted(self, alias_platform_id: str, event) -> None:
        deleted_ids = [str(message_id) for message_id in getattr(event, "deleted_ids", [])]
        source_group_id = str(getattr(event, "chat_id", "") or "")
        await self._process_mtproto_deleted_ids(alias_platform_id, source_group_id, deleted_ids)

    async def _on_mtproto_raw_update(self, alias_platform_id: str, event) -> None:
        raw_update = getattr(event, "_raw", None) or getattr(event, "update", None) or event
        update_type = type(raw_update).__name__
        deleted_ids: list[str] = []
        source_group_id = ""
        if update_type == "UpdateDeleteChannelMessages":
            try:
                from telethon import utils
                from telethon.tl.types import PeerChannel
            except ImportError:
                return
            deleted_ids = [str(message_id) for message_id in getattr(raw_update, "messages", [])]
            channel_id = getattr(raw_update, "channel_id", None)
            if channel_id is not None:
                source_group_id = str(utils.get_peer_id(PeerChannel(int(channel_id))))
        elif update_type == "UpdateDeleteMessages":
            deleted_ids = [str(message_id) for message_id in getattr(raw_update, "messages", [])]
        else:
            return
        await self._process_mtproto_deleted_ids(alias_platform_id, source_group_id, deleted_ids)

    async def _process_mtproto_deleted_ids(
        self,
        alias_platform_id: str,
        source_group_id: str,
        deleted_ids: list[str],
    ) -> None:
        if not deleted_ids:
            return

        rules = self._load_bridge_rules()
        if not rules:
            return
        candidate_group_ids = self._get_mtproto_source_group_ids(alias_platform_id, rules)
        if not candidate_group_ids:
            return
        normalized_source_group_id = source_group_id.split("#", 1)[0].strip()
        if normalized_source_group_id:
            if normalized_source_group_id not in candidate_group_ids:
                return
            candidate_group_ids = [normalized_source_group_id]

        for source_message_id in deleted_ids:
            matches: list[tuple[str, CachedBridgeMessage]] = []
            for candidate_group_id in candidate_group_ids:
                alias_message_id = self._get_mtproto_alias_message_id(
                    alias_platform_id,
                    candidate_group_id,
                    source_message_id,
                )
                if alias_message_id:
                    source_message_id = alias_message_id
                cached = self._get_cached_message(
                    alias_platform_id,
                    candidate_group_id,
                    source_message_id,
                )
                if cached:
                    matches.append((candidate_group_id, cached))
            if not matches:
                logger.info(
                    "[qq_tg_bridge] mtproto delete miss cache: %s:%s:%s",
                    alias_platform_id,
                    normalized_source_group_id or "*",
                    source_message_id,
                )
                continue

            for matched_group_id, cached in matches:
                targets = self._resolve_targets_by_source(
                    "telegram",
                    alias_platform_id,
                    matched_group_id,
                    rules,
                )
                if not targets:
                    continue

                deleted_any = False
                for target_platform_id, target_group_id in targets:
                    target_platform = self.context.get_platform_inst(target_platform_id)
                    if not target_platform:
                        continue
                    if self._get_platform_type(target_platform) != "aiocqhttp":
                        continue
                    target_ids = (cached.target_message_ids or {}).get(
                        f"{target_platform_id}:{target_group_id}",
                        [],
                    )
                    if not target_ids:
                        continue
                    await self._delete_qq_messages(
                        target_platform_id,
                        target_group_id,
                        target_ids,
                    )
                    deleted_any = True

                if deleted_any:
                    continue

                notice = (
                    f"[撤回通知] {cached.sender_name} 撤回了一条 Telegram 消息\n"
                    f"[原消息] {self._summarize_text(cached.summary, 120)}"
                )
                for target_platform_id, target_group_id in targets:
                    await self._send_chain_to_target(
                        None,
                        target_platform_id,
                        target_group_id,
                        [Plain(notice)],
                        remember_mapping=False,
                    )

    def _get_raw_value(self, raw_message, key: str, default=None):
        if isinstance(raw_message, dict):
            return raw_message.get(key, default)
        getter = getattr(raw_message, "get", None)
        if callable(getter):
            try:
                return getter(key, default)
            except TypeError:
                return getter(key)
        return getattr(raw_message, key, default)

    def _is_notice_event(self, event: AstrMessageEvent) -> bool:
        raw_message = getattr(event.message_obj, "raw_message", None)
        return str(self._get_raw_value(raw_message, "post_type", "") or "") == "notice"

    def _digest_components(self, components: list[BaseMessageComponent]) -> str:
        normalized_parts: list[str] = []
        for component in components:
            if isinstance(component, Plain):
                normalized_parts.append(f"text:{component.text}")
            elif isinstance(component, Image):
                normalized_parts.append("image")
            elif isinstance(component, AtAll):
                normalized_parts.append("atall")
            elif isinstance(component, At):
                normalized_parts.append(f"at:{component.name or component.qq}")
            elif isinstance(component, Reply):
                normalized_parts.append(
                    f"reply:{component.sender_nickname or component.sender_id}:{component.message_str or ''}"
                )
            elif isinstance(component, Record):
                signature = (
                    str(getattr(component, "path", "") or "").strip()
                    or str(getattr(component, "url", "") or "").strip()
                    or str(getattr(component, "file", "") or "").strip()
                    or str(getattr(component, "text", "") or "").strip()
                )
                normalized_parts.append(f"record:{signature}")
            elif isinstance(component, Video):
                signature = (
                    str(getattr(component, "path", "") or "").strip()
                    or str(getattr(component, "url", "") or "").strip()
                    or str(getattr(component, "file", "") or "").strip()
                )
                normalized_parts.append(f"video:{signature}")
            else:
                normalized_parts.append(component.__class__.__name__)
        payload = "\n".join(normalized_parts)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _recent_key(self, platform_id: str, session_id: str, digest: str) -> str:
        return f"{platform_id}:{session_id}:{digest}"

    def _remember_relay(self, platform_id: str, session_id: str, digest: str) -> None:
        self._recent_relays[self._recent_key(platform_id, session_id, digest)] = (
            time.time() + self._loop_guard_ttl()
        )

    def _prune_recent_relays(self) -> None:
        now = time.time()
        expired_keys = [
            key for key, expires_at in self._recent_relays.items() if expires_at <= now
        ]
        for key in expired_keys:
            self._recent_relays.pop(key, None)

    def _get_platform_type(self, platform) -> str:
        try:
            return platform.meta().name
        except Exception:
            return ""

    def _normalize_plain_text(self, text: str) -> str:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        sticker_match = STICKER_TEXT_RE.fullmatch(normalized.strip())
        if sticker_match:
            label = (sticker_match.group("label") or "").strip()
            return f"[贴纸 {label}]".rstrip() if label else "[贴纸]"
        return normalized

    def _compact_chain(
        self, components: list[BaseMessageComponent]
    ) -> list[BaseMessageComponent]:
        compacted: list[BaseMessageComponent] = []
        plain_buffer: list[str] = []

        def flush_plain() -> None:
            if not plain_buffer:
                return
            merged = "".join(plain_buffer)
            merged = re.sub(r"[ \t]+\n", "\n", merged)
            merged = re.sub(r"\n{3,}", "\n\n", merged)
            if merged:
                compacted.append(Plain(merged))
            plain_buffer.clear()

        for component in components:
            if isinstance(component, Plain):
                plain_buffer.append(component.text)
                continue
            flush_plain()
            compacted.append(component)

        flush_plain()
        return compacted

    def _has_meaningful_content(self, components: list[BaseMessageComponent]) -> bool:
        return any(
            not isinstance(component, Plain) or bool(component.text.strip())
            for component in components
        )

    def _event_has_reply(self, event: AstrMessageEvent) -> bool:
        return any(isinstance(component, Reply) for component in event.get_messages())

    def _is_voice_only_chain(self, components: list[BaseMessageComponent]) -> bool:
        media_seen = False
        for component in components:
            if isinstance(component, Plain):
                if component.text.strip():
                    return False
                continue
            if isinstance(component, Record):
                media_seen = True
                continue
            return False
        return media_seen

    def _extract_plain_text(self, components: list[BaseMessageComponent]) -> str:
        parts: list[str] = []
        for component in components:
            if isinstance(component, Plain) and component.text.strip():
                parts.append(component.text.strip())
        return " ".join(parts)

    def _summarize_text(self, text: str, max_length: int = 80) -> str:
        if len(text) <= max_length:
            return text
        return f"{text[: max_length - 1].rstrip()}…"

    def _render_face(self, face_id: int | None, target_platform_type: str) -> str:
        if target_platform_type in TELEGRAM_SOURCE_PLATFORMS:
            return "[QQ表情]"
        if face_id is None:
            return "[QQ表情]"
        return f"[QQ表情:{face_id}]"

    def _is_gif_source(self, source: str) -> bool:
        return source.split("?", 1)[0].endswith(".gif")

    def _build_file_segment(
        self,
        component: Image,
        source: str,
        force_gif_extension: bool = False,
    ) -> File:
        name = self._infer_file_name(
            component,
            source,
            force_gif_extension=force_gif_extension,
        )
        if source.startswith("http://") or source.startswith("https://"):
            return File(name=name, url=source)
        return File(name=name, file=source)

    def _infer_file_name(
        self,
        component: Image,
        source: str,
        force_gif_extension: bool = False,
    ) -> str:
        candidate = (
            getattr(component, "file", "")
            or getattr(component, "file_unique", "")
            or getattr(component, "emoji_id", "")
            or "qq-sticker.gif"
        )
        candidate = str(candidate).split("/")[-1].split("?", 1)[0].strip() or "qq-sticker.gif"
        if force_gif_extension:
            stem = candidate.rsplit(".", 1)[0] if "." in candidate else candidate
            return f"{stem or 'qq-sticker'}.gif"
        if "." not in candidate:
            extension = ".gif" if self._is_gif_source(source.lower()) else ".bin"
            candidate = f"{candidate}{extension}"
        return candidate

    def _get_qq_sticker_hint(self, event: AstrMessageEvent) -> QQStickerHint:
        if event.get_platform_name() != "aiocqhttp":
            return QQStickerHint()

        raw_message = getattr(event.message_obj, "raw_message", None)
        raw_segments = getattr(raw_message, "message", None)
        if raw_segments is None:
            return QQStickerHint()
        if not isinstance(raw_segments, list):
            try:
                raw_segments = list(raw_segments)
            except TypeError:
                logger.info(
                    "[qq_tg_bridge] raw qq message object is not list-like: %s",
                    type(raw_segments).__name__,
                )
                return QQStickerHint()

        for segment in raw_segments:
            if isinstance(segment, dict):
                seg_type = str(segment.get("type", "")).lower()
                data = segment.get("data") or {}
            else:
                seg_type = str(getattr(segment, "type", "")).lower()
                data = getattr(segment, "data", {}) or {}
            if not isinstance(data, dict):
                data = {}

            if seg_type == "mface":
                return QQStickerHint(is_sticker=True, prefer_gif_file=True)

            if seg_type != "image":
                continue

            url = str(data.get("url", "") or "").lower()
            summary = str(data.get("summary", "") or "").strip().strip("[]")
            has_sticker_metadata = any(
                data.get(key) for key in ("emoji_id", "emoji_package_id", "key")
            )
            is_animated_sticker = "动画表情" in summary
            if self._is_gif_source(url) or has_sticker_metadata:
                return QQStickerHint(is_sticker=True, prefer_gif_file=self._is_gif_source(url))
            if is_animated_sticker:
                return QQStickerHint(is_sticker=True, prefer_gif_file=True)
            if summary and summary not in {"", "图片"}:
                return QQStickerHint(is_sticker=True, prefer_gif_file=False)
        return QQStickerHint()
