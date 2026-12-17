#!/usr/bin/env python3
"""Linux 微信解密库读取（WSL 侧，4.1.13.29 已验证）。"""
from __future__ import annotations
import base64, glob, hashlib, json, logging, os, re, shutil, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

#: 独立部署时用环境变量指定；默认值只是常见示例。
KEYS = os.environ.get("WLC_WCDB_KEYS", "/root/wcdb-key-tool/all_keys.json")
DBROOT = os.environ.get("WLC_WECHAT_DB",
                        "/root/Documents/xwechat_files/YOUR_ACCOUNT/db_storage")
OUT = os.environ.get("WLC_DB_PLAIN", "/tmp/wxdb_plain")
PAGE, SALT, RES, IV, HDR = 4096, 16, 80, 16, b"SQLite format 3\x00"
#: 收到的文件统一落到共享 _shots/inbox；manifest 只给 file_id/名称/路径。
SHOTS = Path(__file__).resolve().parents[1] / "_shots"
INBOX = SHOTS / "inbox"
INBOX_MANIFEST = SHOTS / "file_inbox.json"
MAX_INBOX = 20 * 1024 * 1024
#: 微信图片 key：seed 在 kvcomm 文件名里；key = md5(seed+wxid)[:16]，xor=seed&0xff。
IMAGE_KEY_CACHE = os.environ.get("WLC_IMAGE_KEY_CACHE", "/tmp/wechat_image_key.json")
KVCOMM_DIR = os.environ.get("WLC_KVCOMM_DIR", "/root/.xwechat/net/kvcomm")


#: Python 3.14 标准库有 compression.zstd；3.11–3.13 退回 zstandard。
_ZSTD = None
_ZSTD_ERROR = ""
_ZSTD_WARNED = False
try:
    from compression import zstd as _zstd_stdlib
    _ZSTD = _zstd_stdlib
except ImportError:
    try:
        import zstandard as _zstandard
        _ZSTD = _zstandard.ZstdDecompressor()
    except ImportError as exc:
        _ZSTD_ERROR = ("zstd support requires Python 3.14+ or the zstandard package "
                       "(pip install zstandard): %s" % exc)


def _zstd_decompress(data: bytes) -> bytes:
    global _ZSTD_WARNED
    if _ZSTD is None:
        if not _ZSTD_WARNED:
            _ZSTD_WARNED = True
            logging.getLogger("wechat-linux-channel").error(_ZSTD_ERROR)
        raise RuntimeError(_ZSTD_ERROR)
    return _ZSTD.decompress(data)
_V2_MAGIC = bytes.fromhex("070856320807")
_JPEG = bytes.fromhex("ffd8ff")
_PNG = bytes.fromhex("89504e47")
_GIF = b"GIF8"
#: 文件只作为“当前/近期对话素材”，不做永久档案：7 天或 200 个后清旧。
INBOX_TTL_DAYS = 7
INBOX_MAX = 200

def _key(rel):
    keys = json.load(open(KEYS, encoding="utf-8"))
    v = keys.get(rel)
    if not v: raise KeyError(rel)
    return bytes.fromhex(v["enc_key"])

