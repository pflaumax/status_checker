import html
import json
import math
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import requests
from dotenv import dotenv_values

ENV_PATH = Path(__file__).parent / ".env"
config: dict[str, str | None] = dotenv_values(ENV_PATH)


def _require(key: str) -> str:
    val = config.get(key)
    if not val:
        raise ValueError(f"Missing env var: {key}")
    return val


BOT_TOKEN = _require("TELEGRAM_BOT_TOKEN")
CHAT_ID = _require("TELEGRAM_CHAT_ID")
WEBSITE_URL = _require("WEBSITE_URL")
LAN_IP = config.get("LAN_IP", "192.168.1.100")
SERVICES: list[str] = ["hp-bot", "funko-bot", "syncthing@reiberry"]

PIHOLE_URL = (config.get("PIHOLE_URL") or "http://localhost:8080").rstrip("/")
PIHOLE_PASSWORD = config.get("PIHOLE_PASSWORD") or ""

PIHOLE_ENABLED = bool(PIHOLE_PASSWORD)
PAUSE_MINUTES: list[int] = [5, 10, 30]

# Containers that are expected to be running. Override with a comma-separated
# DOCKER_CONTAINERS; set it empty to drop container monitoring entirely.
_DEFAULT_CONTAINERS = "jellyfin,qbittorrent,joplin-server,joplin-db"
_containers_cfg = config.get("DOCKER_CONTAINERS")
if _containers_cfg is None:
    _containers_cfg = _DEFAULT_CONTAINERS
DOCKER_CONTAINERS: list[str] = [
    c.strip() for c in _containers_cfg.split(",") if c.strip()
]
DOCKER_ENABLED = bool(DOCKER_CONTAINERS)

# Public URL of Joplin Server (behind the Cloudflare Tunnel). Empty or absent
# switches the check off, so pulling this code before editing .env cannot
# raise a false outage.
JOPLIN_URL = (config.get("JOPLIN_URL") or "").rstrip("/")
JOPLIN_ENABLED = bool(JOPLIN_URL)

# LAN devices that should talk to Pi-hole at least once a day, as alias=MAC
# pairs: WATCH_DEVICES=vacuum=00:aa:bb:cc:dd:ee. Pi-hole's network table maps
# the MAC to its last DNS query, so a new DHCP address does not matter. The
# robot vacuum this was written for makes one burst of queries a night and
# none in between (its longest normal gap over a month was 25.4h), hence a
# threshold well over a day. Needs Pi-hole; empty or absent switches it off.
WATCH_DEVICES: dict[str, str] = {
    alias.strip(): mac.strip().lower()
    for alias, _, mac in (
        pair.partition("=") for pair in (config.get("WATCH_DEVICES") or "").split(",")
    )
    if alias.strip() and mac.strip()
}
WATCH_SILENT_HOURS = float(config.get("WATCH_SILENT_HOURS", "30") or 30)
WATCH_ENABLED = PIHOLE_ENABLED and bool(WATCH_DEVICES)

# smartctl needs raw device access, hence sudo, and an absolute path because the
# bot's PATH has no /usr/sbin. Devices are /dev/disk/by-id/ paths: sdX letters
# swap between boots.
SMART_BIN = config.get("SMART_BIN") or "/usr/sbin/smartctl"
SMART_TEMP_THRESHOLD = float(config.get("SMART_TEMP_THRESHOLD", "55") or 55)


class Disk(NamedTuple):
    label: str
    mount: str  # empty: the disk is not mounted on purpose
    device: str  # empty: no SMART
    dev_type: str  # smartctl -d, e.g. "sat" behind a USB bridge; empty: autodetect


def _parse_disks(raw: str) -> list[Disk]:
    """DISKS: label=mount|device[|type] entries, comma-separated."""
    disks = []
    for item in raw.split(","):
        label, sep, rest = item.partition("=")
        if not sep or not label.strip():
            continue
        parts = [x.strip() for x in rest.split("|")] + ["", ""]
        disks.append(Disk(label.strip(), parts[0], parts[1], parts[2]))
    return disks


# Every disk the Pi should have. Without DISKS the bot watches what it watched
# before 2026-12: /mnt/hdd, with SMART from SMART_DEVICE.
SMART_DEVICE = config.get("SMART_DEVICE", "/dev/sdb") or ""
DISKS: list[Disk] = _parse_disks(config.get("DISKS") or "") or [
    Disk("HDD", "/mnt/hdd", SMART_DEVICE, "")
]

# Counters that should stay at zero for the life of a healthy drive. A drive
# on its way out fills these in weeks before it stops working, which is the
# whole reason for watching them.
SMART_FAILURE_COUNTERS = {
    "Reallocated_Sector_Ct": "reallocated sectors",
    "Current_Pending_Sector": "sectors pending reallocation",
    "Offline_Uncorrectable": "uncorrectable sectors",
    "UDMA_CRC_Error_Count": "cable/CRC errors",
}

TAILSCALE_SERVICES: list[tuple[str, str, int]] = [
    ("🎬", "Jellyfin", 8096),
    ("⬇️", "qBittorrent", 8090),
]


def set_bot_commands(commands: list[tuple[str, str]]) -> None:
    """Register the /-menu shown in Telegram clients."""
    _telegram(
        "setMyCommands",
        {"commands": [{"command": c, "description": d} for c, d in commands]},
    )


def is_owner(telegram_id: Any) -> bool:
    """The bot serves exactly one chat; buttons toggle network-wide DNS."""
    return str(telegram_id) == CHAT_ID


def redact(error: object) -> str:
    """requests puts the full URL, bot token included, into its error text."""
    return str(error).replace(BOT_TOKEN, "<token>")


def _telegram(method: str, payload: dict[str, Any]) -> None:
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
            json=payload,
            timeout=15,
        )
        if r.status_code == 400 and "message is not modified" in r.text:
            return  # redrew a panel that had not changed; nothing to report
        r.raise_for_status()
    except Exception as e:
        print(f"Telegram {method} failed: {redact(e)}")


