"""Private group video relay. Python 3.10+, HTTPX, yt-dlp, FFmpeg."""
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import OrderedDict
from time import monotonic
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


class RelayError(Exception):
    pass


def normalize_url(raw):
    try:
        if not isinstance(raw, str) or len(raw) > 2048 or re.search(r'[\x00-\x20\x7f\\]', raw):
            return None
        raw = raw.rstrip('.,;:!?)]}')
        if '://' not in raw:
            raw = 'https://' + raw
        p = urlsplit(raw)
        host = (p.hostname or '').lower()
        if p.scheme not in ('https', 'http') or p.netloc.lower() != host:
            return None
        path = p.path
        if host in IG and (re.fullmatch(r'/(?:reel|reels|p|tv)/[A-Za-z0-9_-]+/?', path) or IG_SHARE_PATH.fullmatch(path)):
            host = 'www.instagram.com'
        elif host in TT and (re.fullmatch(r'/@[A-Za-z0-9_.-]+/video/\d+/?', path) or re.fullmatch(r'/t/[A-Za-z0-9_-]+/?', path)):
            host = 'www.tiktok.com'
        elif host in SHORT and re.fullmatch(r'/[A-Za-z0-9_-]+/?', path):
            pass
        elif host in X_HOSTS and re.fullmatch(r'/(?:[A-Za-z0-9_]{1,15}|i/web)/status/[0-9]+(?:/video/[1-9][0-9]*)?/?', path):
            host = 'x.com'
            path = path.lower()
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


def run(args, timeout):
    try:
        output = subprocess.PIPE if args[0] == 'ffprobe' else subprocess.DEVNULL
        return subprocess.run(args, stdout=output, stderr=subprocess.DEVNULL, text=True,
                              encoding='utf-8', errors='replace', timeout=timeout, check=True).stdout
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError) as exc:
        raise RelayError('Не вдалося обробити відео або перевищено час очікування.') from exc


def probe(path):
    try:
        info = json.loads(run(['ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-show_entries', 'stream=codec_type,codec_name,pix_fmt,width,height:stream_disposition=attached_pic:format=duration', '-of', 'json', str(path)], 30))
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
    base = ['ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'error', '-y', '-filter_threads', '1', '-threads', '2', '-protocol_whitelist', 'file', '-i', str(source), '-map', '0:V:0', '-map', '0:a:0?', '-sn', '-dn', '-map_metadata', '-1']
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


def download(url, folder):
    if normalize_url(url) != url:
        raise RelayError('Непідтримуване посилання.')
    if urlsplit(url).hostname in IG and IG_SHARE_PATH.fullmatch(urlsplit(url).path):
        with httpx.Client(timeout=10, trust_env=False) as client:
            url = resolve_instagram_share(url, client)
    args = [sys.executable, '-m', 'yt_dlp', '--ignore-config', '--no-playlist', '--playlist-items', '1', '--no-progress', '--no-warnings', '--no-cache-dir', '--socket-timeout', '20', '--extractor-retries', '1', '--retries', '1', '--fragment-retries', '1', '--max-filesize', str(MAX_SOURCE_BYTES), '--match-filter', f'duration <=? {MAX_DURATION}', '-f', 'bv*[height<=1280]+ba/b[height<=1280]/b', '--merge-output-format', 'mp4', '-o', str(folder / 'source.%(ext)s'), '--', url]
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


class Telegram:
    def __init__(self, token, client):
        self.base = 'https://api.telegram.org/bot' + token + '/'
        self.client = client

    async def call(self, method, data=None, files=None):
        # Retry only explicit throttling; timeouts can conceal a successful send.
        for attempt in range(2):
            response = await self.client.post(self.base + method, data=data or {}, files=files)
            result = response.json()
            delay = (result.get('parameters') or {}).get('retry_after')
            if (attempt or response.status_code != 429 or result.get('ok')
                    or type(delay) is not int or not 1 <= delay <= 30):
                break
            await asyncio.sleep(delay)
            for _, stream, _ in (files or {}).values():
                stream.seek(0)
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
        if isinstance(path, str):  # Previously uploaded Telegram file ID, not a URL.
            result = await self.call('sendVideo', {**data, 'video': path})
        else:
            with path.open('rb') as f:
                result = await self.call('sendVideo', data, {'video': ('video.mp4', f, 'video/mp4')})
        return result.get('video', {}).get('file_id')


def group_message(m):
    return m.get('chat', {}).get('type') in ('group', 'supergroup') and not m.get('from', {}).get('is_bot', False)


async def safe_reply(api, message, text):
    try:
        await api.reply(message, text)
    except Exception:
        LOG.warning('Reply failed')


class RelayQueue(asyncio.Queue):
    def __init__(self):
        super().__init__(maxsize=20)
        self.windows = OrderedDict()

    def admit(self, message):
        key = (message['chat']['id'], message.get('from', {}).get('id'))
        now = monotonic()
        start, count = self.windows.pop(key, (now, 0))
        if now - start >= 30:
            start, count = now, 0
        self.windows[key] = start, min(count + 1, 3)
        if len(self.windows) > 2048:
            self.windows.popitem(last=False)
        return count < 3


async def worker(api, queue, cache=None):
    if cache is None:
        cache = OrderedDict()
    while True:
        message, url = await queue.get()
        try:
            key = (message['chat']['id'], url)
            now = monotonic()
            while cache and next(iter(cache.values()))[0] <= now:
                cache.popitem(last=False)
            if key in cache:
                _, file_id = cache[key]
                try:
                    await api.video(message, file_id, url)
                except Exception:
                    cache.pop(key, None)
                    raise  # Never repeat an ambiguous upload.
                continue
            with tempfile.TemporaryDirectory(prefix='meme-relay-') as temp:
                paths = await asyncio.to_thread(download, url, Path(temp))
                for index, path in enumerate(paths, 1):
                    part = f'{index}/{len(paths)}' if len(paths) > 1 else None
                    file_id = await api.video(message, path, url, part=part)
                    if len(paths) == 1 and isinstance(file_id, str) and file_id:
                        cache[key] = monotonic() + 300, file_id
                        cache.move_to_end(key)
                        if len(cache) > 128:
                            cache.popitem(last=False)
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
            if isinstance(queue, RelayQueue) and not queue.admit(message):
                return
            await safe_reply(api, message, f'ID групи: {chat_id}')
            return
        if chat_id not in allowed or chat_id >= 0:
            return
    for url in extract_links(message):
        if isinstance(queue, RelayQueue) and not queue.admit(message):
            break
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
        queue = RelayQueue()
        cache = OrderedDict()
        workers = [asyncio.create_task(worker(api, queue, cache)) for _ in range(2)]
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
