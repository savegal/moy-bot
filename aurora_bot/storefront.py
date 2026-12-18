"""Selected presentation for a user-facing Telegram request."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

POST_LAYOUT = 'post'
INLINE_LAYOUT = 'inline'
LAYOUT_SETTING = 'storefront_layout'
LAYOUT_LABELS = {
    POST_LAYOUT: 'Кнопки в посте',
    INLINE_LAYOUT: 'Классические инлайн-кнопки',
}

_storefront_scope: ContextVar[tuple[str, int | None, int | None] | None] = ContextVar('storefront_scope', default=None)


async def selected_layout(db) -> str:
    value = (await db.setting(LAYOUT_SETTING) or {}).get('value')
    return value if value in LAYOUT_LABELS else INLINE_LAYOUT


def storefront_layout_for(chat_id: int | str | None) -> str | None:
    scope = _storefront_scope.get()
    if scope and isinstance(chat_id, int) and chat_id > 0 and (scope[1] is None or scope[1] == chat_id):
        return scope[0]
    return None


def storefront_experiment_for(user_id: int) -> int | None:
    scope = _storefront_scope.get()
    return scope[2] if scope and scope[1] == user_id else None


@contextmanager
def storefront_scope(layout: str, chat_id: int | None = None, *, experiment_id: int | None = None):
    token = _storefront_scope.set((layout, chat_id, experiment_id))
    try:
        yield
    finally:
        _storefront_scope.reset(token)
