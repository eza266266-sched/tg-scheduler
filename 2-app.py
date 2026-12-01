# -*- coding: utf-8 -*-
"""Personal scheduler (Telethon, own account). Targets: own channel(s), groups he admins, small private groups
he is a member of, added manually. Panel = Saved Messages. No auto-join, no retries on errors."""
import os, re, sqlite3, asyncio, logging, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from telethon import TelegramClient, events
from telethon.sessions import StringSession

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("sched")
API_ID, API_HASH = int(os.environ.get("API_ID", "0")), os.environ.get("API_HASH", "")
SESSION = os.environ.get("SESSION", "")
CHANNEL = os.environ.get("CHANNEL", "")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Baghdad"))
DB = os.environ.get("DB_PATH", "data.db")
MAX_PER_DAY = int(os.environ.get("MAX_PER_DAY", "20"))   # default (own channel) daily cap
MIN_GAP = int(os.environ.get("MIN_GAP_SECONDS", "30"))
MAX_TARGETS = int(os.environ.get("MAX_TARGETS", "10"))
GROUP_DAY_CAP = int(os.environ.get("GROUP_DAY_CAP", "3"))
TEST_MAX_COUNT = int(os.environ.get("TEST_MAX_COUNT", "10"))
WATCH_PER_DAY = int(os.environ.get("WATCH_PER_DAY", "20"))
FRIENDS_MAX = int(os.environ.get("FRIENDS_MAX", "30"))
JOIN_PER_DAY = int(os.environ.get("JOIN_PER_DAY", "5"))
TEST_PER_DAY = int(os.environ.get("TEST_PER_DAY", "2"))
TEST_MIN_GAP = max(MIN_GAP, int(os.environ.get("TEST_MIN_GAP_SECONDS", "30")))
PREFIX = "#post"

DATABASE_URL = os.environ.get("DATABASE_URL", "")


class DB_:
    """Tiny wrapper: SQLite file by default, Postgres when DATABASE_URL is set."""
    def __init__(self):
        self.pg = DATABASE_URL.startswith("postgres")
        if self.pg:
            import psycopg2, psycopg2.extras
            self.psy = psycopg2
            self.conn = psycopg2.connect(DATABASE_URL.replace("postgres://", "postgresql://", 1))
            self.conn.autocommit = True
        else:
            self.conn = sqlite3.connect(DB)
            self.conn.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        if self.pg:
            sql = sql.replace("?", "%s").replace("INSERT OR REPLACE INTO settings VALUES(%s,%s)",
                  "INSERT INTO settings VALUES(%s,%s) ON CONFLICT (k) DO UPDATE SET v=EXCLUDED.v")
            import psycopg2.extras
            for _ in range(2):
                try:
                    cur = self.conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                    cur.execute(sql, params)
                    return cur
                except (self.psy.OperationalError, self.psy.InterfaceError):
                    self.conn = self.psy.connect(DATABASE_URL.replace("postgres://", "postgresql://", 1))
                    self.conn.autocommit = True
            raise
        return self.conn.execute(sql, params)

    def insert_id(self, sql, params=()):
        if self.pg:
            return self.execute(sql.replace("?", "%s") + " RETURNING id", params).fetchone()["id"]
        return self.conn.execute(sql, params).lastrowid

    def commit(self):
        if not self.pg: self.conn.commit()

    def script(self, text):
        for stmt in [x for x in text.split(";") if x.strip()]:
            if self.pg:
                stmt = stmt.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY").replace("ts INTEGER", "ts BIGINT")
            self.execute(stmt)
        self.commit()


db = DB_()
db.script("""
CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY AUTOINCREMENT, media_msg INTEGER, body TEXT DEFAULT '',
  ts INTEGER, status TEXT DEFAULT 'draft', error TEXT DEFAULT '', targets TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS targets(id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT, name TEXT, is_default INTEGER DEFAULT 0,
  paused INTEGER DEFAULT 0, day_cap INTEGER DEFAULT 3, note TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS sends(post_id INTEGER, target_id INTEGER, ts BIGINT);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS tests(target_id INTEGER, ts BIGINT);
CREATE TABLE IF NOT EXISTS jq(id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT, name TEXT, status TEXT, note TEXT DEFAULT '', ts BIGINT);
CREATE TABLE IF NOT EXISTS joins(id INTEGER PRIMARY KEY AUTOINCREMENT, ts BIGINT, ref TEXT, name TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS testlog(id INTEGER PRIMARY KEY AUTOINCREMENT, target_id INTEGER, name TEXT, ts BIGINT, requested INTEGER, sent INTEGER DEFAULT 0, errors INTEGER DEFAULT 0, floods INTEGER DEFAULT 0, paused INTEGER DEFAULT 0, status TEXT DEFAULT 'running', note TEXT DEFAULT '')
""")
if db.pg:
    db.execute("ALTER TABLE posts ALTER COLUMN media_msg TYPE BIGINT")


def now(): return int(time.time())
def fmt(ts): return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M") if ts else "-"
def paused():
    r = db.execute("SELECT v FROM settings WHERE k='paused'").fetchone()
    return bool(r and r["v"] == "1")
def set_paused(v):
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("paused", "1" if v else "0")); db.commit()
def ent_ref(ref): return int(ref) if ref.lstrip("-").isdigit() else ref


def parse_time(t):
    t = t.strip().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    m = re.fullmatch(r"\+(\d+)\s*([mhd])", t)
    if m:
        return now() + int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", t)
    if m:
        loc = datetime.now(TZ).replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        if loc <= datetime.now(TZ): loc += timedelta(days=1)
        return int(loc.timestamp())
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})", t)
    if m:
        y, mo, d, h, mi = map(int, m.groups())
        return int(datetime(y, mo, d, h, mi, tzinfo=TZ).timestamp())
    return None


