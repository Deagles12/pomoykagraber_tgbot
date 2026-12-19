"""Keep the original long-form caption from yt-dlp's permitted public X response."""
import json
import re
import sys

from yt_dlp import YoutubeDL, main
from yt_dlp.extractor.twitter import TwitterIE
from yt_dlp.utils import ExtractorError


def original_note(result, post_id):
    if not isinstance(result, dict):
        return ''
    if result.get('__typename') == 'TweetWithVisibilityResults':
        result = result.get('tweet')
    if not isinstance(result, dict) or result.get('rest_id') != post_id:
        return ''
    for key in ('note_tweet', 'note_tweet_results', 'result', 'text'):
        if not isinstance(result, dict):
            return ''
        result = result.get(key)
    return result.strip() if isinstance(result, str) else ''


class TwitterPostIE(TwitterIE, plugin_name='original-caption'):
    def _graphql_to_legacy(self, data, twid):
        # The upstream extractor handles unavailable, protected and age-gated posts first.
        status = super()._graphql_to_legacy(data, twid)
        result = data.get('tweetResult')
        if isinstance(result, dict):
            self._original_note = original_note(result.get('result'), twid)
        return status

    def _real_extract(self, url):
        self._original_note = ''
        result = super()._real_extract(url)
        if self._original_note and isinstance(result, dict):
            result['description'] = self._original_note
            entries = result.get('entries')
            for entry in entries if isinstance(entries, (list, tuple)) else ():
                if isinstance(entry, dict):
                    entry['description'] = self._original_note
        return result


def public_post_fields(status, note, post_id):
    if not isinstance(status, dict) or str(status.get('id_str') or status.get('id') or '') != post_id:
        return {}
    user = status.get('user')
    entities = status.get('extended_entities') or status.get('entities')
    return {
        'body': note or status.get('full_text') or status.get('text') or '',
        'author': (user.get('name') or user.get('screen_name') or '') if isinstance(user, dict) else '',
        'media': entities.get('media', []) if isinstance(entities, dict) else [],
    }


def read_public_post(url):
    match = re.fullmatch(r'https://x\.com/(?:[a-z0-9_]{1,15}|i/web)/status/([0-9]+)(?:/video/[1-9][0-9]*)?/?', url)
    if not match:
        return {}
    # This is the same public upstream extractor used for X videos, without requiring a video.
    with YoutubeDL({'quiet': True, 'no_warnings': True, 'cachedir': False, 'socket_timeout': 7,
                    'retries': 0, 'noplaylist': True}, auto_init=False) as ydl:
        extractor = TwitterPostIE(ydl)
        extractor._original_note = ''
        post_id = match[1]
        try:
            status = extractor._extract_status(post_id)
        except ExtractorError:
            return {}
        return public_post_fields(status, extractor._original_note, post_id)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--public-post-json':
        print(json.dumps(read_public_post(sys.argv[2]), ensure_ascii=True))
    else:
        main()
