"""Realistic live purchase feed and combined real + simulated buyer counters."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import hashlib

from .db import Database
from .service import Shop, parse_date, tariff_tier_kind

_MSK = timezone(timedelta(hours=3))
_ANCHOR_DATE = date(2026, 11, 1)
_FEED_SIZE = 5


def _now_msk() -> datetime:
    return datetime.now(_MSK)

# Cache completed full-day simulated counts and cumulative past sums per (day_date, tariff_key, weight).
# Bounded to avoid unbounded growth over years of uptime.
_FULL_DAY_COUNT_CACHE: dict[tuple[date, str, int], int] = {}
_CUMULATIVE_PAST_CACHE: dict[tuple[date, str, int], int] = {}
_MAX_CACHE_ENTRIES = 20_000

def _tariff_profile(tariff: dict) -> tuple[str, int, int]:
    """Return (stable_key, daily_weight, pre_anchor_base) for a tariff."""
    tid = int(tariff.get('id') or 0)
    t_up = (tariff.get('title') or '').upper()
    tier_kind = tariff_tier_kind(tariff.get('title', ''), tariff.get('tier', ''))
    if tier_kind == 'diamond' or 'VIP MAX' in t_up:
        kind, weight, base = 'diamond', 8, 180
    elif tier_kind == 'ultra' or 'ВСЁ СРАЗУ' in t_up or 'ВСЕ СРАЗУ' in t_up or 'ULTRA' in t_up:
        kind, weight, base = 'ultra', 25, 360
    elif 'BLACK' in t_up:
        kind, weight, base = 'black', 3, 90
    elif any(k in t_up for k in ('ПРОПУСК', 'TIKTOK', 'БАЗОВ', '24 ЧАСА', '24Ч', '3 ДН', 'ТЕСТ')):
        kind, weight, base = 'base', 18, 280
    elif any(k in t_up for k in ('СТРИМЕР', 'АЛЬТУШК', '18+')):
        kind, weight, base = 'altushki', 14, 220
    elif 'ONLYFANS' in t_up:
        kind, weight, base = 'onlyfans', 10, 200
    elif 'СКРЫТЫЙ АРХИВ' in t_up or 'TABOO' in t_up:
        kind, weight, base = 'taboo', 6, 170
    else:
        custom_hash = int(hashlib.md5(f'custom_{tid}'.encode()).hexdigest()[:6], 16)
        kind = 'custom'
        weight = 4 + (custom_hash % 2)
        base = 150 + ((custom_hash >> 4) % 100)
    return f'{kind}:{tid}', weight, base


def _simulate_tariff_day(day_start: datetime, up_to_ts: int,
                         tariff_key: str, weight: int) -> list[tuple[int, int]]:
    """Generate deterministic (timestamp, users_step) purchases for one tariff in a day."""
    day_ts = int(day_start.timestamp())
    if up_to_ts < day_ts:
        return []
    safe_weight = max(1, weight)
    late_gap = 520
    gap_00 = round(late_gap * 100 / safe_weight)
    first_seed = int(hashlib.md5(f'{day_start.date()}_{tariff_key}_init'.encode()).hexdigest()[:8], 16)
    current_ts = day_ts + 180 + (first_seed % max(300, gap_00))
    events: list[tuple[int, int]] = []
    step = 0
    while current_ts <= up_to_ts:
        # MSK is fixed UTC+3 (+10800s) with no DST; integer arithmetic avoids per-step datetime allocation.
        hour = ((current_ts + 10800) % 86400) // 3600
        if 3 <= hour < 8:
            shop_gap = 1400
        elif 8 <= hour < 13:
            shop_gap = 950
        elif 13 <= hour < 18:
            shop_gap = 650
        elif 18 <= hour < 24:
            shop_gap = 420
        else:
            shop_gap = late_gap
        base_gap = round(shop_gap * 100 / safe_weight)
        half_jitter = max(60, base_gap // 3)
        seed = int(hashlib.md5(f'{day_start.date()}_{tariff_key}_{step}'.encode()).hexdigest()[:8], 16)
        jitter = (seed % (2 * half_jitter + 1)) - half_jitter
        gap = max(300, base_gap + jitter)
        users_step = 3 + ((seed >> 4) % 4)
        events.append((current_ts, users_step))
        current_ts += gap
        step += 1
    return events


def _full_day_simulated_count(day_date: date, tariff_key: str, weight: int) -> int:
    cache_key = (day_date, tariff_key, weight)
    cached = _FULL_DAY_COUNT_CACHE.get(cache_key)
    if cached is not None:
        return cached
    day_start = datetime(day_date.year, day_date.month, day_date.day, tzinfo=_MSK)
    day_end_ts = int((day_start + timedelta(days=1)).timestamp()) - 1
    count = len(_simulate_tariff_day(day_start, day_end_ts, tariff_key, weight))
    if len(_FULL_DAY_COUNT_CACHE) >= _MAX_CACHE_ENTRIES:
        _FULL_DAY_COUNT_CACHE.clear()
    _FULL_DAY_COUNT_CACHE[cache_key] = count
    return count


def _past_simulated_total(day_date: date, tariff_key: str, weight: int, base: int) -> int:
    """Cumulative baseline up to yesterday (exclusive of day_date), monotonic across midnight."""
    if day_date >= _ANCHOR_DATE:
        start_date, start_base = _ANCHOR_DATE, base
    else:
        # Guard against negative offsets if tests run with dates preceding _ANCHOR_DATE.
        start_date, start_base = date(day_date.year, 1, 1), max(50, base // 2)

    if day_date <= start_date:
        return start_base

    cache_key = (day_date, tariff_key, weight)
    cached = _CUMULATIVE_PAST_CACHE.get(cache_key)
    if cached is not None:
        return start_base + cached

    prev_day = day_date - timedelta(days=1)
    prev_cached = _CUMULATIVE_PAST_CACHE.get((prev_day, tariff_key, weight))
    if prev_cached is not None and prev_day >= start_date:
        sim_sum = prev_cached + _full_day_simulated_count(prev_day, tariff_key, weight)
        if len(_CUMULATIVE_PAST_CACHE) >= _MAX_CACHE_ENTRIES:
            _CUMULATIVE_PAST_CACHE.clear()
        _CUMULATIVE_PAST_CACHE[cache_key] = sim_sum
        return start_base + sim_sum

    sim_sum = 0
    cursor = start_date
    while cursor < day_date:
        sim_sum += _full_day_simulated_count(cursor, tariff_key, weight)
        cursor += timedelta(days=1)
        if len(_CUMULATIVE_PAST_CACHE) >= _MAX_CACHE_ENTRIES:
            _CUMULATIVE_PAST_CACHE.clear()
        _CUMULATIVE_PAST_CACHE[(cursor, tariff_key, weight)] = sim_sum
    return start_base + sim_sum


async def get_live_tariff_buyers(shop: Shop, db: Database, tariff: dict, *,
                                 current: datetime | None = None) -> int:
    """Return realistic buyer count mixing accumulated history, today's simulation, and real buyers."""
    current = (current or _now_msk()).astimezone(_MSK)
    now_ts = int(current.timestamp())
    day_start = current.replace(hour=0, minute=0, second=0, microsecond=0)

    tariff_key, weight, base = _tariff_profile(tariff)
    past_total = _past_simulated_total(day_start.date(), tariff_key, weight, base)
    today_sim = len(_simulate_tariff_day(day_start, now_ts, tariff_key, weight)) if tariff.get('active', 1) else 0
    real_buyers = await shop.tariff_buyers_count(int(tariff['id']))
    return past_total + today_sim + real_buyers