HELP = ("لوحة الجدولة (الرسائل المحفوظة) 📅\n\n"
        "إنشاء منشور: أرسل هنا نصاً أو صورة أو فيديو، وأول كلمة بالنص/الكابشن #post\n"
        "مثال: #post نص المنشور\nبعدها أرسل وقت النشر: 18:30 أو 2026-12-01 18:30 أو +2h\n"
        "لهدف معين: #post>2,3 نص (بدون رقم = الأهداف الافتراضية)\n\n"
        "/list المجدولة\n/sent المنشورة\n/time رقم وقت\n/text رقم نص جديد\n"
        "/pause رقم  /resume رقم  /del رقم  /now رقم\n/pauseall  /resumeall  /status\n"
        "/test رقم_الهدف عدد (اختبار قصير محدود، فقط بمجموعاتك كمشرف)\n/stop  /testlog\n(الصق رابط t.me بالرسائل المحفوظة للانضمام)  /watchgroup رقم_هدف|off  /queue  /approve  /autoapprove on|off  /friendsgroup رقم  /joinoff  /joinresume  /joindry [off]  /joinlog  /joinresume\n/targets  /addtarget @اسم_أو_رقم  /deltarget رقم  /resumetarget رقم  /setdefault رقم")


def label(r):
    st = {"draft": "مسودة", "scheduled": "مجدول", "paused": "موقوف", "sent": "منشور", "failed": "فشل"}[r["status"]]
    return f"#{r['id']} {'🖼 ' if r['media_msg'] else '📝 '}[{st}] {fmt(r['ts'])}\n{(r['body'] or '')[:50]}"


last_sent = 0.0
LINK_RE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/(?:\+|joinchat/)?[\w-]+", re.I)


def norm_link(x):
    x = x.strip().rstrip("/.,)")
    x = re.sub(r"^https?://", "", x, flags=re.I).lower() if False else re.sub(r"^https?://", "", x, flags=re.I)
    return x


HALT_ERRS = ("FloodWait", "PeerFlood", "UserDeactivated", "AuthKey", "Restrict", "Banned", "ChannelsTooMuch", "UserBannedInChannel")


def join_blocked():
    return get_set("join_off", 0) == 1 or get_set("join_halt", 0) == 1


async def validate_and_queue(client, raw, notify):
    """Watched group: validate a channel link and add it to the review queue. Never joins."""
    from telethon.tl.types import Channel
    from telethon.errors import UserNotParticipantError
    ref = norm_link(raw)
    key = ref.lower()
    if db.execute("SELECT 1 FROM jq WHERE lower(ref)=?", (key,)).fetchone():
        return  # dedupe
    if db.execute("SELECT count(*) c FROM jq WHERE ts>?", (now() - 86400,)).fetchone()["c"] >= WATCH_PER_DAY:
        return
    def add(status, name="", note=""):
        db.execute("INSERT INTO jq(ref,name,status,note,ts) VALUES(?,?,?,?,?)", (ref, name, status, note, now())); db.commit()
    uname = re.sub(r"^(?:t\.me|telegram\.me)/", "@", ref, flags=re.I)
    try:
        e = await client.get_entity(ent_ref(uname))
    except Exception as ex:
        add("skipped", "", "invalid: " + type(ex).__name__); return
    if not (isinstance(e, Channel) and getattr(e, "broadcast", False)):
        add("skipped", getattr(e, "title", "") or "", "not a public channel"); return
    try:
        await client.get_permissions(e, "me")
        add("skipped", e.title, "already joined"); return
    except UserNotParticipantError:
        pass
    except Exception as ex:
        add("skipped", e.title, "check failed: " + type(ex).__name__); return
    if get_set("auto_approve", 0) == 1:
        add("approved", e.title, "auto")
        await notify(f"موافقة تلقائية: {e.title}")
        await process_approved(client, notify)
    else:
        add("pending", e.title)
        await notify(f"رابط قناة جديد بانتظار موافقتك: {e.title}. شوف /queue")


async def process_approved(client, notify=None):
    """Join approved queue items within the daily cap. Stops on any flood/restriction."""
    if join_blocked(): return
    from telethon.tl.functions.channels import JoinChannelRequest
    dry = get_set("join_dry", 0) == 1
    while True:
        if join_blocked(): return
        done = db.execute("SELECT count(*) c FROM jq WHERE status IN ('joined','simulated') AND ts>?", (now() - 86400,)).fetchone()["c"]
        if done >= (20 if dry else JOIN_PER_DAY): return
        r = db.execute("SELECT * FROM jq WHERE status='approved' ORDER BY id LIMIT 1").fetchone()
        if not r: return
        if dry:
            db.execute("UPDATE jq SET status='simulated', ts=? WHERE id=?", (now(), r["id"])); db.commit(); continue
        try:
            uname = re.sub(r"^(?:t\.me|telegram\.me)/", "@", r["ref"], flags=re.I)
            e = await client.get_entity(ent_ref(uname))
            await client(JoinChannelRequest(e))
            db.execute("UPDATE jq SET status='joined', ts=? WHERE id=?", (now(), r["id"])); db.commit()
            if notify: await notify(f"تم الانضمام إلى: {r['name']}")
        except Exception as ex:
            n = type(ex).__name__
            db.execute("UPDATE jq SET status='failed', note=?, ts=? WHERE id=?", (n, now(), r["id"])); db.commit()
            if any(h in n for h in HALT_ERRS):
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("join_halt", "1")); db.commit()
                if notify: await notify("توقف الانضمام بسبب قيد/Flood من تلغرام: " + n + ". للاستئناف: /joinresume")
                return
        await asyncio.sleep(20)


async def friends_ok(client, ent):
    from telethon.tl.types import Channel, Chat
    if isinstance(ent, Channel):
        if getattr(ent, "broadcast", False): return False, "هذي قناة وليست مجموعة"
        if getattr(ent, "username", None): return False, "المجموعة عامة (لها يوزر)"
    elif not isinstance(ent, Chat): return False, "ليست مجموعة"
    try:
        n = (await client.get_participants(ent, limit=0)).total
    except Exception as ex:
        return False, "تعذر عد الأعضاء: " + type(ex).__name__
    if n > FRIENDS_MAX: return False, f"عدد الأعضاء {n} أكبر من الحد {FRIENDS_MAX}"
    return True, ""


