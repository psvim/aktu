#!/usr/bin/env python3
"""
AKTU Circular -> Discord webhook bot and Telegram Bot.

Polls the AKTU ERP public circulars page, detects new circulars (by PDF URL,
which is unique per circular), and posts them to a Discord channel and Telegram via webhook and tokens.

Polls the AKTU ERP public circulars page and posts new/updated circulars to
Discord (via webhook) and/or Telegram (via bot token + chat id). Either or both
can be configured; whichever is set up gets used.

Usage:
    python3 aktu_circular_bot.py --setup         # guided setup (start here)
    python3 aktu_circular_bot.py --set-webhook "https://discord.com/api/webhooks/123/abc..."
    python3 aktu_circular_bot.py --set-telegram "123456:ABC-token..." "-1001234567890"
    python3 aktu_circular_bot.py --bootstrap     # first run: mark existing circulars as seen, post nothing
    python3 aktu_circular_bot.py --once          # single run (good for cron)
    python3 aktu_circular_bot.py --interval 600  # loop forever, poll every 10 min (default)
    python3 aktu_circular_bot.py --install       # install + start as a systemd service, runs forever at 10 min

Credentials are read, in order of priority:
    1. Environment variables ($DISCORD_WEBHOOK_URL, $TELEGRAM_BOT_TOKEN, $TELEGRAM_CHAT_ID)
    2. Files under ~/.config/aktu-circular-bot/ (written by --set-webhook / --set-telegram, chmod 600)
"""

import argparse
import fcntl
import getpass
import html
import json
import os
import random
import re
import shlex
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

CIRCULAR_URL = "https://erp.aktu.ac.in/Webpages/Public/Circular/frmCircularForWebsite.aspx"
SEEN_FILE = Path(__file__).parent / "seen_circulars.json"
RETENTION_DAYS = 30  # only remember / consider circulars from the last N days
BACKDATE_GRACE_DAYS = 1  # never post anything dated further behind the newest one seen

CONFIG_DIR = Path.home() / ".config" / "aktu-circular-bot"
WEBHOOK_FILE = CONFIG_DIR / "webhook_url"
TELEGRAM_TOKEN_FILE = CONFIG_DIR / "telegram_token"
TELEGRAM_CHAT_FILE = CONFIG_DIR / "telegram_chat_id"


def _write_secret(path: Path, value: str) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(value.strip() + "\n")


def get_webhook_url() -> str:
    """Env var wins (useful for quick testing); otherwise fall back to the stored file."""
    env_val = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if env_val:
        return env_val
    if WEBHOOK_FILE.exists():
        return WEBHOOK_FILE.read_text().strip()
    return ""


def set_webhook_url(url: str) -> None:
    url = url.strip()
    if not url.startswith("https://discord.com/api/webhooks/") and not url.startswith(
        "https://discordapp.com/api/webhooks/"
    ):
        print(
            "Warning: that doesn't look like a Discord webhook URL "
            "(expected it to start with https://discord.com/api/webhooks/...). Saving it anyway.",
            file=sys.stderr,
        )
    _write_secret(WEBHOOK_FILE, url)
    print(f"Saved webhook URL to {WEBHOOK_FILE} (chmod 600).")


