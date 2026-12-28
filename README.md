# 🫐 Raspberry Pi 5 Status Bot

Telegram bot that monitors services, website, and system health on a Raspberry Pi 5.

## Bot Commands

### `/status` — service health

```
🫐  Raspberry Pi Status
───────────────────
🌐 pflaumax.dev  ✅
🤖 hp-bot  ✅
🤖 funko-bot  ✅
📝 Joplin  ✅
🐳 Containers  ✅ 4/4
🛡 Pi-hole  ✅
───────────────────
⏱ Uptime: 23:24:44
🕐 09:46
```

The Joplin, container and Pi-hole rows only appear when those features are configured.

### `/system` — hardware stats

```
🫐  Raspberry Pi System
───────────────────
🖥 CPU (1/5/15m): 0.00 0.00 0.00
💾 RAM: 2.56G/7.87G
💿 HDD: 253.6G free / 1.82T (86% used)
💿 SSD ✅ 193G free (6%) · 37°C · wear 1%
💿 MSI ✅ 316G free (83%) · 37°C · parks 0/day
💿 ARM ✅ 924G free (1%) · 39°C
💿 HP ✅ not mounted (spare) · 36°C
💽 Root filesystem: ✅ clean
🧬 File integrity: ✅ 2d ago (2026-09-23)
💾 USB clone: ✅ 3d ago (2026-09-21)
🌡 Temp: 59.5°C
🌀 Fan: 3,742 RPM · 49%
───────────────────
⏱ Uptime: 23:24:44
🕐 09:46
```

- Load average over 1min, 5min, 15min — under 4.0 = healthy (Pi 5 has 4 cores)
- RAM: actual usage / total (reads `/proc/meminfo`, excludes cache)
- Disks: one line per entry in `DISKS` (`label=mount|device[|smartctl type]`): free
  space, temperature, SMART failure counters, head parking per day (HDD), wear (SSD: share of its rated
  write endurance used). Without `DISKS` only `/mnt/hdd` with `SMART_DEVICE`
- Temp icon switches to 🔥 above 75°C
- Fan: real RPM from the Active Cooler's tachometer, plus the speed the kernel
  asks for. The kernel keeps the fan off below 50°C (it stops below 45°C once
  running), so `off (below 50°C)` is normal; `❌ stopped` means 0 RPM at or above
  `FAN_ALERT_TEMP`
- Disk health comes from the drive's own SMART log. A failing drive normally
  reports bad sectors for weeks before it stops working, so the line turns to
  ⚠️ with a count long before anything is lost. Needs `smartmontools`; the
  drive is set with `SMART_DEVICE` (empty disables the check).
- Root filesystem: ext4's own error flag on the system disk, read from the
  superblock with `dumpe2fs -h` (cheap, no disk scan). `ROOTFS_DEVICE`
  enables it. On 2026-09-21 the card corrupted files silently and this flag was
  the first thing that noticed
- File integrity: result of the weekly `dpkg -V` scan of every package file
  (`reiberry-rbi-backup/scripts/integrity-check.sh`, daily at 03:00 while the
  SD card is suspect, weekly afterwards). ⚠️ if any file is corrupted, the scan
  did not finish (`dpkg -V` aborted; `scan_error` in the JSON), or the
  last scan is older than `INTEGRITY_MAX_DAYS` (default 10; set 2 for a daily scan). Read from `INTEGRITY_STATE`
- USB clone: when the boot clone on the USB flash drive was last refreshed. The
  drive is kept out of the Pi, so this is a reminder, not an outage: from
  `USB_CLONE_MAX_DAYS` (30) days on the line turns ⚠️ and the cron pass sends one
  reminder a day until a fresh clone. The date is read from `USB_CLONE_STAMP`,
  written by `reiberry-rbi-backup/scripts/weekly-clone.sh`; empty disables it. Use its
  `/dev/disk/by-id/` path, not `/dev/sdX`: the letters swap between boots.
  With `USB_CLONE_DRIVE` set, the cron pass also says when a clone is done and asks
  for the drive once a day while it stays in the Pi
- Updates: packages waiting on the host, how many are security fixes, and whether
  they need a reboot. Read from `UPDATES_STATE`, written on the 28th of each month by
  `reiberry-rbi-backup/scripts/check-updates.sh`, which installs nothing. Empty disables it
- DB dumps: age of the newest file in each `DUMP_DIRS` directory (the nightly
  dumps of the site and Joplin). ⚠️ and one alert a day once any is older
  than `DUMP_MAX_HOURS` (26) or missing. Empty `DUMP_DIRS` disables it
- Off-site backup: the last run of `reiberry-rbi-backup/scripts/restic-backup.sh`,
  read from `RESTIC_STATE`. ⚠️ and one alert a day when the run failed, when it
  is older than `RESTIC_MAX_HOURS` (26), or when no run is recorded. Empty disables it
