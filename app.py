import os
import re
import time
import uuid
import asyncio
from urllib.parse import quote
from aiohttp import web
from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.errors import FileReferenceExpiredError
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeVideo

API_ID = int(os.environ.get("API_ID", "0").strip())
API_HASH = os.environ.get("API_HASH", "").strip()
SESSION_STRING = os.environ.get("SESSION_STRING", "").strip()
ACCESS_PIN = os.environ.get("ACCESS_PIN", "1234").strip()
PORT = int(os.environ.get("PORT", "8080").strip())
CHUNK_SIZE = 262144  # 256 KB

VIDEOS = {}
client = None


def parse_tg_link(link: str):
    clean = link.strip().split("?")[0].rstrip("/")
    m = re.search(r"t\.me/c/(\d+)/\d+/(\d+)$", clean)
    if m:
        return int("-100" + m.group(1)), int(m.group(2))
    m = re.search(r"t\.me/c/(\d+)/(\d+)$", clean)
    if m:
        return int("-100" + m.group(1)), int(m.group(2))
    m = re.search(r"t\.me/([A-Za-z0-9_]+)/\d+/(\d+)$", clean)
    if m and m.group(1).lower() != "c":
        return m.group(1), int(m.group(2))
    m = re.search(r"t\.me/([A-Za-z0-9_]+)/(\d+)$", clean)
    if m and m.group(1).lower() != "c":
        return m.group(1), int(m.group(2))
    return None, None


async def fetch_message(chat_id, msg_id):
    try:
        return await client.get_messages(chat_id, ids=msg_id)
    except ValueError:
        await client.get_dialogs(limit=None)
        return await client.get_messages(chat_id, ids=msg_id)


def get_file_meta(msg):
    doc = msg.document
    file_size = doc.size
    mime_type = doc.mime_type or "video/mp4"
    file_name = "lecture_video.mp4"

    for attr in doc.attributes:
        if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
            file_name = attr.file_name
        elif isinstance(attr, DocumentAttributeVideo) and mime_type == "application/octet-stream":
            mime_type = "video/mp4"

    lower_name = file_name.lower()
    if mime_type == "application/octet-stream":
        if lower_name.endswith(".mkv"):
            mime_type = "video/x-matroska"
        elif lower_name.endswith(".webm"):
            mime_type = "video/webm"
        else:
            mime_type = "video/mp4"

    return file_size, mime_type, file_name


async def health_check(request):
    return web.Response(text="OK - TG Streamer Running")


async def api_load_video(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "Invalid request."}, status=400)

    pin = (body.get("pin") or "").strip()
    if ACCESS_PIN and pin != ACCESS_PIN:
        return web.json_response({"ok": False, "error": "Galat PIN! Sahi Access PIN dalein."}, status=401)

    link = (body.get("link") or "").strip()
    chat_id, msg_id = parse_tg_link(link)
    if not chat_id:
        return web.json_response(
            {"ok": False, "error": "Link galat hai. Format: https://t.me/c/123456789/45"},
            status=400,
        )

    try:
        msg = await fetch_message(chat_id, msg_id)
    except Exception as e:
        return web.json_response(
            {"ok": False, "error": f"Channel access nahi mila (pehle join karein): {e}"},
            status=400,
        )

    if not msg or not msg.document:
        return web.json_response(
            {"ok": False, "error": "Is message mein koi video/document nahi hai."},
            status=404,
        )

    file_size, mime_type, file_name = get_file_meta(msg)
    vid_id = uuid.uuid4().hex[:10]

    if len(VIDEOS) >= 100:
        VIDEOS.pop(next(iter(VIDEOS)))

    VIDEOS[vid_id] = {
        "chat_id": chat_id,
        "msg_id": msg_id,
        "msg": msg,
        "fetched_at": time.time(),
        "name": file_name,
        "size": file_size,
        "mime": mime_type,
    }

    size_mb = round(file_size / (1024 * 1024), 2)
    return web.json_response({
        "ok": True,
        "id": vid_id,
        "name": file_name,
        "size_mb": size_mb,
        "mime": mime_type,
        "stream_url": f"/stream/{vid_id}",
    })


