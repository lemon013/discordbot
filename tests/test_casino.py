from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone, timedelta
from itertools import product
from pathlib import Path
import sys
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Discord-GameBot'))
import discord
from discord.ext import commands
from casino import Casino, CasinoStore, CasinoError, draw, register_casino


class CasinoStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'casino.sqlite3'
        self.store = CasinoStore(self.path)

    def seed(self, guild_id, user_id, balance):
        self.store.balance(guild_id, user_id)
        with closing(self.store.connect()) as db, db:
            db.execute('UPDATE casino_wallets SET balance=? WHERE guild_id=? AND user_id=?',
                       (balance, guild_id, user_id))

    def test_initial_wallet_is_once_persistent_and_guild_local(self):
        self.assertEqual(self.store.balance(1, 10), 0)
        self.seed(1, 10, 1000)
        self.store.edit(1, 10, 'edit', 'subtract', 900, 99)
        self.assertEqual(CasinoStore(self.path).balance(1, 10), 100)
        self.assertEqual(self.store.balance(2, 10), 0)

    def test_jst_daily_boundary_duplicate_and_replay(self):
        now = datetime(2026, 11, 16, 14, 59, 59, tzinfo=timezone.utc).timestamp()
        self.assertEqual(self.store.daily(1, 10, 'daily1', now)['balance'], 505)
        self.assertEqual(self.store.daily(1, 10, 'daily1', now)['balance'], 505)
        with self.assertRaises(CasinoError):
            self.store.daily(1, 10, 'daily2', now)
        self.assertEqual(self.store.daily(1, 10, 'daily3', now + 1)['balance'], 1015)
        self.assertEqual(len(self.store.history(1, 10)), 2)

    def test_daily_streak_increases_one_percent_and_caps_at_one_hundred(self):
        now = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc).timestamp()
        first = self.store.daily(1, 10, 'streak-1', now)
        second = self.store.daily(1, 10, 'streak-2', now + 86400)
        self.assertEqual((first['streak'], first['bonus_percent'], first['reward']), (1, 1, 505))
        self.assertEqual((second['streak'], second['bonus_percent'], second['reward']), (2, 2, 510))
        with closing(self.store.connect()) as db, db:
            db.execute('UPDATE casino_wallets SET daily_streak=100,last_daily=? WHERE guild_id=? AND user_id=?',
                       (datetime.fromtimestamp(now + 86400, timezone.utc).astimezone(timezone(timedelta(hours=9))).date().isoformat(), 1, 10))
        capped = self.store.daily(1, 10, 'streak-cap', now + 2 * 86400)
        self.assertEqual((capped['streak'], capped['bonus_percent'], capped['reward']), (100, 100, 1000))

    def test_daily_streak_resets_after_a_gap(self):
        now = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc).timestamp()
        self.store.daily(1, 10, 'gap-1', now)
        reset = self.store.daily(1, 10, 'gap-2', now + 2 * 86400)
        self.assertEqual((reset['streak'], reset['bonus_percent'], reset['reward']), (1, 1, 505))

    def test_all_slot_outcomes_and_payouts(self):
        total = 0
        for reels in product(range(6), repeat=3):
            with patch('casino.secrets.randbelow', side_effect=reels):
                result = draw('slot', 10)
                total += result['payout']
                self.assertGreaterEqual(result['payout'], 0)
        self.assertEqual(total, 1980)
        with patch('casino.secrets.randbelow', return_value=0):
            self.assertEqual(draw('slot', 10)['payout'], 500)
        with patch('casino.secrets.randbelow', side_effect=[0, 0, 1]):
            self.assertEqual(draw('slot', 10)['payout'], 10)

    def test_coinflip_dice_wins_losses_and_rounding(self):
        with patch('casino.secrets.randbelow', return_value=0):
            self.assertEqual(draw('coinflip', 11, 0)['payout'], 20)
            self.assertEqual(draw('coinflip', 11, 1)['payout'], 0)
            self.assertEqual(draw('dice', 11, 1)['payout'], 60)
            self.assertEqual(draw('dice', 11, 6)['payout'], 0)

    def test_game_atomic_charge_payout_cooldown_and_replay(self):
        self.seed(1, 10, 1000)
        with patch('casino.secrets.randbelow', return_value=0) as rng:
            result = self.store.play(1, 10, 'first', 'coinflip', 100, 0, now=100)
            self.assertEqual((result['payout'], result['balance']), (190, 1090))
            self.assertEqual(self.store.play(1, 10, 'first', 'coinflip', 100, 0, now=100), result)
            self.assertEqual(rng.call_count, 1)
            with self.assertRaises(CasinoError):
                self.store.play(1, 10, 'second', 'coinflip', 100, 0, now=102)
            self.assertEqual(self.store.balance(1, 10), 1090)
            self.assertEqual(self.store.play(1, 10, 'third', 'coinflip', 100, 1, now=103)['balance'], 990)

    def test_insufficient_funds_and_invalid_inputs_do_not_draw(self):
        with patch('casino.secrets.randbelow') as rng:
            for wager in (-1, 0, 9, 10001, 2000):
                with self.assertRaises(CasinoError):
                    self.store.play(1, 10, str(wager), 'slot', wager, now=100)
            for game, choice in [('invalid', None), ('coinflip', 3), ('dice', 0), ('dice', 7)]:
                with self.assertRaises(CasinoError):
                    self.store.play(1, 10, game + str(choice), game, 10, choice, now=100)
            rng.assert_not_called()
        self.assertEqual(self.store.balance(1, 10), 0)
        self.assertEqual(self.store.history(1, 10), [])

    def test_concurrent_same_game_and_daily_only_pay_once(self):
        self.seed(1, 10, 1000)
        with ThreadPoolExecutor(max_workers=6) as pool, patch('casino.secrets.randbelow', return_value=0) as rng:
            results = list(pool.map(lambda _: self.store.play(1, 10, 'same', 'coinflip', 100, 0, now=100), range(12)))
            self.assertTrue(all(result['balance'] == 1090 for result in results))
            self.assertEqual(rng.call_count, 1)
            list(pool.map(lambda _: self.store.daily(1, 10, 'same-daily', now=100), range(12)))
        self.assertEqual(self.store.balance(1, 10), 1595)
        self.assertEqual(len(self.store.history(1, 10)), 2)

    def test_concurrent_distinct_bets_cannot_double_spend(self):
        self.store.edit(1, 10, 'seed', 'set', 100, 99)
        def bet(index):
            try:
                return self.store.play(1, 10, str(index), 'coinflip', 100, 1, now=100)
            except CasinoError:
                return None
        with ThreadPoolExecutor(max_workers=6) as pool, patch('casino.secrets.randbelow', return_value=0):
            results = list(pool.map(bet, range(12)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(self.store.balance(1, 10), 0)

    def test_edit_modes_replay_audit_and_ranking(self):
        self.assertEqual(self.store.edit(1, 10, 'a', 'add', 500, 99)['balance'], 500)
        self.assertEqual(self.store.edit(1, 10, 'a', 'add', 500, 99)['balance'], 500)
        self.assertEqual(self.store.edit(1, 10, 'b', 'subtract', 2000, 99)['balance'], 0)
        self.assertEqual(self.store.edit(1, 10, 'c', 'set', 5000, 99)['actor_id'], 99)
        self.store.balance(1, 20)
        self.store.edit(2, 30, 'other', 'set', 999999, 99)
        self.assertEqual([r['user_id'] for r in self.store.leaderboard(1)], [10, 20])
        with self.assertRaises(CasinoError):
            self.store.edit(2, 10, 'a', 'add', 500, 99)

    def test_database_defaults_to_level_data_directory(self):
        with patch.dict('os.environ', {'LEVEL_DB_PATH': str(Path(self.temp.name) / 'persistent' / 'levels.sqlite3'), 'CASINO_DB_PATH': ''}):
            store = CasinoStore()
            self.assertEqual(store.path, Path(self.temp.name) / 'persistent' / 'casino.sqlite3')

    def test_gift_conserves_balance_records_both_sides_and_replays(self):
        self.seed(1, 10, 1000)
        first = self.store.gift(1, 10, 20, 'gift', 250, now=100)
        self.assertEqual(first['balance'], 750)
        self.assertEqual(self.store.balance(1, 20), 250)
        self.assertEqual(self.store.gift(1, 10, 20, 'gift', 250, now=101), first)
        self.assertEqual(self.store.history(1, 10)[0]['delta'], -250)
        self.assertEqual(self.store.history(1, 20)[0]['delta'], 250)
        self.assertEqual(len(self.store.history(1, 20)), 1)
        self.assertEqual(CasinoStore(self.path).balance(1, 20), 250)
        with self.assertRaises(CasinoError):
            self.store.gift(1, 10, 30, 'gift', 250)
        self.assertEqual(self.store.balance(1, 10) + self.store.balance(1, 20), 1000)

    def test_invalid_gifts_and_overflow_leave_balances_unchanged(self):
        for receiver, amount in [(10, 1), (20, 0), (20, -1), (20, 10**9 + 1), (20, 1)]:
            with self.assertRaises(CasinoError):
                self.store.gift(1, 10, receiver, str(amount), amount)
        self.assertEqual(self.store.leaderboard(1), [])
        self.seed(1, 10, 1000)
        self.seed(1, 20, 10**15)
        with self.assertRaises(CasinoError):
            self.store.gift(1, 10, 20, 'overflow', 1)
        self.assertEqual(self.store.balance(1, 10), 1000)
        self.assertEqual(self.store.balance(1, 20), 10**15)
        self.assertEqual(self.store.history(1, 10), [])
        with self.assertRaises(CasinoError):
            self.store.gift(2, 10, 20, 'other-guild', 1)

    def test_concurrent_gifts_cannot_duplicate_or_double_spend(self):
        self.seed(1, 10, 1000)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.store.gift(1, 10, 20, 'same-gift', 250), range(12)))
        self.assertTrue(all(result['balance'] == 750 for result in results))
        self.assertEqual(self.store.balance(1, 20), 250)
        self.assertEqual(len(self.store.history(1, 20)), 1)
        def transfer(index):
            try:
                return self.store.gift(1, 10, 30, 'different-' + str(index), 700)
            except CasinoError:
                return None
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(transfer, range(12)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(sum(self.store.balance(1, user) for user in (10, 20, 30)), 1000)

    def test_second_ledger_failure_rolls_back_entire_gift(self):
        self.seed(1, 10, 1000)
        with closing(self.store.connect()) as db, db:
            db.execute("CREATE TRIGGER refuse_received BEFORE INSERT ON casino_transactions WHEN NEW.kind='gift_receive' BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.gift(1, 10, 20, 'rollback', 250)
        self.assertEqual(self.store.balance(1, 10), 1000)
        self.assertEqual(self.store.balance(1, 20), 0)
        self.assertEqual(self.store.history(1, 10), [])

    def test_gift_code_lifecycle_guild_scope_and_leading_zero(self):
        created = self.store.create_gift_code(1, 99, 300, 24, '01234567', now=100)
        self.assertEqual(created['code'], '01234567')
        claimed = self.store.redeem_gift_code(1, 10, '01234567', now=101)
        self.assertEqual((claimed['reward'], claimed['balance']), (300, 300))
        with self.assertRaises(CasinoError):
            self.store.redeem_gift_code(1, 10, '01234567', now=102)
        with self.assertRaises(CasinoError):
            self.store.redeem_gift_code(2, 20, '01234567', now=102)
        with self.assertRaises(CasinoError):
            self.store.redeem_gift_code(1, 20, '01234567', now=100 + 24 * 3600)
        rows, total = self.store.list_gift_codes(1)
        self.assertEqual((total, rows[0]['claimed_count']), (1, 1))
        self.assertEqual(CasinoStore(self.path).balance(1, 10), 300)

    def test_gift_code_validates_and_generated_collisions_retry(self):
        for amount, hours, code in [(0, 24, None), (301, 24, None), (1, 23, None),
                                    (1, 169, None), (1, 24, '1234567a')]:
            with self.assertRaises(CasinoError):
                self.store.create_gift_code(1, 99, amount, hours, code)
        with patch.object(self.store, '_gift_code', side_effect=['00000001', '00000002']):
            self.store.create_gift_code(1, 99, 1, 24, '00000001')
            self.assertEqual(self.store.create_gift_code(1, 99, 1, 24)['code'], '00000002')
        with self.assertRaises(CasinoError):
            self.store.create_gift_code(1, 99, 1, 24, '00000001')

    def test_disabled_gift_code_cannot_be_redeemed(self):
        self.store.create_gift_code(1, 99, 100, 24, '12345678', now=100)
        self.store.disable_gift_code(1, '12345678')
        rows, total = self.store.list_gift_codes(1)
        self.assertEqual((total, rows[0]['disabled']), (1, 1))
        with self.assertRaises(CasinoError):
            self.store.redeem_gift_code(1, 10, '12345678', now=101)
        with self.assertRaises(CasinoError):
            self.store.disable_gift_code(1, '12345678')

    def test_gift_code_disabled_column_migrates_existing_database(self):
        legacy = Path(self.temp.name) / 'legacy-casino.sqlite3'
        with closing(sqlite3.connect(legacy)) as db, db:
            db.execute('''CREATE TABLE jewel_gift_codes (
                code TEXT PRIMARY KEY, guild_id INTEGER NOT NULL, created_by INTEGER NOT NULL,
                amount INTEGER NOT NULL, expires_at REAL NOT NULL, created_at REAL NOT NULL)''')
        migrated = CasinoStore(legacy)
        with closing(migrated.connect()) as db:
            columns = {row['name'] for row in db.execute('PRAGMA table_info(jewel_gift_codes)')}
        self.assertIn('disabled', columns)

    def test_concurrent_gift_code_claim_only_pays_once_and_rolls_back_claim_failure(self):
        self.store.create_gift_code(1, 99, 200, 24, '12345678', now=100)
        def claim(_):
            try:
                return self.store.redeem_gift_code(1, 10, '12345678', now=101)
            except CasinoError:
                return None
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(claim, range(12)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(self.store.balance(1, 10), 200)
        self.store.create_gift_code(1, 99, 100, 24, '87654321', now=100)
        with closing(self.store.connect()) as db, db:
            db.execute("CREATE TRIGGER refuse_giftcode BEFORE INSERT ON casino_transactions WHEN NEW.kind='giftcode' BEGIN SELECT RAISE(ABORT, 'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.redeem_gift_code(1, 20, '87654321', now=101)
        with closing(self.store.connect()) as db:
            self.assertIsNone(db.execute('SELECT 1 FROM jewel_gift_code_claims WHERE code=? AND user_id=?', ('87654321', 20)).fetchone())

    def test_ai_chat_charge_is_atomic_replay_safe_and_requires_balance(self):
        with self.assertRaises(CasinoError):
            self.store.spend_ai_chat(1, 10, 'ai:one')
        self.seed(1, 10, 100)
        first = self.store.spend_ai_chat(1, 10, 'ai:one')
        self.assertEqual((first['cost'], first['balance']), (50, 50))
        self.assertEqual(self.store.spend_ai_chat(1, 10, 'ai:one'), first)
        self.assertEqual(self.store.balance(1, 10), 50)


class CasinoCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = CasinoStore(Path(self.temp.name) / 'casino.sqlite3')
        self.service = Casino(None, self.store)
        async def inline(function, *args, **kwargs):
            return function(*args, **kwargs)
        thread_patch = patch('casino.asyncio.to_thread', side_effect=inline)
        thread_patch.start()
        self.addCleanup(thread_patch.stop)

    def interaction(self, admin=False):
        return SimpleNamespace(id=100, guild_id=1, guild=SimpleNamespace(id=1),
            user=SimpleNamespace(id=10, bot=False, guild_permissions=SimpleNamespace(manage_guild=admin)),
            response=SimpleNamespace(defer=AsyncMock()), edit_original_response=AsyncMock())

    async def test_early_acknowledgement_and_public_game_result(self):
        self.store.edit(1, 10, 'seed', 'set', 1000, 99)
        interaction = self.interaction()
        def rng(*args):
            interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
            return 0
        with patch('casino.secrets.randbelow', side_effect=rng):
            await self.service.execute(interaction, 'coinflip', wager=100, choice=0)
        embed = interaction.edit_original_response.call_args.kwargs['embed']
        self.assertEqual(next(f.value for f in embed.fields if f.name == '残高'), '💎 1,090 ジュエル')

    async def test_admin_edit_authorization_and_target(self):
        interaction = self.interaction()
        await self.service.execute(interaction, 'edit', mode='set', amount=9000)
        self.assertEqual(self.store.history(1, 10), [])
        interaction.user.guild_permissions.manage_guild = True
        await self.service.execute(interaction, 'edit', mode='set', amount=9000, member=SimpleNamespace(id=20, bot=False))
        self.assertEqual(self.store.balance(1, 20), 9000)
        self.assertEqual(self.store.balance(1, 10), 0)
        self.assertFalse(interaction.edit_original_response.call_args.kwargs['allowed_mentions'].users)

    async def test_registration_and_six_sided_choice_validation(self):
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())
        with patch('casino.CasinoStore', return_value=self.store):
            service = register_casino(bot)
        self.assertEqual({c.name for c in bot.tree.get_command('casino').commands}, {'slot', 'coinflip', 'dice', 'help', 'blackjack'})
        self.assertEqual({c.name for c in bot.tree.get_command('jewel').commands}, {'balance', 'daily', 'history', 'leaderboard'})
        self.assertEqual({c.name for c in bot.tree.get_command('admin').get_command('jewel').commands}, {'edit', 'give', 'giftcode', 'giftlist'})
        self.assertEqual({c.name for c in bot.tree.get_command('user').get_command('jewel').commands}, {'code', 'gift'})
        service.execute = AsyncMock()
        await bot.tree.get_command('casino').get_command('dice').callback('interaction', 100, 6)
        service.execute.assert_awaited_once_with('interaction', 'dice', wager=100, choice=6)

    async def test_reject_dm_and_bot_target(self):
        interaction = self.interaction()
        interaction.guild = None
        await self.service.execute(interaction, 'daily')
        self.assertEqual(self.store.history(1, 10), [])
        interaction.guild = SimpleNamespace(id=1)
        await self.service.execute(interaction, 'balance', member=SimpleNamespace(id=20, bot=True))
        self.assertEqual(self.store.leaderboard(1), [])

    async def test_public_gift_and_reject_bot_and_self(self):
        self.store.edit(1, 10, 'seed', 'set', 1000, 99)
        interaction = self.interaction()
        await self.service.execute(interaction, 'gift', member=SimpleNamespace(id=20, bot=False), amount=250)
        self.assertEqual(self.store.balance(1, 10), 750)
        self.assertEqual(self.store.balance(1, 20), 250)
        interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=False)
        text = interaction.edit_original_response.call_args.kwargs['content']
        self.assertIn('<@20>', text)
        self.assertNotIn('750', text)
        self.assertFalse(interaction.edit_original_response.call_args.kwargs['allowed_mentions'].users)
        interaction.id += 1
        await self.service.execute(interaction, 'gift', member=SimpleNamespace(id=30, bot=True), amount=10)
        self.assertEqual(self.store.balance(1, 10), 750)
        interaction.id += 1
        await self.service.execute(interaction, 'gift', member=interaction.user, amount=10)
        self.assertEqual(self.store.balance(1, 10), 750)

    async def test_gift_command_registration_and_required_target(self):
        bot = commands.Bot(command_prefix='!', intents=discord.Intents.default())
        with patch('casino.CasinoStore', return_value=self.store):
            service = register_casino(bot)
        command = bot.tree.get_command('user').get_command('jewel').get_command('gift')
        self.assertTrue(all(parameter.required for parameter in command.parameters))
        service.execute = AsyncMock()
        await command.callback('interaction', 'recipient', 100)
        service.execute.assert_awaited_once_with('interaction', 'gift', member='recipient', amount=100)


if __name__ == '__main__':
    unittest.main()
