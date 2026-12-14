# Meme Relay Bot

Relay supported public Instagram reels/posts, TikTok videos and X/Twitter status
links to an allowlisted Telegram group or private chat. Replies stay in the
original topic. The bot does not need login cookies. Only relay media you are
allowed to share. Platform restrictions and extractor changes can prevent downloads.

[Ukrainian instructions](#ua) | [Change history](CHANGELOG.md)

## Install (Linux, Docker Compose v2)

1. Create a Telegram bot with BotFather. To see ordinary messages in a group,
   disable group privacy for this bot and re-add it. Consider the privacy impact
   on group members. Run only one polling instance per token.
2. From the repository checkout, as a non-root user, run:

   ```sh
   cp -n .env.example .env
   chmod 600 .env
   ```

3. Set BOT_TOKEN in .env and set RELAY_UID to the file owner's numeric UID
   (default 1000). Never commit this file. Set ALLOWED_CHAT_IDS to comma-separated
   negative group IDs or positive private user IDs. Empty means no media requests.
   To discover a group ID, start the bot and send /chatid in that group.
4. Run `docker compose config --quiet` then `docker compose up -d --build`.
   Check `docker compose logs --tail=50 bot`. Recreate the service after editing
   .env with `docker compose up -d --force-recreate`. Stop with `docker compose down`.

Without Docker use Python 3.10+, FFmpeg with libx264 and ffprobe on PATH.
Create a virtual environment with `python -m venv .venv`, activate it, run
`python -m pip install -r requirements.txt`, configure .env, then run
`python bot.py`. Windows users can use start.bat after configuring .env.

## Operating limits and privacy

- Two workers share 20 waiting slots. Each sender in a chat gets three link or
  /chatid attempts per 30-second window. Excess requests are silently dropped.
  The 2,048-entry sender table, queue and cache are volatile.
- Single uploads reuse Telegram file IDs within the same chat for five minutes
  (up to 128 entries, expired entries pruned on subsequent jobs). This can replay
  recently changed or removed posts. Restart to clear the cache. Simultaneous
  first requests may still download twice. Telegram retains its own copies.
- Telegram 429 responses with a 1-30 second retry_after are retried once;
  ambiguous send errors are not replayed automatically.
- 180 MB source check, 49 MB per upload, at most 60 minutes. Longer than five
  minutes requires compatible H.264/AAC or silent video. Source checks are not a
  hard limit on temporary files. Compose caps the shared RAM-backed /tmp at
  1 GiB, separate from decoder memory. Size the host for both; simultaneous
  large merges can fail when full. On small hosts prefer a quota-backed scratch
  mount. Logs rotate at 10 MB with three files.
- Input hosts and paths are restricted. These checks do **not** constrain all
  DNS results, CDN requests or redirects followed by yt-dlp. Deploy on an
  isolated network with outbound policy denying internal, link-local and metadata
  destinations for both IP families. Do not run on a trusted management network.

## Repository rename and upgrades

Keep the existing deployment directory, .env, Compose project name, git metadata
and cron path. Pause any deploy-main.sh timer before updating: it follows main.
After confirming the rename, update origin in place (preserve HTTPS or SSH):

```sh
git remote set-url origin https://github.com/Deagles12/meme-relay-bot.git
# SSH alternative: git remote set-url origin git@github.com:Deagles12/meme-relay-bot.git
git ls-remote --exit-code origin refs/heads/main
docker compose config --quiet
docker compose ps
```

Verify deployment keys and external automation. Do not start a second checkout
with the same token. Test on a separate bot before resuming automated updates.
The script uses Bash and flock; invoke it with bash. Keep the previous working
image and checkout revision for rollback.

## Verification and distribution

Run `python -m unittest -v` with FFmpeg on PATH. Tests use synthetic clips and
mocked HTTP; no token is needed. To validate a release separately, send one
permitted public video per platform to a dedicated test chat; check playback,
audio, topic and repeat delivery. Never use private media as test fixtures.

This repository currently has no license grant. The build installs third-party
packages and FFmpeg separately. Review their actual versions, licenses and
source obligations before redistributing an image. No media is bundled.

<a id="ua"></a>

## Українська інструкція

**Self-hosted Telegram bot that replies to supported public video links with MP4 files.** Supports Instagram, TikTok and X, with Docker Compose and native Python deployment. A chat allowlist limits downloads to configured chats. Availability depends on upstream platforms; download and share only content you have permission to use.

Киньте посилання на публічне відео з Instagram, TikTok або X у групу Telegram. Бот завантажить відео й відповість MP4-файлом на ваше повідомлення. Завантаження запускається автоматично. Бот також працює в дозволених приватних чатах.

## 1. Підготуйте бота в Telegram

1. Якщо бота ще немає, створіть його через `/newbot` у [@BotFather](https://t.me/BotFather) і збережіть токен.
2. У BotFather виконайте `/setprivacy`, виберіть бота й натисніть **Disable**, щоб він бачив звичайні посилання в групі.
3. Додайте бота до групи. Якщо він уже був у ній до зміни privacy mode, видаліть його з групи й додайте повторно. Дайте йому право надсилати повідомлення й відео. Права адміністратора для цього не потрібні.

## 2. Запустіть бота

### Proxmox або Linux із Docker Compose

**Біла IP не потрібна.** Бот сам підключається до Telegram через long polling. Достатньо, щоб VM мала вихід в інтернет. Порти на роутері відкривати не треба.

Для Proxmox створіть Debian VM. Для старту можна виділити 2 vCPU, 2 ГБ RAM і 16 ГБ диска. Увімкніть **Start at boot** у налаштуваннях VM. Команди нижче виконуйте **всередині VM** від звичайного користувача з доступом до Docker. Потрібні Git, Docker Engine і команда `docker compose`.

Для публічного доступу використовуйте HTTPS; якщо репозиторій приватний, GitHub вимагатиме автентифікацію.

```bash
# Вставте актуальну HTTPS-адресу з GitHub, зберігши стару назву каталогу для cron.
read -r -p 'Repository HTTPS URL: ' repo
git clone -- "$repo" pomoykagraber_tgbot
cd pomoykagraber_tgbot
install -m 600 .env.example .env
printf 'RELAY_UID=%s\n' "$(id -u)" >> .env
nano .env
```

У `.env` вставте токен після `BOT_TOKEN=`. Залиште `ALLOWED_CHAT_IDS=` порожнім, щоб спочатку отримати ID групи. Збережіть рядок `RELAY_UID`, який додала команда вище. Він дає контейнеру змогу прочитати `.env` з правами `600`. Зберігайте токен лише локально.

Якщо цей бот уже запущений на іншому комп’ютері, зупиніть попередній екземпляр. Запустіть новий:

```bash
docker compose up -d --build
docker compose logs --tail=50 bot
```

У журналі має з’явитися `Started @імʼя_бота`. Контейнер працює у фоні та автоматично відновлює роботу після перезапуску VM, якщо його не зупинили вручну.

### Windows

Потрібні Python 3.10+ та `ffmpeg` і `ffprobe` у PATH. Якщо їх ще немає, встановіть через PowerShell:

```powershell
winget install -e --id Python.Python.3.12
winget install -e --id Gyan.FFmpeg
```

Відкрийте нове вікно PowerShell у папці проєкту:

```powershell
Copy-Item .env.example .env
notepad .env
```

Вставте токен після `BOT_TOKEN=`, залиште `ALLOWED_CHAT_IDS=` порожнім і запустіть `start.bat`. Скрипт сам створить віртуальне середовище та встановить залежності.

### Linux без Docker

Встановіть Python 3.10+, `python3-venv` і FFmpeg. У папці проєкту скопіюйте `.env.example` у `.env`, встановіть права `chmod 600 .env`, впишіть токен та залиште `ALLOWED_CHAT_IDS=` порожнім.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python bot.py
```

## 3. Дозвольте групу й перевірте завантаження

1. Напишіть у групі `/chatid@ІМʼЯ_БОТА`, підставивши ім’я свого бота. Він відповість числовим ID, наприклад `-1001234567890`.
2. Запишіть цей ID у `.env` як `ALLOWED_CHAT_IDS=-1001234567890`. Для кількох груп або приватних чатів перелічіть ID через кому. У груп від’ємні ID, у користувачів додатні. З порожнім списком бот відповідає на `/chatid` у групі, а завантаження стануть доступні після додавання ID.
3. Застосуйте зміни. Для Docker виконайте `docker compose up -d --force-recreate`. На Windows перезапустіть `start.bat`. На Linux без Docker перезапустіть процес Python.
4. Киньте в групу публічний TikTok, Instagram Reel або допис X із відео. Бот має відповісти відеофайлом на це повідомлення.

## Якщо бот не відповідає

| Що бачите | Що перевірити |
| --- | --- |
| Контейнер перезапускається | Подивіться `docker compose logs --tail=50 bot`. Перевірте токен і те, що `RELAY_UID` збігається з UID власника `.env`. |
| `/chatid` працює, а посилання бот ігнорує | Перевірте privacy mode, ID у `ALLOWED_CHAT_IDS` і чи перезапустили бота після зміни `.env`. |
| У журналі помилка Telegram 409 | Перевірте, чи десь ще працює бот із тим самим токеном. |
| Бот відповідає помилкою завантаження | Спробуйте інше публічне відео. Instagram, TikTok та X можуть вимагати входу або обмежувати запити. Якщо раніше такі посилання працювали, оновіть yt-dlp. |

## Автооновлення з main на Proxmox

Після першого запуску бота виконайте в папці репозиторію на VM:

```bash
git pull --ff-only
bash scripts/deploy-main.sh
```

Скрипт перевіряє `origin/main`, оновлює локальну гілку через fast-forward, збирає образ і застосовує зміни через Docker Compose. Після успішного запуску він запам'ятовує SHA. Якщо SHA той самий, бот продовжує працювати без перезапуску. Якщо збірка або запуск завершаться помилкою, наступна перевірка повторить спробу. Перша перевірка після ввімкнення автодеплою застосує поточний коміт.

Щоб перевіряти `main` щохвилини, відкрийте `crontab -e` від того самого користувача VM, який має доступ до GitHub і Docker. Додайте рядок нижче. Він припускає, що репозиторій клоновано безпосередньо в домашню папку користувача. Для іншого розташування вкажіть абсолютний шлях до скрипта.

```cron
* * * * * /bin/bash "$HOME/pomoykagraber_tgbot/scripts/deploy-main.sh" 2>&1 | /usr/bin/logger -t pomoykagraber-deploy
```

Для приватного репозиторію використайте SSH-ключ, доступний без інтерактивного введення пароля, наприклад ключ розгортання з доступом лише на читання. Переконайтеся, що перший ручний запуск проходить під тим самим користувачем і SSH вже знає ключ хоста GitHub. Журнал автооновлень доступний через `journalctl -t pomoykagraber-deploy -n 50`.

## Керування й оновлення

| Дія | Команда |
| --- | --- |
| Перевірити стан | `docker compose ps` |
| Дивитися журнал наживо | `docker compose logs -f bot` |
| Зупинити | `docker compose down` |
| Оновити код після змін на GitHub | `git pull --ff-only && docker compose up -d --build` |
| Оновити yt-dlp у Docker | `docker compose build --no-cache && docker compose up -d` |

На Windows для оновлення yt-dlp запустіть `update.bat` і перезапустіть бота. На Linux без Docker виконайте `.venv/bin/python -m pip install --upgrade 'yt-dlp[default]'` і перезапустіть процес.

## Що бот підтримує

- Посилання на публічні відео з Instagram (Reel, Post, TV та короткі посилання), TikTok і X/Twitter. Бот знаходить їх у тексті, підписах до медіа й прихованих гіперпосиланнях. До трьох унікальних підтримуваних посилань на повідомлення. Для каруселі обробляється перший елемент, якщо це відео.
- Вхідне відео до 60 хвилин і 180 МБ. Бот готує MP4 зі звуком, якщо він є в оригіналі. За потреби ролики до 5 хвилин перекодовуються до 720p. Довші сумісні файли можуть ділитися на частини до 49 МБ.
- Два паралельні завантаження і черга до 20 посилань. Тимчасові файли прибираються після обробки. Після перезапуску незавершені завдання з черги можуть бути втрачені.
- Бот обробляє нові повідомлення в дозволених чатах. Відповідає на оригінальне повідомлення в тій самій темі. Якщо оригінал видалили, відео окремо не надсилається.

## Тести

У середовищі, де встановлені залежності, виконайте `python -m unittest -v test_bot.py`. Для тестів обробки відео потрібні FFmpeg і FFprobe.
