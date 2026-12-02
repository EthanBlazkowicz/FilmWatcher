# TaoPiaoPiao Watcher

A small read-only service that watches TaoPiaoPiao (淘票票) and pushes you a notification when:

- a film **starts selling tickets** (`hasSchedule` becomes true / schedule count becomes non-zero), or
- a **new screening** appears for a film at one of your cinemas (optionally only IMAX / a specific format).

It is designed for cases like:

- “Tell me when a film gets a new **IMAX** screening at my local cinema.”
- “Tell me when an upcoming film starts selling tickets, even if it has no IMAX screening.”

It only reads movie/cinema/schedule metadata. It does **not** log in, lock seats, create orders, or bypass captchas.

---

## Why not use luci-app-wechatpush as the sender?

`luci-app-wechatpush` is an OpenWrt router plugin. Its push backends are ordinary HTTP APIs, but the plugin itself only sends router-generated messages. It has no `push "title" "body"` command and no inbound HTTP endpoint.

This watcher therefore calls the push provider directly. The credentials stay in your local `config.json`; nothing goes through a third-party relay.

---

## Web UI

The easiest way to manage watches is the built-in web UI:

```bash
python web_server.py --config config.json
```

Then open <http://127.0.0.1:8787/> (or `http://<router-ip>:8787/` on iStoreOS).

Like the mobile TaoPiaoPiao page, the main navigation is just two tabs:

- **我的关注** — the films you are watching, grouped into 已开售 / 待开售 / 已暂停, with poster, cinema, schedule count, edit/pause/delete, and a **预览推送** button that shows the exact Markdown that will be sent.
- **即将上映** — the mobile H5 “即将上映” list, grouped by release date (明天 / 后天 / 周几), with **监控** / **隐藏** buttons and filters for 已开售 / 未开售 and hidden films. The mobile CMS provides 320×320 posters, so the cards stay sharp.

The upcoming list is cached in `data/upcoming_cache.json`. Opening or revisiting the tab reads that cache and never calls TaoPiaoPiao; use **刷新** for an immediate update. The watcher also refreshes the cache automatically every `upcoming_refresh_minutes` (default 60, `0` disables automatic refresh) as part of its scan loop.

Each watch card has a **模拟触发** button. It runs the real matching, diff, and notification code against synthetic schedules held only in memory, including one matching and one deliberately non-matching schedule. It shows which schedules passed the cinema/format/time/sellable filters and the exact notification that would be sent. By default it does not contact TaoPiaoPiao, send a push, or modify `config.json`/`state.json`. If you want to verify delivery too, use **发送模拟通知** in the result dialog: it sends the same simulated content through your configured providers with a `【测试】` prefix, without changing any state.

The result dialog also has **测试真实开售**. It re-reads the film’s live TaoPiaoPiao status and, if the film is currently on sale, runs the real “not on sale → on sale” transition against a copied baseline from “not on sale”. It then sends the real notification through your providers with a `【测试】` prefix, without modifying live state. This requires a currently on-sale film; for an unreleased film, use **发送模拟通知** instead.

Settings and logs live behind the ⚙ and ☰ buttons in the header.

Scans are aligned to wall-clock slots: with the default `interval_seconds: 1800`, they run at `00:00`, `00:30`, `01:00`… rather than 30 minutes after startup.

The web server runs the watcher in a background thread, so one process does both. The old headless command (`tpp_watcher.py run`) still works.

> **Security:** the UI can edit watches and send test pushes. By default `web.password` is empty, which is fine on a trusted LAN. Set `web.password` in `config.json` before exposing port 8787 beyond your LAN. Do not publish 8787 to the internet. Mutating API calls require `Content-Type: application/json` and are protected against cross-origin browser requests; external scripts must send that header.

---

## Requirements

- Python 3.10+ (3.12 recommended), or Docker on iStoreOS / any Linux box.
- No third-party Python packages.
- A push provider. The easiest options:
  - **PushPlus** (WeChat, quick setup)
  - **WxPusher** (WeChat, app-style service account)
  - **ServerChan** (WeChat, simplest key)
  - **Bark** (native iOS notifications)
  - **ntfy** (no signup, native app)
  - Telegram, email, or a generic webhook

---

