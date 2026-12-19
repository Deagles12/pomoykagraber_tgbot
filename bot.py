"""Private group video relay and public post previews."""
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass, replace
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger('relay')
MAX_BYTES = 49_000_000
MAX_DURATION = 60 * 60
MAX_TRANSCODE_DURATION = 5 * 60
MAX_SOURCE_BYTES = 180_000_000
URL_RE = re.compile(r'https?://[^\s<>"\u200b]+', re.I)
IG = {'instagram.com', 'www.instagram.com', 'm.instagram.com'}
IG_SHARE_PATH = re.compile(r'/share/(?:(?:reel|p)/)?[A-Za-z0-9_-]+/?')
TT = {'tiktok.com', 'www.tiktok.com', 'm.tiktok.com'}
SHORT = {'vm.tiktok.com', 'vt.tiktok.com'}
X_HOSTS = {'x.com', 'www.x.com', 'twitter.com', 'www.twitter.com', 'mobile.twitter.com'}
PHOTO_PATH = re.compile(r'/@[A-Za-z0-9_.-]+/photo/\d+/?')
MAX_PREVIEW_BYTES = 2 * 1024 * 1024
MAX_IMAGE_SOURCE = 14_000_000
MAX_POST_SOURCE = 200_000_000
MAX_POST_ITEMS = 20
MAX_INFO_JSON = 4 * 1024 * 1024
CDN_SUFFIXES = {
    'Instagram': ('cdninstagram.com', 'fbcdn.net'),
    'TikTok': ('tiktokcdn.com', 'tiktokcdn-us.com', 'tiktokv.com', 'tiktokcdn-eu.com',
               'ibytedtos.com', 'byteoversea.com', 'byteoversea.net'),
    'X': ('pbs.twimg.com', 'video.twimg.com'),
}


class RelayError(Exception):
    pass


def normalize_url(raw):
    try:
        raw = raw.rstrip('.,;:!?)]}')
        if '://' not in raw:
            raw = 'https://' + raw
        p = urlsplit(raw)
        host = (p.hostname or '').lower()
        if p.scheme not in ('https', 'http') or p.username or p.password or p.port is not None:
            return None
        path = p.path
        if host in IG and (re.fullmatch(r'/(?:reel|reels|p|tv)/[A-Za-z0-9_-]+/?', path) or IG_SHARE_PATH.fullmatch(path)):
            host = 'www.instagram.com'
        elif host in TT and (re.fullmatch(r'/@[A-Za-z0-9_.-]+/video/\d+/?', path) or PHOTO_PATH.fullmatch(path) or re.fullmatch(r'/t/[A-Za-z0-9_-]+/?', path)):
            host = 'www.tiktok.com'
        elif host in SHORT and re.fullmatch(r'/[A-Za-z0-9_-]+/?', path):
            pass
        elif host in X_HOSTS and re.fullmatch(r'/(?:[A-Za-z0-9_]{1,15}|i/web)/status/[0-9]+(?:/(?:photo|video)/[1-9][0-9]*)?/?', path):
            host = 'x.com'
            path = re.sub(r'/photo/[1-9][0-9]*/?$', '/', path.lower())
        else:
            return None
        return urlunsplit(('https', host, path.rstrip('/') + '/', '', ''))
    except (ValueError, TypeError):
        return None


def extract_links(message):
    urls = []
    for field, entities in [('text', 'entities'), ('caption', 'caption_entities')]:
        content = message.get(field) or ''
        urls.extend(URL_RE.findall(content))
        encoded = content.encode('utf-16-le')
        for e in message.get(entities) or []:
            if e.get('type') == 'text_link':
                urls.append(e.get('url') or '')
            elif e.get('type') == 'url':
                start = e['offset'] * 2
                end = start + e['length'] * 2
                urls.append(encoded[start:end].decode('utf-16-le', errors='ignore'))
    return list(dict.fromkeys(u for raw in urls if (u := normalize_url(raw))))[:3]


def platform(url):
    host = urlsplit(url).hostname
    return 'Instagram' if host in IG else 'X' if host in X_HOSTS else 'TikTok'


def can_preview(url):
    host, path = urlsplit(url).hostname, urlsplit(url).path
    if host in IG:
        return path.startswith('/p/') or bool(IG_SHARE_PATH.fullmatch(path))
    if host in X_HOSTS:
        return '/video/' not in path
    return host in SHORT or path.startswith('/t/') or bool(PHOTO_PATH.fullmatch(path))


@dataclass(frozen=True)
class Attachment:
    kind: str
    url: str


@dataclass(frozen=True)
class PostPreview:
    url: str
    author: str = ''
    body: str = ''
    media: tuple = ()
    structured: bool = False


class PreviewParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.quote = []
        self.in_quote = False
        self.in_para = False
        self.ignored = False
        self.meta_media = []
        self.documents = []
        self.script = None

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.ignored = True
            data = dict(attrs)
            if tag == 'script' and (data.get('type') in ('application/json', 'application/ld+json')
                                    or data.get('id') in ('__UNIVERSAL_DATA_FOR_REHYDRATION__', 'SIGI_STATE')):
                self.script = []
        elif tag == 'meta':
            data = dict(attrs)
            key = data.get('property') or data.get('name')
            value = data.get('content')
            if key and value:
                self.meta.setdefault(key.lower(), value)
                self.meta_media.append((key.lower(), value))
        elif tag == 'blockquote':
            self.in_quote = True
        elif tag == 'p' and self.in_quote:
            self.in_para = True
        elif tag == 'br' and self.in_para:
            self.quote.append('\n')

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.ignored = False
            if tag == 'script' and self.script is not None:
                try:
                    self.documents.append(json.loads(''.join(self.script)))
                except (ValueError, RecursionError):
                    pass
                self.script = None
        elif tag == 'p' and self.in_para:
            self.in_para = False
            self.quote.append('\n\n')
        elif tag == 'blockquote':
            self.in_quote = self.in_para = False

    def handle_data(self, data):
        if self.script is not None:
            self.script.append(data)
        if self.in_para and not self.ignored:
            self.quote.append(data)


def media_url_allowed(site, url):
    try:
        if not isinstance(url, str) or len(url) > 4096:
            return False
        target = urlsplit(url)
        host = target.hostname or ''
        if target.scheme != 'https' or target.username is not None or target.password is not None or target.port is not None:
            return False
        if site == 'X':
            return (host == 'pbs.twimg.com' and target.path.startswith('/media/')) or host == 'video.twimg.com'
        return any(host == suffix or host.endswith('.' + suffix) for suffix in CDN_SUFFIXES.get(site, ()))
    except ValueError:
        return False


def first_url(site, *values):
    nodes = list(reversed(values))
    while nodes:
        value = nodes.pop()
        if media_url_allowed(site, value):
            return value
        if isinstance(value, (list, tuple)):
            nodes.extend(reversed(value))
        if isinstance(value, dict):
            nodes.extend(reversed([value.get(k) for k in ('url', 'urlList', 'UrlList', 'src')]))
    return ''


def dict_nodes(values):
    pending = list(reversed(values))
    for _ in range(50000):
        if not pending:
            return
        node = pending.pop()
        if isinstance(node, dict):
            yield node
            pending.extend(reversed(list(node.values())))
        elif isinstance(node, list):
            pending.extend(reversed(node))


def object_value(obj, *path):
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


def ordered_attachments(entries):
    return tuple(dict.fromkeys(entries))[:MAX_POST_ITEMS]


def ig_item(node):
    video = first_url('Instagram', node.get('video_url'), node.get('video_versions'))
    if video:
        return Attachment('video', video)
    if node.get('is_video') or node.get('media_type') == 2:
        return None
    photo = first_url('Instagram', node.get('display_url'), object_value(node, 'image_versions2', 'candidates'))
    return Attachment('photo', photo) if photo else None


def structured_post(site, url, documents):
    """Only inspect public JSON embedded in the matched post, not related posts."""
    parts = urlsplit(url).path.strip('/').split('/')
    key = parts[1] if site == 'Instagram' and len(parts) >= 2 else (
        parts[parts.index('status') + 1] if site == 'X' and 'status' in parts else parts[-1])
    for node in dict_nodes(documents):
        if site == 'Instagram' and (node.get('shortcode') == key or node.get('code') == key):
            sidecar = object_value(node, 'edge_sidecar_to_children', 'edges')
            children = [object_value(x, 'node') for x in sidecar] if isinstance(sidecar, list) else node.get('carousel_media')
            media = [item for x in (children if isinstance(children, list) else [node])
                     if isinstance(x, dict) and (item := ig_item(x))]
            caps = object_value(node, 'edge_media_to_caption', 'edges')
            text = object_value(caps[0], 'node', 'text') if isinstance(caps, list) and caps else object_value(node, 'caption', 'text')
            author = object_value(node, 'owner', 'username') or object_value(node, 'user', 'username')
        elif site == 'TikTok' and str(node.get('id', '')) == key and ('imagePost' in node or 'video' in node):
            imgs = object_value(node, 'imagePost', 'images')
            if isinstance(imgs, list):
                media = [Attachment('photo', src) for x in imgs if (src := first_url(site, object_value(x, 'imageURL'), object_value(x, 'displayImage')))]
            else:
                src = first_url(site, object_value(node, 'video', 'playAddr'), object_value(node, 'video', 'downloadAddr'))
                media = [Attachment('video', src)] if src else []
            text, author = node.get('desc'), object_value(node, 'author', 'uniqueId')
        elif site == 'X' and str(node.get('rest_id') or node.get('id_str') or '') == key:
            legacy = node.get('legacy') or node
            mx = object_value(legacy, 'extended_entities', 'media') or object_value(legacy, 'entities', 'media')
            media = []
            for x in (mx if isinstance(mx, list) else []):
                if not isinstance(x, dict):
                    continue
                if x.get('type') in ('video', 'animated_gif'):
                    variants = object_value(x, 'video_info', 'variants')
                    mp4s = [v for v in (variants if isinstance(variants, list) else []) if isinstance(v, dict) and v.get('content_type') == 'video/mp4']
                    src = first_url(site, [v.get('url') for v in sorted(mp4s, key=lambda v: v.get('bitrate') if isinstance(v.get('bitrate'), int) else 0, reverse=True)])
                    kind = 'video'
                else:
                    src = first_url(site, x.get('media_url_https'))
                    kind = 'photo'
                if src:
                    media.append(Attachment(kind, src))
            text, author = object_value(legacy, 'full_text'), parts[0] if parts else ''
        else:
            continue
        if media or isinstance(text, str):
            return (ordered_attachments(media), text if isinstance(text, str) else '',
                    author if isinstance(author, str) else '')
    return (), '', ''