def _decrypt(rel):
    src = os.path.join(DBROOT, rel)
    dst = os.path.join(OUT, rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    try:
        os.makedirs(OUT, mode=0o700, exist_ok=True)
        os.chmod(OUT, 0o700)
    except OSError:
        # silent-ok: 缓存目录权限收紧失败不影响读取；见 README 安全说明
        pass
    st = os.stat(src)
    if os.path.exists(dst) and getattr(_decrypt, "_mtime", {}).get(rel) == (st.st_mtime, st.st_size):
        return dst
    key = _key(rel); data = open(src, "rb").read(); n = (len(data) + PAGE - 1) // PAGE
    with open(dst, "wb") as f:
        for i in range(n):
            p = data[i*PAGE:(i+1)*PAGE]
            if len(p) < PAGE: p = p + b"\x00" * (PAGE - len(p))
            iv = p[PAGE-RES:PAGE-RES+IV]
            d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            if i == 0:
                f.write(HDR + d.update(p[SALT:PAGE-RES]) + d.finalize() + b"\x00"*RES)
            else:
                f.write(d.update(p[:PAGE-RES]) + d.finalize() + b"\x00"*RES)
    try:
        os.chmod(dst, 0o600)
    except OSError:
        # silent-ok: 明文缓存权限收紧失败不影响读取；见 README 安全说明
        pass
    _decrypt._mtime = getattr(_decrypt, "_mtime", {}); _decrypt._mtime[rel] = (st.st_mtime, st.st_size)
    return dst



def refresh() -> None:
    """丢掉解密缓存，强制下一次 messages() 重新读源库。

    WAL 或解密缓存的时序可能让刚写入的消息暂时查不到、稍后才能读到；
    调用方可在“发送后确认”前显式刷新。
    """
    try:
        _decrypt._mtime = {}
    except Exception:  # noqa: BLE001
        # silent-ok: 刷新失败仍走原缓存（下一次 mtime 变化会自然重建）
        pass

def _q(rel, sql, args=()):
    db = _decrypt(rel)
    con = sqlite3.connect(db); con.row_factory = sqlite3.Row
    try: return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally: con.close()

def resolve(name: str) -> str | None:
    rows = _q("contact/contact.db", "select username,remark,nick_name from contact where username=? or remark=? or nick_name=? limit 1", (name, name, name))
    if rows: return rows[0]["username"]
    rows = _q("contact/contact.db", "select username,remark,nick_name from contact where remark like ? or nick_name like ? limit 1", (f"%{name}%", f"%{name}%"))
    return rows[0]["username"] if rows else None

def display(username: str) -> str:
    rows = _q("contact/contact.db", "select remark,nick_name from contact where username=?", (username,))
    if rows:
        return rows[0].get("remark") or rows[0].get("nick_name") or username
    return username

def _win_path(path: str) -> str:
    """WSL /mnt/d/... → D:/...；其他原样。插件跑在 Windows，不认 /mnt。"""
    p = str(path or "")
    if p.startswith("/mnt/") and len(p) > 6 and p[5].isalpha():
        return p[5].upper() + ":" + p[6:]
    return p


def _register_file(fid: str, name: str, src: str, size: int,
                   chat: str, at: float) -> dict | None:
    """把附件复制到共享 inbox，写 manifest；路径失败返回 None（不阻断消息）。"""
    try:
        src_p = Path(src)
        if not src_p.is_file() or src_p.stat().st_size > MAX_INBOX:
            return None
        INBOX.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(INBOX, 0o700)
        except OSError:
            pass
        suffix = src_p.suffix[:16]
        dst = INBOX / (re.sub(r"[^0-9A-Za-z_.-]", "_", fid) + suffix)
        if not dst.exists() or dst.stat().st_size != src_p.stat().st_size:
            shutil.copy2(src_p, dst)
        try:
            os.chmod(dst, 0o600)
        except OSError:
            pass
        entry = {"file_id": fid, "name": name, "path": _win_path(str(dst)),
                 "size": int(size or dst.stat().st_size),
                 "chat": chat, "at": float(at or time.time())}
        try:
            data = json.loads(INBOX_MANIFEST.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        files = data.get("files") if isinstance(data.get("files"), dict) else {}
        files[fid] = entry
        # 只留近期：文件不是长期档案；模型靠 file_id 重读，旧条目清掉避免无限长。
        _cut = time.time() - INBOX_TTL_DAYS * 86400
        _dead = [k for k, v in files.items()
                 if float((v or {}).get("at") or 0) < _cut and k != fid]
        for k in sorted(files, key=lambda x: float((files[x] or {}).get("at") or 0),
                        reverse=True)[INBOX_MAX:]:
            if k != fid and k not in _dead:
                _dead.append(k)
        for k in _dead:
            files.pop(k, None)
            try:
                old = Path(str((data.get("files") or {}).get(k, {}).get("path") or ""))
                if old.is_file():
                    old.unlink()
            except OSError:
                # silent-ok: 旧 inbox 文件删不掉只影响磁盘，不影响本轮登记
                pass
        data["files"] = files
        tmp = INBOX_MANIFEST.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, INBOX_MANIFEST)
        try:
            os.chmod(INBOX_MANIFEST, 0o600)
        except OSError:
            pass
        return entry
    except OSError:
        return None


def _wxid() -> str:
    name = Path(DBROOT).parent.name
    return re.sub(r"_[0-9a-f]{4}$", "", name)


def last_image_id(name: str) -> int:
    """该会话最新一条**本端发出的**图片 local_id；没有返回 0。"""
    username = resolve(name) or name
    table = "Msg_" + hashlib.md5(username.encode()).hexdigest()
    try:
        rows = _q("message/message_0.db",
                  "select max(local_id) v from %s where local_type=3 and real_sender_id=4"
                  % table)
        return int((rows[0].get("v") if rows else 0) or 0)
    except (OSError, ValueError, KeyError):
        return 0


def last_file_id(name: str) -> int:
    """该会话最新一条**本端发出的**文件卡片 local_id；没有返回 0。"""
    username = resolve(name) or name
    table = "Msg_" + hashlib.md5(username.encode()).hexdigest()
    try:
        rows = _q("message/message_0.db",
                  "select max(local_id) v from %s where (local_type & 65535)=49 "
                  "and real_sender_id=4" % table)
        return int((rows[0].get("v") if rows else 0) or 0)
    except (OSError, ValueError, KeyError):
        return 0


def last_voice_id(name: str) -> int:
    """该会话最新一条**本端发出的**语音 local_id；没有返回 0。"""
    username = resolve(name) or name
    table = "Msg_" + hashlib.md5(username.encode()).hexdigest()
    try:
        rows = _q("message/message_0.db",
                  "select max(local_id) v from %s where local_type=34 and real_sender_id=4"
                  % table)
        return int((rows[0].get("v") if rows else 0) or 0)
    except (OSError, ValueError, KeyError):
        return 0


def recover_keys() -> dict:
    """显式/启动时尝试恢复 DB/media key 和图片 key；失败只报告，不静默。"""
    before = key_health()
    if before.get("ok"):
        return before
    recover_error = ""
    if not before.get("db") or before.get("media") is False:
        tool = os.environ.get("WLC_WCDB_TOOL",
                              "/root/wcdb-key-tool/wcdb_key_tool.py")
        if os.path.isfile(tool):
            try:
                r = subprocess.run([sys.executable, tool, "extract", "--db-dir", DBROOT],
                                   capture_output=True, timeout=180)
                _decrypt._mtime = {}
                if r.returncode != 0:
                    recover_error = "wcdb-key-tool exit %d" % r.returncode
            except (OSError, subprocess.SubprocessError) as e:
                # silent-ok: 恢复失败就保留 key_health 的失败原因，发送前会报错
                recover_error = "%s: %s" % (type(e).__name__, e)
    if not before.get("image"):
        try:
            os.unlink(IMAGE_KEY_CACHE)
        except OSError:
            # silent-ok: 缓存本来可能不存在；重建失败仍由 key_health 报
            pass
        try:
            _image_key()
        except Exception:  # noqa: BLE001
            # silent-ok: 恢复失败保留原健康状态，不抛到健康接口
            pass
    out = key_health()
    if recover_error:
        out["recover_error"] = recover_error
    return out


def key_health() -> dict:
    """DB/图片/语音媒体 key 的只读健康；给 /health 和自检用。"""
    out = {"db": False, "image": False, "media": None, "why": ""}
    try:
        _q("contact/contact.db", "select count(*) n from contact")
        out["db"] = True
    except Exception as e:  # noqa: BLE001
        out["why"] = "db: %s: %s" % (type(e).__name__, str(e)[:80])
    try:
        out["image"] = _image_key() is not None
        if not out["image"]:
            out["why"] = (out["why"] + "; image_key_missing").strip("; ")
    except Exception as e:  # noqa: BLE001
        out["why"] = (out["why"] + "; image: %s: %s" % (type(e).__name__, str(e)[:60])).strip("; ")
    media = glob.glob(os.path.join(DBROOT, "message", "media_*.db"))
    if media:
        try:
            keys = json.load(open(KEYS, encoding="utf-8"))
            out["media"] = all(("message/" + os.path.basename(m)) in keys for m in media)
            if not out["media"]:
                out["why"] = (out["why"] + "; media_key_missing").strip("; ")
        except Exception as e:  # noqa: BLE001
            out["media"] = False
            out["why"] = (out["why"] + "; media: %s: %s" % (type(e).__name__, str(e)[:60])).strip("; ")
    out["ok"] = bool(out["db"] and out["image"] and out["media"] is not False)
    if not out["ok"]:
        out["hint"] = "重新登录/扫码后重跑 wcdb-key-tool；图片 key 检查 kvcomm"
    return out


def _voice_data(username: str, server_id: int) -> bytes | None:
    """从 media_*.db 的 VoiceInfo 取 SILK 原流；没有落盘返回 None。"""
    if not server_id:
        return None
    for path in glob.glob(os.path.join(DBROOT, "message", "media_*.db")):
        rel = "message/" + os.path.basename(path)
        try:
            rows = _q(rel, "select rowid from Name2Id where user_name=? limit 1", (username,))
            if not rows:
                continue
            cid = rows[0]["rowid"]
            v = _q(rel, "select voice_data from VoiceInfo where chat_name_id=? and svr_id=? "
                        "order by create_time desc limit 1", (cid, int(server_id)))
        except (KeyError, OSError, ValueError):
            # silent-ok: 某个 media 分片没有该会话/没有 VoiceInfo 就试下一个
            continue
        if v and v[0].get("voice_data"):
            return bytes(v[0]["voice_data"])
    return None


def _image_key() -> tuple[bytes, int] | None:
    """从 kvcomm seed 派生图片 key；缓存。"""
    try:
        raw = json.load(open(IMAGE_KEY_CACHE, encoding="utf-8"))
        try:
            os.chmod(IMAGE_KEY_CACHE, 0o600)
        except OSError:
            pass
        key = str(raw["key"])
        # 缓存里是 16 位 ASCII key（md5 前 16 字符），不是 16 进制串
        return key.encode("ascii"), int(raw["xor"])
    except (OSError, ValueError, KeyError):
        # silent-ok: 缓存未生成/损坏就重新扫描 kvcomm，不影响本轮
        pass
    wxid = _wxid()
    if not wxid:
        return None
    sample = ""
    for f in glob.glob(os.path.join(DBROOT, "..", "msg", "attach", "*", "*", "Img", "*.dat")):
        try:
            d = open(f, "rb").read(32)
            if d[:6] == _V2_MAGIC:
                sample = f
                break
        except OSError:
            # silent-ok: 单个 .dat 读不了就换下一个候选，找不到时按无图处理
            continue
    if not sample:
        return None
    for kv in glob.glob(os.path.join(KVCOMM_DIR, "key_*")):
        m = re.search(r"key_(\d+)_", os.path.basename(kv))
        if not m:
            continue
        seed = int(m.group(1))
        aes = hashlib.md5((str(seed) + wxid).encode("utf-8")).hexdigest()[:16].encode()
        if not _verify_image_key(aes, sample):
            continue
        try:
            with open(IMAGE_KEY_CACHE, "w", encoding="utf-8") as _f:
                json.dump({"key": aes.decode(), "xor": seed & 0xFF, "seed": seed}, _f)
            try:
                os.chmod(IMAGE_KEY_CACHE, 0o600)
            except OSError:
                pass
        except OSError:
            # silent-ok: 缓存写不了只影响下次重算，不影响本轮解密
            pass
        return aes, seed & 0xFF
    return None


def _verify_image_key(aes: bytes, dat_path: str) -> bool:
    try:
        d = open(dat_path, "rb").read(31)
        if d[:6] != _V2_MAGIC:
            return False
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        pt = Cipher(algorithms.AES(aes), modes.ECB()).decryptor().update(d[15:31])
        return pt[:3] == _JPEG or pt[:4] in (_PNG, b"RIFF", _GIF)
    except (OSError, ValueError):
        return False


def _image_xml_info(content) -> dict | None:
    raw = content
    if isinstance(raw, (bytes, bytearray)):
        b = bytes(raw)
        if b[:4] == bytes.fromhex("28b52ffd"):
            try:
                b = _zstd_decompress(b)
            except Exception:               # noqa: BLE001
                # silent-ok: 解不开就按无图片元数据处理
                return None
        raw = b.decode("utf-8", errors="replace")
    if not isinstance(raw, str) or "<img" not in raw:
        return None
    import html
    def attr(name):
        m = re.search(r"(?:^|[ 	])" + name + r"=\"([^\"]+)\"" , raw)
        return html.unescape(m.group(1)).strip() if m else ""
    try:
        length = int(attr("length") or 0)
        hdlength = int(attr("hdlength") or 0)
    except ValueError:
        length = hdlength = 0
    return {"md5": attr("md5"), "length": length, "hdlength": hdlength}


def _image_dat(info: dict, at: float) -> str:
    """按 hdlength/length+31 找图片 .dat（文件名是 md5，不是 local_id）。"""
    month = time.strftime("%Y-%m", time.localtime(float(at or time.time())))
    base = Path(DBROOT).parent / "msg" / "attach"
    want = [n + 31 for n in (info.get("hdlength"), info.get("length")) if n]
    cands = []
    md5 = str(info.get("md5") or "").lower()
    for f in glob.glob(str(base / "*" / month / "Img" / "*.dat")):
        try:
            sz = os.path.getsize(f)
            mt = os.path.getmtime(f)
        except OSError:
            # silent-ok: 单个 .dat stat 失败就跳过，候选按大小/时间继续筛
            continue
        if want and any(abs(sz - w) <= 64 for w in want):
            # 文件名命中 XML md5 最可信；其次大小差/时间差，避免同尺寸图选错。
            name = os.path.basename(f).lower()
            exact = 0 if md5 and name.startswith(md5) else 1
            size_gap = min(abs(sz - w) for w in want) if want else 0
            cands.append(((exact, size_gap, abs(mt - float(at or mt))), f))
    if not cands:
        return ""
    return sorted(cands)[0][1]


def _decrypt_image(dat_path: str, key: bytes, xor: int) -> bytes | None:
    try:
        d = open(dat_path, "rb").read()
        if len(d) < 31 or d[:6] != _V2_MAGIC:
            return None
        import struct
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        aes_size, xor_size = struct.unpack_from("<LL", d, 6)
        aligned = aes_size - (~(~aes_size % 16))
        off = 15
        pt = Cipher(algorithms.AES(key), modes.ECB()).decryptor().update(d[off:off + aligned])
        if pt and 1 <= pt[-1] <= 16:
            pt = pt[:-pt[-1]]
        off += aligned
        raw_end = len(d) - xor_size
        out = pt + d[off:raw_end] + bytes(v ^ xor for v in d[raw_end:])
        if out[:3] == _JPEG:
            return out
        if out[:4] in (_PNG, b"RIFF", _GIF):
            return out
    except (OSError, ValueError, struct.error):
        return None
    return None


def _sticker_seed():
    """图片 key 缓存里的账号 seed；没有就触发一次推导，最后退回 kvcomm 文件名。"""
    try:
        raw = json.load(open(IMAGE_KEY_CACHE, encoding="utf-8"))
        if raw.get("seed"):
            return int(raw["seed"])
    except (OSError, ValueError, KeyError):
        pass
    try:
        _image_key()
        raw = json.load(open(IMAGE_KEY_CACHE, encoding="utf-8"))
        if raw.get("seed"):
            return int(raw["seed"])
    except Exception:  # noqa: BLE001
        pass
    for kv in glob.glob(os.path.join(KVCOMM_DIR, "key_*")):
        m = re.search(r"key_(\d+)_", os.path.basename(kv))
        if m:
            return int(m.group(1))
    return None


def _emoticon_key():
    seed = _sticker_seed()
    if seed is None:
        return None
    wxid = _wxid()
    if not wxid:
        return None
    return hashlib.md5((str(seed) + wxid + "EMOTICON").encode("utf-8")).digest()[:16]


def _sticker_xml(content) -> str:
    raw = content
    if isinstance(raw, (bytes, bytearray)):
        b = bytes(raw)
        if b[:4] == bytes.fromhex("28b52ffd"):
            try:
                b = _zstd_decompress(b)
            except Exception:  # noqa: BLE001
                return ""
        raw = b.decode("utf-8", errors="replace")
    return raw if isinstance(raw, str) and "<emoji" in raw else ""


def _sticker_file(md5: str, at: float = 0.0) -> str:
    md5 = str(md5 or "").lower()
    if not md5:
        return ""
    root = Path(DBROOT).parent
    base = root / "cache"
    biz = root / "business" / "emoticon"
    patterns = [
        str(biz / "Persist" / md5[:2] / md5),
        str(biz / "Persist" / "*" / md5),
        str(biz / "PersistStore" / md5[:2] / md5),
        str(biz / "PersistStore" / "*" / md5),
        str(base / "*" / "Emoticon" / md5[:2] / md5),
        str(base / "*" / "Emoticon" / "*" / md5),
        str(base / "*" / "Emoticon" / md5),
        str(biz / "Thumb" / md5[:2] / (md5 + ".thumb")),
        str(biz / "Thumb" / "*" / (md5 + ".thumb")),
    ]
    found = []
    for pat in patterns:
        found.extend(glob.glob(pat))
    if not found:
        month = time.strftime("%Y-%m", time.localtime(float(at or time.time())))
        for pat in (str(base / month / "Emoticon" / md5[:2] / md5),
                    str(base / month / "Emoticon" / "*" / md5)):
            found.extend(glob.glob(pat))
    return found[0] if found else ""


def _decrypt_sticker(path: str) -> bytes | None:
    key = _emoticon_key()
    if not key:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        raw = open(path, "rb").read()
        out = Cipher(algorithms.AES(key), modes.CBC(key)).decryptor().update(raw)
        if not out:
            return None
        pad = out[-1]
        if 1 <= pad <= 16 and out.endswith(bytes([pad]) * pad):
            out = out[:-pad]
        if out[:4] == b"wxgf" or out[:3] == _JPEG or out[:4] in (_PNG, _GIF, b"RIFF"):
            return out
    except (OSError, ValueError):
        return None
    return None


def sticker_label(desc: str, attached: str = "") -> str:
    """微信表情 XML 的 desc/attachedtext：只取自带标题短语，不调用模型。

    desc 常是 base64 的 protobuf（如 default + 哈喽）；attachedtext 是自带说明。
    取不到就返回空，调用方保留 [表情包]。
    """
    for idx, raw in enumerate((attached, desc)):
        s = str(raw or "").strip()
        if not s:
            continue
        if idx == 1:
            try:
                b = base64.b64decode(s, validate=True)
                txt = b.decode("utf-8", "ignore")
                bits = re.findall(r"[一-鿿A-Za-z0-9][一-鿿A-Za-z0-9 ，。！？、~～_-]{0,30}", txt)
                s = " ".join(x.strip() for x in bits if x.strip().lower() != "default")
            except Exception:  # noqa: BLE001
                pass
        s = " ".join(s.split()).strip()
        if s:
            return s[:60]
    return ""


def _sticker_media(r, name: str) -> dict | None:
    try:
        base = int(r.get("local_type") or 0) & 0xFFFF
    except (TypeError, ValueError):
        return None
    if base != 47:
        return None
    xml = _sticker_xml(r.get("message_content"))
    if not xml:
        return {"kind": "sticker", "text": "[表情包]", "sticker_error": "xml"}
    import html
    def attr(k):
        m = re.search(r"(?:^|[ 	])" + k + r"\s*=\s*\"([^\"]*)\"", xml)
        return html.unescape(m.group(1)).strip() if m else ""
    md5 = attr("md5").lower()
    label = sticker_label(attr("desc"), attr("attachedtext"))
    out = {"kind": "sticker", "text": "[表情包]" + ((" 标题「" + label + "」") if label else ""),
           "sticker_md5": md5, "sticker_label": label,
           "sticker_width": attr("width"), "sticker_height": attr("height")}
    if r.get("real_sender_id") == 4:
        return out
    src = _sticker_file(md5, r.get("create_time") or 0)
    if not src:
        out["sticker_error"] = "cache_missing"
        return out
    data = _decrypt_sticker(src)
    if not data:
        out["sticker_error"] = "decrypt_failed"
        return out
    if data[:4] == b"wxgf":
        ext = ".wxgf"
    elif data[:3] == _JPEG:
        ext = ".jpg"
    elif data[:4] == _PNG:
        ext = ".png"
    elif data[:4] == _GIF:
        ext = ".gif"
    elif data[:4] == b"RIFF":
        ext = ".webp"
    else:
        ext = ".bin"
    fid = "%s:%s" % (_wxid(), r.get("local_id"))
    fname = "表情_%s%s" % (r.get("local_id"), ext)
    tmp = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix="wx_sticker_", suffix=ext)
        os.close(fd)
        tmp = Path(tmp_name)
        os.chmod(tmp, 0o600)
        tmp.write_bytes(data)
        entry = _register_file(fid, fname, str(tmp), len(data), name,
                               r.get("create_time") or 0)
    except OSError:
        entry = None
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
    if entry:
        out.update({"file_id": fid, "file_name": fname, "file_path": entry.get("path") or "",
                    "sticker_animated": ext in (".wxgf", ".gif")})
    else:
        out["sticker_error"] = "inbox_failed"
    return out


