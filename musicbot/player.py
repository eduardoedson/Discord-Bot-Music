# -*- coding: utf-8 -*-

import re
import asyncio
import time
import random
from typing import Awaitable, Callable, Optional, List
import discord
from .config import FFMPEG_BEFORE_OPTS, FFMPEG_OPTS, AUTO_DISCONNECT_SECONDS
from .storage import MusicStorage


def fmt_duration(seconds: Optional[int]) -> str:
    try:
        if seconds is None:
            return "??:??"
        m, s = divmod(int(seconds), 60)
        h, m = divmod(m, 60)
        return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
    except Exception:
        return "??:??"


def is_url(s: str) -> bool:
    return bool(re.match(r"^https?://", s.strip(), re.IGNORECASE))


class Track:
    def __init__(
        self,
        *,
        title: str,
        url: str,
        webpage_url: str,
        duration: Optional[int],
        requester: discord.User,
        uploader: str = "Desconhecido",
        thumbnail: str = "",
        source: str = "youtube",
        requester_name: Optional[str] = None,
    ):
        self.title = title
        self.url = url                  # direct audio stream URL
        self.webpage_url = webpage_url  # YouTube watch page
        self.duration = duration
        self.requester = requester
        self.uploader = uploader
        self.thumbnail = thumbnail
        self.source = source
        self.requester_name = requester_name or getattr(requester, "display_name", "Desconhecido")
        self.playback_retries = 0

    def display_title(self) -> str:
        return f"{self.title} [{fmt_duration(self.duration)}]"

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "webpage_url": self.webpage_url,
            "duration": self.duration,
            "requester_id": self.requester.id,
            "requester_name": self.requester_name,
            "uploader": self.uploader,
            "thumbnail": self.thumbnail,
            "source": self.source,
        }