def read_preview_body(response):
    # For a streamed response, reject compression instead of decoding an unbounded body.
    if response.headers.get('content-encoding', 'identity').lower() != 'identity':
        return b''
    buf = bytearray()
    for chunk in response.iter_bytes(chunk_size=8192):
        buf.extend(chunk[:MAX_PREVIEW_BYTES - len(buf)])
        if len(buf) >= MAX_PREVIEW_BYTES:
            break
    return bytes(buf)


def fetch_preview(url, client=None):
    """Read public metadata only. Redirects must remain on the submitted platform."""
    if normalize_url(url) != url:
        raise RelayError('Непідтримуване посилання.')
    if client is None:
        if platform(url) == 'X':
            post = fetch_public_x_post(url)
            if post is not None:
                return post
        with httpx.Client(timeout=7, trust_env=False) as session:
            return fetch_preview(url, session)
    source = url
    embed_author = embed_text = ''
    headers = {'Accept-Encoding': 'identity'}
    if platform(url) == 'X':
        try:
            with client.stream('GET', 'https://publish.twitter.com/oembed',
                               params={'url': url, 'omit_script': 'true', 'dnt': 'true'},
                               headers=headers, follow_redirects=False) as resp:
                if resp.status_code == 200:
                    data = json.loads(read_preview_body(resp))
                    if isinstance(data, dict):
                        parser = PreviewParser()
                        parser.feed(data.get('html') if isinstance(data.get('html'), str) else '')
                        author = data.get('author_name')
                        embed_author = author if isinstance(author, str) else ''
                        embed_text = ''.join(parser.quote).strip()
        except (httpx.HTTPError, ValueError):
            pass
    try:
        visited = set()
        for _ in range(4):
            if url in visited:
                break
            visited.add(url)
            with client.stream('GET', url, headers=headers, follow_redirects=False) as resp:
                nxt = resp.next_request
                if nxt:
                    if nxt.url.scheme != 'https':
                        break
                    nxt_url = normalize_url(str(nxt.url))
                    if not nxt_url or platform(nxt_url) != platform(source):
                        break
                    url = nxt_url
                    continue
                if resp.status_code != 200 or 'text/html' not in resp.headers.get('content-type', '').lower():
                    break
                parser = PreviewParser()
                parser.feed(read_preview_body(resp).decode(resp.encoding or 'utf-8', errors='replace'))
                meta = parser.meta
                author = meta.get('author') or meta.get('twitter:creator') or ''
                body = meta.get('og:description') or meta.get('twitter:description') or ''
                title = meta.get('og:title', '')
                if platform(url) == 'Instagram':
                    if not author and title.endswith(' on Instagram'):
                        author = title.removesuffix(' on Instagram')
                    match = re.search(r'likes?,\s*\d[\d,.]* comments?\s*[-–—]\s*(.+?):\s*["“](.*)["”]\s*$', body, re.I | re.S)
                    if match:
                        author = author or match[1]
                        body = match[2]
                if body and re.match(r'(?i)^(log in|sign up|watch the latest|see instagram photos and videos)', body.strip()):
                    body = ''
                site = platform(url)
                media, post_text, post_author = structured_post(site, url, parser.documents)
                if media:
                    return PostPreview(url, post_author or embed_author or author, post_text or embed_text or body, media, True)
                vids = ordered_attachments(Attachment('video', v) for k, v in parser.meta_media
                                           if k in ('og:video', 'og:video:url', 'og:video:secure_url', 'twitter:player:stream')
                                           and media_url_allowed(site, v) and urlsplit(v).path.lower().endswith('.mp4'))
                photos = ordered_attachments(Attachment('photo', v) for k, v in parser.meta_media
                                             if k in ('og:image', 'og:image:secure_url', 'twitter:image')
                                             and media_url_allowed(site, v))
                return PostPreview(url, post_author or embed_author or author, post_text or embed_text or body, vids or photos)
    except (httpx.HTTPError, ValueError, LookupError):
        pass
    return PostPreview(url, embed_author, embed_text)


