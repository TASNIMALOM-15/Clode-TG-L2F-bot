"""Multi-server support: secure link hashes, on/off control, bandwidth stats.

SERVER_ID=1 is the master (answers Telegram). Others only serve files.
All shared state lives in BIN_CHANNEL messages, because Render wipes its disk:
  control message : {"stats": {"1": msg_id, ...}, "mode": {"2": "off", ...}}
  one stats message per server : {"m": {month: bytes}, "d": {day: bytes}}
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time

import aiohttp
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import videoshare

log = logging.getLogger("cluster")

SERVER_ID = int(os.environ.get("SERVER_ID") or 1)
IS_MASTER = SERVER_ID == 1
PEER_URLS = [u.strip() for u in os.environ.get("PEER_URLS", "").split(",") if u.strip()]
LINK_SECRET = os.environ.get("LINK_SECRET", "").strip()
ALLOW_OLD_LINKS = os.environ.get("ALLOW_OLD_LINKS", "").lower() == "true"
CONTROL_MSG_ID = int(os.environ.get("CONTROL_MSG_ID") or 0)
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x}
INCLUDED_GB = float(os.environ.get("INCLUDED_GB") or 25)
PRICE_PER_GB = float(os.environ.get("PRICE_PER_GB") or 0.15)
GB = 1024**3
MODES = {"on": "✅ On", "nolink": "🔗 No new links", "off": "⛔ Off"}

tg = None
channel = 0
_pending: dict = {}
_control = {"stats": {}, "mode": {}}
_control_at = 0.0
_lock: asyncio.Lock = None


def setup(client, channel_id: int):
    global tg, channel, _lock
    tg, channel, _lock = client, channel_id, asyncio.Lock()


# --- links -------------------------------------------------------------------
def link_hash(msg_id: int, unique_id: str) -> str:
    data = f"{msg_id}:{unique_id}".encode()
    return hmac.new(LINK_SECRET.encode(), data, hashlib.sha256).hexdigest()[:24]


def hash_ok(given: str, info: dict) -> bool:
    good = [info["hash"]] + ([info["old_hash"]] if ALLOW_OLD_LINKS else [])
    return any(hmac.compare_digest(given.encode(), g.encode()) for g in good)


def playlist_hash(msg_id: int) -> str:
    return link_hash(msg_id, "playlist")


def hash_ok_playlist(given: str, msg_id: int) -> bool:
    return hmac.compare_digest(given.encode(), playlist_hash(msg_id).encode())


# --- channel storage ---------------------------------------------------------
def parse(msg) -> dict | None:
    try:
        return json.loads(msg.text.split("\n", 1)[1])
    except Exception:
        return None


async def read(msg_id: int) -> dict | None:
    """None means 'could not read' - callers must then not overwrite."""
    try:
        return parse(await tg.get_messages(channel, msg_id))
    except Exception as exc:
        log.warning("Cannot read message %s: %s", msg_id, exc)
        return None


async def write(msg_id: int, title: str, data: dict):
    await tg.edit_message_text(channel, msg_id, f"{title}\n" + json.dumps(data, separators=(",", ":")))


async def create(title: str, data: dict) -> int:
    msg = await tg.send_message(channel, f"{title}\n" + json.dumps(data, separators=(",", ":")))
    return msg.id


async def control(fresh: bool = False) -> dict:
    """Cached 30s. On a read error the last known state is kept."""
    global _control, _control_at
    if CONTROL_MSG_ID and (fresh or time.time() - _control_at > 30):
        data = await read(CONTROL_MSG_ID)
        if data is not None:
            _control = data
        _control_at = time.time()
    return _control


async def mode(server_id: int) -> str:
    return (await control())["mode"].get(str(server_id), "on")


# --- bandwidth ---------------------------------------------------------------
def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def count_bytes(n: int):
    _pending[today()] = _pending.get(today(), 0) + n


def merge(data: dict, days: dict) -> dict:
    for day, n in days.items():
        data["d"][day] = data["d"].get(day, 0) + n
        data["m"][day[:7]] = data["m"].get(day[:7], 0) + n
    data["d"] = dict(sorted(data["d"].items())[-31:])
    data["m"] = dict(sorted(data["m"].items())[-24:])
    return data


async def flush():
    """Read-add-write, so old and new instances during a deploy don't clash."""
    async with _lock:
        msg_id = (await control())["stats"].get(str(SERVER_ID))
        if not msg_id or not _pending:
            return
        data = await read(msg_id)
        if data is None:
            return
        batch = dict(_pending)
        _pending.clear()
        try:
            await write(msg_id, f"BWSTATS {SERVER_ID}", merge(data, batch))
        except Exception as exc:
            log.warning("Saving stats failed: %s", exc)
            for day, n in batch.items():
                _pending[day] = _pending.get(day, 0) + n


