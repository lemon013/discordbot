"""Publish GameBot commands globally and clean old guild copies."""
import logging

log = logging.getLogger(__name__)

# Old top-level commands are removed after the tagged namespaces are published.
OBSOLETE_COMMAND_NAMES = {
    'link', 'delete', 'give', 'player', 'vs', 'wordwolfex', 'level', 'xp',
    'xpbonus', 'casino', 'jewel', 'ai', 'birthday', 'purgeuser', 'guess',
    'othello', 'aki', '8192game', '8192games', 'tensei', 'kakigoori', 'ping',
    'shop', 'version', 'blackjack', 'draw', 'tyuusen', 'info', 'sound',
    'voice', 'music', 'youtube', 'youtube_search', 'search', 'leaderboard',
    'rank', 'settings', 'daily', 'balance', 'history', 'gift', 'read', 'soundboard',
}


async def sync_cloud_commands(bot, test_guild_id=None):
    import discord
    managed = {command.name for command in bot.tree.get_commands()}
    target = discord.Object(id=int(test_guild_id)) if test_guild_id else None
    global_commands = await bot.tree.sync()
    log.info('Synced %s global GameBot commands', len(global_commands))

    # Global and guild commands can leave duplicate entries after changing modes.
    # Remove only this project's commands from the other scopes.
    scopes = {guild.id: guild for guild in bot.guilds}
    if target:
        scopes[target.id] = target
    for guild in scopes.values():
        try:
            commands = await bot.tree.fetch_commands(guild=guild)
            for command in commands:
                if command.type == discord.AppCommandType.chat_input and (
                    command.name in OBSOLETE_COMMAND_NAMES or command.name in managed
                ):
                    await command.delete()
                    log.info('Removed duplicate/obsolete cloud command /%s (scope=%s)',
                             command.name, guild.id if guild else 'global')
        except Exception:
            log.exception('Could not clean cloud command scope %s', guild.id if guild else 'global')
    log.info('Cloud tagged commands ready: %s', ', '.join(sorted(managed)))