## Quick start (Windows / Linux, without Docker)

```bash
cd tpp-watcher
copy config.example.json config.json      # Windows
# cp config.example.json config.json      # Linux/macOS
```

Edit `config.json` and fill in a push provider. Then:

```bash
# 1. Find your film/cinema IDs and replace the example IDs in config.json
python tpp_watcher.py find-movie "你的电影" --city 310100
python tpp_watcher.py find-cinema "你的影院" --city 310100 --lat 31.2304 --lng 121.4737

# 2. Verify the push channel
python tpp_watcher.py --config config.json test-notify

# 3. Create the first baseline (silent, no alerts)
python tpp_watcher.py --config config.json check --save

# 4. Inspect the current state; this does not write state
python tpp_watcher.py --config config.json check

# 5a. Run headless forever
python tpp_watcher.py --config config.json run

# 5b. Run with the web UI (recommended)
python web_server.py --config config.json
# open http://127.0.0.1:8787/
```

The **first run is always a silent baseline**. If the film already has IMAX screenings at that cinema, you will not get a flood of messages for the existing ones — only for screenings that appear after the baseline.

Once the web UI is open, use **即将上映** to pick films visually, or **添加监控** to search by title. The first scan after adding a watch is a silent baseline for that watch.

---

## iStoreOS / OpenWrt Docker deployment

iStoreOS has Docker. The image is based on `python:3.12-alpine`, which is available for x86_64, arm64 and armv7. If your box reports “no matching manifest” for its architecture, change the first line of `Dockerfile` to `FROM python:3.12-slim` and replace the `apk add tzdata` line with:

```dockerfile
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*
```


1. Copy the project to **persistent storage** on your iStoreOS box, e.g. `/mnt/sda1/tpp-watcher` or `/opt/tpp-watcher` (not `/tmp`). If you already created `config.json` and `data/state.json` on your PC, copy those too.
2. If you did not copy a `config.json` yet:

   ```bash
   cd /mnt/sda1/tpp-watcher
   cp config.example.json config.json
   vi config.json
   ```

3. Fill in at least one provider (see below).

4. Start it:

   ```bash
   docker compose up -d --build
   # or, on older iStoreOS:
   docker-compose up -d --build
   ```

5. Follow the logs:

   ```bash
   docker logs -f tpp-watcher
   ```

6. Test the push:

   ```bash
   docker exec -it tpp-watcher python tpp_watcher.py \
     --config /app/config.json test-notify
   ```

7. One-shot inspection:

   ```bash
   docker exec -it tpp-watcher python tpp_watcher.py \
     --config /app/config.json check
   ```

The compose file mounts the project directory at `/app`:

- `./` → `/app` (code + `config.json` + `data/state.json` + `data/upcoming_cache.json`)

This lets the web UI edit `config.json` and persist `data/state.json` and the upcoming-films cache across restarts. The image itself still excludes your config, state, and screenshots via `.dockerignore`.

The web UI is at `http://<router-ip>:8787/`. Changes made in the UI (watches, city, interval, PushPlus token) are written to `config.json` and reloaded automatically. Only `web.host` / `web.port` / `web.password` changes need a container restart:

```bash
docker compose restart tpp-watcher
```

> **Do not run this on the router itself without Docker.** The watcher is fine in a container; installing Python + running the H5 API directly on OpenWrt is more trouble than it is worth.

---

## Push providers

Configure one or more under `notify.providers`. A provider with `"enabled": false` is ignored. If one provider fails, the others are still tried.

### PushPlus (WeChat — recommended first)

1. Open <https://www.pushplus.plus/>.
2. Log in with WeChat.
3. Copy your token from the “一对一推送” / “发送消息” page.
4. Config:

```json
{
  "type": "pushplus",
  "token": "YOUR_TOKEN"
}
```

Messages arrive in the PushPlus WeChat public account. It supports Markdown, so the card has a title, bullet list and a “查看详情” link.

### WxPusher (WeChat — app-style service account)

1. Open <https://wxpusher.zjiecode.com/>.
2. Create an application; copy the `appToken`.
3. Subscribe to your application (scan the QR code); copy your `UID` from the user list.
4. Config:

```json
{
  "type": "wxpusher",
  "app_token": "AT_xxx",
  "uids": ["UID_xxx"]
}
```