async def flush_loop():
    while True:
        await asyncio.sleep(300)
        try:
            await flush()
        except Exception as exc:
            log.warning("Flush failed: %s", exc)


async def all_stats() -> dict:
    """{server_id: stats or None}, fetched in one Telegram call."""
    ids = (await control(fresh=True))["stats"]
    if not ids:
        return {}
    try:
        msgs = await tg.get_messages(channel, list(ids.values()))
    except Exception as exc:
        log.warning("Cannot read stats: %s", exc)
        return {}
    out = {int(k): parse(m) for k, m in zip(ids, msgs)}
    if out.get(SERVER_ID) is not None:
        merge(out[SERVER_ID], dict(_pending))
    return out


# --- master: buttons ---------------------------------------------------------
async def active_servers(base_url: str, format_url) -> list:
    """[(server_id, url, is_least_used)] for servers that accept new links."""
    urls = [base_url] + [format_url(u) for u in PEER_URLS]
    await control(fresh=True)
    active = [(i, url) for i, url in enumerate(urls, 1) if await mode(i) == "on"]
    stats = await all_stats()
    month = today()[:7]
    used = {i: stats[i]["m"].get(month, 0) for i, _ in active if stats.get(i) is not None}
    best = min(used, key=used.get) if len(used) > 1 else None
    return [(i, url, i == best) for i, url in active]


async def link_keyboard(base_url: str, path: str, format_url) -> list:
    """One [Download-N, Watch-N] row per enabled server; ✅ = least used."""
    return [
        (f"⬇️ Download-{i}{' ✅' if best else ''}", f"{url}/dl/{path}",
         f"▶️ Watch-{i}{' ✅' if best else ''}", f"{url}/watch/{path}")
        for i, url, best in await active_servers(base_url, format_url)
    ]


# --- master: copy all download links ------------------------------------------
COPY_LABEL = "📋 Copy All Download Links"


async def add_copy_button(chat_id: int, message_id: int, links: list, vs_url: str = None):
    """Swap the fallback button for Telegram's one-tap copy button.

    Pyrogram 2.0.106 lacks this button type, so ask the Bot API directly.
    It allows 256 characters; beyond that, or on failure, the fallback stays.
    """
    text = "\n".join(du for _, du, _, _ in links)
    if len(text) > 256:
        return
    rows = [[{"text": d, "url": du}, {"text": w, "url": wu}] for d, du, w, wu in links]
    rows.append([{"text": COPY_LABEL, "copy_text": {"text": text}}])
    if vs_url:
        rows.append([{"text": videoshare.LABEL, "web_app": {"url": vs_url}}])
    url = f"https://api.telegram.org/bot{os.environ['BOT_TOKEN'].strip()}/editMessageReplyMarkup"
    body = {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": rows}}
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=body) as response:
                if response.status != 200:
                    log.warning("Copy button not added: HTTP %s", response.status)
    except Exception as exc:  # do not log the URL: it contains the token
        log.warning("Copy button not added: %s", type(exc).__name__)


async def copy_callback(client, query):
    """Fallback: send the links as a code block (tap it to copy)."""
    links = [
        b.url for row in query.message.reply_markup.inline_keyboard
        for b in row if b.url and "/dl/" in b.url
    ]
    await query.answer()
    await query.message.reply_text("```\n" + "\n".join(links) + "\n```")


# --- master: admin commands --------------------------------------------------
def is_admin(user) -> bool:
    return bool(user and user.id in ADMIN_IDS)


async def deny(message):
    uid = message.from_user.id if message.from_user else "?"
    await message.reply_text(f"⛔ Admin only. Your ID: `{uid}` (add it to ADMIN_IDS)")


