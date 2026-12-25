"""Voice study sessions and private rankings backed up with the casino DB."""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from datetime import date, datetime, time as midnight, timedelta, timezone
import logging
import sqlite3
import time

import discord
from discord import app_commands
from discord.ext import tasks

from command_groups import get_subgroup


log = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))
PERIODS = {'today': '今日', 'week': '今週', 'month': '今月', 'all': '全期間'}
PAGE_SIZE = 8


class StudyStore:
    def __init__(self, connect):
        self.connect = connect
        with closing(connect()) as db, db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS study_sessions (
                    id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    subject TEXT NOT NULL,
                    started_at INTEGER NOT NULL,
                    active_since INTEGER,
                    finished_at INTEGER
                );
                CREATE UNIQUE INDEX IF NOT EXISTS study_active_user
                    ON study_sessions(guild_id,user_id) WHERE finished_at IS NULL;
                CREATE INDEX IF NOT EXISTS study_finished_users
                    ON study_sessions(guild_id,user_id) WHERE finished_at IS NOT NULL;
                CREATE TABLE IF NOT EXISTS study_days (
                    session_id INTEGER NOT NULL REFERENCES study_sessions(id),
                    day TEXT NOT NULL,
                    seconds INTEGER NOT NULL,
                    PRIMARY KEY(session_id, day)
                );
            ''')
            # Only connected time persisted by the last checkpoint survives a restart.
            db.execute('UPDATE study_sessions SET active_since=NULL WHERE finished_at IS NULL')

    @contextmanager
    def write(self):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            yield db

    @staticmethod
    def current(db, guild_id, user_id):
        return db.execute('''
            SELECT * FROM study_sessions WHERE guild_id=? AND user_id=? AND finished_at IS NULL
        ''', (guild_id, user_id)).fetchone()

    @staticmethod
    def accrue(db, session, now):
        start = session['active_since']
        if start is None:
            return
        while start < now:
            day = datetime.fromtimestamp(start, JST).date()
            boundary = int(datetime.combine(day + timedelta(days=1), midnight.min, JST).timestamp())
            end = min(now, boundary)
            db.execute('''
                INSERT INTO study_days VALUES(?,?,?)
                ON CONFLICT(session_id,day) DO UPDATE SET seconds=seconds+excluded.seconds
            ''', (session['id'], day.isoformat(), end - start))
            start = end

    @staticmethod
    def elapsed(db, session, now):
        saved = db.execute('SELECT COALESCE(SUM(seconds),0) FROM study_days WHERE session_id=?',
                           (session['id'],)).fetchone()[0]
        active = session['active_since']
        return saved + (max(0, now - active) if active is not None else 0)

    def start(self, guild_id, user_id, now, subject=None):
        with self.write() as db:
            session = self.current(db, guild_id, user_id)
            if session is None:
                db.execute('''
                    INSERT INTO study_sessions(guild_id,user_id,subject,started_at,active_since)
                    VALUES(?,?,?,?,?)
                ''', (guild_id, user_id, (subject or '').strip() or '未指定', now, now))
                return '計測を開始しました。'
            if session['active_since'] is not None:
                return 'すでに計測中です。'
            db.execute('UPDATE study_sessions SET active_since=? WHERE id=?', (now, session['id']))
            return '計測を再開しました。'

    def stop(self, guild_id, user_id, now, *, finish=False):
        with self.write() as db:
            session = self.current(db, guild_id, user_id)
            if session is None:
                return '進行中の勉強はありません。'
            self.accrue(db, session, now)
            db.execute('UPDATE study_sessions SET active_since=NULL, finished_at=? WHERE id=?',
                       (now if finish else None, session['id']))
            seconds = self.elapsed(db, dict(session, active_since=None), now)
            if not finish:
                return '休憩中です。'
            return f'勉強を終了しました。記録時間は **{duration(seconds)}** です。'

    def board(self, guild_id, user_id, now):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN')
            session = self.current(db, guild_id, user_id)
            if session is None:
                return None
            return session['subject'], self.elapsed(db, session, now), session['active_since'] is not None

    def checkpoint(self, now, *, pause=False):
        with self.write() as db:
            sessions = db.execute('SELECT * FROM study_sessions WHERE active_since IS NOT NULL').fetchall()
            for session in sessions:
                if not pause:
                    self.accrue(db, session, now)
                active_since = None if pause else max(now, session['active_since'])
                db.execute('UPDATE study_sessions SET active_since=? WHERE id=?',
                           (active_since, session['id']))

    def rank(self, guild_id, user_id, period, page, today):
        day = today.isoformat()
        start, end = period_dates(period, today)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN')
            totals = db.execute('''
                SELECT s.user_id, SUM(d.seconds) AS seconds
                FROM study_sessions s JOIN study_days d ON d.session_id=s.id
                WHERE s.guild_id=? AND s.finished_at IS NOT NULL AND d.day BETWEEN ? AND ?
                GROUP BY s.user_id
            ''', (guild_id, start, end)).fetchall()
            score = next((row['seconds'] for row in totals if row['user_id'] == user_id), 0)
            position = 1 + sum(row['seconds'] > score for row in totals) if score else None
            days = dict(db.execute('''
                SELECT d.day,SUM(d.seconds)
                FROM study_sessions s JOIN study_days d ON d.session_id=s.id
                WHERE s.guild_id=? AND s.user_id=? AND s.finished_at IS NOT NULL
                GROUP BY d.day
            ''', (guild_id, user_id)))
            filters = '''
                FROM study_sessions s JOIN study_days d ON d.session_id=s.id
                WHERE s.guild_id=? AND s.user_id=? AND s.finished_at IS NOT NULL AND d.day BETWEEN ? AND ?
            '''
            params = (guild_id, user_id, start, end)
            count = db.execute('SELECT COUNT(*) ' + filters, params).fetchone()[0]
            pages = max(1, (count + PAGE_SIZE - 1) // PAGE_SIZE)
            page = min(max(0, page), pages - 1)
            entries = db.execute(
                'SELECT d.day,s.subject,d.seconds ' + filters +
                ' ORDER BY d.day DESC,s.started_at DESC,s.id DESC LIMIT ? OFFSET ?',
                (*params, PAGE_SIZE, page * PAGE_SIZE),
            ).fetchall()
        return entries, page, pages, score, days.get(day, 0), sum(days.values()), streak(days, today), position, len(totals)


def period_dates(period, today):
    if period == 'week':
        start = today - timedelta(days=today.weekday())
        end = start + timedelta(days=6)
    elif period == 'month':
        start = today.replace(day=1)
        end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    else:
        start = date.min if period == 'all' else today
        end = today
    return start.isoformat(), end.isoformat()


def streak(days, today):
    end = today if today.isoformat() in days else today - timedelta(days=1)
    start = end
    while start.isoformat() in days:
        start -= timedelta(days=1)
    count = (end - start).days
    return f'{count}日間（{start + timedelta(days=1)}〜{end}）' if count else '0日'


def duration(seconds):
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return (f'{hours}時間' if hours else '') + f'{minutes}分{seconds:02}秒'


class PrivateView(discord.ui.View):
    def __init__(self, owner_id):
        super().__init__(timeout=600)
        self.owner_id = owner_id

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message('このボードは表示した本人だけが操作できます。', ephemeral=True)
        return False


class StudyBoard(PrivateView):
    def __init__(self, service, owner_id, state):
        super().__init__(owner_id)
        self.service = service
        self.start.disabled = state is not None and state[2]
        self.start.label = '再開' if state else '開始'
        self.pause.disabled = state is None or not state[2]
        self.finish.disabled = state is None

    @discord.ui.button(label='開始', style=discord.ButtonStyle.success)
    async def start(self, interaction, button):
        await self.service.board(interaction, 'start', component=True)

    @discord.ui.button(label='休憩', style=discord.ButtonStyle.secondary)
    async def pause(self, interaction, button):
        await self.service.board(interaction, 'stop', component=True)

    @discord.ui.button(label='終了して保存', style=discord.ButtonStyle.primary)
    async def finish(self, interaction, button):
        await self.service.board(interaction, 'finish', component=True)

    @discord.ui.button(label='表示更新', style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction, button):
        await self.service.board(interaction, component=True)


class StudyRank(PrivateView):
    def __init__(self, service, owner_id, period, page, pages):
        super().__init__(owner_id)
        self.service, self.period, self.page = service, period, page
        self.period_select.options = [
            discord.SelectOption(label=label, value=value, default=period == value)
            for value, label in PERIODS.items()
        ]
        self.previous.disabled = page == 0
        self.next.disabled = page + 1 >= pages

    @discord.ui.select(placeholder='集計期間')
    async def period_select(self, interaction, select):
        await self.service.rank(interaction, select.values[0], component=True)

    @discord.ui.button(label='前へ')
    async def previous(self, interaction, button):
        await self.service.rank(interaction, self.period, self.page - 1, component=True)

    @discord.ui.button(label='次へ')
    async def next(self, interaction, button):
        await self.service.rank(interaction, self.period, self.page + 1, component=True)


class StudyService:
    def __init__(self, store):
        self.store = store
        self.lock = asyncio.Lock()

    async def board(self, interaction, action=None, subject=None, *, component=False):
        await interaction.response.defer(ephemeral=True, thinking=not component)
        guild_id, user_id = interaction.guild_id, interaction.user.id
        async with self.lock:
            now = int(time.time())
            notice = None
            if action == 'start':
                voice = interaction.user.voice
                if voice is None or voice.channel is None:
                    notice = 'VCに参加してから勉強を開始してください。'
                else:
                    notice = await asyncio.to_thread(self.store.start, guild_id, user_id, now, subject)
            elif action in ('stop', 'finish'):
                notice = await asyncio.to_thread(self.store.stop, guild_id, user_id, now, finish=action == 'finish')
            state = await asyncio.to_thread(self.store.board, guild_id, user_id, now)
        embed = discord.Embed(title='📚 勉強タイマー', description=notice, color=discord.Color.blue())
        if state:
            content, seconds, active = state
            embed.add_field(name='勉強内容', value=discord.utils.escape_markdown(content), inline=False)
            embed.add_field(name='状態', value='計測中' if active else '休憩中')
            embed.add_field(name='勉強時間', value=duration(seconds))
        else:
            embed.add_field(name='状態', value='進行中の勉強はありません。')
        await interaction.edit_original_response(embed=embed, view=StudyBoard(self, user_id, state),
                                                 allowed_mentions=discord.AllowedMentions.none())

    async def rank(self, interaction, period='today', page=0, *, component=False):
        await interaction.response.defer(ephemeral=True, thinking=not component)
        today = datetime.now(JST).date()
        user_id = interaction.user.id
        result = await asyncio.to_thread(self.store.rank, interaction.guild_id, user_id, period, page, today)
        entries, page, pages, score, daily, total, consecutive, position, participants = result
        start, end = period_dates(period, today)
        span = f'{start}〜{end}' if period in ('week', 'month') else (end if period == 'today' else '全期間')
        embed = discord.Embed(title=f'📚 学習記録｜{PERIODS[period]}', description=span, color=discord.Color.blue())
        embed.add_field(name='今日の勉強時間', value=duration(daily))
        embed.add_field(name='期間内の勉強時間', value=duration(score))
        embed.add_field(name='累計勉強時間', value=duration(total))
        embed.add_field(name='連続学習日', value=consecutive)
        embed.add_field(name='サーバー内順位', value=f'{position}位 / {participants}人' if position else '順位なし')
        for entry in entries:
            subject = discord.utils.escape_markdown(entry['subject'])
            embed.add_field(name=f"{entry['day']}｜{duration(entry['seconds'])}", value=subject, inline=False)
        if not entries:
            embed.add_field(name='履歴', value='この期間の記録はありません。', inline=False)
        embed.set_footer(text=f'{page + 1} / {pages} ページ · 日本時間')
        await interaction.edit_original_response(embed=embed, view=StudyRank(self, user_id, period, page, pages),
                                                 allowed_mentions=discord.AllowedMentions.none())

    async def voice_state(self, member, before, after):
        if member.bot or before.channel is None or after.channel is not None:
            return
        async with self.lock:
            await asyncio.to_thread(self.store.stop, member.guild.id, member.id, int(time.time()), finish=True)

    async def disconnected(self):
        async with self.lock:
            await asyncio.to_thread(self.store.checkpoint, int(time.time()), pause=True)


def register_study(bot, connect):
    service = StudyService(StudyStore(connect))
    group = get_subgroup(bot, 'user', 'study', 'VCで勉強時間を記録')

    @group.command(name='start', description='VCで勉強時間の計測を開始・再開します')
    @app_commands.describe(content='勉強内容（新しく始めるときに指定できます）')
    async def start(interaction: discord.Interaction, content: app_commands.Range[str, 1, 100] | None = None):
        await service.board(interaction, 'start', content)

    @group.command(name='board', description='勉強タイマーと操作ボタンを表示します')
    async def board(interaction: discord.Interaction):
        await service.board(interaction)

    @group.command(name='stop', description='勉強時間の計測を一時停止します')
    async def stop(interaction: discord.Interaction):
        await service.board(interaction, 'stop')

    @group.command(name='finish', description='勉強を終了し、計測した時間を保存します')
    async def finish(interaction: discord.Interaction):
        await service.board(interaction, 'finish')

    @group.command(name='rank', description='自分の学習記録とサーバー内順位を表示します')
    @app_commands.choices(period=[app_commands.Choice(name=label, value=value) for value, label in PERIODS.items()])
    async def rank(interaction: discord.Interaction, period: str = 'today'):
        await service.rank(interaction, period)

    @tasks.loop(seconds=30)
    async def checkpoint():
        if bot.is_ready():
            async with service.lock:
                if bot.is_ready():
                    try:
                        await asyncio.to_thread(service.store.checkpoint, int(time.time()))
                    except sqlite3.Error:
                        log.exception('Could not save the study timer checkpoint')

    async def ready():
        if not checkpoint.is_running():
            checkpoint.start()

    bot.add_listener(service.voice_state, 'on_voice_state_update')
    bot.add_listener(service.disconnected, 'on_disconnect')
    bot.add_listener(ready, 'on_ready')
    return service
