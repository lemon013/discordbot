import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

import discord

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'Discord-GameBot'))
from command_sync import sync_cloud_commands


class CommandSyncTests(unittest.TestCase):
    def check_scopes(self, target=None):
        deleted, synced, copied = [], [], []
        names = ['wordwolfex', '8192game', 'player', 'vs', 'link', 'delete', 'unrelated', 'give']

        class Command:
            def __init__(self, name, scope):
                self.name, self.scope = name, scope
                self.type = discord.AppCommandType.chat_input
            async def delete(self):
                deleted.append((self.scope, self.name))

        class Tree:
            def get_commands(self):
                return [SimpleNamespace(name=name) for name in names[:4]]
            def copy_global_to(self, guild):
                copied.append(guild.id)
            async def sync(self, guild=None):
                synced.append(guild.id if guild else None)
                # discord.py returns the commands it has just synchronized.
                return []
            async def fetch_commands(self, guild=None):
                scope = guild.id if guild else None
                return [Command(name, scope) for name in names]

        bot = SimpleNamespace(tree=Tree(), guilds=[SimpleNamespace(id=123), SimpleNamespace(id=456)])
        coroutine = sync_cloud_commands(bot, target)
        try:
            coroutine.send(None)
        except StopIteration:
            pass
        else:
            self.fail('Unexpected external I/O')
        self.assertEqual(synced, [None])
        self.assertEqual(copied, [])
        for scope in [123, 456]:
            self.assertIn((scope, 'link'), deleted)
            self.assertIn((scope, 'delete'), deleted)
            self.assertIn((scope, 'give'), deleted)
            self.assertNotIn((scope, 'unrelated'), deleted)
            for name in names[:4]:
                self.assertIn((scope, name), deleted)

    def test_global_production_cleans_old_guild_copies(self):
        self.check_scopes()

    def test_test_guild_cleans_global_and_other_guild_copies(self):
        self.check_scopes('123')


if __name__ == '__main__':
    unittest.main()
