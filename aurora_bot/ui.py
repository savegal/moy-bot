"""Telegram UI primitives: emojis, markup, reply and inline keyboards."""
from __future__ import annotations

from datetime import datetime, timezone
import html
from html.parser import HTMLParser
import json
import re
from typing import Literal
from urllib.parse import urlparse

from aiogram import Bot
from aiogram.client.default import Default
from aiogram.exceptions import TelegramBadRequest, TelegramNotFound
from aiogram.methods import EditMessageText, SendAnimation, SendMessage, SendPhoto, SendRichMessage, SendVideo
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    InputFile, InputMediaAnimation, InputMediaPhoto, InputMediaVideo, InputRichMessage, InputRichMessageMedia,
    ReplyKeyboardMarkup, KeyboardButton, Message,
)

from .db import DEFAULT_PROJECT_NAME, Database, DEFAULT_SETTINGS
from .service import channels_of
from .storefront import INLINE_LAYOUT, storefront_layout_for

MENU_CATALOG = '📂 Каталог фуллов'
MENU_HOME = '🏠 Главное меню'
MENU_ACCESS = '🔓 Мои доступы'
MENU_REVIEWS = '⭐ Отзывы и обновления'
MENU_HELP = '💬 Помощь / Промо'

MENU_LEGACY_CATALOG = '🔞 Каталог фуллов'
MENU_PROFILE = '👤 Профиль / Промокод'
MENU_HELP_SIMPLE = '💬 Помощь'
MENU_INFO = '💎 Гарантии клуба'
MENU_STATS_PREFIX = '🔥 Live-покупки'

_MENU_EXACT_ITEMS = frozenset({
    MENU_HOME, MENU_CATALOG, MENU_ACCESS, MENU_REVIEWS, MENU_HELP,
    MENU_LEGACY_CATALOG, MENU_PROFILE, MENU_HELP_SIMPLE, MENU_INFO,
    '📂 Каталог фуллов', '🔓 Мои доступы', '⭐ Отзывы и обновления', '💬 Помощь / Промо',
    '🔞 Каталог фуллов', '👤 Профиль / Промокод', '💬 Помощь / Отзывы', '💎 Гарантии клуба',
    '🔐 Доступ к контенту', '👤 Мой аккаунт', '❓ Помощь/Отзывы', 'ℹ️ Информация',
    '◈ Каталог', 'Каталог', '◇ Мой аккаунт', 'Мой аккаунт',
    '☏ Помощь', 'Помощь', '≡ Информация', 'Информация',
})
_MENU_PREFIXES = (MENU_STATS_PREFIX, '💜 Статистика', '▥ Статистика', 'Статистика', '/')


def is_menu_navigation_text(text: str | None) -> bool:
    """Return True if private chat text corresponds to persistent menu navigation or a command."""
    if not text:
        return False
    return text in _MENU_EXACT_ITEMS or text.startswith(_MENU_PREFIXES)

ButtonStyle = Literal['primary', 'success', 'danger']


def esc(value) -> str:
    return html.escape(str(value or ''), quote=True)


async def rendered_section(db: Database, key: str, **values: str) -> dict:
    """Substitute section variables once, escaping their values for Telegram HTML."""
    row = await db.setting(key) or {}
    project = await db.project_name()
    variables = {'project_name': project, 'name': '', 'channel': '', 'bot_username': '', **values}
    template = row.get('value') or DEFAULT_SETTINGS.get(key, '')
    content = re.sub(r'\{(project_name|name|channel|bot_username)\}',
                     lambda match: esc(variables[match[1]]), template)
    return {**row, 'value': content}


def display_date(value: str | None) -> str:
    date = (value or '')[:10]
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
        return '—'
    year, month, day = date.split('-')
    return f'{day}.{month}.{year}'


def duration(days: int) -> str:
    return f'{days} дн.' if days else 'НАВСЕГДА'


MEDIA_TYPES = ('photo', 'video', 'animation')


def has_product_photo(tariff: dict) -> bool:
    return tariff.get('media_type') in MEDIA_TYPES and bool((tariff.get('media_id') or '').strip())


