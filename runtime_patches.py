from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, cast

import telegramify_markdown
from telegram.constants import ChatAction
from telegram.error import BadRequest

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import At, File, Image, Plain, Record, Reply, Video
from astrbot.api.platform import MessageType
from astrbot.core.platform.astr_message_event import MessageSesion
from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from astrbot.core.utils.io import download_file
from astrbot.core.utils.media_utils import convert_audio_to_wav

_PATCHED = False


def apply_runtime_patches() -> None:
    global _PATCHED
    if _PATCHED:
        return

    _patch_aiocqhttp_message_event()
    _patch_aiocqhttp_adapter()
    _patch_telegram_event()
    _patch_telegram_adapter()
    _PATCHED = True
    logger.info("[qq_tg_bridge] Runtime patches applied.")


def _patch_aiocqhttp_message_event() -> None:
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )

    async def _from_segment_to_dict(segment: Comp.BaseMessageComponent) -> dict:
        if isinstance(segment, Image):
            bs64 = await segment.convert_to_base64()
            return {
                "type": segment.type.lower(),
                "data": {
                    "file": f"base64://{bs64}",
                },
            }
        if isinstance(segment, Record | File):
            data = await segment.to_dict()
            file_val = data.get("data", {}).get("file", "")
            if file_val:
                try:
                    path_obj = Path(file_val)
                    if path_obj.is_absolute() and "://" not in file_val:
                        data["data"]["file"] = path_obj.as_uri()
                except Exception:
                    pass
            return data
        if isinstance(segment, Video):
            return await segment.to_dict()
        return segment.toDict()

    AiocqhttpMessageEvent._from_segment_to_dict = staticmethod(_from_segment_to_dict)


def _patch_aiocqhttp_adapter() -> None:
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import (
        AiocqhttpAdapter,
    )

    async def send_by_session(
        self,
        session: MessageSesion,
        message_chain: MessageChain,
    ) -> list[int]:
        is_group = session.message_type == MessageType.GROUP_MESSAGE
        session_id = (
            session.session_id.split("_")[-1] if is_group else session.session_id
        )
        sent_ids = await AiocqhttpMessageEvent.send_message(
            bot=self.bot,
            message_chain=message_chain,
            event=None,
            is_group=is_group,
            session_id=session_id,
        )
        await super(AiocqhttpAdapter, self).send_by_session(session, message_chain)
        return sent_ids

    AiocqhttpAdapter.send_by_session = send_by_session


def _patch_telegram_event() -> None:
    from astrbot.core.platform.sources.telegram.tg_event import TelegramPlatformEvent

    async def _send_media_with_action(
        cls,
        client,
        upload_action: ChatAction | str,
        send_coro,
        *,
        user_name: str,
        message_thread_id: str | None = None,
        **payload: Any,
    ):
        effective_thread_id = message_thread_id or cast(
            str | None, payload.get("message_thread_id")
        )
        await cls._send_chat_action(
            client,
            user_name,
            upload_action,
            effective_thread_id,
        )
        send_payload = dict(payload)
        if effective_thread_id and "message_thread_id" not in send_payload:
            send_payload["message_thread_id"] = effective_thread_id
        result = await send_coro(**send_payload)
        await cls._send_chat_action(
            client,
            user_name,
            ChatAction.TYPING,
            effective_thread_id,
        )
        return result

    async def _send_voice_with_fallback(
        cls,
        client,
        path: str,
        payload: dict[str, Any],
        *,
        caption: str | None = None,
        user_name: str = "",
        message_thread_id: str | None = None,
        use_media_action: bool = False,
    ):
        try:
            if use_media_action:
                media_payload = dict(payload)
                if message_thread_id and "message_thread_id" not in media_payload:
                    media_payload["message_thread_id"] = message_thread_id
                return await cls._send_media_with_action(
                    client,
                    ChatAction.UPLOAD_VOICE,
                    client.send_voice,
                    user_name=user_name,
                    voice=path,
                    **cast(Any, media_payload),
                )
            return await client.send_voice(voice=path, **cast(Any, payload))
        except BadRequest as exc:
            if "Voice_messages_forbidden" not in exc.message:
                raise
            logger.warning(
                "Telegram user forbids voice messages, fallback to document send."
            )
            if use_media_action:
                media_payload = dict(payload)
                if message_thread_id and "message_thread_id" not in media_payload:
                    media_payload["message_thread_id"] = message_thread_id
                return await cls._send_media_with_action(
                    client,
                    ChatAction.UPLOAD_DOCUMENT,
                    client.send_document,
                    user_name=user_name,
                    document=path,
                    caption=caption,
                    **cast(Any, media_payload),
                )
            return await client.send_document(
                document=path,
                caption=caption,
                **cast(Any, payload),
            )

    async def send_with_client(
        cls,
        client,
        message: MessageChain,
        user_name: str,
    ) -> list[int]:
        sent_message_ids: list[int] = []
        has_reply = False
        reply_message_id = None
        at_user_id = None
        for segment in message.chain:
            if isinstance(segment, Reply):
                has_reply = True
                reply_message_id = segment.id
            if isinstance(segment, At):
                at_user_id = segment.name

        at_flag = False
        message_thread_id = None
        if "#" in user_name:
            user_name, message_thread_id = user_name.split("#", 1)

        action = cls._get_chat_action_for_chain(message.chain)
        await cls._send_chat_action(client, user_name, action, message_thread_id)

        for segment in message.chain:
            payload: dict[str, Any] = {"chat_id": user_name}
            if has_reply:
                payload["reply_to_message_id"] = str(reply_message_id)
            if message_thread_id:
                payload["message_thread_id"] = message_thread_id

            if isinstance(segment, Plain):
                text = segment.text
                if at_user_id and not at_flag:
                    text = f"@{at_user_id} {text}"
                    at_flag = True
                for chunk in cls._split_message(text):
                    try:
                        md_text = telegramify_markdown.markdownify(chunk)
                        msg = await client.send_message(
                            text=md_text,
                            parse_mode="MarkdownV2",
                            **cast(Any, payload),
                        )
                    except Exception as exc:
                        logger.warning(
                            f"MarkdownV2 send failed: {exc}. Falling back to plain text."
                        )
                        msg = await client.send_message(
                            text=chunk,
                            **cast(Any, payload),
                        )
                    sent_message_ids.append(msg.message_id)
            elif isinstance(segment, Image):
                image_path = await segment.convert_to_file_path()
                msg = await client.send_photo(photo=image_path, **cast(Any, payload))
                sent_message_ids.append(msg.message_id)
            elif isinstance(segment, File):
                path = await segment.get_file()
                name = segment.name or os.path.basename(path)
                msg = await client.send_document(
                    document=path,
                    filename=name,
                    **cast(Any, payload),
                )
                sent_message_ids.append(msg.message_id)
            elif isinstance(segment, Record):
                path = await segment.convert_to_file_path()
                msg = await cls._send_voice_with_fallback(
                    client,
                    path,
                    payload,
                    caption=getattr(segment, "text", None) or None,
                    use_media_action=False,
                )
                if msg is not None:
                    sent_message_ids.append(msg.message_id)
            elif isinstance(segment, Video):
                path = await segment.convert_to_file_path()
                msg = await client.send_video(
                    video=path,
                    caption=getattr(segment, "text", None) or None,
                    **cast(Any, payload),
                )
                sent_message_ids.append(msg.message_id)

        return sent_message_ids

    TelegramPlatformEvent._send_media_with_action = classmethod(_send_media_with_action)
    TelegramPlatformEvent._send_voice_with_fallback = classmethod(
        _send_voice_with_fallback
    )
    TelegramPlatformEvent.send_with_client = classmethod(send_with_client)