def fetch_public_x_post(url):
    try:
        raw = run([sys.executable, str(ROOT / 'x_post_ytdlp.py'), '--public-post-json', url], 20)
        data = json.loads(raw)
    except (RelayError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    author = data.get('author')
    body = data.get('body')
    mx = data.get('media')
    media = []
    for item in (mx if isinstance(mx, list) else []):
        if not isinstance(item, dict):
            continue
        if item.get('type') == 'photo':
            src = first_url('X', item.get('media_url_https'))
            if src:
                media.append(Attachment('photo', src))
        elif item.get('type') in ('video', 'animated_gif'):
            variants = object_value(item, 'video_info', 'variants')
            choices = [v for v in (variants if isinstance(variants, list) else [])
                       if isinstance(v, dict) and v.get('content_type') == 'video/mp4']
            choices.sort(key=lambda v: v.get('bitrate') if isinstance(v.get('bitrate'), int) else 0, reverse=True)
            src = first_url('X', [v.get('url') for v in choices])
            if src:
                media.append(Attachment('video', src))
    body = body if isinstance(body, str) else ''
    if not body and not media:
        return None
    # A status with attachments but no direct URLs may still be downloadable via yt-dlp's video path.
    return PostPreview(url, author if isinstance(author, str) else '', body,
                       ordered_attachments(media), bool(media or not mx))


def clip_text(value, limit):
    value = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u202a-\u202e\u2066-\u2069]', '', value)
    value = re.sub(r'\n{3,}', '\n\n', '\n'.join(line.strip() for line in value.splitlines()).strip())
    data = value.encode('utf-16-le', errors='ignore')
    return value if len(data) <= limit * 2 else data[:(limit - 1) * 2].decode('utf-16-le', errors='ignore').rstrip() + '…'


def format_preview(post):
    label = f'<b>{platform(post.url)}</b>'
    author = ' '.join(clip_text(post.author, 110).split())
    if author:
        label += f' · {escape(author)}'
    body = clip_text(post.body, 1700)
    link = f'<a href="{escape(post.url, quote=True)}">Відкрити оригінал</a>'
    return '\n\n'.join(part for part in (label, escape(body, quote=False), link) if part)


def split_text(value, limit):
    data = value.encode('utf-16-le', errors='ignore')
    if len(data) <= 2 * limit:
        return value, ''
    head = data[:2 * limit].decode('utf-16-le', errors='ignore')
    edge = max(head.rfind('\n'), head.rfind(' '))
    if edge >= len(head) * .72:
        head = head[:edge]
    return head.rstrip(), value[len(head):].lstrip()


def post_caption(post, body_limit):
    label = f'<b>{platform(post.url)}</b>'
    author = ' '.join(clip_text(post.author, 110).split())
    if author:
        label += f' · {escape(author)}'
    body, rest = split_text(clip_text(post.body, 20_000), body_limit)
    link = f'<a href="{escape(post.url, quote=True)}">Відкрити оригінал</a>'
    return '\n\n'.join(part for part in (label, escape(body, quote=False), link) if part), rest


def run(args, timeout):
    try:
        return subprocess.run(args, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, check=True).stdout
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError) as exc:
        raise RelayError('Не вдалося обробити відео або перевищено час очікування.') from exc


def probe(path):
    try:
        info = json.loads(run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)], 30))
        v = next(s for s in info['streams'] if s['codec_type'] == 'video' and not s.get('disposition', {}).get('attached_pic'))
        a = next((s for s in info['streams'] if s['codec_type'] == 'audio'), None)
        duration = float(info['format']['duration'])
        if not 0 < duration <= MAX_DURATION:
            raise RelayError('Підтримуються відео тривалістю до 60 хвилин.')
        return v, a, duration
    except (KeyError, ValueError, StopIteration, TypeError) as exc:
        raise RelayError('За посиланням не знайдено придатного відео.') from exc