def get_telegram_config():
    """Returns (bot_token, chat_id), each '' if not configured. Env vars win over files."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token and TELEGRAM_TOKEN_FILE.exists():
        token = TELEGRAM_TOKEN_FILE.read_text().strip()

    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not chat_id and TELEGRAM_CHAT_FILE.exists():
        chat_id = TELEGRAM_CHAT_FILE.read_text().strip()

    return token, chat_id


def set_telegram_config(token: str, chat_id: str) -> None:
    token = token.strip()
    chat_id = chat_id.strip()
    if ":" not in token:
        print(
            "Warning: that doesn't look like a Telegram bot token "
            "(expected something like 123456789:AAExampleTokenHere). Saving it anyway.",
            file=sys.stderr,
        )
    _write_secret(TELEGRAM_TOKEN_FILE, token)
    _write_secret(TELEGRAM_CHAT_FILE, chat_id)
    print(f"Saved Telegram bot token to {TELEGRAM_TOKEN_FILE} and chat id to {TELEGRAM_CHAT_FILE} (chmod 600).")


DISCORD_WEBHOOK_URL = get_webhook_url()
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID = get_telegram_config()

# A small rotation of current, realistic desktop-browser User-Agents (Chrome/Windows,
# Chrome/Mac, Firefox/Windows, Edge/Windows). One is picked per process start so every
# request in a run is internally consistent, rather than changing mid-session.
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
]

HEADERS = {
    "User-Agent": random.choice(USER_AGENTS),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Referer": "https://erp.aktu.ac.in/",
    "Cache-Control": "max-age=0",
}

# A Session keeps cookies (ASP.NET often sets one) and reuses the TCP/TLS connection
# across polls, which also looks more like a real returning browser than a fresh,
# cookie-less request every single time.
SESSION = requests.Session()
SESSION.headers.update(HEADERS)


def absolute_url(href: str) -> str:
    """Turn a (possibly relative) link into a full URL, percent-encoding spaces etc."""
    return requests.utils.requote_uri(urljoin(CIRCULAR_URL, href.strip()))


def parse_date(date_str: str):
    """AKTU dates look like '28-Dec-2026'. Returns a datetime or None if unparseable."""
    date_str = (date_str or "").strip()
    date_str = date_str.split()[0] if date_str else ""
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    return None


def snapshot(c: dict) -> dict:
    """The fields of a circular we track per pdf_url, so we can tell a genuine edit
    (title/department/date changed) apart from the exact same row seen again."""
    return {"department": c.get("department", ""), "title": c.get("title", ""), "date": c.get("date", "")}


def load_seen() -> Optional[dict]:
    """seen = {pdf_url: {"department", "title", "date", "pending"?, "previous"?}}.

    "pending" lists the channels still waiting for this circular. Returns None
    when there is no usable state, meaning a silent baseline is needed."""
    if not SEEN_FILE.exists():
        return None
    try:
        data = json.loads(SEEN_FILE.read_text())
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except ValueError as e:
        bad = SEEN_FILE.with_suffix(".bad")
        SEEN_FILE.replace(bad)
        print(f"State file unreadable ({e}); moved to {bad}, starting a new baseline.", file=sys.stderr)
        return None

    today_str = datetime.now().strftime("%d-%b-%Y")
    seen = {}
    for url, val in data.items():
        if not isinstance(val, dict):
            # Older format: just a date string (or nothing).
            val = {"date": val if isinstance(val, str) else today_str}
        entry = {"department": "", "title": "", "date": today_str}
        entry.update({k: v for k, v in val.items() if k in entry and isinstance(v, str)})
        if isinstance(val.get("pending"), list):
            entry["pending"] = [n for n in val["pending"] if isinstance(n, str)]
        if isinstance(val.get("previous"), dict):
            entry["previous"] = snapshot(val["previous"])
        seen[absolute_url(url)] = entry
    return seen


def prune_seen(seen: dict) -> dict:
    """Drop anything older than RETENTION_DAYS so the memory file never grows unbounded."""
    cutoff = datetime.now() - timedelta(days=RETENTION_DAYS)
    pruned = {}
    for url, info in seen.items():
        d = parse_date(info.get("date", ""))
        if d is None or d >= cutoff:
            pruned[url] = info
        elif info.get("pending"):
            print(f"Giving up after {RETENTION_DAYS} days: {info.get('title', url)[:80]}", file=sys.stderr)
    return pruned


def save_seen(seen: dict) -> None:
    """Atomic write, so a crash or power cut can't leave a half-written file."""
    tmp = SEEN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(prune_seen(seen)))
    os.replace(tmp, SEEN_FILE)