def tariff_view_media(tariff: dict, *, details: bool = False) -> tuple[str, str]:
    """Return (media_id, media_type) for tariff card or its 'what is inside' preview."""
    if details:
        preview_id = (tariff.get('preview_media_id') or '').strip()
        preview_type = tariff.get('preview_media_type') or ''
        if preview_id and preview_type in MEDIA_TYPES:
            return preview_id, preview_type
    return (tariff.get('media_id') or '').strip(), tariff.get('media_type') or ''


def fmt_rub(amount: int | float) -> str:
    """Format RUB amount with space thousands separators for scannable buttons."""
    return f'{int(amount):,}'.replace(',', ' ')


def fmt_money(amount: int | float) -> str:
    """Format RUB amount keeping decimals only when non-integer."""
    rounded = round(float(amount or 0), 2)
    if abs(rounded - round(rounded)) < 1e-6:
        return fmt_rub(round(rounded))
    whole, _, frac = f'{rounded:,.2f}'.partition('.')
    return f"{whole.replace(',', ' ')}.{frac.rstrip('0')}"


def _utf16_len(text: str) -> int:
    return len(text.encode('utf-16-le')) // 2


def tariff_channel_count(tariff: dict) -> int:
    """Return channel count declared in a tariff or order payload."""
    raw_ids = tariff.get('channel_ids')
    if isinstance(raw_ids, list) and raw_ids:
        return len(raw_ids)
    if isinstance(raw_ids, str) and raw_ids.strip():
        stripped = raw_ids.strip()
        if stripped.startswith('['):
            try:
                items = json.loads(stripped)
                if items:
                    return len(items)
            except (TypeError, ValueError):
                pass
        else:
            try:
                ids = channels_of(stripped)
                if ids:
                    return len(ids)
            except ValueError:
                parts = [p for p in stripped.replace('\n', ',').split(',') if p.strip()]
                if parts:
                    return len(parts)
    for key in ('channels', 'delivery_urls'):
        raw = tariff.get(key)
        if not raw:
            continue
        try:
            items = json.loads(raw) if isinstance(raw, str) else raw
            if items:
                return len(items)
        except (TypeError, ValueError):
            pass
    return 0


def plural_channels(count: int) -> str:
    n = abs(int(count))
    if 11 <= n % 100 <= 19:
        word = 'каналов'
    elif n % 10 == 1:
        word = 'канал'
    elif 2 <= n % 10 <= 4:
        word = 'канала'
    else:
        word = 'каналов'
    return f'{n} {word}'


def duration_phrase(days: int | None) -> str:
    d = int(days or 0)
    if d <= 0:
        return 'навсегда'
    if d == 1:
        return 'на 24 часа'
    return f'на {d} дн.'


