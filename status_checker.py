import html
import json
import time
from datetime import datetime
from pathlib import Path

from common import (
    DOCKER_CONTAINERS,
    DOCKER_ENABLED,
    DUMP_MAX_HOURS,
    DUMPS_ENABLED,
    GIT_DRIFT_ENABLED,
    GIT_DRIFT_GRACE,
    INTEGRITY_ENABLED,
    JOPLIN_ENABLED,
    PIHOLE_ENABLED,
    RESTIC_ENABLED,
    ROOTFS_ENABLED,
    SERVICES,
    UPDATES_ENABLED,
    USB_CLONE_DRIVE,
    USB_CLONE_ENABLED,
    USB_CLONE_MAX_DAYS,
    WATCH_ENABLED,
    _docker_updates_text,
    _dump_age_text,
    _get_tailscale_ip,
    _rootfs_line,
    _usb_clone_line,
    backup_problem,
    check_joplin,
    check_service,
    check_website,
    device_is_silent,
    get_backup_status,
    get_docker_states,
    get_dump_ages,
    get_git_drift,
    get_integrity_status,
    get_pihole_status,
    get_rootfs_status,
    get_disk_alerts,
    get_system_alerts,
    get_update_status,
    get_usb_clone_stamp,
    get_watched_devices,
    integrity_problem,
    ping,
    ping_heartbeat,
    rootfs_has_errors,
    send_message,
    stale_dumps,
    updates_problem,
    usb_clone_overdue,
    usb_drive_present,
)

COOLDOWN = 24 * 3600  # 24 hours
STATE_FILE = Path(__file__).parent / ".alert_state.json"

now = datetime.now().strftime("%H:%M")


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def _save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state))


def _should_alert(state: dict, key: str) -> bool:
    last = state.get(key, 0)
    return (time.time() - last) >= COOLDOWN


def _mark_alerted(state: dict, key: str) -> None:
    state[key] = time.time()


def _clear_alert(state: dict, key: str, recovery_msg: str) -> None:
    if key in state:
        del state[key]
        send_message(f"✅ {recovery_msg}\n🕐 {now}")


state = _load_state()

# --- Service checks ---
for service in SERVICES:
    key = f"service:{service}"
    if not check_service(service):
        if _should_alert(state, key):
            send_message(f"⚠️ <b>{service}</b> is DOWN!\n🕐 {now}")
            _mark_alerted(state, key)
    else:
        _clear_alert(state, key, f"<b>{service}</b> is back up!")

# --- Docker containers ---
if DOCKER_ENABLED:
    states = get_docker_states()
    if states is None:
        if _should_alert(state, "docker"):
            send_message(f"⚠️ <b>Docker</b> is not responding!\n🕐 {now}")
            _mark_alerted(state, "docker")
    else:
        _clear_alert(state, "docker", "<b>Docker</b> is responding again!")
        for container in DOCKER_CONTAINERS:
            key = f"container:{container}"
            container_state = states.get(container)
            if container_state == "running":
                _clear_alert(state, key, f"<b>{container}</b> is back up!")
            elif _should_alert(state, key):
                send_message(
                    f"⚠️ <b>{container}</b> is {container_state or 'missing'}!\n🕐 {now}"
                )
                _mark_alerted(state, key)

# --- Website check ---
if not check_website():
    if _should_alert(state, "website"):
        send_message(f"⚠️ <b>pflaumax.dev</b> is not responding!\n🕐 {now}")
        _mark_alerted(state, "website")
else:
    _clear_alert(state, "website", "<b>pflaumax.dev</b> is back online!")

# --- Joplin Server check ---
if JOPLIN_ENABLED:
    if not check_joplin():
        if _should_alert(state, "joplin"):
            send_message(f"⚠️ <b>Joplin Server</b> is not responding!\n🕐 {now}")
            _mark_alerted(state, "joplin")
    else:
        _clear_alert(state, "joplin", "<b>Joplin Server</b> is back online!")

# --- System alerts (temp, cpu, disk) ---
alerts = get_system_alerts()
if alerts:
    if _should_alert(state, "system"):
        send_message(f"🚨 <b>Critical Raspberry Pi state!</b>\n\n" + "\n".join(alerts) + f"\n\n🕐 {now}")
        _mark_alerted(state, "system")
else:
    _clear_alert(state, "system", "System metrics back to normal.")

# --- Pi-hole check ---
if PIHOLE_ENABLED:
    pihole = get_pihole_status()
    if not pihole.reachable:
        cause = (
            "password was rejected"
            if pihole.state == "auth"
            else "is not responding"
        )
        if _should_alert(state, "pihole"):
            send_message(f"⚠️ <b>Pi-hole</b> {cause}!\n🕐 {now}")
            _mark_alerted(state, "pihole")
    else:
        _clear_alert(state, "pihole", "<b>Pi-hole</b> is back online!")
        if pihole.state == "disabled" and pihole.timer is None:
            trouble = "blocking is disabled indefinitely"
        elif pihole.state in ("failed", "unknown"):
            trouble = f"reports blocking state: {pihole.state}"
        else:
            trouble = None

        if trouble:
            if _should_alert(state, "pihole:blocking"):
                send_message(f"⚠️ <b>Pi-hole</b> {trouble}!\n🕐 {now}")
                _mark_alerted(state, "pihole:blocking")
        elif pihole.blocking:
            # Recovery only once filtering is genuinely back on -- a timed
            # pause must not clear the alert.
            _clear_alert(state, "pihole:blocking", "<b>Pi-hole</b> blocking is back on!")

