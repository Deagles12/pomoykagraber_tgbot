"""Keep the original long-form caption from yt-dlp's permitted public X response."""
from yt_dlp import main
from yt_dlp.extractor.twitter import TwitterIE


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


if __name__ == '__main__':
    main()
