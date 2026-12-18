"""Private, one-time offers for leads who did not buy after Winback."""
from __future__ import annotations

import json
import logging
import re

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter

from .alerts import _lock_for
from .analytics import campaign_delivered, is_permanent_delivery_error, mark_permanent_delivery_block, marketing_ready_sql
from .db import DEFAULT_SETTINGS, Database, in_seconds, now
from .pushes import _is_permanent_delivery_error, _retry_at, _send_push_media, _send_push_text
from .service import MICRO_NO_PURCHASE, tariff_delivery
from .ui import cb, esc, fmt_rub, kb

log = logging.getLogger(__name__)

MICRO_FIELDS = {
    'delay_days': ('Отправлять через', 'дн.', 1, 30),
    'window_days': ('Окно отправки', 'дн.', 1, 14),
    'ttl_hours': ('Предложение действует', 'ч.', 1, 168),
}


async def micro_settings(db: Database) -> dict[str, str]:
    rows = await db.read("SELECT key,value FROM settings WHERE key GLOB 'micro_offer_*'", many=True)
    return {row['key'].removeprefix('micro_offer_'): row['value'] for row in rows}


def micro_offer_text(settings: dict[str, str], tariff: dict, *, name: str, project: str, crypto: bool) -> str:
    price = f"{fmt_rub(tariff['stars'])} ⭐"
    if crypto:
        price += f" или {fmt_rub(tariff['rub'])} ₽ через CryptoBot"
    template = settings.get('text') or DEFAULT_SETTINGS['micro_offer_text']
    values = {'title': tariff['title'], 'description': tariff['description'], 'name': name,
              'project_name': project, 'price': price, 'stars': fmt_rub(tariff['stars']),
              'hours': settings.get('ttl_hours') or DEFAULT_SETTINGS['micro_offer_ttl_hours']}
    return re.sub(r'\{([a-z_]+)\}', lambda match: esc(values[match[1]]) if match[1] in values else match[0], template)


_ELIGIBLE = f"""
    u.first_start_at > :oldest AND u.first_start_at <= :newest
    AND (u.promo_push_retry_at IS NULL OR u.promo_push_retry_at<=:timestamp)
    AND {MICRO_NO_PURCHASE} AND {marketing_ready_sql('u.user_id')}
    AND EXISTS (SELECT 1 FROM campaign_touches w WHERE w.user_id=u.user_id AND w.campaign='winback'
                AND w.sent_at IS NOT NULL AND w.sent_at<=:winback_cutoff)
    AND NOT EXISTS (SELECT 1 FROM promos p WHERE p.code IN (u.promo_push_code, u.active_promo) AND p.code LIKE 'WIN%'
                    AND p.enabled=1 AND p.used<p.max_uses AND (p.expires_at IS NULL OR p.expires_at>:timestamp))
    AND NOT EXISTS (SELECT 1 FROM micro_offers m WHERE m.user_id=u.user_id)
    AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.user_id=u.user_id AND o.status IN ('pending','expired')
                    AND ((o.provider='stars' AND o.checkout_id!='' AND o.checkout_until>:timestamp)
                    OR (o.provider NOT IN ('stars','manual','admin') AND o.expires_at>:timestamp
                        AND (o.external_id!='' OR o.invoice_sending_at IS NOT NULL))))
"""


async def dispatch_micro_offers(bot, db: Database, *, payments=None, limit: int = 30) -> int:
    async with _lock_for(db):
        settings = await micro_settings(db)
        if settings.get('enabled') != '1' or getattr(db, '_micro_offer_retry_at', '') > now():
            return 0
        if not settings.get('tariff_id'):
            return 0
        delay, window, ttl = (int(settings.get(key) or DEFAULT_SETTINGS[f'micro_offer_{key}']) for key in MICRO_FIELDS)
        params = {'oldest': in_seconds(-(delay + window) * 86400), 'newest': in_seconds(-delay * 86400),
                  'winback_cutoff': in_seconds(-12 * 3600), 'timestamp': now(), 'limit': limit}
        leads = await db.read(f'SELECT u.user_id, u.name FROM users u WHERE {_ELIGIBLE} '
                              'ORDER BY u.first_start_at, u.user_id LIMIT :limit', params, many=True)
        if not leads:
            return 0
        project = await db.project_name()
        sent = 0
        for lead in leads:
            uid = lead['user_id']

            def claim(con):
                timestamp = now()
                tariff = con.execute("""SELECT * FROM tariffs WHERE micro_offer=1 AND id=(
                    SELECT value FROM settings WHERE key='micro_offer_tariff_id')
                    AND EXISTS(SELECT 1 FROM settings WHERE key='micro_offer_enabled' AND value='1')""").fetchone()
                if not tariff or not con.execute(f'SELECT 1 FROM users u WHERE u.user_id=:uid AND {_ELIGIBLE}',
                                                 {**params, 'uid': uid, 'timestamp': timestamp}).fetchone():
                    return None
                tariff = dict(tariff)
                try:
                    tariff_delivery(tariff)
                except ValueError:
                    return None
                touch = con.execute("INSERT INTO campaign_touches(user_id,campaign,prepared_at) VALUES(?,'micro_offer',?)",
                                    (uid, timestamp)).lastrowid
                terms = {key: tariff[key] for key in ('title', 'rub', 'stars', 'duration_days',
                                                       'channel_ids', 'delivery_urls', 'allow_no_channel')}
                con.execute('INSERT INTO micro_offers(user_id,touch_id,tariff_id,terms,expires_at) VALUES(?,?,?,?,?)',
                            (uid, touch, tariff['id'], json.dumps(terms, ensure_ascii=False), in_seconds(ttl * 3600)))
                return touch, tariff

            claimed = await db.atomic(claim)
            if claimed is None:
                continue
            touch, tariff = claimed
            text = micro_offer_text(settings, tariff, name=lead['name'], project=project,
                                    crypto=bool(payments and payments.crypto_enabled))
            markup = kb((cb('⭐ Открыть предложение', f'micro:buy:{touch}', style='success'),))
            try:
                try:
                    await _send_push_media(bot, uid, tariff['media_id'], tariff['media_type'], text, markup,
                                           retry_flood=False)
                except TelegramBadRequest as exc:
                    if not tariff['media_id'] or _is_permanent_delivery_error(exc):
                        raise
                    await _send_push_text(bot, uid, text, markup, retry_flood=False)
            except TelegramRetryAfter as exc:
                def release(con):
                    con.execute('DELETE FROM micro_offers WHERE touch_id=?', (touch,))
                    con.execute('DELETE FROM campaign_touches WHERE id=?', (touch,))

                await db.atomic(release)
                db._micro_offer_retry_at = _retry_at(exc)
                break
            except (TelegramAPIError, TimeoutError) as exc:
                if is_permanent_delivery_error(exc):
                    def release_blocked(con):
                        con.execute('DELETE FROM micro_offers WHERE touch_id=?', (touch,))
                        con.execute('DELETE FROM campaign_touches WHERE id=?', (touch,))

                    await db.atomic(release_blocked)
                    await mark_permanent_delivery_block(db, uid)
                    continue
                # Ambiguous delivery can still leave the buyer with a valid personal link.
                log.debug('Private offer delivery to %s was not confirmed: %s', uid, type(exc).__name__)
            else:
                await campaign_delivered(db, touch)
                sent += 1
        return sent