def fetch_circulars():
    """Return a list of dicts: department, title, date, pdf_url -- newest first.
    Retries a couple of times on transient network errors before giving up, since
    college ERP servers are flaky."""
    last_err = None
    for attempt in range(3):
        try:
            # SESSION already carries the full browser-like header set + User-Agent
            # and reuses cookies/connection across calls, like a real returning visitor.
            resp = SESSION.get(CIRCULAR_URL, timeout=30)
            if resp.status_code == 403:
                raise requests.HTTPError(f"403 Forbidden on attempt {attempt + 1}", response=resp)
            resp.raise_for_status()
            break
        except requests.RequestException as e:
            last_err = e
            print(f"Fetch attempt {attempt + 1}/3 failed: {type(e).__name__}", flush=True)
            if attempt < 2:
                time.sleep(5 * (attempt + 1))
    else:
        raise last_err

    soup = BeautifulSoup(resp.text, "html.parser")

    table = soup.find("table", id="tbList")
    if table is None:
        raise RuntimeError("Could not find #tbList on the page -- site markup may have changed.")

    circulars = []
    for row in table.find_all("tr"):
        dept_span = row.find("span", id=re.compile(r"lblDepartment_\d+$"))
        title_span = row.find("span", id=re.compile(r"lblTitle_\d+$"))
        date_span = row.find("span", id=re.compile(r"lblCreateTs_\d+$"))
        link = row.find("a", id=re.compile(r"hlpkAttachment_\d+$"))

        if not (title_span and link and link.get("href")):
            continue  # header row or malformed row

        department = dept_span.get_text(strip=True) if dept_span else ""
        try:
            pdf_url = absolute_url(link["href"])
        except ValueError:
            pdf_url = ""
        if not pdf_url.lower().startswith(("http://", "https://")):
            print(f"Skipping a row with an unusable link: {link['href'][:100]}", file=sys.stderr)
            continue
        circulars.append(
            {
                "department": department or "Not specified",
                "title": html.unescape(title_span.get_text(strip=True)),
                "date": date_span.get_text(strip=True) if date_span else "",
                "pdf_url": pdf_url,
            }
        )
    if not circulars:
        raise RuntimeError("The table has no readable circulars -- site error or markup change.")
    return circulars


def recent_circulars(circulars: list) -> list:
    """Keep only circulars dated within the last RETENTION_DAYS. If a date can't be
    parsed, keep it anyway rather than silently dropping it."""
    cutoff = datetime.now() - timedelta(days=RETENTION_DAYS)
    out = []
    for c in circulars:
        d = parse_date(c["date"])
        if d is None or d >= cutoff:
            out.append(c)
    return out


def post_with_retry(url: str, **kwargs):
    """POST, honouring one rate-limit (429) back-off."""
    r = requests.post(url, timeout=20, **kwargs)
    if r.status_code == 429:
        try:
            body = r.json()
            wait = float(body.get("retry_after") or body.get("parameters", {}).get("retry_after") or 1)
        except (ValueError, TypeError, AttributeError):
            wait = 5
        time.sleep(min(wait, 60) + 0.5)
        r = requests.post(url, timeout=20, **kwargs)
    return r


def send_discord(circular: dict, is_update: bool = False, previous: Optional[dict] = None) -> bool:
    if not DISCORD_WEBHOOK_URL:
        print("DISCORD_WEBHOOK_URL not set -- skipping send.", file=sys.stderr)
        return False

    description_lines = ["[View PDF](%s)" % circular["pdf_url"]]
    title_prefix = ""
    color = 0xB71C1C

    if is_update:
        title_prefix = "[Updated] "
        color = 0xF1C40F  # amber, to visually distinguish from a brand-new circular
        if previous and previous.get("title") and previous["title"] != circular["title"]:
            description_lines.insert(0, f"Previous title: {previous['title'][:200]}")
        description_lines.insert(0, "This circular's details changed since it was last posted.")

    embed = {
        "title": (title_prefix + circular["title"])[:256],
        "url": circular["pdf_url"],
        "color": color,
        "fields": [
            {"name": "Department", "value": circular["department"] or "Not specified", "inline": True},
            {"name": "Date", "value": circular["date"] or "Not specified", "inline": True},
        ],
        "description": "\n".join(description_lines),
    }
    payload = {
        "username": "AKTU Circulars",
        "embeds": [embed],
    }

    r = post_with_retry(DISCORD_WEBHOOK_URL, json=payload)
    if r.status_code not in (200, 204):
        print(f"Discord send failed: {r.status_code} {r.text}", file=sys.stderr)
        return False
    return True


