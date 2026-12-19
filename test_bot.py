import asyncio
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import bot


class Links(unittest.TestCase):
    def test_instagram(self):
        self.assertEqual(bot.extract_links({'text': 'мем https://www.instagram.com/reel/Ab_c-12/?igsh=123.'}), ['https://www.instagram.com/reel/Ab_c-12/'])

    def test_tiktok(self):
        self.assertEqual(bot.extract_links({'text': 'https://vm.tiktok.com/Z123/ https://www.tiktok.com/@abc/video/123?x=1'}), ['https://vm.tiktok.com/Z123/', 'https://www.tiktok.com/@abc/video/123/'])

    def test_instagram_share_link(self):
        url = 'https://www.instagram.com/share/BAbPvxzcrB'
        self.assertEqual(bot.extract_links({'text': url + '?igsh=tracking'}), [url + '/'])
        self.assertIsNone(bot.normalize_url('https://instagram.com.example/share/BAbPvxzcrB'))

    def test_instagram_share_redirect(self):
        url = 'https://www.instagram.com/share/BAbPvxzcrB/'
        requested = []

        def redirect(request):
            requested.append(str(request.url))
            return httpx.Response(302, headers={'Location': '/reel/Dgd6RaBRCJh/?igsh=tracking'})

        with httpx.Client(transport=httpx.MockTransport(redirect)) as client:
            self.assertEqual(bot.resolve_instagram_share(url, client), 'https://www.instagram.com/reel/Dgd6RaBRCJh/')
        self.assertEqual(requested, [url])

    def test_instagram_share_cannot_redirect_to_other_hosts(self):
        requested = []

        def redirect(request):
            requested.append(request.url.host)
            return httpx.Response(302, headers={'Location': 'https://example.com/reel/123/'})

        with httpx.Client(transport=httpx.MockTransport(redirect)) as client:
            with self.assertRaises(bot.RelayError):
                bot.resolve_instagram_share('https://www.instagram.com/share/BAbPvxzcrB/', client)
        self.assertEqual(requested, ['www.instagram.com'])

    def test_x_status_and_twitter_alias(self):
        expected = 'https://x.com/stankuslee/status/2128644114338226415/'
        self.assertEqual(bot.extract_links({'text': (
            'https://x.com/Stankuslee/status/2128644114338226415?s=20 '
            'https://mobile.twitter.com/stankuslee/status/2128644114338226415'
        )}), [expected])
        self.assertEqual(bot.normalize_url('https://x.com/i/web/status/123'), 'https://x.com/i/web/status/123/')
        self.assertEqual(bot.normalize_url('https://x.com/example/status/123/video/2'), 'https://x.com/example/status/123/video/2/')
        self.assertIsNone(bot.normalize_url('https://x.com/stankuslee'))
        self.assertIsNone(bot.normalize_url('https://x.com.example/stankuslee/status/123'))

    def test_reject(self):
        for u in ('https://instagram.com.evil.test/reel/abc', 'https://instagram.com@evil.test/reel/abc', 'http://127.0.0.1/video', 'https://instagram.com:8080/reel/abc', 'https://instagram.com/accounts/login/', 'https://www.tiktok.com/redirect?url=bad'):
            self.assertIsNone(bot.normalize_url(u))

    def test_hidden_and_caption(self):
        self.assertEqual(bot.extract_links({'caption': 'мем', 'caption_entities': [{'type': 'text_link', 'url': 'https://vt.tiktok.com/XyZ/'}]}), ['https://vt.tiktok.com/XyZ/'])

    def test_utf16_entity(self):
        u = 'https://instagram.com/p/ABC/'
        self.assertEqual(bot.extract_links({'text': '😀 '+u, 'entities': [{'type':'url','offset':3,'length':len(u)}]}), ['https://www.instagram.com/p/ABC/'])

    def test_duplicates(self):
        self.assertEqual(len(bot.extract_links({'text': 'https://instagram.com/p/ABC/ https://www.instagram.com/p/ABC/?igsh=1'})), 1)


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    def message(self, chat=-123, **kw):
        return {'chat': {'id':chat,'type':'supergroup'}, 'message_id': 77, 'text': 'https://vm.tiktok.com/Abc/', 'from': {'is_bot':False}, **kw}

    async def test_dispatch_allowed(self):
        q = asyncio.Queue()
        await bot.dispatch(AsyncMock(), q, self.message(), {-123}, 'relay')
        self.assertEqual(q.qsize(), 1)

    async def test_allowed_user_can_submit_links_in_private(self):
        q = asyncio.Queue()
        message = self.message(chat=123)
        message['chat']['type'] = 'private'
        message['from']['id'] = 123
        await bot.dispatch(AsyncMock(), q, message, {-456, 123}, 'relay')
        self.assertEqual(q.qsize(), 1)
        self.assertEqual(q.get_nowait(), (message, 'https://vm.tiktok.com/Abc/'))

    async def test_other_private_senders_are_ignored(self):
        q = asyncio.Queue()
        api = AsyncMock()
        for sender, is_bot, allowed in ((123, False, {-456}), (456, False, {123}), (123, True, {123})):
            with self.subTest(sender=sender, is_bot=is_bot, allowed=allowed):
                message = self.message(chat=123)
                message['chat']['type'] = 'private'
                message['from'] = {'id': sender, 'is_bot': is_bot}
                await bot.dispatch(api, q, message, allowed, 'relay')
                self.assertTrue(q.empty())
        api.reply.assert_not_awaited()

    async def test_denied_and_bots(self):
        q = asyncio.Queue()
        api = AsyncMock()
        await bot.dispatch(api, q, self.message(), {-456}, 'relay')
        m = self.message(); m['from']['is_bot'] = True
        await bot.dispatch(api, q, m, {-123}, 'relay')
        self.assertTrue(q.empty())

    async def test_chatid(self):
        q = asyncio.Queue()
        api = AsyncMock()
        m = self.message(); m['text'] = '/chatid@relay'
        await bot.dispatch(api, q, m, set(), 'relay')
        api.reply.assert_awaited_once_with(m, 'ID групи: -123')

    async def test_worker(self):
        q = asyncio.Queue(); api = AsyncMock(); m = self.message()
        seen = []
        def fake_download(url, folder):
            for number in (1, 2):
                path = folder / f'part-{number}.mp4'
                path.write_bytes(b'video')
                seen.append(path)
            return tuple(seen)
        with patch.object(bot, 'download', fake_download), patch.object(bot, 'fetch_preview', side_effect=bot.PostPreview):
            task = asyncio.create_task(bot.worker(api, q))
            await q.put((m, 'https://vm.tiktok.com/Abc/'))
            await asyncio.wait_for(q.join(), 5)
            task.cancel(); await asyncio.gather(task, return_exceptions=True)
        self.assertEqual([call.args[1] for call in api.video.await_args_list], seen)
        self.assertEqual([call.kwargs['part'] for call in api.video.await_args_list], ['1/2', '2/2'])
        self.assertTrue(all(not path.exists() for path in seen))

    async def test_multipart_reply(self):
        async def handler(request):
            self.assertEqual(request.url.path, '/bot123:fake/sendVideo')
            data = await request.aread()
            self.assertIn(b'"message_id": 77', data)
            self.assertIn(b'name="message_thread_id"', data)
            self.assertIn(b'name="video"; filename="video.mp4"', data)
            self.assertIn(b'name="caption"\r\n\r\nX\r\n', data)
            self.assertIn(b'fake-video', data)
            return httpx.Response(200, json={'ok':True,'result':{}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            api = bot.Telegram('123:fake', client)
            with tempfile.TemporaryDirectory() as d:
                p = Path(d)/'test.mp4'; p.write_bytes(b'fake-video')
                await api.video(self.message(is_topic_message=True,message_thread_id=9),p,'https://x.com/example/status/123/')


class Media(unittest.TestCase):
    def test_long_compatible_video_is_split_into_playable_uploads(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / 'source.mp4'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=320x240:rate=15', '-t', '8', '-c:v',
                            'libx264', '-pix_fmt', 'yuv420p', '-g', '15',
                            '-sc_threshold', '0', str(source)], check=True)
            limit = source.stat().st_size // 2
            with patch.object(bot, 'MAX_BYTES', limit), patch.object(bot, 'MAX_TRANSCODE_DURATION', 5, create=True):
                parts = bot.prepare_video(source, folder)
            self.assertIsInstance(parts, tuple)
            self.assertGreater(len(parts), 1)
            duration = 0
            for part in parts:
                self.assertLessEqual(part.stat().st_size, limit)
                video, _, length = bot.probe(part)
                self.assertEqual(video['codec_name'], 'h264')
                duration += length
            self.assertAlmostEqual(duration, 8, delta=0.5)

    def test_convert_with_audio(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d); source = folder/'source.mkv'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=360x640:rate=15','-f','lavfi','-i','sine=frequency=440','-t','1','-c:v','mpeg4','-c:a','pcm_s16le',str(source)],check=True)
            out, = bot.prepare_video(source, folder)
            v,a,duration = bot.probe(out)
            self.assertEqual(v['codec_name'],'h264'); self.assertEqual(a['codec_name'],'aac')
            self.assertLess(out.stat().st_size,bot.MAX_BYTES)
            self.assertEqual((v['width'],v['height']),(360,640))

    def test_remux_no_audio(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d); source = folder/'source.mp4'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=320x240:rate=15','-t','1','-c:v','libx264','-pix_fmt','yuv420p',str(source)],check=True)
            out, = bot.prepare_video(source, folder)
            v,a,_ = bot.probe(out)
            self.assertEqual(v['codec_name'],'h264'); self.assertIsNone(a)

if __name__ == '__main__': unittest.main()