def split_video(base, source_size, duration, folder):
    target_size = MAX_BYTES * 3 // 4
    seconds = max(1, min(900, int(duration * target_size / source_size)))
    for part_seconds in (seconds, max(1, seconds // 2)):
        run(base + ['-c', 'copy', '-f', 'segment', '-segment_time', str(part_seconds),
                    '-reset_timestamps', '1', '-segment_format_options', 'movflags=+faststart',
                    str(folder / 'telegram-part-%03d.mp4')], 120)
        parts = tuple(sorted(folder.glob('telegram-part-*.mp4')))
        if parts and all(0 < part.stat().st_size <= MAX_BYTES for part in parts):
            return parts
        for part in parts:
            part.unlink()
    raise RelayError('Не вдалося розділити відео на частини, які поміщаються в ліміт Telegram.')


def prepare_video(source, folder):
    v, a, duration = probe(source)
    out = folder / 'telegram.mp4'
    base = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-filter_threads', '1', '-i', str(source), '-map', '0:V:0', '-map', '0:a:0?', '-sn', '-dn', '-map_metadata', '-1']
    tail = ['-movflags', '+faststart', str(out)]
    w, h = int(v['width']), int(v['height'])
    source_size = source.stat().st_size
    compatible = (v.get('codec_name') == 'h264' and v.get('pix_fmt') == 'yuv420p'
                  and (a is None or a.get('codec_name') == 'aac')
                  and min(w, h) <= 720 and max(w, h) <= 1280)
    if compatible and source_size < MAX_BYTES:
        try:
            run(base + ['-c', 'copy'] + tail, 60)
            if 0 < out.stat().st_size <= MAX_BYTES:
                return (out,)
        except RelayError:
            pass
    if duration > MAX_TRANSCODE_DURATION:
        if not compatible:
            raise RelayError('Відео довше 5 хвилин має бути у H.264 з роздільною здатністю до 720p та звуком AAC, якщо він є.')
        return split_video(base, source_size, duration, folder)
    # Keep original aspect ratio, never upscale; H.264/AAC for Telegram clients.
    width, height = (1280, 720) if w >= h else (720, 1280)
    vf = f"scale=w='min(iw,{width})':h='min(ih,{height})':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1"
    for budget in (46_000_000, 32_000_000):
        rate = min(3500, max(160, int(budget * 8 / duration / 1000 - 128)))
        run(base + ['-vf', vf, '-c:v', 'libx264', '-preset', 'ultrafast', '-threads', '2', '-pix_fmt', 'yuv420p', '-b:v', f'{rate}k', '-maxrate', f'{rate}k', '-bufsize', f'{rate*2}k', '-c:a', 'aac', '-b:a', '96k'] + tail, 240)
        if 0 < out.stat().st_size <= MAX_BYTES:
            return (out,)
    raise RelayError('Відео завелике навіть після стиснення.')


def resolve_instagram_share(url, client):
    error = 'Не вдалося відкрити коротке посилання Instagram. Спробуйте пряме посилання на допис або Reel.'
    try:
        for _ in range(4):
            with client.stream('GET', url, follow_redirects=False) as response:
                redirect = response.next_request
            if redirect is None or redirect.url.scheme != 'https' or redirect.url.host not in IG:
                break
            url = normalize_url(str(redirect.url))
            if url is None:
                break
            if not IG_SHARE_PATH.fullmatch(urlsplit(url).path):
                return url
    except httpx.HTTPError as exc:
        raise RelayError(error) from exc
    raise RelayError(error)


def yt_dlp_command(url, folder, *options):
    if platform(url) == 'X':
        extractor = [str(ROOT / 'x_post_ytdlp.py'), '--no-plugin-dirs']
    else:
        extractor = ['-m', 'yt_dlp']
    return [sys.executable, *extractor, '--ignore-config', '--no-playlist', '--playlist-items', '1',
            '--no-progress', '--no-warnings', '--no-cache-dir', '--socket-timeout', '20', '--retries', '1',
            '--fragment-retries', '1', '--write-info-json', *options,
            '-o', str(folder / 'source.%(ext)s'), '--', url]


def merge_video_text(post, folder):
    """Recover original text even when the public HTML only gives a login page."""
    info = folder / 'source.info.json'
    try:
        with info.open('rb') as f:
            raw = f.read(MAX_INFO_JSON + 1)
        if len(raw) > MAX_INFO_JSON:
            return post
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return post
    if not isinstance(data, dict):
        return post
    text = data.get('description')
    text = text.strip() if isinstance(text, str) else ''
    author = next((v.strip() for k in ('uploader', 'channel', 'creator')
                   if isinstance(v := data.get(k), str) and v.strip()), '')
    # An extractor's title may be a truncated or generated headline; never substitute it for the post.
    return replace(post, body=text if len(text) > len(post.body) else post.body,
                   author=post.author or author)


def complete_direct_video_text(post, folder):
    if post.body:
        return post
    try:
        run(yt_dlp_command(post.url, folder, '--skip-download', '--socket-timeout', '7', '--retries', '0'), 18)
    except RelayError:
        pass
    return merge_video_text(post, folder)


def download(url, folder):
    if normalize_url(url) != url:
        raise RelayError('Непідтримуване посилання.')
    if urlsplit(url).hostname in IG and IG_SHARE_PATH.fullmatch(urlsplit(url).path):
        with httpx.Client(timeout=10, trust_env=False) as client:
            url = resolve_instagram_share(url, client)
    args = yt_dlp_command(url, folder, '--max-filesize', str(MAX_SOURCE_BYTES),
                          '--match-filter', f'duration <=? {MAX_DURATION}',
                          '-f', 'bv*[height<=1280]+ba/b[height<=1280]/b', '--merge-output-format', 'mp4')
    try:
        run(args, 180)
    except RelayError as exc:
        raise RelayError('Не вдалося отримати відео. Можливо, воно недоступне публічно або платформа обмежила завантаження.') from exc
    files = [p for p in folder.glob('source.*') if p.suffix.lower() in {'.mp4', '.webm', '.mkv', '.mov', '.m4v', '.flv'} and p.is_file()]
    if not files:
        raise RelayError('Відео не знайдено або воно перевищує ліміт у 60 хвилин чи 180 МБ.')
    source = max(files, key=lambda p: p.stat().st_size)
    if source.stat().st_size > MAX_SOURCE_BYTES:
        raise RelayError('Початковий файл завеликий.')
    return prepare_video(source, folder)


def download_attachment(client, site, ref, destination, budget=MAX_POST_SOURCE):
    limit = min(budget, MAX_IMAGE_SOURCE if ref.kind == 'photo' else MAX_SOURCE_BYTES)
    url = ref.url
    end = time.monotonic() + 40
    for _ in range(4):
        if not media_url_allowed(site, url):
            break
        try:
            with client.stream('GET', url, headers={'Accept-Encoding': 'identity'}, follow_redirects=False) as response:
                nxt = response.next_request
                if nxt:
                    url = str(nxt.url)
                    continue
                mime = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                accepted = {'image/jpeg', 'image/png', 'image/webp', 'image/gif'} if ref.kind == 'photo' else {'video/mp4', 'application/octet-stream'}
                length = response.headers.get('content-length', '0')
                if (response.status_code != 200 or mime not in accepted or limit <= 0
                        or response.headers.get('content-encoding', 'identity').lower() != 'identity'
                        or not length.isdecimal() or int(length) > limit):
                    break
                seen = 0
                with destination.open('xb') as target:
                    for block in response.iter_bytes(chunk_size=65536):
                        seen += len(block)
                        if seen > limit or time.monotonic() > end:
                            raise RelayError('Медіафайл перевищив ліміт.')
                        target.write(block)
                if seen == 0:
                    break
                return seen
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise RelayError('Файл із поста недоступний.') from exc
    raise RelayError('Файл із поста недоступний.')


def prepare_photo(source, folder):
    with source.open('rb') as stream:
        sig = stream.read(16)
    codec = ('mjpeg' if sig.startswith(b'\xff\xd8\xff') else
             'png' if sig.startswith(b'\x89PNG\r\n\x1a\n') else
             'webp' if sig[:4] == b'RIFF' and sig[8:12] == b'WEBP' else
             'gif' if sig[:6] in (b'GIF87a', b'GIF89a') else '')
    if not codec:
        raise RelayError('Фото недоступне в підтримуваному форматі.')
    out = folder / 'telegram.jpg'
    run(['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-protocol_whitelist','file,pipe',
         '-max_pixels','25000000','-threads','2','-c:v',codec,'-i',str(source),
         '-frames:v','1','-vf',
         "scale=w='min(iw,1920)':h='min(ih,1920)':force_original_aspect_ratio=decrease,"
         "pad=width='max(iw,ceil(ih/20))':height='max(ih,ceil(iw/20))':x='(ow-iw)/2':y='(oh-ih)/2':color=white,setsar=1",
         '-map_metadata','-1','-q:v','4',str(out)],45)
    if not 0 < out.stat().st_size <= 9_500_000:
        raise RelayError('Фото перевищує ліміт Telegram.')
    return out


def prepare_post_media(post, folder, client=None):
    if client is None:
        with httpx.Client(timeout=10, trust_env=False) as session:
            return prepare_post_media(post, folder, session)
    result = []
    missed = 0
    budget = MAX_POST_SOURCE
    for index, ref in enumerate(post.media[:MAX_POST_ITEMS]):
        item = folder / f'post-{index:02d}'
        item.mkdir()
        raw = item / ('source.mp4' if ref.kind == 'video' else 'source.img')
        try:
            budget -= download_attachment(client, platform(post.url), ref, raw, budget)
            if ref.kind == 'photo':
                result.append(('photo', prepare_photo(raw, item)))
            else:
                with raw.open('rb') as stream:
                    if stream.read(12)[4:8] != b'ftyp':
                        raise RelayError('Формат відео не підтримується.')
                result.extend(('video', p) for p in prepare_video(raw, item))
        except (RelayError, OSError):
            missed += 1
        finally:
            if raw.exists():
                raw.unlink()
    return tuple(result), missed


class Telegram:
    def __init__(self, token, client):
        self.base = 'https://api.telegram.org/bot' + token + '/'
        self.client = client

    async def call(self, method, data=None, files=None):
        response = await self.client.post(self.base + method, data=data or {}, files=files)
        result = response.json()
        if not result.get('ok'):
            # Avoid logging API URLs, tokens, raw message text and external links.
            raise RelayError(f'Telegram API: {result.get("error_code", response.status_code)}')
        return result['result']

    @staticmethod
    def reply_data(message):
        data = {'chat_id': str(message['chat']['id']), 'reply_parameters': json.dumps({'message_id': message['message_id'], 'allow_sending_without_reply': False})}
        if message.get('is_topic_message') and message.get('message_thread_id'):
            data['message_thread_id'] = str(message['message_thread_id'])
        return data

    async def reply(self, message, text):
        await self.call('sendMessage', {**self.reply_data(message), 'text': text, 'disable_notification': 'true'})

    async def post_preview(self, message, post):
        caption, rest = post_caption(post, 3500)
        preview = {'is_disabled': True} if post.body else {'url': post.url}
        await self.call('sendMessage', {**self.reply_data(message), 'text': caption, 'parse_mode': 'HTML',
                                        'link_preview_options': json.dumps(preview),
                                        'disable_notification': 'true'})
        await self.continuation(message, rest)

    async def continuation(self, message, text):
        while text:
            chunk, text = split_text(text, 3500)
            await self.call('sendMessage', {**self.reply_data(message), 'text': chunk,
                                            'link_preview_options': '{"is_disabled":true}',
                                            'disable_notification': 'true'})

    async def post_media(self, message, post, media, missed=0):
        # Telegram counts the rendered text, not HTML syntax or the hidden URL.
        author = ' '.join(clip_text(post.author, 110).split())
        overhead = len(f'{platform(post.url)} · {author}\n\n\n\nВідкрити оригінал'.encode('utf-16-le')) // 2
        caption, rest = post_caption(post, 1024 - overhead - (40 if missed else 2))
        if missed:
            caption += f'\n\nДеякі вкладення недоступні ({missed}).'
        common = {**self.reply_data(message), 'disable_notification':'true'}
        for offset in range(0, len(media), 10):
            batch = media[offset:offset+10]
            with ExitStack() as files_open:
                files = {}
                entries = []
                for index, (kind, path) in enumerate(batch):
                    key = kind if len(batch) == 1 else f'item{index}'
                    ext, mime = ('jpg', 'image/jpeg') if kind == 'photo' else ('mp4', 'video/mp4')
                    files[key] = (f'{key}.{ext}', files_open.enter_context(path.open('rb')), mime)
                    entry = {'type':kind, 'media':f'attach://{key}'}
                    if kind == 'video':
                        entry['supports_streaming'] = True
                    if index == offset == 0:
                        entry.update(caption=caption, parse_mode='HTML', show_caption_above_media=False)
                    entries.append(entry)
                if len(batch) == 1:
                    fields = {k: str(v).lower() if isinstance(v, bool) else v for k,v in entries[0].items()
                              if k not in ('type','media')}
                    await self.call('sendPhoto' if batch[0][0] == 'photo' else 'sendVideo', {**common, **fields}, files)
                else:
                    await self.call('sendMediaGroup', {**common,'media':json.dumps(entries, ensure_ascii=False)}, files)
        await self.continuation(message, rest)

    async def video(self, message, path, url, part=None):
        host = urlsplit(url).hostname
        if host in IG:
            caption = 'Instagram'
        elif host in X_HOSTS:
            caption = 'X'
        else:
            caption = 'TikTok'
        data = {**self.reply_data(message), 'supports_streaming': 'true', 'disable_notification': 'true', 'caption': caption}
        if part is not None:
            data['caption'] += f' · {part}'
        with path.open('rb') as f:
            await self.call('sendVideo', data, {'video': ('video.mp4', f, 'video/mp4')})


def group_message(m):
    return m.get('chat', {}).get('type') in ('group', 'supergroup') and not m.get('from', {}).get('is_bot', False)


async def safe_reply(api, message, text):
    try:
        await api.reply(message, text)
    except Exception:
        LOG.warning('Reply failed')


async def worker(api, queue):
    while True:
        message, url = await queue.get()
        try:
            with tempfile.TemporaryDirectory(prefix='meme-relay-') as temp:
                folder = Path(temp)
                post = await asyncio.to_thread(fetch_preview, url)
                resolved = post.url
                photo_post = bool(PHOTO_PATH.fullmatch(urlsplit(resolved).path))
                media, missed = (), 0
                if post and post.media and (post.structured or photo_post or any(x.kind == 'video' for x in post.media)):
                    media, missed = await asyncio.to_thread(prepare_post_media, post, folder)
                if media:
                    if not post.body and any(kind == 'video' for kind, _ in media):
                        post = await asyncio.to_thread(complete_direct_video_text, post, folder)
                    await api.post_media(message, post, media, missed)
                    LOG.info('Post media delivered')
                    continue
                if post.structured and not post.media and post.body:
                    await api.post_preview(message, post)
                    LOG.info('Text post delivered')
                    continue
                paths = ()
                if not photo_post:
                    try:
                        paths = await asyncio.to_thread(download, resolved, folder)
                    except RelayError:
                        if not can_preview(url) and not post.body:
                            raise
                if paths:
                    post = await asyncio.to_thread(merge_video_text, post, folder)
                if paths and post and post.body:
                    await api.post_media(message, post, tuple(('video', path) for path in paths))
                    LOG.info('Video post delivered')
                    continue
                if not paths and post:
                    if post.media and not missed:
                        media, missed = await asyncio.to_thread(prepare_post_media, post, folder)
                    if media:
                        await api.post_media(message, post, media, missed)
                        LOG.info('Post media delivered')
                        continue
                    await api.post_preview(message, post)
                    LOG.info('Post preview delivered')
                    continue
                for index, path in enumerate(paths, 1):
                    part = f'{index}/{len(paths)}' if len(paths) > 1 else None
                    await api.video(message, path, url, part=part)
            LOG.info('Video delivered')
        except RelayError as exc:
            LOG.warning('Video request failed: %s', exc)
            await safe_reply(api, message, str(exc))
        except Exception:
            LOG.warning('Video processing or upload failed')
            await safe_reply(api, message, 'Не вдалося надіслати відео. Спробуйте пізніше.')
        finally:
            queue.task_done()


async def dispatch(api, queue, message, allowed, username):
    chat = message.get('chat', {})
    chat_id = chat.get('id')
    if chat.get('type') == 'private':
        sender = message.get('from', {})
        if chat_id not in allowed or chat_id <= 0 or sender.get('id') != chat_id or sender.get('is_bot'):
            return
    elif not group_message(message):
        return
    else:
        command = (message.get('text') or '').split(maxsplit=1)
        if command and command[0].lower() in ('/chatid', '/chatid@' + username.lower()):
            await safe_reply(api, message, f'ID групи: {chat_id}')
            return
        if chat_id not in allowed or chat_id >= 0:
            return
    for url in extract_links(message):
        try:
            queue.put_nowait((message, url))
        except asyncio.QueueFull:
            await safe_reply(api, message, 'Черга заповнена. Спробуйте трохи пізніше.')
            break


async def main(token, allowed):
    async with httpx.AsyncClient(timeout=httpx.Timeout(90, connect=15), trust_env=False) as client:
        api = Telegram(token, client)
        me = await api.call('getMe')
        if not me.get('can_read_all_group_messages'):
            LOG.warning('Group Privacy is enabled. Disable it in BotFather and re-add bot, or grant admin rights.')
        await api.call('deleteWebhook', {'drop_pending_updates': 'false'})
        groups = sum(chat_id < 0 for chat_id in allowed)
        LOG.info('Started @%s; configured groups: %s; configured private chats: %s', me.get('username'), groups, len(allowed) - groups)
        queue = asyncio.Queue(maxsize=20)
        workers = [asyncio.create_task(worker(api, queue)) for _ in range(2)]
        offset = 0
        try:
            while True:
                try:
                    updates = await api.call('getUpdates', {'offset': str(offset), 'timeout': '30', 'allowed_updates': '["message"]'})
                    for update in updates:
                        await dispatch(api, queue, update.get('message') or {}, allowed, me.get('username', ''))
                        offset = update['update_id'] + 1
                except (httpx.HTTPError, RelayError, ValueError):
                    LOG.warning('Polling failed; retrying in 5 seconds')
                    await asyncio.sleep(5)
        finally:
            for task in workers:
                task.cancel()
            await asyncio.gather(*workers, return_exceptions=True)


def entry():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    logging.getLogger('httpx').setLevel(logging.CRITICAL)
    logging.getLogger('httpcore').setLevel(logging.CRITICAL)
    config = {**dotenv_values(ROOT / '.env'), **os.environ}
    token = (config.get('BOT_TOKEN') or '').strip()
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', token):
        sys.exit('Set BOT_TOKEN in .env first.')
    try:
        allowed = {int(x.strip()) for x in (config.get('ALLOWED_CHAT_IDS') or '').split(',') if x.strip()}
        if 0 in allowed:
            raise ValueError
    except ValueError:
        sys.exit('ALLOWED_CHAT_IDS must contain nonzero group or private chat IDs separated by commas.')
    for binary in ('ffmpeg', 'ffprobe'):
        if not shutil.which(binary):
            sys.exit(f'{binary} not found in PATH.')
    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        sys.exit('Install dependencies: python -m pip install -r requirements.txt')
    try:
        asyncio.run(main(token, allowed))
    except KeyboardInterrupt:
        pass
    except Exception:
        sys.exit('Startup failed. Check token, connection and whether another bot process is running.')


if __name__ == '__main__':
    entry()