def escape_markdown_v2(text: str) -> str:
    """Escape Telegram MarkdownV2 reserved characters."""
    escape_chars = "\\_*[]()~`>#+-=|{}.!"
    return re.sub(f"([{re.escape(escape_chars)}])", r"\\\1", text or "")


def escape_markdown_v2_url(url: str) -> str:
    """Inside a MarkdownV2 link's (...), only backslash and ')' need escaping."""
    return url.replace("\\", "\\\\").replace(")", "\\)")


def send_telegram(circular: dict, is_update: bool = False, previous: Optional[dict] = None) -> bool:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False

    lines = []
    if is_update:
        lines.append("*Circular updated*")
        if previous and previous.get("title") and previous["title"] != circular["title"]:
            lines.append(f"Previous title: {escape_markdown_v2(previous['title'][:200])}")
    else:
        lines.append("*New AKTU Circular*")

    lines.append(f"*{escape_markdown_v2(circular['title'][:1000])}*")
    lines.append(
        f"Department: {escape_markdown_v2(circular['department'] or 'Not specified')}  "
        f"\\|  Date: {escape_markdown_v2(circular['date'] or 'Not specified')}"
    )
    lines.append(f"[View PDF]({escape_markdown_v2_url(circular['pdf_url'])})")
    text = "\n".join(lines)

    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "MarkdownV2",
        "disable_web_page_preview": False,
    }
    api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    r = post_with_retry(api_url, data=payload)
    if r.status_code == 400 and "parse entities" in r.text:
        plain = "\n".join(filter(None, [
            "AKTU circular updated" if is_update else "New AKTU circular",
            circular["title"][:1000],
            f"Department: {circular['department']}  |  Date: {circular['date']}",
            circular["pdf_url"],
        ]))
        r = post_with_retry(api_url, data={"chat_id": TELEGRAM_CHAT_ID, "text": plain})
    if not r.ok:
        print(f"Telegram send failed: {r.status_code} {r.text}", file=sys.stderr)
        return False
    return True


def send_startup_message(latest: Optional[dict]) -> bool:
    """One-time message sent whenever the bot (re)starts, on every configured channel,
    so nobody is flooded with old circulars -- it just confirms it's alive and says
    what the newest known circular is at that moment."""
    if DISCORD_WEBHOOK_URL:
        if latest:
            description = (
                f"Last fetched circular:\n"
                f"**{latest['title'][:200]}**\n"
                f"Department: {latest['department'] or 'Not specified'}  |  Date: {latest['date'] or 'Not specified'}\n"
                f"[View PDF]({latest['pdf_url']})"
            )
        else:
            description = "No circulars found on the page yet."

        embed = {
            "title": "AKTU Circular Bot started",
            "description": description,
            "color": 0x2ECC71,
        }
        payload = {"username": "AKTU Circulars", "embeds": [embed]}
        try:
            r = post_with_retry(DISCORD_WEBHOOK_URL, json=payload)
        except requests.RequestException as e:
            r = None
            print(f"Discord startup message failed: {type(e).__name__}", file=sys.stderr)
        if r is not None and r.status_code not in (200, 204):
            print(f"Discord startup message failed: {r.status_code} {r.text}", file=sys.stderr)

    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        if latest:
            text = (
                "*AKTU Circular Bot started*\n"
                "Last fetched circular:\n"
                f"*{escape_markdown_v2(latest['title'][:200])}*\n"
                f"Department: {escape_markdown_v2(latest['department'] or 'Not specified')}  "
                f"\\|  Date: {escape_markdown_v2(latest['date'] or 'Not specified')}\n"
                f"[View PDF]({escape_markdown_v2_url(latest['pdf_url'])})"
            )
        else:
            text = "*AKTU Circular Bot started*\nNo circulars found on the page yet\\."
        payload = {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": text,
            "parse_mode": "MarkdownV2",
            "disable_web_page_preview": False,
        }
        api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        r = post_with_retry(api_url, data=payload)
        if not r.ok:
            print(f"Telegram startup message failed: {r.status_code} {r.text}", file=sys.stderr)
    return True


