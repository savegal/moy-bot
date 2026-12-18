"""Export the project's saved media to a private admin chat."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from itertools import groupby
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import InputMediaPhoto, InputMediaVideo, Message, ReplyParameters

from .db import DEFAULT_PROJECT_NAME, DEFAULT_SETTINGS, Database
from .ui import esc, plain_html, send_text, tariff_description, text_chunks

log = logging.getLogger(__name__)

SCREEN_TITLES = {
    'welcome': 'Первый запуск', 'welcome_back': 'Повторный запуск и меню',
    'join_welcome': 'Приветка', 'catalog': 'Каталог', 'profile': 'Профиль',
    'payment': 'Оплата', 'help': 'Помощь', 'info': 'О клубе', 'stats': 'Статистика',
}

_SAVED_MEDIA_SQL = """
    SELECT saved.*, (SELECT value FROM settings WHERE key='project_name') AS project_name
    FROM (
        SELECT 0 AS position, 0 AS id, 'screen' AS source, key AS title,
               value AS description, '' AS preview_description, media_id, media_type
        FROM settings
        UNION ALL
        SELECT 1, id, 'cover', title, description, preview_description, media_id, media_type
        FROM tariffs
        UNION ALL
        SELECT 1, id, 'preview', title, description, preview_description, preview_media_id, preview_media_type
        FROM tariffs
        UNION ALL
        SELECT 2, id, 'review', '', caption, '', media_id, media_type
        FROM reviews
    ) AS saved
    WHERE trim(media_id) <> '' AND media_type IN ('photo', 'video', 'animation', '')
    ORDER BY position, id, source, title
"""


@dataclass(frozen=True)
class _ExportMedia:
    media_id: str
    kind: str
    label: str
    caption: str
    full_caption: str = ''


async def _load_media(db: Database) -> list[_ExportMedia]:
    rows = await db.read(_SAVED_MEDIA_SQL, many=True)
    if not rows:
        return []
    project_name = rows[0]['project_name'] or DEFAULT_PROJECT_NAME
    items = []
    for number, row in enumerate(rows, 1):
        source, title = row['source'], row['title']
        if source == 'screen':
            label = ('Баннер промо-пуша' if title == 'promo_push_text'
                     else f'Баннер · {SCREEN_TITLES.get(title, title)}')
            body = row['description'] or DEFAULT_SETTINGS.get(title, '')
        elif source == 'review':
            label = f'Отзыв #{row["id"]}'
            body = row['description']
        else:
            details = source == 'preview'
            label = f'{"Что внутри?" if details else "Карточка товара"} · {title}'
            body = esc(tariff_description(row, details=details, project_name=project_name))

        label = f'{number}. {label}'
        heading = f'<b>{esc(label)}</b>'
        caption = f'{heading}\n\n{body}' if body else heading
        if source in ('screen', 'review'):
            caption = caption.replace('{project_name}', esc(project_name))
        full_caption = ''
        if len(text_chunks(plain_html(caption), limit=1024)) > 1:
            full_caption = caption
            caption = f'<b>{esc(text_chunks(label, limit=950)[0])}</b>\nПолная подпись в ответе на файл.'
        items.append(_ExportMedia(row['media_id'].strip(), row['media_type'] or 'photo', label,
                                  caption, full_caption))
    return items


async def _send(sender, *args, **kwargs):
    try:
        return await sender(*args, **kwargs)
    except TelegramRetryAfter as exc:
        await asyncio.sleep(exc.retry_after)
        return await sender(*args, **kwargs)


async def _send_single(bot: Bot, chat_id: int, item: _ExportMedia) -> Message:
    sender = {'photo': bot.send_photo, 'video': bot.send_video, 'animation': bot.send_animation}[item.kind]
    try:
        return await _send(sender, chat_id, item.media_id, caption=item.caption,
                           parse_mode='HTML', protect_content=False)
    except TelegramBadRequest:
        return await _send(sender, chat_id, item.media_id, caption=plain_html(item.caption),
                           parse_mode=None, protect_content=False)


async def _send_batch(bot: Bot, chat_id: int, batch: list[_ExportMedia]) -> list[Message | None]:
    if len(batch) > 1:
        media_types = {'photo': InputMediaPhoto, 'video': InputMediaVideo}
        album = [media_types[item.kind](media=item.media_id, caption=item.caption, parse_mode='HTML')
                 for item in batch]
        try:
            return await _send(bot.send_media_group, chat_id, media=album, protect_content=False)
        except TelegramBadRequest:
            # A single expired file ID or rejected caption can invalidate the entire album.
            pass
        except (TelegramAPIError, TimeoutError) as exc:
            log.warning('Media export album delivery failed: %s', type(exc).__name__)
            return [None] * len(batch)

    messages = []
    for item in batch:
        try:
            messages.append(await _send_single(bot, chat_id, item))
        except (TelegramAPIError, TimeoutError) as exc:
            log.warning('Media export item delivery failed: %s', type(exc).__name__)
            messages.append(None)
    return messages


async def export_project_media(bot: Bot, chat_id: int, db: Database) -> None:
    items = await _load_media(db)
    if not items:
        await _send(bot.send_message, chat_id, 'В боте пока нет загруженных медиа.')
        return

    async def send_message(text, **kwargs):
        return await _send(bot.send_message, chat_id, text, **kwargs)

    failed, missing_captions = [], []
    for is_animation, group in groupby(items, key=lambda item: item.kind == 'animation'):
        pending = list(group)
        batch_size = 1 if is_animation else 10
        for offset in range(0, len(pending), batch_size):
            batch = pending[offset:offset + batch_size]
            messages = await _send_batch(bot, chat_id, batch)
            for item, message in zip(batch, messages, strict=True):
                if message is None:
                    failed.append(item.label)
                elif item.full_caption:
                    try:
                        await send_text(send_message, item.full_caption, protect_content=False,
                                        reply_parameters=ReplyParameters(message_id=message.message_id))
                    except (TelegramAPIError, TimeoutError):
                        missing_captions.append(item.label)

    summary = f'Выгрузка завершена. Отправлено <b>{len(items) - len(failed)} из {len(items)}</b>.'
    if failed:
        summary += '\n\nНе удалось отправить:\n' + '\n'.join(map(esc, failed))
    if missing_captions:
        summary += '\n\nНе удалось отправить полную подпись:\n' + '\n'.join(map(esc, missing_captions))
    await send_text(send_message, summary)
