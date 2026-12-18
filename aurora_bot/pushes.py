"""Automated and manual promo-code and review-screenshot push campaigns."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramNotFound,
    TelegramRetryAfter, TelegramServerError,
)

from .alerts import _find_entry_tariff, _find_ultra_tariff, _lock_for
from .analytics import (
    PERMANENT_BLOCK_UNTIL, campaign_delivered, claim_marketing_touch, discard_marketing_touch,
    is_permanent_delivery_error, mark_permanent_delivery_block, marketing_ready_sql, tracked_campaign_markup,
)
from .db import DEFAULT_PROJECT_NAME, DEFAULT_SETTINGS, Database, in_seconds, now
from .experiments import PROMO_HOLDOUT_SQL, promo_experiment_assignment, promo_experiment_delivered
from .service import Shop, price_with_promo, promo_discount_label, tariff_is_available
from .storefront import INLINE_LAYOUT, selected_layout, storefront_layout_for, storefront_scope
from .ui import (
    _utf16_len, build_rich_post, button_tariff_name, cb, esc, fmt_rub, is_https_url, kb, link,
    remaining_time_label, rich_media, rich_paragraphs, send_text,
)


def parse_push_discount(raw: str | int | None, *, strict: bool = False, default_rub: int = 150) -> tuple[int, int]:
    """Parse discount value like '20%' -> (0, 20) or '150' -> (150, 0)."""
    text = '' if raw is None else str(raw).strip()
    if not text:
        if strict:
            raise ValueError('Укажите скидку: число в ₽ или в % (например 200 или 20%).')
        return default_rub, 0
    if text.endswith('%'):
        num = text[:-1].rstrip()
        if re.fullmatch(r'0*[0-9]{1,2}', num) and 1 <= int(num.lstrip('0') or '0') <= 99:
            return 0, int(num.lstrip('0'))
        if strict:
            raise ValueError('Укажите процент скидки от 1% до 99% (например 20%).')
        return default_rub, 0
    num = text.lstrip('0')
    if re.fullmatch(r'[0-9]{1,6}', num) and 1 <= int(num) <= 100_000:
        return int(num), 0
    if strict:
        raise ValueError('Укажите скидку от 1 до 100000 ₽ или от 1% до 99%.')
    return default_rub, 0

log = logging.getLogger(__name__)

_PROMO_CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
_MEDIA_SENDERS = {'photo': 'send_photo', 'video': 'send_video', 'animation': 'send_animation'}
_TEMPLATE_VAR_RE = re.compile(r'\{(project_name|name|code|discount|ttl_note)\}')
_PUSH_LEASE_SECONDS = 600

AUDIENCE_LABELS = {
    'cold': '❄️ Некупившие',
    'buyers': '💳 Купившие',
    'all': '🌍 Все пользователи',
}


async def _send_request(sender, *args, retry_flood: bool, **kwargs):
    try:
        return await asyncio.wait_for(sender(*args, **kwargs), timeout=15)
    except TelegramRetryAfter as exc:
        if not retry_flood or exc.retry_after > 60:
            raise
        await asyncio.sleep(max(exc.retry_after, 0))
        return await asyncio.wait_for(sender(*args, **kwargs), timeout=15)


async def _send_push_text(bot, chat_id: int, text: str, markup, *, retry_flood: bool):
    async def sender(content, **kwargs):
        return await _send_request(bot.send_message, chat_id, content, retry_flood=retry_flood, **kwargs)

    await send_text(sender, text, markup)


async def safe_send_push_text(bot, chat_id: int, text: str, markup) -> bool:
    try:
        await _send_push_text(bot, chat_id, text, markup, retry_flood=False)
        return True
    except (TelegramAPIError, TimeoutError) as exc:
        log.debug('Promo notification delivery to %s failed: %s', chat_id, type(exc).__name__)
        return False


async def _send_push_media(bot, chat_id: int, media_id: str, media_type: str,
                           caption: str, markup, *, retry_flood: bool):
    sender = getattr(bot, _MEDIA_SENDERS.get(media_type, ''), None)
    if not media_id or sender is None:
        await _send_push_text(bot, chat_id, caption, markup, retry_flood=retry_flood)
        return

    caption_fits = _utf16_len(caption) <= 950
    if not caption_fits and isinstance(bot, Bot):
        tag, media = rich_media(media_id, media_type, 'notification')
        inline = storefront_layout_for(chat_id) == INLINE_LAYOUT
        rich = build_rich_post(tag + rich_paragraphs(caption), None if inline else markup, [media])
        if rich:
            try:
                await _send_request(bot.send_rich_message, chat_id=chat_id, rich_message=rich,
                                    reply_markup=markup if inline else None, retry_flood=retry_flood)
                return
            except (TelegramBadRequest, TelegramNotFound) as exc:
                if _is_permanent_delivery_error(exc):
                    raise
    await _send_request(
        sender, chat_id, media_id,
        caption=caption if caption_fits and caption.strip() else None,
        reply_markup=markup, retry_flood=retry_flood,
    )
    if not caption_fits and caption.strip():
        try:
            await _send_push_text(bot, chat_id, caption, None, retry_flood=retry_flood)
        except (TelegramAPIError, TimeoutError) as exc:
            log.debug('Review media delivered to %s, but caption failed: %s', chat_id, type(exc).__name__)


_is_permanent_delivery_error = is_permanent_delivery_error


def _retry_at(exc: Exception) -> str:
    if _is_permanent_delivery_error(exc):
        return PERMANENT_BLOCK_UNTIL
    return in_seconds(max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 15 * 60)


async def safe_send_media(bot, chat_id: int, media_id: str, media_type: str,
                          caption: str, markup=None, *, retry_flood: bool = False) -> bool:
    """Send Telegram media with HTML caption safely, splitting long captions cleanly."""
    try:
        await _send_push_media(bot, chat_id, media_id, media_type, caption, markup, retry_flood=retry_flood)
        return True
    except (TelegramAPIError, TimeoutError) as exc:
        log.debug('Media notification delivery to %s failed: %s', chat_id, type(exc).__name__)
        return False


def render_push_template(template: str, **values: str) -> str:
    """Substitute supported push placeholders once with HTML escaping."""
    variables = {'project_name': DEFAULT_PROJECT_NAME, 'name': '', 'code': '', 'discount': '', 'ttl_note': '', **values}
    return _TEMPLATE_VAR_RE.sub(lambda m: esc(variables[m[1]]), template)


async def push_settings(db: Database) -> dict[str, str]:
    rows = await db.read(
        """SELECT key, value FROM settings WHERE key IN (
               'project_name', 'reviews_url', 'reviews_visible',
               'promo_push_enabled', 'promo_push_mode', 'promo_push_code',
               'promo_push_prefix', 'promo_push_discount', 'promo_push_ttl_hours',
               'promo_push_delay_min', 'promo_push_text',
               'promo_push_premium_delay_hours', 'promo_push_premium_discount', 'promo_push_premium_text',
               'cold_nudge_enabled', 'winback_push_enabled',
               'review_push_enabled', 'review_push_audience', 'review_push_delay_min',
               'review_push_interval_hours', 'review_push_max_per_user',
               'review_push_order', 'review_push_text'
           )""",
        many=True,
    )
    return {row['key']: row['value'] for row in rows}


async def refresh_push_brand(db: Database, settings: dict[str, str], key: str) -> dict[str, str]:
    row = await db.read("""SELECT
        (SELECT value FROM settings WHERE key='project_name') AS project_name,
        (SELECT value FROM settings WHERE key=?) AS template,
        (SELECT media_id FROM settings WHERE key=?) AS media_id,
        (SELECT media_type FROM settings WHERE key=?) AS media_type""", (key, key, key))
    return {
        **settings,
        'project_name': (row or {}).get('project_name') or DEFAULT_PROJECT_NAME,
        key: (row or {}).get('template') or '',
        'media_id': (row or {}).get('media_id') or '',
        'media_type': (row or {}).get('media_type') or '',
    }


def _sanitized_prefix(raw: str) -> str:
    cleaned = re.sub(r'[^A-Z0-9_]', '', (raw or '').upper())[:12]
    return cleaned or 'VIP'


def int_setting(settings: dict[str, str], key: str, default: int, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int(settings.get(key) or default))
    except (ValueError, TypeError):
        return max(minimum, default)


async def resolve_shared_promo(db: Database, code: str, *, user_id: int | None = None) -> dict | None:
    """Return an active usable shared promo code, optionally checking per-user redemption."""
    clean = (code or '').strip().upper()
    if not clean:
        return None
    promo = await db.read(
        """SELECT * FROM promos
           WHERE code=? AND enabled=1 AND used<max_uses AND is_personal=0
             AND (discount>0 OR COALESCE(discount_percent,0)>0)
             AND (expires_at IS NULL OR expires_at>?)""",
        (clean, now()),
    )
    if not promo:
        return None
    if user_id is not None:
        if promo['owner_user_id'] is not None and promo['owner_user_id'] != user_id:
            return None
        if await db.read('SELECT 1 FROM promo_redemptions WHERE code=? AND user_id=?', (clean, user_id)):
            return None
    return promo


async def create_personal_promo(db: Database, user_id: int, prefix: str,
                                discount: int, ttl_hours: int, *, discount_percent: int = 0) -> dict:
    """Create a single-use personal promo code bound to user_id."""
    clean_prefix = _sanitized_prefix(prefix)
    expires_at = in_seconds(ttl_hours * 3600) if ttl_hours > 0 else None
    pct = max(0, min(99, int(discount_percent or 0)))
    rub = max(0, int(discount or 0)) if pct == 0 else 0

    def txn(con):
        for _ in range(10):
            suffix = ''.join(secrets.choice(_PROMO_CODE_ALPHABET) for _ in range(6))
            code = f'{clean_prefix}_{suffix}'[:28]
            if not con.execute('SELECT 1 FROM promos WHERE code=?', (code,)).fetchone():
                con.execute(
                    """INSERT INTO promos(code, discount, discount_percent, max_uses, used, enabled, owner_user_id, expires_at, is_personal)
                       VALUES(?,?,?,1,0,1,?,?,1)""",
                    (code, rub, pct, user_id, expires_at),
                )
                return dict(con.execute('SELECT * FROM promos WHERE code=?', (code,)).fetchone())
        raise RuntimeError('Failed to allocate unique personal promo code')

    return await db.atomic(txn)


def promo_deadline_note(expires_at: str | None) -> str:
    if not expires_at:
        return ''
    try:
        deadline = datetime.fromisoformat(expires_at)
    except ValueError:
        return ''
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    moscow_time = deadline.astimezone(timezone(timedelta(hours=3)))
    return f" (до {moscow_time:%d.%m.%Y %H:%M} МСК)"


async def prepare_promo_push(db: Database, user: dict, *,
                             settings: dict[str, str] | None = None,
                             dry_run: bool = False) -> tuple[str, object, str, bool] | None:
    """Build (text, markup, promo_code, is_personal) for a user's promo push, or None if unavailable."""
    cfg = settings or await push_settings(db)
    mode = cfg.get('promo_push_mode') or 'shared'
    project_name = cfg.get('project_name') or DEFAULT_PROJECT_NAME
    template = cfg.get('promo_push_text') or ''

    if mode == 'personal':
        prefix = _sanitized_prefix(cfg.get('promo_push_prefix', 'VIP'))
        is_prem = bool(user.get('is_premium'))
        if is_prem:
            discount, discount_percent = parse_push_discount(
                cfg.get('promo_push_premium_discount') or DEFAULT_SETTINGS['promo_push_premium_discount'],
            )
            template = cfg.get('promo_push_premium_text') or DEFAULT_SETTINGS['promo_push_premium_text']
        else:
            discount, discount_percent = parse_push_discount(cfg.get('promo_push_discount'))
        if discount <= 0 and discount_percent <= 0:
            return None
        ttl_hours = int_setting(cfg, 'promo_push_ttl_hours', 0, minimum=0)
        ttl_note = f' (действует {ttl_hours} ч.)' if ttl_hours > 0 else ''
        if dry_run:
            code = f'{prefix}_DEMO99'[:28]
        else:
            existing = None
            saved_code = (user.get('promo_push_code') or '').strip().upper()
            if saved_code:
                existing = await db.read(
                    """SELECT * FROM promos
                       WHERE code=? AND is_personal=1 AND owner_user_id=? AND enabled=1 AND used<max_uses
                         AND (discount>0 OR COALESCE(discount_percent,0)>0)
                         AND (expires_at IS NULL OR expires_at>?)
                         AND NOT EXISTS (SELECT 1 FROM promo_redemptions WHERE code=promos.code AND user_id=?)""",
                    (saved_code, user['user_id'], now(), user['user_id']),
                )
            if existing:
                code = existing['code']
                discount = existing['discount']
                discount_percent = int(existing.get('discount_percent') or 0)
                ttl_note = promo_deadline_note(existing['expires_at'])
            else:
                promo = await create_personal_promo(
                    db, user['user_id'], prefix, discount, ttl_hours, discount_percent=discount_percent,
                )
                code = promo['code']
                ttl_note = promo_deadline_note(promo['expires_at'])
        is_personal = True
    else:
        shared_code = (cfg.get('promo_push_code') or '').strip().upper()
        promo = await resolve_shared_promo(db, shared_code, user_id=None if dry_run else user['user_id'])
        if not promo:
            return None
        code = promo['code']
        discount = promo['discount']
        discount_percent = int(promo.get('discount_percent') or 0)
        ttl_note = promo_deadline_note(promo['expires_at'])
        is_personal = False

    discount_label = promo_discount_label({'discount': discount, 'discount_percent': discount_percent})
    render_template = template
    if discount_percent > 0:
        render_template = re.sub(r'(\{discount\}(?:\s*</(?:b|strong|i|em|u|ins|s|strike|del|code|span|tg-spoiler)>)*)(?:[^\S\r\n]|&nbsp;|&#160;|&#x[aA]0;)*₽',
                                 r'\1', template)
    text = render_push_template(
        render_template,
        name=user.get('name') or 'друг',
        project_name=project_name,
        code=code,
        discount=discount_label if discount_percent > 0 else str(discount),
        ttl_note=ttl_note,
    )
    viewed_tid = user.get('last_viewed_tariff_id') if not dry_run else None
    second_btn = None
    if viewed_tid:
        viewed = await db.read('SELECT * FROM tariffs WHERE id=?', (viewed_tid,))
        if tariff_is_available(viewed):
            v_label = button_tariff_name(viewed['title'], 'тариф', max_len=20)
            second_btn = cb(f'🔓 {v_label} со скидкой', f"claim_tariff:{viewed['id']}:{code}")
    btn_text = f'🎫 Применить скидку {discount_label}'
    rows = [(cb(btn_text, f'claim_promo:{code}', style='success'),)]
    if second_btn:
        rows.append((second_btn,))
    markup = kb(*rows)
    return text, markup, code, is_personal


