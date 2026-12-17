# wechat-linux-channel

Linux 微信 4.x 的消息通道：**读只读解密库，发送走微信自己的界面**，支持文本、文件、图片、原生语音发送与入站表情包解析。

运行环境：WSL2 / Ubuntu、Xvfb、AT-SPI2、Linux 微信 4.x。  
实测环境：微信 `4.1.13.29`、Xvfb `:99`、xdotool、PulseAudio。

Python 3.11+：Python 3.14 使用标准库 `compression.zstd`；3.11–3.13 由 `requirements.txt` 安装 `zstandard` 作为兼容解码层。

## 功能

| 能力 | 状态 | 说明 |
|---|---|---|
| 文本收发 | ✅ | 读解密库；AT-SPI 切会话，输入后回车 |
| 文件收发 | ✅ | 入站接收卡片；出站 `text/uri-list` 剪贴板 |
| 图片收发 | ✅ | 入站 V2 `.dat` 解密；出站原生图片气泡 |
| 语音收发 | ✅ | 入站提取 SILK 到 `_shots/inbox`；出站注入 monitor 后 `paplay`。ASR 不在本仓库内 |
| 表情包接收 | ✅ | `local_type=47` 的 `<emoji>` XML；解密 emoticon 缓存并落盘，返回文件、md5、微信标题与静/动标识 |
| 表情包发送 | ❌ | 未实现 |
| 发送回执 | ✅ | 按消息类型查库确认 |
| 发送幂等 | ✅ | 文本/文件/图片/语音按 `chat + client_msg_id` 幂等；bridge 落盘，10 分钟内同键返回上次结果 |
| 自检 | ✅ | `/selftest`，含音频试播和可选深度录音 |
| 异步发送 | ✅ | 文件/图片可选 `async=1` + `/job` |
| 多会话调度 | ❌ | 当前为单会话通道 |
| 跨平台 | ❌ | 仅 Linux 微信 4.x |

## 架构

```text
调用方
   │ HTTP  127.0.0.1:8899
   ▼
channels/linux_bridge.py
   ├── Xvfb + 微信窗口 + xdotool / AT-SPI
   ├── 只读解密 message_*.db / media_*.db
   ├── 图片 V2 解密
   └── PulseAudio 语音发送
```

本仓库包含 bridge、只读解密库和 Python 客户端三部分，通过本机 HTTP 交互。
发送状态、幂等、重试和读取回退的完整语义见 [docs/delivery-semantics.md](docs/delivery-semantics.md)（English）。

## 目录

```text
channels/
  linux_bridge.py   WSL 侧 HTTP bridge
  linux_side.py     Python 客户端 LinuxChannel
  linux_db.py       只读解密库、图片、语音、表情媒体
  contract.py       Part / SendRequest / SendResult / Event

tools/
  selftest.py  通道自检
  recover_keys.py   请求 bridge 恢复 DB/媒体/图片 key

examples/client.py  最小客户端
tests/              客户端、幂等与 HTTP 边界回归
docs/配置说明.md     环境变量说明
docs/delivery-semantics.md  发送/幂等/读回退语义（English）
wechat_up_atspi.sh  启动带 AT-SPI 的微信
```

## 依赖

```bash
sudo apt install xvfb openbox at-spi2-core xdotool xclip scrot \
  imagemagick tesseract-ocr tesseract-ocr-chi-sim pulseaudio-utils \
  python3-gi gir1.2-atspi-2.0
```

还需要：

- Linux 微信 4.x；
- `wcdb-key-tool`：提取数据库 key；
- 本仓库只提取 SILK，不包含语音转文字（ASR）；
- `zstandard`（Python 3.11–3.13 的兼容解码层；`requirements.txt` 会自动安装）。

Python：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
```

## 配置

必填：

```bash
export WLC_WECHAT_DB=/root/Documents/xwechat_files/<account>/db_storage
export WLC_WCDB_KEYS=/root/wcdb-key-tool/all_keys.json
export WLC_DEFAULT_CHAT=<默认会话名>
```

常用：

```bash
export WLC_DISPLAY=:99        # 兼容旧名 WECHAT_DISPLAY
export WLC_BRIDGE_HOST=127.0.0.1
export WLC_VOICE_SINK=RDPSink
export WLC_WCDB_TOOL=/root/wcdb-key-tool/wcdb_key_tool.py
export WLC_IMAGE_KEY_CACHE=/tmp/wechat_image_key.json
export WLC_DB_PLAIN=/tmp/wxdb_plain
export WLC_KVCOMM_DIR=/root/.xwechat/net/kvcomm