def remaining_time_label(expires_at: str | None, *, current: datetime | None = None) -> str:
    """Return compact human-readable remaining time until an ISO UTC timestamp, or '' if expired/empty."""
    if not expires_at:
        return ''
    try:
        dt = datetime.fromisoformat(expires_at)
    except ValueError:
        return ''
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now_dt = current or datetime.now(timezone.utc)
    seconds = int((dt - now_dt).total_seconds())
    if seconds <= 0:
        return ''
    minutes = max(1, seconds // 60)
    if minutes < 60:
        return f'{minutes} мин.'
    hours, rem_mins = divmod(minutes, 60)
    if hours < 24:
        return f'{hours} ч. {rem_mins} мин.' if rem_mins else f'{hours} ч.'
    days = hours // 24
    return f'~{days} дн.'


_LEADING_DECOR_RE = re.compile(r'^[^\wА-Яа-яЁё«"]+')
_PROMO_TAG_RE = re.compile(r'\s*\[(?:ХИТ|ТОП)\]\s*$', re.IGNORECASE)


def short_tariff_name(title: str | None, fallback: str = 'тариф', max_len: int = 30) -> str:
    """Return compact readable tariff title for buttons while keeping the main label intact."""
    clean = ' '.join((title or '').split()).strip()
    if not clean:
        return fallback
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + '…'


def button_tariff_name(title: str | None, fallback: str = 'тариф', max_len: int = 30) -> str:
    """Return tariff title stripped of leading decorative emoji and [ХИТ]/[ТОП] tags for prefixed buttons."""
    clean = ' '.join((title or '').split()).strip()
    clean = _PROMO_TAG_RE.sub('', clean).strip()
    clean = _LEADING_DECOR_RE.sub('', clean).strip()
    return short_tariff_name(clean or title, fallback, max_len=max_len)


def channel_entry_label(title: str | None, *, fallback: str = '🔗 Войти в канал',
                        prefix: str = '🔗 Войти · ', max_len: int = 28) -> str:
    """Format an inline button label for entering or refreshing a specific paid channel."""
    clean = ' '.join((title or '').split()).strip()
    if not clean:
        return fallback
    return f'{prefix}{short_tariff_name(clean, max_len=max_len)}'


def _ultra_price_anchor(tariff: dict, rub: int | None, separate_rub: int | None) -> str:
    if tariff.get('tier') == 'ultra' and rub and separate_rub and separate_rub > rub:
        return f' <s>{fmt_rub(separate_rub)} ₽</s> по отдельности'
    return ''


def product_text(tariff: dict, stars: int, *, details: bool = False, promo: str = '',
                 rub: int | None = None, upgrade: dict | None = None,
                 allow_vip_nudge: bool = True, project_name: str = DEFAULT_PROJECT_NAME,
                 separate_rub: int | None = None) -> str:
    del allow_vip_nudge
    title = esc(tariff['title'])
    heading = f'<b>Что внутри</b>\n{title}' if details else f'<b>{title}</b>'
    description = tariff_description(tariff, details=details, project_name=project_name)
    blocks = [heading]
    if description:
        blocks.append(f'<blockquote>{esc(description)}</blockquote>')

    final_rub = tariff.get('rub') if rub is None else rub
    final_stars = stars
    if upgrade:
        final_rub, final_stars = upgrade['rub'], upgrade['stars']
    payment = f'{fmt_rub(final_stars)} ⭐'
    if final_rub:
        payment = f'{fmt_rub(final_rub)} ₽ или {payment}'
    payment = f'<b>{payment}</b>'
    anchor = _ultra_price_anchor(tariff, final_rub, separate_rub)
    if anchor:
        payment = f'<b>{fmt_rub(final_rub)} ₽</b>{anchor} или <b>{fmt_rub(final_stars)} ⭐</b>'
    price_lines = [
        f"Срок доступа · <b>{duration_phrase(tariff.get('duration_days'))}</b>",
        f"{'Цена апгрейда' if upgrade else 'Стоимость'} · {payment}",
    ]
    base_rub = tariff.get('rub')
    base_stars = tariff.get('stars', stars)
    if upgrade or promo:
        if final_rub and base_rub and base_rub > final_rub:
            price_lines.append(f'Обычная цена · <s>{fmt_rub(base_rub)} ₽ или {fmt_rub(base_stars)} ⭐</s>')
        elif base_stars > final_stars:
            price_lines.append(f'Обычная цена · <s>{fmt_rub(base_stars)} ⭐</s>')
        if upgrade:
            credit = upgrade.get('saved_rub', upgrade.get('credit_rub', 0))
            label = 'Скидка после покупки' if upgrade.get('fixed_price') else 'Зачтено из прошлых оплат'
            price_lines.append(f'{label} · <b>{fmt_rub(credit)} ₽</b>')
        else:
            price_lines.append(f'Промокод · <code>{esc(promo)}</code>')
    blocks.append('\n'.join(price_lines))
    blocks.append(product_delivery_note(tariff))
    return '\n\n'.join(blocks)


def product_delivery_note(tariff: dict) -> str:
    if tariff.get('allow_no_channel') and not tariff_channel_count(tariff):
        return 'Разовая оплата · покупка появится в «Моих покупках»'
    return 'Разовая оплата · ссылка появится в «Моих доступах»'


def has_tariff_preview(tariff: dict) -> bool:
    description = (tariff.get('description') or '').strip()
    preview = (tariff.get('preview_description') or '').strip()
    return bool((preview and preview != description)
                or tariff_view_media(tariff, details=True) != tariff_view_media(tariff))


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(row) for row in rows if row])


def cb(title: str, data: str, *, style: ButtonStyle | None = None) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=title, callback_data=data, style=style)


