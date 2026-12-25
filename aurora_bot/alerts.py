"""VIP/whale notifications, custom-order notices, and buyer-only upsell helpers."""
from __future__ import annotations

import asyncio
import json
import logging
import re

from aiogram.exceptions import TelegramRetryAfter

from .admin_ui import PROVIDERS
from .config import Config
from .analytics import (
    campaign_delivered, claim_marketing_touch, discard_marketing_touch, is_permanent_delivery_error,
    mark_permanent_delivery_block, marketing_ready_sql, tracked_campaign_markup,
)
from .db import Database, in_seconds, now
from .service import (
    Shop, available_quick_promo, channels_of, price_with_promo, promo_discount_label, tariff_is_available,
    tariff_tier_kind, upgrade_settings,
)
from .stars_security import redact_secrets
from .ui import (
    button_tariff_name, cb, duration_phrase, esc, fmt_money, fmt_rub, kb, plural_channels, remaining_time_label,
    tariff_channel_count,
)

log = logging.getLogger(__name__)


def _lock_for(db: Database, key: str = '_alerts_lock') -> asyncio.Lock:
    lock = getattr(db, key, None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(db, key, lock)
    return lock


async def _deliver_html(bot, chat_id: int, text: str, markup=None) -> bool:
    if markup is not None:
        try:
            await asyncio.wait_for(bot.send_message(chat_id, text, reply_markup=markup), timeout=10)
        except TypeError:
            await asyncio.wait_for(bot.send_message(chat_id, text), timeout=10)
    else:
        await asyncio.wait_for(bot.send_message(chat_id, text), timeout=10)
    return True


async def safe_send(bot, chat_id: int, text: str, markup=None) -> bool:
    """Send a Telegram HTML message, falling back cleanly for minimal test doubles."""
    try:
        return await _deliver_html(bot, chat_id, text, markup)
    except Exception as exc:
        log.debug('Notification delivery to %s skipped/failed: %s', chat_id, type(exc).__name__)
        return False


async def fire_ops_alert(
    bot,
    db: Database,
    config: Config | None,
    alert_key: str,
    text: str,
    *,
    cooldown_seconds: int = 3600,
) -> bool:
    """Send a deduplicated operational alert to admins and persist cooldown across restarts."""
    if bot is None or db is None or config is None or not config.admin_ids:
        return False
    clean_key = str(alert_key)[:160]
    detail = str(text)[:300]

    def claim(con):
        timestamp = now()
        cutoff = in_seconds(-max(0, int(cooldown_seconds)))
        row = con.execute(
            'SELECT last_sent_at, resolved_at, detail FROM ops_alerts WHERE alert_key=?',
            (clean_key,),
        ).fetchone()
        if row and row['resolved_at'] is None and row['last_sent_at'] > cutoff:
            return None
        prev = (row['last_sent_at'], row['resolved_at'], row['detail']) if row else None
        con.execute(
            """INSERT INTO ops_alerts(alert_key, last_sent_at, resolved_at, detail)
               VALUES(?, ?, NULL, ?)
               ON CONFLICT(alert_key) DO UPDATE SET
                   last_sent_at=excluded.last_sent_at,
                   resolved_at=NULL,
                   detail=excluded.detail""",
            (clean_key, timestamp, detail),
        )
        return (timestamp, prev)

    claimed = await db.atomic(claim)
    if claimed is None:
        return False
    sent_ts, prev = claimed
    delivered = False
    for admin_id in config.admin_ids:
        if await safe_send(bot, admin_id, text):
            delivered = True
    if not delivered:
        def rollback(con):
            if prev is None:
                con.execute('DELETE FROM ops_alerts WHERE alert_key=? AND last_sent_at=?', (clean_key, sent_ts))
            else:
                con.execute(
                    'UPDATE ops_alerts SET last_sent_at=?, resolved_at=?, detail=? WHERE alert_key=? AND last_sent_at=?',
                    (prev[0], prev[1], prev[2], clean_key, sent_ts),
                )
        await db.atomic(rollback)
    return delivered


_BACKGROUND_ERROR_RE = re.compile(r'\s*\(background on this error.*', re.IGNORECASE | re.DOTALL)


def format_alert_error(exc: BaseException | str, *, max_len: int = 180) -> str:
    """Format an error cleanly for ops alerts, redacting tokens and stripping aiogram doc links."""
    if isinstance(exc, TelegramRetryAfter):
        secs = max(1, int(getattr(exc, 'retry_after', 0) or 1))
        return f'Лимит запросов Telegram, повтор через {secs} с'
    text = redact_secrets(_BACKGROUND_ERROR_RE.sub('', str(exc or '')).strip())
    if len(text) > max_len:
        text = text[:max_len - 1].rstrip() + '…'
    return text


def _short_alert_title(title: str, max_len: int = 48) -> str:
    text = str(title or '').strip()
    return text if len(text) <= max_len else text[:max_len - 1].rstrip() + '…'


def _failure_streaks(db: Database) -> dict[str, int]:
    streaks = getattr(db, '_ops_failure_streaks', None)
    if streaks is None:
        streaks = {}
        setattr(db, '_ops_failure_streaks', streaks)
    return streaks


def record_transient_failure(db: Database, alert_key: str) -> int:
    """Increment and return the consecutive transient failure count for alert_key."""
    key = str(alert_key)[:160]
    streaks = _failure_streaks(db)
    count = streaks.get(key, 0) + 1
    streaks[key] = count
    return count


def reset_transient_failure(db: Database, alert_key: str) -> None:
    """Clear the consecutive transient failure count for alert_key."""
    streaks = getattr(db, '_ops_failure_streaks', None)
    if isinstance(streaks, dict):
        streaks.pop(str(alert_key)[:160], None)


async def resolve_ops_alert(db: Database, alert_key: str) -> None:
    """Mark an active operational alert resolved so a future recurrence notifies immediately."""
    if db is None:
        return
    clean_key = str(alert_key)[:160]
    reset_transient_failure(db, clean_key)
    active = await db.read(
        'SELECT 1 FROM ops_alerts WHERE alert_key=? AND resolved_at IS NULL',
        (clean_key,),
    )
    if not active:
        return
    await db.execute(
        'UPDATE ops_alerts SET resolved_at=? WHERE alert_key=? AND resolved_at IS NULL',
        (now(), clean_key),
    )


async def check_sale_channels_health(bot, db: Database, config: Config | None) -> int:
    """Verify bot admin/invite/restrict rights on all active sale channels and alert once per outage."""
    if bot is None or db is None or config is None or not config.admin_ids:
        return 0
    from .access import ChannelCheckUnavailable, validate_sale_channels
    from .service import ShopError, tariff_delivery

    rows = await db.read(
        """SELECT id, title, channel_ids, delivery_urls, allow_no_channel
           FROM tariffs
           WHERE active=1
              OR (micro_offer=1 AND id=CAST((SELECT value FROM settings WHERE key='micro_offer_tariff_id') AS INTEGER)
                  AND EXISTS(SELECT 1 FROM settings WHERE key='micro_offer_enabled' AND value='1'))""",
        many=True,
    )
    channels_map: dict[int, list[str]] = {}
    for row in rows:
        try:
            channels, _ = tariff_delivery(dict(row))
        except ValueError:
            continue
        for cid in channels:
            channels_map.setdefault(int(cid), []).append(str(row['title'] or f'#{row["id"]}'))

    problems = 0
    for chat_id, titles in channels_map.items():
        alert_key = f'channel:{chat_id}'
        exc: ShopError | None = None
        for attempt in range(2):
            try:
                await validate_sale_channels(bot, [chat_id], force=True)
            except ChannelCheckUnavailable as transient_exc:
                exc = transient_exc
                if attempt == 0 and (transient_exc.retry_after is None or transient_exc.retry_after <= 10):
                    delay = max(1, transient_exc.retry_after) if transient_exc.retry_after is not None else 1.5
                    await asyncio.sleep(delay)
                    continue
                break
            except ShopError as err:
                exc = err
                break
            else:
                exc = None
                break
        if exc is None:
            await resolve_ops_alert(db, alert_key)
            continue
        problems += 1
        affected = ', '.join(esc(_short_alert_title(t)) for t in titles[:5])
        if isinstance(exc, ChannelCheckUnavailable):
            # Ignore a single transient Telegram blip; alert on sustained failure across checks.
            if record_transient_failure(db, alert_key) >= 2:
                await fire_ops_alert(
                    bot, db, config, alert_key,
                    f'⚠️ <b>Не удаётся проверить канал продаж</b>\n'
                    f'Канал: <code>{chat_id}</code>\n'
                    f'Затронутые товары: {affected}\n'
                    f'Причина: {esc(format_alert_error(exc, max_len=220))}',
                )
            if exc.retry_after is not None and exc.retry_after > 10:
                break
            continue
        await fire_ops_alert(
            bot, db, config, alert_key,
            f'⚠️ <b>Проблема с каналом продаж</b>\n'
            f'Канал: <code>{chat_id}</code>\n'
            f'Затронутые товары: {affected}\n'
            f'Причина: {esc(format_alert_error(exc, max_len=220))}',
        )
    return problems


async def send_campaign(bot, db: Database, user_id: int, touch_id: int, text: str, markup) -> bool:
    tracked_markup = tracked_campaign_markup(touch_id, markup)
    try:
        await _deliver_html(bot, user_id, text, tracked_markup)
    except Exception as exc:
        if is_permanent_delivery_error(exc):
            await discard_marketing_touch(db, touch_id)
            await mark_permanent_delivery_block(db, user_id)
        log.debug('Campaign delivery to %s skipped/failed: %s', user_id, type(exc).__name__)
        return False
    await campaign_delivered(db, touch_id)
    return True


def _json_items(raw) -> list:
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return parsed
        except (TypeError, ValueError):
            pass
    return []


def _tariff_targets(tariff: dict) -> set[tuple[str, int | str]]:
    """Extract comparable channel ID and delivery URL tokens for a tariff or order snapshot."""
    targets: set[tuple[str, int | str]] = set()
    raw_ids = tariff.get('channel_ids')
    if isinstance(raw_ids, list):
        for cid in raw_ids:
            try:
                targets.add(('ch', int(cid)))
            except (TypeError, ValueError):
                pass
    elif isinstance(raw_ids, str) and raw_ids.strip():
        stripped = raw_ids.strip()
        if stripped.startswith('['):
            for cid in _json_items(stripped):
                try:
                    targets.add(('ch', int(cid)))
                except (TypeError, ValueError):
                    pass
        else:
            try:
                for cid in channels_of(stripped):
                    targets.add(('ch', int(cid)))
            except ValueError:
                for part in stripped.replace('\n', ',').split(','):
                    clean_part = part.strip()
                    if clean_part:
                        targets.add(('ch', clean_part))
    for cid in _json_items(tariff.get('channels')):
        try:
            targets.add(('ch', int(cid)))
        except (TypeError, ValueError):
            if str(cid).strip():
                targets.add(('ch', str(cid).strip()))
    for url in _json_items(tariff.get('delivery_urls')):
        clean_url = str(url or '').strip().rstrip('/')
        if clean_url:
            targets.add(('url', clean_url))
    return targets


async def _user_active_access_targets(db: Database, user_id: int) -> set[tuple[str, int | str]]:
    """Return channels and delivery links the user currently holds active access to."""
    purchases = await db.read(
        """SELECT p.id AS purchase_id, o.channels, o.delivery_urls
           FROM purchases p
           JOIN orders o ON o.id=p.order_id
           WHERE p.user_id=?
             AND p.revoked_by_admin=0
             AND o.status='paid'
             AND o.refund_requested_at IS NULL
             AND (p.expires_at IS NULL OR p.expires_at>?)""",
        (user_id, now()),
        many=True,
    )
    active: set[tuple[str, int | str]] = set()
    for purchase in purchases:
        grants = await db.read(
            'SELECT chat_id, state FROM grants WHERE purchase_id=? AND superseded_at IS NULL',
            (purchase['purchase_id'],),
            many=True,
        )
        if grants:
            for grant in grants:
                if grant['state'] not in ('revoked', 'expired'):
                    active.add(('ch', int(grant['chat_id'])))
        else:
            for cid in _json_items(purchase['channels']):
                try:
                    active.add(('ch', int(cid)))
                except (TypeError, ValueError):
                    pass
        for url in _json_items(purchase['delivery_urls']):
            clean_url = str(url or '').strip().rstrip('/')
            if clean_url:
                active.add(('url', clean_url))
    return active


def order_amount_label(order: dict) -> str:
    if order['provider'] == 'stars':
        return f"{order['amount_stars']} ⭐ (~{order['amount_rub']} ₽)"
    return f"{order['amount_rub']} ₽"


async def paying_perk_rows(shop: Shop, db: Database, user_id: int, *, open_card: bool = False) -> list[tuple]:
    """Return buyer-only upgrade inline rows."""
    if not await shop.is_paying_user(user_id):
        return []
    rows: list[tuple] = []
    offers = await shop.upgrade_offers(user_id)
    for offer in offers:
        short_name = button_tariff_name(offer['tariff']['title'])
        style = 'primary' if offer['kind'] == 'DIAMOND' else 'success'
        if open_card:
            rows.append((cb(f"⚡ Апгрейд до {short_name}", f"tariff:{offer['tariff']['id']}", style=style),))
            continue
        promo_rub, _, promo_code = await shop.user_price(user_id, offer['tariff'])
        if promo_code and promo_rub < offer['rub']:
            rows.append((
                cb(
                    f"🎁 {short_name} по промокоду — {fmt_rub(promo_rub)} ₽ ({promo_code})",
                    f"pay_options:{offer['tariff']['id']}",
                    style=style,
                ),
            ))
            continue
        applied_credit = offer.get('saved_rub', offer['credit_rub'])
        credit_note = '' if offer.get('fixed_price') else f' (зачёт {fmt_rub(applied_credit)} ₽)'
        rows.append((
            cb(
                f"⚡ Апгрейд до {short_name} — {fmt_rub(offer['rub'])} ₽{credit_note}",
                f"up_pay_options:{offer['tariff']['id']}",
                style=style,
            ),
        ))
    return rows


async def dispatch_whale_alerts(bot, db: Database, config: Config | None) -> int:
    """Notify admins on paid purchases and flag VIP/whale payments once per order."""
    alerts_sent = 0
    async with _lock_for(db, '_whale_alerts_lock'):
        purchase_alerts = (await db.setting('purchase_alerts_enabled') or {}).get('value', '1') == '1'
        rows = await db.read(
            """SELECT o.*, o.rowid AS ord_rowid, COALESCE(o.paid_at, o.created_at) AS ord_ts,
                      COALESCE(t.tier, '') AS tariff_tier, u.username, u.name AS user_name,
                      pt.project_name AS partner_name
               FROM orders o
               LEFT JOIN users u ON u.user_id = o.user_id
               LEFT JOIN tariffs t ON t.id = o.tariff_id
               LEFT JOIN partners pt ON pt.user_id = o.partner_id
               WHERE o.provider!='admin'
                 AND o.status='paid'
                 AND o.refund_requested_at IS NULL
                 AND o.whale_alert_sent=0
               ORDER BY COALESCE(o.paid_at, o.created_at), o.rowid
               LIMIT 25""",
            (),
            many=True,
        )
        for order in rows:
            ltv_row = await db.read(
                """SELECT COALESCE(SUM(amount_rub), 0) AS total, COUNT(*) AS orders_cnt
                   FROM orders
                   WHERE user_id=? AND status='paid' AND provider!='admin' AND refund_requested_at IS NULL
                     AND (
                         COALESCE(paid_at, created_at) < ?
                         OR (COALESCE(paid_at, created_at) = ? AND rowid <= ?)
                     )""",
                (order['user_id'], order['ord_ts'], order['ord_ts'], order['ord_rowid']),
            )
            ltv = int((ltv_row or {}).get('total') or 0)
            orders_cnt = int((ltv_row or {}).get('orders_cnt') or 1)
            prev_ltv = ltv - int(order['amount_rub'])
            tier_kind = tariff_tier_kind(order['title'], order.get('tariff_tier', ''))
            reasons = []
            if tier_kind in ('ultra', 'diamond'):
                reasons.append('VIP-тариф')
            if order['amount_rub'] >= 1000:
                reasons.append('Чек ≥ 1 000 ₽')
            if prev_ltv < 1500 <= ltv:
                reasons.append('LTV ≥ 1 500 ₽')

            if not reasons and not purchase_alerts:
                await db.execute('UPDATE orders SET whale_alert_sent=1 WHERE id=?', (order['id'],))
                continue
            if not config or not config.admin_ids:
                continue

            uname = '@' + esc(order['username']) if order.get('username') else 'без username'
            provider_label = PROVIDERS.get(order['provider'], order['provider'])
            kind_note = (
                ' · ⚡ апгрейд' if order.get('order_kind') == 'upgrade'
                else ' · ⭐ микрооффер' if order.get('order_kind') == 'micro_offer'
                else ''
            )
            lines = [
                '🐋 <b>РАДАР КИТОВ · НОВЫЙ VIP-ПЛАТЁЖ</b>' if reasons else '💳 <b>НОВАЯ ПОКУПКА</b>',
                '',
            ]
            if reasons:
                lines.append(f"🏷 Триггер: <b>{esc(' · '.join(reasons))}</b>")
            lines.extend([
                f"👤 Клиент: <b>{esc((order.get('user_name') or 'Пользователь')[:80])}</b> ({uname})",
                f"🆔 ID: <code>{order['user_id']}</code>",
                f"📦 Покупка: <b>{esc(order['title'][:120])}</b>{kind_note}",
                f"💳 Сумма платежа: <b>{order_amount_label(order)}</b> · {esc(provider_label)}",
            ])
            if order.get('promo_code'):
                lines.append(f"🎫 Промокод: <code>{esc(order['promo_code'])}</code>")
            if order.get('partner_id'):
                partner_name = (order.get('partner_name') or str(order['partner_id']))[:60]
                lines.append(
                    f"🤝 Партнёр: <b>{esc(partner_name)}</b> ({int(order.get('partner_share_pct') or 0)}%)"
                )
            lines.append(f'💰 Покупок: <b>{orders_cnt}</b> · Суммарный LTV: <b>{ltv} ₽</b>')
            alert_text = '\n'.join(lines)
            markup = kb(
                (cb('👤 Профиль клиента', f"adm:user:{order['user_id']}"),
                 cb('💳 Открыть заказ', f"adm:order:{order['id']}")),
            )
            delivered_any = False
            for admin_id in config.admin_ids:
                if await safe_send(bot, admin_id, alert_text, markup):
                    delivered_any = True
            if delivered_any:
                await db.execute('UPDATE orders SET whale_alert_sent=1 WHERE id=?', (order['id'],))
                alerts_sent += 1
    return alerts_sent


async def dispatch_partner_purchase_alerts(bot, db: Database) -> int:
    """Deliver each newly credited sale to its partner's private chat."""
    orders = await db.read("""SELECT o.id,o.provider,o.partner_id,o.partner_rub,o.partner_stars,o.partner_alert_due_at
        FROM orders o JOIN partners p ON p.user_id=o.partner_id AND p.status='active'
        WHERE o.status='paid' AND o.refund_requested_at IS NULL AND o.partner_alert_due_at<=?
        ORDER BY o.partner_alert_due_at,o.id LIMIT 25""", (now(),), many=True)
    sent = 0
    for order in orders:
        order_id = order['id']
        retry_at = in_seconds(60)
        claimed = await db.execute("""UPDATE orders SET partner_alert_due_at=?
            WHERE id=? AND partner_alert_due_at=? AND status='paid' AND refund_requested_at IS NULL
              AND partner_id IN (SELECT user_id FROM partners WHERE status='active')""",
            (retry_at, order_id, order['partner_alert_due_at']))
        if not claimed:
            continue

        stars = order['provider'] == 'stars'
        share = f"{fmt_rub(order['partner_stars'])} ⭐" if stars else f"{fmt_money(order['partner_rub'])} ₽"
        text = (
            f'🤝 Твоя доля с продажи · <b>≈ {share}</b>\n\n'
            'При выводе возможна комиссия сервиса.'
        )
        try:
            await _deliver_html(bot, order['partner_id'], text)
        except TelegramRetryAfter as exc:
            await db.execute('UPDATE orders SET partner_alert_due_at=? WHERE id=? AND partner_alert_due_at=?',
                             (in_seconds(max(60, exc.retry_after)), order_id, retry_at))
            break
        except Exception as exc:
            if not is_permanent_delivery_error(exc):
                log.info('Partner purchase alert for order %s deferred: %s', order_id, type(exc).__name__)
                continue
        else:
            sent += 1
        await db.execute('UPDATE orders SET partner_alert_due_at=NULL WHERE id=? AND partner_alert_due_at=?',
                         (order_id, retry_at))
    return sent


async def send_expiry_upsell_if_needed(bot, db: Database, shop: Shop, purchase_id: int) -> bool:
    """Push a single upgrade DM when all grants of a temporary paid purchase finish expiring."""
    enabled, _ = await upgrade_settings(db)
    if not enabled:
        return False
    purchase = await db.read(
        """SELECT p.*, o.provider, o.status AS order_status, o.refund_requested_at, o.duration_days
           FROM purchases p JOIN orders o ON o.id=p.order_id
           WHERE p.id=?""",
        (purchase_id,),
    )
    if (not purchase or purchase['expiry_notice_sent'] or purchase['provider'] == 'admin'
            or purchase['order_status'] != 'paid' or purchase['refund_requested_at']
            or purchase.get('revoked_by_admin')):
        return False

    remaining = await db.read(
        "SELECT 1 FROM grants WHERE purchase_id=? AND state NOT IN ('expired','revoked') LIMIT 1",
        (purchase_id,),
    )
    if remaining:
        return False

    has_active_cover = await db.read(
        """SELECT 1 FROM purchases p2
           JOIN orders o2 ON o2.id=p2.order_id
           LEFT JOIN tariffs t2 ON t2.id=p2.tariff_id
           WHERE p2.user_id=? AND p2.id!=?
             AND p2.revoked_by_admin=0
             AND o2.status='paid' AND o2.refund_requested_at IS NULL
             AND (p2.expires_at IS NULL OR p2.expires_at>?)
             AND (
                 CASE LOWER(COALESCE(t2.tier, ''))
                     WHEN 'ultra' THEN 1
                     WHEN 'diamond' THEN 1
                     WHEN 'regular' THEN (
                         CASE WHEN p2.expires_at IS NULL AND (
                             UPPER(p2.title) LIKE '%BLACK%'
                             OR COALESCE(t2.rub, o2.amount_rub, 0) >= 2490
                         ) THEN 1 ELSE 0 END
                     )
                     ELSE (
                         UNICODE_UPPER(p2.title) LIKE '%ULTRA%'
                         OR UNICODE_UPPER(p2.title) LIKE '%DIAMOND%'
                         OR UNICODE_UPPER(p2.title) LIKE '%VIP MAX%'
                         OR REPLACE(UNICODE_UPPER(p2.title), 'Ё', 'Е') LIKE '%ВСЕ СРАЗУ%'
                         OR (p2.expires_at IS NULL AND (
                             UPPER(p2.title) LIKE '%BLACK%'
                             OR COALESCE(t2.rub, o2.amount_rub, 0) >= 2490
                         ))
                     )
                 END = 1
                 OR EXISTS (
                     SELECT 1 FROM grants g1 JOIN grants g2 ON g2.chat_id=g1.chat_id
                     WHERE g1.purchase_id=? AND g2.purchase_id=p2.id
                       AND g2.state NOT IN ('expired','revoked')
                 )
             )
           LIMIT 1""",
        (purchase['user_id'], purchase_id, now(), purchase_id),
    )
    if has_active_cover:
        await db.execute('UPDATE purchases SET expiry_notice_sent=1 WHERE id=? AND expiry_notice_sent=0', (purchase_id,))
        return False

    claimed = await db.execute(
        'UPDATE purchases SET expiry_notice_sent=1 WHERE id=? AND expiry_notice_sent=0',
        (purchase_id,),
    )
    if not claimed:
        return False

    offers = await shop.upgrade_offers(purchase['user_id'])
    offer = next((item for item in offers if item['kind'] == 'ULTRA'), offers[0] if offers else None)
    if offer:
        applied_credit = offer.get('saved_rub', offer['credit_rub'])
        expired_heading = (
            '⏳ <b>Твой 24ч доступ закрыт:</b>'
            if purchase.get('duration_days') == 1
            else '⏳ <b>Срок твоего доступа завершён:</b>'
        )
        price_intro = (
            f"🔥 Весь пакет <b>«{esc(offer['tariff']['title'])}»</b> доступен навсегда.\n"
            if offer.get('fixed_price') else
            f"🔥 Забирай <b>{esc(offer['tariff']['title'])}</b> <b>НАВСЕГДА</b> — "
            f"при апгрейде зачтём <b>{fmt_rub(applied_credit)} ₽</b> из прошлых покупок.\n"
        )
        text = (
            f"{expired_heading}\n{esc(purchase['title'])}\n\n{price_intro}"
            f"💳 Твоя доплата — <b>{fmt_rub(offer['rub'])} ₽</b> "
            f"(вместо {fmt_rub(offer['tariff']['rub'])} ₽)."
        )
        markup = kb((cb(f"⚡ Забрать навсегда за {fmt_rub(offer['rub'])} ₽", f"up_pay_options:{offer['tariff']['id']}", style='success'),))
    else:
        text = (
            f"⏳ <b>Срок твоего доступа завершён:</b>\n{esc(purchase['title'])}\n\n"
            "🔓 Хочешь вернуть доступ без ограничений по времени? Открой каталог и выбери постоянный тариф 👇"
        )
        markup = kb((cb('🔐 Открыть каталог', 'catalog', style='success'),))
    touch_id = await claim_marketing_touch(db, purchase['user_id'], 'expired')
    if touch_id is None:
        return await safe_send(bot, purchase['user_id'],
                               f"⏳ <b>Срок доступа завершён.</b>\n{esc(purchase['title'])}")
    return await send_campaign(bot, db, purchase['user_id'], touch_id, text, markup)


async def _find_entry_tariff(shop: Shop) -> dict | None:
    """Return the cheapest available tariff in the catalog."""
    deliverable = (tariff for tariff in await shop.catalogs() if tariff_is_available(tariff))
    return min(deliverable, key=lambda tariff: (tariff['rub'], tariff['stars'], tariff['id']), default=None)


def _find_ultra_tariff(tariffs: list[dict]) -> dict | None:
    return next(
        (t for t in tariffs
         if tariff_tier_kind(t['title'], t.get('tier', '')) == 'ultra' and tariff_is_available(t)),
        None,
    )


def _upgrade_offer_buttons(offers: list[dict]) -> list[tuple]:
    rows = []
    for item in offers:
        title = button_tariff_name(item['tariff']['title'], item['tariff']['title'], max_len=26)
        if item['kind'] == 'ULTRA':
            label = f"🔥 Апгрейд до «{title}» · Доплатить {fmt_rub(item['rub'])} ₽"
        else:
            emoji = '👑' if item['kind'] == 'DIAMOND' else '⚡'
            label = f"{emoji} {title} · Доплатить {fmt_rub(item['rub'])} ₽"
        rows.append((cb(label, f"up_pay_options:{item['tariff']['id']}",
                        style='success' if item['kind'] == 'ULTRA' else 'primary'),))
    return rows


def _target_tier_sql(alias: str) -> str:
    return f"""CASE LOWER(COALESCE({alias}.tier, ''))
        WHEN 'regular' THEN ''
        WHEN 'ultra' THEN 'ultra'
        WHEN 'diamond' THEN 'diamond'
        ELSE CASE
            WHEN UPPER(COALESCE({alias}.title, '')) LIKE '%DIAMOND%'
              OR UNICODE_UPPER(COALESCE({alias}.title, '')) LIKE '%VIP MAX%' THEN 'diamond'
            WHEN UPPER(COALESCE({alias}.title, '')) LIKE '%ULTRA%'
              OR REPLACE(UNICODE_UPPER(COALESCE({alias}.title, '')), 'Ё', 'Е') LIKE '%ВСЕ СРАЗУ%' THEN 'ultra'
            ELSE ''
        END
    END"""


_OWNED_COVER_TIER_SQL = """CASE LOWER(COALESCE(t2.tier, ''))
    WHEN 'regular' THEN (
        CASE WHEN p2.expires_at IS NULL AND (
            UPPER(p2.title) LIKE '%BLACK%' OR COALESCE(t2.rub, o2.amount_rub, 0) >= 2490
        ) THEN 'diamond' ELSE '' END
    )
    WHEN 'ultra' THEN 'ultra'
    WHEN 'diamond' THEN 'diamond'
    ELSE CASE
        WHEN UPPER(p2.title) LIKE '%DIAMOND%' OR UNICODE_UPPER(p2.title) LIKE '%VIP MAX%' THEN 'diamond'
        WHEN p2.expires_at IS NULL AND (
            UPPER(p2.title) LIKE '%BLACK%' OR COALESCE(t2.rub, o2.amount_rub, 0) >= 2490
        ) THEN 'diamond'
        WHEN UPPER(p2.title) LIKE '%ULTRA%'
          OR REPLACE(UNICODE_UPPER(p2.title), 'Ё', 'Е') LIKE '%ВСЕ СРАЗУ%' THEN 'ultra'
        ELSE ''
    END
END"""


def _tariff_eligible_for_user_sql(user_id_sql: str, tariff_alias: str) -> str:
    target_tier = _target_tier_sql(tariff_alias)
    return f"""NOT EXISTS (
        SELECT 1 FROM orders rv WHERE rv.user_id={user_id_sql} AND rv.status='review'
    )
    AND NOT EXISTS (
        SELECT 1 FROM purchases p2
        JOIN orders o2 ON o2.id=p2.order_id
        LEFT JOIN tariffs t2 ON t2.id=p2.tariff_id
        WHERE p2.user_id={user_id_sql}
          AND p2.revoked_by_admin=0
          AND o2.status='paid'
          AND o2.provider!='admin'
          AND o2.refund_requested_at IS NULL
          AND (p2.expires_at IS NULL OR p2.expires_at>:now)
          AND (
              p2.tariff_id={tariff_alias}.id
              OR ({_OWNED_COVER_TIER_SQL})='diamond'
              OR (({_OWNED_COVER_TIER_SQL})='ultra' AND ({target_tier})!='diamond')
          )
    )"""


def _cart_started_at(alias: str) -> str:
    # A reserved Stars checkout must finish before a cart reminder can be sent.
    return f"""CASE
        WHEN {alias}.provider='stars' AND {alias}.checkout_id!='' AND {alias}.checkout_until IS NOT NULL
            THEN {alias}.checkout_until
        WHEN {alias}.provider='stars' THEN {alias}.checkout_shown_at
        WHEN {alias}.provider NOT IN ('manual', 'admin') AND {alias}.external_id!='' AND {alias}.payment_url!=''
            THEN COALESCE({alias}.invoice_sent_at, {alias}.created_at)
    END"""


async def dispatch_abandoned_cart_reminders(
    bot, db: Database, shop: Shop, *, min_age_seconds: int = 900, limit: int = 10
) -> int:
    """Follow up on displayed Stars checkouts and issued external invoices."""
    attempted = _cart_started_at('o')
    newer_attempted = _cart_started_at('o2')
    due = f"""{attempted} BETWEEN :max_age AND CASE
        WHEN o.provider='stars' AND o.checkout_id!='' AND o.checkout_until IS NOT NULL THEN :now
        ELSE :min_age END"""
    min_age = in_seconds(-min_age_seconds)
    max_age = in_seconds(-4 * 3600)
    day_cutoff = in_seconds(-86400)
    sent = 0
    async with _lock_for(db):
        rows = await db.read(
            f"""SELECT o.*
               FROM orders o
               JOIN users u ON u.user_id=o.user_id
               JOIN tariffs t ON t.id=o.tariff_id AND t.active=1
               WHERE {marketing_ready_sql('u.user_id')}
                 AND (u.promo_push_retry_at IS NULL OR u.promo_push_retry_at<=:now)
                 AND {due}
                 AND o.cart_reminder_sent=0 AND o.refund_requested_at IS NULL
                 AND o.id = (
                   SELECT o2.id FROM orders o2
                   WHERE o2.user_id=o.user_id
                     AND o2.status IN ('pending', 'expired')
                     AND {newer_attempted} IS NOT NULL
                     AND o2.order_kind IN ('tariff', 'upgrade')
                   ORDER BY o2.created_at DESC, o2.rowid DESC
                   LIMIT 1
               )
               AND {_tariff_eligible_for_user_sql('o.user_id', 't')}
               AND NOT EXISTS (
                   SELECT 1 FROM orders r
                   WHERE r.user_id=o.user_id AND r.cart_reminder_sent=1
                     AND r.created_at>=:day_cutoff
               )
               AND NOT EXISTS (
                   SELECT 1 FROM campaign_touches c
                   WHERE c.user_id=o.user_id AND c.campaign='cart' AND c.sent_at>=:day_cutoff
               )
               ORDER BY {attempted} ASC
               LIMIT :limit""",
            {'max_age': max_age, 'min_age': min_age, 'now': now(), 'day_cutoff': day_cutoff, 'limit': limit},
            many=True,
        )
        if not rows:
            return 0
        entry = await _find_entry_tariff(shop)
        for order in rows:
            tariff = await shop.get_tariff(order['tariff_id'])
            if not tariff_is_available(tariff):
                continue
            claimed = await claim_marketing_touch(
                db, order['user_id'], 'cart',
                f"""UPDATE orders AS o SET cart_reminder_sent=1
                   WHERE id=:id AND status IN ('pending', 'expired')
                   AND cart_reminder_sent=0 AND refund_requested_at IS NULL
                   AND {due}
                   AND EXISTS (
                       SELECT 1 FROM tariffs t WHERE t.id=o.tariff_id AND t.active=1
                         AND {_tariff_eligible_for_user_sql('o.user_id', 't')}
                   )
                   AND NOT EXISTS (SELECT 1 FROM orders o2 WHERE o2.user_id=o.user_id AND
                       (o2.status='review'
                        OR (o2.status IN ('pending', 'expired') AND o2.order_kind IN ('tariff', 'upgrade')
                            AND {newer_attempted} IS NOT NULL
                            AND (o2.created_at>o.created_at OR
                                 (o2.created_at=o.created_at AND o2.rowid>o.rowid)))))""",
                {'id': order['id'], 'max_age': max_age, 'min_age': min_age, 'now': now()},
            )
            if not claimed:
                continue
            buttons: list[tuple] = []
            promo_note = ''
            quick_promo = None
            current_rub, current_stars, active_code = await shop.user_price(order['user_id'], tariff)
            upgrades = await shop.upgrade_offers(order['user_id'])
            upgrade = next((item for item in upgrades if item['tariff']['id'] == tariff['id']), None)
            is_upgrade = order['order_kind'] == 'upgrade'
            if is_upgrade:
                if not upgrade:
                    await discard_marketing_touch(db, claimed)
                    continue
                current_rub, current_stars = upgrade['rub'], upgrade['stars']
            elif upgrade and upgrade['rub'] < current_rub:
                is_upgrade = True
                current_rub, current_stars = upgrade['rub'], upgrade['stars']
            disc_rub = current_rub
            if order['tariff_id']:
                pay_cb = (
                    f"up_pay_options:{order['tariff_id']}"
                    if is_upgrade else f"pay_options:{order['tariff_id']}"
                )
                if not is_upgrade and not active_code:
                    quick_promo, _, _ = await available_quick_promo(db, order['user_id'])
                    if quick_promo:
                        disc_rub, _ = price_with_promo(
                            current_rub, current_stars,
                            quick_promo['discount'], int(quick_promo.get('discount_percent') or 0),
                        )
                if quick_promo and disc_rub < current_rub:
                    d_label = promo_discount_label(quick_promo)
                    promo_note = (
                        f"\n\n🎁 <b>Скидка {d_label} по коду <code>{esc(quick_promo['code'])}</code>:</b> "
                        f"итого <b>{fmt_rub(disc_rub)} ₽</b> вместо {fmt_rub(current_rub)} ₽."
                    )
                    buttons.append((cb(
                        f"🎁 К оплате со скидкой · {fmt_rub(disc_rub)} ₽",
                        f"claim_pay:{order['tariff_id']}:{quick_promo['code']}",
                        style='success',
                    ),))
                else:
                    cta_prefix = '⚡ Завершить апгрейд' if is_upgrade else '💳 К оплате'
                    buttons.append((cb(f"{cta_prefix} · {fmt_rub(current_rub)} ₽", pay_cb, style='success'),))
            entry_rub = (await shop.user_price(order['user_id'], entry))[0] if entry else 0
            entry_cb = f"pay_options:{entry['id']}" if entry else ''
            if entry and quick_promo:
                entry_disc_rub, _ = price_with_promo(
                    entry_rub, entry['stars'],
                    quick_promo['discount'], int(quick_promo.get('discount_percent') or 0),
                )
                if entry_disc_rub < entry_rub:
                    entry_rub = entry_disc_rub
                    entry_cb = f"claim_pay:{entry['id']}:{quick_promo['code']}"
            has_entry = bool(
                entry and entry['id'] != order['tariff_id'] and 0 < entry_rub < disc_rub
                and not await shop.purchase_block(order['user_id'], entry['id'])
            )
            if has_entry:
                entry_name = button_tariff_name(entry['title'], 'Другой раздел', max_len=20)
                buttons.append((cb(f"{entry_name} · {fmt_rub(entry_rub)} ₽", entry_cb),))
            buttons.append((cb('📂 Вернуться в каталог', 'catalog'),))
            if is_upgrade and upgrade and not upgrade.get('fixed_price'):
                applied_credit = upgrade.get('saved_rub', upgrade['credit_rub'])
                promo_note = f"\n\n⚡ Зачёт прошлых оплат · <b>{fmt_rub(applied_credit)} ₽</b>."
            text = (
                f"💳 <b>Оплата пока не подтверждена</b>\n\n{esc(tariff['title'])}\n"
                "Открой оформление, чтобы продолжить или выбрать способ оплаты."
                f"{promo_note}"
            )
            if await send_campaign(bot, db, order['user_id'], claimed, text, kb(*buttons)):
                sent += 1
    return sent


def _ultra_upsell_button(ultra: dict, ultra_rub: int, diff: int | None = None,
                         *, callback_data: str | None = None) -> tuple:
    """Format an upsell button dynamically from the Ultra tariff's title, duration, and channel count."""
    u_name = button_tariff_name(ultra.get('title'), 'VIP')
    u_term = duration_phrase(ultra.get('duration_days'))
    u_ch = tariff_channel_count(ultra)
    scope = plural_channels(u_ch) if u_ch > 1 else u_term
    if diff is not None and diff <= 550:
        label = f"⭐️ Или {u_name} ({scope}, +{fmt_rub(diff)} ₽)" if u_ch > 1 else f"⭐️ Или {u_name} (+{fmt_rub(diff)} ₽)"
    elif diff is not None:
        label = f"⭐️ {u_name} · {u_term} · {fmt_rub(ultra_rub)} ₽"
    else:
        label = f"🔥 Забрать {u_name} ({scope}) · {fmt_rub(ultra_rub)} ₽"
    return (cb(label, callback_data or f"tariff:{ultra['id']}", style='primary'),)


async def dispatch_tariff_view_reminders(
    bot,
    db: Database,
    shop: Shop,
    *,
    min_age_seconds: int = 720,
    limit: int = 20,
) -> int:
    """Follow up after a tariff or payment screen view without an actual payment attempt."""
    order_eligible = f"""NOT EXISTS (
        SELECT 1 FROM orders p WHERE p.user_id=u.user_id
          AND (p.status='review' OR (
              p.status IN ('pending','expired') AND p.order_kind IN ('tariff','upgrade')
              AND {_cart_started_at('p')} IS NOT NULL AND (
                  {_cart_started_at('p')}>=u.last_viewed_at
                  OR (p.status='pending' AND p.created_at>=:recent_checkout)
                  OR (p.cart_reminder_sent=1 AND p.created_at>=:max_age)
              )
          ))
    )"""
    sent = 0
    async with _lock_for(db):
        window = {
            'min_age': in_seconds(-min_age_seconds), 'max_age': in_seconds(-24 * 3600),
            'recent_checkout': in_seconds(-4 * 3600), 'now': now(),
        }
        rows = await db.read(
            f"""SELECT u.user_id, u.last_viewed_tariff_id, u.last_viewed_at
               FROM users u
               JOIN tariffs t ON t.id=u.last_viewed_tariff_id AND t.active=1
               WHERE u.view_reminder_sent=0
                 AND u.last_viewed_at BETWEEN :max_age AND :min_age
                 AND {order_eligible}
                 AND {_tariff_eligible_for_user_sql('u.user_id', 't')}
                 AND {marketing_ready_sql('u.user_id')}
               ORDER BY u.last_viewed_at ASC
               LIMIT :limit""",
            {**window, 'limit': limit},
            many=True,
        )
        if not rows:
            return 0
        catalogs = await shop.catalogs()
        ultra = _find_ultra_tariff(catalogs)
        for row in rows:
            tid = row['last_viewed_tariff_id']
            tariff = await shop.get_tariff(tid)
            if not tariff_is_available(tariff):
                continue
            claimed = await claim_marketing_touch(
                db, row['user_id'], 'view',
                f"""UPDATE users AS u SET view_reminder_sent=1, view_reminder_sent_at=:timestamp
                   WHERE user_id=:user_id AND view_reminder_sent=0
                     AND last_viewed_tariff_id=:last_viewed_tariff_id AND last_viewed_at=:last_viewed_at
                     AND {order_eligible}
                     AND EXISTS (
                         SELECT 1 FROM tariffs t WHERE t.id=u.last_viewed_tariff_id AND t.active=1
                           AND {_tariff_eligible_for_user_sql('u.user_id', 't')}
                     )""",
                {**window, **row, 'timestamp': now()},
            )
            if not claimed:
                continue
            viewed_rub, viewed_stars, active_code = await shop.user_price(row['user_id'], tariff)
            upgrades = await shop.upgrade_offers(row['user_id'])
            is_paying = await shop.is_paying_user(row['user_id'])
            upgrade = next((item for item in upgrades if item['tariff']['id'] == tid), None)
            effective_upgrade = upgrade if (upgrade and upgrade['rub'] < viewed_rub) else None
            ultra_offer = next((item for item in upgrades if item['kind'] == 'ULTRA'), None)
            already_has_ultra_or_above = is_paying and ultra_offer is None
            buttons: list[tuple] = []
            if effective_upgrade:
                applied_credit = effective_upgrade.get('saved_rub', effective_upgrade['credit_rub'])
                credit_note = (
                    '' if effective_upgrade.get('fixed_price') else
                    f' с зачётом <b>{fmt_rub(applied_credit)} ₽</b> из прошлых оплат'
                )
                buttons.append((cb(
                    f"⚡ Оформить апгрейд · {fmt_rub(effective_upgrade['rub'])} ₽",
                    f'up_pay_options:{tid}',
                    style='success',
                ),))
                text = (
                    f"👀 <b>Ты смотрел апгрейд</b>\n\n{esc(tariff['title'])}\n"
                    f"Можно доплатить <b>{fmt_rub(effective_upgrade['rub'])} ₽</b>{credit_note} "
                    f"(вместо {fmt_rub(tariff['rub'])} ₽)."
                )
            else:
                promo_note = ''
                quick_promo = None
                disc_rub = viewed_rub
                if not active_code and viewed_rub:
                    quick_promo, _, _ = await available_quick_promo(db, row['user_id'])
                    if quick_promo:
                        disc_rub, _ = price_with_promo(
                            viewed_rub, viewed_stars,
                            quick_promo['discount'], int(quick_promo.get('discount_percent') or 0),
                        )
                if quick_promo and disc_rub < viewed_rub:
                    d_label = promo_discount_label(quick_promo)
                    promo_note = (
                        f"\n\n🎁 <b>Скидка {d_label} по коду <code>{esc(quick_promo['code'])}</code>:</b> "
                        f"доступ выйдет <b>{fmt_rub(disc_rub)} ₽</b> вместо {fmt_rub(viewed_rub)} ₽."
                    )
                    buttons.append((cb(
                        f"🎁 Забрать со скидкой {d_label} · {fmt_rub(disc_rub)} ₽",
                        f"claim_pay:{tid}:{quick_promo['code']}",
                        style='success',
                    ),))
                else:
                    buttons.append((cb(
                        f"💳 Вернуться к оплате · {fmt_rub(viewed_rub)} ₽",
                        f'pay_options:{tid}',
                        style='success',
                    ),))
                if ultra and ultra['id'] != tid and not already_has_ultra_or_above:
                    ultra_rub = (await shop.user_price(row['user_id'], ultra))[0]
                    ultra_cb = f"pay_options:{ultra['id']}"
                    if ultra_offer and ultra_offer['tariff']['id'] == ultra['id'] and ultra_offer['rub'] < ultra_rub:
                        ultra_rub = ultra_offer['rub']
                        ultra_cb = f"up_pay_options:{ultra['id']}"
                    buttons.append((cb(
                        f"👑 {button_tariff_name(ultra['title'], max_len=23)} · {fmt_rub(ultra_rub)} ₽",
                        ultra_cb,
                    ),))
                text = (
                    f"👀 <b>Ты смотрел этот раздел</b>\n\n{esc(tariff['title'])}\n"
                    "Можно вернуться к оформлению и посмотреть доступные способы оплаты."
                    f"{promo_note}"
                )
            buttons.append((cb('📂 Открыть каталог', 'catalog'),))
            if await send_campaign(bot, db, row['user_id'], claimed, text, kb(*buttons)):
                sent += 1
    return sent


async def dispatch_trial_upsell_touchpoints(
    bot,
    db: Database,
    shop: Shop,
    *,
    post_join_delay_seconds: int = 1200,
    unjoined_delay_seconds: int = 2 * 3600,
    pre_expiry_window_seconds: int = 10800,
    long_pass_expiry_window_seconds: int = 86400,
    limit: int = 20,
    include_pre_expiry: bool = True,
) -> int:
    """Send a post-join upgrade offer and a reminder before a paid pass expires."""
    enabled, _ = await upgrade_settings(db)
    if not enabled:
        return 0
    sent = 0
    async with _lock_for(db):
        current = now()
        joined_cutoff = in_seconds(-post_join_delay_seconds)
        unjoined_cutoff = in_seconds(-unjoined_delay_seconds)
        pre_expiry_cutoff = in_seconds(pre_expiry_window_seconds)

        # 1) ~20m after joining, or 2h after notice_sent_at if links weren't used yet
        post_join_rows = await db.read(
            f"""SELECT p.id, p.user_id, p.title, p.expires_at,
                      o.channels AS order_channels, o.delivery_urls AS order_urls,
                      CASE
                          WHEN o.delivery_urls='[]' AND NOT EXISTS (
                              SELECT 1 FROM grants g
                              WHERE g.purchase_id=p.id AND (g.state='joined' OR g.joined_at IS NOT NULL)
                          ) THEN 1
                          ELSE 0
                      END AS not_joined_yet
               FROM purchases p
               JOIN users u ON u.user_id=p.user_id
               JOIN orders o ON o.id=p.order_id
               LEFT JOIN tariffs t ON t.id=p.tariff_id
               WHERE o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL
                 AND o.order_kind IN ('tariff', 'micro_offer')
                 AND p.revoked_by_admin=0
                 AND p.post_join_upsell_sent=0
                 AND {marketing_ready_sql('u.user_id')}
                 AND LOWER(COALESCE(t.tier, '')) NOT IN ('ultra', 'diamond')
                 AND UPPER(p.title) NOT LIKE '%ULTRA%'
                 AND UPPER(p.title) NOT LIKE '%DIAMOND%'
                 AND UPPER(p.title) NOT LIKE '%BLACK%'
                 AND UNICODE_UPPER(p.title) NOT LIKE '%VIP MAX%'
                 AND REPLACE(UNICODE_UPPER(p.title), 'Ё', 'Е') NOT LIKE '%ВСЕ СРАЗУ%'
                 AND (
                     (o.duration_days BETWEEN 1 AND 3 AND p.expires_at IS NOT NULL AND p.expires_at>?)
                     OR (COALESCE(t.rub, o.amount_rub) < 1000 AND (p.expires_at IS NULL OR p.expires_at>?))
                 )
                 AND (
                     EXISTS (
                         SELECT 1 FROM grants g
                         WHERE g.purchase_id=p.id AND g.state='joined'
                           AND g.joined_at IS NOT NULL AND g.joined_at<=?
                     )
                     OR (
                         o.delivery_urls='[]' AND o.notice_sent=1 AND o.notice_sent_at IS NOT NULL
                         AND o.notice_sent_at<=?
                         AND EXISTS (
                             SELECT 1 FROM grants g
                             WHERE g.purchase_id=p.id AND g.state NOT IN ('expired','revoked')
                         )
                         AND NOT EXISTS (
                             SELECT 1 FROM grants g
                             WHERE g.purchase_id=p.id AND (g.state='joined' OR g.joined_at IS NOT NULL)
                         )
                     )
                     OR (o.delivery_urls!='[]' AND o.notice_sent=1 AND COALESCE(o.notice_sent_at,p.started_at)<=?)
                 )
               ORDER BY p.id ASC
               LIMIT ?""",
            (pre_expiry_cutoff, pre_expiry_cutoff, joined_cutoff, unjoined_cutoff, joined_cutoff, limit),
            many=True,
        )
        for row in post_join_rows:
            claimed = await claim_marketing_touch(
                db, row['user_id'], 'post_join',
                'UPDATE purchases SET post_join_upsell_sent=1 WHERE id=? AND post_join_upsell_sent=0',
                (row['id'],),
            )
            if not claimed:
                continue
            offers = await shop.upgrade_offers(row['user_id'])
            if not offers:
                await discard_marketing_touch(db, claimed)
                continue
            top = next((item for item in offers if item['kind'] == 'ULTRA'), offers[0])
            credit = top.get('saved_rub', top['credit_rub'])
            top_title = esc(top['tariff']['title'])
            top_base_rub = top['tariff'].get('rub', top['rub'] + credit)
            heading = (
                '⚡ <b>Доплата за полный доступ после покупки</b>'
                if top.get('fixed_price') else
                f"⚡ <b>При апгрейде зачтём {fmt_rub(credit)} ₽ из прошлых покупок</b>"
            )
            unjoined_note = (
                '\n🔗 <i>Ссылки на уже оплаченный канал всегда ждут в разделе «🔓 Мои доступы».</i>\n'
                if row.get('not_joined_yet') else ''
            )
            text = (
                f"{heading}\n"
                f"Бессрочный доступ <b>«{top_title}»</b> обойдётся в "
                f"<b>{fmt_rub(top['rub'])} ₽</b> вместо {fmt_rub(top_base_rub)} ₽.\n"
                f"{unjoined_note}"
                "👇 <b>Забрать доступ навсегда:</b>"
            )
            buttons = list(_upgrade_offer_buttons(offers))
            if row.get('not_joined_yet'):
                buttons.append((cb('🔓 Мои доступы', 'accesses'),))
            if await send_campaign(bot, db, row['user_id'], claimed, text, kb(*buttons)):
                sent += 1

        if not include_pre_expiry:
            return sent

        # Short passes get a 3h notice. Longer passes get a day to decide.
        pre_expiry_rows = await db.read(
            f"""SELECT p.id, p.user_id, p.title, p.expires_at
               FROM purchases p
               JOIN users u ON u.user_id=p.user_id
               JOIN orders o ON o.id=p.order_id
               WHERE o.status='paid' AND o.provider!='admin' AND o.refund_requested_at IS NULL
                 AND o.order_kind IN ('tariff', 'micro_offer') AND o.duration_days>0
                 AND p.revoked_by_admin=0 AND p.pre_expiry_upsell_sent=0
                 AND {marketing_ready_sql('u.user_id')}
                 AND p.expires_at>? AND p.expires_at<=CASE WHEN o.duration_days<=3 THEN ? ELSE ? END
                 AND NOT EXISTS (
                     SELECT 1 FROM purchases renewed
                     JOIN orders renewal ON renewal.id=renewed.order_id
                     WHERE renewed.user_id=p.user_id AND renewed.tariff_id=p.tariff_id
                       AND renewed.revoked_by_admin=0 AND renewal.status='paid' AND renewal.refund_requested_at IS NULL
                       AND (renewed.expires_at>p.expires_at OR renewed.expires_at IS NULL)
                 )
               ORDER BY p.expires_at ASC
               LIMIT ?""",
            (current, pre_expiry_cutoff, in_seconds(long_pass_expiry_window_seconds), limit),
            many=True,
        )
        for row in pre_expiry_rows:
            claimed = await claim_marketing_touch(
                db, row['user_id'], 'pre_expiry',
                'UPDATE purchases SET pre_expiry_upsell_sent=1 WHERE id=? AND pre_expiry_upsell_sent=0',
                (row['id'],),
            )
            if not claimed:
                continue
            has_active_cover = await db.read(
                """SELECT 1 FROM purchases p2
                   JOIN orders o2 ON o2.id=p2.order_id
                   LEFT JOIN tariffs t2 ON t2.id=p2.tariff_id
                   WHERE p2.user_id=? AND p2.id!=?
                     AND p2.revoked_by_admin=0
                     AND o2.status='paid' AND o2.refund_requested_at IS NULL
                     AND (p2.expires_at IS NULL OR p2.expires_at>?)
                     AND (
                         CASE LOWER(COALESCE(t2.tier, ''))
                             WHEN 'ultra' THEN 1
                             WHEN 'diamond' THEN 1
                             WHEN 'regular' THEN (
                                 CASE WHEN p2.expires_at IS NULL AND (
                                     UPPER(p2.title) LIKE '%BLACK%'
                                     OR COALESCE(t2.rub, o2.amount_rub, 0) >= 2490
                                 ) THEN 1 ELSE 0 END
                             )
                             ELSE (
                                 UNICODE_UPPER(p2.title) LIKE '%ULTRA%'
                                 OR UNICODE_UPPER(p2.title) LIKE '%DIAMOND%'
                                 OR UNICODE_UPPER(p2.title) LIKE '%VIP MAX%'
                                 OR REPLACE(UNICODE_UPPER(p2.title), 'Ё', 'Е') LIKE '%ВСЕ СРАЗУ%'
                                 OR (p2.expires_at IS NULL AND (
                                     UPPER(p2.title) LIKE '%BLACK%'
                                     OR COALESCE(t2.rub, o2.amount_rub, 0) >= 2490
                                 ))
                             )
                         END = 1
                     )
                   LIMIT 1""",
                (row['user_id'], row['id'], current),
            )
            if has_active_cover:
                await discard_marketing_touch(db, claimed)
                continue
            offers = await shop.upgrade_offers(row['user_id'])
            if not offers:
                await discard_marketing_touch(db, claimed)
                continue
            top = next((item for item in offers if item['kind'] == 'ULTRA'), offers[0])
            remaining = remaining_time_label(row['expires_at'])
            if not remaining:
                await discard_marketing_touch(db, claimed)
                continue
            credit_note = (
                '' if top.get('fixed_price') else
                f" с зачётом <b>{fmt_rub(top['saved_rub'])} ₽</b> из прошлых оплат"
            )
            text = (
                f"⏳ <b>Твой пропуск в «{esc(row['title'])}» истекает через {remaining}</b>\n"
                f"💡 Бессрочный пакет <b>«{esc(top['tariff']['title'])}»</b>{credit_note}. "
                f"Доплата — <b>{fmt_rub(top['rub'])} ₽</b>."
            )
            if await send_campaign(bot, db, row['user_id'], claimed, text, kb(*_upgrade_offer_buttons(offers))):
                sent += 1
    return sent


async def dispatch_cold_start_nudges(
    bot,
    db: Database,
    shop: Shop,
    *,
    min_age_seconds: int = 1200,
    max_age_seconds: int = 3 * 3600,
    limit: int = 15,
) -> int:
    """Nudge cold /start leads who opened zero tariff cards after 20 minutes."""
    if (await db.setting('cold_nudge_enabled') or {}).get('value') == '0':
        return 0
    min_age = in_seconds(-min_age_seconds)
    max_age = in_seconds(-max_age_seconds)
    sent = 0
    async with _lock_for(db):
        rows = await db.read(
            f"""SELECT u.user_id, u.name, COALESCE(u.is_premium, 0) AS is_premium
               FROM users u
               WHERE {marketing_ready_sql('u.user_id')}
                 AND COALESCE(u.cold_nudge_sent, 0)=0
                 AND COALESCE(u.promo_push_sent, 0)=0
                 AND (u.promo_push_retry_at IS NULL OR u.promo_push_retry_at<=?)
                 AND u.last_viewed_tariff_id IS NULL
                 AND u.first_start_at IS NOT NULL
                 AND u.first_start_at BETWEEN ? AND ?
                 AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id)
               ORDER BY u.first_start_at ASC, u.user_id
               LIMIT ?""",
            (now(), max_age, min_age, limit),
            many=True,
        )
        if not rows:
            return 0
        catalogs = await shop.catalogs()
        ultra = _find_ultra_tariff(catalogs)
        by_id = {tariff['id']: tariff for tariff in catalogs if tariff_is_available(tariff)}
        featured = [by_id[tariff_id] for tariff_id in (5, 1) if tariff_id in by_id]
        for row in rows:
            is_prem = bool(row.get('is_premium'))
            if not featured and not (is_prem and ultra):
                continue
            claimed = await claim_marketing_touch(
                db, row['user_id'], 'cold_nudge',
                """UPDATE users SET cold_nudge_sent=1
                   WHERE user_id=? AND cold_nudge_sent=0 AND promo_push_sent=0
                     AND (promo_push_retry_at IS NULL OR promo_push_retry_at<=?)
                     AND last_viewed_tariff_id IS NULL
                     AND NOT EXISTS (SELECT 1 FROM orders WHERE orders.user_id=users.user_id)""",
                (row['user_id'], now()),
            )
            if not claimed:
                continue
            user_name = esc(row['name']) if row.get('name') else 'друг'
            buttons: list[tuple] = []
            if is_prem and ultra:
                rub, stars, _ = await shop.user_price(row['user_id'], ultra)
                text = (
                    f"⭐️ <b>{user_name}, рекомендуем полный доступ ко всей базе</b>\n\n"
                    f"👑 <b>{esc(ultra['title'])}</b> · {duration_phrase(ultra['duration_days'])}.\n\n"
                    f"⚡ Разовая оплата: <b>{fmt_rub(rub)} ₽</b> (или {stars} ⭐)."
                )
                buttons.append((cb(f"🔥 Забрать «ВСЁ СРАЗУ» · {fmt_rub(rub)} ₽", f"tariff:{ultra['id']}", style='success'),))
                buttons.append((cb('📂 Открыть полный каталог', 'catalog'),))
            else:
                lines = ['👋 <b>Не определился с разделом?</b>', 'Вот варианты доступа:']
                for tariff in featured:
                    rub, _, _ = await shop.user_price(row['user_id'], tariff)
                    name = button_tariff_name(tariff['title'])
                    label = f"{name} · {fmt_rub(rub)} ₽"
                    style = 'success' if tariff['id'] == 5 else None
                    buttons.append((cb(label, f"tariff:{tariff['id']}", style=style),))
                    lines.append(f"• <b>{esc(tariff['title'])}</b> — {fmt_rub(rub)} ₽")
                buttons.append((cb('📂 Открыть полный каталог', 'catalog'),))
                text = '\n'.join(lines)
            if await send_campaign(bot, db, row['user_id'], claimed, text, kb(*buttons)):
                sent += 1
    return sent