async def join_links(client, refs, reply, channels_only=False):
    """Join only links he placed himself in Saved Messages. Max JOIN_PER_DAY, dedupe, stop on any flood/restriction."""
    from telethon.errors import FloodWaitError, UserDeactivatedError, PeerFloodError, AuthKeyError
    seen = set()
    for raw in refs:
        ref = norm_link(raw)
        key = ref.lower()
        if key in seen: continue
        seen.add(key)
        if get_set("join_dry", 0) == 1 or (channels_only and get_set("watch_real", 0) != 1):
            # DRY RUN: whole pipeline, nothing is joined, results marked simulated
            if channels_only and re.search(r"(?:\+|joinchat/)", ref): continue
            if db.execute("SELECT 1 FROM joins WHERE lower(ref)=? AND result LIKE 'simulated%'", (key,)).fetchone():
                db.execute("INSERT INTO joins(ts,ref,name,result) VALUES(?,?,?,?)", (now(), ref, "", "simulated skipped duplicate")); db.commit()
                await reply(f"[تجربة] مكرر: {ref}"); continue
            if db.execute("SELECT count(*) c FROM joins WHERE ts>? AND result='simulated joined'", (now() - 86400,)).fetchone()["c"] >= 20:
                db.execute("INSERT INTO joins(ts,ref,name,result) VALUES(?,?,?,?)", (now(), ref, "", "simulated stop: limit 20")); db.commit()
                await reply("[تجربة] وصلت 20 رابط. توقفت."); return
            db.execute("INSERT INTO joins(ts,ref,name,result) VALUES(?,?,?,?)", (now(), ref, "", "simulated added")); db.commit()
            db.execute("INSERT INTO joins(ts,ref,name,result) VALUES(?,?,?,?)", (now(), ref, ref, "simulated joined")); db.commit()
            await reply(f"[تجربة، ما انضممت فعلياً] كان رح ينضم: {ref}"); continue
        if get_set("join_halt", 0) == 1:
            await reply("الانضمام موقوف بسبب قيد/Flood من تلغرام. للاستئناف بعد ما تتأكد: /joinresume"); return
        if db.execute("SELECT 1 FROM joins WHERE lower(ref)=? AND (result='ok' OR result LIKE 'error%')", (key,)).fetchone():
            db.execute("INSERT INTO joins(ts,ref,name,result) VALUES(?,?,?,?)", (now(), ref, "", "skipped duplicate")); db.commit()
            await reply(f"سبق وجربته: {ref}"); continue
        if db.execute("SELECT count(*) c FROM joins WHERE ts>? AND result='ok'", (now() - 86400,)).fetchone()["c"] >= JOIN_PER_DAY:
            db.execute("INSERT INTO joins(ts,ref,name,result) VALUES(?,?,?,?)", (now(), ref, "", "skipped daily limit")); db.commit()
            await reply(f"وصلت الحد: {JOIN_PER_DAY} انضمامات باليوم. تخطيت {ref}"); continue
        if channels_only and re.search(r"(?:\+|joinchat/)", ref):
            continue  # watch mode: invite links (private groups) are ignored
        db.execute("INSERT INTO joins(ts,ref,name,result) VALUES(?,?,?,?)", (now(), ref, "", "added")); db.commit()
        try:
            m_inv = re.search(r"(?:t\.me|telegram\.me)/(?:\+|joinchat/)([\w-]+)", ref, re.I)
            if m_inv:
                from telethon.tl.functions.messages import ImportChatInviteRequest
                upd = await client(ImportChatInviteRequest(m_inv.group(1)))
                chats = getattr(upd, "chats", None) or []
                name = getattr(chats[0], "title", ref) if chats else ref
            else:
                from telethon.tl.functions.channels import JoinChannelRequest
                uname = re.sub(r"^(?:t\.me|telegram\.me)/", "@", ref, flags=re.I) if "/" in ref else ref
                e = await client.get_entity(ent_ref(uname))
                if channels_only and not (getattr(e, "broadcast", False)):
                    db.execute("INSERT INTO joins(ts,ref,name,result) VALUES(?,?,?,?)", (now(), ref, "", "skipped not a channel")); db.commit()
                    continue
                await client(JoinChannelRequest(e))
                name = getattr(e, "title", ref)
            db.execute("INSERT INTO joins(ts,ref,name,result) VALUES(?,?,?,?)", (now(), ref, name, "ok")); db.commit()
            await reply(f"تم الانضمام إلى: {name}")
        except Exception as ex:
            db.execute("INSERT INTO joins(ts,ref,name,result) VALUES(?,?,?,?)", (now(), ref, "", "error " + type(ex).__name__)); db.commit()
            if isinstance(ex, (FloodWaitError, PeerFloodError, UserDeactivatedError, AuthKeyError)) or "Restrict" in type(ex).__name__ or "Banned" in type(ex).__name__:
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("join_halt", "1")); db.commit()
                await reply("توقف كل الانضمام بسبب قيد/Flood من تلغرام: " + type(ex).__name__ + ". للاستئناف: /joinresume"); return
            await reply("ما تم الانضمام: " + type(ex).__name__)
        await asyncio.sleep(20)
test_stop = {"stop": False, "running": False}


def get_set(k, default):
    r = db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    try: return int(r["v"]) if r else default
    except Exception: return default


def eff_count(): return max(1, min(get_set("test_count", TEST_MAX_COUNT), TEST_MAX_COUNT))
def eff_gap(): return max(get_set("test_gap", TEST_MIN_GAP), TEST_MIN_GAP)
def eff_perday(): return max(0, min(get_set("test_perday", TEST_PER_DAY), TEST_PER_DAY))


async def send_one(client, ref, r):
    ent = await client.get_entity(ent_ref(ref))
    if r["media_msg"]:
        m = await client.get_messages("me", ids=r["media_msg"])
        if not m or not m.media: raise RuntimeError("media message missing in Saved Messages")
        await client.send_file(ent, m.media, caption=r["body"] or "", parse_mode="md")
    else:
        await client.send_message(ent, r["body"], parse_mode="md", link_preview=False)