def link(title: str, url: str, *, style: ButtonStyle | None = None) -> InlineKeyboardButton:
    parsed = urlparse(url)
    if parsed.scheme not in ('https', 'http') or not parsed.netloc:
        raise ValueError('Нужна полная ссылка (https://...)')
    return InlineKeyboardButton(text=title, url=url, style=style)


def is_https_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
        _ = parsed.port
        return parsed.scheme == 'https' and bool(parsed.hostname) and not any(c.isspace() for c in value)
    except ValueError:
        return False


def menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text=MENU_HOME)]], resize_keyboard=True, is_persistent=True)


class _PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data):
        self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag == 'br':
            self.parts.append('\n')


def plain_html(text: str) -> str:
    parser = _PlainHTML()
    parser.feed(text)
    parser.close()
    return ''.join(parser.parts)


class _SectionHTML(HTMLParser):
    tags = {'b', 'strong', 'i', 'em', 'u', 'ins', 's', 'strike', 'del',
            'span', 'tg-spoiler', 'a', 'tg-emoji', 'tg-time', 'code', 'pre', 'blockquote'}

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag not in self.tags:
            raise ValueError(f'Тег <{tag}> не поддерживается Telegram. Для переноса строки нажмите Enter.')
        attributes = dict(attrs)
        if len(attributes) != len(attrs):
            raise ValueError(f'В теге <{tag}> повторяются атрибуты.')
        allowed = {'a': {'href'}, 'span': {'class'}, 'code': {'class'},
                   'blockquote': {'expandable'}, 'tg-emoji': {'emoji-id'}, 'tg-time': {'unix', 'format'}}
        if attributes.keys() - allowed.get(tag, set()):
            raise ValueError(f'Неподдерживаемые атрибуты в теге <{tag}>.')
        if tag == 'span' and attributes.get('class') != 'tg-spoiler':
            raise ValueError('Для <span> допустим только class="tg-spoiler".')
        if tag == 'a':
            href = attributes.get('href') or ''
            try:
                parsed = urlparse(href)
                valid = (parsed.scheme in ('http', 'https', 'tg', 'mailto', 'tel')
                         and bool(parsed.netloc or parsed.path) and not any(c.isspace() for c in href))
            except ValueError:
                valid = False
            if not valid:
                raise ValueError('В теге <a> укажите корректный href со схемой https://, tg://, mailto: или tel:.')
        if tag == 'code' and attributes and (
            not self.stack or self.stack[-1] != 'pre'
            or not (attributes.get('class') or '').startswith('language-')
        ):
            raise ValueError('Язык кода задаётся только как <pre><code class="language-python">…</code></pre>.')
        if tag == 'tg-emoji' and not (attributes.get('emoji-id') or '').isdigit():
            raise ValueError('В <tg-emoji> требуется числовой emoji-id.')
        if tag == 'tg-time' and not re.fullmatch(r'-?[0-9]+', attributes.get('unix') or ''):
            raise ValueError('В <tg-time> требуется числовое время unix.')
        if tag == 'tg-time' and 'format' in attributes and not re.fullmatch(
            r'r|w?[dD]?[tT]?', attributes['format'] or ''
        ):
            raise ValueError('Неверный format в <tg-time>. Допустим r либо сочетание w, d/D и t/T.')
        if tag in ('a', 'blockquote') and tag in self.stack:
            raise ValueError(f'Тег <{tag}> нельзя вкладывать в такой же тег.')
        if 'code' in self.stack or ('pre' in self.stack and tag != 'code'):
            raise ValueError('Внутри <pre> и <code> нельзя использовать другие теги форматирования.')
        if tag in ('pre', 'code') and self.stack and self.stack != ['pre']:
            raise ValueError('Блоки <pre> и <code> не должны находиться внутри другого форматирования.')
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            raise ValueError(f'Нарушен порядок закрытия тега </{tag}>.')
        self.stack.pop()

    def handle_startendtag(self, tag, attrs):
        raise ValueError(f'Тег <{tag}/> не поддерживается. Используйте парные теги или обычный перенос строки.')

    def handle_data(self, data):
        if any(char in data for char in '<>&'):
            raise ValueError('Замените символы <, > и & в обычном тексте на &lt;, &gt; и &amp;.')

    def handle_entityref(self, name):
        if name not in {'lt', 'gt', 'amp', 'quot'}:
            raise ValueError(f'Сущность &{name}; не поддерживается. Используйте числовой код символа.')

    def handle_charref(self, name):
        try:
            value = int(name[1:], 16) if name.lower().startswith('x') else int(name)
            if not 0 < value <= 0x10FFFF or 0xD800 <= value <= 0xDFFF:
                raise ValueError
        except ValueError:
            raise ValueError(f'Неверный числовой код символа &#{name};.') from None

    def handle_comment(self, data):
        raise ValueError('HTML-комментарии в сообщениях не поддерживаются.')

    def handle_decl(self, decl):
        raise ValueError('HTML-декларации в сообщениях не поддерживаются.')

    def unknown_decl(self, data):
        raise ValueError('CDATA и нестандартные HTML-декларации в сообщениях не поддерживаются.')

    def handle_pi(self, data):
        raise ValueError('HTML-инструкции в сообщениях не поддерживаются.')


