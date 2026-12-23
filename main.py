"""Run with `python main.py` using Python 3.11+ and aiogram 3."""
from __future__ import annotations

import asyncio
from errno import EADDRINUSE
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TEST
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Update

from aurora_bot.config import Config
from aurora_bot.db import Database
from aurora_bot.deployment import automatic_deployment_revision, notify_admins_of_deployment
from aurora_bot.fx import sync_cbr_usd_rub
from aurora_bot.service import Shop
from aurora_bot.payments import Payments
from aurora_bot.stars_receivers import StarsReceivers
from aurora_bot.access import AccessManager
from aurora_bot.alerts import check_sale_channels_health, dispatch_partner_purchase_alerts
from aurora_bot.workers import (
    dispatch_marketing, maintain_access, notify_purchase_expiry, reconcile_external, reconcile_stars, run_periodically,
)
from aurora_bot.server import start_server
from aurora_bot.greetings import WelcomeDelivery, retry_welcome_approvals
from aurora_bot.handlers_admin import resume_manual_broadcast, router as admin_router, stop_broadcast_tasks
from aurora_bot.handlers_partner import router as partner_router
from aurora_bot.handlers_user import retry_payment_support, router as user_router
from aurora_bot.ui import embed_post_buttons


def build_bot(config: Config) -> Bot:
    session = AiohttpSession(api=TEST) if config.telegram_test_mode else None
    bot = Bot(config.token, session=session, default=DefaultBotProperties(parse_mode='HTML', protect_content=True))
    bot.session.middleware(embed_post_buttons)
    return bot


def build_dispatcher(**workflow_data) -> Dispatcher:
    dp = Dispatcher(events_isolation=SimpleEventIsolation(), **workflow_data)
    dp.update.outer_middleware.unregister(dp.fsm)

    @dp.update.outer_middleware()
    async def isolate_stateful_updates(handler, update: Update, data):
        # Neither update uses FSM state. Join traffic should not keep a lock per applicant.
        if update.pre_checkout_query is not None or update.chat_join_request is not None:
            return await handler(update, data)
        return await dp.fsm(handler, update, data)

    dp.include_router(admin_router)
    dp.include_router(partner_router)
    dp.include_router(user_router)
    return dp


async def poll_until_stopped(dp: Dispatcher, bot: Bot):
    # On Windows asyncio.run handles Ctrl+C by cancelling the main task.
    # Keep aiogram alive long enough to stop its getUpdates task before the
    # owning finally block closes the HTTP session.
    polling = asyncio.create_task(dp.start_polling(
        bot, allowed_updates=dp.resolve_used_update_types(), handle_signals=True,
        close_bot_session=False, tasks_concurrency_limit=50))
    try:
        await asyncio.shield(polling)
    except asyncio.CancelledError:
        stopping = asyncio.create_task(dp.stop_polling())
        try:
            await asyncio.wait((polling, stopping), return_when=asyncio.FIRST_COMPLETED)
        finally:
            # Also handle cancellation during startup, or polling that failed
            # before stop_polling could observe a running dispatcher.
            for task in (stopping, polling):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stopping, polling, return_exceptions=True)
        raise


async def main():
    logging.basicConfig(format='%(asctime)s %(levelname)s %(name)s %(message)s',level=logging.INFO)
    config=Config.from_env()
    deployed_revision = await asyncio.to_thread(automatic_deployment_revision)
    db=Database(config.db_path)
    await db.init()
    shop=Shop(db)
    payments=Payments(config,shop)
    await payments.load_bank_selection()
    access=AccessManager(db,shop)
    bot = build_bot(config)
    stars_receivers = StarsReceivers(config, db, shop)
    welcome_delivery = WelcomeDelivery()
    dp = build_dispatcher(db=db, shop=shop, payments=payments, config=config, access=access,
                          welcome_delivery=welcome_delivery, stars_receivers=stars_receivers)
    runner = None
    workers = []
    try:
        try:
            runner = await start_server(
                config, shop, payments,
                stars_receivers=stars_receivers, main_bot=bot, access=access,
            )
        except OSError as exc:
            if exc.errno not in (EADDRINUSE, 10048):
                raise
            raise SystemExit(
                f'Cannot start: 127.0.0.1:{config.http_port} is already in use. '
                'Check for an existing bot process before launching another.'
            ) from None
        await bot.delete_webhook(drop_pending_updates=False)
        try:
            me = await bot.get_me(request_timeout=8)
            stars_receivers.set_main_bot_info(me.id, me.username or '')
        except Exception:
            logging.getLogger(__name__).warning('Could not fetch main bot username for Stars receivers')
        await stars_receivers.register_from_env()
        await resume_manual_broadcast(bot, db)
        jobs = [
            ('access', 5, maintain_access, bot, db, access, config),
            ('channel_health', 600, check_sale_channels_health, bot, db, config),
            ('partner_purchase_alerts', 5, dispatch_partner_purchase_alerts, bot, db),
            ('access_notices', 10, notify_purchase_expiry, bot, access),
            ('payment_support', 15, retry_payment_support, bot, db, config),
            ('marketing', 30, dispatch_marketing, bot, db, shop, payments, config),
            ('stars', config.poll_seconds, reconcile_stars, bot, db, shop, stars_receivers, config),
            ('fx_cbr', 12 * 3600, sync_cbr_usd_rub, db),
            ('welcome_approvals', 1, retry_welcome_approvals, bot, db),
            ('external', config.poll_seconds, reconcile_external, config, db, payments, bot),
        ]
        workers = [asyncio.create_task(run_periodically(*job), name=job[0]) for job in jobs]
        workers.append(asyncio.create_task(welcome_delivery.run(bot, db), name='welcome_deliveries'))
        if deployed_revision:
            workers.append(asyncio.create_task(
                notify_admins_of_deployment(bot, db, config.admin_ids, deployed_revision), name='deployment_notice'))
        await poll_until_stopped(dp, bot)
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        if runner:
            await runner.cleanup()
        await stop_broadcast_tasks()
        await stars_receivers.close()
        await payments.close()
        await bot.session.close()


if __name__=='__main__':
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.getLogger(__name__).info('Бот остановлен пользователем.')