def _collect_day_sales(day_start: datetime, up_to_ts: int,
                       tariffs: list[dict]) -> list[tuple[str, int, int, str]]:
    """Collect simulated events across tariffs sorted by timestamp ascending."""
    events: list[tuple[str, int, int, str]] = []
    for tariff in tariffs:
        title = tariff.get('title') or ''
        if not title:
            continue
        tariff_key, weight, _ = _tariff_profile(tariff)
        for ts, users_step in _simulate_tariff_day(day_start, up_to_ts, tariff_key, weight):
            events.append((title, ts, users_step, tariff_key))
    events.sort(key=lambda item: item[1])
    return events


async def get_live_recent_purchases(shop: Shop, db: Database, *,
                                    current: datetime | None = None) -> dict:
    """Build a live feed with identifiable demo events and paid orders."""
    current = (current or _now_msk()).astimezone(_MSK)
    now_ts = int(current.timestamp())
    day_start = current.replace(hour=0, minute=0, second=0, microsecond=0)
    day_ts = int(day_start.timestamp())

    tariff_rows = await db.read("SELECT id, title, active, tier FROM tariffs WHERE active=1 ORDER BY id", many=True) or []
    tariffs = [dict(row) for row in tariff_rows if row.get('title')]
    today_sim = _collect_day_sales(day_start, now_ts, tariffs)
    tail_sim: list[tuple[str, int, int, str]] = []
    if len(today_sim) < _FEED_SIZE:
        yesterday_start = day_start - timedelta(days=1)
        tail_sim = _collect_day_sales(yesterday_start, day_ts - 1, tariffs)[-_FEED_SIZE:]
    sim_sales = [(title, ts, True) for title, ts, _, _ in (tail_sim + today_sim)[-_FEED_SIZE:]]

    current_utc = current.astimezone(timezone.utc).isoformat(timespec='seconds')
    real_orders = await db.read("""SELECT title, paid_at FROM orders
        WHERE status='paid' AND provider!='admin' AND refund_requested_at IS NULL
          AND order_kind IN ('tariff', 'upgrade') AND paid_at<=?
        ORDER BY paid_at DESC, rowid DESC LIMIT ?""", (current_utc, _FEED_SIZE), many=True) or []

    real_sales: list[tuple[str, int, bool]] = []
    for order in real_orders:
        try:
            paid_at = parse_date(order['paid_at'])
        except ValueError:
            continue
        if paid_at is None:
            continue
        if paid_at.tzinfo is None:
            paid_at = paid_at.replace(tzinfo=timezone.utc)
        if paid_at <= current:
            real_sales.append((order['title'], int(paid_at.timestamp()), False))

    ordered = sorted(real_sales + sim_sales, key=lambda event: event[1], reverse=True)
    recent = ordered[:_FEED_SIZE]
    if real_sales and sim_sales and all(event[2] == recent[0][2] for event in recent):
        recent[-1] = next(event for event in ordered if event[2] != recent[0][2])

    recent_feed: list[tuple[str, str, bool]] = []
    for title, ts, is_demo in recent:
        diff = max(0, now_ts - ts)
        if diff < 60:
            ago = 'только что 🔥'
        elif diff < 3600:
            ago = f'{diff // 60} мин. назад'
        elif diff < 86400:
            ago = f'{diff // 3600} ч. {(diff % 3600) // 60} мин. назад'
        else:
            ago = f'{diff // 86400} дн. назад'
        recent_feed.append((title, ago, is_demo))

    day_start_utc = day_start.astimezone(timezone.utc).isoformat(timespec='seconds')
    real_today_rows = await db.read("""SELECT title, COUNT(*) AS c FROM orders
        WHERE status='paid' AND provider!='admin' AND refund_requested_at IS NULL
          AND order_kind IN ('tariff', 'upgrade') AND paid_at BETWEEN ? AND ?
        GROUP BY title""", (day_start_utc, current_utc), many=True) or []
    real_today_count = sum(row['c'] for row in real_today_rows)
    real_users_row = await db.read("SELECT COUNT(*) AS c FROM users WHERE created_at>=?", (day_start_utc,))
    real_users_today = real_users_row['c'] if real_users_row else 0

    today_counts: dict[str, int] = {}
    for title, _, _, _ in today_sim:
        today_counts[title] = today_counts.get(title, 0) + 1
    for row in real_today_rows:
        t = row['title']
        if t:
            today_counts[t] = today_counts.get(t, 0) + row['c']

    # Pick combined top category today (falling back to highest-weight active tariff early at 00:xx).
    if today_counts:
        top_title = max(today_counts.items(), key=lambda item: item[1])[0]
    else:
        top = max(tariffs, key=lambda t: _tariff_profile(t)[1], default=None)
        top_title = top['title'] if top else ''

    total_sales_today = len(today_sim) + real_today_count
    day_seed = int(hashlib.md5(f'{day_start.date()}_u0'.encode()).hexdigest()[:4], 16)
    base_users = 6 + (day_seed % 5) + sum(users_step for _, _, users_step, _ in today_sim)
    last_ts = today_sim[-1][1] if today_sim else day_ts
    trickle = min(2, max(0, now_ts - last_ts) // 240)
    users_today = base_users + trickle + real_users_today + real_today_count

    start_setting = await db.setting('project_started_at')
    try:
        started_at = parse_date((start_setting or {}).get('value'))
    except ValueError:
        started_at = None
    if started_at is not None and started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)
    featured_tariff = next(
        (t['title'] for t in tariffs if 'ВСЕ СРАЗУ' in t['title'].upper().replace('Ё', 'Е')), '',
    )

    return {
        'recent_purchases': [(title, ago) for title, ago, _ in recent_feed],
        'recent_feed': recent_feed,
        'days_working': max(0, (current - started_at).days) if started_at else 0,
        'featured_tariff': featured_tariff,
        'total_sales_today': total_sales_today,
        'users_today': users_today,
        'popular_category': top_title,
    }