WxPusher supports Markdown/HTML and usually looks a bit more like an app card than PushPlus.

### ServerChan (WeChat — simplest key)

1. Open <https://sct.ftqq.com/>.
2. Log in with WeChat and copy the `SendKey`.
3. Config:

```json
{
  "type": "serverchan",
  "sendkey": "SCTxxx"
}
```

For ServerChan³ (the `*.push.ft07.com` service), add your `uid`:

```json
{
  "type": "serverchan",
  "uid": "12345",
  "sendkey": "SCTxxx"
}
```

ServerChan supports Markdown, but its card is plainer than PushPlus/WxPusher. The iOS Shortcuts integration is for **sending** a push from a Shortcut; it does not make the notification card prettier.

### Bark (native iOS — best-looking on iPhone)

1. Install the Bark app on your iPhone.
2. Copy the device key from the app.
3. Config:

```json
{
  "type": "bark",
  "key": "YOUR_DEVICE_KEY",
  "server": "https://api.day.app"
}
```

Bark delivers a native iOS notification; you can also self-host the Bark server.

### ntfy (no signup)

1. Install the ntfy app on iOS/Android.
2. Subscribe to a hard-to-guess topic, e.g. `tpp-7f3a9c2e`.
3. Config:

```json
{
  "type": "ntfy",
  "server": "https://ntfy.sh",
  "topic": "tpp-7f3a9c2e"
}
```

### Telegram

```json
{
  "type": "telegram",
  "bot_token": "123456:ABC...",
  "chat_id": "123456789"
}
```

### Email / SMTP

```json
{
  "type": "email",
  "smtp_host": "smtp.example.com",
  "smtp_port": 465,
  "smtp_ssl": true,
  "username": "you@example.com",
  "password": "app-password",
  "from": "you@example.com",
  "to": ["you@example.com"]
}
```

### Generic webhook

```json
{
  "type": "webhook",
  "url": "https://example.com/hook",
  "headers": {"Authorization": "Bearer ..."}
}
```

The webhook receives JSON:

```json
{
  "title": "《示例电影》新增 IMAX 场次",
  "content": "## ... (Markdown) ...",
  "html": "<h3>...</h3>...",
  "plain": "plain text",
  "link": "https://m.taopiaopiao.com/..."
}
```

### Which one should I use?

| Provider | Where it appears | Look | Setup |
|---|---|---|---|
| PushPlus | WeChat public account | Good Markdown card | Very easy |
| WxPusher | WeChat service account | Good Markdown/HTML card | Easy, needs app + UID |
| ServerChan | WeChat service account | Plain Markdown card | Easiest |
| Bark | iOS Notification Center | Native, best on iPhone | Easy |
| ntfy | ntfy app | Native | No signup |
| Telegram | Telegram chat | Very flexible HTML | Bot + chat ID |

Start with **PushPlus**. If you prefer a native iPhone notification, use **Bark**. If you want the cleanest WeChat card, try **WxPusher**.

---

## Config reference

```json
{
  "city": {"name": "上海", "code": "310100", "lat": 31.2304, "lng": 121.4737},
  "state_file": "data/state.json",
  "interval_seconds": 1800,
  "jitter_seconds": 0,
  "align_to_clock": true,
  "upcoming_refresh_minutes": 60,
  "date_window_days": 60,
  "platform": 2,
  "timezone": "Asia/Shanghai",
  "log_level": "INFO",
  "web": {"host": "0.0.0.0", "port": 8787, "username": "admin", "password": ""},
  "watches": [
    {
      "id": "example-imax",
      "movie": {"name": "示例电影", "id": "123456"},
      "cinemas": [
        {"id": "99999", "name": "示例 IMAX 影院"}
      ],
      "notify_on": ["new_screening"],
      "format_filter": ["IMAX"],
      "only_sellable": true,
      "enabled": true
    }
  ],
  "notify": {
    "providers": [
      {"type": "pushplus", "token": "YOUR_TOKEN"}
    ]
  }
}
```

### `city`

- `name`: display name.
- `code`: TaoPiaoPiao city code. Examples: Beijing `110100`, Shanghai `310100`, Hangzhou `330100`, Guangzhou `440100`, Shenzhen `440300`.
- `lat` / `lng`: city-center coordinates, used by `find-cinema`.