def _native_media(local_type, content) -> dict | None:
    """原生图片(type=3)/语音(type=34)的**事件级**解析，不做媒体解密。"""
    try:
        base = int(local_type or 0) & 0xFFFF
    except (TypeError, ValueError):
        return None
    if base not in (3, 34):
        return None
    raw = content
    if isinstance(raw, (bytes, bytearray)):
        b = bytes(raw)
        if b[:4] == bytes.fromhex("28b52ffd"):
            try:
                b = _zstd_decompress(b)
            except Exception:           # noqa: BLE001
                # silent-ok: 解不开就当无媒体元数据，消息仍按空文本处理
                return None
        raw = b.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return None
    import re
    if base == 3:
        md5 = ""
        m = re.search(r'<img[^>]*md5="([^"]+)"', raw)
        if m:
            md5 = m.group(1)
        return {"kind": "image", "text": "[图片]", "md5": md5}
    # 34：voice 消息长度单位通常是毫秒；只给“有语音”与大致秒数，不假装听过。
    m = re.search(r'<voicemsg[^>]*(?:voicelength|length)="(\d+)"', raw)
    try:
        ms = int(m.group(1)) if m else 0
    except ValueError:
        ms = 0
    return {"kind": "voice", "text": "[语音]%s" % ((" %.0f 秒" % (ms / 1000.0)) if ms else ""),
            "duration_ms": ms}