class MusicPlayer:
    """Per-guild music player with auto-disconnect after queue ends."""
    def __init__(self, bot: discord.Client, guild: discord.Guild, storage: MusicStorage):
        self.bot = bot
        self.guild = guild
        self.queue: asyncio.Queue[Track] = asyncio.Queue()
        self.current: Optional[Track] = None
        self.next_track_event = asyncio.Event()
        self.player_task: Optional[asyncio.Task] = None
        self.voice_client: Optional[discord.VoiceClient] = None
        self.lock = asyncio.Lock()
        self.started_at: Optional[float] = None
        self.on_track_start: Optional[Callable[[Track], Awaitable[None]]] = None
        self.on_track_error: Optional[Callable[[Track, str], Awaitable[None]]] = None
        self.resolve_track: Optional[Callable[[Track], Awaitable[Track]]] = None
        self.storage = storage
        self.loop_mode = storage.get_loop_mode(guild.id)
        self.pause_started_at: Optional[float] = None
        self._playback_error: Optional[Exception] = None
        self._skip_requested = False

        # Auto-disconnect state
        self._auto_disconnect_task: Optional[asyncio.Task] = None
        self._auto_disconnect_seconds = max(0, int(AUTO_DISCONNECT_SECONDS))

    async def ensure_connected(self, channel: discord.VoiceChannel):
        async with self.lock:
            if self.voice_client and self.voice_client.is_connected():
                if self.voice_client.channel != channel:
                    await self.voice_client.move_to(channel)
                return
            self.voice_client = await channel.connect(self_deaf=False)
            # Voice connect can finish before Discord's DAVE encryption
            # transition is ready. Packets sent in that window are silently
            # discarded by the voice server.
            await asyncio.sleep(2)
            connection = self.voice_client._connection
            if connection.dave_protocol_version:
                for _ in range(80):
                    if connection.can_encrypt:
                        break
                    await asyncio.sleep(0.1)
            state = getattr(self.guild.me, "voice", None)
            if state:
                print(
                    f"[VOICE] mute={state.mute} deaf={state.deaf} "
                    f"self_mute={state.self_mute} self_deaf={state.self_deaf}",
                    flush=True,
                )
            print(
                f"[VOICE] mode={self.voice_client.mode} "
                f"dave_version={connection.dave_protocol_version} "
                f"dave_ready={connection.can_encrypt} latency={self.voice_client.latency}",
                flush=True,
            )

    def _after_playback(self, error: Optional[Exception]):
        if error:
            print(f"[AUDIO ERROR] {error}")
            self._playback_error = error
        # signal the player loop to continue
        self.bot.loop.call_soon_threadsafe(self.next_track_event.set)

    async def start(self):
        if self.player_task is None or self.player_task.done():
            self.player_task = self.bot.loop.create_task(self.player_loop())

    async def stop(self):
        # cancel any pending auto-leave first
        await self._cancel_auto_disconnect()

        async with self.lock:
            if self.voice_client and self.voice_client.is_connected():
                try:
                    await self.voice_client.disconnect(force=True)
                except Exception:
                    pass
            self.voice_client = None

        while not self.queue.empty():
            try:
                self.queue.get_nowait()
                self.queue.task_done()
            except asyncio.QueueEmpty:
                break

        self.current = None
        self.started_at = None
        self._persist()
        if self.player_task and not self.player_task.done():
            self.player_task.cancel()
            self.player_task = None

    async def player_loop(self):
        """
        Plays queued tracks sequentially.
        - Cancels any pending auto-disconnect when a new track starts.
        - Schedules an auto-disconnect when the queue becomes empty.
        - Emits helpful logs for start/finish and FFmpeg errors.
        """
        try:
            while True:
                # Wait for next track from the queue
                self.next_track_event.clear()
                self.current = await self.queue.get()

                # Any activity cancels idle auto-disconnect
                await self._cancel_auto_disconnect()

                # If voice connection dropped, consume item and exit loop
                if not self.voice_client or not self.voice_client.is_connected():
                    print("[PLAYER] Voice client not connected. Exiting loop.")
                    self.queue.task_done()
                    self.current = None
                    return

                # Start playback, refreshing an expired stream once if needed.
                played = False
                for attempt in range(2):
                    try:
                        if self.resolve_track and (attempt or self.current.url == self.current.webpage_url):
                            refreshed = await self.resolve_track(self.current)
                            self.current.url = refreshed.url
                        self._playback_error = None
                        self._skip_requested = False
                        print(f"[PLAYER] Starting: {self.current.title} ({self.current.webpage_url})", flush=True)
                        # Send Opus directly to Discord. This avoids depending on
                        # a system libopus encoder for raw PCM frames.
                        source = discord.FFmpegOpusAudio(
                            self.current.url,
                            bitrate=128,
                            before_options=FFMPEG_BEFORE_OPTS,
                            options=FFMPEG_OPTS
                        )
                        self.voice_client.play(source, after=self._after_playback)
                        self.started_at = time.monotonic()
                        self.pause_started_at = None
                        played = True
                        break
                    except Exception as e:
                        self._playback_error = e

                if not played:
                    error_text = str(self._playback_error or "erro desconhecido")
                    print(f"[PLAYER] Skipping unavailable track: {error_text}")
                    if self.on_track_error:
                        await self.on_track_error(self.current, error_text)
                    self.queue.task_done()
                    self.current = None
                    self._persist()
                    continue

                try:
                    if self.on_track_start:
                        await self.on_track_start(self.current)
                    self.storage.add_history(self.guild.id, self.current.to_dict())
                    self._persist()
                except Exception as e:
                    print(f"[PLAYER] Track callback error: {e}")

                # Wait until playback finishes (_after_playback sets the event)
                await self.next_track_event.wait()

                # Retry once when FFmpeg reports an actual playback failure.
                if (self._playback_error and not self._skip_requested and self.resolve_track
                        and self.current.playback_retries < 1):
                    failed = self.current
                    try:
                        refreshed = await self.resolve_track(failed)
                        failed.url = refreshed.url
                        failed.playback_retries += 1
                        self.queue.task_done()
                        self.current = None
                        self.queue._queue.appendleft(failed)  # type: ignore[attr-defined]
                        self._persist()
                        continue
                    except Exception as e:
                        if self.on_track_error:
                            await self.on_track_error(failed, str(e))

                if self._playback_error and not self._skip_requested and self.current.playback_retries >= 1:
                    if self.on_track_error:
                        await self.on_track_error(self.current, str(self._playback_error))

                # Mark the queue item as processed
                self.queue.task_done()

                # Log finish and clear current
                if self.current:
                    print(f"[PLAYER] Finished: {self.current.title}")
                finished = self.current
                if finished:
                    finished.playback_retries = 0
                self.current = None
                self.started_at = None
                self.pause_started_at = None

                if finished and self.loop_mode == "track" and not self._skip_requested:
                    await self.queue.put(finished)
                elif finished and self.loop_mode == "queue" and not self._skip_requested:
                    await self.queue.put(finished)
                self._persist()

                # If queue is empty, schedule auto-disconnect timer
                if self.queue.empty() and self._auto_disconnect_seconds > 0:
                    await self._schedule_auto_disconnect()

        except asyncio.CancelledError:
            # Normal task cancellation (e.g., when stopping the player)
            print("[PLAYER] Loop cancelled.")
        except Exception as e:
            # Catch-all to keep the task alive on unexpected errors
            print(f"[PLAYER] Unexpected error in player_loop: {e}")

    async def _schedule_auto_disconnect(self):
        """Schedules auto-leave after inactivity."""
        if self._auto_disconnect_task and not self._auto_disconnect_task.done():
            return

        async def _auto_leave():
            try:
                await asyncio.sleep(self._auto_disconnect_seconds)
                if (
                    self.voice_client
                    and self.voice_client.is_connected()
                    and not self.voice_client.is_playing()
                    and self.queue.empty()
                    and self.current is None
                ):
                    print(f"[AUTO-LEAVE] Idle for {self._auto_disconnect_seconds}s in guild {self.guild.id}. Leaving.")
                    await self.stop()
            except asyncio.CancelledError:
                pass

        self._auto_disconnect_task = self.bot.loop.create_task(_auto_leave())

    async def _cancel_auto_disconnect(self):
        """Cancels the auto-leave timer."""
        if self._auto_disconnect_task and not self._auto_disconnect_task.done():
            self._auto_disconnect_task.cancel()
            try:
                await self._auto_disconnect_task
            except asyncio.CancelledError:
                pass
        self._auto_disconnect_task = None

    def snapshot_queue(self) -> List[Track]:
        # non-destructive read (does not consume queue)
        return list(self.queue._queue)  # type: ignore[attr-defined]

    async def enqueue(self, track: Track) -> int:
        await self.queue.put(track)
        self._persist()
        return self.queue.qsize()

    def remove(self, position: int) -> Track:
        tracks = self.snapshot_queue()
        if position < 1 or position > len(tracks):
            raise IndexError("posição inválida")
        removed = tracks.pop(position - 1)
        self.queue._queue.clear()  # type: ignore[attr-defined]
        self.queue._queue.extend(tracks)  # type: ignore[attr-defined]
        self._persist()
        return removed

    def move(self, origin: int, destination: int) -> Track:
        tracks = self.snapshot_queue()
        if min(origin, destination) < 1 or max(origin, destination) > len(tracks):
            raise IndexError("posição inválida")
        track = tracks.pop(origin - 1)
        tracks.insert(destination - 1, track)
        self.queue._queue.clear()  # type: ignore[attr-defined]
        self.queue._queue.extend(tracks)  # type: ignore[attr-defined]
        self._persist()
        return track

    def shuffle(self) -> int:
        tracks = self.snapshot_queue()
        random.shuffle(tracks)
        self.queue._queue.clear()  # type: ignore[attr-defined]
        self.queue._queue.extend(tracks)  # type: ignore[attr-defined]
        self._persist()
        return len(tracks)

    def clear_queue(self) -> int:
        count = self.queue.qsize()
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()
        self._persist()
        return count

    def set_loop_mode(self, mode: str) -> None:
        self.loop_mode = mode
        self.storage.set_loop_mode(self.guild.id, mode)

    def skip(self) -> bool:
        if not self.voice_client or not (self.voice_client.is_playing() or self.voice_client.is_paused()):
            return False
        self._skip_requested = True
        self.voice_client.stop()
        return True

    def pause(self) -> bool:
        if not self.voice_client or not self.voice_client.is_playing():
            return False
        self.voice_client.pause()
        self.pause_started_at = time.monotonic()
        return True

    def resume(self) -> bool:
        if not self.voice_client or not self.voice_client.is_paused():
            return False
        if self.pause_started_at and self.started_at:
            self.started_at += time.monotonic() - self.pause_started_at
        self.pause_started_at = None
        self.voice_client.resume()
        return True

    def elapsed(self) -> int:
        if not self.started_at:
            return 0
        end = self.pause_started_at or time.monotonic()
        return max(0, int(end - self.started_at))

    def _persist(self) -> None:
        tracks = ([self.current] if self.current else []) + self.snapshot_queue()
        self.storage.save_queue(self.guild.id, [track.to_dict() for track in tracks])

    def estimated_wait(self, tracks: Optional[List[Track]] = None) -> Optional[int]:
        """Return the estimated seconds until a newly queued track starts."""
        total = 0
        if self.current:
            if self.current.duration is None:
                return None
            elapsed = time.monotonic() - self.started_at if self.started_at else 0
            total += max(0, int(self.current.duration - elapsed))

        for track in tracks if tracks is not None else self.snapshot_queue():
            if track.duration is None:
                return None
            total += track.duration
        return total