def validate_section_html(text: str) -> None:
    """Validate ordinary Telegram HTML before saving an editable section."""
    if re.search(r'&(?!(?:lt|gt|amp|quot|#[0-9]+|#[xX][0-9a-fA-F]+);)', text):
        raise ValueError('Используйте &amp; вместо & и завершайте HTML-сущности точкой с запятой.')
    parser = _SectionHTML()
    parser.feed(text)
    parser.close()
    if parser.stack:
        raise ValueError(f'Закройте тег <{parser.stack[-1]}>.')
    if not plain_html(text).strip():
        raise ValueError('Сообщение должно содержать видимый текст.')


def text_chunks(text: str, limit: int = 4000) -> list[str]:
    """Keep every character, staying within Telegram's UTF-16 length budget."""
    chunks, current, units = [], [], 0
    for char in text:
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > limit and current:
            chunks.append(''.join(current))
            current, units = [], 0
        current.append(char)
        units += size
    if current:
        chunks.append(''.join(current))
    return chunks


async def send_text(sender, content: str, markup=None, **kwargs):
    """Send normal HTML, or the complete plain text in safe-sized messages."""
    plain = plain_html(content)
    if len(plain.encode('utf-16-le')) // 2 <= 4000:
        try:
            return await sender(content, reply_markup=markup, **kwargs)
        except TelegramBadRequest:
            pass
    chunks = text_chunks(plain or content)
    result = None
    for index, chunk in enumerate(chunks):
        result = await sender(chunk, parse_mode=None,
                              reply_markup=markup if index == len(chunks) - 1 else None, **kwargs)
    return result


def rich_paragraphs(content: str) -> str:
    if not content:
        return ''
    # Quotes and code are blocks in rich HTML. Keep them outside paragraphs and
    # avoid inserting paragraph breaks into multi-line bold text or links.
    content = re.sub(r'<span\s+class=["\']tg-spoiler["\']\s*>', '<tg-spoiler>', content, flags=re.I)
    content = re.sub(r'</span\s*>', '</tg-spoiler>', content, flags=re.I)
    blocks = re.split(r'(<(?:blockquote|pre)\b[^>]*>.*?</(?:blockquote|pre)\s*>)', content,
                      flags=re.I | re.S)
    result = []
    for index, block in enumerate(blocks):
        if not block.strip():
            continue
        if index % 2:
            html_block = block if block.lower().startswith('<pre') else block.replace('\n', '<br>')
        else:
            html_block = '<p>' + block.strip().replace('\n', '<br>') + '</p>'
        result.append(html_block)
    return ''.join(result)


def rich_section_heading(content: str, default: str) -> tuple[str, str]:
    """Use a configured standalone title as the Rich heading."""
    first, _, rest = content.partition('\n\n')
    title = re.fullmatch(r'([^<>\n]*)<b>([^<>\n]+)</b>([^<>\n]*)', first.strip())
    if title:
        return f"<h2>{''.join(title.groups()).strip()}</h2>", rest
    return f'<h2>{esc(default)}</h2>', content


