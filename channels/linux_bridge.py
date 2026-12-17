#!/usr/bin/env python3
"""WSL 侧最小微信桥：Xvfb :99 + xdotool + tesseract。

不碰 Windows 前台。HTTP:
  GET /send?to=<chat>&text=...
  GET /messages
窗口会在操作前自动归一化到 916x666 @ (261,117)；录音/附件按钮坐标按窗口比例计算。
"""
from __future__ import annotations

import logging

LOG = logging.getLogger("wechat-linux-channel")
import array, atexit, contextlib, functools, json, math, os, re, secrets, shutil, subprocess, sys, tempfile, threading, time, wave
try:
    import fcntl
except ImportError:      # Windows 测试环境没有 fcntl；生产 bridge 在 WSL
    fcntl = None
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import linux_db
except Exception:
    linux_db = None
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote

DISPLAY = os.environ.get("WLC_DISPLAY") or os.environ.get("WECHAT_DISPLAY", ":99")
ENV = dict(os.environ, DISPLAY=DISPLAY)
#: 所有截图/裁剪/试音临时文件都在 0700 私有目录，进程退出自动清掉。
_TMP_DIR = tempfile.mkdtemp(prefix="wx-bridge-")
try:
    os.chmod(_TMP_DIR, 0o700)
except OSError:
    pass
atexit.register(shutil.rmtree, _TMP_DIR, ignore_errors=True)


def _tmp(name: str) -> str:
    return os.path.join(_TMP_DIR, name)
#: 默认只绑回环；要在别的机器访问必须显式 WLC_BRIDGE_HOST=0.0.0.0 并自负防火墙。
HOST = os.environ.get("WLC_BRIDGE_HOST", "127.0.0.1")
#: 写接口 token；不设 env 时自动落盘一个，客户端从同一文件读。
_SHOTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "_shots")
TOKEN_FILE = os.path.join(_SHOTS, "bridge_token")
BRIDGE_LOCK_FILE = os.path.join(_SHOTS, "bridge.lock")


def _load_token() -> str:
    tok = (os.environ.get("WLC_BRIDGE_TOKEN") or "").strip()
    if tok:
        return tok
    try:
        tok = open(TOKEN_FILE, encoding="utf-8").read().strip()
        if tok:
            try:
                os.chmod(TOKEN_FILE, 0o600)
            except OSError:
                pass
            return tok
    except OSError:
        # silent-ok: 第一次启动还没 token 文件，下面生成
        pass
    tok = secrets.token_hex(16)
    try:
        os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(tok)
        os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        # silent-ok: 落盘失败仍用内存 token；客户端读不到会 401，需显式设 env
        pass
    return tok


BRIDGE_TOKEN = _load_token()
VOICE_SENT: dict[str, dict] = {}
VOICE_STATE_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "_shots", "voice_sent.json")


_IDEM_SEP = chr(31)