- Git checkouts: every repo under `GIT_REPOS_DIR` compared with its GitHub
  branch: uncommitted files, commits not pushed, commits not pulled, or a last
  fetch older than 3 days. The cron pass fetches each repo once a day and alerts
  once the drift has lasted 6 hours; `/system` only reads. Files that differ on
  purpose go in `GIT_DRIFT_IGNORE` as `repo/path`. Empty `GIT_REPOS_DIR` disables it

### `/pihole` — DNS filtering

```
🛡  Pi-hole
───────────────────
State: ✅ Blocking
📊 Queries today: 29,929
🚫 Blocked: 2,649 (8.9%)
📜 Blocklist: 93,516 domains
💻 Active clients: 9

Top blocked:
  • mask.icloud.com (687)
  • firebaselogging-pa.googleapis.com (531)
  • _dns.resolver.arpa (144)
  • mask-h2.icloud.com (110)
  • www.googletagmanager.com (84)
───────────────────
🕐 09:46
```

Inline buttons pause blocking for **5 / 10 / 30 minutes**. Pi-hole owns the
timer and re-enables itself — the bot stores no timer state. While paused the
panel shows `▶️ Enable now` instead, and `/status` shows `⏸ 9m 12s` rather
than ❌, so a deliberate pause never looks like an outage.

Only the account in `TELEGRAM_CHAT_ID` can press the buttons; they control DNS
filtering for the whole network. If a press does not go through, the toast says
so rather than claiming success.

Leaving `PIHOLE_PASSWORD` empty switches the whole integration off: no Pi-hole
row in `/status`, no alerts, and `/pihole` just says it is not configured.

### `/docker` — container health

```
🐳  Containers
───────────────────
✅ jellyfin  running
✅ qbittorrent  running
✅ joplin-server  running
✅ joplin-db  running
───────────────────
⏱ Uptime: 23:24:44
🕐 09:46
```

- A container that is present but stopped shows ❌ with its state (`exited`,
  `restarting`, …); one that no longer exists at all shows ❓ `not found`
- Containers running outside the watch list are listed separately, so a new
  service is visible rather than silently unmonitored
- The watch list defaults to the four above and is overridden with
  `DOCKER_CONTAINERS` in `.env` (comma-separated; empty disables the feature)

The bot reaches Docker through `docker ps`, which needs its user in the
`docker` group — already the case for `reiberry`.

### `/speedtest` — speeds by network

Bare, it shows the history grouped by network, fastest first — comparing places
is the point:

```
📈  Speedtest history
───────────────────
Home (1 test)
  669.9 / 552.4 Mbps  6ms
Office (2 tests)
  204.2 / 94.0 Mbps  12ms
Nero Brasov (1 test)
  84.3 / 21.7 Mbps  24ms
```

Run a test in whichever speedtest app you trust, then record it by starting
with the numbers:

```
/speedtest 84.3 21.7 24 Nero Brasov
```

```
📡  Logged
───────────────────
⬇️ 84.3  ⬆️ 21.7 Mbps  ⏱ 24 ms
🛜 Nero Brasov
───────────────────
1st test here · median 84.3 / 21.7
vs Home (670): -87% ▼
🕐 10:03
```

Anything that does not start with a number is read as a network name, so
`/speedtest office` lists that network's readings individually.

Arguments are `<download> <upload> <ping> <network name>`; the name may contain
spaces and `84,3` is accepted alongside `84.3`.

The network name has to be typed. Telegram relays your message, so the bot
never sees the device's address and cannot work out which network you are on.
Names match case-insensitively, so `office` and `Office` stay one network.

History lives in `.speedtest_history.jsonl`, one JSON object per line,
append-only and gitignored. A line damaged by a crash is skipped rather than
taking the file down with it.

### `/services` — remote access links

```
🌐  Remote Services
───────────────────
🔗 Tailscale: ✅ Online (100.64.0.1)

📡 LAN (192.168.1.100):
🎬 Jellyfin:     http://192.168.1.100:8096
⬇️ qBittorrent:  http://192.168.1.100:8090

🌍 Tailscale (100.64.0.1):
🎬 Jellyfin:     http://100.64.0.1:8096
⬇️ qBittorrent:  http://100.64.0.1:8090
───────────────────
💡 Tailscale VPN must be on your device
🕐 18:03
```

- LAN links always shown (work on home network)
- Tailscale section only shown when Tailscale is online
- All links are clickable in Telegram

## Auto Alerts (cron)

`status_checker.py` runs on a schedule and sends alerts when:

