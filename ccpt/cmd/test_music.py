import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from ccpt.cmd import music


class MusicDurationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.player = music.GuildMusicPlayer(None)

    def fake_ytdlp(self, info):
        ydl = MagicMock()
        ydl.__enter__.return_value.extract_info.return_value = info
        module = types.SimpleNamespace(YoutubeDL=MagicMock(return_value=ydl))
        return patch.dict(sys.modules, {"yt_dlp": module})

    async def test_extract_track_allows_exactly_eight_minutes(self):
        with self.fake_ytdlp({"url": "stream", "duration": 480, "title": "ok"}):
            track = await self.player.extract_track("query")
        self.assertEqual(track.duration, 480)

    async def test_extract_track_rejects_long_missing_and_live_duration(self):
        for duration in (481, 480.5, None):
            info = {"url": "stream", "duration": duration}
            with self.subTest(duration=duration), self.fake_ytdlp(info):
                with self.assertRaises(music.TrackDurationError):
                    await self.player.extract_track("query")
        with self.fake_ytdlp({"url": "stream", "duration": 120, "is_live": True}):
            with self.assertRaises(music.TrackDurationError):
                await self.player.extract_track("query")

    async def test_playlist_omits_known_long_and_keeps_unknown_duration(self):
        info = {"title": "list", "entries": [
            {"url": "short", "duration": 480},
            {"url": "long", "duration": 481},
            {"url": "unknown"},
        ]}
        with self.fake_ytdlp(info):
            session = await self.player.extract_playlist("playlist")
        self.assertEqual(set(session.entries), {"short", "unknown"})

    async def test_playlist_all_known_long_fails(self):
        with self.fake_ytdlp({"entries": [{"url": "long", "duration": 481}]}):
            with self.assertRaises(RuntimeError):
                await self.player.extract_playlist("playlist")

    async def test_single_video_playlist_lookup_rejects_long_before_second_lookup(self):
        with self.fake_ytdlp({"url": "stream", "duration": 481}):
            with self.assertRaises(music.TrackDurationError):
                await self.player.extract_playlist("video")

    async def test_search_filter_rejects_before_resolving_stream(self):
        def search(options):
            def extract(query, download):
                self.assertFalse(download)
                options["match_filter"]({"duration": 481}, incomplete=True)
                self.fail("An overlong search result reached stream resolution")

            ydl = MagicMock()
            ydl.__enter__.return_value.extract_info.side_effect = extract
            return ydl

        with patch("yt_dlp.YoutubeDL", side_effect=search):
            with self.assertRaisesRegex(music.TrackDurationError, "8 分鐘"):
                await self.player.extract_track("song")

    async def test_random_resolution_skips_arbitrarily_many_long_tracks(self):
        guild = MagicMock(id=1)
        entries = tuple(f"url{i}" for i in range(13)) + ("short",)
        session = music.RandomPlaylistSession("x", "list", entries, list(reversed(entries)))
        self.player.random_playlists[1] = session

        async def resolve(url):
            if url != "short":
                raise music.TrackDurationError("超過 8 分鐘")
            return music.Track("short", url, "stream", 480)

        self.player.extract_track = AsyncMock(side_effect=resolve)
        track = await self.player._resolve_random_track(guild, session)
        self.assertEqual(track.title, "short")
        self.assertEqual(session.entries, ("short",))
        self.assertEqual(self.player.extract_track.await_count, len(entries))
        self.assertEqual(session.take_random_url(), "short")

    async def test_random_resolution_stops_when_all_entries_are_long(self):
        guild = MagicMock(id=2)
        session = music.RandomPlaylistSession("x", "list", ("a", "b"), ["a", "b"])
        self.player.random_playlists[2] = session
        self.player.extract_track = AsyncMock(side_effect=music.TrackDurationError("超過 8 分鐘"))
        result = await self.player._resolve_random_track(guild, session)
        self.assertIsNone(result)
        self.assertNotIn(2, self.player.random_playlists)

    async def test_play_rejects_long_single_track_without_enqueue_or_play(self):
        cog = music.Music(MagicMock())
        cog.player.extract_track = AsyncMock(side_effect=music.TrackDurationError("超過 8 分鐘"))
        guild = MagicMock(id=3)
        ctx = MagicMock(guild=guild, channel=MagicMock())
        ctx.send = AsyncMock()
        voice = MagicMock()
        guild.voice_client = voice
        cog.get_voice = AsyncMock(return_value=voice)
        cog.player.play_next = AsyncMock()
        await cog.play.callback(cog, ctx, query="song")
        self.assertFalse(cog.player.queue_for(3))
        cog.player.play_next.assert_not_awaited()
        self.assertTrue(any("8 分鐘" in str(call) for call in ctx.send.await_args_list))

    async def test_no_audio_started_when_last_unknown_track_is_too_long(self):
        cog = music.Music(None)
        guild = types.SimpleNamespace(id=4, voice_client=None)
        voice = MagicMock()
        voice.is_playing.return_value = voice.is_paused.return_value = False
        voice.disconnect = AsyncMock()
        channel = types.SimpleNamespace(send=AsyncMock())
        ctx = types.SimpleNamespace(guild=guild, channel=channel, send=channel.send)

        async def connect(ctx):
            ctx.guild.voice_client = voice
            return voice

        cog.get_voice = connect
        cog.player.extract_playlist = AsyncMock(
            return_value=music.RandomPlaylistSession("list", "url", ("unknown",))
        )
        with self.fake_ytdlp({"url": "stream", "duration": 600}), \
                patch.object(music.discord, "FFmpegPCMAudio") as audio:
            await cog.play.callback(cog, ctx, query="https://example.invalid/list")
        audio.assert_not_called()
        voice.play.assert_not_called()
        voice.disconnect.assert_awaited_once_with(force=True)
        self.assertNotIn(guild.id, cog.player.random_playlists)


if __name__ == "__main__":
    unittest.main()