async def build_review_push(db: Database, shop: Shop, user: dict, review: dict, *,
                            settings: dict[str, str] | None = None,
                            is_paying: bool | None = None) -> tuple[str, object]:
    """Build (caption, markup) for a review-screenshot push (clean, no promo buttons)."""
    cfg = settings or await push_settings(db)
    project_name = cfg.get('project_name') or DEFAULT_PROJECT_NAME
    reviews_url = (cfg.get('reviews_url') or '').strip()
    raw_caption = (review.get('caption') or '').strip()
    if raw_caption:
        caption = render_push_template(
            raw_caption,
            name=user.get('name') or 'друг',
            project_name=project_name,
        )
    else:
        caption = render_push_template(
            cfg.get('review_push_text') or '',
            name=user.get('name') or 'друг',
            project_name=project_name,
        )
    if is_paying is None:
        is_paying = await shop.is_paying_user(user['user_id'])
    cta_label = '✨ Каталог и апгрейд' if is_paying else '✨ Открыть каталог'
    rows: list[tuple] = [(cb(cta_label, 'catalog', style='primary'),)]
    if is_https_url(reviews_url):
        rows.append((link('⭐ Все отзывы в канале ↗', reviews_url),))
    return caption, kb(*rows)


def _audience_sql(audience: str) -> str:
    if audience == 'buyers':
        return (
            "EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id "
            "AND o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL)"
        )
    if audience == 'all':
        return '1=1'
    return (
        "NOT EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id "
        "AND ((o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL) "
        "OR o.status='review'))"
    )