def rich_table(rows: list[tuple[str, str | int]]) -> str:
    cells = ''.join(f'<tr><td>{esc(label)}</td><td><b>{html.escape(str(value))}</b></td></tr>'
                    for label, value in rows)
    return f'<table bordered compact>{cells}</table>'


def rich_media(media_id: str | InputFile, media_type: str, key: str):
    if not media_id or media_type not in MEDIA_TYPES:
        return '', None
    media_class = {'photo': InputMediaPhoto, 'video': InputMediaVideo, 'animation': InputMediaAnimation}[media_type]
    if media_type == 'photo':
        tag = f'<img src="tg://photo?id={key}"/>'
    else:
        tag = f'<video src="tg://video?id={key}"></video>'
    return tag, InputRichMessageMedia(id=key, media=media_class(media=media_id))


def tariff_description(tariff: dict, *, details: bool, project_name: str) -> str:
    preview = (tariff.get('preview_description') or '').strip() if details else ''
    description = preview or (tariff.get('description') or '').strip()
    return description.replace('{project_name}', project_name)


async def send_rich_card(message: Message, content: str, markup=None, media=(), *, edit: bool = False) -> bool:
    if not isinstance(message, Message) or message.bot is None:
        return False
    inline = storefront_layout_for(message.chat.id) == INLINE_LAYOUT
    rich = build_rich_post(content, None if inline else markup, media)
    if rich is None:
        return False
    reply_markup = markup if inline else None
    # Edit a card in place only when its keyboard is already in the selected format.
    if edit and message.rich_message and bool(message.reply_markup) == bool(reply_markup):
        try:
            await message.edit_text(rich_message=rich, reply_markup=reply_markup, parse_mode=None)
            return True
        except (TelegramBadRequest, TelegramNotFound) as exc:
            if 'message is not modified' in exc.message.lower():
                return True
    try:
        await message.bot.send_rich_message(chat_id=message.chat.id, rich_message=rich,
                                            reply_markup=reply_markup,
                                            message_thread_id=message.message_thread_id if message.is_topic_message else None,
                                            business_connection_id=message.business_connection_id)
    except (TelegramBadRequest, TelegramNotFound):
        return False
    return True


def rich_button_rows(markup: InlineKeyboardMarkup | None) -> str | None:
    """Convert supported actions to Telegram button blocks without losing actions in fallback."""
    if markup is None:
        return ''
    rows = []
    for row in markup.inline_keyboard:
        if not row:
            continue
        if len(row) > 8:
            return None
        buttons = []
        for button in row:
            if button.callback_data is not None:
                attrs = f'type="callback_data" data="{esc(button.callback_data)}"'
            elif button.url is not None:
                attrs = f'type="url" url="{esc(button.url)}"'
            elif button.copy_text is not None:
                attrs = f'type="copy_text" text="{esc(button.copy_text.text)}"'
            else:
                return None
            if button.style:
                attrs += f' style="{esc(button.style)}"'
            icon = (f'<tg-emoji emoji-id="{esc(button.icon_custom_emoji_id)}">▫️</tg-emoji> '
                    if button.icon_custom_emoji_id else '')
            buttons.append(f'<tg-button {attrs}>{icon}{esc(button.text)}</tg-button>')
        rows.append('<tg-button-row>' + ''.join(buttons) + '</tg-button-row>')
    return ''.join(rows)


def build_rich_post(content: str, markup=None, media=()) -> InputRichMessage | None:
    buttons = rich_button_rows(markup)
    if buttons is None:
        return None
    return InputRichMessage(html=content + buttons, media=list(media) or None)


_POST_MEDIA = {SendPhoto: 'photo', SendVideo: 'video', SendAnimation: 'animation'}
_POST_DELIVERY_FIELDS = (
    'chat_id', 'business_connection_id', 'message_thread_id', 'direct_messages_topic_id', 'disable_notification',
    'protect_content', 'allow_paid_broadcast', 'message_effect_id', 'suggested_post_parameters', 'reply_parameters',
    'ephemeral_message_parameters',
)


