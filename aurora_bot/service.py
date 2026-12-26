"""Domain service: checkout snapshots, payment state and customer entitlements."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import re
import sqlite3
from time import monotonic, time
import uuid
from urllib.parse import urlsplit

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from .analytics import TOUCH_WINDOW_DAYS, eligible_partner_event_con, is_paying_or_refunded_con, iso_unix, latest_greeting_touch
from .db import BUNDLE_COMPONENT_TARIFF_IDS, DEFAULT_SETTINGS, Database, UPGRADE_FLOOR_RUB, copy_bundle_links, in_seconds, now
from .storefront import INLINE_LAYOUT, LAYOUT_LABELS, LAYOUT_SETTING, POST_LAYOUT, storefront_experiment_for, storefront_layout_for


MAX_DURATION_DAYS = 3650
MAX_CHANNELS = 25
EXTERNAL_INVOICE_TTL_SECONDS = 35 * 60


class ShopError(ValueError):
    pass


class StarsUnavailable(ShopError):
    """No eligible Stars receiver for a new invoice; other providers may still work."""


def channels_of(value: str) -> list[int]:
    result: list[int] = []
    for part in value.replace('\n', ',').split(','):
        if not part.strip():
            continue
        chat_id = int(part.strip())
        if not -(2 ** 52) < chat_id < 0 or chat_id in result:
            raise ShopError('Нужны уникальные отрицательные chat_id закрытых каналов.')
        result.append(chat_id)
    if len(result) > MAX_CHANNELS:
        raise ShopError(f'В одном тарифе допускается до {MAX_CHANNELS} каналов.')
    return result


def telegram_links(value: str) -> list[str]:
    urls = value.split()
    if not 1 <= len(urls) <= MAX_CHANNELS:
        raise ShopError(f'Укажите от 1 до {MAX_CHANNELS} ссылок, по одной на строку.')
    result = []
    for url in urls:
        parsed = urlsplit(url)
        if (len(url) > 160 or parsed.scheme != 'https'
            or parsed.netloc.lower() not in ('t.me', 'telegram.me')
            or parsed.query or parsed.fragment or not re.fullmatch(
                r'/(?:\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+|[A-Za-z][A-Za-z0-9_]{3,31})/?', parsed.path
            )):
            raise ShopError('Нужна ссылка Telegram на канал: https://t.me/+… или https://t.me/имя_канала.')
        canonical = 'https://t.me' + parsed.path.rstrip('/')
        if canonical in result:
            raise ShopError('Уберите повторяющиеся ссылки.')
        result.append(canonical)
    return result


def tariff_delivery(tariff: dict) -> tuple[list[int], list[str]]:
    channels = channels_of(tariff['channel_ids'])
    urls = json.loads(tariff['delivery_urls'])
    if not (channels or urls or tariff.get('allow_no_channel')):
        raise ShopError('Укажите ссылки, ID каналов или выберите продажу без канала.')
    if urls:
        if tariff['duration_days']:
            raise ShopError('Готовые ссылки доступны только для бессрочных товаров.')
        urls = telegram_links('\n'.join(urls))
    return channels, urls


def tariff_is_available(tariff: dict | None) -> bool:
    if not tariff or not tariff['active']:
        return False
    try:
        tariff_delivery(tariff)
    except (ShopError, TypeError, ValueError):
        return False
    return True


def matches_delivery(order, tariff, channels: list[int], urls: list[str]) -> bool:
    return (order['duration_days'] == tariff['duration_days']
            and json.loads(order['channels']) == channels
            and json.loads(order['delivery_urls']) == urls)


_REPLACEABLE_ORDERS = """FROM orders o LEFT JOIN purchases p ON p.order_id=o.id
    WHERE o.tariff_id=? AND o.refund_requested_at IS NULL AND (
        o.status IN ('pending','review','expired') OR
        (o.status='paid' AND p.revoked_by_admin=0 AND (p.expires_at IS NULL OR p.expires_at>?))
    )"""


def _defer_paused_replacements(con, tariff_id, channels, timestamp):
    """Keep the exact replacement for 2328 until the gateway resolves the refund."""
    con.execute("""UPDATE orders SET deferred_channels=? WHERE tariff_id=? AND provider='2328'
        AND refund_requested_at IS NOT NULL AND (status IN ('pending','expired') OR
            (status='paid' AND EXISTS (SELECT 1 FROM purchases p WHERE p.order_id=orders.id
             AND p.revoked_by_admin=0 AND (p.expires_at IS NULL OR p.expires_at>?))))""",
        (json.dumps(channels), tariff_id, timestamp))


def _replace_purchase_channels(con, pid, user_id, channels, timestamp):
    placeholders = ','.join('?' for _ in channels)
    retired = con.execute(
        f"""UPDATE grants SET superseded_at=? WHERE purchase_id=?
            AND chat_id NOT IN ({placeholders}) AND superseded_at IS NULL RETURNING chat_id""",
        (timestamp, pid, *channels),
    ).fetchall()
    con.executemany("""INSERT INTO grants(purchase_id,user_id,chat_id) VALUES(?,?,?)
        ON CONFLICT(purchase_id,chat_id) DO UPDATE SET superseded_at=NULL, state='need_link',
            invite_url='',invite_expires_at=NULL,joined_at=NULL,processing_at=NULL,
            revoke_retry_at=NULL,last_error=''
        WHERE grants.superseded_at IS NOT NULL OR grants.state='expired'""",
        [(pid, user_id, chat_id) for chat_id in channels])
    return {row['chat_id'] for row in retired}


def channel_link_conflicts(con: sqlite3.Connection, chat_id: int, url: str) -> bool:
    return bool(con.execute("""SELECT 1 FROM product_channel_links WHERE url=? AND chat_id!=?
        UNION ALL SELECT 1 FROM tariff_channel_links WHERE url=? AND chat_id!=?
        UNION ALL SELECT 1 FROM corrected_access_links c
            JOIN grants g ON g.id=c.grant_id
            JOIN purchases p ON p.id=g.purchase_id
            JOIN orders o ON o.id=p.order_id
            WHERE c.url=? AND g.chat_id!=?
              AND g.superseded_at IS NULL AND g.state NOT IN ('expired','revoked')
              AND p.revoked_by_admin=0 AND o.status='paid' AND o.refund_requested_at IS NULL
              AND (p.expires_at IS NULL OR p.expires_at>?) LIMIT 1""",
        (url, chat_id, url, chat_id, url, chat_id, now())).fetchone())


def ensure_non_partner_channels(con: sqlite3.Connection, chat_ids: list[int]) -> None:
    """Reject binding partner-owned welcome channels as paid sale channels."""
    for chat_id in chat_ids:
        if con.execute('SELECT 1 FROM welcome_channels WHERE chat_id=? AND partner_id IS NOT NULL',
                       (int(chat_id),)).fetchone():
            raise ShopError('Этот канал закреплён за партнёром. Сначала отвяжите его в разделе «Партнёры».')


def bind_order_channels(con: sqlite3.Connection, order) -> list[int]:
    """Convert previously sold URLs with a known channel into managed access."""
    channels = json.loads(order['channels'])
    if order['delivery_urls'] == '[]':
        return channels
    matched = {row['url']: row['chat_id'] for row in con.execute(
        'SELECT url,chat_id FROM product_channel_links WHERE url IN (SELECT value FROM json_each(?))',
        (order['delivery_urls'],),
    )}
    if matched:
        urls = json.loads(order['delivery_urls'])
        channels = list(dict.fromkeys([*channels, *(matched[url] for url in urls if url in matched)]))
        remaining = [url for url in urls if url not in matched]
        con.execute('UPDATE orders SET channels=?,delivery_urls=? WHERE id=?',
                    (json.dumps(channels), json.dumps(remaining), order['id']))
    return channels


def until(days: int) -> str | None:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec='seconds') if days else None


def parse_date(value: str | None):
    return datetime.fromisoformat(value) if value else None




def scale_stars(rub: int, stars: int, final_rub: int) -> int:
    if rub <= 0 or final_rub >= rub:
        return stars
    scaled = (Decimal(stars) * Decimal(final_rub) / Decimal(rub)).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    return max(1, int(scaled))


def promo_rub_discount(rub: int, discount: int = 0, discount_percent: int = 0) -> int:
    """Return the effective RUB discount for fixed RUB or percentage promos."""
    pct = max(0, min(99, int(discount_percent or 0)))
    if pct > 0:
        return int((Decimal(max(0, rub)) * Decimal(pct) / Decimal(100)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    return max(0, int(discount or 0))


def promo_discount_label(promo: dict | None) -> str:
    """Format promo discount as percentage ('20%') or fixed RUB ('150 ₽')."""
    if not promo:
        return '0 ₽'
    pct = max(0, min(99, int(promo.get('discount_percent') or 0)))
    if pct > 0:
        return f'{pct}%'
    return f"{max(0, int(promo.get('discount') or 0))} ₽"


def promo_has_discount(promo) -> bool:
    """Return True if promo provides a positive fixed RUB or percentage discount."""
    if not promo:
        return False
    keys = promo.keys() if hasattr(promo, 'keys') else promo
    pct = promo['discount_percent'] if 'discount_percent' in keys else 0
    return int(promo['discount'] or 0) > 0 or int(pct or 0) > 0


def price_with_promo(rub: int, stars: int, discount: int = 0, discount_percent: int = 0) -> tuple[int, int]:
    off_rub = promo_rub_discount(rub, discount, discount_percent)
    final_rub = max(1, rub - off_rub)
    if discount_percent > 0:
        off_stars = promo_rub_discount(stars, discount_percent=discount_percent)
        return final_rub, max(1, stars - off_stars)
    return final_rub, scale_stars(rub, stars, final_rub)


def _promo_slot_available(con: sqlite3.Connection, order, timestamp: str, *,
                          switching_to_stars: bool = False,
                          replace_own_external: bool = False) -> bool:
    del switching_to_stars
    code, user_id = order['promo_code'], order['user_id']
    promo = con.execute('SELECT * FROM promos WHERE code=? AND enabled=1', (code,)).fetchone()
    if (not promo or not promo_has_discount(promo)
            or (promo['owner_user_id'] is not None and promo['owner_user_id'] != user_id)
            or (promo['expires_at'] and promo['expires_at'] <= timestamp)
            or con.execute('SELECT 1 FROM promo_redemptions WHERE code=? AND user_id=?', (code, user_id)).fetchone()):
        return False
    if promo['is_personal']:
        return promo['used'] < promo['max_uses']

    # Transfer the caller's own idle external hold when explicitly switching external methods.
    own_replaceable = (" AND NOT (user_id=? AND provider NOT IN ('stars','manual','admin')"
                       " AND (invoice_sending_at IS NULL OR invoice_failure_at IS NOT NULL))"
                       if replace_own_external else '')
    params: list = [code, order['id'], timestamp, timestamp]
    if replace_own_external:
        params.append(user_id)
    holds = con.execute(f"""SELECT DISTINCT user_id FROM orders WHERE promo_code=? AND id!=?
        AND ((provider='stars' AND status IN ('pending','expired') AND checkout_id!='')
            OR (provider='manual' AND status='review')
            OR (provider='manual' AND status='pending' AND expires_at>?)
            OR (provider NOT IN ('stars','manual','admin') AND expires_at>? AND status IN ('pending','expired')
                AND (external_id!='' OR payment_url!='' OR invoice_sending_at IS NOT NULL)))
        {own_replaceable}""",
        params).fetchall()
    return all(hold['user_id'] != user_id for hold in holds) and promo['used'] + len(holds) < promo['max_uses']


def _is_paying_user_con(con: sqlite3.Connection, user_id: int) -> bool:
    return bool(con.execute(
        """SELECT 1 FROM orders
           WHERE user_id=? AND status='paid' AND provider!='admin' AND refund_requested_at IS NULL
           LIMIT 1""",
        (user_id,),
    ).fetchone())


def _user_ltv_con(con: sqlite3.Connection, user_id: int) -> int:
    row = con.execute(
        """SELECT COALESCE(SUM(amount_rub), 0) FROM orders
           WHERE user_id=? AND status='paid' AND provider!='admin' AND refund_requested_at IS NULL""",
        (user_id,),
    ).fetchone()
    return int(row[0] or 0)


def _upgrade_credit_con(con: sqlite3.Connection, user_id: int) -> int:
    row = con.execute(
        """SELECT COALESCE(SUM(o.amount_rub), 0) FROM orders o
           WHERE o.user_id=? AND o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL
             AND o.order_kind IN ('tariff', 'upgrade', 'micro_offer')
             AND NOT EXISTS (SELECT 1 FROM purchases p WHERE p.order_id=o.id AND p.revoked_by_admin=1)""",
        (user_id,),
    ).fetchone()
    return int(row[0] or 0)


def tariff_tier_kind(title: str = '', tier: str = '') -> str:
    """Resolve normalized flagship tier ('diamond', 'ultra', or '') from explicit flag or title fallback."""
    explicit = (tier or '').strip().lower()
    if explicit == 'regular':
        return ''
    if explicit in ('diamond', 'ultra'):
        return explicit
    title_up = (title or '').upper()
    if 'DIAMOND' in title_up or 'VIP MAX' in title_up:
        return 'diamond'
    if 'ULTRA' in title_up or 'ВСЕ СРАЗУ' in title_up.replace('Ё', 'Е'):
        return 'ultra'
    return ''


_UPGRADE_SETTINGS_SQL = "SELECT key,value FROM settings WHERE key IN ('upgrade_enabled','upgrade_fixed_rub','upgrade_credit_pct')"


def _parse_upgrade_config(rows) -> tuple[bool, int, int]:
    settings = {row['key']: row['value'] for row in rows}
    value = settings.get('upgrade_fixed_rub', '0')
    fixed_rub = int(value) if re.fullmatch(r'[0-9]{1,7}', value) else 0
    raw_pct = settings.get('upgrade_credit_pct', '100')
    credit_pct = int(raw_pct) if re.fullmatch(r'[0-9]{1,3}', raw_pct) and 1 <= int(raw_pct) <= 100 else 100
    return settings.get('upgrade_enabled', '1') == '1', fixed_rub, credit_pct


def _parse_upgrade_settings(rows) -> tuple[bool, int]:
    enabled, fixed_rub, _ = _parse_upgrade_config(rows)
    return enabled, fixed_rub


async def upgrade_settings(db: Database) -> tuple[bool, int]:
    return _parse_upgrade_settings(await db.read(_UPGRADE_SETTINGS_SQL, many=True))


async def upgrade_config(db: Database) -> tuple[bool, int, int]:
    """Return (upgrade_enabled, upgrade_fixed_rub, upgrade_credit_pct)."""
    return _parse_upgrade_config(await db.read(_UPGRADE_SETTINGS_SQL, many=True))


def _upgrade_offers_con(con: sqlite3.Connection, user_id: int) -> list[dict]:
    enabled, fixed_rub, credit_pct = _parse_upgrade_config(con.execute(_UPGRADE_SETTINGS_SQL))
    if not enabled:
        return []
    credit = _upgrade_credit_con(con, user_id)
    if credit <= 0:
        return []
    applied_credit = (credit * credit_pct + 50) // 100 if credit_pct < 100 else credit
    unlimited_rows = con.execute(
        """SELECT p.title, p.revoked_by_admin,
                  COALESCE(t.tier, '') AS tier,
                  COALESCE(t.rub, o.amount_rub, 0) AS tier_rub
           FROM purchases p
           JOIN orders o ON o.id=p.order_id
           LEFT JOIN tariffs t ON t.id=p.tariff_id
           WHERE p.user_id=? AND o.status='paid' AND o.refund_requested_at IS NULL
             AND p.expires_at IS NULL""",
        (user_id,),
    ).fetchall()
    owned_tiers = {tariff_tier_kind(row['title'], row['tier']) for row in unlimited_rows}
    if 'diamond' in owned_tiers:
        return []
    owns_ultra = 'ultra' in owned_tiers
    max_owned_unlimited_rub = max(
        (row['tier_rub'] for row in unlimited_rows if not row['revoked_by_admin']),
        default=0,
    )

    candidates = con.execute(
        """SELECT * FROM tariffs
           WHERE active=1 AND duration_days=0 AND (channel_ids!='' OR delivery_urls!='[]')
           ORDER BY rub ASC, stars ASC, id ASC"""
    ).fetchall()
    offers: list[dict] = []
    for row in candidates:
        if max_owned_unlimited_rub >= row['rub']:
            continue
        tier_kind = tariff_tier_kind(row['title'], row['tier'] if 'tier' in row.keys() else '')
        if tier_kind == 'diamond':
            kind = 'DIAMOND'
        elif tier_kind == 'ultra':
            if owns_ultra:
                continue
            kind = 'ULTRA'
        else:
            continue
        fixed_price = kind == 'ULTRA' and fixed_rub > 0
        upgraded_rub = fixed_rub if fixed_price else max(UPGRADE_FLOOR_RUB, row['rub'] - applied_credit)
        if upgraded_rub >= row['rub']:
            continue
        upgraded_stars = scale_stars(row['rub'], row['stars'], upgraded_rub)
        offers.append({
            'tariff': dict(row),
            'kind': kind,
            'rub': upgraded_rub,
            'stars': upgraded_stars,
            'credit_rub': applied_credit,
            'saved_rub': row['rub'] - upgraded_rub,
            'fixed_price': fixed_price,
        })
    return offers


def _upgrade_order_is_current(con: sqlite3.Connection, order) -> bool:
    return any(
        offer['tariff']['id'] == order['tariff_id']
        and offer['rub'] == order['amount_rub'] and offer['stars'] == order['amount_stars']
        for offer in _upgrade_offers_con(con, order['user_id'])
    )


RENEWAL_WINDOW_SECONDS = 3600
ALREADY_PURCHASED = 'Вы уже приобрели этот товар.'
PAYMENT_IN_PROGRESS = 'По этому товару уже есть счёт в обработке. Дождитесь результата и откройте товар снова.'

_ACTIVE_PRODUCT = """FROM purchases p JOIN orders o ON o.id=p.order_id
    WHERE p.user_id=? AND p.tariff_id=? AND p.revoked_by_admin=0
      AND o.status='paid' AND (p.expires_at IS NULL OR p.expires_at>?)"""


def _product_block(con: sqlite3.Connection, user_id: int, tariff_id: int, timestamp: str) -> str:
    row = con.execute(
        'SELECT p.expires_at ' + _ACTIVE_PRODUCT + ' ORDER BY p.expires_at IS NOT NULL, p.expires_at DESC LIMIT 1',
        (user_id, tariff_id, timestamp),
    ).fetchone()
    if row and (row['expires_at'] is None or row['expires_at'] > in_seconds(RENEWAL_WINDOW_SECONDS)):
        return ALREADY_PURCHASED
    return ''


def _payment_in_progress(con: sqlite3.Connection, order, timestamp: str) -> bool:
    return bool(con.execute("""SELECT 1 FROM orders
        WHERE user_id=? AND tariff_id=? AND id!=? AND provider!='admin'
          AND (status='review' OR (status IN ('pending','expired') AND (
               (provider='stars' AND checkout_id!='' AND checkout_until>?)
               OR (provider NOT IN ('stars','manual') AND expires_at>?
                   AND invoice_sending_at IS NOT NULL AND invoice_failure_at IS NULL))))
        LIMIT 1""", (order['user_id'], order['tariff_id'], order['id'], timestamp, timestamp)).fetchone())


MICRO_NO_PURCHASE = "NOT EXISTS (SELECT 1 FROM orders paid WHERE paid.user_id=u.user_id AND paid.status IN ('paid','refunded','review'))"
_MICRO_OFFER_SQL = f"""SELECT m.* FROM micro_offers m JOIN users u ON u.user_id=m.user_id
    JOIN tariffs t ON t.id=m.tariff_id AND t.micro_offer=1
    WHERE m.user_id=? AND m.touch_id=? AND m.expires_at>? AND {MICRO_NO_PURCHASE}
      AND EXISTS (SELECT 1 FROM settings WHERE key='micro_offer_enabled' AND value='1')"""


def _micro_offer_for_order(con: sqlite3.Connection, order, timestamp: str):
    attribution = con.execute('SELECT touch_id FROM campaign_orders WHERE order_id=?', (order['id'],)).fetchone()
    return (con.execute(_MICRO_OFFER_SQL, (order['user_id'], attribution['touch_id'], timestamp)).fetchone()
            if attribution else None)


def _resolve_order_partner_con(con: sqlite3.Connection, user_id: int, event_id: str | None, timestamp: str) -> int | None:
    user = con.execute('SELECT first_start_at,source_kind,source_partner_id,source_locked_until FROM users WHERE user_id=?',
                       (user_id,)).fetchone()
    if user and user['source_kind'] == 'partner' and user['source_partner_id'] and (user['source_locked_until'] or '') > timestamp:
        active = con.execute("SELECT 1 FROM partners WHERE user_id=? AND status='active'",
                             (user['source_partner_id'],)).fetchone()
        return user['source_partner_id'] if active else None
    if user and user['source_kind'] == 'owner' and (user['source_locked_until'] or '') > timestamp:
        return None
    if is_paying_or_refunded_con(con, user_id):
        return None
    if event_id:
        partner_id = eligible_partner_event_con(con, user_id, event_id, user['first_start_at'] if user else None)
        if partner_id is not None:
            con.execute(
                "UPDATE users SET source_kind='partner', source_partner_id=?, source_locked_until=? WHERE user_id=?",
                (partner_id, in_seconds(TOUCH_WINDOW_DAYS * 86400), user_id),
            )
            return partner_id
    return None


def _has_linked_stars_receivers_con(con: sqlite3.Connection) -> bool:
    # Archived receivers retain history but are no longer linked for sales.
    return bool(con.execute("SELECT 1 FROM stars_receivers WHERE status!='archived' LIMIT 1").fetchone())


def _current_stars_mode_con(con: sqlite3.Connection) -> str:
    if not _has_linked_stars_receivers_con(con):
        return 'main'
    row = con.execute("SELECT value FROM settings WHERE key='stars_routing_mode'").fetchone()
    mode = (row['value'] if row else '') or 'main'
    # Legacy main mode must not send new orders to the storefront while a receiver is linked.
    return mode if mode in ('single', 'round_robin') else 'single'


def _is_unroutable_stars_draft(con, existing, active_mode: str) -> bool:
    """Re-route only unused drafts; do not migrate issued or uncertain invoices."""
    keys=existing.keys()
    bot_id=int(existing['payment_bot_id'] or 0) if 'payment_bot_id' in keys else 0
    if (existing['payment_url'] or existing['invoice_sent_at'] or existing['invoice_sending_at']
            or existing['checkout_id'] or existing['invoice_failure_kind']=='uncertain'):
        return False
    if bot_id==0:
        return active_mode!='main'
    if active_mode=='main':
        return True
    rec=con.execute("SELECT status,configured,rr_enabled FROM stars_receivers WHERE bot_id=?",(bot_id,)).fetchone()
    if not rec or rec['status']!='active' or not rec['configured']:
        return True
    if active_mode=='round_robin':
        return not rec['rr_enabled']
    selected=con.execute("SELECT value FROM settings WHERE key='stars_selected_bot_id'").fetchone()
    return not selected or selected['value']!=str(bot_id)


def _receiver_cap_fits_con(con: sqlite3.Connection, receiver, add_stars: int, timestamp: str) -> bool:
    cap_stars = int(receiver['daily_cap_stars'] or 0)
    cap_count = int(receiver['daily_cap_count'] or 0)
    if cap_stars <= 0 and cap_count <= 0:
        return True
    day_start = timestamp[:10] + 'T00:00:00+00:00'
    cap_mode = receiver['daily_cap_mode'] or 'issued'
    if cap_mode == 'paid':
        paid_clause = "(status='paid' AND refund_requested_at IS NULL AND paid_at>=?)"
    else:
        paid_clause = "(status='paid' AND refund_requested_at IS NULL AND created_at>=?)"
    row = con.execute(
        f"""SELECT COUNT(*) AS cnt, COALESCE(SUM(amount_stars), 0) AS stars_sum
            FROM orders
            WHERE provider='stars' AND payment_bot_id=?
              AND (
                  {paid_clause}
                  OR (status='pending' AND expires_at>? AND created_at>=?)
                  OR (status='expired' AND checkout_id!='' AND checkout_until>?)
              )""",
        (int(receiver['bot_id']), day_start, timestamp, day_start, timestamp),
    ).fetchone()
    used_cnt = int(row['cnt'] or 0)
    used_stars = int(row['stars_sum'] or 0)
    if cap_count > 0 and used_cnt + 1 > cap_count:
        return False
    if cap_stars > 0 and used_stars + int(add_stars) > cap_stars:
        return False
    return True


def _select_stars_receiver_con(con: sqlite3.Connection, amount_stars: int, timestamp: str) -> int:
    rows = con.execute(
        "SELECT key, value FROM settings WHERE key IN "
        "('stars_routing_mode', 'stars_selected_bot_id', 'stars_rr_last_bot_id', 'stars_allow_main_fallback')"
    ).fetchall()
    cfg = {r['key']: r['value'] for r in rows}
    mode = _current_stars_mode_con(con)
    if mode == 'main':
        return 0
    if mode == 'single':
        try:
            selected_id = int(cfg.get('stars_selected_bot_id') or 0)
        except (TypeError, ValueError):
            selected_id = 0
        if selected_id > 0:
            rec = con.execute(
                "SELECT * FROM stars_receivers WHERE bot_id=? AND status='active' AND configured=1",
                (selected_id,),
            ).fetchone()
            if rec and _receiver_cap_fits_con(con, rec, amount_stars, timestamp):
                return selected_id
        raise StarsUnavailable('Приём Telegram Stars временно недоступен. Попробуй позже или напиши в поддержку.')

    # Round-robin across active, configured receivers opted into the RR pool.
    candidates = con.execute(
        "SELECT * FROM stars_receivers WHERE status='active' AND configured=1 AND rr_enabled=1 ORDER BY bot_id ASC"
    ).fetchall()
    if candidates:
        try:
            last_id = int(cfg.get('stars_rr_last_bot_id') or 0)
        except (TypeError, ValueError):
            last_id = 0
        ordered = [r for r in candidates if r['bot_id'] > last_id] + [r for r in candidates if r['bot_id'] <= last_id]
        for rec in ordered:
            if _receiver_cap_fits_con(con, rec, amount_stars, timestamp):
                chosen = int(rec['bot_id'])
                con.execute(
                    "INSERT INTO settings(key,value) VALUES('stars_rr_last_bot_id',?) "
                    'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    (str(chosen),),
                )
                return chosen
    raise StarsUnavailable('Нет доступной кассы Telegram Stars в пределах дневного лимита. Попробуй позже или напиши в поддержку.')


def _insert_order_con(con: sqlite3.Connection, *, order_id: str, user_id: int, tariff_id: int | None,
                      title: str, rub: int, stars: int, days: int, channels: list[int], urls: list[str],
                      promo_code: str, provider: str, order_kind: str = 'tariff') -> dict:
    timestamp = now()
    expiry = in_seconds(35 * 60)
    payment_bot_id = _select_stars_receiver_con(con, stars, timestamp) if provider == 'stars' else 0
    attribution = latest_greeting_touch(con, user_id) if provider != 'admin' else None
    event_id = attribution['id'] if attribution else None
    partner_id = _resolve_order_partner_con(con, user_id, event_id, timestamp) if provider != 'admin' else None
    layout = storefront_layout_for(user_id) if provider != 'admin' else POST_LAYOUT
    if layout is None:
        saved = con.execute('SELECT value FROM settings WHERE key=?', (LAYOUT_SETTING,)).fetchone()
        layout = saved['value'] if saved and saved['value'] in LAYOUT_LABELS else INLINE_LAYOUT
    con.execute(
        '''INSERT INTO orders(id,user_id,tariff_id,title,amount_rub,amount_stars,
           duration_days,channels,promo_code,provider,created_at,expires_at,delivery_urls,
           greeting_event_id,order_kind,partner_id,storefront_layout,storefront_experiment_id,
           payment_bot_id,is_test)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,
                  COALESCE((SELECT is_test FROM users WHERE user_id=?), 0))''',
        (order_id, user_id, tariff_id, title, rub, stars, days, json.dumps(channels), promo_code,
         provider, timestamp, expiry, json.dumps(urls), event_id, order_kind, partner_id, layout,
         storefront_experiment_for(user_id) if provider != 'admin' and partner_id is None else None,
         payment_bot_id, user_id),
    )
    return dict(con.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone())


class Shop:
    def __init__(self, db: Database):
        self.db = db
        self.entitlement_lock = asyncio.Lock()
        self.delivery_lock = asyncio.Lock()
        self.external_providers = {'cryptopay', '2328'}
        self.retryable_invoice_providers = {'2328'}

    async def catalogs(self):
        return await self.db.read('SELECT * FROM tariffs WHERE active=1 ORDER BY rub ASC, stars ASC, id ASC', many=True)

    async def get_tariff(self, tariff_id: int):
        return await self.db.read('SELECT * FROM tariffs WHERE id=?', (tariff_id,))

    async def replace_tariff_delivery(self, tariff: dict, chat_id: int, *,
                                      shared_url: str, actor: int, channel_title: str = '',
                                      verified_rights: bool = False) -> tuple[int, int]:
        """Use one new channel for this product, its active purchases, and outstanding orders."""
        tid = tariff['id']

        def replace(con):
            current = con.execute('SELECT * FROM tariffs WHERE id=?', (tid,)).fetchone()
            if not current or any(current[key] != tariff[key] for key in ('channel_ids', 'delivery_urls', 'duration_days',
                                                                         'allow_no_channel')):
                raise ShopError('Выдача товара уже изменилась. Откройте замену заново.')
            ensure_non_partner_channels(con, [chat_id])
            if channel_link_conflicts(con, chat_id, shared_url):
                raise ShopError('Эта ссылка закреплена за другим каналом. Пришлите новую ссылку из нужного канала.')

            timestamp = now()
            original_channels = set(channels_of(current['channel_ids']))
            previous_channels = original_channels.copy()
            is_bundle = tid == 5 and current['tier'] == 'ultra'
            bundle_included: list[int] = []
            target_channels = [chat_id]
            if is_bundle:
                comp_placeholders = ','.join('?' for _ in BUNDLE_COMPONENT_TARIFF_IDS)
                comp_rows = con.execute(
                    f"""SELECT id, channel_ids FROM tariffs
                         WHERE id IN ({comp_placeholders}) AND delivery_urls='[]' ORDER BY id""",
                    BUNDLE_COMPONENT_TARIFF_IDS,
                ).fetchall()
                bundle_included = list(dict.fromkeys(
                    cid for comp in comp_rows for cid in channels_of(comp['channel_ids']) if cid != chat_id
                ))
                candidate_channels = [chat_id, *bundle_included]
                if len(candidate_channels) > MAX_CHANNELS:
                    raise ShopError(f'В комплекте будет больше {MAX_CHANNELS} каналов. Замена отменена.')
                ensure_non_partner_channels(con, bundle_included)
                target_channels = candidate_channels

            orders = con.execute(f"""SELECT o.id,o.channels,p.id AS purchase_id,p.user_id
                {_REPLACEABLE_ORDERS}""", (tid, timestamp)).fetchall()
            con.execute("UPDATE tariffs SET channel_ids=?,delivery_urls='[]',allow_no_channel=0 WHERE id=?",
                        (','.join(map(str, target_channels)), tid))
            con.execute("""INSERT INTO tariff_channel_links(tariff_id,chat_id,url) VALUES(?,?,?)
                ON CONFLICT(tariff_id,chat_id) DO UPDATE SET url=excluded.url,retired_at=NULL""",
                (tid, chat_id, shared_url))
            if is_bundle:
                copy_bundle_links(con, comp_rows, bundle_included, reactivate=True)
            if verified_rights:
                rights_at = int(time())
                con.execute("""INSERT INTO welcome_channels(chat_id,title,is_admin,can_invite,rights_at)
                    VALUES(?,?,1,1,?)
                    ON CONFLICT(chat_id) DO UPDATE SET
                        title=COALESCE(NULLIF(excluded.title,''),welcome_channels.title),
                        is_admin=1,can_invite=1,
                        rights_at=MAX(COALESCE(welcome_channels.rights_at,0),excluded.rights_at)""",
                    (chat_id, channel_title, rights_at))
            elif channel_title:
                con.execute("""INSERT INTO welcome_channels(chat_id,title) VALUES(?,?)
                    ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title""", (chat_id, channel_title))
            # Discard stale individual overrides for this product's new entry.
            con.execute("""DELETE FROM corrected_access_links WHERE grant_id IN
                (SELECT g.id FROM grants g JOIN purchases p ON p.id=g.purchase_id
                 WHERE g.chat_id=? AND p.tariff_id=?)""", (chat_id, tid))

            active = 0
            keep_set = set(target_channels)
            order_channels = json.dumps(target_channels)
            for order in orders:
                previous_channels.update(cid for cid in json.loads(order['channels']) if type(cid) is int and cid < 0)
                con.execute("UPDATE orders SET channels=?,delivery_urls='[]' WHERE id=?", (order_channels, order['id']))
                pid = order['purchase_id']
                if pid is None:
                    continue
                active += 1
                previous_channels.update(_replace_purchase_channels(
                    con, pid, order['user_id'], target_channels, timestamp))
            _defer_paused_replacements(con, tid, target_channels, timestamp)

            # Retired chats still have to use the paid-channel join check, even without existing grants.
            previous_channels.difference_update(keep_set)
            con.executemany("""INSERT INTO tariff_channel_links(tariff_id,chat_id,retired_at) VALUES(?,?,?)
                ON CONFLICT(tariff_id,chat_id) DO UPDATE SET url=NULL,
                    retired_at=COALESCE(tariff_channel_links.retired_at,excluded.retired_at)""",
                [(tid, previous, timestamp) for previous in sorted(previous_channels)])

            con.execute("""UPDATE micro_offers SET terms=json_set(terms,'$.channel_ids',?,'$.delivery_urls','[]')
                WHERE tariff_id=? AND expires_at>?""", (','.join(map(str, target_channels)), tid, timestamp))

            # Keep the seeded bundle (#5) synchronized when a component tariff (#1..#4) rotates its channel.
            if tid in BUNDLE_COMPONENT_TARIFF_IDS:
                bundle = con.execute(
                    "SELECT * FROM tariffs WHERE id=5 AND tier='ultra' AND delivery_urls='[]'"
                ).fetchone()
                if bundle and bundle['channel_ids']:
                    bundle_channels = channels_of(bundle['channel_ids'])
                    other_ids = tuple(cid for cid in BUNDLE_COMPONENT_TARIFF_IDS if cid != tid)
                    other_ph = ','.join('?' for _ in other_ids)
                    other_comp_channels: set[int] = set()
                    for row in con.execute(
                        f'SELECT channel_ids FROM tariffs WHERE id IN ({other_ph})',
                        other_ids,
                    ).fetchall():
                        other_comp_channels.update(channels_of(row['channel_ids']))
                    removed_for_bundle = (previous_channels - other_comp_channels) - {chat_id}
                    # Two products can share the same old channel. Keep it for
                    # the other product and still add the replacement to the bundle.
                    bundle_uses_component = bool((original_channels | removed_for_bundle).intersection(bundle_channels)
                                                 or chat_id in bundle_channels)
                    if bundle_uses_component:
                        new_bundle_channels = [ch for ch in bundle_channels if ch not in removed_for_bundle]
                        if chat_id not in new_bundle_channels:
                            new_bundle_channels.append(chat_id)
                        if len(new_bundle_channels) > MAX_CHANNELS:
                            raise ShopError(f'В комплекте будет больше {MAX_CHANNELS} каналов. Замена отменена.')
                        con.execute(
                            "UPDATE tariffs SET channel_ids=? WHERE id=5",
                            (','.join(map(str, new_bundle_channels)),),
                        )
                        con.execute(
                            """INSERT INTO tariff_channel_links(tariff_id,chat_id,url) VALUES(5,?,?)
                               ON CONFLICT(tariff_id,chat_id) DO UPDATE SET url=excluded.url,retired_at=NULL""",
                            (chat_id, shared_url),
                        )
                        if removed_for_bundle:
                            con.executemany(
                                """INSERT INTO tariff_channel_links(tariff_id,chat_id,retired_at) VALUES(5,?,?)
                                   ON CONFLICT(tariff_id,chat_id) DO UPDATE SET url=NULL,
                                       retired_at=COALESCE(tariff_channel_links.retired_at,excluded.retired_at)""",
                                [(old_ch, timestamp) for old_ch in sorted(removed_for_bundle)],
                            )
                        con.execute(
                            """DELETE FROM corrected_access_links WHERE grant_id IN
                               (SELECT g.id FROM grants g JOIN purchases p ON p.id=g.purchase_id
                                WHERE g.chat_id=? AND p.tariff_id=5)""",
                            (chat_id,),
                        )
                        _defer_paused_replacements(con, 5, new_bundle_channels, timestamp)
                        bundle_orders = con.execute(
                            f"""SELECT o.id,o.channels,p.id AS purchase_id,p.user_id
                                {_REPLACEABLE_ORDERS}""",
                            (5, timestamp),
                        ).fetchall()
                        for b_order in bundle_orders:
                            b_cur = json.loads(b_order['channels']) if b_order['channels'] else []
                            b_next = [ch for ch in b_cur if ch not in removed_for_bundle]
                            if chat_id not in b_next:
                                b_next.append(chat_id)
                            if b_next != b_cur:
                                con.execute(
                                    'UPDATE orders SET channels=? WHERE id=?',
                                    (json.dumps(b_next), b_order['id']),
                                )
                            b_pid = b_order['purchase_id']
                            if b_pid is None:
                                continue
                            if removed_for_bundle:
                                rm_ph = ','.join('?' for _ in removed_for_bundle)
                                con.execute(
                                    f"""UPDATE grants SET superseded_at=? WHERE purchase_id=?
                                        AND chat_id IN ({rm_ph}) AND superseded_at IS NULL""",
                                    (timestamp, b_pid, *sorted(removed_for_bundle)),
                                )
                            con.execute(
                                """INSERT INTO grants(purchase_id,user_id,chat_id) VALUES(?,?,?)
                                   ON CONFLICT(purchase_id,chat_id) DO UPDATE SET superseded_at=NULL, state='need_link',
                                       invite_url='',invite_expires_at=NULL,joined_at=NULL,processing_at=NULL,
                                       revoke_retry_at=NULL,last_error=''
                                   WHERE grants.superseded_at IS NOT NULL OR grants.state='expired'""",
                                (b_pid, b_order['user_id'], chat_id),
                            )

            con.execute('INSERT INTO audit(actor,action,subject,created_at) VALUES(?,?,?,?)',
                        (actor, 'tariff_delivery_replaced', f'{tid}:active={active}:open={len(orders)-active}', timestamp))
            return active, len(orders) - active

        async with self.delivery_lock, self.entitlement_lock:
            return await self.db.atomic(replace)

    async def ultra_separate_price(self, tariff: dict) -> int | None:
        ids = BUNDLE_COMPONENT_TARIFF_IDS
        if tariff.get('tier') != 'ultra' or tariff['id'] in ids:
            return None
        placeholders = ','.join('?' for _ in ids)
        parts = await self.db.read(f'SELECT * FROM tariffs WHERE id IN ({placeholders})', ids, many=True)
        if len(parts) == len(ids) and all(tariff_is_available(part) for part in parts):
            return sum(part['rub'] for part in parts)
        return None

    async def profile(self, user_id: int):
        return await self.db.read('SELECT * FROM users WHERE user_id=?', (user_id,))

    async def tariff_buyers_count(self, tariff_id: int) -> int:
        row = await self.db.read("""SELECT COUNT(DISTINCT user_id) AS c FROM orders
            WHERE tariff_id=? AND status='paid' AND provider!='admin'""", (tariff_id,))
        return row['c']

    async def activate_promo(self, user_id: int, code: str):
        code = code.strip().upper()
        def txn(con):
            promo = con.execute('SELECT * FROM promos WHERE code=? AND enabled=1 AND used<max_uses', (code,)).fetchone()
            if not promo:
                raise ShopError('Код не найден или лимит исчерпан.')
            if not promo_has_discount(promo):
                raise ShopError('Этот промокод не даёт скидку и больше не действует.')
            if promo['owner_user_id'] is not None and promo['owner_user_id'] != user_id:
                raise ShopError('Этот промокод персональный и закреплён за другим пользователем.')
            if promo['expires_at'] and promo['expires_at'] <= now():
                raise ShopError('Срок действия этого промокода истёк.')
            redeemed = con.execute('SELECT 1 FROM promo_redemptions WHERE code=? AND user_id=?', (code, user_id)).fetchone()
            if redeemed:
                raise ShopError('Этот промокод уже использован.')
            con.execute('UPDATE users SET active_promo=? WHERE user_id=?', (code, user_id))
            return dict(promo)
        return await self.db.atomic(txn)

    async def user_promo(self, user_id: int) -> dict | None:
        user = await self.profile(user_id)
        if not user or not user['active_promo']:
            return None
        promo = await self.db.read('SELECT * FROM promos WHERE code=?', (user['active_promo'],))
        if (promo and promo['enabled'] and promo['used'] < promo['max_uses']
                and promo_has_discount(promo)
                and (promo['owner_user_id'] is None or promo['owner_user_id'] == user_id)
                and (not promo['expires_at'] or promo['expires_at'] > now())):
            if not await self.db.read('SELECT 1 FROM promo_redemptions WHERE code=? AND user_id=?', (promo['code'], user_id)):
                return promo
        return None

    async def user_price(self, user_id: int, tariff: dict):
        promo = await self.user_promo(user_id)
        discount = promo['discount'] if promo else 0
        discount_percent = int(promo.get('discount_percent') or 0) if promo else 0
        has_discount = bool(discount > 0 or discount_percent > 0)
        return (
            *price_with_promo(tariff['rub'], tariff['stars'], discount, discount_percent),
            promo['code'] if has_discount else '',
        )

    async def is_paying_user(self, user_id: int) -> bool:
        return await self.db.atomic(lambda con: _is_paying_user_con(con, user_id))

    async def user_ltv(self, user_id: int) -> int:
        return await self.db.atomic(lambda con: _user_ltv_con(con, user_id))

    async def upgrade_offers(self, user_id: int) -> list[dict]:
        return await self.db.atomic(lambda con: _upgrade_offers_con(con, user_id))

    async def purchase_block(self, user_id: int, tariff_id: int) -> str:
        row = await self.db.read(
            'SELECT p.expires_at ' + _ACTIVE_PRODUCT + ' ORDER BY p.expires_at IS NOT NULL, p.expires_at DESC LIMIT 1',
            (user_id, tariff_id, now()),
        )
        if row and (row['expires_at'] is None or row['expires_at'] > in_seconds(RENEWAL_WINDOW_SECONDS)):
            return ALREADY_PURCHASED
        return ''

    async def create_micro_order(self, user_id: int, touch_id: int, provider: str) -> dict:
        if provider not in ('stars', 'cryptopay') or (provider != 'stars' and provider not in self.external_providers):
            raise ShopError('Этот способ оплаты недоступен.')

        def txn(con):
            timestamp = now()
            offer = con.execute(_MICRO_OFFER_SQL, (user_id, touch_id, timestamp)).fetchone()
            if not offer:
                raise ShopError('Персональное предложение недоступно или уже закончилось.')
            tariff = json.loads(offer['terms'])
            channels, urls = tariff_delivery(tariff)
            con.execute('UPDATE campaign_touches SET clicked_at=?,sent_at=COALESCE(sent_at,prepared_at) WHERE id=?',
                        (timestamp, touch_id))
            existing = con.execute("""SELECT o.* FROM orders o JOIN campaign_orders c ON c.order_id=o.id
                WHERE c.touch_id=? AND o.provider=? AND o.status='pending' AND o.expires_at>?
                  AND o.refund_requested_at IS NULL AND (o.checkout_id='' OR o.checkout_until>?)
                ORDER BY o.created_at DESC,o.rowid DESC LIMIT 1""", (touch_id, provider, timestamp, timestamp)).fetchone()
            if existing:
                if provider == 'stars' and _is_unroutable_stars_draft(con, existing, _current_stars_mode_con(con)):
                    con.execute("UPDATE orders SET status='expired' WHERE id=? AND status='pending' AND checkout_id=''",
                                (existing['id'],))
                else:
                    return dict(existing)
            order = _insert_order_con(
                con, order_id=uuid.uuid4().hex, user_id=user_id, tariff_id=offer['tariff_id'], title=tariff['title'],
                rub=tariff['rub'], stars=tariff['stars'], days=tariff['duration_days'], channels=channels, urls=urls,
                promo_code='', provider=provider, order_kind='micro_offer',
            )
            expiry = min(order['expires_at'], offer['expires_at'])
            con.execute('UPDATE orders SET expires_at=? WHERE id=?', (expiry, order['id']))
            con.execute('INSERT INTO campaign_orders(order_id,touch_id,clicked_at) VALUES(?,?,?)',
                        (order['id'], touch_id, timestamp))
            return {**order, 'expires_at': expiry}

        return await self.db.atomic(txn)

    async def create_order(self, user_id: int, tariff_id: int, provider: str, *, duration_days: int | None = None):
        if provider not in ('stars', 'manual', 'admin') and provider not in self.external_providers:
            raise ShopError('Неизвестный способ оплаты.')
        order_id = uuid.uuid4().hex
        def txn(con):
            tariff = con.execute("SELECT * FROM tariffs WHERE id=? AND (active=1 OR ?='admin')",
                                 (tariff_id, provider)).fetchone()
            if not tariff:
                raise ShopError('Тариф не найден.')
            channels, urls = tariff_delivery(dict(tariff))
            days = tariff['duration_days'] if duration_days is None else duration_days
            if not 0 <= days <= MAX_DURATION_DAYS or (duration_days is not None and provider != 'admin'):
                raise ShopError('Проверьте срок тарифа. Допустимо от 0 до 3650 дней.')
            if urls and days:
                raise ShopError('Для готовых ссылок укажите срок 0.')
            user = con.execute('SELECT * FROM users WHERE user_id=?', (user_id,)).fetchone()
            if not user:
                raise ShopError('Сначала нажми /start.')
            promo_code, discount, discount_percent = '', 0, 0
            timestamp = now()
            if provider != 'admin' and (blocked := _product_block(con, user_id, tariff_id, timestamp)):
                raise ShopError(blocked)
            if provider != 'admin' and user['active_promo']:
                promo = con.execute('SELECT * FROM promos WHERE code=? AND enabled=1', (user['active_promo'],)).fetchone()
                if (promo and promo['used'] < promo['max_uses']
                        and promo_has_discount(promo)
                        and (promo['owner_user_id'] is None or promo['owner_user_id'] == user_id)
                        and (not promo['expires_at'] or promo['expires_at'] > timestamp)
                        and not con.execute(
                            'SELECT 1 FROM promo_redemptions WHERE code=? AND user_id=?', (promo['code'], user_id)).fetchone()):
                    discount = promo['discount']
                    discount_percent = promo['discount_percent'] if 'discount_percent' in promo.keys() else 0
                    promo_code = promo['code']
            rub, stars = price_with_promo(tariff['rub'], tariff['stars'], discount, discount_percent)
            if provider == 'stars':
                active_mode = _current_stars_mode_con(con)
                pending = con.execute("""SELECT * FROM orders
                    WHERE provider='stars' AND user_id=? AND tariff_id=? AND order_kind='tariff'
                      AND status='pending' AND expires_at>?
                    ORDER BY checkout_id!='' DESC,created_at DESC,rowid DESC""", (user_id, tariff_id, timestamp)).fetchall()
                for existing in pending:
                    if existing['checkout_id'] and existing['checkout_until'] > timestamp:
                        if (existing['promo_code'] != promo_code or existing['amount_stars'] != stars
                                or existing['amount_rub'] != rub or not matches_delivery(existing, tariff, channels, urls)):
                            raise ShopError(PAYMENT_IN_PROGRESS)
                        return dict(existing)
                for existing in pending:
                    if _is_unroutable_stars_draft(con, existing, active_mode):
                        continue
                    if (not existing['checkout_id'] and matches_delivery(existing, tariff, channels, urls)
                        and existing['amount_stars'] == stars and existing['amount_rub'] == rub
                        and existing['promo_code'] == promo_code
                        and (existing['payment_url'] or existing['invoice_sent_at'] is None)):
                        return dict(existing)
                con.execute("""UPDATE orders SET status='expired' WHERE user_id=? AND tariff_id=?
                    AND order_kind='tariff' AND provider='stars' AND status='pending' AND checkout_id=''""",
                    (user_id, tariff_id))
            return _insert_order_con(
                con, order_id=order_id, user_id=user_id, tariff_id=tariff_id, title=tariff['title'],
                rub=rub, stars=stars, days=days, channels=channels, urls=urls, promo_code=promo_code,
                provider=provider, order_kind='tariff',
            )
        return await self.db.atomic(txn)

    async def create_upgrade_order(self, user_id: int, tariff_id: int, provider: str):
        if provider not in ('stars', 'manual') and provider not in self.external_providers:
            raise ShopError('Неизвестный способ оплаты.')
        order_id = uuid.uuid4().hex
        def txn(con):
            user = con.execute('SELECT * FROM users WHERE user_id=?', (user_id,)).fetchone()
            if not user:
                raise ShopError('Сначала нажми /start.')
            offers = _upgrade_offers_con(con, user_id)
            offer = next((item for item in offers if item['tariff']['id'] == tariff_id), None)
            if not offer:
                raise ShopError('Предложение апгрейда для этого тарифа больше недоступно.')
            if blocked := _product_block(con, user_id, tariff_id, now()):
                raise ShopError(blocked)
            tariff = offer['tariff']
            channels, urls = tariff_delivery(tariff)
            title = f"Апгрейд: {tariff['title']}"[:180]
            rub, stars = offer['rub'], offer['stars']
            timestamp = now()
            if provider == 'stars':
                active_mode = _current_stars_mode_con(con)
                pending = con.execute("""SELECT * FROM orders
                    WHERE provider='stars' AND user_id=? AND tariff_id=? AND order_kind='upgrade'
                      AND status='pending' AND expires_at>?
                    ORDER BY checkout_id!='' DESC,created_at DESC,rowid DESC""", (user_id, tariff_id, timestamp)).fetchall()
                for existing in pending:
                    if existing['checkout_id'] and existing['checkout_until'] > timestamp:
                        if ((existing['amount_rub'], existing['amount_stars']) != (rub, stars)
                                or not matches_delivery(existing, tariff, channels, urls)):
                            raise ShopError(PAYMENT_IN_PROGRESS)
                        return dict(existing)
                for existing in pending:
                    if _is_unroutable_stars_draft(con, existing, active_mode):
                        continue
                    if (not existing['checkout_id'] and matches_delivery(existing, tariff, channels, urls)
                        and existing['amount_rub'] == rub and existing['amount_stars'] == stars
                        and (existing['payment_url'] or existing['invoice_sent_at'] is None)):
                        return dict(existing)
                con.execute("""UPDATE orders SET status='expired' WHERE user_id=? AND tariff_id=?
                    AND order_kind='upgrade' AND provider='stars' AND status='pending' AND checkout_id=''""",
                    (user_id, tariff_id))
            return _insert_order_con(
                con, order_id=order_id, user_id=user_id, tariff_id=tariff_id, title=title,
                rub=rub, stars=stars, days=0, channels=channels, urls=urls, promo_code='',
                provider=provider, order_kind='upgrade',
            )
        return await self.db.atomic(txn)

    async def order(self, order_id: str):
        return await self.db.read('SELECT * FROM orders WHERE id=?', (order_id,))

    async def mark_invoice_sent(self, order_id: str, payment_url: str = ''):
        await self.db.execute(
            """UPDATE orders SET invoice_sent_at=?,invoice_sending_at=NULL,
               payment_url=COALESCE(NULLIF(?,''),payment_url) WHERE id=?""",
            (now(), payment_url, order_id),
        )

    async def release_invoice_claim(self, order_id: str):
        """Release an unfinished invoice creation lock after a transient Telegram error."""
        await self.db.execute("""UPDATE orders SET invoice_sending_at=NULL WHERE id=? AND invoice_sent_at IS NULL""", (order_id,))

    async def claim_invoice(self, order_id: str) -> bool:
        timestamp = now()
        return bool(await self.db.execute("""UPDATE orders SET invoice_sending_at=?
            WHERE id=? AND status='pending' AND expires_at>? AND invoice_sent_at IS NULL AND checkout_id=''
              AND (invoice_sending_at IS NULL OR invoice_sending_at<?)
              AND (provider!='stars' OR
                (payment_bot_id=0 AND NOT EXISTS(SELECT 1 FROM stars_receivers WHERE status!='archived'))
                OR (payment_bot_id>0 AND EXISTS(SELECT 1 FROM stars_receivers WHERE bot_id=orders.payment_bot_id AND status='active' AND configured=1)))""",
            (timestamp, order_id, timestamp, in_seconds(-30))))

    async def authorize_stars(self, order_id: str, user_id: int, amount: int, checkout_id: str,
                              *, deadline: float | None = None, ignore_repeat: bool = False,
                              payment_bot_id: int = 0) -> bool | None:
        """Reserve the invoice. Return None when the caller should skip a duplicate query."""
        def txn(con):
            if deadline is not None and monotonic() >= deadline:
                return False
            timestamp = now()
            order = con.execute("""SELECT * FROM orders WHERE id=? AND user_id=? AND amount_stars=?
                AND provider='stars' AND payment_bot_id=? AND status='pending' AND expires_at>?""",
                (order_id, user_id, amount, int(payment_bot_id), timestamp)).fetchone()
            if not order:
                return False
            if order['checkout_id']:
                if order['checkout_id'] != checkout_id:
                    return False
                return None if ignore_repeat else order['checkout_until'] > timestamp
            if order['order_kind'] == 'micro_offer':
                offer = _micro_offer_for_order(con, order, timestamp)
                tariff = json.loads(offer['terms']) if offer else None
            else:
                tariff = con.execute('SELECT * FROM tariffs WHERE id=? AND active=1', (order['tariff_id'],)).fetchone()
            if not tariff:
                return False
            try:
                channels, urls = tariff_delivery(dict(tariff))
                if not matches_delivery(order, tariff, channels, urls):
                    return False
            except ValueError:
                return False
            if _product_block(con, user_id, order['tariff_id'], timestamp) or _payment_in_progress(con, order, timestamp):
                return False
            if order['order_kind'] == 'upgrade' and not _upgrade_order_is_current(con, order):
                return False
            code = order['promo_code']
            if code and not _promo_slot_available(con, order, timestamp, switching_to_stars=True):
                return False
            if order['order_kind'] == 'tariff' and con.execute(
                'SELECT 1 FROM purchases WHERE user_id=? AND tariff_id=? LIMIT 1', (user_id, order['tariff_id']),
            ).fetchone():
                promo = con.execute('SELECT discount,discount_percent FROM promos WHERE code=?', (code,)).fetchone()
                _, stars = price_with_promo(tariff['rub'], tariff['stars'],
                                            promo['discount'] if promo else 0, promo['discount_percent'] if promo else 0)
                if stars != order['amount_stars']:
                    return False
            if deadline is not None and monotonic() >= deadline:
                return False
            checkout_until = in_seconds(15 * 60)
            con.execute('UPDATE orders SET checkout_id=?,checkout_until=? WHERE id=?',
                        (checkout_id, checkout_until, order_id))
            con.execute("""UPDATE orders SET status='expired' WHERE user_id=? AND tariff_id=? AND order_kind=? AND id!=?
                AND provider='stars' AND status='pending' AND checkout_id=''""",
                (user_id, order['tariff_id'], order['order_kind'], order_id))
            return True
        return await self.db.atomic(txn)

    async def release_stars_checkout(self, order_id: str, checkout_id: str):
        await self.db.execute("""UPDATE orders SET checkout_id='',checkout_until=NULL
            WHERE id=? AND provider='stars' AND status IN ('pending','expired') AND checkout_id=?""",
            (order_id, checkout_id))

    async def settle_stars(self, order_id: str, user_id: int, amount: int, charge_id: str,
                           *, paid_at: datetime | None = None, payment_bot_id: int = 0) -> bool:
        order = await self.order(order_id)
        if (not order or order['provider'] != 'stars'
                or int(order.get('payment_bot_id') or 0) != int(payment_bot_id)
                or order['user_id'] != user_id or order['amount_stars'] != amount):
            raise ShopError('Платёж Stars не соответствует заказу.')
        return await self.settle(order_id, 'stars', charge_id=charge_id, paid_at=paid_at,
                                 payment_bot_id=int(payment_bot_id))

    async def refund_stars(self, charge_id: str, amount: int, *, user_id: int | None = None,
                           order_id: str | None = None,
                           payment_bot_id: int = 0,
                           request_refund: Callable[[], Awaitable[bool]] | None = None) -> bool:
        if not charge_id:
            return False
        bot_id = int(payment_bot_id)

        def txn(con):
            order = con.execute(
                "SELECT * FROM orders WHERE provider='stars' AND payment_bot_id=? AND charge_id=?",
                (bot_id, charge_id),
            ).fetchone()
            if not order and order_id:
                order = con.execute(
                    "SELECT * FROM orders WHERE provider='stars' AND payment_bot_id=? AND id=?",
                    (bot_id, order_id),
                ).fetchone()
            if not order:
                con.execute(
                    'INSERT OR IGNORE INTO stars_refund_inbox(bot_id, charge_id, amount, user_id) VALUES(?,?,?,?)',
                    (bot_id, charge_id, amount, user_id),
                )
                return False
            if (order_id and order['id'] != order_id) or (
                user_id is not None and order['user_id'] != user_id
            ) or order['amount_stars'] != amount or order['charge_id'] not in ('', charge_id):
                return False
            if order['status'] not in ('paid', 'pending', 'expired'):
                return False
            con.execute('UPDATE orders SET charge_id=? WHERE id=?', (charge_id, order['id']))
            self._finish_refund(con, order['id'])
            return True
        async with self.delivery_lock:
            if request_refund:
                order = await self.order(order_id)
                if (not order or order['status'] != 'paid'
                    or order['provider'] != 'stars'
                    or int(order.get('payment_bot_id') or 0) != bot_id
                    or order['charge_id'] != charge_id
                    or order['amount_stars'] != amount or order['user_id'] != user_id):
                    return False
                previous_pause = order['refund_requested_at']
                requested_at = previous_pause or now()
                if not previous_pause:
                    await self.db.execute('UPDATE orders SET refund_requested_at=? WHERE id=?', (requested_at, order_id))

                async def restore_delivery():
                    # A previous timed-out attempt may still have succeeded remotely.
                    await self.db.execute("""UPDATE orders SET refund_requested_at=?
                        WHERE id=? AND status IN ('paid','expired') AND refund_requested_at=?""",
                        (previous_pause, order_id, requested_at))

                try:
                    refunded = await request_refund()
                except TelegramBadRequest as exc:
                    if 'charge_already_refunded' in exc.message.lower():
                        refunded = True
                    else:
                        await restore_delivery()
                        raise
                except (TelegramForbiddenError, TelegramRetryAfter):
                    await restore_delivery()
                    raise
                if not refunded:
                    await restore_delivery()
                    return False
            async with self.entitlement_lock:
                return await self.db.atomic(txn)

    @staticmethod
    def _finish_refund(con, order_id: str):
        timestamp = now()
        con.execute("UPDATE orders SET status='refunded',refund_requested_at=NULL,deferred_channels=NULL WHERE id=?", (order_id,))
        con.execute("""UPDATE purchases SET expires_at=? WHERE order_id=?
            AND (expires_at IS NULL OR expires_at>?)""", (timestamp, order_id, timestamp))

    async def refund_gateway(self, order_id: str, external_id: str, *, provider: str = '2328') -> bool:
        if provider not in self.external_providers:
            raise ShopError('Неизвестный способ оплаты.')
        def txn(con):
            row = con.execute("""SELECT status FROM orders WHERE id=? AND provider=? AND external_id=?
                AND external_id!=''""", (order_id, provider, external_id)).fetchone()
            if not row or row['status'] not in ('pending', 'expired', 'paid'):
                return False
            self._finish_refund(con, order_id)
            return True
        async with self.delivery_lock, self.entitlement_lock:
            return await self.db.atomic(txn)

    async def pause_gateway_delivery(self, order_id: str, external_id: str):
        async with self.delivery_lock, self.entitlement_lock:
            await self.db.execute("""UPDATE orders SET refund_requested_at=?,reconcile_at=NULL
                WHERE id=? AND provider='2328' AND external_id=? AND status IN ('pending','expired','paid')
                  AND refund_requested_at IS NULL""", (now(), order_id, external_id))

    async def resume_gateway_delivery(self, order_id: str, external_id: str):
        """Resume only after the merchant API confirms a failed refund."""
        def resume(con):
            order = con.execute("""UPDATE orders SET refund_requested_at=NULL,reconcile_at=NULL
                WHERE id=? AND provider='2328' AND external_id=? AND external_id!=''
                  AND status IN ('pending','expired','paid') AND refund_requested_at IS NOT NULL
                RETURNING deferred_channels""", (order_id, external_id)).fetchone()
            if not order:
                return False
            if order['deferred_channels']:
                timestamp = now()
                con.execute("""UPDATE orders SET channels=deferred_channels,delivery_urls='[]',deferred_channels=NULL
                    WHERE id=?""", (order_id,))
                purchase = con.execute("""SELECT id,user_id FROM purchases WHERE order_id=?
                    AND revoked_by_admin=0 AND (expires_at IS NULL OR expires_at>?)""",
                    (order_id, timestamp)).fetchone()
                if purchase:
                    _replace_purchase_channels(con, purchase['id'], purchase['user_id'],
                                               json.loads(order['deferred_channels']), timestamp)
            return True

        async with self.delivery_lock, self.entitlement_lock:
            return await self.db.atomic(resume)

    async def record_cactus_credit(self, order_id: str, notice: str, admin_id: int) -> bool:
        """Apply one CactusPay Alerts receipt to an already confirmed order."""
        rubles = r'([0-9][0-9 \u00a0\u202f]{0,14}(?:[.,][0-9]{1,2})?)\s*(?:руб\.?|₽)'
        amounts = re.findall(r'Сумма:\s*' + rubles, notice, re.IGNORECASE)
        fees = re.findall(r'Комиссия:\s*' + rubles, notice, re.IGNORECASE)
        credits = re.findall(r'Зачислено:\s*([0-9]{1,12}(?:[.,][0-9]{1,8})?)\s*USD\b', notice, re.IGNORECASE)
        references = re.findall(r'〰\ufe0f?\s*([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})\b', notice, re.IGNORECASE)
        if (len(re.findall(r'Успешная\s+оплата', notice, re.IGNORECASE)) != 1
                or any(len(values) != 1 for values in (amounts, fees, credits, references))):
            raise ShopError('Перешли одно уведомление CactusPay Alerts об успешной оплате целиком.')

        gross, fee = (Decimal(''.join(value.split()).replace(',', '.')) for value in (amounts[0], fees[0]))
        credit = format(Decimal(credits[0].replace(',', '.')).normalize(), 'f')
        if not 0 <= fee <= gross or gross <= 0:
            raise ShopError('Комиссия должна быть в пределах суммы оплаты.')
        payment_ref = references[0].lower()
        fee_minor = int(fee * 100)
        net_rub = gross - fee

        def txn(con):
            order = con.execute("""SELECT * FROM orders WHERE id=? AND provider='cactuspay'
                AND status='paid' AND refund_requested_at IS NULL""", (order_id,)).fetchone()
            if not order:
                raise ShopError('Сверка доступна для оплаченного заказа CactusPay.')
            if payment_ref not in (order['external_id'].lower(), str(uuid.UUID(order_id))):
                raise ShopError('Идентификатор из уведомления не совпадает с заказом.')
            if gross != order['amount_rub']:
                raise ShopError('Сумма из уведомления не совпадает с суммой заказа.')
            if order['cactus_fee_minor'] is not None:
                if (fee_minor, credit) == (order['cactus_fee_minor'], order['cactus_credit_usd']):
                    return False
                raise ShopError('Для заказа уже сохранены другие данные сверки.')

            share = (net_rub * Decimal(order['partner_share_pct']) / 100).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP) if order['partner_id'] else Decimal(0)
            timestamp = now()
            con.execute("""UPDATE orders SET cactus_fee_minor=?,cactus_credit_usd=?,cactus_reconciled_at=?,
                fee_pct=?,net_rub=?,partner_rub=? WHERE id=?""",
                (fee_minor, credit, timestamp, float(fee / gross * 100), float(net_rub), float(share), order_id))
            con.execute('INSERT INTO audit(actor,action,subject,created_at) VALUES(?,?,?,?)',
                        (admin_id, 'cactus_credit_recorded', order_id, timestamp))
            return True

        return bool(await self.db.atomic(txn))

    async def replace_purchase_links(self, purchase_id: int, value: str) -> bool:
        urls = json.dumps(telegram_links(value))
        async with self.delivery_lock:
            return bool(await self.db.execute("""UPDATE orders
                SET delivery_urls=?,notice_sent=0,notice_retry_at=NULL
                WHERE id=(SELECT order_id FROM purchases WHERE id=? AND (expires_at IS NULL OR expires_at>?))
                  AND status='paid' AND refund_requested_at IS NULL AND delivery_urls!='[]'""",
                (urls, purchase_id, now())))

    async def begin_external_invoice(self, order_id: str, provider: str) -> bool:
        def txn(con):
            timestamp = now()
            order = con.execute("""SELECT * FROM orders WHERE id=? AND provider=? AND status='pending'
                AND expires_at>? AND external_id='' AND refund_requested_at IS NULL""",
                (order_id, provider, timestamp)).fetchone()
            if not order:
                return False
            if order['order_kind'] == 'micro_offer' and not _micro_offer_for_order(con, order, timestamp):
                return False
            if _product_block(con, order['user_id'], order['tariff_id'], timestamp) or _payment_in_progress(con, order, timestamp):
                return False
            if order['invoice_sending_at']:
                return provider in self.retryable_invoice_providers
            if order['order_kind'] == 'upgrade' and not _upgrade_order_is_current(con, order):
                return False
            if order['promo_code']:
                if not _promo_slot_available(con, order, timestamp, replace_own_external=True):
                    con.execute("UPDATE orders SET status='expired',expires_at=? WHERE id=?", (timestamp, order_id))
                    return False
                con.execute("""UPDATE orders SET status='expired',expires_at=MIN(expires_at,?)
                    WHERE user_id=? AND id!=? AND promo_code=?
                      AND provider NOT IN ('stars','manual','admin')
                      AND status IN ('pending','expired') AND expires_at>?
                      AND refund_requested_at IS NULL
                      AND (invoice_sending_at IS NULL OR invoice_failure_at IS NOT NULL)""",
                    (timestamp, order['user_id'], order_id, order['promo_code'], timestamp))
            con.execute('UPDATE orders SET invoice_sending_at=?,expires_at=MAX(expires_at,?) WHERE id=?',
                        (timestamp, in_seconds(EXTERNAL_INVOICE_TTL_SECONDS), order_id))
            return True
        return await self.db.atomic(txn)

    async def set_external(self, order_id: str, provider: str, external_id: str, url: str | None,
                           *, expires_at: str | None = None) -> bool:
        """Bind a verified invoice and return whether checkout is still open."""
        if not external_id or (url is not None and not url.startswith('https://')):
            raise ShopError('Провайдер не выдал безопасную ссылку или номер счёта.')
        def txn(con):
            timestamp = now()
            order = con.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()
            if not order or order['provider'] != provider:
                raise ShopError('Заказ уже закрыт.')
            if order['external_id'] and order['external_id'] != external_id:
                raise ShopError('Идентификатор внешнего счёта нельзя менять.')
            if order['external_id'] == external_id and order['payment_url']:
                return (order['status'] == 'pending' and order['expires_at'] > timestamp
                        and not order['refund_requested_at'])
            # Retain invoice evidence for reconciliation even after checkout closed.
            if order['status'] not in ('pending', 'expired'):
                raise ShopError('Заказ уже закрыт.')
            effective_until = expires_at or in_seconds(EXTERNAL_INVOICE_TTL_SECONDS)
            if con.execute("""SELECT 1 FROM orders
                WHERE provider=? AND external_id=? AND id!=? LIMIT 1""", (provider, external_id, order_id)).fetchone():
                raise ShopError('Дублирующийся ID платежа.')
            open_checkout = bool(url and order['status'] == 'pending' and effective_until > timestamp)
            next_status = 'pending' if open_checkout else 'expired'
            con.execute(
                '''UPDATE orders SET external_id=?,payment_url=?,expires_at=?,status=?,invoice_sending_at=NULL
                   WHERE id=?''',
                (external_id, url or '', effective_until, next_status, order_id),
            )
            return open_checkout and not order['refund_requested_at']
        return await self.db.atomic(txn)

    async def expire_external_invoice(self, order_id: str, provider: str, external_id: str):
        await self.db.execute("""UPDATE orders SET status='expired',expires_at=MIN(expires_at,?)
            WHERE id=? AND provider=? AND external_id=? AND external_id!='' AND status='pending'""",
            (now(), order_id, provider, external_id))

    async def manual_review(self, order_id: str, user_id: int) -> bool:
        def txn(con):
            order = con.execute(
                "SELECT * FROM orders WHERE id=? AND user_id=? AND provider='manual' AND status IN ('pending','expired')",
                (order_id, user_id),
            ).fetchone()
            if not order:
                return False
            return bool(con.execute(
                "UPDATE orders SET status='review' WHERE id=? AND user_id=? AND provider='manual' AND status IN ('pending','expired')",
                (order_id, user_id),
            ).rowcount)
        return await self.db.atomic(txn)

    async def settle(self, order_id: str, provider: str, *, external_id: str = '', charge_id: str = '',
                     paid_at: datetime | None = None, payment_bot_id: int = 0) -> bool:
        if provider not in ('stars', 'manual', 'admin') and provider not in self.external_providers:
            raise ShopError('Неизвестный способ оплаты.')
        bot_id = int(payment_bot_id)
        if provider != 'stars' and bot_id != 0:
            raise ShopError('Несоответствие кассы платежа.')
        payment_time = (paid_at.replace(tzinfo=timezone.utc) if paid_at and paid_at.tzinfo is None else paid_at)
        paid_timestamp = payment_time.astimezone(timezone.utc).isoformat(timespec='seconds') if payment_time else now()
        def txn(con):
            row = con.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()
            if not row:
                raise ShopError('Заказ не найден.')
            if row['provider'] != provider:
                raise ShopError('Несоответствие провайдера платежа.')
            row_bot_id = int(row['payment_bot_id'] or 0) if 'payment_bot_id' in row.keys() else 0
            if provider == 'stars' and row_bot_id != bot_id:
                raise ShopError('Несоответствие кассы платежа Stars.')
            if row['status'] in ('paid', 'refunded'):
                if charge_id and row['charge_id'] and charge_id != row['charge_id']:
                    raise ShopError('Попытка повторного платежа с другим идентификатором.')
                # The ledger can repair dates written by an older version during
                # recovery, without issuing a second purchase or renewing access.
                evidence_matches = (provider == 'stars' and charge_id and charge_id == row['charge_id']) or (
                    provider in self.external_providers and external_id and external_id == row['external_id'])
                if row['status'] == 'paid' and payment_time is not None and evidence_matches and row['paid_at'] != paid_timestamp:
                    available_at = row['partner_available_at']
                    if available_at and row['paid_at']:
                        hold_sec = max(0, iso_unix(available_at) - iso_unix(row['paid_at']))
                        available_at = (payment_time.astimezone(timezone.utc) + timedelta(seconds=hold_sec)).isoformat(
                            timespec='seconds')
                    con.execute('UPDATE orders SET paid_at=?,partner_available_at=? WHERE id=?',
                                (paid_timestamp, available_at, order_id))
                return False
            allowed = ('review',) if provider == 'manual' else ('pending', 'expired')
            if row['status'] not in allowed:
                raise ShopError('Заказ не ожидает подтверждения.')
            if provider in self.external_providers:
                if not external_id or external_id != row['external_id']:
                    raise ShopError('Платёж не соответствует сохранённому инвойсу.')
                if con.execute("""SELECT 1 FROM orders WHERE provider=? AND external_id=?
                    AND id!=? AND status IN ('paid','refunded') LIMIT 1""",
                    (provider, external_id, order_id)).fetchone():
                    raise ShopError('Дублирующийся ID платежа.')
            if row['refund_requested_at']:
                return False
            if provider == 'stars' and not charge_id:
                raise ShopError('Нет telegram_payment_charge_id.')
            if provider == 'stars' and con.execute("""SELECT 1 FROM stars_refund_inbox
                WHERE bot_id=? AND charge_id=? AND amount=? AND (user_id IS NULL OR user_id=?)""",
                (bot_id, charge_id, row['amount_stars'], row['user_id'])).fetchone():
                con.execute("UPDATE orders SET status='refunded',charge_id=? WHERE id=?", (charge_id, order_id))
                con.execute('DELETE FROM stars_refund_inbox WHERE bot_id=? AND charge_id=?', (bot_id, charge_id))
                return False
            if provider == 'manual' and not row['external_id']:
                con.execute('UPDATE orders SET external_id=? WHERE id=?', ('admin-verified', order_id))
            fee_pct = 0.0
            net_rub = 0.0
            eff_partner_id = None
            partner_share_pct = 0
            partner_rub = 0.0
            partner_stars = 0
            partner_available_at = None
            if provider != 'admin':
                cfg_rows = con.execute(
                    "SELECT key,value FROM settings WHERE key IN ("
                    "'partner_sbp_fee_pct','partner_merchant001_fee_pct','partner_merchant001_hold_days',"
                    "'partner_crypto_fee_pct','partner_stars_hold_days')"
                ).fetchall()
                cfg = {item['key']: item['value'] for item in cfg_rows}
                if provider == 'stars':
                    hold_days = int(float(cfg.get('partner_stars_hold_days') or DEFAULT_SETTINGS['partner_stars_hold_days']))
                else:
                    fee_key = {'cryptopay': 'partner_crypto_fee_pct',
                               'merchant001': 'partner_merchant001_fee_pct'}.get(provider, 'partner_sbp_fee_pct')
                    commission = Decimal(cfg.get(fee_key) or DEFAULT_SETTINGS[fee_key])
                    commission = max(Decimal(0), min(Decimal(95), commission))
                    fee_pct = float(commission)
                    net_rub = (Decimal(row['amount_rub']) * (100 - commission) / 100).quantize(
                        Decimal('0.01'), rounding=ROUND_HALF_UP)
                    hold_days = 0
                    if provider == 'merchant001':
                        hold_key = 'partner_merchant001_hold_days'
                        hold_days = int(cfg.get(hold_key) or DEFAULT_SETTINGS[hold_key])
                if row['partner_id']:
                    partner = con.execute("SELECT share_pct,status FROM partners WHERE user_id=?",
                                          (row['partner_id'],)).fetchone()
                    if partner and partner['status'] == 'active':
                        eff_partner_id = row['partner_id']
                        partner_share_pct = int(partner['share_pct'])
                        if provider == 'stars':
                            partner_stars = int((Decimal(row['amount_stars']) * Decimal(partner_share_pct) / Decimal('100')).quantize(
                                Decimal('1'), rounding=ROUND_HALF_UP))
                        else:
                            partner_rub = float((net_rub * partner_share_pct / 100).quantize(
                                Decimal('0.01'), rounding=ROUND_HALF_UP))
                        partner_available_at = (parse_date(paid_timestamp) + timedelta(days=max(0, hold_days))).isoformat(
                            timespec='seconds')
            try:
                con.execute('''UPDATE orders SET status='paid',paid_at=?,charge_id=?,
                    partner_id=?,partner_share_pct=?,fee_pct=?,net_rub=?,partner_rub=?,partner_stars=?,partner_available_at=?,
                    partner_alert_due_at=?
                    WHERE id=?''',
                    (paid_timestamp, charge_id, eff_partner_id, partner_share_pct, fee_pct, float(net_rub),
                     partner_rub, partner_stars, partner_available_at, now() if eff_partner_id else None, order_id))
            except sqlite3.IntegrityError as exc:
                raise ShopError('Дублирующийся ID платежа.') from exc
            # Previously issued invoices may contain out-of-range durations.
            days = max(0, min(row['duration_days'], MAX_DURATION_DAYS))
            expires = until(days)
            if days and provider != 'admin' and row['tariff_id'] is not None:
                previous = con.execute(
                    'SELECT MAX(p.expires_at) ' + _ACTIVE_PRODUCT,
                    (row['user_id'], row['tariff_id'], now()),
                ).fetchone()[0]
                if previous:
                    expires = (parse_date(previous) + timedelta(days=days)).isoformat(timespec='seconds')
            cur = con.execute('''INSERT INTO purchases(order_id,user_id,tariff_id,title,started_at,expires_at)
                             VALUES(?,?,?,?,?,?)''', (order_id, row['user_id'], row['tariff_id'], row['title'], now(), expires))
            for ch in bind_order_channels(con, row):
                con.execute('INSERT INTO grants(purchase_id,user_id,chat_id) VALUES(?,?,?)', (cur.lastrowid, row['user_id'], ch))
            if row['promo_code']:
                con.execute('INSERT OR IGNORE INTO promo_redemptions(code,user_id,order_id) VALUES(?,?,?)',
                            (row['promo_code'], row['user_id'], order_id))
                if con.execute('SELECT changes()').fetchone()[0]:
                    con.execute('UPDATE promos SET used=used+1 WHERE code=?', (row['promo_code'],))
                con.execute("UPDATE users SET active_promo='' WHERE user_id=? AND active_promo=?",
                            (row['user_id'], row['promo_code']))
            return True
        async with self.entitlement_lock:
            return bool(await self.db.atomic(txn))

    async def purchases(self, user_id: int, *, limit: int = 30, offset: int = 0):
        return await self.db.read("""SELECT p.*,o.provider,o.status AS order_status,o.delivery_urls,o.refund_requested_at FROM purchases p
             JOIN orders o ON p.order_id=o.id WHERE p.user_id=?
             ORDER BY CASE WHEN p.expires_at IS NULL OR p.expires_at>? THEN 0 ELSE 1 END, p.id DESC
             LIMIT ? OFFSET ?""", (user_id, now(), limit, offset), many=True)

    async def purchase_for_user(self, user_id: int, purchase_id: int):
        return await self.db.read("""SELECT p.*,o.status AS order_status,o.delivery_urls,o.refund_requested_at
            FROM purchases p JOIN orders o ON o.id=p.order_id WHERE p.user_id=? AND p.id=?""",
            (user_id, purchase_id))

    async def purchase_grants(self, purchase_id: int):
        return await self.db.read('''SELECT g.*, l.url AS shared_url,
            COALESCE(wc.title, '') AS channel_title FROM unreplaced_grants g
            LEFT JOIN grant_delivery_links l ON l.grant_id=g.id
            LEFT JOIN welcome_channels wc ON wc.chat_id=g.chat_id
            WHERE g.purchase_id=? ORDER BY g.chat_id''', (purchase_id,), many=True)

    async def statistics(self):
        """Internal ground-truth counters for administration and tests."""
        def read():
            timestamp = now()
            with self.db.connect() as con:
                return {
                    'users': con.execute('SELECT COUNT(*) FROM users').fetchone()[0],
                    'paid': con.execute("""SELECT COUNT(*) FROM orders WHERE status='paid' AND provider!='admin'
                        AND refund_requested_at IS NULL""").fetchone()[0],
                    'pending': con.execute("SELECT COUNT(*) FROM orders WHERE status IN ('pending','review')").fetchone()[0],
                    'grants': con.execute("""WITH active AS (
                        SELECT p.id, o.delivery_urls FROM purchases p JOIN orders o ON o.id=p.order_id
                        WHERE o.status='paid' AND o.refund_requested_at IS NULL AND p.revoked_by_admin=0
                          AND (p.expires_at IS NULL OR p.expires_at>?)
                    )
                    SELECT (SELECT COUNT(*) FROM grants g JOIN active a ON a.id=g.purchase_id
                            LEFT JOIN grant_delivery_links l ON l.grant_id=g.id
                            WHERE g.superseded_at IS NULL AND g.state NOT IN ('expired','revoked')
                              AND (g.state='joined' OR l.url IS NOT NULL
                                   OR (g.state='ready' AND g.invite_url!='' AND g.invite_expires_at>?)))
                         + (SELECT COALESCE(SUM(json_array_length(delivery_urls)),0) FROM active)""",
                        (timestamp, timestamp)).fetchone()[0],
                }
        return await asyncio.to_thread(read)

    async def get_recent_purchases(self, limit: int = 3) -> list[tuple[str, str]]:
        rows = await self.db.read("""SELECT title, paid_at FROM orders
            WHERE status='paid' AND provider!='admin' AND refund_requested_at IS NULL
              AND order_kind IN ('tariff', 'upgrade') AND paid_at IS NOT NULL
            ORDER BY paid_at DESC,rowid DESC LIMIT ?""", (limit,), many=True)
        current = datetime.now(timezone.utc)
        result = []
        for row in rows:
            paid_at = parse_date(row['paid_at'])
            if paid_at is None:
                continue
            seconds = max(0, int((current - paid_at).total_seconds()))
            if seconds < 60:
                ago = 'только что'
            elif seconds < 3600:
                ago = f'{seconds // 60} мин назад'
            elif seconds < 86400:
                ago = f'{seconds // 3600} ч назад'
            else:
                ago = f'{seconds // 86400} дн назад'
            result.append((row['title'], ago))
        return result

    async def get_stats_data(self) -> dict:
        current = datetime.now(timezone.utc)
        started = await self.db.setting('project_started_at')
        start = parse_date((started or {}).get('value')) or current
        midnight = current.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        totals = await self.db.read("""WITH sales AS (
            SELECT o.tariff_id, COALESCE(t.title, o.title) AS title, o.paid_at
            FROM orders o LEFT JOIN tariffs t ON t.id=o.tariff_id
            WHERE o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL
              AND o.order_kind IN ('tariff','upgrade') AND o.paid_at IS NOT NULL
        ), recent AS (SELECT * FROM sales WHERE paid_at>=:month),
           today AS (SELECT * FROM recent WHERE paid_at>=:midnight)
        SELECT (SELECT COUNT(*) FROM sales) AS all_time,
               (SELECT COUNT(*) FROM recent) AS last_month,
               (SELECT title FROM recent GROUP BY tariff_id,title ORDER BY COUNT(*) DESC,title LIMIT 1) AS popular,
               (SELECT COUNT(*) FROM users WHERE created_at>=:midnight) AS users_today,
               (SELECT COUNT(*) FROM today) AS sales_today,
               (SELECT title FROM today GROUP BY tariff_id,title ORDER BY COUNT(*) DESC,title LIMIT 1) AS popular_today""",
            {'month': (current - timedelta(days=30)).isoformat(timespec='seconds'), 'midnight': midnight})
        return {
            'days_working': max(0, (current - start).days),
            'sales_total': totals['all_time'],
            'sales_last_30_days': totals['last_month'],
            'popular_last_30_days': totals['popular'],
            'new_users_today': totals['users_today'],
            'sales_today': totals['sales_today'],
            'popular_category': totals['popular_today'] or 'Пока нет покупок',
            'recent_purchases': await self.get_recent_purchases(),
        }


async def available_quick_promo(
    db: Database, user_id: int, *, user: dict | None = None
) -> tuple[dict | None, str, bool]:
    """Return (promo_row, claim_callback, redeemed_luxury) if user has an unapplied 1-tap promo."""
    user_row = user if user is not None else await db.read('SELECT * FROM users WHERE user_id=?', (user_id,))
    saved_personal = ((user_row or {}).get('promo_push_code') or '').strip().upper()
    if saved_personal and saved_personal != 'LUXURYNEW':
        pers_row = await db.read(
            """SELECT p.code, p.discount, p.discount_percent, p.enabled, p.used, p.max_uses
               FROM promos p
               WHERE p.code=? AND p.enabled=1 AND p.used<p.max_uses
                 AND (p.discount>0 OR COALESCE(p.discount_percent,0)>0)
                 AND (p.owner_user_id IS NULL OR p.owner_user_id=?)
                 AND (p.expires_at IS NULL OR p.expires_at>?)
                 AND NOT EXISTS(SELECT 1 FROM promo_redemptions r WHERE r.code=p.code AND r.user_id=?)""",
            (saved_personal, user_id, now(), user_id),
        )
        if pers_row:
            return pers_row, f"claim_promo:{pers_row['code']}", False
    promo_row = await db.read(
        """SELECT p.code, p.discount, p.discount_percent, p.enabled, p.used, p.max_uses, p.expires_at,
                  EXISTS(SELECT 1 FROM promo_redemptions r WHERE r.code=p.code AND r.user_id=?) AS redeemed
           FROM promos p WHERE p.code='LUXURYNEW'""",
        (user_id,),
    )
    if (promo_row and promo_row['enabled'] and promo_row['used'] < promo_row['max_uses']
            and (not promo_row['expires_at'] or promo_row['expires_at'] > now())
            and (promo_row['discount'] > 0 or int(promo_row.get('discount_percent') or 0) > 0)):
        redeemed_luxury = bool(promo_row['redeemed'])
        if not redeemed_luxury:
            return promo_row, 'claim_promo', False
        return None, '', True
    return None, '', False