_NO_CHECKOUT_IN_PROGRESS = """NOT EXISTS (
    SELECT 1 FROM orders checkout WHERE checkout.user_id=u.user_id
      AND checkout.status IN ('pending','expired') AND checkout.refund_requested_at IS NULL
      AND checkout.checkout_id!='' AND checkout.checkout_until>:timestamp
)"""


PROMO_PUSH_ELIGIBLE_SQL = f"""
    u.promo_push_sent=0 AND u.first_start_at IS NOT NULL
    AND {marketing_ready_sql('u.user_id')}
    AND (u.promo_push_retry_at IS NULL OR u.promo_push_retry_at<=:timestamp)
    AND {_audience_sql('cold')}
    AND {_NO_CHECKOUT_IN_PROGRESS}
    AND NOT EXISTS (
        SELECT 1 FROM promos p WHERE p.code=u.active_promo AND p.enabled=1 AND p.used<p.max_uses
          AND (p.discount>0 OR COALESCE(p.discount_percent,0)>0)
          AND (p.owner_user_id IS NULL OR p.owner_user_id=u.user_id)
          AND (p.expires_at IS NULL OR p.expires_at>:timestamp)
          AND NOT EXISTS (
              SELECT 1 FROM promo_redemptions pr WHERE pr.code=p.code AND pr.user_id=u.user_id
          )
    )
"""


