# -*- coding: utf-8 -*-

import sys
import discord
from discord.ext import commands
from .config import DISCORD_TOKEN, SYNC_GUILD_ID
from .commands import register_commands


class MusicBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.voice_states = True
        super().__init__(command_prefix="!", intents=intents)
        # Do NOT create another CommandTree; self.tree already exists.

    async def setup_hook(self):
        """
        Register and update slash commands without deleting them first.

        Clearing remote commands before every startup invalidates commands that
        are already visible in Discord and makes them appear as
        "Unknown integration" until the second sync finishes.
        """
        register_commands(self)

        if SYNC_GUILD_ID:
            guild = discord.Object(id=int(SYNC_GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            updated = await self.tree.sync(guild=guild)
            print(f"[SYNC] Updated {len(updated)} command(s) in guild {SYNC_GUILD_ID}.")
        else:
            updated = await self.tree.sync(guild=None)
            print(f"[SYNC] Updated {len(updated)} global command(s).")

    async def on_ready(self):
        print(f"✅ Logged in as {self.user} (ID: {self.user.id})")
        activity = discord.Activity(type=discord.ActivityType.listening, name="/play")
        await self.change_presence(activity=activity)


def run():
    if not DISCORD_TOKEN:
        sys.exit("ERROR: Set DISCORD_TOKEN in your .env file.")
    bot = MusicBot()
    bot.run(DISCORD_TOKEN)