def _patch_telegram_adapter() -> None:
    from astrbot.core.platform.sources.telegram.tg_adapter import TelegramPlatformAdapter
    from astrbot.core.platform.sources.telegram.tg_event import TelegramPlatformEvent

    original_convert_message = TelegramPlatformAdapter.convert_message

    async def send_by_session(
        self,
        session: MessageSesion,
        message_chain: MessageChain,
    ) -> list[int]:
        sent_ids = await TelegramPlatformEvent.send_with_client(
            self.client,
            message_chain,
            session.session_id,
        )
        await super(TelegramPlatformAdapter, self).send_by_session(
            session,
            message_chain,
        )
        return sent_ids

    async def convert_message(self, update, context, get_reply=True):
        message = await original_convert_message(self, update, context, get_reply)
        telegram_message = update.message or update.edited_message
        if not message or not telegram_message:
            return message

        if telegram_message.voice:
            for segment in message.message:
                if isinstance(segment, Comp.Record):
                    path = getattr(segment, "path", None) or segment.file or segment.url
                    if path:
                        message.message = [Comp.Record(file=path, url=path, path=path)]
                    break

        elif telegram_message.sticker:
            sticker = telegram_message.sticker
            sticker_text = f"Sticker: {sticker.emoji}" if sticker.emoji else ""
            appended_sticker_text = False
            rebuilt: list[Any] = []
            try:
                if getattr(sticker, "is_animated", False) or getattr(
                    sticker,
                    "is_video",
                    False,
                ):
                    thumbnail = getattr(sticker, "thumbnail", None)
                    if thumbnail:
                        thumb_file = await thumbnail.get_file()
                        thumb_name = os.path.basename(cast(str, thumb_file.file_path))
                        thumb_path = os.path.join(
                            get_astrbot_temp_path(),
                            thumb_name,
                        )
                        await download_file(
                            cast(str, thumb_file.file_path),
                            path=thumb_path,
                        )
                        rebuilt.append(
                            Comp.Image(
                                file=thumb_path,
                                url=cast(str, thumb_file.file_path),
                            )
                        )
                    elif sticker_text:
                        rebuilt.append(Comp.Plain(sticker_text))
                        appended_sticker_text = True
                else:
                    file = await sticker.get_file()
                    file_name = os.path.basename(cast(str, file.file_path))
                    temp_path = os.path.join(get_astrbot_temp_path(), file_name)
                    await download_file(cast(str, file.file_path), path=temp_path)
                    rebuilt.append(
                        Comp.Image(file=temp_path, url=cast(str, file.file_path))
                    )
                if sticker_text and not appended_sticker_text:
                    rebuilt.append(Comp.Plain(sticker_text))
                if rebuilt:
                    message.message = rebuilt
                    message.message_str = sticker_text
            except Exception as exc:
                logger.warning(f"[qq_tg_bridge] Telegram sticker patch failed: {exc}")

        elif telegram_message.document and not any(
            isinstance(segment, Comp.File) for segment in message.message
        ):
            try:
                file = await telegram_message.document.get_file()
                file_name = telegram_message.document.file_name or uuid.uuid4().hex
                file_path = file.file_path
                if file_path:
                    message.message.append(
                        Comp.File(file=file_path, name=file_name, url=file_path)
                    )
            except Exception as exc:
                logger.warning(f"[qq_tg_bridge] Telegram document patch failed: {exc}")

        elif telegram_message.photo and telegram_message.caption:
            message.message_str = telegram_message.caption

        return message

    TelegramPlatformAdapter.send_by_session = send_by_session
    TelegramPlatformAdapter.convert_message = convert_message