async def send_promo_push_to_user(
    bot, db: Database, user: dict, cfg: dict[str, str], *, retry_flood: bool = False, automatic: bool = False,
) -> str:
    """Validate promo eligibility, atomically claim user slot, and deliver promo push.

    A 'flooded' result tells the caller to halt the batch.
    """
    user_id = user['user_id']
    assignment = await promo_experiment_assignment(db, user_id, PROMO_PUSH_ELIGIBLE_SQL) if automatic else None
    if assignment and assignment[1] == 'holdout':
        return 'skipped'
    lease = in_seconds(_PUSH_LEASE_SECONDS)
    touch_id = await claim_marketing_touch(
        db, user_id, 'promo',
        f"""UPDATE users AS u SET promo_push_retry_at=:lease
            WHERE u.user_id=:user_id AND {PROMO_PUSH_ELIGIBLE_SQL}""",
        {'lease': lease, 'user_id': user_id, 'timestamp': now()},
    )
    if touch_id is None:
        return 'skipped'

    payload = None
    try:
        settings = await refresh_push_brand(db, cfg, 'promo_push_text')
        payload = await prepare_promo_push(db, user, settings=settings)
        if payload:
            text, markup, code, _ = payload
            markup = tracked_campaign_markup(touch_id, markup)
            media_id = settings.get('media_id') or ''
            media_type = settings.get('media_type') or 'photo'
            layout = storefront_layout_for(user_id) or await selected_layout(db)
            with storefront_scope(layout, user_id):
                if media_id:
                    await _send_push_media(bot, user_id, media_id, media_type, text, markup, retry_flood=retry_flood)
                else:
                    await _send_push_text(bot, user_id, text, markup, retry_flood=retry_flood)
            await campaign_delivered(db, touch_id)
            if assignment:
                await promo_experiment_delivered(db, assignment[0], user_id)
    except (TelegramAPIError, TimeoutError) as exc:
        retry_at = _retry_at(exc)
        delivery_uncertain = isinstance(exc, (TimeoutError, TelegramNetworkError, TelegramServerError))
        if not payload or not delivery_uncertain:
            await discard_marketing_touch(db, touch_id)
        log.debug('Promo push delivery to %s failed: %s', user_id, type(exc).__name__)

        def failed(con):
            if payload and payload[3] and not delivery_uncertain:
                deleted = con.execute(
                    """DELETE FROM promos WHERE code=? AND is_personal=1 AND used=0
                       AND NOT EXISTS (SELECT 1 FROM promo_redemptions WHERE code=promos.code)""",
                    (payload[2],),
                ).rowcount
                if not deleted:
                    con.execute('UPDATE promos SET enabled=0 WHERE code=?', (payload[2],))
            # Keep the generated personal promo code when Telegram timed out because
            # the message may already have been delivered to the user.
            if payload and payload[3] and delivery_uncertain:
                con.execute(
                    """UPDATE users SET promo_push_retry_at=?, promo_push_code=?
                       WHERE user_id=? AND promo_push_retry_at=?""",
                    (retry_at, payload[2], user_id, lease),
                )
            else:
                con.execute(
                    'UPDATE users SET promo_push_retry_at=? WHERE user_id=? AND promo_push_retry_at=?',
                    (retry_at, user_id, lease),
                )

        await db.atomic(failed)
        if isinstance(exc, TelegramRetryAfter):
            return 'flooded'
        return 'failed'

    if payload:
        await db.execute(
            """UPDATE users SET promo_push_sent=1, promo_push_sent_at=?, promo_push_code=?, promo_push_retry_at=NULL
               WHERE user_id=? AND promo_push_retry_at=?""",
            (now(), code, user_id, lease),
        )
        return 'sent'
    await discard_marketing_touch(db, touch_id)
    await db.execute(
        'UPDATE users SET promo_push_retry_at=NULL WHERE user_id=? AND promo_push_retry_at=?',
        (user_id, lease),
    )
    return 'skipped'


