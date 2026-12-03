# -*- coding: utf-8 -*-
"""
自律记录器 —— 记录 + 节流，不是禁止。

启动：
    python app.py            # 默认 0.0.0.0:8000
    python app.py 8080

手机同 WiFi 打开 http://<电脑IP>:8000
"""
import hashlib
import os
import sys
import json
import sqlite3
import shutil
import threading
import subprocess
import io
import time
import random
import datetime as dt

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
os.makedirs(DATA, exist_ok=True)
DB = os.path.join(DATA, "watch.db")

app = FastAPI(title="habit-log", docs_url=None, redoc_url=None, openapi_url=None)

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  kind TEXT NOT NULL,          -- want / resist / done
  urge INTEGER DEFAULT 0,      -- 冲动强度 1-5
  note TEXT DEFAULT '',
  gap_min INTEGER DEFAULT 0    -- 距上次 done 的分钟数
);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX IF NOT EXISTS i_ts ON events(ts);
CREATE TABLE IF NOT EXISTS fav(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  person TEXT NOT NULL,
  fn TEXT NOT NULL,
  UNIQUE(person, fn)
);
"""


def db():
    c = sqlite3.connect(DB, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def init():
    with db() as c:
        c.executescript(SCHEMA)
        cols = [r[1] for r in c.execute("PRAGMA table_info(events)").fetchall()]
        if "reason" not in cols:
            c.execute("ALTER TABLE events ADD COLUMN reason TEXT DEFAULT ''")
        if "watch_sec" not in cols:
            c.execute("ALTER TABLE events ADD COLUMN watch_sec INTEGER DEFAULT 0")
        for k, v in (("daily_goal", "1"), ("cool_min", "10"), ("thr_min", "12"),
                     ("hold_sec", "30"),
                     ("alts", u"\u51b2\u4e2a\u51b7\u6c34\u6fa1|\u505a20\u4e2a\u4fef\u5367\u6491|"
                              u"\u51fa\u95e8\u8d70\u5341\u5206\u949f|\u7ed9\u670b\u53cb\u6253\u4e2a\u7535\u8bdd|"
                              u"\u559d\u676f\u6c34\u7136\u540e\u7761")):
            c.execute("INSERT OR IGNORE INTO settings(k,v) VALUES(?,?)", (k, v))


init()


def now():
    return dt.datetime.now()


def iso(t):
    return t.strftime("%Y-%m-%d %H:%M:%S")


def get_set(k, d=None):
    with db() as c:
        r = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r["v"] if r else d


def set_set(k, v):
    with db() as c:
        c.execute("INSERT INTO settings(k,v) VALUES(?,?) "
                  "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def last_done():
    with db() as c:
        r = c.execute("SELECT ts FROM events WHERE kind='done' ORDER BY ts DESC LIMIT 1").fetchone()
    return dt.datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S") if r else None


def gaps_14d():
    """最近 14 天 done 之间的间隔（分钟）。"""
    since = (now() - dt.timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as c:
        rs = c.execute("SELECT ts FROM events WHERE kind='done' AND ts>=? ORDER BY ts", (since,)).fetchall()
    ts = [dt.datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S") for r in rs]
    return [int((ts[i] - ts[i - 1]).total_seconds() // 60) for i in range(1, len(ts))]


def median(xs):
    if not xs:
        return 0
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) // 2


def streak_days():
    """连续没有 done 的天数（含今天）。"""
    with db() as c:
        rs = c.execute("SELECT DISTINCT substr(ts,1,10) d FROM events WHERE kind='done' ORDER BY d DESC").fetchall()
    if not rs:
        return 0
    days = {r["d"] for r in rs}
    n = 0
    d = now().date()
    while d.strftime("%Y-%m-%d") not in days:
        n += 1
        d -= dt.timedelta(days=1)
        if n > 3650:
            break
    return n


def cooldown_info():
    """两段锁：want 之后的冷静期；done 之后的节流期。"""
    cool_min = int(get_set("cool_min", "10"))

    # 1) 冷静期：最近一次 want 起 cool_min 分钟
    with db() as c:
        r = c.execute("SELECT ts FROM events WHERE kind='want' ORDER BY ts DESC LIMIT 1").fetchone()
    if r:
        t = dt.datetime.strptime(r["ts"], "%Y-%m-%d %H:%M:%S")
        left = int((t + dt.timedelta(minutes=cool_min) - now()).total_seconds())
        if left > 0:
            return {"active": True, "left": left, "total": cool_min * 60, "kind": "cool"}

    # 2) 节流期：最近一次 done 之后，按间隔中位数拉长
    ld = last_done()
    if ld is None:
        return {"active": False, "left": 0, "total": 0, "kind": "free"}
    gaps = gaps_14d()
    med = median(gaps) or int(get_set("thr_min", "12")) * 60
    st = streak_days()
    base = med * (1 + min(st, 14) * 0.05)
    mins = max(12 * 60, min(base, 2.5 * med))
    left = int((ld + dt.timedelta(minutes=mins) - now()).total_seconds())
    if left > 0:
        return {"active": True, "left": left, "total": int(mins * 60), "kind": "lock"}
    return {"active": False, "left": 0, "total": 0, "kind": "free"}


def today_stats():
    d = now().strftime("%Y-%m-%d")
    with db() as c:
        rows = c.execute("SELECT kind, COUNT(*) n FROM events WHERE substr(ts,1,10)=? GROUP BY kind", (d,)).fetchall()
    m = {r["kind"]: r["n"] for r in rows}
    want = m.get("want", 0)
    res = m.get("resist", 0)
    done = m.get("done", 0)
    judged = res + done
    return {"want": want, "resist": res, "done": done,
            "rate": round(res / judged * 100) if judged else None,
            "goal": int(get_set("daily_goal", "1"))}


# ---------------- API ----------------

@app.get("/api/status")
def api_status():
    return {"ok": True, "today": today_stats(), "cool": cooldown_info(),
            "gal_open": _gallery_open(), "gal_left": _gal_left(),
        "access": _access(),
        "streak": streak_days(), "now": iso(now())}


@app.post("/api/want")
async def api_want(req: Request):
    b = await req.json() if req.headers.get("content-type", "").startswith("application/json") else {}
    urge = int(b.get("urge") or 0)
    note = str(b.get("note") or "")[:200]
    with db() as c:
        c.execute("INSERT INTO events(ts,kind,urge,note) VALUES(?,?,?,?)",
                  (iso(now()), "want", urge, note))
    return {"ok": True, "cool": cooldown_info()}


@app.post("/api/resist")
async def api_resist(req: Request):
    with db() as c:
        c.execute("INSERT INTO events(ts,kind) VALUES(?,?)", (iso(now()), "resist"))
    return {"ok": True, "today": today_stats()}


@app.post("/api/done")
async def api_done(req: Request):
    ld = last_done()
    gap = int((now() - ld).total_seconds() // 60) if ld else 0
    with db() as c:
        c.execute("INSERT INTO events(ts,kind,gap_min) VALUES(?,?,?)", (iso(now()), "done", gap))
    return {"ok": True, "today": today_stats(), "gap_min": gap}


@app.get("/api/stats")
def api_stats(days: int = 30):
    since = (now() - dt.timedelta(days=days)).strftime("%Y-%m-%d")
    with db() as c:
        rows = c.execute(
            "SELECT substr(ts,1,10) d, kind, COUNT(*) n FROM events "
            "WHERE ts>=? GROUP BY d, kind ORDER BY d", (since + " 00:00:00",)).fetchall()
    byday = {}
    for r in rows:
        byday.setdefault(r["d"], {})[r["kind"]] = r["n"]
    series = []
    for i in range(days - 1, -1, -1):
        d = (now() - dt.timedelta(days=i)).strftime("%Y-%m-%d")
        m = byday.get(d, {})
        series.append({"d": d, "want": m.get("want", 0),
                       "resist": m.get("resist", 0), "done": m.get("done", 0)})
    gaps = gaps_14d()
    tot_r = sum(x["resist"] for x in series)
    tot_d = sum(x["done"] for x in series)
    judged = tot_r + tot_d
    return {"ok": True, "series": series,
            "gaps": gaps, "median_gap_min": median(gaps),
            "rate": round(tot_r / judged * 100) if judged else None,
            "resist": tot_r, "done": tot_d,
            "streak": streak_days()}
@app.get("/photo/{person}/{fn}")
def photo(person: str, fn: str):
    a = _access()
    if not a:
        return JSONResponse({"ok": False, "locked": True}, status_code=403)
    if a == u"peek" and person != SAFE_DIR:
        return JSONResponse({"ok": False, "locked": True, "peek": True}, status_code=403)
    root = get_set("gallery_root", "")
    p = os.path.abspath(os.path.join(root, person, fn))
    if not p.startswith(os.path.abspath(root)) or not os.path.isfile(p):
        return JSONResponse({"ok": False}, status_code=404)
    return FileResponse(p)


@app.get("/api/settings")
def api_get_settings():
    return {"ok": True, "daily_goal": int(get_set("daily_goal", "1")),
            "cool_min": int(get_set("cool_min", "10")),
            "thr_min": int(get_set("thr_min", "12")),
            "hold_sec": int(get_set("hold_sec", "30")),
            "alts": get_set("alts", ""),
            "gallery_root": get_set("gallery_root", "")}


@app.post("/api/settings")
async def api_set_settings(req: Request):
    b = await req.json()
    for k in ("daily_goal", "cool_min", "open_min", "thr_min", "hold_sec", "alts", "gallery_root"):
        if k in b:
            set_set(k, b[k])
    return {"ok": True}


def _scan(d):
    out = []
    if not os.path.isdir(d):
        return out
    for name in os.listdir(d):
        p = os.path.join(d, name)
        if os.path.isdir(p):
            out.extend(_scan(p))
        elif name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            out.append(p)
    return out


@app.get("/api/random")
def api_random(n: int = 10):
    """peek 抽安全图；full 时安全池空则全库随机。"""
    a = _access()
    if not a:
        return {"ok": False, "pics": []}
    root = get_set("gallery_root", "")
    if not root or not os.path.isdir(root):
        return {"ok": False, "pics": []}
    safe = _scan(os.path.join(root, SAFE_DIR))
    if safe:
        random.shuffle(safe)
        rel = [os.path.relpath(p, root).replace(os.sep, "/") for p in safe[:n]]
        return {"ok": True, "pics": ["/media/" + r for r in rel], "safe": True}
    if a != u"full":
        return {"ok": True, "pics": [], "safe": True, "empty": True,
                "msg": "还没有标记安全图。在图库里多选几张点「标为安全」即可。"}
    all_p = _scan(root)
    random.shuffle(all_p)
    rel = [os.path.relpath(p, root).replace(os.sep, "/") for p in all_p[:n]]
    return {"ok": True, "pics": ["/media/" + r for r in rel], "safe": False}


@app.post("/api/files/safe")
async def api_files_safe(req: Request):
    """把文件标为安全（移动到 _安全 目录）。"""
    b = await req.json()
    files = b.get("files") or []
    root = _groot()
    if not root:
        return {"ok": False, "msg": "还没设置图库目录"}
    dst = os.path.join(root, SAFE_DIR)
    os.makedirs(dst, exist_ok=True)
    done = fail = 0
    for it in files:
        per = it.get("person") or ""
        fn = it.get("fn") or ""
        src = _join(root, per, fn) if per else _join(root, fn)
        if not src or not os.path.isfile(src):
            fail += 1
            continue
        tgt = os.path.join(dst, fn)
        if os.path.exists(tgt):
            stem, ext = os.path.splitext(fn)
            i = 1
            while os.path.exists(tgt):
                tgt = os.path.join(dst, "%s_s%d%s" % (stem, i, ext))
                i += 1
        try:
            shutil.move(src, tgt)
            done += 1
        except Exception:
            fail += 1
    return {"ok": True, "done": done, "fail": fail}


# ============ 图库管理 ============
MEDIA_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp",
             ".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv")
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv")
BIN_DIR = u"_回收站"
UNSORTED = u"_未分类"
BAD_CHARS = u'/\\:*?"<>|'


def _bad_name(n):
    """文件名里禁止出现的字符。"""
    return any(c in n for c in BAD_CHARS)


GAL_CANDIDATES = (r"D:\photos_full", r"D:\photos_unique\photos_v2",
                  r"D:\photos_unique\photos_gallery", r"D:\photos_secure")


def _groot():
    """当前图库根目录。配置的路径没了就自动接回现存的那份，并写回配置。"""
    root = get_set("gallery_root", "")
    if root and os.path.isdir(root):
        return os.path.abspath(root)
    for c in GAL_CANDIDATES:
        if os.path.isdir(c):
            try:
                set_set("gallery_root", c)
            except Exception:
                pass
            return os.path.abspath(c)
    return None


def _join(root, *parts):
    """拼路径并防越界；越界返回 None。"""
    r = os.path.abspath(root)
    p = os.path.abspath(os.path.join(r, *parts))
    if p != r and not p.startswith(r + os.sep):
        return None
    return p


def _media(d):
    """列目录里的媒体文件。_cover 是封面目录，不当内容。"""
    out = []
    try:
        fs = os.listdir(d)
    except Exception:
        return out
    for f in fs:
        if not f.lower().endswith(MEDIA_EXT):
            continue
        p = os.path.join(d, f)
        if not os.path.isfile(p):
            continue
        try:
            sz = os.path.getsize(p)
        except Exception:
            sz = 0
        out.append({"fn": f, "size": sz, "video": f.lower().endswith(VIDEO_EXT)})
    out.sort(key=lambda x: x["fn"])
    return out



# ==================== 登录 + 图库门禁 ====================
import secrets as _secrets
from fastapi import Body as _Body, Request as _Request
from fastapi.responses import JSONResponse as _JSONResp

SESS = {}
PWD = "070128aa"
SESSION_TTL = 86400 * 7


def _logged(req) -> bool:
    t = req.cookies.get("tok")
    if not t or t not in SESS:
        return False
    if time.time() - SESS[t] > SESSION_TTL:
        SESS.pop(t, None)
        return False
    return True


_FAIL = {}          # ip -> [count, first_ts]
_FAIL_MAX = 5
_FAIL_LOCK = 60


def _is_lan(ip: str) -> bool:
    """只允许本机与私有网段访问。"""
    if not ip:
        return False
    if ip in ("127.0.0.1", "::1", "localhost"):
        return True
    if ip.startswith("192.168.") or ip.startswith("10."):
        return True
    if ip.startswith("172."):
        try:
            b = int(ip.split(".")[1])
        except Exception:
            return False
        return 16 <= b <= 31
    if ip.startswith("26."):    # Radmin VPN
        return True
    return False


@app.middleware("http")
async def _auth_mw(request, call_next):
    p = request.url.path
    cip = request.client.host if request.client else ""
    if not _is_lan(cip):
        return _JSONResp({"ok": False, "msg": "only lan"}, status_code=403)
    if p == "/" or p == "/api/login" or p == "/favicon.ico":
        return await call_next(request)
    if not (p.startswith("/api/") or p.startswith("/media/") or p.startswith("/photo/")):
        return await call_next(request)
    if not _logged(request):
        return _JSONResp({"ok": False, "need_login": True, "msg": "先登录"}, status_code=401)
    return await call_next(request)


@app.post("/api/login")
async def api_login(payload: dict = _Body(...), request: _Request = None):
    cip = (request.client.host if request and request.client else "") or "?"
    st = _FAIL.get(cip)
    if st and st[0] >= _FAIL_MAX and time.time() - st[1] < _FAIL_LOCK:
        left = int(_FAIL_LOCK - (time.time() - st[1]))
        return {"ok": False, "msg": "试太多次，%d 秒后再试" % left}
    if str(payload.get("pw", "")) != PWD:
        if not st or time.time() - st[1] >= _FAIL_LOCK:
            st = [0, time.time()]
        st[0] += 1
        _FAIL[cip] = st
        return {"ok": False, "msg": "密码不对"}
    _FAIL.pop(cip, None)
    t = _secrets.token_hex(16)
    SESS[t] = time.time()
    r = _JSONResp({"ok": True, "token": t})
    r.set_cookie("tok", t, max_age=SESSION_TTL, httponly=True, samesite="lax")
    return r


@app.post("/api/logout")
async def api_logout(request: _Request):
    SESS.pop(request.cookies.get("tok") or "", None)
    r = _JSONResp({"ok": True})
    r.delete_cookie("tok")
    return r


SAFE_DIR = u"_安全"


def _access():
    """locked / peek / full。
    want  -> peek   (只看 10 张安全图)
    done  -> full   (全开)
    resist-> locked
    窗口都按 cool_min 分钟算。
    """
    try:
        with db() as c:
            r = c.execute(
                "SELECT kind, ts FROM events ORDER BY id DESC LIMIT 1").fetchone()
        if not r:
            return u""
        k, tstr = r[0], r[1]
        cm = int(get_set("cool_min", "10") or 10)
        t = dt.datetime.strptime(tstr, "%Y-%m-%d %H:%M:%S")
        if (now() - t).total_seconds() > cm * 60:
            return u""
        if k == "done":
            return u"full"
        if k == "want":
            return u"peek"
        return u""
    except Exception:
        return u""


def _gal_left():
    """图库还剩多少秒（done 的 open_min 窗口）。"""
    try:
        with db() as c:
            r = c.execute(
                "SELECT kind, ts FROM events ORDER BY id DESC LIMIT 1").fetchone()
        if not r or r[0] != "done":
            return 0
        t = dt.datetime.strptime(r[1], "%Y-%m-%d %H:%M:%S")
        om = int(get_set("open_min", "5") or 5)
        left = om * 60 - (now() - t).total_seconds()
        return max(0, int(left))
    except Exception:
        return 0


def _gallery_open():
    return _access() == u"full"


def _locked():
    a = _access()
    if a == u"peek":
        return {"ok": False, "locked": True, "peek": True,
                "msg": "现在只能看 10 张。想全开就点「已经发生了」。"}
    return {"ok": False, "locked": True,
            "msg": "图库锁着。想看图就在今天页点「我有点想」。"}


HIDDEN_FILE = u".hidden"
COVER_FILE = u".cover"
PIN_KEY = u"pinned"
PIN_MAX = 4


def _hidden_set(root):
    """隐藏的卡片名集合，存 settings 里的 JSON 数组。"""
    try:
        raw = get_set(u"hidden_cards", u"[]")
        lst = json.loads(raw) if raw else []
        return set(x for x in lst if isinstance(x, str))
    except Exception:
        return set()


def _save_hidden(root, st):
    set_set(u"hidden_cards", json.dumps(sorted(st), ensure_ascii=False))


def _pinned_list():
    try:
        raw = get_set(PIN_KEY, u"[]")
        lst = json.loads(raw) if raw else []
        return [x for x in lst if isinstance(x, str)]
    except Exception:
        return []


def _save_pinned(lst):
    set_set(PIN_KEY, json.dumps(lst[:PIN_MAX], ensure_ascii=False))

@app.get("/api/gallery")
def api_gallery():
    if not _gallery_open():
        return _locked()
    """一级子目录 = 人物卡片；_未分类 也列出来，其他 _ 开头跳过。"""
    root = _groot()
    if not root:
        return {"ok": False, "msg": u"还没设置图库目录", "people": []}
    people = []
    _hide = _hidden_set(root)
    _pin = _pinned_list()
    try:
        names = sorted(os.listdir(root))
    except Exception as e:
        return {"ok": False, "msg": u"读目录失败：" + str(e), "people": []}
    for name in names:
        d = os.path.join(root, name)
        if not os.path.isdir(d):
            continue
        if name.startswith("_") and name not in (UNSORTED, SAFE_DIR, u"_待分类", u"_全部照片"):
            continue
        ms = _media(d)
        cover = None
        _cf = os.path.join(d, COVER_FILE)
        if os.path.isfile(_cf):
            try:
                _want = io.open(_cf, encoding="utf-8").read().strip()
            except Exception:
                _want = u""
            if _want:
                _p = os.path.join(d, _want)
                if os.path.isfile(_p):
                    cover = _want
        _cd = os.path.join(root, name, "_cover")
        if cover is None and os.path.isdir(_cd):
            for _x in sorted(os.listdir(_cd)):
                if _x.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                    cover = "_cover/" + _x
                    break
        if cover is None:
            for m in ms:
                if not m["video"]:
                    cover = m["fn"]
                    break
        if cover is None and ms:
            cover = ms[0]["fn"]
        if name in _hide:
            continue
        people.append({
            "name": name,
            "label": (u"未分类" if name == UNSORTED
                      else (u"安全图" if name == SAFE_DIR
                      else (u"待分类" if name == u"_待分类"
                      else (u"全部照片" if name == u"_全部照片" else name)))),
            "n": len(ms),
            "nv": sum(1 for m in ms if m["video"]),
            "cover": ("/media/%s/%s" % (name, cover)) if cover else "",
            "special": name.startswith("_"),
            "pinned": name in _pin,
        })
    people.sort(key=lambda x: (0 if x["name"] == SAFE_DIR else 1, not x["pinned"], -x["n"], x["name"]))
    return {"ok": True, "root": root, "people": people,
            "hidden": sorted(_hide), "pinned": _pin, "pin_max": PIN_MAX}


@app.get("/api/person")
def api_person(name: str = ""):
    if not _gallery_open():
        return _locked()
    root = _groot()
    if not root:
        return {"ok": False, "msg": u"没设图库目录"}
    d = _join(root, name)
    if not d or not os.path.isdir(d):
        return {"ok": False, "msg": u"找不到这张卡片"}
    ms = _media(d)
    for m in ms:
        m["url"] = "/media/%s/%s" % (name, m["fn"])
    return {"ok": True, "name": name,
            "label": (u"未分类" if name == UNSORTED
                  else (u"安全图" if name == SAFE_DIR else name)), "files": ms}


@app.get("/media/{person}/{fn:path}")
def media(person: str, fn: str):
    a = _access()
    if not a:
        return JSONResponse({"ok": False, "locked": True}, status_code=403)
    if a == u"peek" and person != SAFE_DIR:
        return JSONResponse({"ok": False, "locked": True, "peek": True}, status_code=403)
    root = _groot()
    if not root:
        return JSONResponse({"ok": False}, status_code=404)
    p = _join(root, person, fn)
    if not p or not os.path.isfile(p):
        return JSONResponse({"ok": False}, status_code=404)
    return FileResponse(p)


@app.post("/api/person/rename")
async def api_person_rename(req: Request):
    b = await req.json()
    root = _groot()
    if not root:
        return {"ok": False, "msg": u"没设图库目录"}
    old = (b.get("old") or "").strip()
    new = (b.get("new") or "").strip()
    if not old or not new:
        return {"ok": False, "msg": u"名字不能空"}
    if _bad_name(new):
        return {"ok": False, "msg": u"名字里有不能用的符号"}
    src = _join(root, old)
    dst = _join(root, new)
    if not src or not os.path.isdir(src):
        return {"ok": False, "msg": u"找不到原卡片"}
    if os.path.exists(dst):
        return {"ok": False, "msg": u"这名字已经有了"}
    os.rename(src, dst)
    return {"ok": True}


@app.post("/api/person/new")
async def api_person_new(req: Request):
    b = await req.json()
    root = _groot()
    if not root:
        return {"ok": False, "msg": u"没设图库目录"}
    name = (b.get("name") or "").strip()
    if not name:
        return {"ok": False, "msg": u"名字不能空"}
    if _bad_name(name):
        return {"ok": False, "msg": u"名字里有不能用的符号"}
    d = _join(root, name)
    if os.path.exists(d):
        return {"ok": False, "msg": u"这名字已经有了"}
    os.makedirs(d)
    return {"ok": True}


@app.post("/api/person/delete")
async def api_person_delete(req: Request):
    """整张卡片挪到 _回收站，不真删。"""
    b = await req.json()
    root = _groot()
    if not root:
        return {"ok": False, "msg": u"没设图库目录"}
    name = (b.get("name") or "").strip()
    src = _join(root, name)
    if not src or not os.path.isdir(src):
        return {"ok": False, "msg": u"找不到这张卡片"}
    if src == _join(root, BIN_DIR):
        return {"ok": False, "msg": u"回收站不能删"}
    binroot = _join(root, BIN_DIR)
    os.makedirs(binroot, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dst = os.path.join(binroot, "%s_%s" % (name.strip("_"), stamp))
    shutil.move(src, dst)
    return {"ok": True, "to": dst}


@app.post("/api/files/move")
async def api_files_move(req: Request):
    b = await req.json()
    root = _groot()
    if not root:
        return {"ok": False, "msg": u"没设图库目录"}
    files = b.get("files") or []
    to = (b.get("to") or "").strip()
    dst_dir = _join(root, to)
    if not dst_dir or not os.path.isdir(dst_dir):
        return {"ok": False, "msg": u"目标卡片不存在"}
    done, fail = 0, 0
    for f in files:
        src = _join(root, f.get("person", ""), f.get("fn", ""))
        if not src or not os.path.isfile(src):
            fail += 1
            continue
        base = os.path.basename(src)
        tgt = os.path.join(dst_dir, base)
        i = 1
        stem, ext = os.path.splitext(base)
        while os.path.exists(tgt):
            tgt = os.path.join(dst_dir, "%s_%d%s" % (stem, i, ext))
            i += 1
        try:
            shutil.move(src, tgt)
            done += 1
        except Exception:
            fail += 1
    return {"ok": True, "done": done, "fail": fail}


@app.post("/api/files/delete")
async def api_files_delete(req: Request):
    b = await req.json()
    root = _groot()
    if not root:
        return {"ok": False, "msg": u"没设图库目录"}
    files = b.get("files") or []
    binroot = _join(root, BIN_DIR, time.strftime("%Y%m%d_%H%M%S"))
    os.makedirs(binroot, exist_ok=True)
    done, fail = 0, 0
    for f in files:
        src = _join(root, f.get("person", ""), f.get("fn", ""))
        if not src or not os.path.isfile(src):
            fail += 1
            continue
        base = os.path.basename(src)
        stem, ext = os.path.splitext(base)
        tgt = os.path.join(binroot, base)
        i = 1
        while os.path.exists(tgt):
            tgt = os.path.join(binroot, "%s_%d%s" % (stem, i, ext))
            i += 1
        try:
            shutil.move(src, tgt)
            done += 1
        except Exception:
            fail += 1
    return {"ok": True, "done": done, "fail": fail, "bin": binroot}



# ==================== 上传 ====================
_FACE_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "face", ".venv", "Scripts", "python.exe")
_FACE_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "face", "assign.py")


def _safe_fn(name):
    name = os.path.basename(name or "file")
    name = "".join(ch for ch in name if ch not in '/\\:*?"<>|')
    return name or "file"


def _uniq(d, fn):
    p = os.path.join(d, fn)
    if not os.path.exists(p):
        return p
    base, ext = os.path.splitext(fn)
    k = 1
    while True:
        p = os.path.join(d, "%s_%d%s" % (base, k, ext))
        if not os.path.exists(p):
            return p
        k += 1


def _run_assign(root):
    try:
        _log("assign start " + root)
        r = subprocess.run([_FACE_PY, _FACE_SCRIPT, root, "0.42"],
                           capture_output=True, text=True, timeout=1800,
                           creationflags=0x08000000)
        _log("assign out: " + (r.stdout or "").strip() + " " + (r.stderr or "")[-200:])
    except Exception as e:
        _log("assign fail: %r" % (e,))


def _log(msg):
    try:
        with io.open(os.path.join(BASE, "upload.log"), "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


@app.post("/api/upload")
async def api_upload(request: _Request):
    root = _groot()
    if not root or not os.path.isdir(root):
        return {"ok": False, "msg": "先在图库设置里选目录"}
    form = await request.form()
    mode = (form.get("mode") or "manual").strip()
    to = (form.get("to") or "").strip()
    ups = form.getlist("files")
    if not ups:
        return {"ok": False, "msg": "没选文件"}

    if mode == "smart":
        target = os.path.join(root, UNSORTED)
    else:
        if not to:
            return {"ok": False, "msg": "选一个卡片"}
        target = os.path.join(root, to)
    if _join(root, os.path.basename(target)) is None:
        return {"ok": False, "msg": "路径不对"}
    os.makedirs(target, exist_ok=True)

    saved = []
    for u in ups:
        fn = _safe_fn(getattr(u, "filename", "") or "file")
        ext = os.path.splitext(fn)[1].lower()
        if ext not in MEDIA_EXT:
            continue
        dst = _uniq(target, fn)
        try:
            with open(dst, "wb") as f:
                while True:
                    chunk = await u.read(1024 * 512)
                    if not chunk:
                        break
                    f.write(chunk)
            saved.append(os.path.basename(dst))
        except Exception:
            continue
        finally:
            try:
                await u.close()
            except Exception:
                pass

    if mode == "smart" and saved:
        threading.Thread(target=_run_assign, args=(root,), daemon=True).start()

    _log("upload mode=%s to=%s n=%d" % (mode, to or UNSORTED, len(saved)))
    return {"ok": True, "n": len(saved), "mode": mode, "saved": saved}



@app.post("/api/close")
def api_close(payload: dict = _Body(default={})):
    """手动关图库：插一条 close 事件，立刻收回权限。"""
    with db() as c:
        c.execute("INSERT INTO events(ts,kind) VALUES(?,?)", (iso(now()), u"close"))
    return {"ok": True}


@app.post("/api/reset")
async def api_reset():
    """清空所有事件记录（保留设置）。"""
    try:
        with db() as c:
            c.execute("DELETE FROM events")
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "msg": "清不掉：%s" % e}


@app.post("/api/person/hide")
async def api_person_hide(req: Request):
    """隐藏/恢复一张卡片。图片文件不动。"""
    b = await req.json()
    name = (b.get("name") or u"").strip()
    on = bool(b.get("hide", True))
    if not name:
        return {"ok": False, "msg": u"缺名字"}
    root = _groot()
    if not root:
        return {"ok": False, "msg": u"图库目录没设"}
    st = _hidden_set(root)
    if on:
        st.add(name)
    else:
        st.discard(name)
    _save_hidden(root, st)
    return {"ok": True, "hidden": sorted(st)}


@app.post("/api/person/cover")
async def api_person_cover(req: Request):
    """把某张图设为卡片封面。"""
    b = await req.json()
    name = (b.get("name") or u"").strip()
    fn = (b.get("fn") or u"").strip()
    if not name or not fn:
        return {"ok": False, "msg": u"缺参数"}
    root = _groot()
    if not root:
        return {"ok": False, "msg": u"图库目录没设"}
    p = _join(root, name, fn)
    if not p or not os.path.isfile(p):
        return {"ok": False, "msg": u"这张图不在"}
    io.open(os.path.join(root, name, COVER_FILE), "w",
            encoding="utf-8").write(fn)
    return {"ok": True}


@app.post("/api/person/pin")
async def api_person_pin(req: Request):
    """置顶/取消置顶，最多 PIN_MAX 张。"""
    b = await req.json()
    name = (b.get("name") or u"").strip()
    on = bool(b.get("pin", True))
    if not name:
        return {"ok": False, "msg": u"缺名字"}
    lst = _pinned_list()
    if on:
        if name in lst:
            lst.remove(name)
        lst.insert(0, name)
        lst = lst[:PIN_MAX]
    else:
        if name in lst:
            lst.remove(name)
    _save_pinned(lst)
    return {"ok": True, "pinned": lst, "max": PIN_MAX}


BACKUP_DIR = os.path.join(BASE, "backup")


@app.post("/api/backup")
async def api_backup():
    """把数据库和关键设置打成一个 zip。"""
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        fn = u"watch_%s.zip" % ts
        fp = os.path.join(BACKUP_DIR, fn)
        import zipfile
        with zipfile.ZipFile(fp, "w", zipfile.ZIP_DEFLATED) as z:
            db_p = os.path.join(BASE, "data", "watch.db")
            if os.path.isfile(db_p):
                z.write(db_p, "watch.db")
        # 备份目录里只留最近 10 个
        olds = sorted([x for x in os.listdir(BACKUP_DIR) if x.startswith("watch_")])
        for x in olds[:-10]:
            try:
                os.remove(os.path.join(BACKUP_DIR, x))
            except Exception:
                pass
        return {"ok": True, "file": fn, "size": os.path.getsize(fp)}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

# ============ 视频列表 / 缩略图 ============
THUMB_DIR = u"_\u7f29\u7565\u56fe"


@app.get("/api/videos")
def api_videos(page: int = 0, size: int = 60):
    root = _groot()
    if not root:
        return {"ok": False, "msg": u"\u56fe\u5e93\u76ee\u5f55\u6ca1\u8bbe"}
    items = []
    for dp, dns, fs in os.walk(root):
        if THUMB_DIR in dp:
            continue
        for f in fs:
            if f.lower().endswith((".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv")):
                person = os.path.basename(dp)
                try:
                    sz = os.path.getsize(os.path.join(dp, f))
                except Exception:
                    sz = 0
                items.append({"person": person, "fn": f, "size": sz, "video": True,
                              "url": "/media/%s/%s" % (person, f)})
    items.sort(key=lambda x: -x["size"])
    total = len(items)
    items = items[page * size:(page + 1) * size]
    return {"ok": True, "total": total, "page": page, "size": size, "items": items}


@app.get("/thumb/{person}/{fn}")
def get_thumb(person: str, fn: str):
    root = _groot()
    if not root:
        return JSONResponse({"ok": False}, status_code=404)
    h = hashlib.md5(fn.encode("utf-8")).hexdigest()[:12]
    p = os.path.join(root, THUMB_DIR, h + ".webp")
    if os.path.exists(p):
        return FileResponse(p, media_type="image/webp")
    # 没有缩略图就回原图
    src = _join(root, person, fn)
    if src and os.path.exists(src):
        return FileResponse(src)
    return JSONResponse({"ok": False}, status_code=404)


# ============ 行为数据 / 收藏 / 替代行为 ============
@app.get("/api/hourly")
def api_hourly(days: int = 60):
    """按小时 x 星期几统计冲动与破戒。"""
    lo = (now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    grid = [[0] * 24 for _ in range(7)]       # 冲动次数
    bad = [[0] * 24 for _ in range(7)]        # 破戒次数
    with db() as c:
        rs = c.execute("SELECT ts, kind FROM events WHERE ts >= ?", (lo,)).fetchall()
    for ts, kind in rs:
        try:
            t = dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        except Exception:
            continue
        wd = (t.weekday() + 1) % 7            # 0=周日
        if kind == "want":
            grid[wd][t.hour] += 1
        elif kind == "done":
            bad[wd][t.hour] += 1
    return {"ok": True, "want": grid, "done": bad, "days": days}


@app.get("/api/reasons")
def api_reasons(days: int = 90):
    lo = (now() - dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    cnt = {}
    with db() as c:
        rs = c.execute("SELECT reason FROM events WHERE kind='done' AND ts >= ?", (lo,)).fetchall()
    for (r,) in rs:
        r = (r or u"").strip()
        if not r:
            continue
        cnt[r] = cnt.get(r, 0) + 1
    items = sorted(cnt.items(), key=lambda x: -x[1])
    return {"ok": True, "items": [{"reason": k, "n": v} for k, v in items]}


@app.post("/api/reason")
def api_reason(payload: dict = _Body(...)):
    """给最近一条 done 记录补原因。"""
    r = (payload or {}).get("reason") or u""
    wid = int((payload or {}).get("watch_sec") or 0)
    with db() as c:
        row = c.execute("SELECT id FROM events WHERE kind='done' ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return {"ok": False, "msg": u"\u6ca1\u6709\u8bb0\u5f55"}
        c.execute("UPDATE events SET reason=?, watch_sec=? WHERE id=?", (r, wid, row[0]))
    return {"ok": True}


@app.get("/api/fav")
def api_fav_list():
    with db() as c:
        rs = c.execute("SELECT person, fn FROM fav ORDER BY id DESC").fetchall()
    return {"ok": True, "items": [{"person": p, "fn": f,
                                   "url": "/media/%s/%s" % (p, f)} for p, f in rs]}


@app.post("/api/fav/toggle")
def api_fav_toggle(payload: dict = _Body(...)):
    person = (payload or {}).get("person") or u""
    fn = (payload or {}).get("fn") or u""
    if not person or not fn:
        return {"ok": False, "msg": u"\u7f3a\u53c2\u6570"}
    with db() as c:
        row = c.execute("SELECT id FROM fav WHERE person=? AND fn=?", (person, fn)).fetchone()
        if row:
            c.execute("DELETE FROM fav WHERE id=?", (row[0],))
            return {"ok": True, "on": False}
        c.execute("INSERT INTO fav(ts, person, fn) VALUES(?,?,?)",
                  (iso(now()), person, fn))
    return {"ok": True, "on": True}


@app.get("/api/bin")
def api_bin():
    """回收站内容。"""
    root = _groot()
    b = os.path.join(root, BIN_DIR) if root else u""
    if not b or not os.path.isdir(b):
        return {"ok": True, "items": [], "size": 0}
    items = []
    total = 0
    for d in sorted(os.listdir(b)):
        dp = os.path.join(b, d)
        if not os.path.isdir(dp):
            continue
        n = 0
        sz = 0
        for dp2, _, fs in os.walk(dp):
            for f in fs:
                n += 1
                try:
                    sz += os.path.getsize(os.path.join(dp2, f))
                except Exception:
                    pass
        total += sz
        items.append({"name": d, "n": n, "size": sz})
    return {"ok": True, "items": items, "size": total}


@app.post("/api/bin/purge")
def api_bin_purge():
    root = _groot()
    b = os.path.join(root, BIN_DIR) if root else u""
    if not b or not os.path.isdir(b):
        return {"ok": True, "freed": 0}
    freed = 0
    for d in os.listdir(b):
        dp = os.path.join(b, d)
        if os.path.isdir(dp):
            for dp2, _, fs in os.walk(dp):
                for f in fs:
                    try:
                        freed += os.path.getsize(os.path.join(dp2, f))
                    except Exception:
                        pass
            shutil.rmtree(dp, ignore_errors=True)
        elif os.path.isfile(dp):
            try:
                freed += os.path.getsize(dp)
            except Exception:
                pass
            os.remove(dp)
    return {"ok": True, "freed": freed}


@app.post("/api/person/merge")
def api_person_merge(payload: dict = _Body(...)):
    """把 src 里的所有文件并进 dst（dst 不存在则新建）。"""
    root = _groot()
    src = (payload or {}).get("src") or []
    dst = ((payload or {}).get("dst") or u"").strip()
    if isinstance(src, str):
        src = [src]
    src = [x for x in src if x and x != dst]
    if not root or not dst or not src:
        return {"ok": False, "msg": u"\u53c2\u6570\u4e0d\u5168"}
    if _bad_name(dst):
        return {"ok": False, "msg": u"\u540d\u5b57\u6709\u975e\u6cd5\u5b57\u7b26"}
    dd = os.path.join(root, dst)
    os.makedirs(dd, exist_ok=True)
    done = fail = 0
    for name in src:
        sd = os.path.join(root, name)
        if not os.path.isdir(sd):
            fail += 1
            continue
        for dp2, _, fs in os.walk(sd):
            for f in fs:
                sp = os.path.join(dp2, f)
                tgt = os.path.join(dd, f)
                if os.path.exists(tgt):
                    base, ext = os.path.splitext(f)
                    k = 1
                    while os.path.exists(os.path.join(dd, u"%s_%d%s" % (base, k, ext))):
                        k += 1
                    tgt = os.path.join(dd, u"%s_%d%s" % (base, k, ext))
                try:
                    shutil.move(sp, tgt)
                    done += 1
                except Exception:
                    fail += 1
        try:
            shutil.rmtree(sd, ignore_errors=True)
        except Exception:
            pass
    return {"ok": True, "done": done, "fail": fail}


@app.post("/api/person/mkfrom")
def api_person_mkfrom(payload: dict = _Body(...)):
    """把多选的文件移进一张新卡（不存在就建）。"""
    root = _groot()
    files = (payload or {}).get("files") or []
    name = ((payload or {}).get("name") or u"").strip()
    if not root or not name or not files:
        return {"ok": False, "msg": u"\u53c2\u6570\u4e0d\u5168"}
    if _bad_name(name):
        return {"ok": False, "msg": u"\u540d\u5b57\u6709\u975e\u6cd5\u5b57\u7b26"}
    dd = os.path.join(root, name)
    os.makedirs(dd, exist_ok=True)
    done = fail = 0
    for it in files:
        person = it.get("person") or u""
        fn = it.get("fn") or u""
        sp = _join(root, person, fn)
        if not sp or not os.path.isfile(sp):
            fail += 1
            continue
        tgt = os.path.join(dd, fn)
        if os.path.exists(tgt):
            base, ext = os.path.splitext(fn)
            k = 1
            while os.path.exists(os.path.join(dd, u"%s_%d%s" % (base, k, ext))):
                k += 1
            tgt = os.path.join(dd, u"%s_%d%s" % (base, k, ext))
        try:
            shutil.move(sp, tgt)
            done += 1
        except Exception:
            fail += 1
    return {"ok": True, "done": done, "fail": fail}


@app.get("/api/recent")
def api_recent(days: int = 7):
    root = _groot()
    if not root:
        return {"ok": False, "items": []}
    lo = time.time() - days * 86400
    items = []
    for dp, dns, fs in os.walk(root):
        if THUMB_DIR in dp or BIN_DIR in dp:
            continue
        person = os.path.basename(dp)
        for f in fs:
            if not f.lower().endswith(MEDIA_EXT):
                continue
            p = os.path.join(dp, f)
            try:
                m = os.path.getmtime(p)
            except Exception:
                continue
            if m < lo:
                continue
            items.append({"person": person, "fn": f, "mtime": int(m),
                          "video": f.lower().endswith(VIDEO_EXT),
                          "url": "/media/%s/%s" % (person, f)})
    items.sort(key=lambda x: -x["mtime"])
    return {"ok": True, "items": items[:300], "total": len(items)}


app.mount("/", StaticFiles(directory=os.path.join(BASE, "static"), html=True), name="s")


if __name__ == "__main__":
    import uvicorn
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    try:
        import socket as _sk
        _ips = [i for i in _sk.gethostbyname_ex(_sk.gethostname())[2]
                if i and not i.startswith("127.")]
    except Exception:
        _ips = []
    print("habit-log ready on port %d" % port)
    for _i in _ips:
        print("  http://%s:%d" % (_i, port))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