### `watches[]`

The array may be empty. The watcher idles quietly until you add a watch, and you can delete the last watch from the web UI.

- `id`: any stable name. Changing it starts a new baseline.
- `movie.name`: exact title, or a distinctive substring.
- `movie.id`: TaoPiaoPiao `showId` / `showid`. Strongly recommended; it avoids title ambiguity between a film and a similarly named sequel.
- `movie.poster`: optional cached poster URL, filled automatically when you add a watch from the **即将上映** tab. It lets the card show a poster before the first scan. Leave it out if you are editing the config by hand.
- `cinemas`: list of `{id, name}`. Only used by **new screening** alerts. If empty, `new_screening` falls back to city-level schedule-count changes; **on-sale** alerts always use the city movie list.
- `notify_on`: any of:
  - `movie_on_sale` — fire when the film goes from no schedules to on sale. **City-wide only:** ignores `cinemas`, `format_filter`, `time_after`, `time_before`, and `only_sellable`.
  - `new_screening` — fire when a new matching schedule ID appears at a watched cinema. With no cinemas, this falls back to city-level count growth and the schedule-level filters do not apply.
- `format_filter`: optional list of substrings matched against `showVersion + hallName`, case-insensitive. `["IMAX"]` matches “原版 IMAX2D” and “10号IMAX4K激光”. Empty list means all formats. Only applied to `new_screening` schedules at selected cinemas; ignored by `movie_on_sale`.
- `time_after` / `time_before`: optional `HH:MM` filter on the show start time. `time_before` is exclusive. Only applied to `new_screening` schedules at selected cinemas.
- `only_sellable`: default `true`; ignores closed/zero-seat schedules. Only applied to `new_screening` schedules at selected cinemas.
- `enabled`: default `true`.

> In the web form, cinema/format/time/sellable controls are disabled unless **新增场次** is selected. Format/time/sellable also require at least one cinema. The watch card shows the effective scope: “全城” when those filters are not active.

### Global settings

- `interval_seconds`: default 1800 (30 minutes), minimum 60. 30 minutes is a safe default; do not hammer the gateway.
- `jitter_seconds`: random extra delay each cycle; ignored when `align_to_clock` is true.
- `align_to_clock`: default `true`. Scans at local wall-clock slots (`00:00`, `00:30`, `01:00`…) instead of “30 minutes after the previous scan”. Set to `false` to use `interval_seconds + jitter_seconds` after each cycle.
- `upcoming_refresh_minutes`: default 60. How often the background watcher refreshes `data/upcoming_cache.json`. Set to `0` to refresh only when you click **刷新** in the web UI. Page visits always read the cache.
- `date_window_days`: ignore schedules further out than this (default 60).
- `platform`: TaoPiaoPiao H5 platform id; default `2`.
- `timezone`: default `Asia/Shanghai`.
- `state_file`: where the baseline lives. Relative paths are relative to `config.json`.
- `hidden_upcoming`: movie IDs hidden in the web UI’s 即将上映 tab. The UI manages this list; you normally do not need to edit it by hand.

### How the baseline works

