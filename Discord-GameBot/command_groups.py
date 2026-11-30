"""Shared slash-command namespaces for the Discord bot."""
import discord
from discord import app_commands


def get_group(bot, name: str, description: str, *, guild_only: bool = True):
    groups = getattr(bot, "_tagged_command_groups", None)
    if groups is None:
        groups = {}
        bot._tagged_command_groups = groups
    if name not in groups:
        group = app_commands.Group(name=name, description=description, guild_only=guild_only)
        bot.tree.add_command(group)
        groups[name] = group
    return groups[name]


def get_subgroup(bot, parent_name: str, name: str, description: str):
    parent = get_group(bot, parent_name, f"{parent_name} commands")
    key = f"{parent_name}.{name}"
    groups = bot._tagged_command_groups
    if key not in groups:
        subgroup = app_commands.Group(name=name, description=description)
        parent.add_command(subgroup)
        groups[key] = subgroup
    return groups[key]