```

`bridge` 默认只监听 `127.0.0.1:8899`。所有接口（包括 `GET /health`、读取消息、发送、任务、自检、`/open`、`/recover_keys`）都需要 token；设置 `WLC_BRIDGE_TOKEN` 可显式指定，不设置时 bridge 会在 `_shots/bridge_token` 生成一个，客户端从同一文件读取。

完整说明见 [docs/配置说明.md](docs/配置说明.md)。

## 启动

### 1. 启动显示和微信

```bash
Xvfb :99 -screen 0 1280x800x24 -nolisten tcp &
DISPLAY=:99 openbox &

WLC_WECHAT_BIN=/opt/wechat/wechat \
WLC_WX_RUNTIME=/tmp/wechat-linux-channel-runtime \
  ./wechat_up_atspi.sh
```

脚本会启动私有 D-Bus / AT-SPI 总线，并把地址写入：

```text
/tmp/wx_dbus_addr
/tmp/wx_atspi_addr
```

### 2. 启动 bridge

```bash
DISPLAY=:99 \
AT_SPI_BUS_ADDRESS="$(cat /tmp/wx_atspi_addr)" \
python3 channels/linux_bridge.py
```

### 3. 自检

```bash
python -X utf8 tools/selftest.py
python -X utf8 tools/selftest.py --deep  # 点一次录音并取消
```

返回：

```json
{
  "ok": true,
  "checks": {
    "window_geometry": true,
    "atspi": true,
    "pulse": true,
    "voice_source": true,
    "audio_probe": true,
    "media_keys": true
  }
}
```

## 回归检查

```bash
python -m compileall -q channels examples tools tests
python -m unittest discover -s tests -v
bash -n wechat_up_atspi.sh
```

## Python 客户端

```python
from channels.contract import SendRequest
from channels.linux_side import LinuxChannel

ch = LinuxChannel()                       # 默认 http://127.0.0.1:8899
print(ch.health())          # 本对象最近一次发送状态，不是 bridge 健康
print(ch.bridge_health())   # 带 token 请求 bridge /health；失败返回 {ok:false, kind, err}

