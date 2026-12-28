# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Repo: https://github.com/pflaumax/status_checker

## The code runs on a Raspberry Pi, not on this machine

The bot lives at `~/personal/status_checker` on a Pi reachable through the SSH
alias `pi` (`pi@192.168.1.100`, key-based, no password). Run anything
that needs real data there:

```bash
ssh pi "command"
ssh pi "cd ~/personal/status_checker && uv run status_checker.py"
```

Locally almost nothing works: every system probe reads Pi-specific paths and
Pi-hole is only reachable from the Pi. See "Runtime target" below.

## Commands

```bash
uv sync                      # install deps into .venv
uv run telegram_bot.py       # run the long-polling bot (foreground)
uv run status_checker.py     # run one cron-style alert pass
uvx ruff check .             # lint (ruff/mypy are not project deps; run via uvx)
uvx mypy .
```

There is no test suite. Verification is done by running the two entrypoints.

Production (via `ssh pi`):

```bash
ssh pi "sudo systemctl restart status-bot"   # the telegram_bot.py service
ssh pi "journalctl -u status-bot -f"
ssh pi "crontab -l"                          # status_checker.py, every 30 min
```

Two deployment details that are easy to trip over:

- **cron does not use `uv`.** It calls `.venv/bin/python3` directly, so a new
  dependency reaches the bot (via `uv run`) before it reaches the cron alerts.
  Run `uv sync` on the Pi after adding one.
- **`Environment=PYTHONUNBUFFERED=1` in the unit is load-bearing.** Every
  diagnostic in this codebase is a `print()`; without that line Python
  block-buffers stdout into journald and `journalctl -f` stays empty until the
  process exits. A backup of the unit sits at `status-bot.service.bak`.

Inspecting Pi-hole directly, which needs no password thanks to `cli_pw`:

```bash
ssh pi "sudo -n pihole api stats/summary"
ssh pi "sudo -n pihole api dns/blocking"
```

## Architecture

Three modules, two entrypoints, one shared library:

- `common.py` — config, all probes (service/website/system/Tailscale), and the HTML message builders. Both entrypoints import from here; put shared logic here.
- `telegram_bot.py` — a hand-rolled `getUpdates` long-poll loop (no bot framework). Dispatches `/status`, `/system`, `/services` to `get_*_message()`. Drops any update whose `chat.id` != `CHAT_ID`, so the bot only serves its owner.
- `status_checker.py` — a *script*, not a module: all logic runs at import time. Designed for cron, one pass per invocation.

### Runtime target is Linux/Raspberry Pi

Every system probe reads Pi-specific paths — `/proc/loadavg`, `/proc/meminfo`, `/sys/class/thermal/thermal_zone0/temp`, `/proc/uptime`, `shutil.disk_usage("/mnt/hdd")` — or shells out to `systemctl` / `tailscale`. Each is wrapped in a broad `try/except` that degrades to `"N/A"` / `None` / `False`. On a macOS dev machine nearly every value is empty, so local runs cannot validate stat output; only message formatting and the Telegram round-trip are testable locally, by stubbing `requests`.

### Pi-hole (v6 REST API)

Pi-hole v6 replaced the v5 `api.php?…&auth=<token>` scheme entirely. There is **no API token**: `POST /api/auth` with `{"password": …}` returns `session.sid`, which every later call passes as an `X-FTL-SID` header.

**`PIHOLE_PASSWORD` is optional and its absence means "integration off", not
"integration broken".** `PIHOLE_ENABLED` gates the `/status` row, the `/pihole`
panel, and the whole cron block. Without this an existing deployment that pulls
the code before editing `.env` would authenticate as `""` and alert a permanent
false outage. Keep any new Pi-hole code behind that flag.

Three more things this constrains:

- **Sessions are a limited resource.** `webserver.api.max_sessions` is 16 and sessions live 30 minutes. `_pihole_session()` is a context manager that always `DELETE`s the session in a `finally`; a missed logout would lock the admin panel out after a few cron runs. Never call `/api/auth` outside that context manager.
- **The web port is not 80.** This install serves on `8080` (`webserver.port` in `/etc/pihole/pihole.toml`), so `PIHOLE_URL` must carry the port. The default is `http://localhost:8080` since the bot runs on the Pi.
- **Pi-hole owns the pause timer.** `POST /api/dns/blocking {"blocking": false, "timer": 600}` re-enables itself after 600s, so nothing about a pause is stored in `.alert_state.json` or in the bot. Do not add timer bookkeeping.

#### The status model

