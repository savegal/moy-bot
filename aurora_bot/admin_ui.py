"""Presentation helpers for the Telegram admin console."""
from __future__ import annotations

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, RichBlockButtons

from .ui import cb, kb, rich_paragraphs, send_rich_card

PAGE_SIZE = 8

ORDER_STATUS = {
    'pending': 'Ожидает оплаты',
    'review': 'На проверке',
    'paid': 'Оплачен',
    'expired': 'Счёт истёк',
    'failed': 'Закрыт',
    'refunded': 'Возврат',
}
PROVIDERS = {'stars': 'Telegram Stars', 'manual': 'Ручной перевод', 'admin': 'Ручная выдача',
             'cryptopay': 'Crypto Pay', '2328': 'Карта РФ (2328/1Fin)',
             'cactuspay': 'Карта РФ / СБП (CactusPay)', 'merchant001': 'Карта РФ / СБП (Merchant001)'}
GRANT_STATUS = {
    'need_link': 'В очереди', 'creating': 'Создаётся', 'ready': 'Ссылка готова',
    'joined': 'Пользователь вошёл', 'error': 'Ошибка', 'expired': 'Истёк', 'revoked': 'Отозван',
    'replaced': 'Заменён',
}


def order_amount(order: dict) -> str:
    if order['provider'] == 'admin':
        return 'Ручная выдача'
    if order['provider'] == 'stars':
        return f"{order['amount_stars']} ⭐"
    return f"{order['amount_rub']} ₽"


def short_date(value: str | None) -> str:
    return value[:16].replace('T', ' ') + ' UTC' if value else '—'


def pager(route: str, page: int, more: bool):
    buttons = []
    if page:
        buttons.append(cb('◀️', f'{route}:{page - 1}'))
    if more:
        buttons.append(cb('▶️', f'{route}:{page + 1}'))
    return buttons


def form_nav(label: str, route: str):
    return kb((cb(label, route),))


async def screen(target: Message | CallbackQuery, text: str, *, reply_markup: InlineKeyboardMarkup | None,
                 rich_html: str = '', rich_markup: InlineKeyboardMarkup | None = None):
    """Edit an admin screen in place. Open a screen from ordinary chat messages."""
    rich_buttons = reply_markup if rich_markup is None else rich_markup
    if isinstance(target, Message):
        if rich_html and await send_rich_card(target, rich_html, rich_buttons):
            return
        return await target.answer(text, reply_markup=reply_markup)
    message = target.message
    if isinstance(message, Message):
        old = message.reply_markup
        if old:
            routes = [button.callback_data for row in old.inline_keyboard for button in row]
        elif message.rich_message:
            routes = [button.callback_data for block in message.rich_message.blocks
                      if isinstance(block, RichBlockButtons) for button in block.buttons]
        else:
            routes = []
        own_screen = bool(message.from_user and message.from_user.is_bot and routes
                          and all((route or '').startswith('adm:') for route in routes))
        if (rich_html or (rich_markup is not None and message.rich_message)) and await send_rich_card(
            message, rich_html or rich_paragraphs(text), rich_buttons, edit=own_screen
        ):
            return
        if own_screen and (message.text or message.rich_message):
            try:
                return await message.edit_text(text, reply_markup=reply_markup)
            except TelegramBadRequest as exc:
                if 'message is not modified' in str(exc).lower():
                    return message
                if not any(reason in str(exc).lower() for reason in (
                    "message can't be edited", 'message to edit not found', 'message_id_invalid',
                    'there is no text', 'rich message',
                )):
                    raise
    if isinstance(message, Message):
        return await message.answer(text, reply_markup=reply_markup)
    return await target.bot.send_message(target.from_user.id, text, reply_markup=reply_markup)