def _load_voice_sent() -> dict[str, dict]:
    try:
        raw = json.load(open(VOICE_STATE_FILE, encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        # 旧版 key 只有 client_msg_id、没有 chat；无法判断会话，丢弃。
        return {k: v for k, v in raw.items()
                if isinstance(v, dict) and _IDEM_SEP in str(k)}
    except (OSError, ValueError):
        return {}


def _persist_voice_sent() -> None:
    try:
        now = time.time()
        for k in [k for k, v in VOICE_SENT.items()
                  if now - float((v or {}).get("at") or 0) > 3600]:
            VOICE_SENT.pop(k, None)
        for k in sorted(VOICE_SENT, key=lambda x: VOICE_SENT[x].get("at", 0))[:-100]:
            VOICE_SENT.pop(k, None)
        os.makedirs(os.path.dirname(VOICE_STATE_FILE), exist_ok=True)
        tmp = VOICE_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(VOICE_SENT, f, ensure_ascii=False, indent=1)
        os.replace(tmp, VOICE_STATE_FILE)
    except OSError:
        # silent-ok: 状态文件写不了只影响跨重启幂等，不影响本次发送
        pass


VOICE_SENT.update(_load_voice_sent())
SENT_IDS_FILE = os.path.join(_SHOTS, "sent_ids.json")
SENT_IDS: dict[str, dict] = {}
#: 文本/文件/图片/语音的幂等检查、发送与状态落盘必须串行。
SEND_IDEM_LOCK = threading.RLock()


def _serialized_send(fn):
    """同一 client_msg_id 的检查 + 发送 + 记录在锁内串行。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with SEND_IDEM_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def _load_sent_ids() -> dict:
    try:
        raw = json.load(open(SENT_IDS_FILE, encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        out = {}
        for kind, rows in raw.items():
            if not isinstance(rows, dict):
                continue
            # 旧版 key 只有 client_msg_id、没有 chat；无法判断会话，丢弃。
            clean = {k: v for k, v in rows.items()
                     if isinstance(v, dict) and _IDEM_SEP in str(k)}
            if clean:
                out[kind] = clean
        return out
    except (OSError, ValueError):
        return {}


def _persist_sent_ids() -> None:
    try:
        os.makedirs(_SHOTS, exist_ok=True)
        tmp = SENT_IDS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(SENT_IDS, f, ensure_ascii=False, indent=1)
        os.replace(tmp, SENT_IDS_FILE)
    except OSError:
        # silent-ok: 状态落盘失败只影响跨重启幂等，不阻塞发送
        pass


def _canonical_chat(chat: str) -> str:
    """把别名/显示名解析成账号标识；DB 不可用或解析不到才退回原值。"""
    raw = str(chat or "")
    if not raw or linux_db is None:
        return raw
    try:
        return str(linux_db.resolve(raw) or raw)
    except Exception:  # noqa: BLE001
        # silent-ok: DB 不可用时退回原值，至少同字面 chat 仍可幂等
        return raw


def _idem_key(chat: str, cid: str) -> str:
    if not cid:
        return ""
    return "%s%s%s" % (_canonical_chat(chat), _IDEM_SEP, cid)

def _sent_dup(kind: str, cid: str):
    if not cid:
        return None
    d = SENT_IDS.get(kind) or {}
    old = d.get(cid)
    if old and time.time() - float(old.get("at") or 0) < 600:
        return dict(old, duplicate=True, why=old.get("why") or "already_sent")
    return None


def _sent_remember(kind: str, cid: str, res: dict) -> None:
    if not cid:
        return
    d = SENT_IDS.setdefault(kind, {})
    d[cid] = dict(res, at=time.time())
    for k in sorted(d, key=lambda x: d[x].get("at", 0))[:-100]:
        d.pop(k, None)
    _persist_sent_ids()


SENT_IDS.update(_load_sent_ids())
#: 最近一次发送的结果（/health 用；只留一行，不带正文）
LAST_SEND: dict = {}
#: 异步发送任务：默认 /send_file /send_image 仍同步，async=1 时走这里。
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
JOBS_MAX = int(os.environ.get("WLC_JOBS_MAX") or 100)
JOBS_TTL = float(os.environ.get("WLC_JOBS_TTL") or 3600.0)


def _prune_jobs(now: float | None = None) -> None:
    """清理过期/超量的已完成任务；运行中的任务不淘汰。"""
    now = time.time() if now is None else float(now)
    with JOBS_LOCK:
        for jid, job in list(JOBS.items()):
            if job.get("status") not in ("done", "failed"):
                continue
            finished = float(job.get("finished") or job.get("created") or 0.0)
            if now - finished > JOBS_TTL:
                JOBS.pop(jid, None)
        while len(JOBS) >= JOBS_MAX:
            done = [(float(j.get("finished") or j.get("created") or 0.0), jid)
                    for jid, j in JOBS.items()
                    if j.get("status") in ("done", "failed")]
            if not done:
                break
            JOBS.pop(min(done)[1], None)


def _mark_send(to: str, text: str, status: str, why: str = "") -> None:
    LAST_SEND.update({"at": round(time.time(), 3), "to": to,
                      "status": status, "why": why,
                      "text_len": len(text or "")})

# 当前窗口实测几何（xdotool getwindowgeometry）
WIN = (261, 117, 916, 666)
#: 录音/附件 Send 用**比例**而不是绝对像素：窗口归一化后仍可重算，升级/挪窗不漂。
VOICE_BTN_RATIO = (808 / 916.0, 626 / 666.0)
FILE_SEND_RATIO = (863 / 916.0, 636 / 666.0)
VOICE_SINK = (os.environ.get("WLC_VOICE_SINK") or "RDPSink").strip()
VOICE_SOURCE = VOICE_SINK + ".monitor"
def _ratio_point(ratio):
    """比例坐标 → 当前归一化窗口的屏幕坐标。"""
    return (WIN[0] + int(round(WIN[2] * float(ratio[0]))),
            WIN[1] + int(round(WIN[3] * float(ratio[1]))))


#: 兼容旧调用/日志：按当前归一化几何算出的录音点
VOICE_BTN_REL = (int(round(WIN[2] * VOICE_BTN_RATIO[0])),
                 int(round(WIN[3] * VOICE_BTN_RATIO[1])))
FILE_SEND_REL = (int(round(WIN[2] * FILE_SEND_RATIO[0])),
                 int(round(WIN[3] * FILE_SEND_RATIO[1])))
# 相对窗口的裁剪区
SESSION = (WIN[0]+70, WIN[1]+80, WIN[0]+310, WIN[1]+650)
CHAT    = (WIN[0]+320, WIN[1]+70, WIN[0]+900, WIN[1]+560)
INPUT_XY = (WIN[0]+590, WIN[1]+585)
LOCK = threading.RLock()

def run(cmd, **kw):
    kw.setdefault("timeout", 20.0)
    try:
        return subprocess.run(cmd, env=ENV, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", **kw)
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        err = e.stderr or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        LOG.warning("命令超时（%.0fs）：%s", float(kw.get("timeout") or 0), str(cmd[:2])[:80])
        return subprocess.CompletedProcess(cmd, 124, out, err)

def _window_ids() -> list[str]:
    """找微信窗口：名称/class/中文名三种兜底，别只认 ^Weixin$。

    重启或窗口最大化后，窗口标题/选择器可能变化；这里多给两条命名路径，
    找不到仍返回空，不猜。
    """
    for sel in (["--name", "^Weixin$"], ["--class", "Weixin"],
                ["--class", "weixin"], ["--name", "微信"]):
        try:
            r = run(["xdotool", "search", "--onlyvisible"] + sel)
            ids = [x for x in (r.stdout or "").split() if x.strip()]
            if ids:
                return ids
        except Exception:               # noqa: BLE001
            # silent-ok: 单个选择器失败就换下一条；全部失败返回空由调用方处理
            continue
    return []


def _geometry_of(wid: str) -> dict:
    """xdotool 的 shell 输出 → {x,y,w,h}；读不到返回空 dict。"""
    try:
        out = run(["xdotool", "getwindowgeometry", "--shell", wid]).stdout or ""
        d = {}
        for line in out.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                d[k.strip()] = int(v.strip())
        # xdotool 的 `--shell` 实际是 X/Y（不是 WINDOW_X/WINDOW_Y）。
        _x = d.get("WINDOW_X", d.get("X", -1))
        _y = d.get("WINDOW_Y", d.get("Y", -1))
        if {"WIDTH", "HEIGHT"} <= set(d) and _x >= 0 and _y >= 0:
            return {"x": _x, "y": _y, "w": d["WIDTH"], "h": d["HEIGHT"]}
    except Exception:                   # noqa: BLE001
        # silent-ok: 读不到几何 = 这轮不输入，调用方会收到 window_geometry
        pass
    return {}


def _atspi_addr() -> str:
    """当前 AT-SPI bus 地址：env 优先，其次微信启动时落盘的地址。"""
    addr = os.environ.get("AT_SPI_BUS_ADDRESS") or ""
    if addr:
        return addr
    for f in ("/tmp/wx5_atspi_addr", "/tmp/wx_atspi_addr", "/tmp/wx4_atspi_addr"):
        try:
            v = open(f, encoding="utf-8").read().strip()
            if v:
                return v
        except OSError:
            # silent-ok: 地址文件不存在是正常启动路径，继续试下一个候选
            pass
    return ""


def atspi_title_matches(name: str) -> bool:
    """AT-SPI 标题 label 是否已切到目标；比截图 OCR 稳定。"""
    addr = _atspi_addr()
    if not addr:
        return False
    want = (name or "").strip().casefold()
    aliases = {want}
    if want in ("文件传输助手", "文件传输", "filehelper", "file transfer"):
        aliases |= {"文件传输助手", "file transfer", "filehelper"}
    try:
        os.environ["AT_SPI_BUS_ADDRESS"] = addr
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
        Atspi.init()
        d = Atspi.get_desktop(0)
        found = [False]
        def walk(n, dep=0):
            if dep > 30 or found[0]:
                return
            try:
                if n.get_role().value_nick == "label":
                    if (n.get_name() or "").strip().casefold() in aliases:
                        found[0] = True
                        return
            except Exception:  # noqa: BLE001
                # silent-ok: 单个节点取 role/name 失败就跳过，继续遍历
                pass
            for i in range(n.get_child_count()):
                try:
                    walk(n.get_child_at_index(i), dep + 1)
                except Exception:  # noqa: BLE001
                    # silent-ok: 单个子树失效就跳过，不能让一个坏节点拖垮整次核验
                    pass
        walk(d)
        return found[0]
    except Exception as e:  # noqa: BLE001
        LOG.info("AT-SPI 标题核验失败：%s: %s", type(e).__name__, str(e)[:120])
        return False


def atspi_open_chat(name: str) -> bool:
    """用 AT-SPI 会话列表切会话，再用 XTest 点列表项坐标。

    关键点：
    - 必须 `Atspi.init()`；
    - 会话列表在树深 ~16 层（不能只走几层）；
    - 点之前先 activate 微信窗口；
    - 列表项坐标点，不调用 Action.DoAction（Qt 自绘控件会崩）。
    """
    addr = _atspi_addr()
    if not addr:
        return False
    if atspi_title_matches(name):
        return True
    try:
        os.environ["AT_SPI_BUS_ADDRESS"] = addr
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
        Atspi.init()
        d = Atspi.get_desktop(0)

        def find_list(n, dep=0):
            if dep > 24:
                return None
            try:
                if n.get_role().value_nick == "list" and (n.get_name() or "") in (
                        "Chats", "会话", "對話"):
                    return n
            except Exception:  # noqa: BLE001
                # silent-ok: 单个节点取 role 失败就继续找
                pass
            for i in range(n.get_child_count()):
                try:
                    got = find_list(n.get_child_at_index(i), dep + 1)
                except Exception:  # noqa: BLE001
                    got = None
                if got is not None:
                    return got
            return None

        lst = find_list(d)
        if lst is None:
            return False
        want = (name or "").strip().casefold()
        aliases = {want}
        if want in ("文件传输助手", "文件传输", "filehelper", "file transfer"):
            aliases |= {"文件传输助手", "file transfer", "filehelper"}
        for i in range(lst.get_child_count()):
            c = lst.get_child_at_index(i)
            first = (c.get_name() or "").split(chr(10))[0].strip()
            if first.casefold() not in aliases:
                continue
            ex = c.get_extents(Atspi.CoordType.SCREEN)
            x, y = int(ex.x + ex.width / 2), int(ex.y + ex.height / 2)
            ids = _window_ids()
            if ids:
                run(["xdotool", "windowactivate", ids[0]])
            time.sleep(0.2)
            run(["xdotool", "mousemove", str(x), str(y), "click", "1"])
            time.sleep(0.8)
            for _ in range(8):
                if atspi_title_matches(name):
                    return True
                time.sleep(0.25)
            return False
    except Exception as e:  # noqa: BLE001
        LOG.info("AT-SPI 切会话失败：%s: %s", type(e).__name__, str(e)[:120])
    return False


def normalize():
    """把微信主窗口归位到固定几何，避免 openbox 挪窗后 OCR/点击坐标漂移。"""
    try:
        ids = _window_ids()
        if not ids:
            return None
        wid = ids[0]
        run(["xdotool","windowmove",wid,str(WIN[0]),str(WIN[1])])
        run(["xdotool","windowsize",wid,str(WIN[2]),str(WIN[3])])
        time.sleep(0.2)
        return wid
    except Exception:
        return None

def geometry_ok() -> bool:
    """窗口是否还在归一化位置/尺寸；不在就 normalize 一次，仍不对不输入。"""
    try:
        ids = _window_ids()
        if not ids:
            return False
        g = _geometry_of(ids[0])
        if not g:
            return False
        # 高度实测会带标题栏（677 vs 666），留 24px 余量；位置严格一点
        return (abs(g["x"] - WIN[0]) <= 8 and abs(g["y"] - WIN[1]) <= 8
                and abs(g["w"] - WIN[2]) <= 8 and abs(g["h"] - WIN[3]) <= 24)
    except Exception:                   # noqa: BLE001
        # silent-ok: 读不到几何就当作不满足（不盲输入）
        return False


def shot(path):
    normalize()
    # scrot 不覆盖已存在文件（会写成 _NNN.png），而调用方永远读原路径 →
    # 第二次起读到的都是旧图（chat_open 会一直失败）。
    try:
        os.unlink(path)
    except OSError:
        # silent-ok: 文件本来不存在；scrot 用 -o 也不覆盖，这里必须容错
        pass
    run(["scrot", path])

def ocr_tsv(path):
    r = run(["tesseract", path, "stdout", "-l", "chi_sim", "tsv"])
    rows = []
    for line in (r.stdout or "").splitlines()[1:]:
        p = line.split("\t")
        if len(p) < 12 or not p[11].strip():
            continue
        try:
            x,y,w,h = map(int, p[6:10])
            conf=float(p[10])
        except Exception:
            # silent-ok: 桥接层的单个请求失败不该拖垮收发（重试由调用方轮询）
            continue
        if conf < 20 or not p[11].strip():
            continue
        rows.append({"x":x,"y":y,"w":w,"h":h,"text":p[11].strip(),
                     "key":(p[2],p[3],p[4]),"conf":conf})
    return rows

def crop(src, dst, box, scale=2):
    x1,y1,x2,y2 = box
    run(["convert", src, "-crop", f"{x2-x1}x{y2-y1}+{x1}+{y1}", "+repage",
         "-resize", f"{scale*100}%", dst])

def group_lines(rows):
    groups={}
    for r in rows:
        g=groups.setdefault(r["key"], {"y":r["y"],"xmin":r["x"],"xmax":r["x"]+r["w"],"text":""})
        g["text"] = (g["text"]+" "+r["text"]).strip()
        g["y"]=min(g["y"],r["y"]); g["xmin"]=min(g["xmin"],r["x"]); g["xmax"]=max(g["xmax"],r["x"]+r["w"])
    return sorted(groups.values(), key=lambda g:(g["y"],g["xmin"]))

def message_side(xmin: float, xmax: float, mid: float) -> str:
    """按 2x 坐标判断左右；mid 必须是**同一坐标系**的聊天区宽度。"""
    return "me" if (xmin + xmax) / 2 > mid * 0.52 else "them"


def messages():
    with LOCK:
        p=_tmp("chat.png"); shot(p); crop(p, _tmp("chat_crop.png"), CHAT, 2)
        rows=ocr_tsv(_tmp("chat_crop.png"))
    lines=group_lines(rows)
    # crop 的是 2x 图，OCR 坐标也是 2x；阈值必须同样放大（原来混用会判错长气泡）
    mid=(CHAT[2]-CHAT[0]) * 2
    out=[]
    for g in lines:
        t=g["text"].strip()
        if not t or re.fullmatch(r"[\d:：\s]+", t): continue
        if g["xmin"] < 90 * 2: continue       # 头像/侧栏残片（2x）
        side="me" if (g["xmin"]+g["xmax"])/2 > mid*0.52 else "them"
        out.append({"side":side,"text":t,"x":g["xmin"],"y":g["y"]})
    # OCR 没有真实 local_id/time：给当前屏幕快照一组负 id（只在本屏幕内有意义），
    # 真实时间由本次抓取给出；source 明确标 OCR，避免和 DB 行混成一路。
    now = time.time()
    n = len(out)
    for i, row in enumerate(out):
        row.update({"id": -(n - i), "time": now, "source": "ocr"})
    return out

def find_chat(name):
    with LOCK:
        p=_tmp("list.png"); shot(p); crop(p, _tmp("list_crop.png"), SESSION, 3)
        # 列表是浅灰字；直接 OCR 会漏（整行会话名读不出来），先灰度+拉伸
        run(["convert", _tmp("list_crop.png"), "-colorspace", "Gray",
             "-contrast-stretch", "2%x2%", _tmp("list_crop2.png")])
        rows=ocr_tsv(_tmp("list_crop2.png"))
    lines=group_lines(rows)
    aliases={name.lower(), name, "file transfer" if "文件传输" in name else ""}
    if "文件传输" in name: aliases |= {"file transfer", "文件传输助手", "文件传输"}
    for g in lines:
        t=g["text"].strip().lower()
        if any(a and (a in t or t in a) for a in aliases):
            return (g["y"]//3 + SESSION[1] + 12)
    return None

def _clip_snapshot():
    """尽量保存当前 clipboard（图片/文本），发送后恢复，别把人剪贴板吃掉。"""
    try:
        r = run(["xclip", "-selection", "clipboard", "-o", "-t", "TARGETS"], timeout=3)
        targets = [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]
        for t in ("image/png", "text/uri-list", "UTF8_STRING", "text/plain"):
            if t not in targets:
                continue
            b = subprocess.run(["xclip", "-selection", "clipboard", "-o", "-t", t],
                               env=ENV, capture_output=True, timeout=8).stdout
            if b:
                return (t, b)
    except Exception:  # noqa: BLE001
        # silent-ok: 剪贴板读不到就退化为不恢复，不阻塞发送
        pass
    return None


def _clip_restore(snap) -> None:
    if not snap:
        return
    try:
        t, b = snap
        subprocess.run(["xclip", "-selection", "clipboard", "-t", t, "-i"],
                       input=b, env=ENV, check=False, timeout=8)
    except Exception:  # noqa: BLE001
        # silent-ok: 恢复失败不影响消息已发送
        pass


@contextlib.contextmanager
def _clip_guard():
    snap = _clip_snapshot()
    try:
        yield
    finally:
        _clip_restore(snap)


def _paste(text):
    if all(ord(c) < 128 for c in text):
        run(["xdotool","type","--clearmodifiers","--delay","15",text])
    else:
        with _clip_guard():
            p = subprocess.Popen(["xclip","-selection","clipboard","-loops","1"],
                                 stdin=subprocess.PIPE, text=True, env=ENV)
            p.stdin.write(text); p.stdin.close()
            time.sleep(.15)
            run(["xdotool","key","ctrl+v"])
            try:
                p.wait(timeout=2)
            except Exception:      # noqa: BLE001
                p.kill()
            time.sleep(0.2)

def open_chat(to):
    """先按会话列表定位并点开（比 Ctrl+F 稳）；找不到再退回搜索。"""
    try:
        y = find_chat(to)
        if not y:
            return False
        run(["xdotool", "mousemove", str(WIN[0] + 150), str(y), "click", "1"])
        time.sleep(0.8)
        return True
    except Exception:                   # noqa: BLE001
        # silent-ok: 点不开就走 Ctrl+F 搜索兜底
        return False


def search_open(to):
    """Ctrl+F 搜索并回车切会话（比列表 OCR 稳）。"""
    run(["xdotool", "key", "ctrl+f"]); time.sleep(.25)
    run(["xdotool", "key", "ctrl+a"]); run(["xdotool", "key", "BackSpace"])
    _paste(to); time.sleep(.6)
    run(["xdotool", "key", "Return"]); time.sleep(.8)


def title_ok(title: str, want: str) -> bool:
    """会话标题是否**精确**等于目标（去空格/小写）。不做子串匹配——
    `ChatName工作室` 不能因为包含 `ChatName` 就被当成同一个人。"""
    t = (title or "").replace(" ", "").lower()
    w = (want or "").replace(" ", "").lower()
    if not t or not w:
        return False
    if t == w:
        return True
    # 文件传输助手在 Linux 版标题是英文 "File Transfer"
    if ("文件传输" in w or w in ("filehelper", "filetransfer")) and             ("文件传输" in t or "filetransfer" in t):
        return True
    return False


def click_search_result(to):
    """搜索浮层里按 OCR 找目标联系人的行并点击（Enter 常常选不中）。"""
    try:
        p = _tmp("search.png")
        shot(p)
        crop(p, _tmp("search_crop.png"), SESSION, 2)
        rows = ocr_tsv(_tmp("search_crop.png"))
        want = (to or "").replace(" ", "").lower()
        for g in group_lines(rows):
            t = (g.get("text") or "").replace(" ", "").lower()
            if not want or not t:
                continue
            if want == t or (want in t and len(t) <= len(want) + 4):
                y = int(g["y"] / 2) + SESSION[1]
                run(["xdotool", "mousemove", str(WIN[0] + 170), str(y), "click", "1"])
                time.sleep(0.8)
                return True
    except Exception:                   # noqa: BLE001
        # silent-ok: 点不中就走返回 False，由调用方再试/报 not_sent
        pass
    return False


def chat_open(to):
    """OCR 会话标题，确认真的切过去了（点列表/搜索都可能失败）。"""
    try:
        p = _tmp("title.png")
        shot(p)
        crop(p, _tmp("title_crop.png"),
             # 只裁标题区：标题在 +25..+60；再往下会扫到第一条消息，右侧会扫到图标。
            (WIN[0] + 290, WIN[1] + 25, WIN[0] + 650, WIN[1] + 62), 3)
        rows = ocr_tsv(_tmp("title_crop.png"))
        title = "".join(g["text"] for g in group_lines(rows))
        return title_ok(title, to)
    except Exception:                   # noqa: BLE001
        # silent-ok: 标题确认失败就当没打开，走搜索兜底
        return False


def window_state() -> dict:
    """不截图、不 OCR，只用 xdotool 读窗口；/health 用。"""
    out = {"state": "none", "geometry": "", "ok": False}
    try:
        ids = _window_ids()
        if not ids:
            return {"state": "hidden", "geometry": "", "ok": False}
        g = _geometry_of(ids[0])
        if not g:
            return out
        out["geometry"] = "%dx%d" % (g["w"], g["h"])
        out["state"] = "main" if g["w"] >= 700 else "login"
        out["ok"] = True
    except Exception as e:  # noqa: BLE001
        out["err"] = "%s: %s" % (type(e).__name__, e)
    return out


def db_state() -> dict:
    if linux_db is None:
        return {"ok": False, "why": "unavailable"}
    try:
        rows = linux_db.messages("文件传输助手", 1, None)
        return {"ok": True, "rows": len(rows or [])}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "why": "%s: %s" % (type(e).__name__, str(e)[:80])}


_LOCKED_CACHE = {"at": 0.0, "value": False}
_LOCKED_TTL = 60.0


def locked_state(refresh: bool = True) -> bool:
    """微信锁屏页不是登录页，但窗口宽高像主窗；用 OCR 看中心文案。

    health() 传入 refresh=False，只读缓存，避免轮询截图/OCR 和发送抢窗口。
    """
    if not refresh and time.time() - float(_LOCKED_CACHE["at"]) < _LOCKED_TTL:
        return bool(_LOCKED_CACHE["value"])
    try:
        p = _tmp("lock.png")
        shot(p)
        crop(p, _tmp("lock_crop.png"),
             (WIN[0] + 150, WIN[1] + 240, WIN[0] + WIN[2] - 150, WIN[1] + 470), 2)
        text = " ".join(g.get("text") or "" for g in group_lines(ocr_tsv(_tmp("lock_crop.png"))))
        t = text.lower().replace(" ", "")
        value = any(x in t for x in ("locked", "unlock", "解锁"))
        _LOCKED_CACHE.update(at=time.time(), value=value)
        return value
    except Exception:  # noqa: BLE001
        # silent-ok: 截图/OCR 失败按未锁处理；发送前还会再验证
        return False


def _key_health() -> dict:
    try:
        return linux_db.key_health() if linux_db is not None else {"ok": False,
                                                                  "why": "db_unavailable"}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "why": "%s: %s" % (type(e).__name__, str(e)[:80])}


def health() -> dict:
    w = window_state()
    # db 每次 /health 都读一小条；解密有 mtime 缓存，正常 <100ms。
    return {"ok": True, "display": DISPLAY, "window": w,
            "login_required": w.get("state") != "main",
            "locked": locked_state(refresh=False),
            "db": db_state(), "keys": _key_health(),
            "last_send": {k: v for k, v in LAST_SEND.items() if k != "to"}}


def _find_atspi_button(label: str):
    """返回 AT-SPI 里可见 button 的屏幕中心；找不到 None。"""
    addr = _atspi_addr()
    if not addr:
        return None
    try:
        os.environ["AT_SPI_BUS_ADDRESS"] = addr
        import gi
        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
        Atspi.init()
        d = Atspi.get_desktop(0)
        found = []
        def walk(n, dep=0):
            if dep > 30 or found:
                return
            try:
                if n.get_role().value_nick in ("push button", "button") and                         (n.get_name() or "") == label:
                    ex = n.get_extents(Atspi.CoordType.SCREEN)
                    if ex.width > 0:
                        found.append((int(ex.x + ex.width / 2),
                                      int(ex.y + ex.height / 2)))
                        return
            except Exception:  # noqa: BLE001
                # silent-ok: 单个节点失效就继续找，不能拖垮整次查找
                pass
            for i in range(n.get_child_count()):
                try:
                    walk(n.get_child_at_index(i), dep + 1)
                except Exception:  # noqa: BLE001
                    # silent-ok: 单个子树失效就跳过，不能让一个坏节点拖垮整次查找
                    pass
        walk(d)
        return found[0] if found else None
    except Exception as e:  # noqa: BLE001
        LOG.info("AT-SPI 找按钮失败：%s: %s", type(e).__name__, str(e)[:120])
        return None


def _wsl_path(path: str) -> str:
    """Windows 盘符 → WSL /mnt/x；普通 Linux 路径原样。"""
    p = str(path or "").strip()
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", p)
    if m:
        return "/mnt/%s/%s" % (m.group(1).lower(), m.group(2).replace("\\", "/"))
    return p


def _file_echo(chat: str, base_id: int, wait: float = 10.0) -> bool:
    if linux_db is None:
        return False
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            if int(linux_db.last_file_id(chat) or 0) > base_id:
                return True
        except Exception:  # noqa: BLE001
            # silent-ok: 查库延迟时下一轮再试；确认不了仍回 unconfirmed
            pass
        time.sleep(0.25)
    return False


def _job_start(kind: str, fn, *args) -> dict:
    _prune_jobs()
    jid = secrets.token_hex(8)
    with JOBS_LOCK:
        if len(JOBS) >= JOBS_MAX:
            return {"ok": False, "status": "rejected",
                    "err": "too_many_jobs"}
        JOBS[jid] = {"id": jid, "kind": kind, "status": "queued",
                     "created": round(time.time(), 3), "result": None}
    def _worker():
        with JOBS_LOCK:
            JOBS[jid]["status"] = "running"
        try:
            res = fn(*args)
            with JOBS_LOCK:
                JOBS[jid].update(status="done", result=res,
                                 finished=round(time.time(), 3))
        except Exception as e:      # noqa: BLE001
            with JOBS_LOCK:
                JOBS[jid].update(status="failed", error="%s: %s" % (
                    type(e).__name__, e), finished=round(time.time(), 3))
    threading.Thread(target=_worker, daemon=True).start()
    return {"ok": True, "status": "accepted", "job_id": jid}


@_serialized_send
def send_file(to, path, client_msg_id: str = ""):
    """发文件：AT-SPI 切会话 → 剪贴板 text/uri-list → 粘贴 → AT-SPI 找 Send。

    微信 Linux 接受 `file:///...` 的 text/uri-list 粘贴，
    会在输入区显示附件卡片；这比点系统文件选择器稳，也不需要文件对话框。
    """
    path = _wsl_path(path)
    if not path or not os.path.isfile(path):
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "file_not_found", "path": path}
    _cid = str(client_msg_id or "").strip()
    _key = _idem_key(to, _cid)
    _old = _sent_dup("file", _key)
    if _old:
        return _old
    ui_to = to
    if linux_db is not None:
        try:
            ui_to = linux_db.display(to) or to
        except Exception:  # noqa: BLE001
            # silent-ok: 显示名解析失败按原值；AT-SPI 标题核验会兜底
            pass
    _base_id = int(linux_db.last_file_id(ui_to) or 0) if linux_db else 0
    try:
        normalize()
        with _clip_guard(), LOCK:
            if not atspi_open_chat(ui_to) and not chat_open(ui_to):
                return {"ok": False, "status": "not_sent", "may_have_sent": False,
                        "why": "chat_not_open"}
            uri = "file://" + quote(path)
            subprocess.run(["xclip", "-selection", "clipboard", "-loops", "1", "-t",
                            "text/uri-list", "-i"],
                           input=(uri + chr(13) + chr(10)).encode("utf-8"),
                           env=ENV, check=False, timeout=5)
            ids = _window_ids()
            if ids:
                run(["xdotool", "windowactivate", ids[0]])
            run(["xdotool", "mousemove", str(WIN[0] + 600),
                 str(WIN[1] + 590), "click", "1"])
            time.sleep(0.2)
            run(["xdotool", "key", "ctrl+v"])
            time.sleep(1.0)
            # 新版附件卡片的绿色 Send 在 AT-SPI 里 Extents 滞后，按归一化窗口
            # 的相对坐标点；找不到视觉坐标时才退回 AT-SPI。
            sx, sy = _ratio_point(FILE_SEND_RATIO)
            run(["xdotool", "mousemove", str(sx), str(sy), "click", "1"])
            time.sleep(1.5)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": "maybe_sent", "may_have_sent": True,
                "why": "%s: %s" % (type(e).__name__, str(e)[:120])}
    _confirmed = _file_echo(ui_to, _base_id, wait=10.0)
    _clear = _input_clear(os.path.basename(path))
    if not _confirmed and _clear is False:
        _mark_send(ui_to, "", "not_sent", "attachment_not_clear")
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "attachment_not_clear", "input_clear": False}
    _status = "sent" if _confirmed else "unconfirmed"
    _why = "db_confirmed" if _confirmed else "file_uri_sent"
    _mark_send(ui_to, "", _status, _why)
    _res = {"ok": True, "status": _status, "may_have_sent": True, "why": _why,
            "input_clear": _clear, "base_id": int(_base_id)}
    _sent_remember("file", _key, _res)
    return _res


def db_echo(to, text, t0, wait=10.0, base_id=0, allow_equal=False):
    """回车后查库确认"这条真的进库了"（WAL 会延迟，所以轮询）。"""
    if linux_db is None:
        return False
    want = (text or "").strip()[:40]
    if not want:
        return False
    try:
        linux_db.refresh()
    except Exception:  # noqa: BLE001
        # silent-ok: 刷新失败仍走原缓存，不能阻止发送后的确认尝试
        pass
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            rows = linux_db.messages(to, 30, None)
            for m in rows:
                if str(m.get("side") or "") != "me":
                    continue
                got = str(m.get("text") or "").strip()
                if not got:
                    continue
                _mid = int(m.get("id") or 0)
                if got.strip() != (text or "").strip():
                    continue
                if _mid > int(base_id or 0):
                    return True
                # base_id 可能刚好等于“这一条”的 id（WAL/时序）；只允许本次发送
                # 自己把这一条认回来，且时间不早于发送开始。默认 False 保测试/旧语义。
                if allow_equal and _mid == int(base_id or 0):
                    # base_id 已经是“这一条”时，时间可能早于 send 的 t0
                    # （WAL/时序），但文本精确匹配就说明它在库里，算确认。
                    return True
        except Exception:               # noqa: BLE001
            # silent-ok: 查库失败只是"没确认"，不影响已完成的发送
            pass
        time.sleep(0.5)
    return False


def _send_impl(to, text, client_msg_id: str = ""):
    """先点开会话 → 输入框 → Enter → 查库确认。

    失败状态（调用方据此决定是否重试）：
      not_sent   还没把正文送进输入框，确定没发
      maybe_sent 正文已进输入框 / 已按回车，但库确认失败
      sent       库里有这条（时间 >= 发送开始）
    """
    stage = "search"
    t0 = time.time()
    base_id = 0
    if not geometry_ok():
        normalize()
        if not geometry_ok():
            _mark_send(to, text, "not_sent", "window_geometry")
            return {"ok": False, "status": "not_sent", "may_have_sent": False,
                    "why": "window_geometry"}
    if locked_state():
        _mark_send(to, text, "not_sent", "wechat_locked")
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "wechat_locked"}
    ui_to = to
    if linux_db is not None:
        try:
            ui_to = linux_db.display(to) or to
        except Exception:               # noqa: BLE001
            # silent-ok: 解析不到显示名就按原值搜（可能正好是显示名）
            pass
    if linux_db is not None:
        try:
            _last = linux_db.messages(ui_to, 1, None)
            base_id = max([int(m.get("id") or 0) for m in _last] + [0])
        except Exception:               # noqa: BLE001
            # silent-ok: 拿不到 base_id 只影响查重严格度，不阻止正常发送
            pass
    try:
        normalize()
        with LOCK:
            # 已经在这个会话里就别按 Escape/点列表：Escape 会把当前会话关掉，
            # 点击也可能点到别人。AT-SPI 标题核验通过后不再用 OCR 二次否决。
            opened = chat_open(ui_to)
            if not opened:
                opened = atspi_open_chat(ui_to)
            if not opened:
                run(["xdotool", "key", "Escape"])       # 先关掉可能残留的搜索浮层
            if not opened and not (open_chat(ui_to) and chat_open(ui_to)):
                search_open(ui_to)
                if not chat_open(ui_to):
                    click_search_result(ui_to)
                if not chat_open(ui_to):
                    # 再试一次；仍不对就**不输入**，宁可 not_sent 也不发错人
                    run(["xdotool", "key", "Escape"])
                    search_open(ui_to)
                    click_search_result(ui_to)
                    if not chat_open(ui_to):
                        return {"ok": False, "status": "not_sent",
                                "may_have_sent": False, "why": "chat_not_open"}
            stage = "input"
            run(["xdotool","mousemove",str(WIN[0]+600),str(WIN[1]+590),"click","1"]); time.sleep(.2)
            run(["xdotool","key","ctrl+a"]); run(["xdotool","key","BackSpace"]); time.sleep(.1)
            stage = "typed"
            _paste(text); time.sleep(.25)
            stage = "enter"
            run(["xdotool","key","Return"]); time.sleep(.7)
    except Exception as e:
        may = stage in ("typed", "enter")
        _st = "maybe_sent" if may else "not_sent"
        _mark_send(ui_to, text, _st, f"{type(e).__name__}: {e}"[:120])
        return {"ok": False, "status": _st,
                "may_have_sent": may, "why": f"{type(e).__name__}: {e}"}
    # 先等 DB 2.5s。确认到就直接 sent；
    # 确认不到仍回 unconfirmed，LinuxChannel 会异步再查，绝不把没进库的说成 sent。
    _confirmed = db_echo(ui_to, text, t0, wait=4.0,
                         base_id=base_id, allow_equal=True)
    _clear = _input_clear(text)
    if _confirmed:
        _mark_send(ui_to, text, "sent", "db_confirmed")
        return {"ok": True, "status": "sent", "may_have_sent": True,
                "why": "db_confirmed", "input_clear": _clear,
                "base_id": int(base_id)}
    if _clear is False:
        _mark_send(ui_to, text, "not_sent", "input_not_clear")
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "input_not_clear", "input_clear": False}
    _mark_send(ui_to, text, "unconfirmed", "enter_sent_no_db")
    return {"ok": True, "status": "unconfirmed", "may_have_sent": True,
            "why": "enter_sent_no_db", "input_clear": _clear,
            "base_id": int(base_id)}


def send(to, text, client_msg_id: str = ""):
    """Send text; client_msg_id is the idempotency key (10-minute replay window)."""
    _cid = str(client_msg_id or "").strip()

    def _one():
        _key = _idem_key(to, _cid)
        _old = _sent_dup("text", _key)
        if _old:
            return _old
        # 在最外层抓一次剪贴板：open_chat/OCR/输入前都不该被 _paste 的内部时序影响。
        with _clip_guard():
            res = _send_impl(to, text, _cid)
        if _cid and (res.get("ok") or res.get("may_have_sent")):
            _sent_remember("text", _key, res)
        return res

    with SEND_IDEM_LOCK:
        return _one()


def _input_clear(want: str = "") -> bool | None:
    """发送后自检：输入区是否真的清空；OCR 不可用返回 None。"""
    try:
        p = _tmp("input_after.png")
        shot(p)
        crop(p, _tmp("input_after_crop.png"),
             (WIN[0] + 320, WIN[1] + 560, WIN[0] + 900, WIN[1] + 666), 2)
        got = " ".join(g.get("text") or "" for g in group_lines(
            ocr_tsv(_tmp("input_after_crop.png"))))
        if not got.strip():
            return True
        norm = "".join(ch for ch in got if not ch.isspace())
        w = "".join(ch for ch in str(want or "") if not ch.isspace())
        return not (w and w in norm)
    except Exception:  # noqa: BLE001
        # silent-ok: 截图/OCR 失败不能把已发消息误判成没发
        return None


def _source_outputs() -> set[str]:
    try:
        out = run(["pactl", "list", "short", "source-outputs"]).stdout or ""
        return {line.split()[0] for line in out.splitlines() if line.strip()}
    except Exception:  # noqa: BLE001
        # silent-ok: PulseAudio 不可用时返回空，发送侧会明确报 not_sent
        return set()


def _audio_probe() -> bool:
    """向 RDPSink 播 0.2s 440Hz 小音；验证播放通路，不录音。"""
    p = _tmp("audio_probe.wav")
    try:
        n = 3200
        pcm = array.array("h", [int(3000 * math.sin(2 * math.pi * 440 * i / 16000))
                                for i in range(n)])
        with wave.open(p, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            w.writeframes(pcm.tobytes())
        r = run(["paplay", "--device=" + VOICE_SINK, p], timeout=5)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        # silent-ok: 音频设备不在/paplay 失败时 selftest 明确报 false
        return False
    finally:
        try:
            os.unlink(p)
        except OSError:
            # silent-ok: 临时探针文件删不掉不阻塞自检
            pass


def layout() -> dict:
    """返回当前归一化窗口下的可点击坐标；只读，不点。"""
    voice = _ratio_point(VOICE_BTN_RATIO)
    fsend = _ratio_point(FILE_SEND_RATIO)
    inside = (WIN[0] <= voice[0] <= WIN[0] + WIN[2]
              and WIN[1] <= voice[1] <= WIN[1] + WIN[3]
              and WIN[0] <= fsend[0] <= WIN[0] + WIN[2]
              and WIN[1] <= fsend[1] <= WIN[1] + WIN[3])
    return {"window": list(WIN), "voice": list(voice),
            "file_send": list(fsend), "inside": bool(inside)}


def selftest(deep: bool = False) -> dict:
    """只读自检；deep=True 时点一下录音并取消，验证录音入口。"""
    checks = {}
    checks["window_geometry"] = bool(geometry_ok())
    checks["atspi"] = bool(_atspi_addr())
    try:
        checks["pulse"] = run(["pactl", "info"], timeout=5).returncode == 0
    except Exception:  # noqa: BLE001
        # silent-ok: pactl 不在就是音频不可用，selftest 明确报 false
        checks["pulse"] = False
    try:
        src = run(["pactl", "list", "short", "sources"], timeout=5).stdout or ""
        checks["voice_source"] = VOICE_SOURCE in src
    except Exception:  # noqa: BLE001
        # silent-ok: 同上，音频源探测失败按不可用处理
        checks["voice_source"] = False
    checks["recording_clean"] = not bool(_source_outputs())
    _lay = layout()
    checks["voice_xy"] = bool(_lay["inside"])
    checks["layout"] = bool(_lay["inside"])
    checks["audio_probe"] = _audio_probe()
    try:
        checks["media_keys"] = bool(linux_db.key_health().get("ok")) if linux_db else False
    except Exception:  # noqa: BLE001
        # silent-ok: key 探测失败按不可用报，不拖垮 selftest
        checks["media_keys"] = False
    if deep:
        before = _source_outputs()
        _vx, _vy = _ratio_point(VOICE_BTN_RATIO)
        run(["xdotool", "mousemove", str(_vx), str(_vy), "click", "1"])
        started = False
        for _ in range(30):
            time.sleep(0.1)
            if _source_outputs() - before:
                started = True
                break
        checks["record_probe"] = started
        if started:
            btn = _find_atspi_button("Cancel")
            if btn:
                run(["xdotool", "mousemove", str(btn[0]), str(btn[1]), "click", "1"])
            else:
                run(["xdotool", "key", "Escape"])
            for _ in range(10):
                time.sleep(0.2)
                if not (_source_outputs() - before):
                    break
            if _source_outputs() - before:
                run(["xdotool", "key", "Escape"])
                time.sleep(0.5)
            checks["record_probe_clean"] = not bool(_source_outputs() - before)
    return {"ok": all(checks.values()), "checks": checks,
            "host": HOST, "token_required": bool(BRIDGE_TOKEN),
            "layout": _lay, "voice_xy": _lay["voice"]}


def _image_echo(chat: str, base_id: int, wait: float = 10.0) -> bool:
    if linux_db is None:
        return False
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            if int(linux_db.last_image_id(chat) or 0) > base_id:
                return True
        except Exception:  # noqa: BLE001
            # silent-ok: 查库延迟时下一轮再试；确认不了仍回 unconfirmed
            pass
        time.sleep(0.25)
    return False


@_serialized_send
def send_image(to: str, path: str, client_msg_id: str = ""):
    """发原生图片：剪贴板 image/png → 粘贴 → 点附件 Send。"""
    path = _wsl_path(path)
    if not path or not os.path.isfile(path):
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "file_not_found", "path": path}
    if os.path.splitext(path)[1].lower() not in (".png", ".jpg", ".jpeg", ".webp",
                                                ".gif", ".bmp"):
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "unsupported_image"}
    if os.path.getsize(path) > 20 * 1024 * 1024:
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "image_too_large"}
    _cid = str(client_msg_id or "").strip()
    _key = _idem_key(to, _cid)
    _old = _sent_dup("image", _key)
    if _old:
        return _old
    try:
        with _png_for_clip(path) as clip_path:
            return _send_image_ui(to, path, clip_path, _cid)
    except RuntimeError as e:
        if "image_convert_failed" in str(e):
            return {"ok": False, "status": "not_sent", "may_have_sent": False,
                    "why": "image_convert_failed"}
        raise


@contextlib.contextmanager
def _png_for_clip(path: str):
    if path.lower().endswith(".png"):
        yield path
        return
    tmpdir = tempfile.mkdtemp(prefix="wx-image-")
    out = os.path.join(tmpdir, "image.png")
    try:
        try:
            r = run(["convert", path, out], timeout=20)
        except Exception as e:      # noqa: BLE001
            raise RuntimeError("image_convert_failed") from e
        if r.returncode != 0 or not os.path.isfile(out):
            raise RuntimeError("image_convert_failed")
        os.chmod(out, 0o600)
        yield out
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _send_image_ui(to, path, clip_path, cid):
    ui_to = to
    if linux_db is not None:
        try:
            ui_to = linux_db.display(to) or to
        except Exception:  # noqa: BLE001
            # silent-ok: 显示名失败按原值切，AT-SPI 标题核验兜底
            pass
    _base_id = int(linux_db.last_image_id(ui_to) or 0) if linux_db else 0
    try:
        normalize()
        with _clip_guard(), LOCK:
            if not atspi_open_chat(ui_to):
                return {"ok": False, "status": "not_sent", "may_have_sent": False,
                        "why": "chat_not_open"}
            subprocess.run(["xclip", "-selection", "clipboard", "-loops", "1", "-t", "image/png",
                            "-i", clip_path], env=ENV, check=False, timeout=5)
            _ix, _iy = _ratio_point((590 / 916.0, 585 / 666.0))
            run(["xdotool", "mousemove", str(_ix), str(_iy), "click", "1"])
            time.sleep(0.2)
            run(["xdotool", "key", "ctrl+v"])
            time.sleep(1.2)
            # 图片预览的发送用 Enter；附件卡片的视觉 Send 坐标不适用于图片
            run(["xdotool", "key", "Return"])
            time.sleep(1.5)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": "maybe_sent", "may_have_sent": True,
                "why": "%s: %s" % (type(e).__name__, str(e)[:120])}
    _confirmed = _image_echo(ui_to, _base_id, wait=10.0)
    _clear = _input_clear(os.path.basename(path))
    if not _confirmed and _clear is False:
        _mark_send(ui_to, "", "not_sent", "image_not_clear")
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "image_not_clear", "input_clear": False}
    _status = "sent" if _confirmed else "unconfirmed"
    _why = "db_confirmed" if _confirmed else "image_paste_sent"
    _mark_send(ui_to, "[image] %s" % os.path.basename(path), _status, _why)
    _res = {"ok": True, "status": _status, "may_have_sent": True, "why": _why,
            "input_clear": _clear, "base_id": int(_base_id)}
    _sent_remember("image", _idem_key(to, cid), _res)
    return _res


def _voice_base_id(chat: str) -> int:
    if linux_db is None:
        return 0
    try:
        return int(linux_db.last_voice_id(chat) or 0)
    except Exception:  # noqa: BLE001
        # silent-ok: 拿不到基线只影响确认强度，不阻止发送
        return 0


def _voice_echo(chat: str, base_id: int, wait: float = 3.0) -> bool:
    if linux_db is None:
        return False
    deadline = time.time() + wait
    while time.time() < deadline:
        try:
            if int(linux_db.last_voice_id(chat) or 0) > base_id:
                return True
        except Exception:  # noqa: BLE001
            # silent-ok: 查库延迟时下一轮再试；确认不了仍回 unconfirmed
            pass
        time.sleep(0.25)
    return False


def _send_voice_once(to: str, path: str, client_msg_id: str = "", confirm: bool = True):
    """发原生语音：点录音 → TTS 灌入 monitor → 回车发送。

    `client_msg_id` 是幂等键：同一键 10 分钟内重复请求直接返回上次结果，
    避免发送线程重投产生第二条语音。录音按钮在输入栏 (808,626)。
    
    把新 source-output 移到 RDPSink.monitor，播放 WAV，回车即发送。
    """
    path = _wsl_path(path)
    if not path or not os.path.isfile(path):
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "file_not_found", "path": path}
    if not path.lower().endswith(".wav"):
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "only_wav"}
    try:
        import wave
        with wave.open(path, "rb") as w:
            dur = w.getnframes() / float(w.getframerate() or 1)
    except Exception:  # noqa: BLE001
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "bad_wav"}
    if dur <= 0 or dur > 60:
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "duration_out_of_range"}
    _cid = str(client_msg_id or "").strip()
    _key = _idem_key(to, _cid)
    if _cid:
        _old = VOICE_SENT.get(_key)
        if _old and time.time() - float(_old.get("at") or 0) < 600:
            return dict(_old, duplicate=True, why=_old.get("why") or "already_sent")
    ui_to = to
    if linux_db is not None:
        try:
            ui_to = linux_db.display(to) or to
        except Exception:  # noqa: BLE001
            # silent-ok: 显示名失败按原值切，AT-SPI 标题核验兜底
            pass
    _base_id = _voice_base_id(ui_to)
    try:
        normalize()
        with LOCK:
            if not atspi_open_chat(ui_to):
                return {"ok": False, "status": "not_sent", "may_have_sent": False,
                        "why": "chat_not_open"}
            before = _source_outputs()
            _vx, _vy = _ratio_point(VOICE_BTN_RATIO)
            run(["xdotool", "mousemove", str(_vx), str(_vy), "click", "1"])
            idx = ""
            for _ in range(30):
                time.sleep(0.1)
                diff = _source_outputs() - before
                if diff:
                    idx = sorted(diff)[0]
                    break
            if not idx:
                run(["xdotool", "key", "Escape"])
                return {"ok": False, "status": "not_sent", "may_have_sent": False,
                        "why": "voice_button_no_recording"}
            if run(["pactl", "move-source-output", idx, VOICE_SOURCE]).returncode != 0:
                run(["xdotool", "key", "Escape"])
                return {"ok": False, "status": "not_sent", "may_have_sent": False,
                        "why": "audio_route_failed"}
            played = run(["paplay", "--device=" + VOICE_SINK, path], timeout=70)
            if played.returncode != 0:
                run(["xdotool", "key", "Escape"])
                return {"ok": False, "status": "not_sent", "may_have_sent": False,
                        "why": "playback_failed"}
            time.sleep(0.3)
            run(["xdotool", "key", "Return"])
            time.sleep(0.8)
            stopped = idx not in _source_outputs()
    except Exception as e:  # noqa: BLE001
        try:
            run(["xdotool", "key", "Escape"])
        except Exception:  # noqa: BLE001
            # silent-ok: 取消失败最多留下录音态，不再抛第二次
            pass
        return {"ok": False, "status": "not_sent", "may_have_sent": True,
                "why": "%s: %s" % (type(e).__name__, str(e)[:120])}
    _confirmed = _voice_echo(ui_to, _base_id, wait=10.0) if confirm else False
    _status = "sent" if _confirmed else "unconfirmed"
    _why = "db_confirmed" if _confirmed else "voice_enter_sent"
    _mark_send(ui_to, "[voice] %s" % os.path.basename(path),
               _status, _why)
    _res = {"ok": True, "status": _status, "may_have_sent": True,
            "why": _why, "recording_stopped": bool(stopped),
            "base_id": int(_base_id)}
    if _cid:
        VOICE_SENT[_key] = dict(_res, at=time.time(), to=ui_to)
        # 只留最近 100 条，避免无限长
        for k in sorted(VOICE_SENT, key=lambda x: VOICE_SENT[x].get("at", 0))[:-100]:
            VOICE_SENT.pop(k, None)
        _persist_voice_sent()
    return _res


def _split_wav(path: str, max_seconds: float = 50.0) -> tuple[str, list[str]]:
    """按 PCM 采样切成 <=max_seconds 的 WAV；返回（唯一目录, 路径列表），调用方删除目录。"""
    import wave
    tmpdir = tempfile.mkdtemp(prefix="wx-voice-")
    try:
        os.chmod(tmpdir, 0o700)
    except OSError:
        pass
    outs: list[str] = []
    try:
        with wave.open(path, "rb") as r:
            params = r.getparams()
            rate = r.getframerate() or 1
            step = max(1, int(rate * max_seconds))
            i = 0
            while True:
                frames = r.readframes(step)
                if not frames:
                    break
                out = os.path.join(tmpdir, "part_%d.wav" % i)
                with wave.open(out, "wb") as w:
                    w.setparams(params)
                    w.writeframes(frames)
                os.chmod(out, 0o600)
                outs.append(out)
                i += 1
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise
    return tmpdir, outs


@_serialized_send
def send_voice(to: str, path: str, client_msg_id: str = ""):
    """发原生语音；>60s 自动按 50s 分片，逐条发。"""
    path = _wsl_path(path)
    if not path or not os.path.isfile(path):
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "file_not_found", "path": path}
    if not path.lower().endswith(".wav"):
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "only_wav"}
    try:
        import wave
        with wave.open(path, "rb") as w:
            dur = w.getnframes() / float(w.getframerate() or 1)
    except Exception:  # noqa: BLE001
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "bad_wav"}
    cid = str(client_msg_id or "").strip()
    key = _idem_key(to, cid)
    if cid:
        old = VOICE_SENT.get(key)
        if old and time.time() - float(old.get("at") or 0) < 600:
            return dict(old, duplicate=True, why=old.get("why") or "already_sent")
    if dur <= 60:
        return _send_voice_once(to, path, cid)
    if dur > 300:
        return {"ok": False, "status": "not_sent", "may_have_sent": False,
                "why": "duration_too_long"}
    if cid:
        # 先落盘 in_progress；bridge 中途崩掉后同键不会再整段重发。
        VOICE_SENT[key] = {"ok": False, "status": "maybe_sent",
                           "may_have_sent": True, "why": "voice_in_progress",
                           "at": time.time(), "to": to}
        _persist_voice_sent()
    base = _voice_base_id(to)
    parts_dir, parts = _split_wav(path, 50.0)
    sent = 0
    try:
        for i, part in enumerate(parts):
            r = _send_voice_once(to, part, "", confirm=False)
            if r.get("ok"):
                sent += 1
            else:
                if cid:
                    VOICE_SENT[key].update({"status": "maybe_sent" if sent else "not_sent",
                                            "may_have_sent": bool(sent),
                                            "why": str(r.get("why") or "part_failed"),
                                            "at": time.time()})
                    _persist_voice_sent()
                return {"ok": False, "status": "maybe_sent" if sent else "not_sent",
                        "may_have_sent": bool(sent), "bad_part": i + 1,
                        "why": str(r.get("why") or "part_failed")}
    finally:
        shutil.rmtree(parts_dir, ignore_errors=True)
    confirmed = _voice_echo(to, base, wait=10.0)
    out = {"ok": True, "status": "sent" if confirmed else "unconfirmed",
           "may_have_sent": True,
           "why": "db_confirmed" if confirmed else "long_voice_split",
           "segments": len(parts), "base_id": int(base)}
    if cid:
        VOICE_SENT[key] = dict(out, at=time.time(), to=to)
        _persist_voice_sent()
    return out


def _int_query(q, name: str, default: int, minimum: int, maximum: int) -> int:
    raw = (q.get(name) or [str(default)])[0]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ValueError("invalid %s" % name)
    if value < minimum or value > maximum:
        raise ValueError("invalid %s" % name)
    return value


class H(BaseHTTPRequestHandler):
    def _authorized(self) -> bool:
        if not BRIDGE_TOKEN:
            return True
        if self.headers.get("X-Bridge-Token", "") == BRIDGE_TOKEN:
            return True
        try:
            q = parse_qs(urlparse(self.path).query)
            return (q.get("token") or [""])[0] == BRIDGE_TOKEN
        except Exception:  # noqa: BLE001
            # silent-ok: 解析失败按未授权处理
            return False

    def _j(self,obj,code=200):
        b=json.dumps(obj,ensure_ascii=False).encode(); self.send_response(code); self.send_header("Content-Type","application/json; charset=utf-8"); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u=urlparse(self.path); q=parse_qs(u.query)
        if not self._authorized():
            self._j({"ok": False, "err": "unauthorized"}, 401)
            return
        try:
            if u.path=="/recover_keys":
                try:
                    self._j({"ok": True, "keys": linux_db.recover_keys() if linux_db else {}})
                except Exception as e:  # noqa: BLE001
                    self._j({"ok": False, "err": "%s: %s" % (type(e).__name__, e)}, 500)
            elif u.path=="/selftest":
                self._j(selftest(deep=(q.get("deep") or ["0"])[0].lower() in ("1", "true", "yes")))
            elif u.path=="/job":
                _prune_jobs()
                jid=(q.get("id") or [""])[0]
                with JOBS_LOCK:
                    self._j({"ok": True, "job": JOBS.get(jid)})
            elif u.path=="/health": self._j(health())
            elif u.path=="/messages":
                chat=(q.get("chat") or [os.environ.get("WLC_DEFAULT_CHAT", "ChatName")])[0]
                try:
                    limit = _int_query(q, "limit", 50, 1, 200)
                    since_id = _int_query(q, "since_id", 0, 0, 10 ** 12)
                except ValueError as e:
                    self._j({"ok": False, "source": "db",
                             "err": str(e)}, 400)
                    return
                if linux_db is None:
                    self._j({"ok": False, "source": "db",
                             "err": "db_unavailable"}, 503)
                    return
                try:
                    self._j({"ok": True, "source": "db",
                             "messages": linux_db.messages(chat, limit, since_id)})
                    return
                except Exception as e:
                    LOG.warning("db 读失败：%s", e)
                # OCR 回退：先确认当前会话就是请求的 chat，再返回当前屏幕快照。
                # OCR 行用负的合成 id（仅当前屏幕有效）；since_id 是 DB 游标，不能用于
                # OCR，响应显式标 since_id_ignored，客户端不会把它当成 DB 游标过滤。
                try:
                    if chat_open(chat):
                        rows = messages()
                        if limit:
                            rows = rows[-limit:]
                        self._j({"ok": True, "source": "ocr",
                                 "messages": rows,
                                 "warning": "db_read_failed",
                                 "since_id_ignored": bool(since_id)})
                        return
                except Exception as e:  # noqa: BLE001
                    LOG.warning("OCR 回退确认会话失败：%s", e)
                self._j({"ok": False, "source": "db",
                         "err": "db_unavailable; requested chat is not open"},
                        503)
            elif u.path=="/open":
                to=(q.get("to") or [""])[0]
                try:
                    to = linux_db.display(to) or to if linux_db is not None else to
                except Exception:  # noqa: BLE001
                    # silent-ok: 显示名解析失败按原值切；切不到由 atspi_open_chat 返回 False
                    pass
                ok=atspi_open_chat(to)
                self._j({"ok": bool(ok), "to": to, "method": "atspi"})
            elif u.path=="/send":
                to=(q.get("to") or [""])[0]; text=(q.get("text") or [""])[0]
                cid=(q.get("client_msg_id") or [""])[0]
                self._j(send(to, text, cid))
            elif u.path=="/send_file":
                to=(q.get("to") or [""])[0]; path=(q.get("path") or [""])[0]
                cid=(q.get("client_msg_id") or [""])[0]
                if (q.get("async") or ["0"])[0].lower() in ("1", "true", "yes"):
                    self._j(_job_start("file", send_file, to, path, cid))
                else:
                    self._j(send_file(to,path,cid))
            elif u.path=="/send_image":
                to=(q.get("to") or [""])[0]; path=(q.get("path") or [""])[0]
                cid=(q.get("client_msg_id") or [""])[0]
                if (q.get("async") or ["0"])[0].lower() in ("1", "true", "yes"):
                    self._j(_job_start("image", send_image, to, path, cid))
                else:
                    self._j(send_image(to,path,cid))
            elif u.path=="/send_voice":
                to=(q.get("to") or [""])[0]; path=(q.get("path") or [""])[0]
                cid=(q.get("client_msg_id") or [""])[0]
                self._j(send_voice(to,path,cid))
            else: self._j({"ok":False,"err":"not_found"},404)
        except Exception as e: self._j({"ok":False,"err":f"{type(e).__name__}: {e}"},500)
    def log_message(self,*a): pass

if __name__=="__main__":
    os.makedirs(_SHOTS, exist_ok=True)
    _lock_fh = open(BRIDGE_LOCK_FILE, "a+")
    if fcntl is not None:
        try:
            fcntl.flock(_lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("bridge already running", flush=True)
            raise SystemExit(0)
    if linux_db is not None:
        def _recover():
            try:
                linux_db.recover_keys()
            except Exception:      # noqa: BLE001
                # silent-ok: 启动恢复失败仍让 bridge 起来，健康接口会报 key 状态
                pass
        threading.Thread(target=_recover, name="key-recover", daemon=True).start()
    ThreadingHTTPServer((HOST, 8899), H).serve_forever()