- First run (or a change to a watch's movie/cinemas/filters): **baseline only**, no alerts.
- After that, a new schedule ID at a watched cinema is a new screening.
- A film whose `hasSchedule` flips from false to true is “on sale”.
- If a notification fails, state is **not** advanced, so the event is retried next cycle.
- `check` is read-only; use `check --save` to write the baseline, or `check --notify` to send and advance.

---

## Commands

| Command | What it does |
|---|---|
| `python web_server.py --config config.json` | Run the watcher + web UI on port 8787 |
| `run` | Run the watcher headlessly |
| `run --once` | One cycle, then exit |
| `run --no-notify` | Log events and advance state, no push |
| `check` | Print current status and events that would fire; no state write |
| `check --schedules` | Also print the current matching schedules per cinema |
| `check --save` | Save the current baseline |
| `check --notify` | Send events and advance state on success |
| `find-movie "你的电影" --city 310100` | List matching movies with IDs and status |
| `find-cinema "你的影院" --city 310100 --lat 31.2304 --lng 121.4737` | List matching cinemas with IDs |
| `test-notify` | Send a test message through every enabled provider |
| `state` | Print the saved state JSON |

All commands accept `--config path` and `--verbose`.

Do not run `check --save` or a second `run` against the same config/state while the web container is running. The web service is the primary writer; stop the container first if you need to write a baseline from the CLI.

### Finding IDs manually

You can also take them from TaoPiaoPiao URLs:

- Movie: `https://dianying.taobao.com/showDetail.htm?showId=123456` → `123456`
- Mobile: `...?showid=123456` → `123456`
- Cinema: `...?cinemaid=99999` → `99999`

---

## Example notifications

The **预览推送** button in the web UI shows the exact message for each watch. PushPlus / WxPusher / ServerChan render the Markdown as a WeChat card; the first heading becomes the card title.

**New IMAX screening**

```
## 《示例电影》新增 IMAX 场次

- 城市：上海
- 上映：2026-12-20 09:00
- 状态：预售
- 格式：IMAX 2D
- 影院：示例 IMAX 影院
- 12-20 19:00 · IMAX 厅 · 原版 IMAX2D · ¥99.00
- 数据来源：淘票票，仅供参考，请以官方页面为准

[查看详情](https://m.taopiaopiao.com/main/moviemain/pages/show-detail/index.html?showid=123456)
```

**Film on sale**

```
## 《示例待映影片》开始售票

- 城市：上海
- 上映：2026-12-20 09:00
- 状态：预售
- 当前排期：100 场 / 20 家影院
- 数据来源：淘票票，仅供参考，请以官方页面为准

[查看详情](https://m.taopiaopiao.com/main/moviemain/pages/show-detail/index.html?showid=123457)
```

---

## Troubleshooting

### “No new alerts” after starting

Expected. The first cycle is a silent baseline. Run `check` to see the current state, or `check --save` to write the baseline manually.

### The film is not found

Set `movie.id` explicitly. The city list is limited to movies TaoPiaoPiao currently lists for that city; a very early announcement may not be there yet. The watcher will pick it up once it appears (or use the detail endpoint if an ID is set).

### `FAIL_SYS_TRAFFIC_LIMIT` / `RGV587`

You are being rate-limited or flagged by the gateway. The watcher backs off automatically. Do not lower `interval_seconds` below 60; the default 30 minutes is a safe setting. Avoid running many instances against the same IP.

### Push not received

1. Run `test-notify`.
2. Check the provider token/UID.
3. Check `docker logs -f tpp-watcher`.
4. For PushPlus/WxPusher/ServerChan, make sure you have followed the public account / subscribed to the app.

### “State saved” but no message

If all providers fail, the state is deliberately not advanced so the event can be retried. Fix the provider and the next cycle will send it.

### Time zone looks wrong

The default is `Asia/Shanghai`. Docker sets `TZ=Asia/Shanghai`. If you run outside Docker, set `"timezone": "Asia/Shanghai"` in the config or set `TZ`.

---

## Caveats

- This uses TaoPiaoPiao's **unofficial H5 endpoints**. They may change without notice.
- It is read-only and low-frequency by design. It does not buy tickets, lock seats, or bypass anti-bot checks.
- Schedule availability and prices can change; always confirm on the official TaoPiaoPiao page.
- Not affiliated with TaoPiaoPiao or Alibaba.
- The state file contains no credentials, only movie/cinema/schedule IDs.

---

## Project layout

```
tpp-watcher/
├── tpp_watcher.py      # CLI, watch rules, diffing, state
├── tpp_api.py          # TaoPiaoPiao H5 client (signing + token refresh)
├── tpp_mobile.py       # mobile H5 upcoming CMS (320x320 posters, paginated)
├── tpp_showlist.py     # PC show-list fallback parser
├── notifier.py         # PushPlus / WxPusher / ServerChan / Telegram / ntfy / Bark / email / webhook
├── web_server.py       # web UI/API + watcher thread
├── web/index.html      # single-page UI
├── config.example.json # generic template (replace movie/cinema IDs)
├── Dockerfile
├── docker-compose.yml
└── tests/              # offline unit tests
```

Run the tests:

```bash
python -m unittest discover -s tests -v
```