# --- Watched LAN devices (silence in Pi-hole's network table) ---
# A Pi-hole that did not answer is alerted above and says nothing about the
# devices, so their keys stay as they are until it answers again.
if WATCH_ENABLED:
    for alias, seen in (get_watched_devices() or {}).items():
        key = f"device:{alias}"
        name = html.escape(alias)
        if not device_is_silent(seen):
            _clear_alert(state, key, f"<b>{name}</b> is back on the network!")
            continue
        if not _should_alert(state, key):
            continue
        if seen.last_query is None:
            detail = "Pi-hole has never seen it: check its MAC in WATCH_DEVICES."
        else:
            hours = int((time.time() - seen.last_query) // 3600)
            since = datetime.fromtimestamp(seen.last_query).strftime("%b %d %H:%M")
            detail = f"No DNS query for {hours}h (last one {since})."
            # Ping only tells the two failures apart; silence alone decides.
            if seen.ip and ping(seen.ip):
                detail += (
                    f"\nIt answers ping at {html.escape(seen.ip)}, so it is on"
                    " the network but not talking to its cloud."
                )
            elif seen.ip:
                detail += (
                    f"\nNo answer to ping at {html.escape(seen.ip)}:"
                    " it is probably off Wi-Fi."
                )
        send_message(
            f"🔌 <b>{name}</b> has dropped off the network\n\n{detail}\n\n"
            "Check the router's Wireless Log before restarting it.\n"
            f"🕐 {now}"
        )
        _mark_alerted(state, key)

# --- Disks: mounts, space, SMART, head parking, SSD wear ---
# Only this pass records the disk history (SMART baselines, Load_Cycle_Count).
disk_alerts = get_disk_alerts(record=True)
if disk_alerts:
    if _should_alert(state, "smart"):
        send_message("🚨 <b>Disks</b>\n\n" + "\n".join(disk_alerts) + f"\n\n🕐 {now}")
        _mark_alerted(state, "smart")
else:
    _clear_alert(state, "smart", "Disks back to normal.")

# --- Root filesystem (ext4 error flag) ---
# Unavailable is not damage: only a superblock that reports errors alerts.
if ROOTFS_ENABLED:
    rootfs = get_rootfs_status()
    if rootfs_has_errors(rootfs):
        if _should_alert(state, "rootfs"):
            send_message(
                "🚨 <b>Root filesystem reports errors</b>\n\n"
                f"{_rootfs_line(rootfs)}\n\n"
                "Files on the system disk may be damaged. Do not reboot yet: take fresh\n"
                "database dumps, then run a filesystem check (fsck) on the next boot.\n"
                f"🕐 {now}"
            )
            _mark_alerted(state, "rootfs")
    elif rootfs.available:
        _clear_alert(state, "rootfs", "Root filesystem is clean again.")

# --- Weekly file integrity scan (dpkg -V) ---
if INTEGRITY_ENABLED:
    integrity = get_integrity_status()
    problem = integrity_problem(integrity)
    if problem:
        if _should_alert(state, "integrity"):
            detail = ""
            if integrity and integrity.error:
                detail += f"\n\n<code>{html.escape(integrity.error)}</code>"
            if integrity and integrity.mismatches:
                shown = "\n".join(f"• <code>{html.escape(p)}</code>" for p in integrity.mismatches[:8])
                more = len(integrity.mismatches) - 8
                detail += f"\n\n{shown}" + (f"\n… and {more} more" if more > 0 else "")
            send_message(
                f"🧬 <b>File integrity:</b> {html.escape(problem)}{detail}\n\n"
                "Check with <code>sudo dpkg -V</code>, then reinstall the affected\n"
                "packages with <code>sudo apt-get install --reinstall</code>.\n"
                f"🕐 {now}"
            )
            _mark_alerted(state, "integrity")
    else:
        _clear_alert(state, "integrity", "File integrity scan is clean again.")

# --- USB clone finished, drive still in the Pi ---
# A changed stamp while the drive is in means a clone has just finished; from then
# on this asks for the drive once a day until it is out. A drive waiting for its
# clone (plugged in on Saturday, cloned on Sunday) keeps the old stamp and stays quiet.
if USB_CLONE_ENABLED and USB_CLONE_DRIVE:
    stamp = get_usb_clone_stamp()
    if not usb_drive_present():
        state["usb_clone:stamp"] = stamp
        state.pop("usb_clone:remove", None)
    elif stamp and stamp != state.get("usb_clone:stamp"):
        send_message("💾 <b>Clone ready</b>\nTake the flash drive out.")
        state["usb_clone:stamp"] = stamp
        _mark_alerted(state, "usb_clone:remove")
        state.pop("usb_clone", None)  # this message already says the clone is fresh
    elif "usb_clone:remove" in state and _should_alert(state, "usb_clone:remove"):
        send_message("💾 <b>Flash drive is still in the Pi</b>\nThe clone is done, take it out.")
        _mark_alerted(state, "usb_clone:remove")

# --- USB clone reminder ---
# The flash drive is kept out of the Pi, so an old clone is expected to happen;
# this nags once a day (COOLDOWN) until a fresh clone clears it.
if USB_CLONE_ENABLED:
    if usb_clone_overdue():
        if _should_alert(state, "usb_clone"):
            send_message(
                f"💾 <b>Time to refresh the USB clone</b> (older than {USB_CLONE_MAX_DAYS} days)\n\n"
                f"{_usb_clone_line()}\n\n"
                "Plug in the flash drive: it is cloned on Sunday at 05:00, or now with\n"
                "<code>sudo ~/personal/reiberry-rbi-backup/scripts/weekly-clone.sh</code>\n"
                f"🕐 {now}"
            )
            _mark_alerted(state, "usb_clone")
    else:
        _clear_alert(state, "usb_clone", "USB clone is up to date again.")

# --- Monthly package updates ---
# One message per check, so pending updates are mentioned once a month and never
# nag. Only a check that failed or stopped running alerts like the rest.
if UPDATES_ENABLED:
    pending = get_update_status()
    problem = updates_problem(pending)
    if problem:
        if _should_alert(state, "updates"):
            send_message(
                f"📦 <b>Update check:</b> {html.escape(problem)}\n"
                "Check <code>journalctl -t update-check</code> on the Pi."
            )
            _mark_alerted(state, "updates")
    elif pending:
        _clear_alert(state, "updates", "Update check works again.")
        if pending.time != state.get("updates:seen"):
            if pending.updates:
                reboot = "🔄 Reboot needed" if pending.reboot else "No reboot"
                send_message(
                    f"📦 <b>Updates: {pending.updates}</b>\n"
                    f"🔒 Security: {pending.security}\n"
                    f"{reboot}"
                )
            docker_text = _docker_updates_text(pending)
            if docker_text:
                send_message(docker_text)
            state["updates:seen"] = pending.time

# --- Nightly database dumps ---
if DUMPS_ENABLED:
    stale = stale_dumps(get_dump_ages())
    if stale:
        if _should_alert(state, "dumps"):
            listed = "\n".join(
                f"• <b>{html.escape(a.name)}</b>: {_dump_age_text(a)}" for a in stale
            )
            send_message(
                f"🗄 <b>Database dumps older than {DUMP_MAX_HOURS:.0f}h</b>\n\n"
                f"{listed}\n\n"
                "Check <code>journalctl -t website-db-backup</code> and <code>-t joplin-backup</code>\n"
                "on the Pi.\n"
                f"🕐 {now}"
            )
            _mark_alerted(state, "dumps")
    else:
        _clear_alert(state, "dumps", "Database dumps are fresh again.")

# --- Off-site backup (restic) ---
if RESTIC_ENABLED:
    offsite = backup_problem(get_backup_status())
    if offsite:
        if _should_alert(state, "offsite"):
            send_message(
                f"☁️ <b>Off-site backup:</b> {html.escape(offsite)}\n\n"
                "Check <code>journalctl -t restic-backup</code> on the Pi.\n"
                f"🕐 {now}"
            )
            _mark_alerted(state, "offsite")
    else:
        _clear_alert(state, "offsite", "Off-site backup is fine again.")

# --- Git checkouts vs GitHub ---
# Alerts only once the drift has lasted GIT_DRIFT_GRACE, so a deploy in progress
# stays quiet; when it began is kept in the state file under its own key. An
# unreadable directory says nothing either way and leaves both keys alone.
if GIT_DRIFT_ENABLED:
    git = get_git_drift(fetch=True)
    if git is not None and git.repos:
        since = state.setdefault("git_drift:since", time.time())
        if time.time() - since >= GIT_DRIFT_GRACE and _should_alert(state, "git_drift"):
            listed = "\n".join(
                f"• <b>{html.escape(name)}</b>: {html.escape(', '.join(problems))}"
                for name, problems in git.repos.items()
            )
            send_message(
                "🔀 <b>Pi checkouts differ from GitHub</b>\n\n"
                f"{listed}\n\n"
                "Commit and push, or pull, on the Pi.\n"
                f"🕐 {now}"
            )
            _mark_alerted(state, "git_drift")
    elif git is not None:
        state.pop("git_drift:since", None)
        _clear_alert(state, "git_drift", "Pi checkouts match GitHub again.")

# --- Tailscale check ---
if not _get_tailscale_ip():
    if _should_alert(state, "tailscale"):
        send_message(f"⚠️ <b>Tailscale</b> is offline!\n🕐 {now}")
        _mark_alerted(state, "tailscale")
else:
    _clear_alert(state, "tailscale", "<b>Tailscale</b> is back online!")

_save_state(state)

# Last on purpose: a pass that crashed above never pings.
ping_heartbeat()