SERVICE_NAME = "aktu-circular-bot.service"
DEFAULT_INTERVAL = 600  # 10 minutes


def is_termux() -> bool:
    return "com.termux" in os.environ.get("PREFIX", "")


def install_termux(interval: int) -> None:
    """Termux has no systemd: write a Termux:Boot script that restarts the bot if it
    exits, and start it now."""
    script = Path(__file__).resolve()
    boot_dir = Path.home() / ".termux" / "boot"
    boot_dir.mkdir(parents=True, exist_ok=True)
    boot = boot_dir / "aktu-circular-bot.sh"
    log_file = script.parent / "bot.log"
    q = shlex.quote
    boot.write_text(
        f"#!{os.environ['PREFIX']}/bin/sh\n"
        "termux-wake-lock\n"
        f": > {q(str(log_file))}\n"
        "while true; do\n"
        f"    {q(sys.executable)} -u {q(str(script))} --interval {interval} >> {q(str(log_file))} 2>&1\n"
        "    sleep 30\n"
        "done\n"
    )
    boot.chmod(0o700)

    # Stop an earlier copy so new code and settings take effect.
    for pattern in (re.escape(boot.name), f"-u .*{re.escape(script.name)} --interval"):
        try:
            subprocess.run(["pkill", "-f", "--", pattern], check=False)
        except FileNotFoundError:
            print("pkill not found: run 'pkg install procps'.", file=sys.stderr)
            break
    time.sleep(1)
    subprocess.Popen(
        [str(boot)], start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    print(
        f"Started in the background, checking every {interval}s.\n"
        f"Boot script: {boot} (needs the Termux:Boot app)\n"
        f"Watch it:    tail -f {log_file}"
    )


def install_service(interval: int) -> None:
    """Install (or update) a systemd --user service that runs this script forever,
    polling every `interval` seconds, and enable it to survive reboots/logout.

    Credentials are NOT baked into the unit file -- the service just runs the script
    normally, which reads ~/.config/aktu-circular-bot/ at startup (see get_webhook_url()
    and get_telegram_config()). At least one channel (Discord and/or Telegram) must
    already be configured, via --set-webhook and/or --set-telegram.
    """
    have_discord = bool(DISCORD_WEBHOOK_URL)
    have_telegram = bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)

    if not have_discord and not have_telegram:
        print(
            "No notification channel configured. Set up at least one first, e.g.:\n"
            '  python3 aktu_circular_bot.py --set-webhook "https://discord.com/api/webhooks/.../..."\n'
            '  python3 aktu_circular_bot.py --set-telegram "123456:ABC-token..." "-1001234567890"\n'
            "then re-run with --install.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Values may have come from this shell's env for this call -- the service runs
    # independently later and won't see that env, so persist to the config files too.
    if have_discord and not WEBHOOK_FILE.exists():
        set_webhook_url(DISCORD_WEBHOOK_URL)
    if have_telegram and not (TELEGRAM_TOKEN_FILE.exists() and TELEGRAM_CHAT_FILE.exists()):
        set_telegram_config(TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)

    channels = ", ".join(filter(None, ["Discord" if have_discord else None, "Telegram" if have_telegram else None]))
    print(f"Notification channel(s) enabled: {channels}")

    if is_termux():
        install_termux(interval)
        return

    script_path = Path(__file__).resolve()
    python_path = sys.executable
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path = unit_dir / SERVICE_NAME

    unit_contents = f"""[Unit]
Description=AKTU Circular -> Discord/Telegram bot ({channels})
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
ExecStart="{python_path}" -u "{script_path}" --interval {interval}
WorkingDirectory={script_path.parent}
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
"""
    unit_path.write_text(unit_contents)
    print(f"Wrote systemd unit to {unit_path}")

    def run(cmd):
        print(f"$ {' '.join(cmd)}")
        subprocess.run(cmd, check=True)

    try:
        run(["systemctl", "--user", "daemon-reload"])
        run(["systemctl", "--user", "enable", SERVICE_NAME])
        run(["systemctl", "--user", "restart", SERVICE_NAME])  # picks up new code and settings
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print(
            f"\nCouldn't drive systemctl automatically ({e}).\n"
            f"The unit file is ready at {unit_path} -- run these yourself:\n"
            f"  systemctl --user daemon-reload\n"
            f"  systemctl --user enable --now {SERVICE_NAME}\n",
            file=sys.stderr,
        )
        return

    # Let the user service keep running after the user logs out / SSH session ends.
    try:
        run(["loginctl", "enable-linger", os.environ.get("USER", "")])
    except (subprocess.CalledProcessError, FileNotFoundError):
        print(
            "Note: couldn't enable 'linger' (needs sudo on some systems). "
            "Without it, the service may stop when you fully log out.\n"
            f"To enable it yourself: sudo loginctl enable-linger {os.environ.get('USER', '')}",
            file=sys.stderr,
        )

    print(
        f"\nInstalled and started. It will keep checking every {interval}s "
        f"and auto-restart on failure or reboot.\n"
        f"Useful commands:\n"
        f"  systemctl --user status {SERVICE_NAME}\n"
        f"  journalctl --user -u {SERVICE_NAME} -f\n"
        f"  systemctl --user stop {SERVICE_NAME}\n"
        f"  systemctl --user disable {SERVICE_NAME}"
    )


def safe_send(send, *args, **kwargs) -> bool:
    """A network error on one channel counts as a failed send, not a crash."""
    try:
        return send(*args, **kwargs)
    except Exception as e:
        # Log only the type: the message can contain the webhook URL or bot token.
        print(f"{send.__name__} failed: {type(e).__name__}", file=sys.stderr)
        return False


def log(message: str) -> None:
    print(f"[{datetime.now():%d-%b %H:%M:%S}] {message}", flush=True)


def configured_channels() -> dict:
    channels = {}
    if DISCORD_WEBHOOK_URL:
        channels["discord"] = send_discord
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        channels["telegram"] = send_telegram
    return channels


def baseline(seen: dict) -> Optional[dict]:
    """Mark everything currently listed as seen, without posting it.
    Returns the newest circular. Raises if the page can't be fetched."""
    circulars = fetch_circulars()
    for c in recent_circulars(circulars):
        seen[c["pdf_url"]] = snapshot(c)
    return circulars[0] if circulars else None


def content_key(c: dict) -> tuple:
    """Identifies a circular even if its link changes between fetches."""
    return tuple(" ".join(c.get(k, "").split()).casefold() for k in ("department", "title", "date"))


def oldest_postable(seen: dict) -> datetime:
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    dates = [d for d in (parse_date(v.get("date", "")) for v in seen.values()) if d and d <= today]
    return max(dates, default=today) - timedelta(days=BACKDATE_GRACE_DAYS)


def is_too_old(c: dict, cutoff: datetime) -> bool:
    d = parse_date(c.get("date", ""))
    return d is not None and d < cutoff


def queue_changes(seen: dict, circulars: list) -> None:
    """Record new or edited circulars as pending on every configured channel."""
    channels = list(configured_channels())
    cutoff = oldest_postable(seen)
    on_page = {c["pdf_url"] for c in circulars}
    # Entries whose link vanished from the page: candidates for a changed link.
    moved = {}
    for url, v in seen.items():
        if url not in on_page:
            moved.setdefault(content_key(v), []).append(url)

    # Page lists newest-first; reverse so the oldest posts first.
    for c in reversed(recent_circulars(circulars)):
        url, snap = c["pdf_url"], snapshot(c)
        if url not in seen:
            old_urls = moved.get(content_key(c))
            if old_urls:
                seen[url] = seen.pop(old_urls.pop(0))  # same circular, new link
                continue
        old = seen.get(url)
        if old is not None and snapshot(old) == snap:
            continue
        # Old-format entries have no title, so there is nothing to compare with.
        if (old is not None and not old.get("title")) or is_too_old(c, cutoff):
            seen[url] = {**(old or {}), **snap}  # keeps any unsent status
            continue
        entry = {**snap, "pending": channels}
        never_sent = bool(old) and "previous" not in old and set(channels) <= set(old.get("pending", []))
        if old is not None and not never_sent:
            entry["previous"] = snapshot(old)
        seen[url] = entry
        log(f"Queued ({'updated' if old else 'new'}): {c['date']} | {c['title'][:80]} | {url}")


def deliver_pending(seen: dict) -> None:
    """Send whatever is still owed, saving after each circular."""
    channels = configured_channels()
    for url, entry in list(seen.items()):
        if not entry.get("pending"):
            continue
        c = {**snapshot(entry), "pdf_url": url}
        previous = entry.get("previous")
        for name in list(entry["pending"]):
            if name in channels:
                if not safe_send(channels[name], c, is_update=previous is not None, previous=previous):
                    continue
                log(f"Posted to {name}: {c['title'][:80]}")
            entry["pending"].remove(name)  # sent, or channel since removed
            save_seen(seen)
        if not entry["pending"]:
            entry.pop("pending")
            entry.pop("previous", None)
        save_seen(seen)
        time.sleep(1)  # be gentle with rate limits


def run_once(seen: dict) -> None:
    kept = prune_seen(seen)
    for url in list(seen):
        if url not in kept:
            del seen[url]
    try:
        circulars = fetch_circulars()
        queue_changes(seen, circulars)
        save_seen(seen)
        waiting = sum(1 for v in seen.values() if v.get("pending"))
        log(f"Fetched {len(circulars)} circular(s); {waiting} waiting to be sent.")
    finally:
        # Retries still happen when the AKTU site is down.
        deliver_pending(seen)


def ask(prompt: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    return input(f"{prompt}{hint}: ").strip() or default


def yes(prompt: str, default: bool = True) -> bool:
    return ask(f"{prompt} (y/n)", "y" if default else "n").lower().startswith("y")


def interactive_setup() -> None:
    global DISCORD_WEBHOOK_URL, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
    print("AKTU Circular Bot setup. Secrets are hidden as you paste them.\n")

    if yes("Set up Discord?", True):
        while True:
            url = getpass.getpass("Discord webhook URL (Enter keeps current): ").strip() or DISCORD_WEBHOOK_URL
            if url.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
                DISCORD_WEBHOOK_URL = url
                set_webhook_url(url)
                test = {"content": "AKTU Circular Bot: test message."}
                try:
                    ok = post_with_retry(url, json=test).ok
                except requests.RequestException:
                    ok = False
                print("Test message sent." if ok else "Test failed.")
                if ok or not yes("Enter it again?"):
                    break
            else:
                print("That isn't a Discord webhook URL.")
                if not yes("Try again?"):
                    break

    if yes("Set up Telegram?", True):
        while True:
            token = getpass.getpass("Bot token from @BotFather (Enter keeps current): ").strip() or TELEGRAM_BOT_TOKEN
            chat = ask("Chat ID or @channelname", TELEGRAM_CHAT_ID)
            if token and chat:
                TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID = token, chat
                set_telegram_config(token, chat)
                try:
                    ok = post_with_retry(f"https://api.telegram.org/bot{token}/sendMessage",
                                         data={"chat_id": chat, "text": "AKTU Circular Bot: test message."}).ok
                except requests.RequestException:
                    ok = False
                print("Test message sent." if ok else "Test failed: check the token, chat ID and bot's permissions.")
                if ok or not yes("Enter them again?"):
                    break
            elif not yes("Both are needed. Try again?"):
                break

    if not configured_channels():
        print("No channel configured; nothing else to do.")
        return
    if any(os.environ.get(k) for k in ("DISCORD_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")):
        print("Note: environment variables are set and override the saved values.")

    if yes("\nRun in the background and start on boot?"):
        while True:
            minutes = ask("Check every how many minutes?", str(DEFAULT_INTERVAL // 60))
            if minutes.isdigit() and int(minutes) >= 1:
                break
            print("Enter a whole number, 1 or more.")
        install_service(int(minutes) * 60)
    else:
        print("Done. Run the script with no options to start it in this terminal.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--setup", action="store_true", help="Interactive setup.")
    parser.add_argument("--once", action="store_true", help="Run a single check and exit.")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL,
                         help=f"Seconds between polls when looping or installing (default {DEFAULT_INTERVAL} = 10 min).")
    parser.add_argument("--bootstrap", action="store_true",
                         help="Mark all CURRENT circulars (within the retention window) as already-seen, "
                              "send the startup confirmation, and exit without entering the check loop.")
    parser.add_argument("--install", action="store_true",
                         help="Install + start a systemd --user service that runs this forever at --interval "
                              "(default 10 min) and survives reboots/logout.")
    parser.add_argument("--set-webhook", metavar="URL",
                         help="Save the Discord webhook URL to ~/.config/aktu-circular-bot/webhook_url "
                              "(chmod 600) and exit.")
    parser.add_argument("--set-telegram", nargs=2, metavar=("BOT_TOKEN", "CHAT_ID"),
                         help="Save a Telegram bot token + chat id to ~/.config/aktu-circular-bot/ "
                              "(chmod 600) and exit. Get BOT_TOKEN from @BotFather; CHAT_ID can be "
                              "a numeric id or a public channel's @username.")
    args = parser.parse_args()
    if args.interval < 60:
        parser.error("--interval must be at least 60 seconds")

    # Also start the wizard on a first run from a terminal.
    if args.setup or (not configured_channels() and sys.stdin.isatty() and len(sys.argv) == 1):
        try:
            interactive_setup()
        except (KeyboardInterrupt, EOFError):
            print("\nSetup cancelled.")
        return

    if args.set_webhook:
        set_webhook_url(args.set_webhook)
        return

    if args.set_telegram:
        set_telegram_config(*args.set_telegram)
        return

    if args.install:
        install_service(args.interval)
        return

    if not configured_channels():
        sys.exit("No notification channel configured. Use --set-webhook or --set-telegram first.")

    # Stops cron, the service and manual runs from double-posting.
    lock = open(SEEN_FILE.with_suffix(".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("Another instance is already running.")

    seen = load_seen()
    first_run = seen is None

    if args.bootstrap:
        seen = seen or {}
        latest = baseline(seen)
        save_seen(seen)
        safe_send(send_startup_message, latest)
        print(f"Bootstrapped: {len(seen)} circular(s) marked as seen.")
        return

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    failures = 0
    announced = False
    if not args.once:
        log(f"Started. Checking every {args.interval}s on: {', '.join(configured_channels())}. Ctrl+C to stop.")
    while True:
        log("Checking AKTU for circulars...")
        try:
            if first_run:
                # Nothing is saved until this succeeds, so a failed fetch
                # can never lead to a flood of old circulars later.
                fresh = {}
                latest = baseline(fresh)
                save_seen(fresh)
                seen, first_run = fresh, False
                log(f"First run: marked {len(fresh)} recent circular(s) as seen, posting none of them.")
                safe_send(send_startup_message, latest)
                announced = True
            else:
                run_once(seen)
                if not args.once and not announced:
                    newest = max(seen, key=lambda u: parse_date(seen[u]["date"]) or datetime.min, default=None)
                    latest = {**seen[newest], "pdf_url": newest} if newest else None
                    safe_send(send_startup_message, latest)
                    announced = True
            failures = 0
        except KeyboardInterrupt:
            log("Stopped.")
            return
        except Exception as e:
            # Keep polling; the service log shows what went wrong.
            failures += 1
            print(f"Check failed ({failures} in a row): {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            if args.once:
                sys.exit(1)
        if args.once:
            log("Done.")
            return
        log(f"Next check at {datetime.now() + timedelta(seconds=args.interval):%H:%M:%S}.")
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            log("Stopped.")
            return


if __name__ == "__main__":
    main()