- A service (`hp-bot`, `funko-bot`, `syncthing@reiberry`) is down
- `pflaumax.dev` is not responding
- CPU temperature ≥ 85°C (Pi 5 throttle point)
- The fan reads 0 RPM while the CPU is at `FAN_ALERT_TEMP` (50°C) or above, twice, 5 seconds apart
- CPU load average (15m) ≥ 4.0 (all 4 cores saturated)
- A disk in `DISKS` is not mounted, ≥ 90% full, fails SMART, gains failure
  counters beyond what it had when first seen, runs ≥ 55°C, parks its heads more
  than `LCC_MAX_PER_DAY` (300) times a day, or an SSD is ≥ `SSD_WEAR_ALERT` (80%) worn
- Tailscale is offline
- A watched Docker container is not running, or the Docker daemon itself is unreachable
- The SD card filesystem reports ext4 errors (checked every pass)
- The integrity scan found corrupted package files, did not finish (the alert carries dpkg's error), or has not run for `INTEGRITY_MAX_DAYS`
- The USB clone is older than 30 days (a daily reminder to plug in the flash drive)
- A USB clone has just finished, or the flash drive is still in the Pi a day later
- Package updates are waiting or a container has a newer release (one short message each per monthly check), or the check failed or has not run for `UPDATES_MAX_DAYS` (35)
- Joplin Server does not answer `/api/ping` (needs `JOPLIN_URL`; separate from its containers)
- The drive reports bad sectors, cable errors, a failed self-assessment, or runs hot
- Pi-hole is not responding, or rejects the password (reported as separate causes)
- Pi-hole blocking is disabled **indefinitely**, or reports a `failed` / `unknown` state
- A device in `WATCH_DEVICES` has made no DNS query through Pi-hole for `WATCH_SILENT_HOURS` (30h); a ping tells "off Wi-Fi" from "on the network but not reaching its cloud"

A timed pause is deliberate, so it is neither alerted nor reported as a recovery —
the "blocking is back on" message waits until filtering is genuinely on again.

Alerts use a **24-hour cooldown** — you get one notification when an issue starts, a reminder every 24h if it persists, and a ✅ recovery message when it clears. State is stored in `.alert_state.json`.

Example alert:

```
🚨 Critical Raspberry Pi state!

🔥 Critical temperature: 86.2°C
⚠️ CPU overloaded for 15m+! (Load: 4.7, CPU busy 93%)

🕐 18:03
```

A watched device going quiet:

```
🔌 vacuum has dropped off the network

No DNS query for 30h (last one Oct 14 05:08).
No answer to ping at 192.168.1.50: it is probably off Wi-Fi.

Check the router's Wireless Log before restarting it.
🕐 11:30
```

### Cron setup

On the Raspberry Pi:

```bash
crontab -e
```

What is actually installed — every 30 minutes (lowered from 10 on 2026-09-12 to cut SD
writes), calling the venv interpreter directly rather than going through `uv`:

```
*/30 * * * * /home/reiberry/personal/status_checker/.venv/bin/python3 /home/reiberry/personal/status_checker/status_checker.py
```

Since cron bypasses `uv`, new dependencies only reach it after a `uv sync`.

## Setup

```bash
cp .env.example .env
# fill in TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, WEBSITE_URL, PIHOLE_PASSWORD
# optional: JOPLIN_URL (public Joplin Server address; empty disables its check)
# optional: WATCH_DEVICES (alias=MAC pairs to alert on when they go quiet in Pi-hole)
uv sync
```

### Pi-hole credentials

Pi-hole v6 dropped the v5 API token — the REST API authenticates with a
password and hands back a session id. Rather than putting the admin password in
`.env`, create a dedicated one in the admin panel:

**Settings → Web interface / API → Configure app password** → generate → paste
into `PIHOLE_PASSWORD`.

An app password can be revoked on its own without changing the password you log
in with. `PIHOLE_URL` must include the web port — this install serves the
interface on `8080`, not `80`. Leave `PIHOLE_PASSWORD` empty to disable the
Pi-hole features entirely.

## Files

- `common.py` — shared config, checks, system stats, and message helpers
- `.speedtest_history.jsonl` — append-only speedtest ledger (gitignored)
- `telegram_bot.py` — long-running bot; its `COMMANDS` table is the single
  source of truth for both the command dispatcher and the `/` menu registered
  with Telegram at startup, so a new command cannot ship without appearing in
  the menu
- `status_checker.py` — cron script, alerts on service/system/Tailscale issues

## Raspberry Pi Service Commands

```bash
sudo systemctl restart status-bot
sudo systemctl status status-bot
journalctl -u status-bot -f
```

The unit sets `Environment=PYTHONUNBUFFERED=1`. Without it Python block-buffers
stdout into journald, and since every diagnostic here is a `print()`
(`Pi-hole auth failed`, `Callback failed`, …), `journalctl -f` would show
nothing until the process exited. Keep that line if the unit is ever rewritten.

## External Monitoring (UptimeRobot)

If the Raspberry Pi itself goes down, all local services go down with it.

Use [UptimeRobot](https://dashboard.uptimerobot.com/monitors) to monitor `pflaumax.dev` from outside — you'll get an email alert if the server becomes unreachable.
