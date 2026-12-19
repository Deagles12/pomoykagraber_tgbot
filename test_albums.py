import json
import asyncio
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import bot


class MediaDiscovery(unittest.TestCase):
    def test_x_public_post_photo_is_native_attachment(self):
        payload={'body':'Actual caption','author':'Binkg','media':[
            {'type':'photo','media_url_https':'https://pbs.twimg.com/media/example.jpg'},
            {'type':'photo','media_url_https':'https://example.org/track.jpg'}]}
        with patch('bot.run',return_value=json.dumps(payload)) as run:
            post=bot.fetch_public_x_post('https://x.com/dee/status/12/')
        self.assertIn('--public-post-json',run.call_args.args[0])
        self.assertTrue(post.structured)
        self.assertEqual(post.body,'Actual caption')
        self.assertEqual(post.media,(bot.Attachment('photo','https://pbs.twimg.com/media/example.jpg'),))

    def test_x_public_fields_reject_unmatched_result(self):
        from x_post_ytdlp import public_post_fields
        self.assertEqual(public_post_fields({'id_str':'other','full_text':'Not the post'},'','12'),{})
        self.assertEqual(public_post_fields({'id_str':'12','full_text':'Original'},'','12')['body'],'Original')

    def fetch(self, url, html):
        def handler(req):
            if req.url.host == 'publish.twitter.com':
                return httpx.Response(200, json={'author_name':'Dee','html':'<blockquote><p>Post text</p></blockquote>'})
            return httpx.Response(200, text=html, headers={'content-type':'text/html'})
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            return bot.fetch_preview(url, client)

    def test_ig_ordered_mixed_carousel_not_cover_images(self):
        m={'shortcode':'ABC','edge_media_to_caption':{'edges':[{'node':{'text':'Caption\n\nLine 2'}}]},
           'edge_sidecar_to_children':{'edges':[{'node':{'display_url':'https://s1.cdninstagram.com/one.jpg'}},
                {'node':{'is_video':True,'display_url':'https://s1.cdninstagram.com/c.jpg',
                         'video_url':'https://s1.cdninstagram.com/two.mp4'}},
                {'node':{'display_url':'https://s1.cdninstagram.com/three.jpg'}}]}}
        other=dict(m,shortcode='XYZ')
        html='<script type="application/json">'+json.dumps({'related':other, 'post':m})+'</script>'
        p=self.fetch('https://www.instagram.com/p/ABC/', html)
        self.assertEqual(p.body, 'Caption\n\nLine 2')
        self.assertEqual([(r.kind,r.url.rsplit('/',1)[1]) for r in p.media],
                         [('photo','one.jpg'),('video','two.mp4'),('photo','three.jpg')])
        self.assertTrue(p.structured)

    def test_tiktok_native_photo_gallery(self):
        data={'__DEFAULT_SCOPE__':{'webapp.video-detail':{'itemInfo':{'itemStruct':{
            'id':'123','desc':'Gallery','author':{'uniqueId':'dee'},
            'imagePost':{'images':[{'imageURL':{'urlList':['https://p1.tiktokcdn.com/one.webp']}},
                                   {'imageURL':{'urlList':['https://p1.tiktokcdn.com/two.webp']}}]}}}}}}
        p=self.fetch('https://www.tiktok.com/@dee/photo/123/', '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">'+json.dumps(data)+'</script>')
        self.assertEqual(len(p.media), 2)
        self.assertEqual(p.author, 'dee')

    def test_x_embed_text_and_page_photo(self):
        self.assertEqual(bot.normalize_url('https://x.com/dee/status/12/photo/3'), 'https://x.com/dee/status/12/')
        p=self.fetch('https://x.com/dee/status/12/', '<meta property="og:image" content="https://pbs.twimg.com/media/test.jpg">')
        self.assertEqual(p.body, 'Post text')
        self.assertEqual(p.media[0].kind, 'photo')

    def test_media_redirect_cannot_leave_source_cdn(self):
        targets=[]
        def handler(r):
            targets.append(r.url.host)
            return httpx.Response(302,headers={'location':'https://127.0.0.1/secret'})
        with tempfile.TemporaryDirectory() as tmp, httpx.Client(transport=httpx.MockTransport(handler)) as client:
            f=Path(tmp)/'file'
            with self.assertRaises(bot.RelayError):
                bot.download_attachment(client, 'Instagram', bot.Attachment('photo','https://s.cdninstagram.com/a.jpg'), f)
            self.assertFalse(f.exists())
        self.assertEqual(targets,['s.cdninstagram.com'])

    def test_oversize_media_not_saved(self):
        with tempfile.TemporaryDirectory() as tmp, httpx.Client(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=b'test', headers={'content-type':'image/jpeg','content-length':'20000000'}))) as client:
            f=Path(tmp)/'file'
            with self.assertRaises(bot.RelayError):
                bot.download_attachment(client,'Instagram',bot.Attachment('photo','https://s.cdninstagram.com/a.jpg'),f)
            self.assertFalse(f.exists())

    def test_downloads_and_converts_real_png_to_jpeg(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / 'test.png'
            subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=size=128x96','-frames:v','1',str(src)],check=True)
            buf = src.read_bytes()
            with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(
                    200, headers={'content-type':'image/png'}, content=buf))) as client:
                post = bot.PostPreview('https://www.instagram.com/p/ABC/',
                    media=(bot.Attachment('photo','https://s.cdninstagram.com/a.png'),),structured=True)
                media, missed = bot.prepare_post_media(post,root,client)
            self.assertFalse(missed)
            self.assertEqual(media[0][0],'photo')
            self.assertTrue(media[0][1].read_bytes().startswith(b'\xff\xd8\xff'))
            self.assertFalse((root / 'post-00' / 'source.img').exists())


class AlbumDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_public_x_text_without_video_sends_body_not_link_preview(self):
        api=bot.Telegram('fake',None); api.call=AsyncMock()
        q=asyncio.Queue()
        url='https://x.com/jeremybtc/status/2134186592906739870/'
        preview=bot.PostPreview(url,'Jeremy','It’s official\n\nThe real post.',structured=True)
        await q.put(({'chat':{'id':-1},'message_id':12},url))
        with patch('bot.fetch_preview',return_value=preview), patch('bot.download') as video:
            task=asyncio.create_task(bot.worker(api,q))
            try:
                await asyncio.wait_for(q.join(),timeout=5)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        video.assert_not_called()
        method,data=api.call.await_args.args
        self.assertEqual(method,'sendMessage')
        self.assertIn(preview.body,data['text'])
        self.assertEqual(json.loads(data['link_preview_options']),{'is_disabled':True})

    async def test_full_note_fits_below_the_video(self):
        from x_post_ytdlp import original_note
        text = 'Intro\n\n' + 'a' * 815 + '\n\nLast paragraph.'
        result = {'__typename':'TweetWithVisibilityResults','tweet':{'rest_id':'12',
                  'note_tweet':{'note_tweet_results':{'result':{'text':text}}}}}
        self.assertEqual(original_note(result,'12'),text)
        self.assertEqual(original_note(result,'13'),'')
        self.assertEqual(original_note({'rest_id':'12','note_tweet':'bad'},'12'),'')
        api=bot.Telegram('fake',None); api.call=AsyncMock()
        with tempfile.TemporaryDirectory() as tmp:
            f=Path(tmp)/'a.mp4'; f.write_bytes(b'data')
            await api.post_media({'chat':{'id':-1},'message_id':12},
                                 bot.PostPreview('https://x.com/dee/status/12/','Stefan 3D AI',text),
                                 (('video',f),))
        api.call.assert_awaited_once()
        self.assertTrue(text in api.call.await_args.args[1]['caption'])

    async def test_x_video_uses_downloader_text_when_page_has_none(self):
        api=AsyncMock()
        q=asyncio.Queue()
        url='https://x.com/stefan_3d_ai/status/2132073866931712415/'
        def downloaded(_url, folder):
            (folder / 'source.info.json').write_text(json.dumps({
                'description':'First paragraph.\n\nSecond paragraph <3', 'uploader':'Stefan 3D AI',
                'title':'Short title'}),encoding='utf-8')
            return (folder / 'telegram.mp4',)
        await q.put(({'message_id':91},url))
        with patch('bot.fetch_preview',return_value=bot.PostPreview(url)), patch('bot.download',side_effect=downloaded):
            task=asyncio.create_task(bot.worker(api,q))
            try:
                await asyncio.wait_for(q.join(),timeout=5)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        api.post_media.assert_awaited_once()
        args=api.post_media.await_args.args
        self.assertEqual(args[1].body,'First paragraph.\n\nSecond paragraph <3')
        self.assertEqual(args[1].author,'Stefan 3D AI')
        api.video.assert_not_awaited()

    async def test_single_video_caption_lives_below_media(self):
        api=bot.Telegram('fake',None); api.call=AsyncMock()
        message={'chat':{'id':-1},'message_id':33}
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'a.mp4'; p.write_bytes(b'video')
            await api.post_media(message,bot.PostPreview('https://x.com/dee/status/12/',body='Text'),(('video',p),))
        method,data,files=api.call.call_args.args
        self.assertEqual(method,'sendVideo')
        self.assertEqual(data['show_caption_above_media'],'false')
        self.assertIn('Text',data['caption'])
        self.assertIn('video',files)

    async def test_worker_replies_with_album_without_old_video_download(self):
        api=AsyncMock()
        q=asyncio.Queue()
        url='https://www.instagram.com/p/ABC/'
        post=bot.PostPreview(url, body='Caption', structured=True,
                             media=(bot.Attachment('photo','https://s.cdninstagram.com/a.jpg'),))
        reply={'message_id':91}
        await q.put((reply,url))
        with patch('bot.fetch_preview',return_value=post), patch('bot.download') as old, \
                patch('bot.prepare_post_media',return_value=((('photo',Path('a.jpg')),('video',Path('b.mp4'))),1)):
            task=asyncio.create_task(bot.worker(api,q))
            try:
                await asyncio.wait_for(q.join(),timeout=5)
            finally:
                task.cancel()
                await asyncio.gather(task,return_exceptions=True)
        old.assert_not_called()
        api.post_media.assert_awaited_once_with(reply,post,(('photo',Path('a.jpg')),('video',Path('b.mp4'))),1)
        api.post_preview.assert_not_awaited()

    async def test_album_preserves_order_reply_topic_and_long_text(self):
        calls=[]
        async def handler(req):
            calls.append((req.url.path,await req.aread()))
            return httpx.Response(200,json={'ok':True,'result':{}})
        message={'chat':{'id':-1},'message_id':22,'is_topic_message':True,'message_thread_id':11}
        post=bot.PostPreview('https://x.com/dee/status/12/','Name','🙂'*1200)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with tempfile.TemporaryDirectory() as tmp:
                a,b=Path(tmp)/'a.jpg',Path(tmp)/'b.mp4'
                a.write_bytes(b'photo-data'); b.write_bytes(b'video-data')
                await bot.Telegram('fake',client).post_media(message,post,(('photo',a),('video',b)))
        self.assertTrue(calls[0][0].endswith('/sendMediaGroup'))
        payload=calls[0][1]
        self.assertLess(payload.index(b'"type": "photo"'),payload.index(b'"type": "video"'))
        self.assertIn(b'"message_id": 22',payload)
        self.assertIn(b'name="message_thread_id"\r\n\r\n11',payload)
        self.assertIn(b'photo-data',payload); self.assertIn(b'video-data',payload)
        self.assertTrue(calls[1][0].endswith('/sendMessage'))

    async def test_single_photo_is_uploaded_and_text_embedded(self):
        api=bot.Telegram('fake',None); api.call=AsyncMock()
        message={'chat':{'id':-1},'message_id':22}
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/'a.jpg'; p.write_bytes(b'photo')
            await api.post_media(message,bot.PostPreview('https://www.instagram.com/p/ABC/',body='Text < 2'),(('photo',p),))
        method,data,files=api.call.call_args.args
        self.assertEqual(method,'sendPhoto')
        self.assertIn('Text &lt; 2',data['caption'])
        self.assertIn('photo',files)