def _as_rich_post(bot: Bot, method):
    if not isinstance(method, (SendMessage, EditMessageText, SendPhoto, SendVideo, SendAnimation)):
        return None
    if not isinstance(method.reply_markup, InlineKeyboardMarkup):
        return None
    buttons = rich_button_rows(method.reply_markup)
    if not buttons:
        return None
    mode = method.parse_mode
    if isinstance(mode, Default):
        mode = bot.default[mode.name]
    if mode not in ('HTML', None):
        return None

    media_type = _POST_MEDIA.get(type(method))
    tag, media = '', None
    if media_type:
        if any(getattr(method, field, None) for field in (
            'caption_entities', 'has_spoiler', 'thumbnail', 'cover', 'start_timestamp',
        )):
            return None
        tag, media = rich_media(getattr(method, media_type), media_type, 'post_media')
        content = method.caption or ''
    else:
        if method.entities or getattr(method, 'rich_message', None):
            return None
        content = method.text or ''
    content = rich_paragraphs(content if mode == 'HTML' else esc(content))
    caption_above = getattr(method, 'show_caption_above_media', None)
    if isinstance(caption_above, Default):
        caption_above = bot.default[caption_above.name]
    if caption_above:
        body = content + tag
    else:
        body = tag + content
    rich = InputRichMessage(html=body + buttons, media=[media] if media else None)

    if isinstance(method, EditMessageText):
        return EditMessageText(chat_id=method.chat_id, message_id=method.message_id,
                               inline_message_id=method.inline_message_id,
                               business_connection_id=method.business_connection_id,
                               rich_message=rich, parse_mode=None)
    if any(getattr(method, field, None) for field in (
        'receiver_user_id', 'callback_query_id', 'reply_to_message_id', 'allow_sending_without_reply',
    )):
        return None
    return SendRichMessage(rich_message=rich, **{key: getattr(method, key) for key in _POST_DELIVERY_FIELDS})


async def embed_post_buttons(make_request, bot: Bot, method, **kwargs):
    """Use native post buttons for standard sends and edits, with a compatible fallback."""
    if storefront_layout_for(getattr(method, 'chat_id', None)) == INLINE_LAYOUT:
        return await make_request(bot, method, **kwargs)
    rich = _as_rich_post(bot, method)
    if rich is not None:
        try:
            return await make_request(bot, rich, **kwargs)
        except (TelegramBadRequest, TelegramNotFound) as exc:
            if 'message is not modified' in exc.message.lower():
                raise
    return await make_request(bot, method, **kwargs)


def tariff_section(tariff: dict, stars: int, *, details: bool, rub: int, promo: str = '',
                   upgrade: dict | None = None, project_name: str, separate_rub: int | None = None,
                   inline: bool = False) -> dict:
    final_rub = upgrade['rub'] if upgrade else rub
    final_stars = upgrade['stars'] if upgrade else stars
    text = product_text(tariff, stars, details=details, promo=promo, rub=rub, upgrade=upgrade,
                        project_name=project_name, separate_rub=separate_rub)
    anchor = _ultra_price_anchor(tariff, final_rub, separate_rub)
    media_id, media_type = tariff_view_media(tariff, details=details)
    facts = [
        ('Срок доступа' if inline else 'Срок', duration_phrase(tariff['duration_days'])),
        ('Telegram Stars' if inline else 'Stars', f'{fmt_rub(final_stars)} ⭐'),
    ]
    if final_rub and (inline or not anchor):
        price_label = ('Цена апгрейда' if upgrade else 'Стоимость') if inline else 'Цена'
        facts.insert(1, (price_label, f'{fmt_rub(final_rub)} ₽'))
    if upgrade:
        label = 'Скидка после покупки' if upgrade.get('fixed_price') else 'Зачтено'
        facts.append((label, f'{fmt_rub(upgrade.get("saved_rub", upgrade["credit_rub"]))} ₽'))
    elif promo:
        facts.append(('Промокод', promo))
    description = tariff_description(tariff, details=details, project_name=project_name)
    title = esc(tariff['title'])
    rich_html = f'<h2>Что внутри</h2><p><b>{title}</b></p>' if details else f'<h2>{title}</h2>'
    if description:
        if inline:
            formatted = esc(description).replace('\n', '<br>')
            expandable = ' expandable' if not details and (len(description) > 300 or description.count('\n') >= 6) else ''
            rich_html += f'<blockquote{expandable}>{formatted}</blockquote>'
        else:
            rich_html += rich_paragraphs(esc(description))
    if anchor and not inline:
        price_label = 'Цена апгрейда' if upgrade else 'Цена'
        rich_html += f'<p>{price_label} · <b>{fmt_rub(final_rub)} ₽</b>{anchor}</p>'
    rich_html += rich_table(facts)
    if anchor and inline:
        rich_html += f'<p>{anchor.strip()}</p>'
    base_rub = tariff.get('rub')
    base_stars = tariff.get('stars', stars)
    if (upgrade or promo) and final_rub and base_rub and base_rub > final_rub:
        rich_html += f'<p>Обычная цена · <s>{fmt_rub(base_rub)} ₽ или {fmt_rub(base_stars)} ⭐</s></p>'
    elif (upgrade or promo) and base_stars > final_stars:
        rich_html += f'<p>Обычная цена · <s>{fmt_rub(base_stars)} ⭐</s></p>'
    delivery = esc(product_delivery_note(tariff))
    rich_html += f'<blockquote>{delivery}</blockquote>' if inline else f'<footer>{delivery}</footer>'
    return {'value': text, 'media_id': media_id, 'media_type': media_type,
            'rich_html': rich_html, 'edit_rich': True}