async def dispatch_promo_pushes(
    bot, db: Database, shop: Shop, *, max_age_hours: int = 48, limit: int = 20
) -> int:
    """Send configurable post-/start promo push to users with zero purchases."""
    del shop
    cfg = await push_settings(db)
    if cfg.get('promo_push_enabled') != '1':
        return 0
    mode = cfg.get('promo_push_mode') or 'shared'
    shared_code = ''
    if mode == 'shared':
        promo = await resolve_shared_promo(db, cfg.get('promo_push_code', ''))
        if not promo:
            return 0
        shared_code = promo['code']
    delay_min = int_setting(cfg, 'promo_push_delay_min', int(DEFAULT_SETTINGS['promo_push_delay_min']), minimum=1)
    min_age = in_seconds(-delay_min * 60)
    max_age = in_seconds(-delay_min * 60 - max_age_hours * 3600)
    prem_delay_hours = int_setting(cfg, 'promo_push_premium_delay_hours', 24, minimum=1)
    prem_min_age = in_seconds(-prem_delay_hours * 3600)
    prem_max_age = in_seconds(-prem_delay_hours * 3600 - max_age_hours * 3600)
    sent = 0
    async with _lock_for(db):
        rows = await db.read(
            f"""SELECT u.*
               FROM users u
               WHERE {PROMO_PUSH_ELIGIBLE_SQL}
                 AND NOT (COALESCE(u.source_kind,'')!='partner' AND {PROMO_HOLDOUT_SQL}
                          AND NOT EXISTS (SELECT 1 FROM partners p WHERE p.user_id=u.user_id))
                 AND (
                   (COALESCE(u.is_premium, 0) = 0 AND u.first_start_at BETWEEN :max_age AND :min_age)
                   OR
                   (COALESCE(u.is_premium, 0) = 1 AND u.first_start_at BETWEEN :prem_max_age AND :prem_min_age)
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM promo_redemptions pr WHERE pr.code=:shared_code AND pr.user_id=u.user_id
                 )
               ORDER BY u.first_start_at, u.user_id
               LIMIT :limit""",
            {'timestamp': now(), 'max_age': max_age, 'min_age': min_age,
             'prem_max_age': prem_max_age, 'prem_min_age': prem_min_age,
             'shared_code': shared_code, 'limit': limit},
            many=True,
        )
        for user in rows:
            result = await send_promo_push_to_user(bot, db, user, cfg, automatic=True)
            if result == 'flooded':
                break
            if result == 'sent':
                sent += 1
    return sent