async def setup_handler(client, message):
    global CONTROL_MSG_ID, _control
    if not is_admin(message.from_user):
        return await deny(message)
    async with _lock:
        if CONTROL_MSG_ID:
            data = await read(CONTROL_MSG_ID)
            if data is None:
                return await message.reply_text("❌ Cannot read CONTROL_MSG_ID. Check that the value is correct.")
        else:
            data = {"stats": {}, "mode": {}}
        for i in range(1, len(PEER_URLS) + 2):
            if str(i) not in data["stats"]:
                data["stats"][str(i)] = await create(f"BWSTATS {i}", {"m": {}, "d": {}})
        if CONTROL_MSG_ID:
            try:
                await write(CONTROL_MSG_ID, "CONTROL", data)
            except Exception as exc:
                log.info("Control message unchanged: %s", exc)
        else:
            CONTROL_MSG_ID = await create("CONTROL", data)
        _control = data
    await message.reply_text(
        f"✅ {len(data['stats'])} servers ready. Add this to **every** Render service and redeploy:\n"
        f"`CONTROL_MSG_ID={CONTROL_MSG_ID}`"
    )


async def panel() -> tuple:
    await control(fresh=True)
    lines, rows = ["⚙️ **Server Control**"], []
    for i in range(1, len(PEER_URLS) + 2):
        current = await mode(i)
        lines.append(f"Server {i}: {MODES[current]}")
        rows.append([
            InlineKeyboardButton(("● " if m == current else "") + f"{i} {label.split()[0]}",
                                 callback_data=f"srv:{i}:{m}")
            for m, label in MODES.items()
        ])
    lines.append("\n✅ On · 🔗 No new links · ⛔ Off")
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def servers_handler(client, message):
    if not is_admin(message.from_user):
        return await deny(message)
    if not CONTROL_MSG_ID:
        return await message.reply_text("Run /setup first.")
    text, keyboard = await panel()
    await message.reply_text(text, reply_markup=keyboard)


async def mode_callback(client, query):
    global _control
    if not is_admin(query.from_user):
        return await query.answer("Not allowed", show_alert=True)
    _, server_id, new_mode = query.data.split(":")
    async with _lock:
        data = await read(CONTROL_MSG_ID)
        if data is None or new_mode not in MODES:
            return await query.answer("Could not save, please try again", show_alert=True)
        if data["mode"].get(server_id, "on") != new_mode:
            data["mode"][server_id] = new_mode
            await write(CONTROL_MSG_ID, "CONTROL", data)
        _control = data
    await query.answer("✅ Saved")
    text, keyboard = await panel()
    try:
        await query.message.edit_text(text, reply_markup=keyboard)
    except Exception:
        pass  # nothing changed


def human(n: int) -> str:
    return f"{n / GB:.2f} GB"


async def usage_handler(client, message):
    if not is_admin(message.from_user):
        return await deny(message)
    await flush()
    stats = await all_stats()
    if not stats:
        return await message.reply_text("No data. Run /setup first.")
    day, month = today(), today()[:7]
    lines, history = ["📊 **Bandwidth (estimated, UTC)**"], {}
    for i, data in sorted(stats.items()):
        if data is None:
            lines.append(f"\n**Server {i}**: could not read data")
            continue
        used = data["m"].get(month, 0)
        cost = max(used / GB - INCLUDED_GB, 0) * PRICE_PER_GB
        lines.append(f"\n**Server {i}**\nToday: `{human(data['d'].get(day, 0))}`\n"
                     f"This month: `{human(used)}`\nExtra charge: `${cost:.2f}`")
        for m, n in data["m"].items():
            history.setdefault(m, {})[i] = n
    if history:
        lines.append("\n🗓 **History**")
        for m in sorted(history, reverse=True)[:12]:
            parts = " | ".join(f"{i}: {human(n)}" for i, n in sorted(history[m].items()))
            lines.append(f"`{m}` — {parts} | Total: {human(sum(history[m].values()))}")
    await message.reply_text("\n".join(lines))


async def setusage_handler(client, message):
    """/setusage 2026-11 512 2  (month, GB, server)"""
    if not is_admin(message.from_user):
        return await deny(message)
    try:
        _, month, gb, server_id = message.text.split()
        assert re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month)
        value = int(float(gb) * GB)
        assert value >= 0
        msg_id = (await control(fresh=True))["stats"][server_id]
    except Exception:
        return await message.reply_text("Usage: `/setusage 2026-11 512 2` (month, GB, server). Run /setup first.")
    async with _lock:
        data = await read(msg_id)
        if data is None:
            return await message.reply_text("Could not read data, please try again.")
        data["m"][month] = value
        await write(msg_id, f"BWSTATS {server_id}", merge(data, {}))
    await message.reply_text(f"✅ Server {server_id}: {month} = {human(value)}")