# 建议显式传 client_msg_id；重试同一条时继续复用同一个 id。
req = SendRequest.text("文件传输助手", "hello", client_msg_id="demo-text-1")
print(ch.send(req))
print(ch.send_file("文件传输助手", "/path/to/file.txt", client_msg_id="demo-file-1"))
print(ch.send_image("文件传输助手", "/path/to/image.png", client_msg_id="demo-image-1"))
print(ch.send_voice("文件传输助手", "/path/to/voice.wav", client_msg_id="demo-voice-1"))
```

直接调用 `send_file/send_image/send_voice` 且不传 `client_msg_id` 时会自动生成；返回值
`SendResult.client_msg_id` 带回本次使用的 id（重试时请显式复用原 id，不要换新 id）。
幂等键由会话的规范账号标识 + `client_msg_id` 组成，同一会话的别名（如显示名与账号名）会归并。
`send()` 返回 `SendResult`，不是 `bool`；状态与错误码见下面「返回状态」。
`LinuxChannel.health()` 只反映本对象最近一次发送状态；查询 bridge 存活用 `bridge_health()`。

完整示例见 [examples/client.py](examples/client.py)。

## HTTP API

默认地址：

```text
http://127.0.0.1:8899
```

所有接口都需要 token（包括 `GET /health`、读消息、任务、自检、`/open`、`/recover_keys`）：

```http
X-Bridge-Token: <token>
```

或：

```text
?token=<token>
```

| 接口 | 说明 |
|---|---|
| `GET /health` | bridge / 窗口 / DB / key 轻量健康（需要 token） |
| `GET /selftest?deep=0\|1` | 只读自检；`deep=1` 验证录音入口 |
| `GET /messages?chat=<name>&limit=30&since_id=0` | 读消息 |
| `GET /send?to=<chat>&text=<text>&client_msg_id=<id>` | 发文本；`client_msg_id` 用于发送幂等 |
| `GET /send_file?to=<chat>&path=<path>&client_msg_id=<id>` | 发文件 |
| `GET /send_image?to=<chat>&path=<path>&client_msg_id=<id>` | 发图片 |
| `GET /send_voice?to=<chat>&path=<path>&client_msg_id=<id>` | 发语音 |
| `GET /job?id=<job_id>` | 查异步任务 |
| `GET /recover_keys` | 尝试恢复 DB/媒体/图片 key |

`/send_file`、`/send_image` 支持 `async=1`，返回：

```json
{"ok": true, "status": "accepted", "job_id": "..."}
```

`/job` 是 bridge 进程内任务表（有数量上限和过期清理），bridge 重启后丢失；调用方应保留
`client_msg_id`，任务丢失后用同一个 id 重放确认，不要生成新 id。

`/messages` 正常从数据库读取；数据库读失败时，只有确认当前打开的会话就是请求的 `chat` 才回退 OCR，响应标 `source: "ocr"`，OCR 行带当前屏幕内的负合成 `id`、抓取时间和 `source`，`limit` 生效；`since_id` 是 DB 游标，OCR 无法应用，响应会标 `since_id_ignored: true`，客户端会保留行并记录提示，不会静默丢光。当前会话不匹配时返回 503，避免串会话。

## 返回状态

```json
{
  "ok": true,
  "status": "sent",
  "may_have_sent": true,
  "why": "db_confirmed",
  "input_clear": true
}
```

| status | 含义 |
|---|---|
| `sent` | 数据库已确认 |
| `unconfirmed` | 已注入回车，但数据库未确认 |
| `maybe_sent` | 可能已发送 |
| `not_sent` | 确定未发送 |

调用方规则：

```text
unconfirmed / maybe_sent 不重投
not_sent 可重试
```

`failed` 是契约保留的显式不可重试状态；当前 Linux 发送路径正常不会返回它。
更完整的边界、幂等窗口、异步核实与 OCR 回退语义见 [docs/delivery-semantics.md](docs/delivery-semantics.md)。

## 媒体处理

### 图片接收

- 从消息 XML 读取 `hdlength` / `md5` / 月份；
- 在 `msg/attach/<chat>/<YYYY-MM>/Img/*.dat` 中匹配；
- V2：`md5(seed + wxid)[:16]` 派生 key，AES + XOR 解密；
- 解密文件写入 `_shots/inbox`，通过 `file_id` 读取。

### 表情包接收

- 消息 `local_type=47`，正文是 zstd 压缩的 `<emoji>` XML（`md5` / `desc` / `attachedtext`）；
- 图片本体在 `business/emoticon/Persist/<md5 前两位>/<md5>` 等缓存位置；
- AES-128-CBC，key = iv = `md5(seed + wxid + "EMOTICON")[:16]`，PKCS7 填充；
- 解出 `.jpg` / `.png` / `.gif` / `.webp` / `.wxgf`，写入 `_shots/inbox`；
- 消息行额外带 `kind=sticker`、`sticker_md5`、`sticker_label`、`sticker_animated`、`file_id` / `file_path`，失败时带 `sticker_error`；
- 本仓库只解析并落文件，不包含动图抽帧与语义描述。

### 图片发送

```text
xclip image/png → 输入框 Ctrl+V → Return
```

### 文件发送

```text
xclip text/uri-list → 附件卡片 → 点击发送
```

### 语音接收

```text
message/media_*.db VoiceInfo.voice_data → SILK 文件（语音转文字不在本仓库内）
```

### 语音发送

```text
点击录音 → 新 source-output 移到 <sink>.monitor → paplay → Return
```

超过 60 秒时按 50 秒分片，单次最多 300 秒。

## 已知限制

- 单会话通道；多会话/群聊调度未接；
- 依赖窗口几何、AT-SPI 和输入焦点；
- 微信升级或重新登录可能导致 DB key、图片 key、语音路径失效；
- 表情包缓存路径和密钥派生依赖微信版本；本仓库不做抽帧与语义描述；
- 剪贴板恢复是 best-effort；
- 当前没有连续 24 小时运行证据；
- 部分异常路径还没有自动化回归测试。

## 安全

- 不要把 bridge 暴露到公网；
- 使用 token 并保持 `127.0.0.1`；
- 不要在主力账号上高频、批量发送；
- 不要提交 `_shots/`、DB key、图片 seed 或聊天记录；
- `WLC_DB_PLAIN` 默认 `/tmp/wxdb_plain` 是解密后的明文 SQLite；本仓库把缓存文件和 inbox 文件权限收紧到 `0600`、目录 `0700`，但旧版本遗留文件会在读取/启动时补 chmod；仍建议指向 tmpfs/受控目录，避免共享路径，并自行清理；
- bridge 的截图/裁剪/试音文件已放进 0700 私有临时目录并在进程退出清理；临时图片/语音/表情文件为唯一临时文件、`0600`，用后删除；
- `/health` 现在也需要 token；没有 token 的外部看门狗/脚本会收到 401；
- 入站 inbox 默认 7 天/200 个自动清理；DB 解密缓存不自动删除；
- 客户端自动化可能违反平台条款，存在封号风险。
