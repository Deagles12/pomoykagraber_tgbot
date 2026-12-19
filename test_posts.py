import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
import bot


class PostPreview(unittest.TestCase):
    def test_photo_links_and_rejections(self):
        self.assertEqual(bot.normalize_url('https://m.tiktok.com/@name/photo/123?utm=abc'),
                         'https://www.tiktok.com/@name/photo/123/')
        for url in ('https://tiktok.com/@name/photo/abc', 'https://tiktok.com:443/@name/photo/1',
                    'https://www.instagram.com.evil.test/p/123'):
            self.assertIsNone(bot.normalize_url(url))

    def test_instagram_metadata_preserves_paragraphs_and_escapes_html(self):
        url = 'https://www.instagram.com/p/abc/'
        document = '''<head><meta name="author" content="A &amp; B">
        <meta property="og:description" content="Line one &#10;&#10; &lt;hello&gt; &amp; friends">
        <script>IGNORE</script></head>'''
        with httpx.Client(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, text=document, headers={'content-type': 'text/html'}))) as client:
            preview = bot.fetch_preview(url, client)
        text = bot.format_preview(preview)
        self.assertIn('<b>Instagram</b> · A &amp; B', text)
        self.assertIn('Line one\n\n&lt;hello&gt; &amp; friends', text)
        self.assertIn(f'<a href="{url}">Відкрити оригінал</a>', text)
        self.assertNotIn('IGNORE', text)

    def test_short_link_stays_on_original_service(self):
        requests = []
        def handler(req):
            requests.append(str(req.url))
            return httpx.Response(302, headers={'location': 'https://example.net/@x/photo/123/'})
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            preview = bot.fetch_preview('https://vm.tiktok.com/abcd/', client)
        self.assertEqual(requests, ['https://vm.tiktok.com/abcd/'])
        self.assertNotIn('example.net', bot.format_preview(preview))

    def test_tiktok_short_link_redirects_to_photo(self):
        def handler(req):
            if req.url.host == 'vt.tiktok.com':
                return httpx.Response(302, headers={'location': 'https://www.tiktok.com/@name/photo/123?tracking=1'})
            return httpx.Response(200, headers={'content-type':'text/html'},
                                  text='<meta property="og:description" content="A gallery">')
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            preview = bot.fetch_preview('https://vt.tiktok.com/abcd/', client)
        self.assertEqual(preview.url, 'https://www.tiktok.com/@name/photo/123/')
        self.assertEqual(preview.body, 'A gallery')

    def test_x_oembed_uses_quote_not_scripts_or_date(self):
        def handler(req):
            if req.url.host == 'x.com':
                return httpx.Response(403)
            self.assertEqual(req.url.host, 'publish.twitter.com')
            self.assertEqual(req.url.params['omit_script'], 'true')
            return httpx.Response(200, json={'author_name':'Sam', 'html':
                '<blockquote><p>A &amp; B<br>Second line<script>IGNORE</script></p>— Date</blockquote>'})
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            preview = bot.fetch_preview('https://x.com/sam/status/123/', client)
        self.assertEqual(preview.author, 'Sam')
        self.assertEqual(preview.body, 'A & B\nSecond line')

    def test_no_metadata_and_long_emoji(self):
        url = 'https://x.com/sam/status/123/'
        text = bot.format_preview(bot.PostPreview(url, body='🙂' * 4000))
        self.assertLess(len(text.encode('utf-16-le')) // 2, 4096)
        self.assertIn('…', text)
        self.assertIn(url, bot.format_preview(bot.PostPreview(url)))


class PostReply(unittest.IsolatedAsyncioTestCase):
    async def test_topics_original_reply_and_html_format(self):
        api = bot.Telegram('fake', None)
        api.call = AsyncMock()
        message = {'chat':{'id': -99}, 'message_id': 12,
                   'is_topic_message':True, 'message_thread_id': 5}
        url = 'https://www.instagram.com/p/abc/'
        await api.post_preview(message, bot.PostPreview(url, body='One < two'))
        method, data = api.call.call_args.args
        self.assertEqual(method, 'sendMessage')
        self.assertEqual(data['message_thread_id'], '5')
        self.assertEqual(json.loads(data['reply_parameters'])['message_id'], 12)
        self.assertEqual(data['parse_mode'], 'HTML')
        self.assertIn('One &lt; two', data['text'])

    async def test_worker_photo_does_not_try_video_but_x_falls_back(self):
        for url, tries_video in [('https://www.tiktok.com/@name/photo/123/', False),
                                 ('https://x.com/sam/status/123/', True)]:
            api = AsyncMock()
            q = asyncio.Queue()
            await q.put(({}, url))
            with patch('bot.download', side_effect=bot.RelayError('not a video')) as download, \
                    patch('bot.fetch_preview', return_value=bot.PostPreview(url, body='Public post')):
                task = asyncio.create_task(bot.worker(api, q))
                try:
                    await asyncio.wait_for(q.join(), timeout=5)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            self.assertEqual(download.called, tries_video)
            api.post_preview.assert_awaited_once()
            api.video.assert_not_awaited()