def targets_for(r):
    if r["targets"]:
        ids = [int(x) for x in r["targets"].split(",") if x.isdigit()]
        return [t for t in (db.execute("SELECT * FROM targets WHERE id=?", (i,)).fetchone() for i in ids) if t]
    return db.execute("SELECT * FROM targets WHERE is_default=1").fetchall()


async def publish(client, r):
    """One send per target. No retries: any error pauses that target and is reported."""
    global last_sent
    ts = targets_for(r)
    if not ts: raise RuntimeError("no targets")
    errs = []
    for t in ts:
        if db.execute("SELECT 1 FROM sends WHERE post_id=? AND target_id=?", (r["id"], t["id"])).fetchone():
            continue
        if t["paused"]:
            errs.append(f"{t['name']}: paused"); continue
        n = db.execute("SELECT count(*) c FROM sends WHERE target_id=? AND ts>?", (t["id"], now() - 86400)).fetchone()["c"]
        if n >= t["day_cap"]:
            errs.append(f"{t['name']}: daily cap"); continue
        wait = MIN_GAP - (time.time() - last_sent)
        if wait > 0: await asyncio.sleep(wait)
        try:
            await send_one(client, t["ref"], r)
            last_sent = time.time()
            db.execute("INSERT INTO sends VALUES(?,?,?)", (r["id"], t["id"], now())); db.commit()
        except Exception as e:
            last_sent = time.time()
            db.execute("UPDATE targets SET paused=1, note=? WHERE id=?", (type(e).__name__ + ": " + str(e)[:150], t["id"])); db.commit()
            errs.append(f"{t['name']}: {type(e).__name__} (target paused)")
    if errs: raise RuntimeError("; ".join(errs))


async def tick(client):
    while True:
        try:
            if not paused():
                for r in db.execute("SELECT * FROM posts WHERE status='scheduled' AND ts<=? ORDER BY ts", (now(),)).fetchall():
                    try:
                        await publish(client, r)
                        db.execute("UPDATE posts SET status='sent' WHERE id=?", (r["id"],))
                    except Exception as e:
                        db.execute("UPDATE posts SET status='failed', error=? WHERE id=?", (str(e)[:300], r["id"]))
                        await client.send_message("me", f"⚠️ مشكلة بنشر #{r['id']}: {str(e)[:250]}")
                    db.commit()
        except Exception:
            log.exception("tick")
        await asyncio.sleep(20)


import secrets
from aiohttp import web
from telethon.errors import SessionPasswordNeededError

PHONE = os.environ.get("PHONE", "")
LOGIN_TOKEN = os.environ.get("LOGIN_TOKEN", "")


def load_session():
    s = os.environ.get("SESSION", "")
    if s: return s
    r = db.execute("SELECT v FROM settings WHERE k='session'").fetchone()
    return r["v"] if r else ""


PAGE = """<html dir=rtl><meta name=viewport content="width=device-width,initial-scale=1"><body style="font-family:sans-serif;max-width:420px;margin:40px auto;font-size:20px">
<h3>تسجيل الدخول للجدولة</h3>%s</body></html>"""


async def login_server(port):
    """No session yet: serve a private login page. Code/password are typed here, never in chat."""
    st = {"client": None, "hash": None, "done": False}
    pw_step = {"on": False}

    async def page(req):
        if st["done"]:
            return web.Response(text=PAGE % "تم ✅ الجدولة شغالة. تقدر تسكر الصفحة.", content_type="text/html")
        if st["client"] is None:
            return web.Response(text=PAGE % '<form method=post><button style="font-size:22px;padding:12px">ابعث الكود لتلغرام</button></form><p><a href="qr">أو سجل دخول بدون كود (QR)</a></p>', content_type="text/html")
        if pw_step["on"]:
            f = "كلمة سر التحقق بخطوتين:<br><form method=post><input name=pw type=password style='font-size:22px'><br><br><button style='font-size:22px'>دخول</button></form>"
        else:
            f = "اكتب الكود اللي وصلك من تلغرام:<br><form method=post><input name=code inputmode=numeric style='font-size:22px'><br><br><button style='font-size:22px'>دخول</button></form>"
        return web.Response(text=PAGE % f, content_type="text/html")

    async def finish():
        db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("session", st["client"].session.save())); db.commit()
        st["done"] = True
        await st["client"].disconnect()
        asyncio.get_event_loop().call_later(3, lambda: os._exit(0))

    async def qr_task():
        c = st["client"]
        try:
            while not st["done"]:
                try:
                    await st["qr"].wait(timeout=20)
                    if await c.is_user_authorized():
                        await finish()
                    return
                except asyncio.TimeoutError:
                    await st["qr"].recreate()
                except SessionPasswordNeededError:
                    pw_step["on"] = True
                    return
        except Exception as e:
            log.exception("qr task failed")
            try:
                if await c.is_user_authorized():
                    await finish(); return
            except Exception:
                pass
            st["qrerr"] = type(e).__name__

    async def qr_page(req):
        import segno
        if st["done"]:
            return await page(req)
        if pw_step["on"] and st["client"] is not None:
            return await page(req)
        if st.get("qr") is None:
            c = TelegramClient(StringSession(), API_ID, API_HASH)
            await c.connect()
            st["client"] = c
            st["qr"] = await c.qr_login()
            st["qrtask"] = asyncio.create_task(qr_task())
            await asyncio.sleep(0.2)
        url = st["qr"].url
        svg = segno.make(url, error="m").svg_inline(scale=6, border=2)
        body = ('<meta http-equiv=refresh content=15>'
                '<p>الطريقة 1: من نفس التلفون، اضغط هذا الزر ثم اضغط "تأكيد" داخل تلغرام:</p>'
                '<p><a href="%s" style="display:block;background:#2a9df4;color:#fff;padding:16px;text-align:center;border-radius:8px;text-decoration:none">فتح تلغرام وتأكيد الدخول</a></p>'
                '<p>الطريقة 2: من جهاز ثاني: تلغرام &gt; الإعدادات &gt; الأجهزة &gt; ربط جهاز، وامسح الرمز:</p>%s'
                '<p style="font-size:14px">الصفحة تتحدث لوحدها كل 15 ثانية. %s</p>') % (url, svg, st.get("qrerr", ""))
        return web.Response(text=PAGE % body, content_type="text/html")

    async def post(req):
        if st["done"]:
            return await page(req)
        d = await req.post()
        try:
            if st["client"] is None or (st.get("qr") is not None and not pw_step["on"] and "code" not in d and "pw" not in d):
                st["client"] = TelegramClient(StringSession(), API_ID, API_HASH)
                await st["client"].connect()
                sent = await st["client"].send_code_request(PHONE)
                st["hash"] = sent.phone_code_hash
            elif pw_step["on"]:
                await st["client"].sign_in(password=d.get("pw", ""))
            else:
                try:
                    await st["client"].sign_in(PHONE, d.get("code", "").strip(), phone_code_hash=st["hash"])
                except SessionPasswordNeededError:
                    pw_step["on"] = True
                    return await page(req)
            if await st["client"].is_user_authorized():
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("session", st["client"].session.save())); db.commit()
                st["done"] = True
                await st["client"].disconnect()
                asyncio.get_event_loop().call_later(3, lambda: os._exit(0))  # Render restarts service, now with session
        except Exception as e:
            return web.Response(text=PAGE % ("خطأ: " + type(e).__name__ + '<br><a href="">رجوع</a>'), content_type="text/html")
        return await page(req)

    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="ok"))
    app.router.add_get("/login/" + LOGIN_TOKEN, page)
    app.router.add_post("/login/" + LOGIN_TOKEN, post)
    app.router.add_get("/login/" + LOGIN_TOKEN + "/qr", qr_page)
    runner = web.AppRunner(app); await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    await asyncio.Event().wait()