`PiholeStatus` carries one `state` string plus an optional `timer`; `reachable`
and `blocking` are derived properties, so there is a single source of truth.
The state is either something Pi-hole reported — `enabled`, `disabled`,
`failed`, `unknown` (the exact enum from `/api/docs/specs/dns.yaml`) — or one of
ours for "no answer": `auth` (password rejected), `unreachable` (no connection),
`unconfigured` (no password set). Never collapse these back into a bool:
`auth` vs `unreachable` is what makes an alert name the real cause, and treating
anything-not-`enabled` as `disabled` is what once produced false "blocking is
disabled indefinitely" alerts for a `failed` state.

`get_pihole_message()` returns `(text, PiholeStatus)`, and `apply_pihole_blocking()`
returns `(ok, text, status)` after doing the write and the redraw in **one**
session — so a button press costs one login, and the toast can tell the truth
when the write failed.

#### Alerting rules

- A pause with a `timer` is deliberate: no alert, and **no recovery message
  either**. Recovery is gated on `state == "enabled"`, because "disabled with a
  timer" once cleared the alert while filtering was still off.
- `disabled` with `timer: null`, and `failed` / `unknown`, each alert with their
  own wording under key `pihole:blocking`.

#### Authorization

Buttons are checked against `callback_query.from.id` (the presser), not
`message.chat.id`, via `is_owner()`. `TELEGRAM_CHAT_ID` is therefore assumed to
be a **private** chat id; pointing it at a group would disable the buttons for
everyone, which is the intended fail-closed direction given they switch off DNS
filtering network-wide.

### Commands and the Telegram menu

`telegram_bot.py` holds one `COMMANDS` table of `(name, description, handler)`.
It drives the dispatcher *and* is registered with `setMyCommands` on startup, so
the `/` menu cannot drift out of sync with what the bot actually answers — which
it had, `/pihole` having shipped without a menu entry. Adding a command means
adding one row; do not reintroduce an `elif` chain beside it.

`handle_command` strips arguments and the `/command@botname` form used in
groups, so handlers receive no text.

### Docker containers

The media stack runs in Docker, and `get_docker_states()` shells out to
`docker ps -a` (the bot user is in the `docker` group, so no sudo). It returns
`name -> state`, or `None` when the daemon itself did not answer.

That `None` is load-bearing in `status_checker.py`: a dead daemon alerts **once**
under the `docker` key and deliberately leaves every `container:<name>` key
untouched. Marking them recovered would announce "jellyfin is back up!" for
containers whose state is simply unknown. Container keys only change when the
daemon actually answers.

