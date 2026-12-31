"""Playlist mode and the video player page (speed up to 4x).

A playlist is saved as one message in BIN_CHANNEL, so its link survives
restarts and works on every server.
"""
import html
import json

from aiohttp import web
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import cluster

app = None  # the running bot module, set by setup()
sessions: dict = {}  # user_id -> {"items": [(incoming_id, channel_id)], "pending": n}
MAX_ITEMS = 100

PAGE = """<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/plyr@3.7.8/dist/plyr.css">
<style>
 *{box-sizing:border-box;margin:0;padding:0}
 body{background:#0f172a;color:#f8fafc;font-family:-apple-system,Segoe UI,Roboto,sans-serif;padding:12px}
 .wrap{max-width:900px;margin:0 auto}
 .card{background:#1e293b;border-radius:12px;overflow:hidden;margin-bottom:14px}
 #title{color:#38bdf8;font-size:1.05rem;padding:12px 15px;word-break:break-word}
 .meta{display:flex;justify-content:space-between;align-items:center;padding:10px 15px}
 .dl{background:#0284c7;color:#fff;text-decoration:none;padding:8px 14px;border-radius:6px;font-weight:600}
 #list{max-height:380px;overflow-y:auto;padding:8px}
 .item{display:block;width:100%;text-align:left;background:#0f172a;color:#e2e8f0;border:1px solid transparent;
       border-radius:8px;padding:10px;margin-bottom:8px;cursor:pointer;word-break:break-word}
 .item.active{border-color:#38bdf8}
</style></head><body><div class="wrap">
<div class="card">
 <div id="title"></div>
 <video id="player" controls playsinline preload="metadata"></video>
 <div class="meta"><span id="size"></span><a class="dl" id="dl">⬇️ Download</a></div>
</div>
<div class="card" id="box"><div id="list"></div></div>
</div>
<script src="https://cdn.jsdelivr.net/npm/plyr@3.7.8/dist/plyr.polyfilled.min.js"></script>
<script>
var items = __ITEMS__, index = 0, speed = 3;
var el = document.getElementById('player');
el.src = items[0].src;
if (window.Plyr) {
  new Plyr(el, {
    controls: ['play-large','play','progress','current-time','duration','mute','volume','settings','pip','fullscreen'],
    settings: ['speed'],
    speed: { selected: speed, options: [0.5,0.75,1,1.25,1.5,1.75,2,2.5,3,3.5,4] },
    keyboard: { focused: true, global: true }
  });
}
el.addEventListener('loadedmetadata', function () { el.playbackRate = speed; });
el.addEventListener('ratechange', function () { if (el.readyState > 0) speed = el.playbackRate; });
el.addEventListener('ended', function () { if (index < items.length - 1) show(index + 1, true); });
var list = document.getElementById('list');
if (items.length < 2) document.getElementById('box').style.display = 'none';
items.forEach(function (item, i) {
  var button = document.createElement('button');
  button.className = 'item';
  button.textContent = (i + 1) + '. ' + item.title + ' (' + item.size + ')';
  button.onclick = function () { show(i, true); };
  list.appendChild(button);
});
function show(i, play) {
  var changed = i !== index;
  index = i;
  var item = items[i];
  if (changed) { el.src = item.src; el.load(); }
  document.getElementById('title').textContent = item.title;
  document.getElementById('size').textContent = 'Size: ' + item.size;
  document.getElementById('dl').href = item.download;
  Array.prototype.forEach.call(list.children, function (b, n) { b.classList.toggle('active', n === i); });
  if (play) el.play();
}
show(0, false);
</script></body></html>"""


def setup(bot_module):
    global app
    app = bot_module


def item(msg_id: int, info: dict) -> dict:
    path = f"{msg_id}/{info['hash']}"
    return {"title": info["name"], "size": app.human_size(info["size"]),
            "src": f"/stream/{path}", "download": f"/dl/{path}"}


def render(title: str, items: list) -> web.Response:
    data = json.dumps(items).replace("<", "\\u003c")  # safe inside <script>
    page = PAGE.replace("__TITLE__", html.escape(title)).replace("__ITEMS__", data)
    return web.Response(text=page, content_type="text/html")


async def load(playlist_id: int) -> list:
    """[(channel_msg_id, info)] for the videos still in BIN_CHANNEL."""
    data = await cluster.read(playlist_id)
    if not data or not data.get("v"):
        return []
    try:
        messages = await app.tg.get_messages(app.BIN_CHANNEL, data["v"])
    except Exception as exc:
        app.log.warning("Cannot load playlist %s: %s", playlist_id, exc)
        return []
    out = []
    for msg in messages:
        info = app.build_info(msg) if msg and not msg.empty else None
        if info:
            app._cache[msg.id] = info
            out.append((msg.id, info))
    return out


