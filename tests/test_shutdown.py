from __future__ import annotations

import asyncio
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import CopyMessages, SendMessage, SendPhoto, SendRichMessage
from aiogram.types import InputRichMessage, User

from aurora_bot.config import Config
from aurora_bot.db import Database
from aurora_bot.deployment import automatic_deployment_revision, notify_admins_of_deployment
from main import build_bot, main, poll_until_stopped


class OfflineSession(AiohttpSession):
    def __init__(self):
        super().__init__()
        self.fetching = asyncio.Event()
        self.fetch_stopped = asyncio.Event()

    async def make_request(self, bot, method, timeout=None):
        if method.__api_method__ == 'getMe':
            return User(id=123, is_bot=True, first_name='Test', username='test_bot')
        if method.__api_method__ == 'getUpdates':
            self.fetching.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.fetch_stopped.set()
        raise AssertionError(method.__api_method__)


class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_deployment_notice_requires_an_active_updater_and_is_sent_once_per_admin(self):
        revision = 'a' * 40
        with patch.dict('os.environ', {'INVOCATION_ID': 'fixture'}), \
                patch('aurora_bot.deployment.subprocess.check_output', return_value='inactive\n') as command:
            self.assertIsNone(automatic_deployment_revision())
            command.assert_called_once()
            command.side_effect = ['activating\n', f'{revision}\n{"b" * 40}\n']
            self.assertIsNone(automatic_deployment_revision())
            command.side_effect = ['activating\n', f'{revision}\n{revision}\n']
            self.assertEqual(automatic_deployment_revision(), revision)

        with TemporaryDirectory() as temp:
            db = Database(str(Path(temp) / 'bot.sqlite3'))
            await db.init()
            bot = AsyncMock()
            admins = frozenset({98, 99})
            await notify_admins_of_deployment(bot, db, admins, revision)
            await notify_admins_of_deployment(bot, db, admins, revision)
            self.assertEqual([call.args[0] for call in bot.send_message.await_args_list], [98, 99])
            self.assertIn('автоматически перезапустился', bot.send_message.await_args.args[1])
            self.assertIn(revision, bot.send_message.await_args.args[1])

    async def test_occupied_http_port_has_a_clear_startup_error(self):
        with TemporaryDirectory() as temp, socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen()
            port = listener.getsockname()[1]
            config = Config('123:mock', frozenset({99}), db_path=str(Path(temp) / 'bot.sqlite3'), http_port=port)
            with patch.object(Config, 'from_env', return_value=config), patch('main.build_dispatcher'):
                with self.assertRaisesRegex(SystemExit, rf'127\.0\.0\.1:{port} is already in use'):
                    await main()

    async def test_outgoing_text_media_and_rich_messages_are_protected(self):
        bot = build_bot(Config('123:mock', frozenset({99})))
        try:
            for method in (
                SendMessage(chat_id=1, text='fixture'),
                SendPhoto(chat_id=1, photo='fixture-photo'),
                SendRichMessage(chat_id=1, rich_message=InputRichMessage(html='<p>fixture</p>')),
                CopyMessages(chat_id=1, from_chat_id=2, message_ids=[1, 2]),
            ):
                with self.subTest(method=type(method).__name__):
                    encoded = bot.session.build_form_data(bot, method)()
                    self.assertIn(b'protect_content=true', encoded._value)
        finally:
            await bot.session.close()

    async def test_cancel_stops_getupdates_before_session_cleanup(self):
        session = OfflineSession()
        bot = Bot('123:mock', session=session)
        dp = Dispatcher()
        try:
            running = asyncio.create_task(poll_until_stopped(dp, bot))
            await asyncio.wait_for(session.fetching.wait(), timeout=3)
            running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(running, timeout=3)
            self.assertTrue(session.fetch_stopped.is_set())
            self.assertFalse(dp._running_lock.locked())
        finally:
            await dp.fsm.close()
            await session.close()

    async def test_real_startup_error_is_not_hidden(self):
        class FailingDispatcher:
            def resolve_used_update_types(self):
                return []

            async def start_polling(self, *args, **kwargs):
                raise RuntimeError('Startup failed')

        with self.assertRaisesRegex(RuntimeError, 'Startup failed'):
            await poll_until_stopped(FailingDispatcher(), None)


if __name__ == '__main__':
    unittest.main()