async def send_section(message: Message, row: dict | None, markup=None, fallback: str = '', *,
                       rich_markup: InlineKeyboardMarkup | None = None):
    content = (row or {}).get('value') or fallback or 'Раздел временно не заполнен.'
    media_id = (row or {}).get('media_id', '')
    media_type = (row or {}).get('media_type', '')
    inline = storefront_layout_for(getattr(getattr(message, 'chat', None), 'id', None)) == INLINE_LAYOUT
    rich_buttons = markup if inline or rich_markup is None else rich_markup
    media = None
    if row and (row.get('rich_html') or rich_buttons):
        tag, media = rich_media(media_id, media_type, 'cover')
        body = row.get('rich_html') or rich_paragraphs(content)
        if await send_rich_card(message, tag + body, rich_buttons, [media] if media else (),
                                edit=bool(row.get('edit_rich'))):
            return
        if media and not inline and await send_rich_card(message, body, rich_buttons, edit=bool(row.get('edit_rich'))):
            return
    # Telegram caption supports <= 1024 chars; send HTML text separately for long sections.
    if media_id and media_type in MEDIA_TYPES:
        caption = content if len(content.encode('utf-16-le')) // 2 <= 950 else None
        try:
            if media_type == 'photo':
                await message.answer_photo(photo=media_id, caption=caption,
                                           reply_markup=markup if caption is not None else None)
            elif media_type == 'video':
                await message.answer_video(video=media_id, caption=caption,
                                           reply_markup=markup if caption is not None else None)
            else:
                await message.answer_animation(animation=media_id, caption=caption,
                                               reply_markup=markup if caption is not None else None)
        except TelegramBadRequest:
            # Invalid media or caption. The text remains available.
            pass
        else:
            if caption is not None:
                return
    if inline and media and await send_rich_card(message, body, rich_buttons):
        return
    return await send_text(message.answer, content, markup=markup)


async def send_rich_report(message: Message, heading: str, data: list[tuple[str, int]],
                           *, note: str = 'Данные взяты из базы заказов и пользователей.'):
    """Use real Telegram 10.1+ Rich Message tables; fall back for standard clients."""
    from aiogram.types import InputRichMessage
    from aiogram.exceptions import TelegramAPIError
    lines = [f'# {heading}', '', '| Показатель | Значение |', '| :-- | --: |']
    lines += [f'| {name} | {value} |' for name, value in data]
    lines += ['', f'> {note}']
    try:
        await message.bot.send_rich_message(chat_id=message.chat.id,
                                            rich_message=InputRichMessage(markdown='\n'.join(lines)))
    except (TelegramAPIError, AttributeError):
        fallback = f'📊 <b>{esc(heading)}</b>\n\n' + '\n'.join(f'• {esc(k)}: <b>{v}</b>' for k, v in data)
        fallback += f'\n\n<blockquote>{esc(note)}</blockquote>'
        await send_text(message.answer, fallback)
