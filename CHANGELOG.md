# Changelog

## Unreleased

- Bound per-sender bursts and cache single-video Telegram file IDs per chat.
- Retry explicit short Telegram rate limits once without replaying timeout failures.
- Restrict URL authorities, limit direct FFmpeg inputs to file protocol, cap decoder threads and discard unused child output.
- Add offline request, upload and conversion checks, Compose smoke CI, a read-only container filesystem, capped scratch space and log rotation.
- Document deployment migration. Existing checkout and cron paths need not change.