async def stream_handler(request):
    vid_id = request.match_info.get("vid_id")
    item = VIDEOS.get(vid_id)
    if not item:
        return web.Response(status=404, text="Video expire ho gaya hai. Web page par dobara link load karein.")

    if time.time() - item["fetched_at"] > 900:
        try:
            refreshed = await fetch_message(item["chat_id"], item["msg_id"])
            if refreshed and refreshed.document:
                item["msg"] = refreshed
                item["fetched_at"] = time.time()
        except Exception:
            pass

    file_size, mime_type, file_name = get_file_meta(item["msg"])
    range_header = request.headers.get("Range")

    start = 0
    end = file_size - 1
    is_range = False

    if range_header:
        m = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
        if m:
            is_range = True
            s_str, e_str = m.groups()
            if s_str and e_str:
                start, end = int(s_str), int(e_str)
            elif s_str:
                start, end = int(s_str), file_size - 1
            elif e_str:
                suffix = int(e_str)
                start = max(0, file_size - suffix)
                end = file_size - 1

    end = min(end, file_size - 1)
    if start < 0 or start >= file_size or start > end:
        return web.Response(status=416, headers={"Content-Range": f"bytes */{file_size}"})

    content_length = end - start + 1
    status_code = 206 if is_range else 200

    safe_ascii = re.sub(r"[^A-Za-z0-9._ -]", "_", file_name).strip() or "video.mp4"
    encoded_name = quote(file_name)

    headers = {
        "Content-Type": mime_type,
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Content-Disposition": f'inline; filename="{safe_ascii}"; filename*=UTF-8\'\'{encoded_name}',
        "Cache-Control": "no-cache",
    }
    if is_range:
        headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"

    resp = web.StreamResponse(status=status_code, headers=headers)
    await resp.prepare(request)

    if request.method == "HEAD":
        return resp

    aligned_offset = (start // CHUNK_SIZE) * CHUNK_SIZE
    skip = start - aligned_offset
    bytes_sent = 0

    for attempt in range(2):
        try:
            doc = item["msg"].document
            async for chunk in client.iter_download(
                doc,
                offset=aligned_offset,
                request_size=CHUNK_SIZE,
                file_size=file_size,
            ):
                if skip > 0:
                    if len(chunk) <= skip:
                        skip -= len(chunk)
                        continue
                    chunk = chunk[skip:]
                    skip = 0

                remaining = content_length - bytes_sent
                if remaining <= 0:
                    break
                if len(chunk) > remaining:
                    chunk = chunk[:remaining]

                await resp.write(chunk)
                bytes_sent += len(chunk)
                if bytes_sent >= content_length:
                    break
            break
        except FileReferenceExpiredError:
            if attempt == 0 and bytes_sent == 0:
                refreshed = await fetch_message(item["chat_id"], item["msg_id"])
                if refreshed and refreshed.document:
                    item["msg"] = refreshed
                    item["fetched_at"] = time.time()
                    continue
            break
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError, OSError):
            break
        except Exception as e:
            print(f"[STREAM ERR] {e}")
            break

    try:
        await resp.write_eof()
    except Exception:
        pass
    return resp


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>TG Cloud Streamer</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
  body { background: #0a0a0c; color: #f2f2f7; min-height: 100vh; padding: 14px; }
  .wrap { max-width: 680px; margin: 0 auto; }
  .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; }
  .header h1 { font-size: 18px; font-weight: 700; }
  .badge { font-size: 11px; background: rgba(10, 132, 255, 0.16); color: #0a84ff; padding: 4px 10px; border-radius: 999px; border: 1px solid rgba(10, 132, 255, 0.35); }
  .card { background: rgba(28, 28, 32, 0.88); border: 1px solid rgba(255,255,255,0.08); border-radius: 14px; padding: 14px; margin-bottom: 14px; }
  .input-col { display: flex; flex-direction: column; gap: 8px; }
  .input-row { display: flex; gap: 8px; }
  input { flex: 1; background: #141418; border: 1px solid rgba(255,255,255,0.12); color: #fff; padding: 12px; border-radius: 10px; font-size: 14px; outline: none; }
  input:focus { border-color: #0a84ff; }
  .pin-box { max-width: 110px; text-align: center; }
  button { background: #0a84ff; color: #fff; border: none; padding: 12px 16px; border-radius: 10px; font-size: 14px; font-weight: 600; cursor: pointer; }
  button:disabled { opacity: 0.5; }
  .status { margin-top: 10px; font-size: 13px; color: #aeaeb2; min-height: 18px; }
  .err { color: #ff453a; }
  .player-box { display: none; }
  .video-wrap { width: 100%; background: #000; overflow: hidden; margin-bottom: 12px; }
  video { width: 100%; max-height: 46vh; display: block; background: #000; }
  .meta { font-size: 14px; font-weight: 600; word-break: break-word; margin-bottom: 4px; }
  .sub { font-size: 12px; color: #8e8e93; margin-bottom: 12px; }
  .speeds { display: flex; gap: 6px; margin-bottom: 12px; flex-wrap: wrap; }
  .spd { background: #1c1c22; color: #d1d1d6; padding: 6px 10px; border-radius: 8px; font-size: 12px; border: 1px solid rgba(255,255,255,0.08); }
  .spd.active { background: #0a84ff; color: #fff; border-color: #0a84ff; }
  .actions { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
  .btn-sec { background: #2c2c34; color: #fff; text-align: center; text-decoration: none; padding: 11px; border-radius: 10px; font-size: 13px; font-weight: 600; display: block; }
  .btn-full { grid-column: 1 / -1; background: #30d158; color: #000; }
  .note { font-size: 12px; color: #8e8e93; margin-top: 10px; line-height: 1.4; }
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <h1>TG Cloud Streamer</h1>
    <span class="badge">24/7 Cloud</span>
  </div>

  <div class="card">
    <div class="input-col">
      <div class="input-row">
        <input id="pinInput" class="pin-box" type="password" placeholder="PIN">
        <input id="linkInput" type="text" placeholder="Private/Public TG video link paste karein...">
      </div>
      <button id="loadBtn" onclick="loadVideo()">Load Stream</button>
    </div>
    <div id="status" class="status">Apna PIN aur Telegram video link daal kar Load dabayein.</div>
  </div>

  <div id="playerBox" class="card player-box">
    <div class="video-wrap">
      <video id="vid" controls playsinline preload="metadata"></video>
    </div>
    <div id="vidName" class="meta"></div>
    <div id="vidSub" class="sub"></div>

    <div class="speeds">
      <button class="spd active" onclick="setSpeed(1, this)">1x</button>
      <button class="spd" onclick="setSpeed(1.25, this)">1.25x</button>
      <button class="spd" onclick="setSpeed(1.5, this)">1.5x</button>
      <button class="spd" onclick="setSpeed(1.75, this)">1.75x</button>
      <button class="spd" onclick="setSpeed(2, this)">2x</button>
    </div>

    <div class="actions">
      <a id="openPlayerBtn" class="btn-sec btn-full" href="#">Open in MX Player / External Player</a>
      <a id="vlcBtn" class="btn-sec" href="#">Open in VLC</a>
      <button class="btn-sec" onclick="copyStreamUrl()">Copy Stream Link</button>
    </div>
    <div class="note">Tip: Agar .mkv video mein browser par audio na aaye, toh upar <b>Open in MX Player</b> ya <b>Copy Stream Link</b> use karein.</div>
  </div>
</div>

<script>
let currentStreamUrl = "";
const savedPin = localStorage.getItem("tg_stream_pin");
if (savedPin) document.getElementById("pinInput").value = savedPin;

async function loadVideo() {
  const pin = document.getElementById("pinInput").value.trim();
  const input = document.getElementById("linkInput");
  const btn = document.getElementById("loadBtn");
  const status = document.getElementById("status");
  const link = input.value.trim();

  if (!link) {
    status.innerHTML = '<span class="err">Pehle Telegram video link paste karein.</span>';
    return;
  }

  localStorage.setItem("tg_stream_pin", pin);
  btn.disabled = true;
  status.textContent = "Cloud server se video fetch ho raha hai...";

  try {
    const res = await fetch("/api/load", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pin, link })
    });
    const data = await res.json();
    if (!data.ok) {
      status.innerHTML = '<span class="err">' + data.error + '</span>';
      return;
    }

    status.textContent = "Ready! Neeche play karein ya MX Player mein kholein.";
    currentStreamUrl = window.location.origin + data.stream_url;
    const hostPath = window.location.host + data.stream_url;
    const proto = window.location.protocol.replace(":", "");

    document.getElementById("playerBox").style.display = "block";
    document.getElementById("vidName").textContent = data.name;
    document.getElementById("vidSub").textContent = data.size_mb + " MB  |  " + data.mime;

    const v = document.getElementById("vid");
    v.src = currentStreamUrl;
    v.load();

    document.getElementById("openPlayerBtn").href =
      "intent://" + hostPath + "#Intent;action=android.intent.action.VIEW;type=video/*;scheme=" + proto + ";end";
    document.getElementById("vlcBtn").href = "vlc://" + currentStreamUrl;
    input.value = "";
  } catch (e) {
    status.innerHTML = '<span class="err">Server connect nahi hua. 30 sec baad dobara try karein.</span>';
  } finally {
    btn.disabled = false;
  }
}

function setSpeed(rate, el) {
  document.getElementById("vid").playbackRate = rate;
  document.querySelectorAll(".spd").forEach(b => b.classList.remove("active"));
  el.classList.add("active");
}

function copyStreamUrl() {
  if (!currentStreamUrl) return;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(currentStreamUrl).then(() => alert("Stream link copy ho gaya!"));
  } else {
    const t = document.createElement("textarea");
    t.value = currentStreamUrl;
    document.body.appendChild(t);
    t.select();
    document.execCommand("copy");
    document.body.removeChild(t);
    alert("Stream link copy ho gaya!");
  }
}
</script>
</body>
</html>
"""


async def index_handler(request):
    return web.Response(text=HTML_PAGE, content_type="text/html")


async def main():
    global client
    if not API_ID or not API_HASH or not SESSION_STRING:
        raise RuntimeError("API_ID, API_HASH, aur SESSION_STRING Environment Variables set karein!")

    client = TelegramClient(
        StringSession(SESSION_STRING),
        API_ID,
        API_HASH,
        device_model="TG Cloud Streamer",
        system_version="Linux Cloud",
        app_version="2.1.0",
        lang_code="en",
        system_lang_code="en",
    )

    await client.connect()
    if not await client.is_user_authorized():
        raise RuntimeError("SESSION_STRING invalid ya expire hai. Nayi session string generate karke Render mein dalein.")

    me = await client.get_me()
    print(f"[CLOUD READY] Connected as {me.first_name} on port {PORT}")

    app = web.Application()
    app.router.add_get("/", index_handler)
    app.router.add_get("/health", health_check)
    app.router.add_post("/api/load", api_load_video)
    app.router.add_get("/stream/{vid_id}", stream_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