def _appmsg_file(content) -> dict | None:
    """解析 type=6 文件卡片：title/totallen/fileext；返回元数据。"""
    raw = content
    if isinstance(raw, (bytes, bytearray)):
        b = bytes(raw)
        if b[:4] == bytes.fromhex("28b52ffd"):
            try:
                b = _zstd_decompress(b)
            except Exception:           # noqa: BLE001
                # silent-ok: 解不开就当非文件，下一行文本逻辑会丢掉
                return None
        raw = b.decode("utf-8", errors="replace")
    if not isinstance(raw, str) or "<appmsg" not in raw:
        return None
    import html
    import re
    def _tag(name):
        m = re.search(r"<%s>(.*?)</%s>" % (name, name), raw, re.S)
        return html.unescape(m.group(1)).strip() if m else ""
    if _tag("type") != "6":
        return None
    name = _tag("title")
    if not name:
        return None
    try:
        size = int(_tag("totallen") or 0)
    except ValueError:
        size = 0
    return {"name": name, "size": size, "ext": _tag("fileext")}


def _find_file_on_disk(name: str, at: float, size: int) -> str:
    """按 文件名 + 月份 + 大小 找微信 msg/file 下的附件。"""
    month = time.strftime("%Y-%m", time.localtime(float(at or time.time())))
    base = Path(DBROOT).parent / "msg" / "file" / month
    stem, suffix = Path(name).stem, Path(name).suffix
    # 同名文件重复发送会变成 name(1).md / name(2).md；按大小选，避免拿错。
    pattern = stem + "*" + suffix
    try:
        cands = sorted(base.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        cands = []
    for cand in cands:
        try:
            if cand.is_file() and (not size or cand.stat().st_size == size):
                return str(cand)
        except OSError:
            # silent-ok: 单个候选文件被删/不可读就试下一个，找不到由调用方降级为“无路径”
            continue
    return ""


DEFAULT_CHAT = os.environ.get("WLC_DEFAULT_CHAT", "ChatName")


def messages(name: str = DEFAULT_CHAT, limit: int = 20, since_id: int = 0) -> list[dict]:
    username = resolve(name) or name
    table = "Msg_" + hashlib.md5(username.encode()).hexdigest()
    if since_id:
        # 只返回 since_id 之后的消息，按 local_id 升序；可用于一次拉取离线 backlog。
        rows = _q("message/message_0.db",
                  f"select local_id,server_id,local_type,create_time,real_sender_id,message_content from {table} where local_id > ? order by local_id asc limit ?",
                  (int(since_id), limit))
    else:
        rows = _q("message/message_0.db",
                  f"select local_id,server_id,local_type,create_time,real_sender_id,message_content from {table} order by local_id desc limit ?",
                  (limit,))
        rows.reverse()
    out = []
    for r in rows:
        # 文件卡片必须先判：type=6 的 appmsg 也能被 _message_text 当“链接”读出来，
        # 但那是文件名，不是链接；漏判会让调用方只看到「【链接】TODO.md」且没有 file_id。
        _sticker = _sticker_media(r, name)
        if _sticker:
            row = {"id": r["local_id"], "time": r["create_time"],
                   "sender_id": r["real_sender_id"],
                   "side": "me" if r["real_sender_id"] == 4 else "them",
                   "text": _sticker.get("text") or "[表情包]",
                   "kind": "sticker"}
            for k in ("file_id", "file_name", "file_path", "sticker_md5",
                      "sticker_label", "sticker_animated", "sticker_error"):
                if _sticker.get(k):
                    row[k] = _sticker[k]
            out.append(row)
            continue
        _native = _native_media(r.get("local_type"), r.get("message_content"))
        info = _appmsg_file(r.get("message_content"))
        text = ""
        fid = ""
        if _native:
            text = _native["text"]
            if _native["kind"] == "image" and r.get("real_sender_id") != 4:
                _info = _image_xml_info(r.get("message_content"))
                _key = _image_key()
                _dat = _image_dat(_info, r.get("create_time") or 0) if _info and _key else ""
                _img = _decrypt_image(_dat, _key[0], _key[1]) if _dat and _key else None
                if _img:
                    _ext = ".jpg" if _img[:3] == _JPEG else ".png"
                    _name = "图片_%s%s" % (r["local_id"], _ext)
                    _fid = "%s:%s" % (username, r["local_id"])
                    _tmp = None
                    try:
                        fd, _tmp_name = tempfile.mkstemp(prefix="wx_img_", suffix=_ext)
                        os.close(fd)
                        _tmp = Path(_tmp_name)
                        os.chmod(_tmp, 0o600)
                        _tmp.write_bytes(_img)
                        if _register_file(_fid, _name, str(_tmp), len(_img), name,
                                          r.get("create_time") or 0):
                            _native["text"] = "[图片]（id=%s）" % _fid
                            _native["file_id"] = _fid
                            _native["file_name"] = _name
                    finally:
                        if _tmp is not None:
                            try:
                                _tmp.unlink()
                            except OSError:
                                pass
            elif _native["kind"] == "voice" and r.get("real_sender_id") != 4:
                _raw = _voice_data(username, r.get("server_id") or 0)
                if _raw:
                    _fid = "%s:%s" % (username, r["local_id"])
                    _name = "语音_%s.silk" % r["local_id"]
                    _tmp = None
                    try:
                        fd, _tmp_name = tempfile.mkstemp(prefix="wx_voice_", suffix=".silk")
                        os.close(fd)
                        _tmp = Path(_tmp_name)
                        os.chmod(_tmp, 0o600)
                        _tmp.write_bytes(_raw)
                        if _register_file(_fid, _name, str(_tmp), len(_raw), name,
                                          r.get("create_time") or 0):
                            _native["text"] = "[语音]（id=%s）" % _fid
                            _native["file_id"] = _fid
                            _native["file_name"] = _name
                    finally:
                        if _tmp is not None:
                            try:
                                _tmp.unlink()
                            except OSError:
                                pass
        elif info:
            fid = "%s:%s" % (username, r["local_id"])
            if r.get("real_sender_id") != 4:
                src = _find_file_on_disk(info["name"], r.get("create_time") or 0,
                                         info.get("size") or 0)
                if src:
                    _register_file(fid, info["name"], src, info.get("size") or 0,
                                   name, r.get("create_time") or 0)
            text = "[文件] %s（id=%s）" % (info["name"], fid)
        else:
            text = _message_text(r.get("local_type"), r.get("message_content"))
        if _native and _native.get("text"):
            text = _native["text"]
        if not text:
            continue
        row = {"id": r["local_id"], "time": r["create_time"],
               "sender_id": r["real_sender_id"],
               "side": "me" if r["real_sender_id"] == 4 else "them",
               "text": text}
        if _native:
            row["kind"] = _native["kind"]
            if _native.get("file_id"):
                row["file_id"] = _native["file_id"]
                row["file_name"] = _native["file_name"]
            if _native.get("md5"):
                row["image_md5"] = _native["md5"]
            if _native.get("duration_ms"):
                row["voice_duration_ms"] = _native["duration_ms"]
        elif info:
            row.update({"kind": "file", "file_id": fid or ("%s:%s" % (username, r["local_id"])),
                        "file_name": info["name"], "file_size": info.get("size") or 0})
        out.append(row)
    return out


def _message_text(local_type, content) -> str:
    """文本直接给；微信 4.x 的链接/卡片是 zstd 压缩的 appmsg XML，解成可读文本。

    链接/卡片消息的 `local_type != 1`；不解压会丢掉整条消息，只留下后续文本。
    """
    raw = content
    if isinstance(raw, (bytes, bytearray)):
        b = bytes(raw)
        if b[:4] == b"\x28\xb5\x2f\xfd":
            try:
                b = _zstd_decompress(b)
            except Exception:           # noqa: BLE001
                # silent-ok: 解不开就按原字节尝试；解码失败下面会返回空，不拖读路径
                pass
        try:
            raw = b.decode("utf-8", errors="replace")
        except Exception:               # noqa: BLE001
            return ""
    if not isinstance(raw, str):
        return ""
    raw = raw.strip()
    if not raw:
        return ""
    if local_type == 1:
        return raw
    if "<appmsg" not in raw:
        return ""
    import html
    import re
    def _tag(name):
        m = re.search(r"<%s>(.*?)</%s>" % (name, name), raw, re.S)
        return html.unescape(m.group(1)).strip() if m else ""
    title, des, url = _tag("title"), _tag("des"), _tag("url")
    if not (title or des or url):
        return ""
    bits = ["【链接】" + (title or "（无标题）")]
    if des and des != title:
        bits.append(des)
    if url:
        bits.append(url)
    return chr(10).join(bits)

if __name__ == "__main__":
    import sys
    print(json.dumps(messages(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_CHAT), ensure_ascii=False, indent=1))