def send_message(text: str, reply_markup: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    _telegram("sendMessage", payload)


def edit_message(
    message_id: int, text: str, reply_markup: dict[str, Any] | None = None
) -> None:
    payload: dict[str, Any] = {
        "chat_id": CHAT_ID,
        "message_id": message_id,
        "text": text,
        "parse_mode": "HTML",
    }
    payload["reply_markup"] = reply_markup or {"inline_keyboard": []}
    _telegram("editMessageText", payload)


def answer_callback(callback_id: str, text: str = "") -> None:
    _telegram("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})


def check_service(name: str) -> bool:
    try:
        result = subprocess.run(
            ["systemctl", "is-active", name],
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception as e:
        print(f"Service check for {name} failed: {e}")
        return False
    return result.stdout.strip() == "active"


def check_website() -> bool:
    try:
        r = requests.get(WEBSITE_URL, timeout=10)
        return r.status_code == 200
    except Exception:
        return False


def check_joplin() -> bool:
    # /api/ping does not touch the database. A dead joplin-db shows up in the
    # container check instead, so the two probes cover different failures.
    try:
        r = requests.get(f"{JOPLIN_URL}/api/ping", timeout=10)
        return r.status_code == 200 and r.json().get("status") == "ok"
    except Exception:
        return False


def _footer() -> str:
    return f"⏱ Uptime: {_get_uptime()}\n🕐 {datetime.now().strftime('%H:%M')}"


def _get_tailscale_ip() -> str | None:
    try:
        result = subprocess.run(
            ["tailscale", "ip", "-4"], capture_output=True, text=True
        )
        ip = result.stdout.strip()
        return ip if ip.startswith("100.") else None
    except Exception:
        return None


def _service_links(ip: str) -> str:
    return "\n".join(
        f"{icon} <b>{name}:</b> http://{ip}:{port}"
        for icon, name, port in TAILSCALE_SERVICES
    )


def get_services_message() -> str:
    ip = _get_tailscale_ip()
    lines = ["<b>🌐  Remote Services</b>", "───────────────────"]
    if ip:
        lines.append(f"🔗 Tailscale: ✅ Online ({ip})\n")
    else:
        lines.append("🔗 Tailscale: ❌ Offline\n")
    lines.append(f"<b>📡 LAN ({LAN_IP}):</b>")
    lines.append(_service_links(LAN_IP))
    if ip:
        lines.append(f"\n<b>🌍 Tailscale ({ip}):</b>")
        lines.append(_service_links(ip))
    lines.append("───────────────────")
    if ip:
        lines.append("<i>💡 Tailscale VPN must be on your device</i>")
    lines.append(f"🕐 {datetime.now().strftime('%H:%M')}")
    return "\n".join(lines)


PIHOLE_TIMEOUT = 5  # loopback: keeps a hung FTL from stalling the bot loop

PIHOLE_STATES = ("enabled", "disabled", "failed", "unknown")
_UNREACHABLE_STATES = ("auth", "unreachable", "unconfigured")


def get_docker_states() -> dict[str, str] | None:
    """Map container name -> state ("running", "exited", ...)."""
    try:
        r = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except Exception as e:
        print(f"docker ps failed: {e}")
        return None
    if r.returncode != 0:
        print(f"docker ps failed: {r.stderr.strip()}")
        return None
    states: dict[str, str] = {}
    for line in r.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) == 2:
            states[parts[0]] = parts[1]
    return states


def _docker_short() -> str:
    states = get_docker_states()
    if states is None:
        return "❌ no daemon"
    running = sum(1 for n in DOCKER_CONTAINERS if states.get(n) == "running")
    total = len(DOCKER_CONTAINERS)
    return f"{'✅' if running == total else '❌'} {running}/{total}"


def get_docker_message() -> str:
    lines = ["<b>🐳  Containers</b>", "───────────────────"]
    states = get_docker_states()
    if states is None:
        lines.append("❌ <b>Docker is not responding</b>")
    else:
        for name in DOCKER_CONTAINERS:
            state = states.get(name)
            icon = "✅" if state == "running" else ("❓" if state is None else "❌")
            lines.append(
                f"{icon} {html.escape(name)}  <i>{html.escape(state or 'not found')}</i>"
            )
        extra = sorted(n for n in states if n not in DOCKER_CONTAINERS)
        if extra:
            lines.append(f"\n<i>Not watched: {html.escape(', '.join(extra))}</i>")
    lines.append("───────────────────")
    lines.append(_footer())
    return "\n".join(lines)


class PiholeStatus(NamedTuple):
    state: str  # a PIHOLE_STATES value, or one of _UNREACHABLE_STATES
    timer: int | None = None  # seconds left of a temporary pause

    @property
    def reachable(self) -> bool:
        return self.state not in _UNREACHABLE_STATES

    @property
    def blocking(self) -> bool:
        return self.state == "enabled"


class _Session(NamedTuple):
    sid: str | None
    problem: str | None  # "auth" or "unreachable" whenever sid is None


@contextmanager
def _pihole_session() -> Iterator[_Session]:
    """Open a Pi-hole v6 API session and always release it."""
    sid: str | None = None
    problem: str | None = None
    try:
        r = requests.post(
            f"{PIHOLE_URL}/api/auth",
            json={"password": PIHOLE_PASSWORD},
            timeout=PIHOLE_TIMEOUT,
        )
        if r.status_code in (400, 401):
            problem = "auth"
        else:
            r.raise_for_status()
            sid = r.json().get("session", {}).get("sid")
            problem = None if sid else "auth"
    except Exception as e:
        print(f"Pi-hole auth failed: {e}")
        problem = "unreachable"
    try:
        yield _Session(sid, problem)
    finally:
        if sid:
            try:
                requests.delete(
                    f"{PIHOLE_URL}/api/auth",
                    headers={"X-FTL-SID": sid},
                    timeout=PIHOLE_TIMEOUT,
                )
            except Exception:
                pass


def _pihole_get(
    sid: str, path: str, params: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    try:
        r = requests.get(
            f"{PIHOLE_URL}/api/{path}",
            headers={"X-FTL-SID": sid},
            params=params,
            timeout=PIHOLE_TIMEOUT,
        )
        r.raise_for_status()
        return r.json()
    except Exception as e:
        print(f"Pi-hole GET {path} failed: {e}")
        return None


def _as_status(data: dict[str, Any] | None) -> PiholeStatus:
    """Map a /dns/blocking payload to a status. A missing payload means the
    session was fine but this one call was not, which is unknown, not down."""
    if data is None:
        return PiholeStatus("unknown")
    state = data.get("blocking")
    timer = data.get("timer")
    return PiholeStatus(
        state if state in PIHOLE_STATES else "unknown",
        int(timer) if isinstance(timer, (int, float)) and timer is not True else None,
    )


def get_pihole_status() -> PiholeStatus:
    if not PIHOLE_ENABLED:
        return PiholeStatus("unconfigured")
    with _pihole_session() as session:
        if session.sid is None:
            return PiholeStatus(session.problem or "unreachable")
        return _as_status(_pihole_get(session.sid, "dns/blocking"))


def _fmt_remaining(secs: int) -> str:
    h, rem = divmod(max(secs, 0), 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    return f"{m}m {s:02d}s" if m else f"{s}s"


_STATE_TEXT = {
    "enabled": "✅ Blocking",
    "failed": "⚠️ Pi-hole reports: failed",
    "unknown": "⚠️ Unknown state",
    "auth": "🔑 Password rejected",
    "unreachable": "❌ Unreachable",
    "unconfigured": "➖ Not configured",
}
_STATE_SHORT = {
    "enabled": "✅",
    "failed": "⚠️ failed",
    "unknown": "⚠️",
    "auth": "🔑 auth",
    "unreachable": "❌",
    "unconfigured": "➖",
}


def _pihole_state_text(st: PiholeStatus) -> str:
    if st.state == "disabled":
        if st.timer is not None:
            return f"⏸ Paused ({_fmt_remaining(st.timer)} left)"
        return "⏸ Disabled"
    return _STATE_TEXT.get(st.state, "⚠️ Unknown state")


def _pihole_short(st: PiholeStatus) -> str:
    if st.state == "disabled":
        return f"⏸ {_fmt_remaining(st.timer)}" if st.timer is not None else "⏸ off"
    return _STATE_SHORT.get(st.state, "⚠️")


def get_pihole_keyboard(st: PiholeStatus) -> dict[str, Any] | None:
    if not st.reachable:
        return None
    if not st.blocking:
        return {
            "inline_keyboard": [
                [{"text": "▶️ Enable now", "callback_data": "ph:resume"}]
            ]
        }
    return {
        "inline_keyboard": [
            [
                {"text": f"⏸ {m}m", "callback_data": f"ph:pause:{m * 60}"}
                for m in PAUSE_MINUTES
            ]
        ]
    }


def _num(value: Any) -> str | None:
    """Thousands-separated, or None if Pi-hole sent something unexpected."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return f"{value:,}"


def _pihole_panel(session: _Session) -> tuple[str, PiholeStatus]:
    """Render the /pihole panel using an already-open session."""
    lines = ["<b>🛡  Pi-hole</b>", "───────────────────"]
    if session.sid is None:
        st = PiholeStatus(session.problem or "unreachable")
        summary = top = None
    else:
        st = _as_status(_pihole_get(session.sid, "dns/blocking"))
        summary = _pihole_get(session.sid, "stats/summary")
        top = _pihole_get(
            session.sid, "stats/top_domains", {"blocked": "true", "count": 5}
        )

    lines.append(f"<b>State:</b> {_pihole_state_text(st)}")

    # Every section is optional: Pi-hole may answer with a key present but null.
    if summary:
        q = summary.get("queries") or {}
        total = _num(q.get("total"))
        if total:
            lines.append(f"📊 <b>Queries today:</b> {total}")
        blocked = _num(q.get("blocked"))
        if blocked:
            pct = q.get("percent_blocked")
            pct_str = f" ({pct:.1f}%)" if isinstance(pct, (int, float)) else ""
            lines.append(f"🚫 <b>Blocked:</b> {blocked}{pct_str}")
        gravity = _num((summary.get("gravity") or {}).get("domains_being_blocked"))
        if gravity:
            lines.append(f"📜 <b>Blocklist:</b> {gravity} domains")
        active = _num((summary.get("clients") or {}).get("active"))
        if active:
            lines.append(f"💻 <b>Active clients:</b> {active}")

    domains = (top or {}).get("domains") or []
    if domains:
        lines.append("\n<b>Top blocked:</b>")
        for d in domains:
            name = html.escape(str((d or {}).get("domain", "?")))
            lines.append(f"  • {name} ({_num((d or {}).get('count')) or '?'})")

    lines.append("───────────────────")
    lines.append(f"🕐 {datetime.now().strftime('%H:%M')}")
    return "\n".join(lines), st


def _unconfigured_panel() -> str:
    return (
        "<b>🛡  Pi-hole</b>\n───────────────────\n"
        "➖ Not configured — set <b>PIHOLE_PASSWORD</b> in <code>.env</code>\n"
        "───────────────────\n"
        f"🕐 {datetime.now().strftime('%H:%M')}"
    )


def get_pihole_message() -> tuple[str, PiholeStatus]:
    """Build the /pihole panel. Returns the status too, so the caller can pick
    the right keyboard without paying for a second login."""
    if not PIHOLE_ENABLED:
        return _unconfigured_panel(), PiholeStatus("unconfigured")
    with _pihole_session() as session:
        return _pihole_panel(session)


def apply_pihole_blocking(
    enabled: bool, seconds: int | None = None
) -> tuple[bool, str, PiholeStatus]:
    """Toggle blocking and redraw the panel inside the same session."""
    if not PIHOLE_ENABLED:
        return False, _unconfigured_panel(), PiholeStatus("unconfigured")
    with _pihole_session() as session:
        ok = False
        if session.sid:
            try:
                r = requests.post(
                    f"{PIHOLE_URL}/api/dns/blocking",
                    json={"blocking": enabled, "timer": seconds},
                    headers={"X-FTL-SID": session.sid},
                    timeout=PIHOLE_TIMEOUT,
                )
                r.raise_for_status()
                ok = True
            except Exception as e:
                print(f"Pi-hole blocking change failed: {e}")
        text, st = _pihole_panel(session)
        return ok, text, st


class DeviceSeen(NamedTuple):
    last_query: float | None  # epoch; None when Pi-hole has never seen the MAC
    ip: str | None  # the IPv4 address Pi-hole saw it on most recently


def get_watched_devices() -> dict[str, DeviceSeen] | None:
    """alias -> last DNS activity, from Pi-hole's network table. None when
    Pi-hole did not answer, which says nothing about the devices themselves."""
    with _pihole_session() as session:
        if session.sid is None:
            return None
        # Without max_devices the endpoint returns only the first 10 devices.
        data = _pihole_get(session.sid, "network/devices", {"max_devices": 1000})
    if data is None:
        return None
    by_mac = {
        str(d.get("hwaddr") or "").lower(): d
        for d in data.get("devices") or []
        if isinstance(d, dict)
    }
    seen: dict[str, DeviceSeen] = {}
    for alias, mac in WATCH_DEVICES.items():
        device = by_mac.get(mac) or {}
        last = device.get("lastQuery")
        ips = [
            i for i in device.get("ips") or []
            if isinstance(i, dict) and "." in str(i.get("ip") or "")
        ]
        ips.sort(key=lambda i: i.get("lastSeen") or 0)
        seen[alias] = DeviceSeen(
            float(last) if isinstance(last, (int, float)) and last > 0 else None,
            str(ips[-1]["ip"]) if ips else None,
        )
    return seen


def device_is_silent(seen: DeviceSeen) -> bool:
    if seen.last_query is None:
        return True
    return time.time() - seen.last_query >= WATCH_SILENT_HOURS * 3600


def ping(ip: str) -> bool:
    try:
        r = subprocess.run(
            ["ping", "-c", "3", "-W", "2", "-q", ip],
            capture_output=True,
            check=False,
            timeout=15,
        )
    except Exception as e:
        print(f"ping {ip} failed: {e}")
        return False
    return r.returncode == 0


def get_status_message() -> str:
    lines = ["<b>🫐  Raspberry Pi Status</b>", "───────────────────"]
    site_icon = "✅" if check_website() else "❌"
    lines.append(f"🌐 pflaumax.dev  {site_icon}")
    for s in SERVICES:
        icon = "✅" if check_service(s) else "❌"
        lines.append(f"🤖 {s}  {icon}")
    if JOPLIN_ENABLED:
        icon = "✅" if check_joplin() else "❌"
        lines.append(f"📝 Joplin  {icon}")
    if DOCKER_ENABLED:
        lines.append(f"🐳 Containers  {_docker_short()}")
    if PIHOLE_ENABLED:
        lines.append(f"🛡 Pi-hole  {_pihole_short(get_pihole_status())}")
    lines.append("───────────────────")
    lines.append(_footer())
    return "\n".join(lines)


def _get_cpu_load() -> str:
    try:
        with open("/proc/loadavg") as f:
            parts = f.read().split()[:3]
            return f"{parts[0]} {parts[1]} {parts[2]}"
    except Exception:
        return "N/A"


def _parse_meminfo() -> dict[str, int]:
    info = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                try:
                    parts = line.split()
                    info[parts[0].rstrip(":")] = int(parts[1])
                except (IndexError, ValueError):
                    continue
    except Exception:
        pass
    return info


def _fmt_gb(kb: int) -> str:
    return f"{kb / 1024 / 1024:.2f}G"


def _fmt_bytes(b: float) -> str:
    gb = b / 1024**3
    return f"{gb / 1024:.2f}T" if gb >= 1000 else f"{gb:.0f}G"


def _get_cpu_temp() -> float | None:
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000.0
    except Exception:
        return None


# The Pi 5 Active Cooler has a tachometer, so fan1_input is the real RPM, not
# the requested speed. The hwmon number can change between boots, hence the glob.
FAN_HWMON_GLOB = "hwmon/hwmon*"
FAN_DEVICE = Path("/sys/devices/platform/cooling_fan")
# The kernel starts the fan at 50°C and stops it below 45°C (5°C hysteresis), so
# a still fan at or above this temperature means the fan or its cable is dead.
FAN_ALERT_TEMP = float(config.get("FAN_ALERT_TEMP", "50") or 50)
FAN_RECHECK_SECS = 5


class FanStatus(NamedTuple):
    rpm: int
    pwm_pct: int  # speed the kernel asks for, 0-100


def get_fan_status() -> FanStatus | None:
    """None when there is no fan to read, which is not the same as a stopped fan."""
    try:
        hwmon = next(FAN_DEVICE.glob(FAN_HWMON_GLOB))
        rpm = int((hwmon / "fan1_input").read_text().strip())
        pwm = int((hwmon / "pwm1").read_text().strip())
        return FanStatus(rpm, round(pwm / 255 * 100))
    except Exception:
        return None


def _fan_stopped_while_hot() -> tuple[float, FanStatus] | None:
    """(temp, fan) when the fan stands still at FAN_ALERT_TEMP or above.

    The kernel polls the temperature about once a second and the fan needs a
    moment to spin up, so a pass that lands right as the Pi crosses 50°C can
    read 0 RPM from a healthy fan. One re-read a few seconds later rules that out.
    """
    for attempt in range(2):
        if attempt:
            time.sleep(FAN_RECHECK_SECS)
        temp = _get_cpu_temp()
        fan = get_fan_status()
        if temp is None or fan is None or temp < FAN_ALERT_TEMP or fan.rpm > 0:
            return None
    return temp, fan


def _fan_line(temp: float | None) -> str:
    fan = get_fan_status()
    if fan is None:
        return "🌀 <b>Fan:</b> N/A"
    if fan.rpm > 0:
        return f"🌀 <b>Fan:</b> {fan.rpm:,} RPM · {fan.pwm_pct}%"
    if temp is not None and temp >= FAN_ALERT_TEMP:
        return f"🌀 <b>Fan:</b> ❌ stopped at {temp:.1f}°C"
    return f"🌀 <b>Fan:</b> off (below {FAN_ALERT_TEMP:.0f}°C)"


def _get_uptime() -> str:
    try:
        with open("/proc/uptime") as f:
            secs = int(float(f.read().split()[0]))
        days, rem = divmod(secs, 86400)
        h, rem = divmod(rem, 3600)
        m, s = divmod(rem, 60)
        return (
            f"{days} days, {h:02d}:{m:02d}:{s:02d}"
            if days
            else f"{h:02d}:{m:02d}:{s:02d}"
        )
    except Exception:
        return "N/A"


def get_system_message() -> str:
    mem = _parse_meminfo()
    temp = _get_cpu_temp()
    temp_str = f"{temp:.1f}°C" if temp is not None else "N/A"
    temp_icon = "🔥" if temp is not None and temp > 75 else "🌡"

    lines = [
        "<b>🫐  Raspberry Pi System</b>",
        "───────────────────",
        f"🖥 <b>CPU (1/5/15m):</b> {_get_cpu_load()}",
    ]

    if mem:
        total = mem.get("MemTotal", 0)
        used = total - mem.get("MemAvailable", 0)
        lines.append(f"💾 <b>RAM:</b> {_fmt_gb(used)}/{_fmt_gb(total)}")

    lines.extend(_disk_line(r) for r in get_disk_reports())
    if ROOTFS_ENABLED:
        lines.append(_rootfs_line(get_rootfs_status()))
    if INTEGRITY_ENABLED:
        lines.append(_integrity_line(get_integrity_status()))
    if USB_CLONE_ENABLED:
        lines.append(_usb_clone_line())
    if UPDATES_ENABLED:
        lines.append(_updates_line(get_update_status()))
    if DUMPS_ENABLED:
        lines.append(_dumps_line(get_dump_ages()))
    if RESTIC_ENABLED:
        lines.append(_backup_line(get_backup_status()))
    if GIT_DRIFT_ENABLED:
        lines.append(_git_drift_line(get_git_drift()))
    lines.append(f"{temp_icon} <b>Temp:</b> {temp_str}")
    lines.append(_fan_line(temp))
    lines.append("───────────────────")
    lines.append(_footer())

    return "\n".join(lines)


TEMP_THRESHOLD = float(config.get("TEMP_THRESHOLD", "85.0"))
LOAD_THRESHOLD = float(config.get("LOAD_THRESHOLD", "4.0"))
CPU_BUSY_THRESHOLD = float(config.get("CPU_BUSY_THRESHOLD", "70") or 70)
DISK_THRESHOLD = float(config.get("DISK_THRESHOLD", "90.0"))


def _cpu_busy_percent(interval: float = 1.0) -> float | None:
    """Share of CPU time spent working over `interval` seconds, all cores together.

    Idle and iowait both count as not busy: iowait is a CPU with nothing to run
    while it waits for a disk, which the load average counts as load anyway.
    """

    def sample() -> tuple[int, int]:
        with open("/proc/stat") as f:
            # cpu  user nice system idle iowait irq softirq steal
            fields = [int(v) for v in f.readline().split()[1:9]]
        return sum(fields) - fields[3] - fields[4], sum(fields)

    try:
        busy_1, total_1 = sample()
        time.sleep(interval)
        busy_2, total_2 = sample()
    except (OSError, ValueError, IndexError):
        return None
    if total_2 <= total_1:
        return None
    return 100 * (busy_2 - busy_1) / (total_2 - total_1)


def get_system_alerts() -> list[str]:
    alerts = []
    temp = _get_cpu_temp()
    if temp is not None and temp >= TEMP_THRESHOLD:
        alerts.append(f"🔥 <b>Critical temperature:</b> {temp:.1f}°C")
    stopped = _fan_stopped_while_hot()
    if stopped is not None:
        hot, _ = stopped
        alerts.append(f"🌀 <b>Fan stopped!</b> 0 RPM at {hot:.1f}°C")
    load_str = _get_cpu_load()
    if load_str != "N/A":
        load_15m = float(load_str.split()[2])
        if load_15m >= LOAD_THRESHOLD:
            # Linux counts tasks waiting on disk I/O in the load average, so a long
            # copy to an HDD reads as load 4-5 while the CPU is mostly idle (Time
            # Machine's first backup, 2026-12-01: load 4.5 at 45% iowait). Alert only
            # when the CPU itself is busy. PSI (/proc/pressure/cpu) would tell the
            # two apart directly, but the Pi kernel has it disabled.
            busy = _cpu_busy_percent()
            if busy is None or busy >= CPU_BUSY_THRESHOLD:
                shown = f"Load: {load_15m}"
                if busy is not None:
                    shown += f", CPU busy {busy:.0f}%"
                alerts.append(f"⚠️ <b>CPU overloaded for 15m+!</b> ({shown})")
    return alerts


# --- Speedtest ledger ---------------------------------------------------
# Readings are taken on whatever device is on the network being measured and
# typed in here; Telegram relays the message, so the bot never sees the
# client's address and cannot identify the network on its own.

SPEEDTEST_FILE = Path(__file__).parent / ".speedtest_history.jsonl"
SPEEDTEST_MAX_MBPS = 100_000.0


class Reading(NamedTuple):
    ts: str
    download: float
    upload: float
    ping: float
    network: str
    source: str


def _load_readings() -> list[Reading]:
    """Read the ledger, skipping any line a crash left half-written."""
    readings: list[Reading] = []
    damaged = 0
    try:
        text = SPEEDTEST_FILE.read_text()
    except FileNotFoundError:
        return readings
    except Exception as e:
        print(f"Speedtest history unreadable: {e}")
        return readings
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            readings.append(
                Reading(
                    str(d["ts"]),
                    float(d["download_mbps"]),
                    float(d["upload_mbps"]),
                    float(d["ping_ms"]),
                    str(d["network"]),
                    str(d.get("source", "manual")),
                )
            )
        except Exception:
            damaged += 1
    if damaged:
        print(f"Speedtest history: skipped {damaged} unreadable line(s)")
    return readings


def _append_reading(r: Reading) -> bool:
    try:
        with SPEEDTEST_FILE.open("a") as f:
            f.write(
                json.dumps(
                    {
                        "ts": r.ts,
                        "download_mbps": r.download,
                        "upload_mbps": r.upload,
                        "ping_ms": r.ping,
                        "network": r.network,
                        "source": r.source,
                    }
                )
                + "\n"
            )
        return True
    except Exception as e:
        print(f"Could not append speedtest reading: {e}")
        return False


def _looks_numeric(token: str) -> bool:
    """Whether the user meant a measurement here, valid or not.

    Kept separate from _parse_speed so that -5 routes to "that is not a valid
    speed" rather than being mistaken for the name of a network.
    """
    try:
        float(token.replace(",", "."))
    except ValueError:
        return False
    return True


def _parse_speed(token: str) -> float | None:
    """Accept 84.3 and 84,3 alike; reject anything not a sane speed."""
    if not _looks_numeric(token):
        return None
    value = float(token.replace(",", "."))
    if math.isnan(value) or value < 0 or value > SPEEDTEST_MAX_MBPS:
        return None
    return value


def _canonical_network(name: str, known: list[str]) -> str:
    """Reuse an existing spelling so 'office' and 'Office' stay one network."""
    for existing in known:
        if existing.casefold() == name.casefold():
            return existing
    return name


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


def _by_network(readings: list[Reading]) -> dict[str, list[Reading]]:
    grouped: dict[str, list[Reading]] = {}
    for r in readings:
        grouped.setdefault(r.network, []).append(r)
    return grouped


def _ordinal(n: int) -> str:
    if 11 <= n % 100 <= 13:
        return f"{n}th"
    return f"{n}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th') }"


_SPEEDTEST_USAGE = (
    "<i>Log a reading:</i>  "
    "<code>/speedtest &lt;down&gt; &lt;up&gt; &lt;ping&gt; &lt;network&gt;</code>\n"
    "<i>One network:</i>  <code>/speedtest office</code>"
)


def get_speedtest_message(args: str) -> str:
    """One command, three shapes.

    Bare  -> the history, grouped by network.
    Text  -> that network in detail.
    Number-first -> a new reading to log.
    """
    tokens = args.split()
    if not tokens:
        return _speedhistory("")
    if not _looks_numeric(tokens[0]):
        return _speedhistory(args)

    if len(tokens) < 4:
        return (
            "⚠️ Need download, upload, ping and a network name.\n\n" + _SPEEDTEST_USAGE
        )

    down, up, ping = (_parse_speed(t) for t in tokens[:3])
    if down is None or up is None or ping is None:
        return (
            f"⚠️ Download, upload and ping must be numbers between 0 and "
            f"{SPEEDTEST_MAX_MBPS:,.0f}.\n\n" + _SPEEDTEST_USAGE
        )

    readings = _load_readings()
    grouped = _by_network(readings)
    network = _canonical_network(" ".join(tokens[3:]), sorted(grouped))

    reading = Reading(
        datetime.now().isoformat(timespec="seconds"), down, up, ping, network, "manual"
    )
    if not _append_reading(reading):
        return "⚠️ Could not write to the history file — nothing was saved."

    same = [*grouped.get(network, []), reading]
    lines = [
        "<b>📡  Logged</b>",
        "───────────────────",
        f"⬇️ <b>{down:.1f}</b>  ⬆️ <b>{up:.1f}</b> Mbps  ⏱ <b>{ping:.0f}</b> ms",
        f"🛜 <b>{html.escape(network)}</b>",
        "───────────────────",
    ]
    lines.append(
        f"{_ordinal(len(same))} test here · median "
        f"{_median([r.download for r in same]):.1f} / "
        f"{_median([r.upload for r in same]):.1f}"
    )

    # Context only means something once there is another network to compare to.
    others = {n: rs for n, rs in grouped.items() if n != network}
    if others:
        best = max(others, key=lambda n: _median([r.download for r in others[n]]))
        best_median = _median([r.download for r in others[best]])
        if best_median > 0:
            delta = (down - best_median) / best_median * 100
            arrow = "▲" if delta >= 0 else "▼"
            lines.append(
                f"vs {html.escape(best)} ({best_median:.0f}): {delta:+.0f}% {arrow}"
            )

    lines.append(f"🕐 {datetime.now().strftime('%H:%M')}")
    return "\n".join(lines)


def _speedhistory(args: str) -> str:
    readings = _load_readings()
    if not readings:
        return (
            "<b>📡  Speedtest</b>\n"
            "───────────────────\n"
            "Nothing logged yet.\n\n" + _SPEEDTEST_USAGE
        )

    grouped = _by_network(readings)
    wanted = args.strip()

    if wanted:
        network = _canonical_network(wanted, sorted(grouped))
        rows = grouped.get(network)
        if not rows:
            return (
                f"⚠️ No readings for <b>{html.escape(wanted)}</b>.\n\n"
                "<b>Networks so far:</b>\n"
                + "\n".join(f"  • {html.escape(n)}" for n in sorted(grouped))
                + "\n\n"
                + _SPEEDTEST_USAGE
            )
        lines = [
            f"<b>📈  {html.escape(network)}</b>",
            "───────────────────",
        ]
        for r in sorted(rows, key=lambda r: r.ts, reverse=True)[:10]:
            stamp = r.ts[5:16].replace("T", " ")
            lines.append(
                f"<code>{stamp}</code>  {r.download:.1f} / {r.upload:.1f}"
                f"  <i>{r.ping:.0f}ms</i>"
            )
        lines.append("───────────────────")
        lines.append(
            f"{len(rows)} tests · median "
            f"{_median([r.download for r in rows]):.1f} / "
            f"{_median([r.upload for r in rows]):.1f}"
        )
        return "\n".join(lines)

    # Grouped overview, fastest network first — comparing places is the point.
    lines = ["<b>📈  Speedtest history</b>", "───────────────────"]
    order = sorted(
        grouped, key=lambda n: _median([r.download for r in grouped[n]]), reverse=True
    )
    for network in order:
        rows = grouped[network]
        lines.append(
            f"<b>{html.escape(network)}</b> <i>({len(rows)} "
            f"{'test' if len(rows) == 1 else 'tests'})</i>"
        )
        lines.append(
            f"  {_median([r.download for r in rows]):.1f} / "
            f"{_median([r.upload for r in rows]):.1f} Mbps"
            f"  <i>{_median([r.ping for r in rows]):.0f}ms</i>"
        )
    lines.append("───────────────────")
    lines.append(_SPEEDTEST_USAGE)
    return "\n".join(lines)


# --- Disks: space, SMART, head parking, SSD wear --------------------------
# Every entry in DISKS gets one line in /system and its own alerts.


class SmartStatus(NamedTuple):
    available: bool
    passed: bool | None  # the drive's own overall self-assessment
    temp_c: float | None
    hours: int | None
    counters: dict[str, int]  # attribute name -> raw value
    load_cycles: int | None = None  # head load/unload count, HDDs only
    wear_pct: int | None = None  # SSD: 100 - normalised Wear_Leveling_Count
    written_tb: float | None = None  # SSD: Total_LBAs_Written, 512-byte units


_SMART_UNAVAILABLE = SmartStatus(False, None, None, None, {})


def get_smart_status(device: str, dev_type: str = "") -> SmartStatus:
    """Read the drive's own health log. Unavailable is not the same as unwell."""
    if not device:
        return _SMART_UNAVAILABLE
    # -n standby leaves a sleeping drive asleep. Without it this check would
    # spin the disk up on every cron run, wearing out the drive it protects.
    cmd = ["sudo", "-n", SMART_BIN, "--json", "-H", "-A", "-n", "standby"]
    if dev_type:
        cmd += ["-d", dev_type]
    try:
        r = subprocess.run(cmd + [device], capture_output=True, text=True, check=False, timeout=30)
        data = json.loads(r.stdout) if r.stdout.strip() else {}
        # A sleeping drive reports nothing, and that is the desired outcome
        # here, so it must not be logged or treated as a failure.
        messages = " ".join(
            str(m.get("string", ""))
            for m in (data.get("smartctl") or {}).get("messages") or []
        ).upper()
        if "STANDBY" in messages or "LOW-POWER" in messages:
            return _SMART_UNAVAILABLE
        # smartctl uses its exit code as a bitfield; bits 0-1 mean it could not
        # talk to the device at all, anything above that still yields output.
        if r.returncode & 0b11:
            print(f"smartctl could not read {device}: {r.stderr.strip()}")
            return _SMART_UNAVAILABLE
    except Exception as e:
        print(f"smartctl failed on {device}: {e}")
        return _SMART_UNAVAILABLE

    # No self-assessment means we learned nothing, which must not read as "OK".
    passed = (data.get("smart_status") or {}).get("passed")
    if not isinstance(passed, bool):
        print(f"smartctl returned no health verdict for {device}")
        return _SMART_UNAVAILABLE

    counters: dict[str, int] = {}
    load_cycles = wear_pct = written_tb = None
    for attr in (data.get("ata_smart_attributes") or {}).get("table") or []:
        name = attr.get("name")
        raw = (attr.get("raw") or {}).get("value")
        if name in SMART_FAILURE_COUNTERS and isinstance(raw, int):
            counters[name] = raw
        elif name == "Load_Cycle_Count" and isinstance(raw, int):
            load_cycles = raw
        elif name == "Wear_Leveling_Count" and isinstance(attr.get("value"), int):
            wear_pct = max(0, 100 - attr["value"])
        elif name == "Total_LBAs_Written" and isinstance(raw, int):
            written_tb = raw * 512 / 1e12

    return SmartStatus(
        True,
        passed,
        (data.get("temperature") or {}).get("current"),
        (data.get("power_on_time") or {}).get("hours"),
        counters,
        load_cycles,
        wear_pct,
        written_tb,
    )


# Head parking: a 2.5" HDD is rated for ~600,000 load/unload cycles. With APM 128
# the HDD 2TB MSI parked ~2,400 times a day (2026-12-01) until APM 254 stopped it;
# APM resets on power-up, so a growing count means the udev rule did not apply.
LCC_MAX_PER_DAY = float(config.get("LCC_MAX_PER_DAY", "300") or 300)
LCC_MIN_SPAN_H = 6  # shorter windows give a noisy rate
LCC_KEEP_H = 48
SSD_WEAR_ALERT = int(config.get("SSD_WEAR_ALERT", "80") or 80)

# Per disk: SMART failure counters as first seen (a used disk can arrive with
# old damage, the HDD 1TB Armor came with 72 reallocated sectors) and recent
# Load_Cycle_Count samples. Only the cron pass writes it.
DISK_HISTORY_FILE = Path(__file__).parent / ".disk_history.json"


def _load_disk_history() -> dict[str, Any]:
    try:
        data = json.loads(DISK_HISTORY_FILE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_disk_history(history: dict[str, Any]) -> None:
    tmp = DISK_HISTORY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(history))
    tmp.replace(DISK_HISTORY_FILE)


class DiskReport(NamedTuple):
    disk: Disk
    mounted: bool | None  # None: no mount expected
    usage: tuple[int, int, int] | None  # total, used, free
    smart: SmartStatus
    known: dict[str, int]  # counters accepted when the disk was first seen
    lcc_per_day: float | None


def get_disk_reports(record: bool = False) -> list[DiskReport]:
    """One report per entry in DISKS. record=True (cron) updates the history."""
    import os
    import shutil

    history = _load_disk_history()
    now = time.time()
    reports = []
    for d in DISKS:
        mounted = os.path.ismount(d.mount) if d.mount else None
        usage = None
        if mounted:
            try:
                usage = tuple(shutil.disk_usage(d.mount))
            except OSError:
                usage = None
        smart = get_smart_status(d.device, d.dev_type)
        h = history.setdefault(d.label, {})
        known = h.setdefault("baseline", {})
        samples = h.setdefault("lcc", [])
        if smart.available:
            for name, value in smart.counters.items():
                known.setdefault(name, value)
            if record and smart.load_cycles is not None:
                samples.append([now, smart.load_cycles])
        samples[:] = [x for x in samples if now - x[0] <= LCC_KEEP_H * 3600]
        rate = None
        if len(samples) >= 2 and samples[-1][0] - samples[0][0] >= LCC_MIN_SPAN_H * 3600:
            span = samples[-1][0] - samples[0][0]
            rate = (samples[-1][1] - samples[0][1]) / span * 86400
        reports.append(DiskReport(d, mounted, usage, smart, dict(known), rate))
    if record:
        try:
            _save_disk_history(history)
        except OSError as e:
            print(f"Could not save disk history: {e}")
    return reports


def _new_damage(r: DiskReport) -> list[tuple[str, int, int]]:
    """(counter, now, accepted) for every failure counter above its baseline."""
    return [
        (name, r.smart.counters[name], r.known.get(name, 0))
        for name in SMART_FAILURE_COUNTERS
        if r.smart.counters.get(name, 0) > r.known.get(name, 0)
    ]


def get_disk_alerts(record: bool = False) -> list[str]:
    """Problems worth waking someone for. Empty when every disk is fine."""
    alerts = []
    for r in get_disk_reports(record):
        name = html.escape(r.disk.label)
        if r.mounted is False:
            alerts.append(f"💿 <b>{name}</b>: {html.escape(r.disk.mount)} is not mounted")
        if r.usage:
            pct = r.usage[1] / r.usage[0] * 100
            if pct >= DISK_THRESHOLD:
                alerts.append(f"💿 <b>{name} almost full!</b> {pct:.0f}% used")
        s = r.smart
        if not s.available:
            continue  # unreadable SMART is not evidence of a failing drive
        if s.passed is False:
            alerts.append(f"🚨 <b>{name}: self-assessment FAILED</b> — replace it")
        for counter, now_v, was in _new_damage(r):
            label = SMART_FAILURE_COUNTERS[counter]
            alerts.append(f"💿 <b>{name}: {now_v} {label}</b> (was {was})")
        if s.temp_c is not None and s.temp_c >= SMART_TEMP_THRESHOLD:
            alerts.append(f"🌡 <b>{name} at {s.temp_c:.0f}°C</b>")
        if r.lcc_per_day is not None and r.lcc_per_day > LCC_MAX_PER_DAY:
            alerts.append(
                f"🅿️ <b>{name} parks its heads {r.lcc_per_day:.0f} times a day</b>"
                " — check APM (smartctl -g apm)"
            )
        if s.wear_pct is not None and s.wear_pct >= SSD_WEAR_ALERT:
            alerts.append(f"💽 <b>{name} is {s.wear_pct}% worn</b>")
    return alerts


def _disk_line(r: DiskReport) -> str:
    d, s = r.disk, r.smart
    parts = []
    problem = False
    if r.mounted is None:
        parts.append("not mounted (spare)")
    elif not r.mounted:
        parts.append(f"⚠️ {html.escape(d.mount)} not mounted")
        problem = True
    elif r.usage:
        total, used, free = r.usage
        pct = used / total * 100
        parts.append(f"{_fmt_bytes(free)} free ({pct:.0f}%)")
        problem |= pct >= DISK_THRESHOLD
    if s.available:
        if s.temp_c is not None:
            parts.append(f"{s.temp_c:.0f}°C")
        if s.passed is False:
            parts.append("SMART FAILED")
            problem = True
        new = {c for c, _, _ in _new_damage(r)}
        for counter, label in SMART_FAILURE_COUNTERS.items():
            value = s.counters.get(counter, 0)
            # Damage the disk already had when first seen is not news; only growth is.
            if value and counter in new:
                parts.append(f"{value} {label} (+{value - r.known.get(counter, 0)})")
                problem = True
        if s.wear_pct is not None:
            parts.append(f"wear {s.wear_pct}%")
        if r.lcc_per_day is not None:
            parts.append(f"parks {r.lcc_per_day:.0f}/day")
            problem |= r.lcc_per_day > LCC_MAX_PER_DAY
    elif d.device:
        parts.append("SMART n/a")
    icon = "⚠️" if problem else "✅"
    return f"💿 <b>{html.escape(d.label)}</b> {icon} " + " · ".join(parts)


# The USB flash drive holding the boot clone lives in a drawer, not in the Pi.
# weekly-clone.sh (reiberry-rbi-backup) writes an ISO timestamp here after every
# successful clone; the bot only reads it. Empty or absent disables the
# feature, so pulling this code before editing .env cannot send a false nag.
USB_CLONE_STAMP = config.get("USB_CLONE_STAMP") or ""
USB_CLONE_MAX_DAYS = int(config.get("USB_CLONE_MAX_DAYS", "30") or 30)
USB_CLONE_ENABLED = bool(USB_CLONE_STAMP)
# /dev/disk/by-id path of that drive. With it the bot can say when a clone is done
# and the drive can come out. Empty or absent disables only that part.
USB_CLONE_DRIVE = config.get("USB_CLONE_DRIVE") or ""


def usb_drive_present() -> bool:
    return bool(USB_CLONE_DRIVE) and Path(USB_CLONE_DRIVE).exists()


def get_usb_clone_stamp() -> str:
    """The raw stamp, to tell one clone from the next; "" if there is none."""
    try:
        return Path(USB_CLONE_STAMP).read_text().strip()
    except Exception:
        return ""


def get_usb_clone_age() -> tuple[int, str] | None:
    """(whole days since the last good clone, its date), or None if unknown."""
    try:
        stamp = datetime.fromisoformat(Path(USB_CLONE_STAMP).read_text().strip())
    except Exception:
        return None
    now = datetime.now(stamp.tzinfo)
    return (now - stamp).days, stamp.strftime("%Y-%m-%d")


def usb_clone_overdue() -> bool:
    age = get_usb_clone_age()
    return age is None or age[0] >= USB_CLONE_MAX_DAYS


def _usb_clone_line() -> str:
    age = get_usb_clone_age()
    if age is None:
        return "💾 <b>USB clone:</b> ⚠️ no successful clone recorded"
    days, date = age
    when = "today" if days == 0 else f"{days}d ago"
    if days >= USB_CLONE_MAX_DAYS:
        return f"💾 <b>USB clone:</b> ⚠️ {when} ({date}) — plug in the flash drive"
    inserted = " · drive is in the Pi" if usb_drive_present() else ""
    return f"💾 <b>USB clone:</b> ✅ {when} ({date}){inserted}"


# Written monthly by reiberry-rbi-backup/scripts/check-updates.sh, which refreshes
# the package lists and simulates an upgrade. Nothing here installs anything.
# Empty or absent disables it.
UPDATES_STATE = config.get("UPDATES_STATE") or ""
UPDATES_MAX_DAYS = int(config.get("UPDATES_MAX_DAYS", "35") or 35)
UPDATES_ENABLED = bool(UPDATES_STATE)


class UpdateStatus(NamedTuple):
    time: str  # raw timestamp of the check, to report each check once
    days: int
    updates: int
    security: int
    reboot: bool
    error: str
    docker: list[str]  # "joplin-server 3.8.1": containers with a newer release
    docker_failed: list[str]  # containers whose version could not be checked


def get_update_status() -> UpdateStatus | None:
    """The last monthly update check, or None if it never ran or is unreadable."""
    try:
        data = json.loads(Path(UPDATES_STATE).read_text())
        when = datetime.strptime(data["time"], "%Y-%m-%dT%H:%M:%S%z")
        return UpdateStatus(
            data["time"],
            (datetime.now(when.tzinfo) - when).days,
            int(data["updates"]),
            int(data["security"]),
            bool(data["reboot"]),
            str(data.get("error") or ""),
            [f"{c['name']} {c['latest']}" for c in data.get("docker") or []],
            [str(name) for name in data.get("docker_failed") or []],
        )
    except Exception:
        return None


def updates_problem(status: UpdateStatus | None) -> str | None:
    """Why the check itself needs attention; pending updates are not a problem."""
    if status is None:
        return "no update check recorded"
    if status.error:
        return status.error
    if status.days >= UPDATES_MAX_DAYS:
        return f"last update check was {status.days} days ago"
    return None


def _updates_line(status: UpdateStatus | None) -> str:
    problem = updates_problem(status)
    if status is None or problem:
        return f"📦 <b>Updates:</b> ⚠️ {html.escape(problem or '')}"
    when = "today" if status.days == 0 else f"{status.days}d ago"
    if status.updates:
        reboot = " · reboot" if status.reboot else ""
        line = f"📦 <b>Updates:</b> {status.updates} · {status.security} security{reboot} ({when})"
    else:
        line = f"📦 <b>Updates:</b> ✅ none ({when})"
    docker = _docker_updates_text(status)
    return f"{line}\n{docker}" if docker else line


def _docker_updates_text(status: UpdateStatus) -> str:
    """One or two short lines for /system and the monthly message, empty when all is current."""
    lines = []
    if status.docker:
        lines.append(f"🐳 <b>New versions:</b> {html.escape(', '.join(status.docker))}")
    if status.docker_failed:
        lines.append(f"🐳 <b>Not checked:</b> {html.escape(', '.join(status.docker_failed))}")
    return "\n".join(lines)


# The root filesystem (the SD card until 2026-11-30, the SSD since). On 2026-09-21
# the SD card corrupted file data
# and part of the inode table silently: no I/O errors, only ext4 noticing bad
# checksums once the files were read. dumpe2fs -h reads just the superblock, so
# checking its error flag every cron pass is cheap and catches that the moment
# ext4 records it. Empty or absent disables the check (like JOPLIN_URL).
ROOTFS_DEVICE = config.get("ROOTFS_DEVICE") or ""
ROOTFS_ENABLED = bool(ROOTFS_DEVICE)
DUMPE2FS_BIN = config.get("DUMPE2FS_BIN") or "/usr/sbin/dumpe2fs"

# Written weekly by reiberry-rbi-backup/scripts/integrity-check.sh (dpkg -V of
# every package file). The bot only reads it. Empty or absent disables it.
INTEGRITY_STATE = config.get("INTEGRITY_STATE") or ""
INTEGRITY_MAX_DAYS = int(config.get("INTEGRITY_MAX_DAYS", "10") or 10)
INTEGRITY_ENABLED = bool(INTEGRITY_STATE)


class RootfsStatus(NamedTuple):
    available: bool
    state: str  # "clean", "clean with errors", ...
    errors: int  # ext4's own error counter; 0 when the line is absent


def get_rootfs_status() -> RootfsStatus:
    """Read ext4's superblock. Unavailable is not the same as damaged."""
    if not ROOTFS_ENABLED:
        return RootfsStatus(False, "", 0)
    try:
        r = subprocess.run(
            ["sudo", "-n", DUMPE2FS_BIN, "-h", ROOTFS_DEVICE],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except Exception as e:
        print(f"dumpe2fs failed: {e}")
        return RootfsStatus(False, "", 0)
    state, errors = "", 0
    for line in r.stdout.splitlines():
        if line.startswith("Filesystem state:"):
            state = line.split(":", 1)[1].strip()
        elif line.startswith("FS Error count:"):
            try:
                errors = int(line.split(":", 1)[1])
            except ValueError:
                pass
    if not state:
        print(f"dumpe2fs returned no state for {ROOTFS_DEVICE}: {r.stderr.strip()}")
        return RootfsStatus(False, "", 0)
    return RootfsStatus(True, state, errors)


def rootfs_has_errors(status: RootfsStatus) -> bool:
    return status.available and ("error" in status.state or status.errors > 0)


def _rootfs_line(status: RootfsStatus) -> str:
    if not status.available:
        return "💽 <b>Root filesystem:</b> unavailable"
    if rootfs_has_errors(status):
        return (
            f"💽 <b>Root filesystem:</b> ⚠️ {html.escape(status.state)}"
            f" · {status.errors} ext4 errors"
        )
    return f"💽 <b>Root filesystem:</b> ✅ {html.escape(status.state)}"


class IntegrityStatus(NamedTuple):
    days: int  # since the last scan finished
    date: str
    mismatches: list[str]  # package files whose content no longer matches
    error: str  # why dpkg -V stopped before the last package; "" when it finished


def get_integrity_status() -> IntegrityStatus | None:
    """The last weekly dpkg -V scan, or None if it never ran or is unreadable."""
    try:
        data = json.loads(Path(INTEGRITY_STATE).read_text())
        when = datetime.strptime(data["time"], "%Y-%m-%dT%H:%M:%S%z")
        mismatches = [str(p) for p in data.get("mismatches") or []]
        error = str(data.get("scan_error") or "")
    except Exception:
        return None
    days = (datetime.now(when.tzinfo) - when).days
    return IntegrityStatus(days, when.strftime("%Y-%m-%d"), mismatches, error)


def integrity_problem(status: IntegrityStatus | None) -> str | None:
    """Why the integrity scan needs attention, or None when it is fine."""
    if status is None:
        return "no integrity scan recorded"
    # An aborted scan checked only part of the packages, so an empty
    # mismatch list from it proves nothing (seen 2026-10: dpkg -V died on a
    # corrupted .list file on most nights and the scan still read as clean).
    if status.error:
        return "integrity scan did not finish"
    if status.mismatches:
        return f"{len(status.mismatches)} corrupted package files"
    if status.days >= INTEGRITY_MAX_DAYS:
        return f"last integrity scan was {status.days} days ago"
    return None


def _integrity_line(status: IntegrityStatus | None) -> str:
    problem = integrity_problem(status)
    if status is None:
        return f"🧬 <b>File integrity:</b> ⚠️ {problem}"
    when = "today" if status.days == 0 else f"{status.days}d ago"
    if problem:
        return f"🧬 <b>File integrity:</b> ⚠️ {problem} (scan {when})"
    return f"🧬 <b>File integrity:</b> ✅ {when} ({status.date})"


# Every checkout under GIT_REPOS_DIR should match GitHub. Deploy is a plain git
# pull, so a fix made on the Pi and never committed lives only on the SD card,
# and a push that was never pulled is not running. A fetch rewrites
# .git/FETCH_HEAD, so the cron pass fetches each repo at most once a day (that
# file's mtime says when) and otherwise counts ahead/behind against the refs of
# the last fetch; /system never fetches. Empty or absent disables the check.
GIT_REPOS_DIR = config.get("GIT_REPOS_DIR") or ""
GIT_DRIFT_ENABLED = bool(GIT_REPOS_DIR)
# repo/path pairs that differ from git on purpose, comma-separated.
GIT_DRIFT_IGNORE: set[str] = {
    p.strip() for p in (config.get("GIT_DRIFT_IGNORE") or "").split(",") if p.strip()
}
GIT_FETCH_EVERY = 24 * 3600
GIT_FETCH_MAX_DAYS = 3  # an older fetch means fetching itself is broken
GIT_DRIFT_GRACE = 6 * 3600  # drift is normal for a while mid-deploy


class GitDrift(NamedTuple):
    checked: int
    repos: dict[str, list[str]]  # only the checkouts that differ


def _git(repo: Path, *args: str, timeout: int = 15) -> subprocess.CompletedProcess[str]:
    # --no-optional-locks keeps status from rewriting the index on every pass.
    return subprocess.run(
        ["git", "-C", str(repo), "--no-optional-locks", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )


def _last_fetch_age(repo: Path) -> float:
    try:
        return time.time() - (repo / ".git" / "FETCH_HEAD").stat().st_mtime
    except OSError:
        return math.inf


def _repo_drift(repo: Path, fetch: bool) -> list[str]:
    """What differs between a checkout and its upstream; empty when in sync."""
    if fetch and _last_fetch_age(repo) >= GIT_FETCH_EVERY:
        r = _git(repo, "fetch", "--quiet", timeout=60)
        if r.returncode != 0:
            print(f"git fetch in {repo.name} failed: {r.stderr.strip()}")

    status = _git(repo, "status", "--porcelain")
    if status.returncode != 0:
        return ["git status failed"]
    problems = []
    paths = [line[3:].split(" -> ")[-1] for line in status.stdout.splitlines()]
    changed = [p for p in paths if f"{repo.name}/{p}" not in GIT_DRIFT_IGNORE]
    if changed:
        problems.append(f"{len(changed)} uncommitted")

    counts = _git(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    if counts.returncode != 0:
        problems.append("no upstream branch")
    else:
        ahead, behind = (int(n) for n in counts.stdout.split())
        if ahead:
            problems.append(f"{ahead} not pushed")
        if behind:
            problems.append(f"{behind} not pulled")

    days = _last_fetch_age(repo) / 86400
    if days >= GIT_FETCH_MAX_DAYS:
        problems.append("never fetched" if math.isinf(days) else f"last fetch {int(days)}d ago")
    return problems


def get_git_drift(fetch: bool = False) -> GitDrift | None:
    """Checkouts under GIT_REPOS_DIR that differ from GitHub; None if unreadable."""
    try:
        repos = sorted(p for p in Path(GIT_REPOS_DIR).iterdir() if (p / ".git").is_dir())
    except OSError as e:
        print(f"Cannot list {GIT_REPOS_DIR}: {e}")
        return None
    drift: dict[str, list[str]] = {}
    for repo in repos:
        try:
            problems = _repo_drift(repo, fetch)
        except (OSError, subprocess.SubprocessError, ValueError) as e:
            print(f"git check of {repo.name} failed: {e}")
            problems = ["check failed"]
        if problems:
            drift[repo.name] = problems
    return GitDrift(len(repos), drift)


def _git_drift_line(status: GitDrift | None) -> str:
    if status is None:
        return "🔀 <b>Git checkouts:</b> unavailable"
    if not status.repos:
        return f"🔀 <b>Git checkouts:</b> ✅ all {status.checked} match GitHub"
    shown = "; ".join(
        f"{html.escape(name)}: {', '.join(problems)}" for name, problems in status.repos.items()
    )
    return f"🔀 <b>Git checkouts:</b> ⚠️ {shown}"


# Nightly database dumps from cron (04:30-04:40): the site's SQLite copy and
# Joplin's pg_dump. Each script only logs to the journal, where a failure
# reaches nobody, so the age of the newest file in each directory is what tells.
# DUMP_DIRS holds name=directory pairs, comma-separated; empty or absent disables it.
DUMP_DIRS: dict[str, str] = {
    name.strip(): path.strip()
    for name, _, path in (
        pair.partition("=") for pair in (config.get("DUMP_DIRS") or "").split(",")
    )
    if name.strip() and path.strip()
}
DUMP_MAX_HOURS = float(config.get("DUMP_MAX_HOURS", "26") or 26)
DUMPS_ENABLED = bool(DUMP_DIRS)


class DumpAge(NamedTuple):
    name: str
    hours: float | None  # None: no file, or the directory cannot be read


def get_dump_ages() -> list[DumpAge]:
    ages = []
    for name, path in DUMP_DIRS.items():
        try:
            newest = max(
                (p.stat().st_mtime for p in Path(path).iterdir() if p.is_file()),
                default=None,
            )
        except OSError as e:
            print(f"Cannot read dumps in {path}: {e}")
            newest = None
        ages.append(DumpAge(name, None if newest is None else (time.time() - newest) / 3600))
    return ages


def stale_dumps(ages: list[DumpAge]) -> list[DumpAge]:
    return [a for a in ages if a.hours is None or a.hours >= DUMP_MAX_HOURS]


def _dump_age_text(age: DumpAge) -> str:
    return "no dump found" if age.hours is None else f"newest is {age.hours:.0f}h old"


def _dumps_line(ages: list[DumpAge]) -> str:
    stale = stale_dumps(ages)
    if stale:
        shown = "; ".join(f"{html.escape(a.name)}: {_dump_age_text(a)}" for a in stale)
        return f"🗄 <b>DB dumps:</b> ⚠️ {shown}"
    oldest = max(a.hours or 0 for a in ages)
    return f"🗄 <b>DB dumps:</b> ✅ all {len(ages)} fresh (oldest {oldest:.0f}h)"


# Written nightly by reiberry-rbi-backup/scripts/restic-backup.sh (the off-site
# restic backup). The bot only reads it. Empty or absent disables it, so nothing
# nags before the backup is set up.
RESTIC_STATE = config.get("RESTIC_STATE") or ""
RESTIC_MAX_HOURS = float(config.get("RESTIC_MAX_HOURS", "26") or 26)
RESTIC_ENABLED = bool(RESTIC_STATE)


class BackupStatus(NamedTuple):
    hours: float  # since the last run finished
    ok: bool
    error: str
    snapshot: str


def get_backup_status() -> BackupStatus | None:
    """The last off-site backup run, or None if it never ran or is unreadable."""
    try:
        data = json.loads(Path(RESTIC_STATE).read_text())
        when = datetime.strptime(data["time"], "%Y-%m-%dT%H:%M:%S%z")
        ok = data.get("status") == "ok"
        error = str(data.get("error") or "")
        snapshot = str(data.get("snapshot") or "")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    hours = (datetime.now(when.tzinfo) - when).total_seconds() / 3600
    return BackupStatus(hours, ok, error, snapshot)


def backup_problem(status: BackupStatus | None) -> str | None:
    """Why the off-site backup needs attention, or None when it is fine."""
    if status is None:
        return "no off-site backup recorded"
    if not status.ok:
        return status.error or "the last backup failed"
    if status.hours >= RESTIC_MAX_HOURS:
        return f"last backup was {status.hours:.0f}h ago"
    return None


def _backup_line(status: BackupStatus | None) -> str:
    problem = backup_problem(status)
    if status is None or problem:
        return f"☁️ <b>Off-site backup:</b> ⚠️ {html.escape(problem or '')}"
    return f"☁️ <b>Off-site backup:</b> ✅ {status.hours:.0f}h ago (snapshot {html.escape(status.snapshot)})"


# A dead man's switch such as Healthchecks.io. The cron pass requests this URL
# as its very last step, so silence there means the monitoring itself stopped:
# cron, the venv, or the whole Pi. The URL carries the check's secret, so it is
# never printed. Empty or absent disables it.
HEARTBEAT_URL = config.get("HEARTBEAT_URL") or ""


def ping_heartbeat() -> None:
    if not HEARTBEAT_URL:
        return
    try:
        requests.get(HEARTBEAT_URL, timeout=10)
    except requests.RequestException as e:
        print(f"Heartbeat ping failed: {type(e).__name__}")