async def main():
    if not (API_ID and API_HASH):
        raise SystemExit("API_ID, API_HASH required")
    SESSION = load_session()
    if not SESSION:
        if not (PHONE and LOGIN_TOKEN):
            raise SystemExit("PHONE and LOGIN_TOKEN required for first login")
        await login_server(int(os.environ.get("PORT", "10000")))
        return
    client = TelegramClient(StringSession(SESSION), API_ID, API_HASH, flood_sleep_threshold=0)
    await client.start()
    try:
        await client.get_dialogs(limit=500)  # fill entity cache so stored ids resolve
    except Exception:
        log.exception('dialogs')
    if CHANNEL and not db.execute("SELECT 1 FROM targets").fetchone():
        ch = await client.get_entity(ent_ref(CHANNEL))
        db.execute("INSERT INTO targets(ref,name,is_default,day_cap) VALUES(?,?,1,?)", (CHANNEL, getattr(ch, "title", CHANNEL), MAX_PER_DAY)); db.commit()
    state = {"await": None}
    own = set()

    @client.on(events.NewMessage(chats="me", outgoing=True))
    async def panel(ev):
        t = (ev.raw_text or "").strip()
        if ev.id in own or t.startswith("⚠️"):
            return
        async def reply(s):
            m = await client.send_message("me", s)
            own.add(m.id)
        if t.startswith("/"):
            p = t.split(None, 2); c = p[0].lower()
            arg = lambda i: p[i] if len(p) > i else ""
            if c in ("/start", "/help"): await reply(HELP)
            elif c == "/list":
                rs = db.execute("SELECT * FROM posts WHERE status IN ('scheduled','paused','failed') ORDER BY ts").fetchall()
                await reply("\n\n".join(label(r) for r in rs) or "ما في منشورات مجدولة.")
            elif c == "/sent":
                rs = db.execute("SELECT * FROM posts WHERE status='sent' ORDER BY ts DESC LIMIT 10").fetchall()
                await reply("\n\n".join(label(r) for r in rs) or "ما في منشورات منشورة بعد.")
            elif c == "/status":
                n = db.execute("SELECT count(*) c FROM posts WHERE status='scheduled'").fetchone()["c"]
                await reply(f"النشر: {'موقوف ⏸' if paused() else 'شغال ▶️'}\nمجدول: {n}\nالوقت: {fmt(now())}")
            elif c == "/targets":
                rs = db.execute("SELECT * FROM targets").fetchall()
                await reply("\n".join(f"{r['id']}. {r['name']} {'(افتراضي)' if r['is_default'] else ''} {'⏸ ' + r['note'] if r['paused'] else '✅'} سقف/يوم {r['day_cap']}" for r in rs) or "ما في أهداف.")
            elif c == "/addtarget" and arg(1):
                if db.execute("SELECT count(*) c FROM targets").fetchone()["c"] >= MAX_TARGETS:
                    await reply("وصلت الحد الأقصى للأهداف."); return
                ref = t.split(None, 1)[1].strip()
                try:
                    e = None
                    m_inv = re.search(r"(?:t\.me|telegram\.me)/(?:\+|joinchat/)([\w-]+)", ref)
                    if m_inv:
                        from telethon.tl.functions.messages import CheckChatInviteRequest
                        inv = await client(CheckChatInviteRequest(m_inv.group(1)))
                        e = getattr(inv, "chat", None)  # only set when already a member; never joins
                        if e is None:
                            await reply("لست عضواً بهذه المجموعة (أو الرابط غير صالح). ما أنضم تلقائياً. انضم أنت أولاً ثم أعد المحاولة."); return
                    elif ref.startswith("@") or ref.lstrip("-").isdigit() or "t.me/" in ref:
                        e = await client.get_entity(ent_ref(ref))
                    else:
                        hits = [d for d in await client.get_dialogs(limit=500) if (d.is_group or d.is_channel) and ref.lower() in (d.name or "").lower()]
                        if len(hits) != 1:
                            await reply(("لقيت أكثر من نتيجة، اكتب الاسم أدق:\n" + "\n".join(d.name for d in hits[:10])) if hits else "ما لقيت مجموعة أو قناة بهذا الاسم بين محادثاتك.")
                            return
                        e = hits[0].entity
                except Exception as ex:
                    await reply("ما لقيت الهدف. لازم تكون عضو فيه. " + type(ex).__name__); return
                from telethon import utils as tl_utils
                name = getattr(e, "title", None) or getattr(e, "first_name", ref)
                db.execute("INSERT INTO targets(ref,name,day_cap) VALUES(?,?,?)", (ref if ref.startswith("@") else str(tl_utils.get_peer_id(e)), name, GROUP_DAY_CAP)); db.commit()
                await reply(f"تمت إضافة الهدف: {name} (سقف {GROUP_DAY_CAP} باليوم، غير افتراضي). للنشر فيه: #post>رقم_الهدف نص")
            elif c == "/join":
                if len(p) < 2: await reply("الصيغة: /join رابط_أو_@قناة\nأو ببساطة الصق الرابط هنا بالرسائل المحفوظة."); return
                await join_links(client, [t.split(None, 1)[1].strip().split()[0]], reply)
            elif c == "/watchgroup" and arg(1).lower() == "off":
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("watch_chat", "0")); db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("watch_real", "0")); db.commit()
                await reply("تم إيقاف مراقبة المجموعة.")
            elif c == "/watchgroup" and arg(1).isdigit():
                tg = db.execute("SELECT * FROM targets WHERE id=?", (int(arg(1)),)).fetchone()
                if not tg: await reply("رقم الهدف غير موجود. شوف /targets"); return
                try:
                    e = await client.get_entity(ent_ref(tg["ref"]))
                    from telethon import utils as tl_utils
                    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("watch_chat", str(tl_utils.get_peer_id(e))))
                    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("join_off", "0")); db.commit()
                except Exception as ex:
                    await reply("ما قدرت أفتح المجموعة: " + type(ex).__name__); return
                await reply(f"تم. أراقب بالخلفية روابط القنوات (t.me/اسم) بمجموعة: {tg['name']}. أتحقق منها وأحطها بالطابور فقط، ما أنضم لشي قبل موافقتك: /queue ثم /approve. الحد {JOIN_PER_DAY} انضمام/يوم. الإيقاف: /joinoff أو /watchgroup off")
            elif c == "/joindry":
                v = 0 if arg(1).lower() == "off" else 1
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("join_dry", str(v))); db.commit()
                await reply("وضع التجربة شغال: ما في انضمام فعلي، حتى 20 رابط، النتائج بـ /joinlog (simulated). الإيقاف: /joindry off" if v else "وضع التجربة متوقف. الانضمام الفعلي يرجع (حد %d باليوم)." % JOIN_PER_DAY)
            elif c == "/friendsgroup" and arg(1).isdigit():
                tg = db.execute("SELECT * FROM targets WHERE id=?", (int(arg(1)),)).fetchone()
                if not tg: await reply("رقم الهدف غير موجود. شوف /targets"); return
                if arg(2).lower() == "off":
                    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("friends_%d" % tg["id"], "0")); db.commit(); await reply("أُلغي التصنيف."); return
                try:
                    ent = await client.get_entity(ent_ref(tg["ref"]))
                    ok_, why_ = await friends_ok(client, ent)
                except Exception as ex:
                    await reply("ما قدرت أتحقق: " + type(ex).__name__); return
                if not ok_: await reply("ما أقدر أصنفها كمجموعة أصدقاء: " + why_); return
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("friends_%d" % tg["id"], "1")); db.commit()
                await reply(f"تم تصنيف {tg['name']} كمجموعة أصدقاء صغيرة خاصة. /test يشتغل عليها بنفس الحدود، ويتحقق من العدد (حتى {FRIENDS_MAX}) كل مرة. للإلغاء: /friendsgroup {tg['id']} off")
            elif c == "/autoapprove":
                v = arg(1).lower()
                if v not in ("on", "off"): await reply("الصيغة: /autoapprove on أو off. الحالة الحالية: " + ("on" if get_set("auto_approve", 0) == 1 else "off")); return
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("auto_approve", "1" if v == "on" else "0")); db.commit()
                await reply("الموافقة التلقائية: " + v + f". تبقى ضمن حد {JOIN_PER_DAY}/يوم وتتوقف عند أي خطأ.")
            elif c == "/queue":
                rs = db.execute("SELECT * FROM jq WHERE status IN ('pending','approved') ORDER BY id LIMIT 30").fetchall()
                await reply("\n".join(f"{r['id']}. {r['name']} ({r['ref']}) [{'بانتظار' if r['status']=='pending' else 'موافق عليه'}]" for r in rs) + "\n\nللموافقة: /approve 1,2 أو /approve all" if rs else "الطابور فاضي.")
            elif c == "/approve":
                arg1 = arg(1).replace(" ", "")
                if arg1.lower() == "all":
                    db.execute("UPDATE jq SET status='approved' WHERE status='pending'")
                else:
                    ids = [int(x) for x in arg1.split(",") if x.isdigit()]
                    if not ids: await reply("الصيغة: /approve 1,2 أو /approve all"); return
                    for i in ids: db.execute("UPDATE jq SET status='approved' WHERE id=? AND status='pending'", (i,))
                db.commit()
                await reply(f"تمت الموافقة. الانضمام ضمن الحد ({JOIN_PER_DAY}/يوم)، والباقي ينتظر لليوم التالي.")
                async def note2(sx):
                    m = await client.send_message("me", sx); own.add(m.id)
                asyncio.create_task(process_approved(client, note2))
            elif c == "/joinoff":
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("join_off", "1")); db.commit(); await reply("تم إيقاف كل شي: ما في مراقبة ولا انضمام. للاستئناف: /joinresume")
            elif c == "/joinresume":
                db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("join_halt", "0")); db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("join_off", "0")); db.commit(); await reply("تم الاستئناف.")
            elif c == "/joinlog":
                rs = db.execute("SELECT * FROM jq ORDER BY id DESC LIMIT 15").fetchall()
                st = {"pending": "بانتظار", "approved": "موافق", "joined": "انضم", "failed": "فشل", "skipped": "تخطى", "simulated": "تجربة"}
                await reply("\n".join(f"{r['id']}. {r['name'] or r['ref']} | {st.get(r['status'], r['status'])}" + (f" ({r['note']})" if r['note'] else "") + f" | {fmt(r['ts'])}" for r in rs) or "السجل فاضي.")
            elif c == "/testset":
                a = t.split()
                if len(a) != 4 or not all(x.isdigit() for x in a[1:]):
                    await reply(f"الصيغة: /testset عدد فاصل_ثواني مرات_باليوم\nمثال: /testset 5 60 1\nالحدود القصوى (من إعدادات الخادم فقط): عدد {TEST_MAX_COUNT}، فاصل أدنى {TEST_MIN_GAP} ثانية، {TEST_PER_DAY} مرات باليوم.\nالحالي: عدد {eff_count()}، فاصل {eff_gap()}، مرات {eff_perday()}"); return
                vals = (min(max(int(a[1]), 1), TEST_MAX_COUNT), max(int(a[2]), TEST_MIN_GAP), min(int(a[3]), TEST_PER_DAY))
                for k, v in zip(("test_count", "test_gap", "test_perday"), vals):
                    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(v)))
                db.commit()
                await reply(f"تم. عدد {vals[0]}، فاصل {vals[1]} ثانية، {vals[2]} مرات باليوم لكل هدف. (لا يمكن تجاوز الحدود القصوى من هنا)")
            elif c in ("/stop", "/teststop"):
                if test_stop["running"]:
                    test_stop["stop"] = True
                    db.execute("UPDATE targets SET paused=1, note=? WHERE id=?", ("stopped by user (group asked to stop)", test_stop.get("tid", 0))); db.commit()
                    await reply("تم إيقاف الاختبار فوراً وإيقاف الهدف (للاستئناف: /resumetarget رقم).")
                else:
                    await reply("ما في اختبار شغال.")
            elif c == "/testlog":
                rs = db.execute("SELECT * FROM testlog ORDER BY id DESC LIMIT 5").fetchall()
                await reply("\n\n".join(f"اختبار #{r['id']} | {r['name']} | {fmt(r['ts'])}\nأُرسلت {r['sent']}/{r['requested']} | أخطاء {r['errors']} | flood {r['floods']} | إيقاف الهدف: {'نعم' if r['paused'] else 'لا'} | {r['status']}" + (f"\n{r['note']}" if r['note'] else "") for r in rs) or "ما في اختبارات بعد.")
            elif c == "/test":
                a = t.split()
                if len(a) not in (2, 3, 4) or not all(x.isdigit() for x in a[1:]):
                    await reply(f"الصيغة: /test رقم_الهدف عدد ثواني\nمثال: /test 2 5 60\nالحد الأقصى {TEST_MAX_COUNT} رسائل، وأقل فاصل {TEST_MIN_GAP} ثانية.\nإيقاف فوري: /stop (يوقف الاختبار ويوقف الهدف)\nالنتائج: /testlog"); return
                if test_stop["running"]: await reply("في اختبار شغال. أوقفه بـ /teststop أو انتظر."); return
                tid, n = int(a[1]), (int(a[2]) if len(a) >= 3 else eff_count())
                gap_req = max(int(a[3]) if len(a) == 4 else eff_gap(), eff_gap())
                tg = db.execute("SELECT * FROM targets WHERE id=?", (tid,)).fetchone()
                if not tg: await reply("رقم الهدف غير موجود. شوف /targets"); return
                if tg["paused"]: await reply("الهدف موقوف. استخدم /resumetarget أولاً."); return
                if not 1 <= n <= eff_count(): await reply(f"العدد من 1 إلى {eff_count()} (غيّره بـ /testset)."); return
                if db.execute("SELECT count(*) c FROM tests WHERE target_id=? AND ts>?", (tid, now() - 86400)).fetchone()["c"] >= eff_perday():
                    await reply(f"وصلت الحد: {eff_perday()} اختبارات باليوم لكل هدف."); return
                try:
                    ent = await client.get_entity(ent_ref(tg["ref"]))
                    perm = await client.get_permissions(ent, "me")
                    if not (perm.is_admin or perm.is_creator):
                        if get_set("friends_%d" % tid, 0) != 1:
                            await reply("الاختبار فقط بالمجموعات/القنوات اللي أنت مشرف أو مالك فيها. إذا هذي مجموعة أصدقاء صغيرة خاصة: /friendsgroup %d" % tid); return
                        ok_, why_ = await friends_ok(client, ent)
                        if not ok_:
                            await reply("ما تنطبق عليها صفة مجموعة أصدقاء صغيرة: " + why_); return
                except Exception as ex:
                    await reply("ما قدرت أتحقق من الصلاحية: " + type(ex).__name__); return
                db.execute("INSERT INTO tests VALUES(?,?)", (tid, now()))
                lid = db.insert_id("INSERT INTO testlog(target_id,name,ts,requested) VALUES(?,?,?,?)", (tid, tg["name"], now(), n)); db.commit()
                await reply(f"بدأ الاختبار #{lid} على {tg['name']}: {n} رسائل، كل {gap_req} ثانية. يتوقف لوحده، أو /stop. النتيجة: /testlog")
                async def run_test():
                    global last_sent
                    sent = errs = floods = 0; paused_ = 0; status = "انتهى"; note = ""
                    from telethon.errors import FloodWaitError
                    gap = gap_req; test_stop["stop"] = False; test_stop["running"] = True; test_stop["tid"] = tid
                    for i in range(1, n + 1):
                        while not test_stop["stop"] and gap - (time.time() - last_sent) > 0:
                            await asyncio.sleep(1)
                        if test_stop["stop"]:
                            status = f"أوقفته يدوياً بعد {sent}"; break
                        try:
                            await client.send_message(ent, f"رسالة اختبار {i}/{n}")
                            last_sent = time.time(); sent += 1
                        except Exception as ex:
                            last_sent = time.time(); errs += 1
                            if isinstance(ex, FloodWaitError): floods += 1
                            note = type(ex).__name__ + ": " + str(ex)[:120]
                            db.execute("UPDATE targets SET paused=1, note=? WHERE id=?", (note, tid)); paused_ = 1
                            status = f"توقف عند {i}"; break
                    test_stop["running"] = False; test_stop["stop"] = False
                    db.execute("UPDATE testlog SET sent=?, errors=?, floods=?, paused=?, status=?, note=? WHERE id=?", (sent, errs, floods, paused_, status, note, lid)); db.commit()
                    await reply(f"{status}: أُرسلت {sent}/{n}، أخطاء {errs}، flood {floods}. التفاصيل: /testlog")
                asyncio.create_task(run_test())
            elif c == "/setdefault" and arg(1).isdigit():
                db.execute("UPDATE targets SET is_default=CASE WHEN id=? THEN 1 ELSE is_default END WHERE id=?", (int(arg(1)), int(arg(1))))
                db.execute("UPDATE targets SET day_cap=? WHERE id=? AND day_cap<?", (MAX_PER_DAY, int(arg(1)), MAX_PER_DAY)); db.commit()
                await reply("تم، صار هدف افتراضي (سقف %d باليوم)." % MAX_PER_DAY)
            elif c == "/unsetdefault" and arg(1).isdigit():
                db.execute("UPDATE targets SET is_default=0 WHERE id=?", (int(arg(1)),)); db.commit(); await reply("تم.")
            elif c == "/deltarget" and arg(1).isdigit():
                db.execute("DELETE FROM targets WHERE id=? AND is_default=0", (int(arg(1)),)); db.commit(); await reply("تم.")
            elif c == "/resumetarget" and arg(1).isdigit():
                db.execute("UPDATE targets SET paused=0, note='' WHERE id=?", (int(arg(1)),)); db.commit(); await reply("تم استئناف الهدف.")
            elif c == "/pauseall": set_paused(True); await reply("النشر موقوف ⏸")
            elif c == "/resumeall": set_paused(False); await reply("النشر شغال ▶️")
            elif c in ("/pause", "/resume", "/del", "/now", "/time", "/text") and arg(1).isdigit():
                pid = int(arg(1)); r = db.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
                if not r: await reply("غير موجود."); return
                if c == "/pause": db.execute("UPDATE posts SET status='paused' WHERE id=?", (pid,))
                elif c == "/resume":
                    if not r["ts"] or r["ts"] <= now(): await reply("الوقت مضى، استخدم /time رقم وقت"); return
                    db.execute("UPDATE posts SET status='scheduled' WHERE id=?", (pid,))
                elif c == "/del": db.execute("DELETE FROM posts WHERE id=?", (pid,))
                elif c == "/now": db.execute("UPDATE posts SET status='scheduled', ts=? WHERE id=?", (now(), pid))
                elif c == "/time":
                    ts = parse_time(arg(2))
                    if not ts or ts <= now(): await reply("وقت غير صالح."); return
                    db.execute("UPDATE posts SET ts=?, status='scheduled' WHERE id=?", (ts, pid))
                elif c == "/text": db.execute("UPDATE posts SET body=? WHERE id=?", (arg(2), pid))
                db.commit()
                r = db.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
                await reply("تم ✅\n" + (label(r) if r else f"حذف #{pid}"))
            else: await reply(HELP)
            return
        if not t.lower().startswith(PREFIX):
            links = LINK_RE.findall(ev.raw_text or "")
            if links and not state["await"]:
                await join_links(client, links, reply); return
        if state["await"]:
            ts = parse_time(t)
            if not ts or ts <= now():
                await reply("وقت غير صالح. جرب: 18:30 أو 2026-12-01 18:30 أو +2h"); return
            db.execute("UPDATE posts SET ts=?, status='scheduled' WHERE id=?", (ts, state["await"])); db.commit()
            r = db.execute("SELECT * FROM posts WHERE id=?", (state["await"],)).fetchone(); state["await"] = None
            await reply("تمت الجدولة ✅\n" + label(r)); return
        if t.lower().startswith(PREFIX):
            body = re.sub(r"^#post", "", ev.message.text or "", flags=re.I).lstrip()
            tg = ""
            mt = re.match(r"^>\s*([\d,]+)\s*", body)
            if mt: tg, body = mt.group(1), body[mt.end():]
            pid_ = db.insert_id("INSERT INTO posts(media_msg, body, targets) VALUES(?,?,?)", (ev.id if ev.media else None, body, tg))
            state["await"] = pid_
            await reply(f"تم حفظ المسودة #{pid_}. أرسل وقت النشر الآن (بتوقيت {TZ.key}):\n18:30 أو 2026-12-01 18:30 أو +2h")

    @client.on(events.NewMessage(incoming=True))
    async def watcher(ev):
        wc = get_set("watch_chat", 0)
        if not wc or ev.chat_id != wc:
            return
        links = [l for l in LINK_RE.findall(ev.raw_text or "")]
        links = [l for l in links if not re.search(r"(?:t\.me|telegram\.me)/(?:\+|joinchat/|c$|addstickers|share|proxy|socks)", l, re.I)]
        if not links: return
        async def note(sx):
            m = await client.send_message("me", sx)
            own.add(m.id)
        if get_set("join_off", 0) == 1: return
        for l in links[:5]:
            await validate_and_queue(client, l, note)

    port = os.environ.get("PORT")
    if port:
        async def health(r, w):
            await r.read(1024)
            w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"); await w.drain(); w.close()
        await asyncio.start_server(health, "0.0.0.0", int(port))
    asyncio.create_task(tick(client))
    async def join_loop():
        async def note(sx):
            m = await client.send_message("me", sx); own.add(m.id)
        while True:
            try: await process_approved(client, note)
            except Exception: log.exception("join_loop")
            await asyncio.sleep(600)
    asyncio.create_task(join_loop())
    log.info("running")
    await client.run_until_disconnected()

if __name__ == "__main__":
    asyncio.run(main())