`DOCKER_CONTAINERS` is the watch list (env-overridable, empty disables the
feature via `DOCKER_ENABLED`); containers outside it are surfaced in `/docker`
as "not watched" rather than hidden, so a new service is visible. The default is
`jellyfin`, `qbittorrent`, `joplin-server` and `joplin-db` (the *arr services and
`flaresolverr` were removed on 2026-09-21), so renaming any of
them means editing `_DEFAULT_CONTAINERS` (the Pi's `.env` sets no override).

### Joplin Server

`check_joplin()` GETs `JOPLIN_URL + "/api/ping"` and wants HTTP 200 with
`{"status": "ok"}`. Two things to keep in mind:

- **Off when `JOPLIN_URL` is empty or absent** (`JOPLIN_ENABLED`), the same rule as
  `PIHOLE_PASSWORD`: an existing deployment that pulls this code before its `.env`
  is edited must not report a permanent false outage.
- **`/api/ping` does not touch the database.** A dead `joplin-db` is caught by the
  container check instead (its `restart: unless-stopped` shows up as `restarting`),
  so the two probes cover different failures. The DB data directory is an ext4 loop
  image on the HDD; if `/srv/joplin-pg` is unmounted Postgres fails on purpose.

The probe goes out through Cloudflare (`https://joplin.pflaumax.dev`), so it also
exercises the tunnel hostname rule, not just the local container.

### Root filesystem and file integrity

Added after the SD card silently corrupted 97 package files and part of the
inode table on 2026-09-21 (`reiberry-rbi-backup/docs/incident_2026-09-21_sd_corruption.md`).
Two independent checks, both off unless their `.env` key is set:

- **`ROOTFS_DEVICE`**: every cron pass runs `sudo -n dumpe2fs -h` on it and alerts
  under `rootfs` when the state contains `error` or `FS Error count` > 0. It reads
  only the superblock. As with SMART, an unreadable result is *unavailable*, not
  damage, and does not clear an open alert either.
- **`INTEGRITY_STATE`**: JSON written by `reiberry-rbi-backup/scripts/integrity-check.sh`
  (`dpkg -V`, ~30 min; daily while the SD card is suspect). Alerts under `integrity` when it lists corrupted
  files, when `scan_error` is non-empty (`dpkg -V` aborted, so only part of the
  packages was checked and an empty list proves nothing), when it is missing or
  unparseable, or when it is older than `INTEGRITY_MAX_DAYS`. `scan_error` is
  checked first. Known-legitimate mismatches are filtered by that script's
  `integrity-allowlist.txt`, not here. Before 2026-10-08 the script dropped
  dpkg's errors, and on most nights from 2026-09-26 the scan died halfway on a
  corrupted `.list` file while the bot showed ✅.

### USB clone reminder

The boot clone of the SD card lives on a USB flash drive that is **kept out of
the Pi** and plugged in now and then. `reiberry-rbi-backup/scripts/weekly-clone.sh`
writes an ISO timestamp to `USB_CLONE_STAMP` (`/var/lib/usb-clone/last-ok`) after a
good clone; this repo only reads it. `get_usb_clone_age()` treats a missing or
unparseable file as overdue. The feature is **off when `USB_CLONE_STAMP` is empty
or absent**, like `JOPLIN_URL`, so a pull before the `.env` edit sends no false nag.
An old clone is expected, so the reminder is phrased as one and uses the normal
24h cooldown; its recovery message fires once a fresh clone lands.

`USB_CLONE_DRIVE` (the drive's by-id path) adds the other half: "Clone ready" when
the stamp changes while the drive is in, then one reminder a day until it is out.
The last stamp seen is kept under `usb_clone:stamp`, so a drive that is still waiting
for its Sunday clone stays quiet. The drive must not stay in: the Pi boots from USB
first (`BOOT_ORDER=0xf14`) and the clone is bootable.

### Package updates

`UPDATES_STATE` is the JSON that `reiberry-rbi-backup/scripts/check-updates.sh` writes
on the 28th of each month (`time`, `updates`, `security`, `reboot`, `error`, and since 2026-12-28 `docker` and
`docker_failed`: containers with a newer release, and those that could not be checked). Nothing
installs updates automatically, on purpose. Each check is reported **once**
(`updates:seen` holds its timestamp), in three short lines, because the owner wants a
monthly note rather than a nag. The `updates` key is only for the check itself: failed,
missing, or older than `UPDATES_MAX_DAYS` (35).

### Database dumps and the heartbeat

The dump scripts (`reiberry-rbi-backup/scripts/backup-website-db.sh`,
`joplin-server/scripts/backup.sh`, 04:30-04:40; `sprout` was removed from the Pi on 2026-12-01)
log only to the journal, where a failure reaches nobody. `DUMP_DIRS`
(`name=path` pairs) lists their directories, SD and HDD copies alike, and the
cron pass alerts under `dumps` when the newest file in any of them is older than
`DUMP_MAX_HOURS` (26: a day plus slack) or the directory is empty or unreadable.
An unmounted HDD therefore shows up here too, as "no dump found".

`RESTIC_STATE` is the JSON that `reiberry-rbi-backup/scripts/restic-backup.sh`
writes after each nightly run (`time`, `status`, `error`, `snapshot`,
`missing`). The cron pass alerts under `offsite` when `status` is not `ok`, when
the run is older than `RESTIC_MAX_HOURS`, or when the file is missing or
unparseable. Leave it empty until the backup is set up, or it nags from day one.
The script keeps repository URLs out of `error` (a rest-server URL can carry a
password), so the text is safe to send.

`HEARTBEAT_URL` is pinged after `_save_state()`, as the last line of
`status_checker.py`: a pass that crashes earlier never pings, and an external
dead man's switch (Healthchecks.io, period 30 min) notices the silence even when
the Pi is off. The URL contains the check's secret, so `ping_heartbeat()` prints
only the exception type, never the URL. Both are off when their key is empty.

### Git checkouts vs GitHub

Deploy is `git pull` on the Pi, so a fix made there and never committed lives
only on the SD card, and a push nobody pulled is not running. `get_git_drift()`
walks every repo under `GIT_REPOS_DIR` and reports uncommitted files
(`git --no-optional-locks status`, so the index is never rewritten), commits
ahead of or behind `@{u}`, and a last fetch older than `GIT_FETCH_MAX_DAYS` (3),
which is how a broken fetch (wrong SSH key, see the deploy-key note in
`../CLAUDE.md`) shows up. Only the cron pass fetches, and only when
`.git/FETCH_HEAD` is older than a day: every fetch rewrites that file on the SD
card. `/system` reads what the last fetch left.

The alert key is `git_drift`. It fires only after the drift has lasted
`GIT_DRIFT_GRACE` (6h), tracked under a second key `git_drift:since`, so a
deploy in progress stays quiet. `GIT_DRIFT_IGNORE` lists `repo/path` pairs that
differ on purpose; on the Pi it holds `funko-bot/funko-bot.service`, whose copy
in git is a template. Off when `GIT_REPOS_DIR` is empty or absent.

### Watched LAN devices

Added for a robot vacuum that drops off Wi-Fi every week or two and is only
noticed when someone wants to start a cleaning. `WATCH_DEVICES` (`alias=MAC`
pairs, set only in the Pi's `.env`) lists devices that should query Pi-hole at
least once a day; `device:<alias>` alerts after `WATCH_SILENT_HOURS` (30)
without one. Off unless both `PIHOLE_PASSWORD` and `WATCH_DEVICES` are set.

- **Silence decides, ping only explains.** The vacuum makes one burst of 16-20
  queries a night (02:00-05:00) and none in between, so hours of silence are
  normal; its longest normal gap over a month was 25.4h. The ping runs only
  when an alert is about to go out, to tell "off Wi-Fi" from "on the network
  but not reaching its cloud".
- **Match by MAC, never by IP**: the router hands it a DHCP address with no
  reservation. `network/devices` returns only 10 devices unless `max_devices`
  is passed, which silently hid devices before it was.
- **A Pi-hole that did not answer leaves `device:*` keys alone**, the same rule
  as a dead Docker daemon and `container:*`.
- It only sees devices that resolve through Pi-hole. Clients on the router's
  second subnet use another resolver, and `listeningMode: LOCAL` would refuse
  them anyway.
- Keep real MACs out of the repo; `.env.example` holds a placeholder.

### Fan

`get_fan_status()` reads `fan1_input` (the Active Cooler's tachometer, so real
RPM) and `pwm1` under `/sys/devices/platform/cooling_fan/hwmon/hwmon*`; the
hwmon number is not stable across boots, hence the glob. `None` means no fan
could be read and never alerts. The kernel's `step_wise` governor starts the
fan at 50°C and stops it below 45°C, so 0 RPM is only a fault at
`FAN_ALERT_TEMP` (default 50) or above. A pass landing as the Pi crosses 50°C
can catch a healthy fan still spinning up, so `_fan_stopped_while_hot()` reads
twice, `FAN_RECHECK_SECS` (5s) apart, and alerts only if both reads agree. The
alert shares the `system` state key.

### Drive health (SMART)

`get_smart_status()` shells out to `sudo -n /usr/sbin/smartctl --json`. Both
details matter: raw device access needs sudo (the bot user has NOPASSWD), and
the absolute path is required because the bot's PATH has no `/usr/sbin`.

Two rules keep it honest:

- **Unavailable is not unhealthy.** If smartctl cannot be run, or returns a
  payload with no `smart_status.passed`, `get_smart_status()` reports
  `available=False` and `get_smart_alerts()` returns nothing. Reporting "✅ OK"
  from a payload that carried no verdict is the bug to avoid here.
- smartctl's exit code is a **bitfield**, not a status. Only bits 0-1 mean it
  could not talk to the device; higher bits flag conditions that still come
  with usable output, so never test `returncode != 0`.

`DISKS` (since 2026-12-01) lists every disk as `label=mount|device[|type]`;
`get_disk_reports()` gives one report per disk (mount, free space, SMART) and
`/system` one line each. The type goes to `smartctl -d` (`sat` for the SSD behind
its USB bridge). An empty mount means not mounted on purpose; a configured mount
that is not a mount point alerts. Without `DISKS` the old single `SMART_DEVICE` on
`/mnt/hdd` is used.

`.disk_history.json` (gitignored, written only by the cron pass, `record=True`)
keeps, per disk, the `SMART_FAILURE_COUNTERS` as first seen and 48h of
`Load_Cycle_Count` samples. Only counters **above that baseline** alert: the HDD
1TB Armor arrived with 72 reallocated sectors, which are not shown at all; growth
shows as "N … (+k)" and alerts. To accept
new damage, delete that disk's `baseline` from the file. The parking rate needs
6h of samples; above `LCC_MAX_PER_DAY` (300) it alerts, because APM resets on
power-up and the HDD 2TB MSI parked ~2,400 times a day at APM 128. SSD wear is
`100 -` the normalised `Wear_Leveling_Count`; it alerts at `SSD_WEAR_ALERT` (80).
All disk alerts share the `smart` key. Disk usage moved here from the `system` key. Health shows as a line inside `/system` rather
than its own command — the command list is deliberately kept short.

### Speedtest ledger

Readings are measured on whatever device is on the network being tested and
typed into `/speedtest`; the Pi only stores them. **The bot cannot detect the
network itself** — Telegram relays messages, so it never sees the client's
address. A Mini App talking to the Pi directly could, which is the only reason
that route exists in the plan; do not add fingerprinting to the typed path.

`/speedtest` is one command with three shapes: bare shows the grouped history,
a text argument is a network name to detail, a numeric first argument is a new
reading. `.speedtest_history.jsonl` is append-only, one JSON object per line. `_load_readings()`
skips unparseable lines so a crash mid-write costs one row, not the file. Every
row carries `source` (`manual` today) so readings from different tools are not
silently averaged together later.

Network names are matched case-insensitively against existing ones by
`_canonical_network()`, which is the only guard against `office` and `Office`
becoming two networks.

### Inline keyboards / callback queries

`/pihole` is the only command with buttons, so the bot loop handles `callback_query` updates as well as `message` ones. Two rules when touching this:

- Callback updates carry the chat id at `callback_query.message.chat.id`, **not** `message.chat.id` — the owner check has to be repeated in `handle_callback`, and it matters more there because the buttons switch off DNS filtering for the whole network.
- Always `answerCallbackQuery`, otherwise Telegram leaves a spinner on the button.

`telegram_bot.py` keeps its loop behind `main()` / `if __name__ == "__main__"` so the handlers can be imported and exercised without starting a poll loop.

### Config

`common.py` loads `.env` with `dotenv_values` (not `os.environ`) at import time, and `_require()` raises `ValueError` for a missing `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, or `WEBSITE_URL`. **Importing `common.py` without a populated `.env` fails immediately** — copy `.env.example` first. `CHAT_ID` stays a string and is compared as one.

Thresholds (`TEMP_THRESHOLD`, `FAN_ALERT_TEMP`, `LOAD_THRESHOLD`, `CPU_BUSY_THRESHOLD`, `DISK_THRESHOLD`) and `LAN_IP` are optional env vars with defaults in `common.py`. The CPU alert needs both: a 15-minute load average at or above `LOAD_THRESHOLD` and, in a one-second `/proc/stat` sample, the CPU busy at or above `CPU_BUSY_THRESHOLD` percent (idle and iowait excluded). The load average alone counts tasks waiting on disk I/O, so a long HDD copy looked like an overloaded CPU.

### Messages are HTML

`send_message` posts with `parse_mode: "HTML"`; the builders embed `<b>`/`<i>` tags. Any user- or system-derived text interpolated into a message must be HTML-safe. The README's fenced blocks show the *rendered* Telegram output, not the source strings — update both when changing a message.

### Alert state machine

`status_checker.py` keeps `.alert_state.json` (gitignored): `key -> epoch of last alert`. Keys are `service:<name>`, `container:<name>`, `website`, `joplin`, `rootfs`, `integrity`, `usb_clone`, `updates`, `device:<alias>`, `system`, `tailscale`. Presence of a key means "currently in alert". A problem re-notifies only after `COOLDOWN` (24h); clearing a key sends the ✅ recovery message. Every new check needs both the alert branch and the `_clear_alert` branch, or it will never recover.

### Extending

- New monitored systemd unit: add to `SERVICES` in `common.py` (picked up by both `/status` and the cron alerts automatically).
- New remote-access link: add an `(icon, name, port)` tuple to `TAILSCALE_SERVICES`; `/services` renders LAN and Tailscale sections from the same list.
- New system threshold alert: add the probe in `common.py`, emit a line from `get_system_alerts()` (all system alerts share the single `system` state key).
- New bot command: add the `get_*_message()` builder in `common.py` and one `elif` in `handle_command()`.

## Verification status

The 16 issues found in review of the Pi-hole change are all fixed. Coverage as
it stands:

- 138 assertions across seven scratch harnesses (stubbed Pi-hole, Docker and
  Telegram): bot handlers, Docker states and the command table, the real
  `status_checker.py` run in an isolated temp dir against a fake `common.py`
  for both the Pi-hole and container branches, and the unconfigured path.
- Read paths, `auth` vs `unreachable`, and logout-invalidates-the-session all
  verified against the live Pi-hole v6.4.3 over `ssh pi`.

Exercised end to end on the live Pi-hole on 2026-08-23: a "⏸ 5m" press paused
blocking, the panel redrew with a countdown, Pi-hole re-enabled itself at the
5-minute mark with no involvement from the bot, and a cron pass that landed at
09:20 *during* the pause correctly stayed silent instead of announcing a false
recovery. No errors in the journal across the whole cycle.

There is no test runner in the repo — the harnesses live in the session
scratchpad. Anything worth keeping should be moved into the repo first.
