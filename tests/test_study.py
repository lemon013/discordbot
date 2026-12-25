from datetime import date, datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import discord
from discord.ext import commands

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Discord-GameBot'))
from casino import CasinoStore
from study import JST, StudyRank, StudyService, StudyStore, register_study


class StudyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.connect = CasinoStore(Path(temporary.name) / 'casino.sqlite3').connect
        self.store = StudyStore(self.connect)
        self.start = int(datetime(2026, 12, 26, 23, 50, tzinfo=JST).timestamp())
        self.today = date(2026, 12, 27)

    async def test_pause_midnight_and_voice_exit_save_once(self):
        self.store.start(1, 10, self.start, '数学')
        self.store.stop(1, 10, self.start + 300)
        self.store.start(1, 10, self.start + 600)
        service = StudyService(self.store)
        member = SimpleNamespace(bot=False, id=10, guild=SimpleNamespace(id=1))
        with patch('study.time.time', return_value=self.start + 1200):
            await service.voice_state(member, SimpleNamespace(channel=1), SimpleNamespace(channel=2))
            self.assertIsNotNone(self.store.board(1, 10, self.start + 1200))
            await service.voice_state(member, SimpleNamespace(channel=2), SimpleNamespace(channel=None))
        self.store.stop(1, 10, self.start + 1300, finish=True)
        self.assertIsNone(self.store.board(1, 10, self.start + 1300))
        entries, _, _, score, daily, total, streak, position, _ = self.store.rank(1, 10, 'all', 0, self.today)
        self.assertEqual([(row['day'], row['subject'], row['seconds']) for row in entries],
                         [('2026-12-27', '数学', 600), ('2026-12-26', '数学', 300)])
        self.assertEqual((score, daily, total, position), (900, 600, 900, 1))
        self.assertIn('2日間', streak)

    def test_restart_and_ties_exclude_active_sessions(self):
        for user in (10, 20, 30):
            self.store.start(1, user, self.start)
        self.store.checkpoint(self.start + 30)
        self.store.stop(1, 10, self.start + 30, finish=True)
        self.store.stop(1, 20, self.start + 30, finish=True)
        restarted = StudyStore(self.connect)
        self.assertEqual(restarted.board(1, 30, self.start + 900), ('未指定', 30, False))
        self.assertEqual(restarted.rank(1, 10, 'all', 0, self.today)[-2:], (1, 2))
        self.assertEqual(restarted.rank(1, 20, 'all', 0, self.today)[-2:], (1, 2))
        self.assertEqual(restarted.rank(1, 30, 'all', 0, self.today)[-2:], (None, 2))

    async def test_registers_commands_and_rank_controls(self):
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())
        self.addAsyncCleanup(bot.close)
        service = register_study(bot, self.connect)
        group = bot.tree.get_command('user').get_command('study')
        self.assertEqual({command.name for command in group.commands}, {'start', 'stop', 'board', 'finish', 'rank'})
        view = StudyRank(service, 10, 'week', 0, 2)
        self.assertTrue(view.previous.disabled)
        self.assertFalse(view.next.disabled)
        self.assertEqual([option.value for option in view.period_select.options if option.default], ['week'])
