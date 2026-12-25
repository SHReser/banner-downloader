import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from chat_applications import ChatApplications

class ChatFlowRegressionTests(unittest.IsolatedAsyncioTestCase):
    def make(self, td):
        return ChatApplications(Path(td) / 'state.json', {1}, set(), set(), Mock())

    async def test_stale_confirmation_does_not_consume_live_session(self):
        with tempfile.TemporaryDirectory() as td:
            apps = self.make(td)
            apps.sessions[7] = {'kind': 'group', 'rid': 9, 'expires': 10**12,
                               'cid': -10, 'title': 'G', 'confirmation_message_id': 44}
            bot = NS(get_chat=AsyncMock(), get_chat_member=AsyncMock())
            result = await apps.submit(7, '9', bot, 43)
            self.assertIn('过期', result)
            self.assertIn(7, apps.sessions)
            self.assertEqual(apps.sessions[7]['cid'], -10)

    async def test_loaded_state_rejects_non_hex_token_and_bad_admin_reference(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'state.json'
            base = {'kind': 'group', 'cid': -1, 'title': 'G', 'status': 'pending',
                    'users': [7], 'refs': {}, 'notified': [], 'cleared': []}
            path.write_text(json.dumps({'version': 1, 'rows': {'z' * 20: base}}))
            with self.assertRaises(ValueError):
                self.make(td)
            path.write_text(json.dumps({'version': 1, 'rows': {'a' * 20: {**base, 'refs': {'bad': 3}}}}))
            with self.assertRaises(ValueError):
                self.make(td)

    async def test_callback_ignores_missing_query_and_unexpected_submit_error(self):
        with tempfile.TemporaryDirectory() as td:
            apps = self.make(td)
            update = NS(effective_chat=NS(type='private', id=7),
                        effective_user=NS(id=7, is_bot=False), callback_query=None)
            await apps.callback(update, NS(bot=NS()))
            q = NS(data='chatapp:submit:x', message=NS(message_id=1, chat=NS(id=7)), answer=AsyncMock())
            update.callback_query = q
            apps.submit = AsyncMock(side_effect=RuntimeError('secret backend detail'))
            await apps.callback(update, NS(bot=NS(send_message=AsyncMock())))
            q.answer.assert_awaited_once()

if __name__ == '__main__':
    unittest.main()