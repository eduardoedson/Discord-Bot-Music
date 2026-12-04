# -*- coding: utf-8 -*-
import asyncio
import time
from types import SimpleNamespace
from typing import Optional
import discord
from discord import app_commands
from discord.utils import utcnow
from .config import DATABASE_PATH
from .extractor import extract_track
from .player import MusicPlayer, Track, fmt_duration
from .storage import MusicStorage


def register_commands(bot: discord.Client):
    storage = MusicStorage(DATABASE_PATH)

    def track_from_data(guild, data):
        requester = guild.get_member(int(data["requester_id"])) or SimpleNamespace(
            id=int(data["requester_id"]), display_name=data.get("requester_name", "Desconhecido"),
            mention=f"<@{data['requester_id']}>", display_avatar=SimpleNamespace(url=None))
        return Track(title=data["title"], url=data["webpage_url"], webpage_url=data["webpage_url"],
                     duration=data.get("duration"), requester=requester, requester_name=data.get("requester_name"),
                     uploader=data.get("uploader", "Desconhecido"), thumbnail=data.get("thumbnail", ""),
                     source=data.get("source", "youtube"))

    def get_player(guild):
        if not hasattr(bot, "_players"): setattr(bot, "_players", {})
        players = bot._players
        if guild.id not in players:
            player = MusicPlayer(bot, guild, storage)
            for data in storage.load_queue(guild.id): player.queue.put_nowait(track_from_data(guild, data))
            async def resolver(track): return await extract_track(track.webpage_url, requester=track.requester)
            player.resolve_track = resolver
            players[guild.id] = player
        return players[guild.id]

    def avatar(track): return getattr(getattr(track.requester, "display_avatar", None), "url", None)

    def progress(player):
        track, elapsed = player.current, player.elapsed()
        if not track: return ""
        duration = track.duration or 0
        if duration:
            elapsed = min(elapsed, duration)
            percent = min(100, int(elapsed / duration * 100))
        else: percent = 0
        state = "Pausado" if player.voice_client and player.voice_client.is_paused() else "Reproduzindo"
        return f"**{state}** · `{fmt_duration(elapsed)} / {fmt_duration(track.duration)}` · {percent}%"

    def now_embed(player):
        track = player.current
        queue = player.snapshot_queue()
        paused = bool(player.voice_client and player.voice_client.is_paused())
        channel = getattr(getattr(player.voice_client, "channel", None), "name", None)
        status = "Pausado" if paused else "Tocando agora"

        title = track.title if len(track.title) <= 250 else track.title[:247] + "..."
        emb = discord.Embed(title=title, url=track.webpage_url,
                            description=track.uploader or "Canal desconhecido",
                            color=0x4E5058 if paused else 0x1DB954)
        bot_icon = bot.user.display_avatar.url if bot.user else None
        emb.set_author(name=f"{status} em {channel}" if channel else status, icon_url=bot_icon)

        # Estimated end time, shown as a Discord relative timestamp
        if paused:
            ends = "Em pausa"
        elif track.duration:
            remaining = max(0, track.duration - player.elapsed())
            ends = f"<t:{int(time.time() + remaining)}:R>"
        else:
            ends = "Ao vivo"

        emb.add_field(name="Duração", value=fmt_duration(track.duration), inline=True)
        emb.add_field(name="Termina", value=ends, inline=True)
        emb.add_field(name="Na fila", value=f"{len(queue)} música(s)", inline=True)

        if queue:
            nxt = queue[0]
            nxt_title = nxt.title if len(nxt.title) <= 60 else nxt.title[:57] + "..."
            extra = f" · +{len(queue) - 1} depois" if len(queue) > 1 else ""
            up_next = f"[{nxt_title}]({nxt.webpage_url}) · {fmt_duration(nxt.duration)}{extra}"
        else:
            up_next = "Nada na fila. Use /play para adicionar."
        emb.add_field(name="A seguir", value=up_next, inline=False)

        if track.thumbnail: emb.set_image(url=track.thumbnail)
        loop_labels = {"off": "Loop desligado", "track": "Repetindo a música", "queue": "Repetindo a fila"}
        emb.set_footer(text=f"Pedido por {track.requester_name} · {loop_labels.get(player.loop_mode, 'Loop desligado')}",
                       icon_url=avatar(track))
        return emb

    def queued_embed(track, position, wait):
        starts = f"<t:{int(time.time() + wait)}:R>" if wait is not None else "sem previsão"
        emb = discord.Embed(title="✅ Adicionada à fila", description=f"[**{track.title}**]({track.webpage_url})", color=0x5865F2)
        emb.add_field(name="Posição", value=f"`#{position}`"); emb.add_field(name="Duração", value=f"`{fmt_duration(track.duration)}`")
        emb.add_field(name="Começa", value=starts); emb.set_footer(text=f"Pedido por {track.requester_name}", icon_url=avatar(track))
        if track.thumbnail: emb.set_thumbnail(url=track.thumbnail)
        return emb

    def queue_embed(player, page=0):
        pending, per_page = player.snapshot_queue(), 6
        pages = max(1, (len(pending) + per_page - 1) // per_page); page = max(0, min(page, pages - 1))
        emb = discord.Embed(title="🎶 Fila de reprodução", color=0x5865F2)
        emb.description = (f"**Tocando agora**\n[▶ {player.current.title}]({player.current.webpage_url})\n{progress(player)}"
                           if player.current else "*Nada tocando no momento.*")
        chunk = pending[page * per_page:(page + 1) * per_page]
        if chunk:
            waits, running = [], player.estimated_wait([])
            for queued in pending:
                waits.append(running)
                if running is not None: running = running + queued.duration if queued.duration is not None else None
            rows = []
            for offset, track in enumerate(chunk):
                idx = page * per_page + offset; title = track.title if len(track.title) <= 64 else track.title[:61] + "…"
                eta = f"<t:{int(time.time() + waits[idx])}:R>" if waits[idx] is not None else "sem previsão"
                rows.append(f"`{idx+1:02}` [**{title}**]({track.webpage_url}) · `{fmt_duration(track.duration)}`\n　└ {track.requester.mention} · começa {eta}")
            emb.add_field(name=f"A seguir · {len(pending)} faixa(s)", value="\n".join(rows), inline=False)
        else: emb.add_field(name="A seguir", value="Fila vazia. Use `/play` para adicionar uma música.", inline=False)
        labels = {"off": "desligado", "track": "música", "queue": "fila"}
        emb.set_footer(text=f"Página {page+1}/{pages} • Loop: {labels[player.loop_mode]}")
        return emb

    async def same_voice(interaction, player):
        member = interaction.user
        ok = isinstance(member, discord.Member) and member.voice and player.voice_client and member.voice.channel == player.voice_client.channel
        if not ok: await interaction.response.send_message("⚠️ Entre no mesmo canal de voz para usar os controles.", ephemeral=True)
        return bool(ok)

    class QueueView(discord.ui.View):
        def __init__(self, player, page=0): super().__init__(timeout=180); self.player, self.page = player, page; self.sync()
        def sync(self):
            pages = max(1, (self.player.queue.qsize() + 5) // 6); self.page = max(0, min(self.page, pages - 1))
            self.previous.disabled = self.page == 0; self.next.disabled = self.page >= pages - 1
        @discord.ui.button(label="Anterior", emoji="◀️", style=discord.ButtonStyle.secondary)
        async def previous(self, interaction, button): self.page -= 1; self.sync(); await interaction.response.edit_message(embed=queue_embed(self.player, self.page), view=self)
        @discord.ui.button(label="Próxima", emoji="▶️", style=discord.ButtonStyle.secondary)
        async def next(self, interaction, button): self.page += 1; self.sync(); await interaction.response.edit_message(embed=queue_embed(self.player, self.page), view=self)

    def queue_view(player):
        """Only show pagination controls when there is another page."""
        return QueueView(player) if player.queue.qsize() > 6 else None

    class PlayerControls(discord.ui.View):
        def __init__(self, player): super().__init__(timeout=900); self.player = player; self.sync()
        def sync(self):
            paused = bool(self.player.voice_client and self.player.voice_client.is_paused())
            self.toggle.label = "Continuar" if paused else "Pausar"
            self.toggle.style = discord.ButtonStyle.success if paused else discord.ButtonStyle.secondary
        @discord.ui.button(label="Pausar", style=discord.ButtonStyle.secondary)
        async def toggle(self, interaction, button):
            if not await same_voice(interaction, self.player): return
            self.player.resume() if self.player.voice_client.is_paused() else self.player.pause()
            self.sync()
            await interaction.response.edit_message(embed=now_embed(self.player), view=self)
        @discord.ui.button(label="Pular", style=discord.ButtonStyle.secondary)
        async def skip_button(self, interaction, button):
            if not await same_voice(interaction, self.player): return
            self.player.skip(); await interaction.response.send_message("⏭️ Música pulada.", ephemeral=True)
        @discord.ui.button(label="Parar", style=discord.ButtonStyle.danger)
        async def stop_button(self, interaction, button):
            if not await same_voice(interaction, self.player): return
            count = self.player.clear_queue(); self.player.skip()
            await interaction.response.send_message(f"⏹️ Reprodução parada e {count} faixa(s) removida(s).", ephemeral=True)
        @discord.ui.button(label="Fila", style=discord.ButtonStyle.secondary)
        async def queue_button(self, interaction, button):
            await interaction.response.send_message(embed=queue_embed(self.player), view=queue_view(self.player), ephemeral=True)

    async def play_test_tone(interaction, player):
        if player.voice_client.is_playing() or player.voice_client.is_paused() or player.current:
            return await interaction.response.send_message(
                "Pare a reprodução atual antes de executar o teste.", ephemeral=True)
        source = discord.FFmpegOpusAudio(
            "sine=frequency=440:sample_rate=48000:duration=5",
            bitrate=96, before_options="-f lavfi", options="-vn")
        def finished(error):
            print(f"[AUDIO TEST] finished error={error!r}", flush=True)
        player.voice_client.play(source, after=finished)
        await interaction.response.send_message(
            "Teste iniciado. Você deve ouvir um tom contínuo durante 5 segundos.", ephemeral=True)

    class AudioTestView(discord.ui.View):
        def __init__(self, player): super().__init__(timeout=120); self.player = player
        @discord.ui.button(label="Testar áudio", style=discord.ButtonStyle.primary)
        async def test_button(self, interaction, button):
            if not await same_voice(interaction, self.player): return
            await play_test_tone(interaction, self.player)

    def configure(player, channel):
        async def started(track):
            if channel:
                controls = PlayerControls(player)
                message = await channel.send(embed=now_embed(player), view=controls)

                async def update_progress():
                    while player.current is track:
                        await asyncio.sleep(10)
                        if player.current is not track: break
                        controls.sync()
                        try: await message.edit(embed=now_embed(player), view=controls)
                        except (discord.NotFound, discord.Forbidden): break
                bot.loop.create_task(update_progress())
        async def failed(track, error):
            if channel: await channel.send(f"⚠️ Não consegui reproduzir **{track.title}** e pulei para a próxima.\n`{error[:180]}`")
        player.on_track_start, player.on_track_error = started, failed

    @bot.tree.command(name="join", description="Entrar no seu canal de voz.")
    async def join(interaction):
        member = interaction.user
        if not isinstance(member, discord.Member) or not member.voice: return await interaction.response.send_message("⚠️ Você precisa estar em um canal de voz.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        player = get_player(interaction.guild); configure(player, interaction.channel)
        await player.ensure_connected(member.voice.channel); await player.start()
        await interaction.followup.send(
            f"Entrei em **{member.voice.channel.name}**.",
            view=AudioTestView(player), ephemeral=True)

    @bot.tree.command(name="play", description="Toca uma música do YouTube pelo nome ou URL.")
    @app_commands.describe(query="Nome da música ou URL do YouTube")
    async def play(interaction, query: str):
        await interaction.response.defer(thinking=True); member = interaction.user
        if not isinstance(member, discord.Member) or not member.voice: return await interaction.followup.send("⚠️ Você precisa estar em um canal de voz.", ephemeral=True)
        player = get_player(interaction.guild); configure(player, interaction.channel)
        await player.ensure_connected(member.voice.channel); await player.start()
        try: track = await extract_track(query, requester=member)
        except Exception as e: return await interaction.followup.send(f"❌ Não encontrei essa música: `{str(e)[:180]}`", ephemeral=True)
        await player._cancel_auto_disconnect(); idle = player.current is None and not player.voice_client.is_playing(); wait = player.estimated_wait()
        position = await player.enqueue(track)
        if idle: await interaction.followup.send("🔎 Música encontrada, preparando…", ephemeral=True)
        else: await interaction.followup.send(embed=queued_embed(track, position, wait))

    @bot.tree.command(name="pause", description="Pausar reprodução.")
    async def pause(interaction):
        player = get_player(interaction.guild); await interaction.response.send_message("⏸️ Pausado." if player.pause() else "ℹ️ Nada tocando.", ephemeral=True)
    @bot.tree.command(name="resume", description="Retomar reprodução.")
    async def resume(interaction):
        player = get_player(interaction.guild); await interaction.response.send_message("▶️ Retomado." if player.resume() else "ℹ️ A reprodução não está pausada.", ephemeral=True)
    @bot.tree.command(name="skip", description="Pular a música atual.")
    async def skip(interaction):
        player = get_player(interaction.guild); await interaction.response.send_message("⏭️ Música pulada." if player.skip() else "ℹ️ Nada para pular.", ephemeral=True)
    @bot.tree.command(name="stop", description="Parar e limpar a fila.")
    async def stop_cmd(interaction):
        player = get_player(interaction.guild); count = player.clear_queue(); player.skip()
        await interaction.response.send_message(f"⏹️ Parado. {count} faixa(s) removida(s).")
    @bot.tree.command(name="leave", description="Sair do canal e resetar o player.")
    async def leave(interaction): await get_player(interaction.guild).stop(); await interaction.response.send_message("👋 Saí do canal e resetei o player.")
    @bot.tree.command(name="queue", description="Mostrar a fila paginada.")
    async def show_queue(interaction):
        player = get_player(interaction.guild); await interaction.response.send_message(embed=queue_embed(player), view=queue_view(player))

    @bot.tree.command(name="remove", description="Remover uma música da fila.")
    async def remove(interaction, position: app_commands.Range[int, 1]):
        try: track = get_player(interaction.guild).remove(position); await interaction.response.send_message(f"🗑️ Removida: **{track.title}**")
        except IndexError: await interaction.response.send_message("⚠️ Essa posição não existe na fila.", ephemeral=True)
    @bot.tree.command(name="move", description="Mover uma música para outra posição.")
    async def move(interaction, origem: app_commands.Range[int, 1], destino: app_commands.Range[int, 1]):
        try: track = get_player(interaction.guild).move(origem, destino); await interaction.response.send_message(f"↕️ **{track.title}** movida para a posição `{destino}`.")
        except IndexError: await interaction.response.send_message("⚠️ Uma das posições não existe.", ephemeral=True)
    @bot.tree.command(name="shuffle", description="Embaralhar a fila.")
    async def shuffle(interaction):
        count = get_player(interaction.guild).shuffle(); await interaction.response.send_message(f"🔀 {count} faixa(s) embaralhada(s).")
    @bot.tree.command(name="clear", description="Limpar as próximas músicas sem parar a atual.")
    async def clear(interaction):
        count = get_player(interaction.guild).clear_queue(); await interaction.response.send_message(f"🧹 {count} faixa(s) removida(s) da fila.")
    @bot.tree.command(name="loop", description="Repetir a música atual ou toda a fila.")
    @app_commands.choices(modo=[app_commands.Choice(name="Desligado", value="off"), app_commands.Choice(name="Música atual", value="track"), app_commands.Choice(name="Fila inteira", value="queue")])
    async def loop(interaction, modo: app_commands.Choice[str]):
        get_player(interaction.guild).set_loop_mode(modo.value); await interaction.response.send_message(f"🔁 Loop definido como **{modo.name.lower()}**.")
    @bot.tree.command(name="history", description="Mostrar as últimas músicas reproduzidas.")
    async def history(interaction):
        rows = storage.history(interaction.guild.id, 15)
        if not rows: return await interaction.response.send_message("📭 O histórico ainda está vazio.", ephemeral=True)
        lines = [f"`{i:02}` [**{row['title'][:70]}**]({row['webpage_url']}) · <@{row['requester_id']}>" for i, row in enumerate(rows, 1)]
        emb = discord.Embed(title="🕘 Histórico de reprodução", description="\n".join(lines), color=0x5865F2); emb.set_footer(text="Últimas 15 músicas • o histórico mantém até 100")
        await interaction.response.send_message(embed=emb)
    @bot.tree.command(name="nowplaying", description="Mostrar a música atual e os controles.")
    async def now_playing(interaction):
        player = get_player(interaction.guild)
        if not player.current: return await interaction.response.send_message("ℹ️ Nada tocando no momento.", ephemeral=True)
        await interaction.response.send_message(embed=now_embed(player), view=PlayerControls(player))

    @bot.tree.command(name="testaudio", description="Testar a saída de áudio do bot por 5 segundos.")
    async def test_audio(interaction):
        member = interaction.user
        if not isinstance(member, discord.Member) or not member.voice:
            return await interaction.response.send_message("Entre em um canal de voz primeiro.", ephemeral=True)
        player = get_player(interaction.guild)
        await player.ensure_connected(member.voice.channel)
        if player.voice_client.is_playing() or player.voice_client.is_paused() or player.current:
            return await interaction.response.send_message(
                "Pare a reprodução atual antes de executar o teste.", ephemeral=True)
        await play_test_tone(interaction, player)
