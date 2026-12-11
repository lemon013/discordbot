"""Guild-local jewel wallets and atomic, replay-safe casino games."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime, timezone, timedelta
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

import discord
from discord import app_commands
from storage import database_path, mark_initialized
from command_groups import get_subgroup

log = logging.getLogger(__name__)
INITIAL_JEWELS = 0
DAILY_JEWELS = 500
MIN_BET, MAX_BET = 10, 10000
MAX_BALANCE = 10**15
SYMBOLS = ('💎', '⭐', '🔔', '🍒', '🍇', '🍋')
TRIPLE_MULTIPLIERS = (50, 20, 15, 10, 8, 5)
JST = timezone(timedelta(hours=9))
GAME_NAMES = dict(slot='スロット', coinflip='コイントス', dice='サイコロ')


class CasinoError(Exception):
    pass


def draw(game, wager, choice=None):
    if game == 'slot':
        reels = [secrets.randbelow(len(SYMBOLS)) for _ in range(3)]
        distinct = len(set(reels))
        multiplier = TRIPLE_MULTIPLIERS[reels[0]] if distinct == 1 else (1 if distinct == 2 else 0)
        return {'outcome': ' '.join(SYMBOLS[index] for index in reels), 'payout': wager * multiplier}
    if game == 'coinflip':
        face = secrets.randbelow(2)
        return {'outcome': ('表', '裏')[face], 'choice': ('表', '裏')[choice],
                'payout': wager * 19 // 10 if face == choice else 0}
    number = secrets.randbelow(6) + 1
    return {'outcome': str(number), 'choice': str(choice), 'payout': wager * 11 // 2 if number == choice else 0}


class CasinoStore:
    def __init__(self, path=None, levels=None):
        self.path = Path(path) if path is not None else database_path('casino')
        self.levels = levels
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            from ticket_store import initialize
            initialize(db)
            db.executescript('''
                CREATE TABLE IF NOT EXISTS casino_wallets (
                    guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                    balance INTEGER NOT NULL CHECK(balance>=0),last_daily TEXT,
                    daily_streak INTEGER NOT NULL DEFAULT 0,last_play REAL,
                    PRIMARY KEY(guild_id,user_id));
                CREATE TABLE IF NOT EXISTS casino_transactions (
                    event_id TEXT PRIMARY KEY,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,delta INTEGER NOT NULL,balance_after INTEGER NOT NULL,
                    payload TEXT NOT NULL,created_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS casino_history ON casino_transactions(guild_id,user_id,created_at DESC);
                CREATE INDEX IF NOT EXISTS casino_ranking ON casino_wallets(guild_id,balance DESC,user_id);
                CREATE TABLE IF NOT EXISTS jewel_gift_codes (
                    code TEXT PRIMARY KEY CHECK(length(code)=8),
                    guild_id INTEGER NOT NULL, created_by INTEGER NOT NULL,
                    amount INTEGER NOT NULL CHECK(amount BETWEEN 1 AND 300),
                    expires_at REAL NOT NULL, created_at REAL NOT NULL,
                    disabled INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS jewel_gift_codes_guild ON jewel_gift_codes(guild_id,expires_at DESC,code);
                CREATE TABLE IF NOT EXISTS jewel_gift_code_claims (
                    code TEXT NOT NULL REFERENCES jewel_gift_codes(code),
                    user_id INTEGER NOT NULL, claimed_at REAL NOT NULL,
                    PRIMARY KEY(code,user_id));
            ''')
            wallet_columns = {row['name'] for row in db.execute('PRAGMA table_info(casino_wallets)')}
            if 'daily_streak' not in wallet_columns:
                db.execute('ALTER TABLE casino_wallets ADD COLUMN daily_streak INTEGER NOT NULL DEFAULT 0')
            gift_code_columns = {row['name'] for row in db.execute('PRAGMA table_info(jewel_gift_codes)')}
            if 'disabled' not in gift_code_columns:
                db.execute('ALTER TABLE jewel_gift_codes ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0')
        mark_initialized(self.path)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def wallet(db, guild_id, user_id):
        db.execute('INSERT OR IGNORE INTO casino_wallets(guild_id,user_id,balance) VALUES(?,?,?)',
                   (guild_id, user_id, INITIAL_JEWELS))
        return dict(db.execute('SELECT * FROM casino_wallets WHERE guild_id=? AND user_id=?', (guild_id, user_id)).fetchone())

    @staticmethod
    def replay(db, event_id, guild_id, user_id, kind):
        row = db.execute('SELECT * FROM casino_transactions WHERE event_id=?', (event_id,)).fetchone()
        if not row:
            return None
        if (row['guild_id'], row['user_id'], row['kind']) != (guild_id, user_id, kind):
            raise CasinoError('この操作は既に処理されています。')
        return json.loads(row['payload'])

    @staticmethod
    def finish(db, event_id, guild_id, user_id, kind, old_balance, result, now):
        balance = result['balance']
        if not 0 <= balance <= MAX_BALANCE:
            raise CasinoError('ジュエルの保有上限を超えるため処理できません。')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='blackjack_rounds'").fetchone():
            reserved = sum(row[0] * 5 // 2 for row in db.execute(
                "SELECT wager FROM blackjack_rounds WHERE guild_id=? AND user_id=? AND status='active'", (guild_id, user_id)))
            if balance + reserved > MAX_BALANCE:
                raise CasinoError('ブラックジャックの払い戻し分を確保するため、保有上限付近では処理できません。')
        db.execute('UPDATE casino_wallets SET balance=? WHERE guild_id=? AND user_id=?', (balance, guild_id, user_id))
        db.execute('INSERT INTO casino_transactions VALUES(?,?,?,?,?,?,?,?)',
                   (event_id, guild_id, user_id, kind, balance - old_balance, balance,
                    json.dumps(result, ensure_ascii=False), now))
        return result

    def balance(self, guild_id, user_id):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            return self.wallet(db, guild_id, user_id)['balance']

    def reward_levels(self, guild_id, user_id, before, after):
        """Pay each newly reached level once, with history and balance atomic."""
        if not 0 <= before <= 100 or not 0 <= after <= 100:
            raise ValueError('Invalid level')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('''CREATE TABLE IF NOT EXISTS casino_level_rewards (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                highest_level INTEGER NOT NULL, PRIMARY KEY(guild_id,user_id))''')
            db.execute('INSERT OR IGNORE INTO casino_level_rewards VALUES(?,?,?)',
                       (guild_id, user_id, before))
            highest = db.execute('SELECT highest_level FROM casino_level_rewards WHERE guild_id=? AND user_id=?',
                                 (guild_id, user_id)).fetchone()[0]
            target = max(highest, before, after)
            reward = max(0, after - max(highest, before)) * 200
            if reward:
                wallet = self.wallet(db, guild_id, user_id)
                result = dict(balance=wallet['balance'] + reward, reward=reward, level=after)
                self.finish(db, f'level:{guild_id}:{user_id}:{after}', guild_id, user_id,
                            'level_reward', wallet['balance'], result, time.time())
            db.execute('UPDATE casino_level_rewards SET highest_level=? WHERE guild_id=? AND user_id=?',
                       (target, guild_id, user_id))
            return reward

    def daily(self, guild_id, user_id, event_id, now=None):
        now = time.time() if now is None else now
        day = datetime.fromtimestamp(now, JST).date().isoformat()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = self.replay(db, event_id, guild_id, user_id, 'daily')
            if previous is not None:
                return previous
            wallet = self.wallet(db, guild_id, user_id)
            if wallet['last_daily'] and wallet['last_daily'] >= day:
                raise CasinoError('本日のデイリー報酬は受け取り済みです。日本時間0時にリセットされます。')
            yesterday = (datetime.fromisoformat(day).date() - timedelta(days=1)).isoformat()
            streak = min(100, wallet['daily_streak'] + 1) if wallet['last_daily'] == yesterday else 1
            bonus_percent = streak
            reward = DAILY_JEWELS * (100 + bonus_percent) // 100
            result = dict(balance=wallet['balance'] + reward, reward=reward, base_reward=DAILY_JEWELS,
                          streak=streak, bonus_percent=bonus_percent)
            db.execute('UPDATE casino_wallets SET last_daily=?,daily_streak=? WHERE guild_id=? AND user_id=?',
                       (day, streak, guild_id, user_id))
            return self.finish(db, event_id, guild_id, user_id, 'daily', wallet['balance'], result, now)

    def prepare_game_db(self, db):
        if self.levels is not None:
            from solo_rewards import attach_levels
            return attach_levels(db, self, self.levels)
        return None

    def award_game_xp(self, db, guild_id, user_id, event_id, won):
        from ticket_store import add_in
        add_in(db, guild_id, user_id, 'ticket:casino:' + event_id, 1, 'casino')
        if self.levels is None:
            return None
        from solo_rewards import grant_in
        alias = 'main' if self.path.resolve() == self.levels.path.resolve() else 'levels'
        return grant_in(db, self, alias, guild_id, user_id, 'solo:casino:' + event_id, 5 if won else 3)

    def play(self, guild_id, user_id, event_id, game, wager, choice=None, now=None):
        if game not in GAME_NAMES or not isinstance(wager, int) or not MIN_BET <= wager <= MAX_BET:
            raise CasinoError(f'賭け金は{MIN_BET}〜{MAX_BET:,}ジュエルで指定してください。')
        if game == 'coinflip' and choice not in (0, 1):
            raise CasinoError('表または裏を選んでください。')
        if game == 'dice' and (not isinstance(choice, int) or not 1 <= choice <= 6):
            raise CasinoError('1〜6を選んでください。')
        now = time.time() if now is None else now
        with closing(self.connect()) as db, db:
            self.prepare_game_db(db)
            db.execute('BEGIN IMMEDIATE')
            previous = self.replay(db, event_id, guild_id, user_id, game)
            if previous is not None:
                if previous.get('xp_reward'):
                    previous['xp_reward']['new'] = False
                return previous
            wallet = self.wallet(db, guild_id, user_id)
            if wallet['last_play'] is not None and now - wallet['last_play'] < 3:
                raise CasinoError('ゲームは3秒ほど間隔をあけてください。')
            if wallet['balance'] < wager:
                raise CasinoError(f"ジュエルが足りません。現在の残高：💎 {wallet['balance']:,} ジュエル")
            result = draw(game, wager, choice)
            result.update(wager=wager, game=game, balance=wallet['balance'] - wager + result['payout'])
            result['xp_reward'] = self.award_game_xp(db, guild_id, user_id, event_id, result['payout'] > wager)
            db.execute('UPDATE casino_wallets SET last_play=? WHERE guild_id=? AND user_id=?', (now, guild_id, user_id))
            return self.finish(db, event_id, guild_id, user_id, game, wallet['balance'], result, now)

    def edit(self, guild_id, user_id, event_id, mode, amount, actor_id, now=None):
        if mode not in ('add', 'subtract', 'set') or not isinstance(amount, int) or not 0 <= amount <= 10**9:
            raise CasinoError('編集方法と0〜10億の数値を指定してください。')
        now = time.time() if now is None else now
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = self.replay(db, event_id, guild_id, user_id, 'edit')
            if previous is not None:
                return previous
            wallet = self.wallet(db, guild_id, user_id)
            balance = {'add': wallet['balance'] + amount, 'subtract': max(0, wallet['balance'] - amount), 'set': amount}[mode]
            result = dict(balance=balance, old_balance=wallet['balance'], mode=mode, amount=amount, actor_id=actor_id)
            return self.finish(db, event_id, guild_id, user_id, 'edit', wallet['balance'], result, now)

    def gift(self, guild_id, sender_id, recipient_id, event_id, amount, now=None):
        if sender_id == recipient_id:
            raise CasinoError('自分自身にはジュエルを送れません。')
        if not isinstance(amount, int) or not 1 <= amount <= 10**9:
            raise CasinoError('送るジュエルは1〜10億で指定してください。')
        now = time.time() if now is None else now
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = self.replay(db, event_id, guild_id, sender_id, 'gift_send')
            if previous is not None:
                if previous['recipient_id'] != recipient_id or previous['amount'] != amount:
                    raise CasinoError('処理済みの送金内容と一致しません。')
                return previous
            sender = self.wallet(db, guild_id, sender_id)
            if sender['balance'] < amount:
                raise CasinoError(f"ジュエルが足りません。現在の残高：💎 {sender['balance']:,} ジュエル")
            recipient = self.wallet(db, guild_id, recipient_id)
            if recipient['balance'] + amount > MAX_BALANCE:
                raise CasinoError('相手のジュエル保有上限を超えるため送れません。')
            sent = dict(balance=sender['balance'] - amount, amount=amount, recipient_id=recipient_id)
            received = dict(balance=recipient['balance'] + amount, amount=amount, sender_id=sender_id)
            # Both balances and both history entries commit together or all roll back.
            self.finish(db, event_id, guild_id, sender_id, 'gift_send', sender['balance'], sent, now)
            self.finish(db, event_id + ':received', guild_id, recipient_id, 'gift_receive', recipient['balance'], received, now)
            return sent

    def spend_ai_chat(self, guild_id, user_id, event_id, amount=50, now=None):
        """Debit one AI-chat charge exactly once before the provider is contacted."""
        if not isinstance(amount, int) or amount < 1:
            raise ValueError('Invalid AI chat charge')
        now = time.time() if now is None else now
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous = self.replay(db, event_id, guild_id, user_id, 'ai_chat')
            if previous is not None:
                return previous
            wallet = self.wallet(db, guild_id, user_id)
            if wallet['balance'] < amount:
                raise CasinoError(f'AIチャットには💎 {amount:,}ジュエル必要です。現在の残高：💎 {wallet["balance"]:,} ジュエル')
            result = dict(balance=wallet['balance'] - amount, cost=amount)
            return self.finish(db, event_id, guild_id, user_id, 'ai_chat', wallet['balance'], result, now)

    @staticmethod
    def _gift_code():
        # randbelow keeps leading zeroes, unlike converting a random integer to str.
        return ''.join(str(secrets.randbelow(10)) for _ in range(8))

    def create_gift_code(self, guild_id, creator_id, amount, expires_hours, code=None, now=None):
        """Create a guild-local redeemable code, retrying only generated collisions."""
        if not isinstance(amount, int) or not 1 <= amount <= 300:
            raise CasinoError('配布ジュエルは1〜300で指定してください。')
        if not isinstance(expires_hours, int) or not 24 <= expires_hours <= 168:
            raise CasinoError('有効期限は24〜168時間で指定してください。')
        if code is not None and (not isinstance(code, str) or not re.fullmatch(r'\d{8}', code)):
            raise CasinoError('ギフトコードは8桁の数字で指定してください。')
        now = time.time() if now is None else now
        expires_at = now + expires_hours * 3600
        # A generated code has 100 million possibilities.  Retrying protects the
        # unique database constraint without weakening caller-supplied conflicts.
        for _ in range(100 if code is None else 1):
            candidate = self._gift_code() if code is None else code
            try:
                with closing(self.connect()) as db, db:
                    db.execute('INSERT INTO jewel_gift_codes(code,guild_id,created_by,amount,expires_at,created_at) VALUES(?,?,?,?,?,?)',
                               (candidate, guild_id, creator_id, amount, expires_at, now))
                return dict(code=candidate, guild_id=guild_id, creator_id=creator_id,
                            amount=amount, expires_at=expires_at, created_at=now)
            except sqlite3.IntegrityError:
                if code is not None:
                    raise CasinoError('そのギフトコードはすでに使用されています。別のコードを指定してください。')
        raise CasinoError('ギフトコードの生成に失敗しました。もう一度お試しください。')

    def list_gift_codes(self, guild_id, page=1, page_size=10):
        if not isinstance(page, int) or page < 1:
            raise ValueError('Invalid page')
        with closing(self.connect()) as db:
            rows = db.execute('''
                SELECT c.code,c.created_by,c.amount,c.expires_at,c.created_at,c.disabled,
                       COUNT(r.user_id) AS claimed_count
                FROM jewel_gift_codes AS c
                LEFT JOIN jewel_gift_code_claims AS r ON r.code=c.code
                WHERE c.guild_id=?
                GROUP BY c.code
                ORDER BY c.created_at DESC,c.code DESC
                LIMIT ? OFFSET ?''', (guild_id, page_size, (page - 1) * page_size)).fetchall()
            total = db.execute('SELECT COUNT(*) FROM jewel_gift_codes WHERE guild_id=?', (guild_id,)).fetchone()[0]
        return [dict(row) for row in rows], total

    def disable_gift_code(self, guild_id, code):
        """Irreversibly disable one code in its owning guild."""
        if not isinstance(code, str) or not re.fullmatch(r'\d{8}', code):
            raise CasinoError('ギフトコードは8桁の数字で指定してください。')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            gift = db.execute('SELECT * FROM jewel_gift_codes WHERE code=? AND guild_id=?',
                              (code, guild_id)).fetchone()
            if gift is None:
                raise CasinoError('このギフトコードは存在しないか、このサーバーのものではありません。')
            if gift['disabled']:
                raise CasinoError('このギフトコードはすでに無効化されています。')
            db.execute('UPDATE jewel_gift_codes SET disabled=1 WHERE code=? AND guild_id=?', (code, guild_id))
            return dict(gift)

    def redeem_gift_code(self, guild_id, user_id, code, now=None):
        if not isinstance(code, str) or not re.fullmatch(r'\d{8}', code):
            raise CasinoError('ギフトコードは8桁の数字で入力してください。')
        now = time.time() if now is None else now
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            gift = db.execute('SELECT * FROM jewel_gift_codes WHERE code=? AND guild_id=?', (code, guild_id)).fetchone()
            if gift is None:
                raise CasinoError('このギフトコードは存在しないか、このサーバーでは利用できません。')
            if gift['disabled']:
                raise CasinoError('このギフトコードは無効化されています。')
            if now >= gift['expires_at']:
                raise CasinoError('このギフトコードは有効期限切れです。')
            if db.execute('SELECT 1 FROM jewel_gift_code_claims WHERE code=? AND user_id=?', (code, user_id)).fetchone():
                raise CasinoError('このギフトコードは受取済みです（1人1回まで）。')
            wallet = self.wallet(db, guild_id, user_id)
            result = dict(balance=wallet['balance'] + gift['amount'], reward=gift['amount'], code=code)
            # The claim row and wallet ledger entry are in this one IMMEDIATE transaction.
            db.execute('INSERT INTO jewel_gift_code_claims(code,user_id,claimed_at) VALUES(?,?,?)', (code, user_id, now))
            self.finish(db, f'giftcode:{guild_id}:{code}:{user_id}', guild_id, user_id,
                        'giftcode', wallet['balance'], result, now)
            return result

    def leaderboard(self, guild_id):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                'SELECT user_id,balance FROM casino_wallets WHERE guild_id=? ORDER BY balance DESC,user_id LIMIT 10', (guild_id,))]

    def history(self, guild_id, user_id):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                "SELECT kind,delta,balance_after,created_at FROM casino_transactions WHERE guild_id=? AND user_id=? AND (kind!='solo_reward' OR delta!=0) ORDER BY created_at DESC,rowid DESC LIMIT 10",
                (guild_id, user_id))]


class Casino:
    def __init__(self, bot, store=None):
        self.bot = bot
        self.store = store or CasinoStore(levels=getattr(getattr(bot, 'leveling_service', None), 'store', None))

    async def execute(self, interaction, action, **values):
        await interaction.response.defer(thinking=True, ephemeral=action not in (*GAME_NAMES, 'leaderboard', 'gift'))
        if interaction.guild is None:
            await interaction.edit_original_response(content='このコマンドはサーバー内で使用してください。')
            return
        member = values.pop('member', None) or interaction.user
        if member.bot:
            await interaction.edit_original_response(content='Botはジュエルを利用できません。')
            return
        guild_id, user_id, event_id = interaction.guild_id, member.id, str(interaction.id)
        try:
            if action in GAME_NAMES:
                from xp_role_bonus import remember_roles
                await remember_roles(self.bot, interaction.guild, user_id, member)
                result = await asyncio.to_thread(self.store.play, guild_id, user_id, event_id, action, **values)
                net = result['payout'] - result['wager']
                embed = discord.Embed(title=f'🎰 {GAME_NAMES[action]}', description=result['outcome'],
                                      color=discord.Color.green() if net > 0 else discord.Color.red() if net < 0 else discord.Color.gold())
                if 'choice' in result:
                    embed.add_field(name='あなたの予想', value=result['choice'])
                embed.add_field(name='賭け金', value=f"💎 {result['wager']:,}")
                embed.add_field(name='払い戻し（賭け金込み）', value=f"💎 {result['payout']:,}")
                embed.add_field(name='収支', value=f'💎 {net:+,}')
                embed.add_field(name='残高', value=f"💎 {result['balance']:,} ジュエル", inline=False)
                if result.get('xp_reward'):
                    embed.add_field(name='経験値', value=f"+{result['xp_reward']['xp']} XP", inline=False)
                    from solo_rewards import notify_solo
                    await notify_solo(self.bot, interaction.guild, interaction.channel, result['xp_reward'])
                await interaction.edit_original_response(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                return
            if action == 'balance':
                balance = await asyncio.to_thread(self.store.balance, guild_id, user_id)
                text = f"<@{user_id}> の残高：**💎 {balance:,} ジュエル**"
            elif action == 'daily':
                result = await asyncio.to_thread(self.store.daily, guild_id, user_id, event_id)
                text = (f"🎁 デイリー報酬 **💎 {result['reward']:,} ジュエル** を受け取りました！"
                        f"\n連続受取：{result['streak']}日（+{result['bonus_percent']}%）"
                        f"\n残高：💎 {result['balance']:,} ジュエル")
            elif action == 'gift':
                result = await asyncio.to_thread(self.store.gift, guild_id, interaction.user.id, member.id,
                                                 event_id, values['amount'])
                text = f"🎁 <@{interaction.user.id}> が <@{member.id}> に **💎 {result['amount']:,} ジュエル** を送りました！"
            elif action == 'edit':
                if not interaction.user.guild_permissions.manage_guild:
                    raise CasinoError('この操作には「サーバー管理」権限が必要です。')
                result = await asyncio.to_thread(self.store.edit, guild_id, user_id, event_id, actor_id=interaction.user.id, **values)
                text = f"<@{user_id}> のジュエルを編集しました。\n💎 {result['old_balance']:,} → {result['balance']:,} ジュエル"
            elif action == 'leaderboard':
                rows = await asyncio.to_thread(self.store.leaderboard, guild_id)
                text = '**💎 ジュエルランキング**\n' + ('\n'.join(
                    f"{index}位 <@{row['user_id']}> — 💎 {row['balance']:,}" for index, row in enumerate(rows, 1)) or 'まだデータがありません。')
            elif action == 'history':
                rows = await asyncio.to_thread(self.store.history, guild_id, user_id)
                text = '**💎 最近のジュエル履歴（最大10件）**\n' + ('\n'.join(
                    f"<t:{int(row['created_at'])}:f> {GAME_NAMES.get(row['kind'], {'solo_reward': 'ソロゲーム報酬', 'level_reward': 'レベルアップ報酬', 'daily': 'デイリー', 'edit': '管理者編集', 'gift_send': '送金', 'gift_receive': '受取', 'shop': 'ショップ', 'blackjack_bet': 'ブラックジャック掛け金', 'blackjack': 'ブラックジャック払い戻し'}.get(row['kind'], row['kind']))}：💎 {row['delta']:+,} / 残高 {row['balance_after']:,}"
                    for row in rows) or 'まだ履歴がありません。')
            else:
                text = ('**🎰 カジノ / 💎ジュエル**\n初期残高：0ジュエル。デイリー：500ジュエル（日本時間0時更新）。\n'
                        '`/jewel balance` 残高 / `/jewel daily` デイリー / `/jewel history` 履歴\n'
                        '`/jewel leaderboard` ランキング / `/jewel edit` 管理者編集 / `/gift` ジュエルを送る\n'
                        '`/casino slot`：3つ揃い 💎50倍 / ⭐20倍 / 🔔15倍 / 🍒10倍 / 🍇8倍 / 🍋5倍。2つ揃いは1倍。\n'
                        '`/casino coinflip`：表・裏を当てると1.9倍。\n'
                        '`/casino dice`：1〜6を当てると5.5倍。\n'
                        '`/casino blackjack`：ヒット・スタンドで21を目指す。通常勝利2倍、最初の21は2.5倍、引き分けは返却。\n'
                        '賭け金：10〜10,000。倍率は賭け金を含む払い戻しで、小数点以下切り捨て。外れは0。\n'
                        'ジュエルはこのサーバー内のゲーム用通貨です。')
            await interaction.edit_original_response(content=text, allowed_mentions=discord.AllowedMentions.none())
        except CasinoError as error:
            await interaction.edit_original_response(content=str(error), allowed_mentions=discord.AllowedMentions.none())
        except (sqlite3.Error, OSError):
            log.exception('Casino storage error in guild %s', guild_id)
            await interaction.edit_original_response(content='ジュエルの保存に失敗しました。管理者にお知らせください。')


def gift_code_list_text(rows, total, page):
    if not rows:
        return 'このページにギフトコードはありません。' if total else '作成されたギフトコードはありません。'
    entries = []
    for row in rows:
        status = ' / **無効**' if row['disabled'] else ''
        entries.append(
            f"`{row['code']}` — 作成者 <@{row['created_by']}> / 💎 {row['amount']:,} / "
            f"受取 {row['claimed_count']:,}人 / 期限 <t:{int(row['expires_at'])}:F>{status}")
    return f'**ギフトコード一覧（{total}件・{page}ページ目）**\n' + '\n'.join(entries)


class GiftCodeListView(discord.ui.View):
    """Short-lived, owner-only disable controls for an ephemeral gift-code list."""
    def __init__(self, service, guild_id, owner_id, page, rows, total):
        super().__init__(timeout=300)
        self.service = service
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.page = page
        self.total = total
        for row in rows:
            button = discord.ui.Button(
                label=f"無効化 {row['code']}", style=discord.ButtonStyle.danger,
                custom_id=f"giftcode:disable:{row['code']}", disabled=bool(row['disabled']))
            button.callback = self._disable_callback(row['code'])
            self.add_item(button)

    def _disable_callback(self, code):
        async def callback(interaction):
            permissions = getattr(interaction.user, 'guild_permissions', None)
            if interaction.user.id != self.owner_id or not getattr(permissions, 'manage_guild', False):
                await interaction.response.send_message('この一覧を表示した管理者だけが無効化できます。', ephemeral=True)
                return
            try:
                await asyncio.to_thread(self.service.store.disable_gift_code, self.guild_id, code)
                rows, total = await asyncio.to_thread(self.service.store.list_gift_codes, self.guild_id, self.page)
                view = GiftCodeListView(self.service, self.guild_id, self.owner_id, self.page, rows, total)
                await interaction.response.edit_message(
                    content=gift_code_list_text(rows, total, self.page), view=view,
                    allowed_mentions=discord.AllowedMentions.none())
            except CasinoError as error:
                await interaction.response.send_message(str(error), ephemeral=True)
            except (sqlite3.Error, OSError):
                log.exception('Gift code disabling failed in guild %s', self.guild_id)
                await interaction.response.send_message('ギフトコードを無効化できませんでした。管理者にお知らせください。', ephemeral=True)
        return callback


def register_casino(bot):
    service = Casino(bot)
    casino = app_commands.Group(name='casino', description='💎ジュエルで遊ぶカジノ', guild_only=True)
    jewel = app_commands.Group(name='jewel', description='💎ジュエルの残高・報酬', guild_only=True)
    admin_jewel = get_subgroup(bot, 'admin', 'jewel', 'ジュエルの管理')
    user_jewel = get_subgroup(bot, 'user', 'jewel', 'ジュエルの受取・確認')

    @casino.command(name='help', description='カジノの遊び方・配当を表示します')
    async def help_command(interaction: discord.Interaction):
        await service.execute(interaction, 'help')

    @casino.command(name='slot', description='スロットで遊びます')
    @app_commands.describe(wager='賭けるジュエル（10〜10000）')
    async def slot(interaction: discord.Interaction, wager: app_commands.Range[int, 10, 10000]):
        await service.execute(interaction, 'slot', wager=wager)

    @casino.command(name='coinflip', description='コインの表・裏を予想します')
    @app_commands.choices(side=[app_commands.Choice(name='表', value=0), app_commands.Choice(name='裏', value=1)])
    @app_commands.describe(wager='賭けるジュエル（10〜10000）', side='予想する面')
    async def coinflip(interaction: discord.Interaction, wager: app_commands.Range[int, 10, 10000], side: int):
        await service.execute(interaction, 'coinflip', wager=wager, choice=side)

    @casino.command(name='dice', description='サイコロの出目を予想します')
    @app_commands.describe(wager='賭けるジュエル（10〜10000）', number='予想する出目（1〜6）')
    async def dice(interaction: discord.Interaction, wager: app_commands.Range[int, 10, 10000], number: app_commands.Range[int, 1, 6]):
        await service.execute(interaction, 'dice', wager=wager, choice=number)

    @jewel.command(name='balance', description='ジュエル残高を確認します')
    async def balance(interaction: discord.Interaction, member: discord.Member | None = None):
        await service.execute(interaction, 'balance', member=member)

    @jewel.command(name='daily', description='1日1回、500ジュエルを受け取ります')
    async def daily(interaction: discord.Interaction):
        await service.execute(interaction, 'daily')

    @jewel.command(name='history', description='自分の最近のジュエル履歴を確認します')
    async def history(interaction: discord.Interaction):
        await service.execute(interaction, 'history')

    @jewel.command(name='leaderboard', description='ジュエル残高ランキングを表示します')
    async def leaderboard(interaction: discord.Interaction):
        await service.execute(interaction, 'leaderboard')

    @jewel.command(name='edit', description='ジュエルを加算・減算・指定します（サーバー管理者）')
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(mode=[app_commands.Choice(name='加算', value='add'), app_commands.Choice(name='減算', value='subtract'), app_commands.Choice(name='指定', value='set')])
    async def edit(interaction: discord.Interaction, mode: str, amount: app_commands.Range[int, 0, 1000000000], member: discord.Member | None = None):
        await service.execute(interaction, 'edit', mode=mode, amount=amount, member=member)

    @admin_jewel.command(name='giftcode', description='ジュエル配布用の8桁ギフトコードを作成します')
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(jewel='1人あたりの配布ジュエル（1〜300）', expires='有効期限（24〜168時間）',
                           code='任意の8桁数字（未指定ならランダム生成）')
    async def create_giftcode(interaction: discord.Interaction, jewel: app_commands.Range[int, 1, 300],
                              expires: app_commands.Range[int, 24, 168], code: str | None = None):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            result = await asyncio.to_thread(service.store.create_gift_code, interaction.guild_id,
                                             interaction.user.id, jewel, expires, code)
            await interaction.edit_original_response(
                content=(f"ギフトコードを作成しました。\nコード：`{result['code']}`\n"
                         f"配布：1人あたり 💎 {result['amount']:,}\n有効期限：<t:{int(result['expires_at'])}:F>"),
                allowed_mentions=discord.AllowedMentions.none())
        except CasinoError as error:
            await interaction.edit_original_response(content=str(error), allowed_mentions=discord.AllowedMentions.none())
        except (sqlite3.Error, OSError):
            log.exception('Gift code creation failed in guild %s', interaction.guild_id)
            await interaction.edit_original_response(content='ギフトコードを保存できませんでした。管理者にお知らせください。')

    @admin_jewel.command(name='giftlist', description='このサーバーのギフトコード一覧・無効化を表示します')
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    @app_commands.describe(page='ページ番号（1ページ10件）')
    async def list_giftcode(interaction: discord.Interaction, page: app_commands.Range[int, 1, 1000] = 1):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            rows, total = await asyncio.to_thread(service.store.list_gift_codes, interaction.guild_id, page)
            view = GiftCodeListView(service, interaction.guild_id, interaction.user.id, page, rows, total)
            await interaction.edit_original_response(
                content=gift_code_list_text(rows, total, page), view=view,
                allowed_mentions=discord.AllowedMentions.none())
        except (sqlite3.Error, OSError):
            log.exception('Gift code listing failed in guild %s', interaction.guild_id)
            await interaction.edit_original_response(content='ギフトコード一覧を取得できませんでした。管理者にお知らせください。')

    @user_jewel.command(name='code', description='8桁のギフトコードでジュエルを受け取ります')
    @app_commands.describe(code='8桁の数字ギフトコード')
    async def redeem_giftcode(interaction: discord.Interaction, code: str):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.user.bot:
            await interaction.edit_original_response(content='Botはギフトコードを受け取れません。')
            return
        try:
            result = await asyncio.to_thread(service.store.redeem_gift_code, interaction.guild_id,
                                             interaction.user.id, code)
            await interaction.edit_original_response(
                content=f"💎 {result['reward']:,}ジュエルを受け取りました！\n残高：💎 {result['balance']:,} ジュエル")
        except CasinoError as error:
            await interaction.edit_original_response(content=str(error), allowed_mentions=discord.AllowedMentions.none())
        except (sqlite3.Error, OSError):
            log.exception('Gift code redemption failed in guild %s', interaction.guild_id)
            await interaction.edit_original_response(content='受取結果を確認できませんでした。もう一度お試しください。重複して付与されることはありません。')

    @bot.tree.command(name='gift', description='相手に💎ジュエルを送ります')
    @app_commands.guild_only()
    @app_commands.describe(member='送り先のメンバー', amount='送るジュエル（1〜10億）')
    async def gift(interaction: discord.Interaction, member: discord.Member, amount: app_commands.Range[int, 1, 1000000000]):
        await service.execute(interaction, 'gift', member=member, amount=amount)

    from blackjack import register_blackjack
    register_blackjack(bot, casino, service.store)
    from give import register_give
    register_give(bot, service.store, jewel)
    bot.tree.add_command(casino)
    bot.tree.add_command(jewel)
    return service
