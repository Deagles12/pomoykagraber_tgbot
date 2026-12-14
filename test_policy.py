"""Offline regression checks. No Telegram or social network connection."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

import bot


class Policies(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.msg = {'chat': {'type': 'group', 'id': -4}, 'from': {'id': 2},
                    'message_id': 1, 'text': 'https://x.com/demo/status/8/'}

    def test_authority(self):
        for raw in ['https://@x.com/demo/status/8/', 'https://x.com:/demo/status/8/',
                    'https://x.com/demo/\nstatus/8/', 'https://x.com/demo/status/' + '1'*4096]:
            self.assertIsNone(bot.normalize_url(raw))

    async def test_burst_limit_includes_duplicates(self):
        queue = bot.RelayQueue()
        api = AsyncMock()
        with patch.object(bot, 'monotonic', return_value=100) as now:
            for _ in range(12):
                await bot.dispatch(api, queue, self.msg, {-4}, 'bot')
            self.assertEqual(queue.qsize(), 3)
            self.msg['from']['id'] = 3
            await bot.dispatch(api, queue, self.msg, {-4}, 'bot')
            self.assertEqual(queue.qsize(), 4)
            now.return_value += 30
            await bot.dispatch(api, queue, self.msg, {-4}, 'bot')
            self.assertEqual(queue.qsize(), 5)
            api.reply.assert_not_called()

    async def test_upload_cache_scoped_to_chat(self):
        queue = asyncio.Queue()
        uploads = []
        async def handler(request):
            uploads.append(request.headers['content-type'].startswith('multipart/'))
            if not uploads[-1]:
                self.assertIn(b'video=clip', await request.aread())
            return httpx.Response(200, json={'ok': True, 'result': {'video': {'file_id': 'clip'}}})
        def download(url, folder):
            path = folder / 'test.mp4'
            path.write_bytes(b'test')
            return (path,)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(bot, 'download', download):
                task = asyncio.create_task(bot.worker(bot.Telegram('123:fake', client), queue))
                for chat in (-4, -4, -5):
                    await queue.put(({**self.msg, 'chat': {'id': chat}}, self.msg['text']))
                await asyncio.wait_for(queue.join(), 5)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(uploads, [True, False, True])

    async def test_expired_clip_requires_new_upload(self):
        queue = asyncio.Queue()
        api = AsyncMock()
        api.video.return_value = 'clip'
        with patch.object(bot, 'download', return_value=(Path('sample.mp4'),)) as download:
            with patch.object(bot, 'monotonic', return_value=10) as now:
                task = asyncio.create_task(bot.worker(api, queue))
                for moment in (10, 309, 310):
                    now.return_value = moment
                    await queue.put((self.msg, self.msg['text']))
                    await asyncio.wait_for(queue.join(), 5)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.assertEqual(download.call_count, 2)
                self.assertEqual(api.video.await_count, 3)

    async def test_no_retry_on_ambiguous_delivery(self):
        client = AsyncMock()
        client.post.side_effect = httpx.ReadTimeout('timed out')
        with self.assertRaises(httpx.ReadTimeout):
            await bot.Telegram('123:fake', client).reply(self.msg, 'test')
        client.post.assert_awaited_once()

    def test_downloader_routes_without_network(self):
        for url in ['https://www.instagram.com/reel/demo/', 'https://www.tiktok.com/@demo/video/123/',
                    'https://x.com/demo/status/123/']:
            with tempfile.TemporaryDirectory() as tmp, patch.object(bot, 'run') as run:
                folder = Path(tmp)
                (folder / 'source.mp4').write_bytes(b'fixture')
                with patch.object(bot, 'prepare_video') as prepare:
                    bot.download(url, folder)
                    prepare.assert_called_once_with(folder / 'source.mp4', folder)
                args = run.call_args.args[0]
                self.assertEqual(args[-2:], ['--', url])
                self.assertIn('--ignore-config', args)
                self.assertIn('--no-playlist', args)
                self.assertEqual(args[args.index('--max-filesize')+1], str(bot.MAX_SOURCE_BYTES))

    async def test_rate_limit_retry_rewinds_upload(self):
        calls = []
        async def handler(request):
            calls.append(await request.aread())
            return httpx.Response(429, json={'ok': False, 'error_code': 429,
                                             'parameters': {'retry_after': 2}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch('bot.asyncio.sleep', new_callable=AsyncMock) as sleep, tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'test.mp4'
                path.write_bytes(b'video-bytes')
                with self.assertRaises(bot.RelayError):
                    await bot.Telegram('123:fake', client).video(self.msg, path, self.msg['text'])
                sleep.assert_awaited_once_with(2)
                self.assertEqual(len(calls), 2)
                self.assertTrue(all(b'video-bytes' in body for body in calls))