async def send_review_push_to_user(
    bot, db: Database, shop: Shop, user: dict, cfg: dict[str, str], *,
    review: dict | None = None, order_mode: str = 'seq', retry_flood: bool = False,
    scheduled: bool = False,
) -> str:
    """Claim a recipient and send an unseen review, recording confirmed media delivery."""
    user_id = user['user_id']
    active_only = review is None
    if review is not None:
        review = await db.read('SELECT * FROM reviews WHERE id=?', (review['id'],))
    else:
        order_clause = 'RANDOM()' if order_mode == 'random' else 'r.sort_order ASC, r.id ASC'
        review = await db.read(
            f"""SELECT r.* FROM reviews r
                WHERE r.active=1
                  AND NOT EXISTS (
                      SELECT 1 FROM user_review_pushes urp
                      WHERE urp.user_id=? AND urp.review_id=r.id
                  )
                ORDER BY {order_clause}
                LIMIT 1""",
            (user_id,),
        )
    if not review:
        return 'skipped'

    review_id = review['id']
    lease = in_seconds(_PUSH_LEASE_SECONDS)
    where = ''
    params = (lease, user_id, now(), review_id, active_only, user_id, review_id)
    if scheduled:
        where = f"""AND u.last_review_push_at IS ?
                     AND {_audience_sql(cfg.get('review_push_audience', 'cold'))}"""
        params += (user['last_review_push_at'],)
    touch_id = await claim_marketing_touch(
        db, user_id, 'review',
        f"""UPDATE users AS u SET review_push_retry_at=?
           WHERE user_id=?
             AND EXISTS (SELECT 1 FROM settings WHERE key='reviews_visible' AND value='1')
             AND (review_push_retry_at IS NULL OR review_push_retry_at<=?)
             AND EXISTS (SELECT 1 FROM reviews WHERE id=? AND (?=0 OR active=1))
             AND NOT EXISTS (SELECT 1 FROM user_review_pushes WHERE user_id=? AND review_id=?)
             {where}""",
        params,
    )
    if touch_id is None:
        return 'skipped'

    visible = await db.setting('reviews_visible')
    if not visible or visible['value'] != '1':
        await discard_marketing_touch(db, touch_id)
        await db.execute(
            'UPDATE users SET review_push_retry_at=NULL WHERE user_id=? AND review_push_retry_at=?',
            (user_id, lease),
        )
        return 'skipped'

    settings = await refresh_push_brand(db, cfg, 'review_push_text')
    caption, markup = await build_review_push(db, shop, user, review, settings=settings)
    try:
        markup = tracked_campaign_markup(touch_id, markup)
        layout = storefront_layout_for(user_id) or await selected_layout(db)
        with storefront_scope(layout, user_id):
            await _send_push_media(
                bot, user_id, review['media_id'], review['media_type'], caption, markup, retry_flood=retry_flood,
            )
        await campaign_delivered(db, touch_id)
    except (TelegramAPIError, TimeoutError) as exc:
        if not isinstance(exc, (TimeoutError, TelegramNetworkError, TelegramServerError)):
            await discard_marketing_touch(db, touch_id)
        log.debug('Review delivery to %s failed: %s', user_id, type(exc).__name__)
        await db.execute(
            'UPDATE users SET review_push_retry_at=? WHERE user_id=? AND review_push_retry_at=?',
            (_retry_at(exc), user_id, lease),
        )
        return 'flooded' if isinstance(exc, TelegramRetryAfter) else 'failed'

    def delivered(con):
        timestamp = now()
        cur = con.execute(
            """UPDATE users SET last_review_push_at=?, review_push_retry_at=NULL
               WHERE user_id=? AND review_push_retry_at=?""",
            (timestamp, user_id, lease),
        )
        if cur.rowcount:
            con.execute(
                """INSERT OR IGNORE INTO user_review_pushes(user_id, review_id, sent_at)
                   SELECT ?, id, ? FROM reviews WHERE id=?""",
                (user_id, timestamp, review_id),
            )
    await db.atomic(delivered)
    return 'sent'


async def dispatch_review_pushes(
    bot, db: Database, shop: Shop, *, max_age_hours: int = 30 * 24, limit: int = 15
) -> int:
    """Send scheduled review-screenshot pushes for conversion and retention."""
    cfg = await push_settings(db)
    if cfg.get('reviews_visible') != '1' or cfg.get('review_push_enabled') != '1':
        return 0
    if not await db.read('SELECT 1 FROM reviews WHERE active=1 LIMIT 1'):
        return 0

    audience = cfg.get('review_push_audience') or 'cold'
    if audience not in AUDIENCE_LABELS:
        audience = 'cold'
    delay_min = int_setting(cfg, 'review_push_delay_min', 120, minimum=1)
    interval_hours = int_setting(cfg, 'review_push_interval_hours', 24, minimum=0)
    max_per_user = int_setting(cfg, 'review_push_max_per_user', 3, minimum=0)
    order_mode = cfg.get('review_push_order') or 'seq'

    first_cutoff = in_seconds(-delay_min * 60)
    max_age = in_seconds(-delay_min * 60 - max_age_hours * 3600)
    repeat_cutoff = in_seconds(-interval_hours * 3600) if interval_hours > 0 else '1970-01-01T00:00:00+00:00'
    audience_where = _audience_sql(audience)
    anchor_expr = (
        "COALESCE((SELECT MAX(COALESCE(o2.paid_at, o2.created_at)) FROM orders o2 "
        "WHERE o2.user_id=u.user_id AND o2.status='paid' AND o2.provider!='admin' "
        "AND o2.refund_requested_at IS NULL), u.first_start_at, u.created_at)"
    )

    sent = 0
    async with _lock_for(db):
        rows = await db.read(
            f"""SELECT u.*
                FROM users u
                WHERE {audience_where}
                  AND (u.review_push_retry_at IS NULL OR u.review_push_retry_at<=?)
                  AND {marketing_ready_sql('u.user_id')}
                  AND (? = 0 OR (SELECT COUNT(*) FROM user_review_pushes urp WHERE urp.user_id=u.user_id) < ?)
                  AND (
                      (u.last_review_push_at IS NULL AND {anchor_expr} BETWEEN ? AND ?)
                      OR (u.last_review_push_at IS NOT NULL AND ? > 0 AND u.last_review_push_at <= ?)
                  )
                  AND EXISTS (
                      SELECT 1 FROM reviews r
                      WHERE r.active=1
                        AND NOT EXISTS (
                            SELECT 1 FROM user_review_pushes urp2
                            WHERE urp2.user_id=u.user_id AND urp2.review_id=r.id
                        )
                  )
                ORDER BY COALESCE(u.last_review_push_at, u.created_at) ASC
                LIMIT ?""",
            (now(), max_per_user, max_per_user, max_age, first_cutoff,
             interval_hours, repeat_cutoff, limit),
            many=True,
        )
        for user in rows:
            result = await send_review_push_to_user(bot, db, shop, user, cfg, order_mode=order_mode, scheduled=True)
            if result == 'flooded':
                break
            if result == 'sent':
                sent += 1
    return sent