async def page_handler(request: web.Request):
    if await cluster.mode(cluster.SERVER_ID) == "off":
        raise web.HTTPServiceUnavailable(text="This server is turned off")
    try:
        playlist_id = int(request.match_info["msg_id"])
    except ValueError:
        raise web.HTTPNotFound()
    if not cluster.hash_ok_playlist(request.match_info["hash"], playlist_id):
        raise web.HTTPNotFound(text="Playlist not found")
    videos = await load(playlist_id)
    if not videos:
        raise web.HTTPNotFound(text="Playlist not found")
    return render("Playlist", [item(i, info) for i, info in videos])


# --- Telegram -----------------------------------------------------------------
def allowed(user) -> bool:
    return bool(user) and (not app.ALLOWED_USERS or user.id in app.ALLOWED_USERS)


async def playlist_handler(client, message):
    if not allowed(message.from_user):
        return await message.reply_text("⛔ You are not allowed to use this bot.")
    sessions[message.from_user.id] = {"items": [], "pending": 0}
    await message.reply_text("🎬 Playlist mode started.\nSend or forward your videos, then send /done.")


async def cancel_handler(client, message):
    if message.from_user and sessions.pop(message.from_user.id, None):
        await message.reply_text("🗑 Playlist cancelled.")
    else:
        await message.reply_text("There is no active playlist.")


async def add(client, message):
    """Called by the file handler while the user is in playlist mode."""
    session = sessions[message.from_user.id]
    if len(session["items"]) + session["pending"] >= MAX_ITEMS:
        return await message.reply_text(f"A playlist can hold {MAX_ITEMS} videos. Send /done.")
    session["pending"] += 1
    try:
        media = app.get_media(message)
        if not (getattr(media, "mime_type", "") or "").startswith("video/"):
            return await message.reply_text("Only videos can be added to a playlist.")
        log_msg = await message.copy(app.BIN_CHANNEL)
        session["items"].append((message.id, log_msg.id))
        await message.reply_text(
            f"✅ Video #{len(session['items'])} added. Send more or /done.", quote=True)
    except Exception as exc:
        app.log.warning("Playlist add failed: %s", exc)
        await message.reply_text("❌ Could not add this video. Please send it again.", quote=True)
    finally:
        session["pending"] -= 1


async def servers() -> list:
    return await cluster.active_servers(
        app.BASE_URL, lambda raw: app.format_base_url(raw, app.PORT))


async def done_handler(client, message):
    user = message.from_user
    session = sessions.get(user.id) if user else None
    if not session:
        return await message.reply_text("No active playlist. Send /playlist first.")
    if session["pending"]:
        return await message.reply_text("⏳ Still adding videos. Send /done again in a moment.")
    if not session["items"]:
        return await message.reply_text("The playlist is empty. Send some videos first.")
    active = await servers()
    if not active:
        return await message.reply_text("⛔ All servers are off. Use /servers to turn one on.")
    ids = [channel_id for _, channel_id in sorted(session["items"])]  # the order you sent them
    playlist_id = await cluster.create("PLAYLIST", {"v": ids})
    sessions.pop(user.id, None)
    path = f"pl/{playlist_id}/{cluster.playlist_hash(playlist_id)}"
    rows = [[InlineKeyboardButton(f"▶️ Playlist-{i}{' ✅' if best else ''}", url=f"{url}/{path}")]
            for i, url, best in active]
    rows.append([InlineKeyboardButton(cluster.COPY_LABEL, callback_data=f"plcopy:{playlist_id}")])
    await message.reply_text(
        f"🎉 Playlist created: {len(ids)} videos", reply_markup=InlineKeyboardMarkup(rows))


async def copy_callback(client, query):
    """All download links of a playlist, split evenly between the active servers."""
    if not allowed(query.from_user):
        return await query.answer("Not allowed", show_alert=True)
    await query.answer()
    videos = await load(int(query.data.split(":")[1]))
    active = await servers()
    if not videos or not active:
        return await query.message.reply_text("No links available.")
    links = [f"{active[n % len(active)][1]}/dl/{i}/{info['hash']}"
             for n, (i, info) in enumerate(videos)]
    block = []
    for link in links:
        if block and len("\n".join(block + [link])) > 3900:  # Telegram message limit
            await query.message.reply_text("```\n" + "\n".join(block) + "\n```")
            block = []
        block.append(link)
    await query.message.reply_text("```\n" + "\n".join(block) + "\n```")