async def dispatch_promo_expiry_reminders(
    bot, db: Database, shop: Shop, *, window_seconds: int = 3600, min_age_seconds: int = 1800, limit: int = 15
) -> int:
    """Send a single last-chance reminder in the final hour before a user's personal promo expires."""
    cfg = await push_settings(db)
    if cfg.get('promo_push_enabled') != '1':
        return 0
    now_ts = now()
    exp_cutoff = in_seconds(window_seconds)
    min_sent_at = in_seconds(-min_age_seconds)
    sent = 0
    async with _lock_for(db):
        rows = await db.read(
            f"""SELECT u.user_id, u.last_viewed_tariff_id,
                      p.code, p.discount, p.discount_percent, p.expires_at
               FROM users u
               JOIN promos p ON p.code=u.promo_push_code
               WHERE u.promo_push_sent=1
                 AND u.promo_push_code!=''
                 AND COALESCE(u.promo_expiry_reminder_sent, 0)=0
                 AND u.promo_push_sent_at IS NOT NULL AND u.promo_push_sent_at<=:min_sent_at
                 AND {marketing_ready_sql('u.user_id')}
                 AND (u.promo_push_retry_at IS NULL OR u.promo_push_retry_at<=:timestamp)
                 AND p.is_personal=1 AND p.enabled=1 AND p.used<p.max_uses
                 AND (p.discount>0 OR COALESCE(p.discount_percent, 0)>0)
                 AND p.expires_at IS NOT NULL AND p.expires_at>:timestamp AND p.expires_at<=:exp_cutoff
                 AND {_audience_sql('cold')}
                 AND {_NO_CHECKOUT_IN_PROGRESS}
                 AND NOT EXISTS (
                     SELECT 1 FROM promo_redemptions pr WHERE pr.code=p.code AND pr.user_id=u.user_id
                 )
               ORDER BY p.expires_at ASC, u.user_id
               LIMIT :limit""",
            {'min_sent_at': min_sent_at, 'timestamp': now_ts, 'exp_cutoff': exp_cutoff, 'limit': limit},
            many=True,
        )
        if not rows:
            return 0
        entry = await _find_entry_tariff(shop)
        if not entry:
            return 0
        for row in rows:
            rem = remaining_time_label(row['expires_at'])
            if not rem:
                continue
            touch_id = await claim_marketing_touch(
                db, row['user_id'], 'promo_exp',
                f"""UPDATE users AS u SET promo_expiry_reminder_sent=1
                   WHERE u.user_id=:user_id AND COALESCE(u.promo_expiry_reminder_sent, 0)=0
                     AND {_audience_sql('cold')}
                     AND {_NO_CHECKOUT_IN_PROGRESS}
                     AND u.promo_push_code=:code AND EXISTS (
                        SELECT 1 FROM promos p WHERE p.code=u.promo_push_code
                          AND p.owner_user_id=u.user_id AND p.enabled=1 AND p.used<p.max_uses
                          AND p.expires_at>:timestamp
                          AND NOT EXISTS (SELECT 1 FROM promo_redemptions r
                                WHERE r.code=p.code AND r.user_id=u.user_id)
                     )""",
                {'user_id': row['user_id'], 'code': row['code'], 'timestamp': now()},
            )
            if touch_id is None:
                continue
            code = row['code']
            d_label = promo_discount_label(row)
            viewed = await shop.get_tariff(row['last_viewed_tariff_id']) if row['last_viewed_tariff_id'] else None
            tariff = viewed if tariff_is_available(viewed) else entry
            discounted_rub, _ = price_with_promo(
                tariff['rub'], tariff['stars'], row['discount'], row['discount_percent'],
            )
            buttons = [
                (cb(f'💳 К оплате · {fmt_rub(discounted_rub)} ₽',
                    f"claim_pay:{tariff['id']}:{code}", style='success'),),
                (cb('📂 Открыть каталог со скидкой', f'claim_promo:{code}'),),
            ]
            text = (
                f"⏳ <b>Персональный промокод на {d_label} действует ещё {rem}</b>\n"
                "👇 <b>Открыть тарифы со скидкой:</b>"
            )
            tracked_markup = tracked_campaign_markup(touch_id, kb(*buttons))
            try:
                await _send_push_text(bot, row['user_id'], text, tracked_markup, retry_flood=False)
            except (TelegramAPIError, TimeoutError) as exc:
                if is_permanent_delivery_error(exc):
                    await discard_marketing_touch(db, touch_id)
                    await mark_permanent_delivery_block(db, row['user_id'])
                elif isinstance(exc, TelegramRetryAfter):
                    await discard_marketing_touch(db, touch_id)
                    break
                log.debug('Promo expiry delivery to %s failed: %s', row['user_id'], type(exc).__name__)
                continue
            await campaign_delivered(db, touch_id)
            sent += 1
    return sent


async def dispatch_winback_pushes(
    bot,
    db: Database,
    shop: Shop,
    *,
    min_age_hours: int = 28,
    max_age_days: int = 7,
    ttl_hours: int = 12,
    limit: int = 15,
) -> int:
    """Send a single winback push with 30% discount to non-buying cold leads after 28 hours."""
    cfg = await push_settings(db)
    if (cfg.get('winback_push_enabled') == '0' or cfg.get('promo_push_enabled') != '1'
            or (cfg.get('promo_push_mode') or 'shared') != 'personal'):
        return 0
    wb_pct = 30
    wb_disc = 0

    project_name = cfg.get('project_name') or DEFAULT_PROJECT_NAME
    eligible = f"""
        u.promo_push_sent=1 AND COALESCE(u.winback_push_sent, 0)=0
        AND (u.promo_push_retry_at IS NULL OR u.promo_push_retry_at<=:timestamp)
        AND u.promo_push_sent_at BETWEEN :max_sent_at AND :min_sent_at
        AND {marketing_ready_sql('u.user_id')}
        AND {_audience_sql('cold')}
        AND {_NO_CHECKOUT_IN_PROGRESS}
        AND NOT EXISTS (
            SELECT 1 FROM promos p WHERE p.code=u.promo_push_code AND p.enabled=1 AND p.used<p.max_uses
              AND (p.expires_at IS NULL OR p.expires_at>:timestamp)
        )
    """
    window = {'max_sent_at': in_seconds(-max_age_days * 86400), 'min_sent_at': in_seconds(-min_age_hours * 3600)}
    sent = 0
    async with _lock_for(db):
        timestamp = now()
        if getattr(db, '_winback_retry_at', '') > timestamp:
            return 0
        rows = await db.read(
            f"""SELECT u.user_id, u.last_viewed_tariff_id FROM users u WHERE {eligible}
               ORDER BY u.promo_push_sent_at ASC, u.user_id LIMIT :limit""",
            {**window, 'timestamp': timestamp, 'limit': limit},
            many=True,
        )
        if not rows:
            return 0
        entry = await _find_entry_tariff(shop)
        ultra = _find_ultra_tariff(await shop.catalogs())
        if not entry and not ultra:
            return 0
        for row in rows:
            user_id = row['user_id']
            viewed_tid = row.get('last_viewed_tariff_id')
            viewed = await shop.get_tariff(viewed_tid) if viewed_tid else None
            if not tariff_is_available(viewed):
                viewed = None
            primary = viewed if (viewed and (not ultra or viewed['id'] != ultra['id'])) else entry
            featured = {tariff['id']: tariff for tariff in (primary, ultra) if tariff}
            if not featured:
                continue
            lease = in_seconds(_PUSH_LEASE_SECONDS)
            touch_id = await claim_marketing_touch(
                db, user_id, 'winback',
                f"""UPDATE users AS u SET promo_push_retry_at=:lease
                    WHERE u.user_id=:user_id AND {eligible}""",
                {**window, 'timestamp': now(), 'user_id': user_id, 'lease': lease},
            )
            if touch_id is None:
                continue
            promo = await create_personal_promo(db, user_id, 'WIN', wb_disc, ttl_hours, discount_percent=wb_pct)
            code = promo['code']
            buttons: list[tuple] = []
            price_lines = []
            for tariff in featured.values():
                discounted_rub, _ = price_with_promo(tariff['rub'], tariff['stars'], wb_disc, wb_pct)
                name = button_tariff_name(tariff['title'])
                style = 'success' if tariff is ultra else None
                buttons.append((cb(f"Взять «{name}» за {fmt_rub(discounted_rub)} ₽",
                                   f"claim_pay:{tariff['id']}:{code}", style=style),))
                price_lines.append(
                    f"• {esc(tariff['title'])}: <b>{fmt_rub(discounted_rub)} ₽</b> "
                    f"вместо {fmt_rub(tariff['rub'])} ₽\n"
                )
            buttons.append((cb(f'📂 Открыть весь каталог со скидкой {wb_pct}%', f'claim_promo:{code}'),))
            text = (
                f"👋 <b>Промокод на доступ к {esc(project_name)}</b>\n"
                f"Твой промокод на <b>скидку {wb_pct}%</b> действует {ttl_hours} ч.\n"
                f"{''.join(price_lines)}"
                "👇 <b>Активируй в 1 клик, пока действует скидка:</b>"
            )
            tracked_markup = tracked_campaign_markup(touch_id, kb(*buttons))
            delivered = False
            try:
                await _send_push_text(bot, user_id, text, tracked_markup, retry_flood=False)
                delivered = True
            except (TimeoutError, TelegramNetworkError, TelegramServerError):
                # Telegram may have delivered the message. Keep the code valid and avoid a second send.
                pass
            except TelegramAPIError as exc:
                await discard_marketing_touch(db, touch_id)
                log.debug('Winback push to %s failed: %s', user_id, type(exc).__name__)
                retry_at = _retry_at(exc)

                def defer(con):
                    con.execute(
                        """DELETE FROM promos WHERE code=? AND is_personal=1 AND used=0
                           AND NOT EXISTS (SELECT 1 FROM promo_redemptions WHERE code=promos.code)""",
                        (code,),
                    )
                    con.execute(
                        'UPDATE users SET promo_push_retry_at=? WHERE user_id=? AND promo_push_retry_at=?',
                        (retry_at, user_id, lease),
                    )

                await db.atomic(defer)
                if isinstance(exc, TelegramRetryAfter):
                    db._winback_retry_at = retry_at
                    break
                continue

            await db.execute(
                """UPDATE users SET winback_push_sent=1, promo_push_code=?, promo_expiry_reminder_sent=0,
                   promo_push_retry_at=NULL WHERE user_id=? AND promo_push_retry_at=?""",
                (code, user_id, lease),
            )
            if delivered:
                await campaign_delivered(db, touch_id)
                sent += 1
    return sent
