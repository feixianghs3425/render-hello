import hmac
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FISH_API_BASE = os.environ.get("FISH_API_BASE", "https://api.fish.audio").rstrip("/")
AUDIO_CONTENT_TYPES = {
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "opus": "audio/ogg",
    "pcm": "audio/L16",
}


def turso_execute(statements):
    """Run SQL statements against Turso over HTTP (libSQL pipeline API)."""
    url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    token = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
    if not url or not token:
        return None
    if url.startswith("libsql://"):
        url = "https://" + url[len("libsql://"):]
    url = url.rstrip("/") + "/v2/pipeline"
    payload = {
        "requests": [
            {"type": "execute", "stmt": {"sql": sql}} for sql in statements
        ]
        + [{"type": "close"}]
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        data = json.loads(response.read().decode("utf-8"))
    results = []
    for item in data.get("results", []):
        if item.get("type") == "error":
            raise RuntimeError(item.get("error", {}).get("message", "Turso error"))
        resp = item.get("response") or {}
        if resp.get("type") == "execute":
            results.append(resp.get("result") or {})
    return results


def visits():
    results = turso_execute(
        [
            "CREATE TABLE IF NOT EXISTS visits ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), count INTEGER NOT NULL DEFAULT 0)",
            "INSERT INTO visits (id, count) VALUES (1, 1) "
            "ON CONFLICT(id) DO UPDATE SET count = count + 1",
            "SELECT count FROM visits WHERE id = 1",
        ]
    )
    if results is None:
        return None
    rows = results[-1].get("rows") or []
    if not rows:
        raise RuntimeError("no visits row returned")
    cell = rows[0][0]
    return int(cell.get("value"))


def fish_config_error():
    """Return a config error message, or None when Fish forwarding is ready."""
    missing = [
        name
        for name in ("FISH_AUDIO_API_KEY", "PROXY_API_KEY")
        if not os.environ.get(name, "").strip()
    ]
    if missing:
        return "Fish Audio proxy not configured: set " + " and ".join(missing)
    return None


def voice_presets():
    """Named voice types from FISH_VOICES env, e.g. {"female": "<reference_id>"}."""
    raw = os.environ.get("FISH_VOICES", "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if v}


def resolve_reference_id(params):
    """Resolve voice selection. Returns (reference_id, error_message)."""
    if params.get("reference_id"):
        return str(params["reference_id"]), None
    voice = params.get("voice") or params.get("voice_type")
    if voice:
        voice = str(voice).strip()
        presets = voice_presets()
        if voice in presets:
            return presets[voice], None
        # A raw Fish Audio voice model id is a 32-char hex string.
        if len(voice) == 32 and all(c in "0123456789abcdefABCDEF" for c in voice):
            return voice, None
        if presets:
            names = ", ".join(sorted(presets))
            return None, f"unknown voice type '{voice}'; available: {names}, or pass reference_id"
        return voice, None
    default = os.environ.get("FISH_REFERENCE_ID", "").strip()
    return (default or None), None


def fish_client():
    """Official Fish Audio Python SDK client (fish-audio-sdk)."""
    from fishaudio import FishAudio

    return FishAudio(
        api_key=os.environ["FISH_AUDIO_API_KEY"].strip(),
        base_url=FISH_API_BASE,
        timeout=120.0,
    )


def fish_error(exc):
    status = getattr(exc, "status_code", None) or 502
    body = json.dumps(
        {"error": f"fish audio error: {exc}"}, ensure_ascii=False
    ).encode("utf-8")
    return int(status), "application/json", body


def fish_tts(params):
    """Synthesize speech via the official SDK. Returns (status, content_type, data)."""
    text = str(params.get("text") or "").strip()
    if not text:
        return 400, "application/json", b'{"error": "text is required"}'
    if len(text) > 5000:
        return 400, "application/json", b'{"error": "text too long (max 5000 chars)"}'

    fmt = str(params.get("format") or "mp3").lower()
    if fmt not in AUDIO_CONTENT_TYPES:
        return 400, "application/json", b'{"error": "format must be mp3, wav, opus or pcm"}'

    reference_id, voice_error = resolve_reference_id(params)
    if voice_error:
        body = json.dumps({"error": voice_error}, ensure_ascii=False).encode("utf-8")
        return 400, "application/json", body

    try:
        speed = float(params["speed"]) if params.get("speed") is not None else None
        volume = float(params["volume"]) if params.get("volume") is not None else None
        mp3_bitrate = int(params.get("mp3_bitrate") or 128)
    except (TypeError, ValueError):
        return 400, "application/json", b'{"error": "speed/volume/mp3_bitrate must be numbers"}'

    model = str(params.get("model") or os.environ.get("FISH_MODEL", "").strip() or "s3-pro")
    try:
        from fishaudio.types import Prosody, TTSConfig

        config = TTSConfig(
            format=fmt,
            mp3_bitrate=mp3_bitrate,
            normalize=True,
            prosody=Prosody(speed=speed or 1.0, volume=volume or 0.0)
            if (speed is not None or volume is not None)
            else None,
        )
        audio = fish_client().tts.convert(
            text=text,
            reference_id=reference_id,
            format=fmt,
            latency=params.get("latency") or None,
            speed=speed,
            language=params.get("language") or None,
            config=config,
            model=model,
        )
    except ImportError:
        return 503, "application/json", b'{"error": "fish-audio-sdk not installed on server"}'
    except Exception as exc:
        return fish_error(exc)
    return 200, AUDIO_CONTENT_TYPES[fmt], audio


def trim_voice(voice):
    """Keep only the fields callers need from a Fish Audio voice model."""
    samples = getattr(voice, "samples", None) or []
    return {
        "id": voice.id,
        "title": voice.title,
        "description": (voice.description or "")[:200],
        "languages": voice.languages,
        "tags": voice.tags,
        "visibility": voice.visibility,
        "state": voice.state,
        "author": voice.author.nickname if voice.author else None,
        "sample_audio": samples[0].audio if samples else None,
        "task_count": voice.task_count,
    }


def fish_voices(params):
    """List voices, or fetch one voice by model_id, via the official SDK.

    List params follow the official voices.list(): title, language, tags,
    self_only, author_id, title_language, sort_by, page_size, page_number.
    Passing model_id (or id / reference_id) returns that single voice.
    """
    try:
        client = fish_client()
        model_id = params.get("model_id") or params.get("id") or params.get("reference_id")
        if model_id:
            voice = client.voices.get(str(model_id))
            return 200, "application/json", json.dumps(
                trim_voice(voice), ensure_ascii=False
            ).encode("utf-8")

        def as_list(value):
            if value is None:
                return None
            return value if isinstance(value, list) else [value]

        kwargs = {
            "page_size": max(1, min(int(params.get("page_size") or 10), 100)),
            "page_number": max(1, int(params.get("page_number") or 1)),
            "self_only": bool(params.get("self_only", params.get("self", False))),
        }
        for key in ("title", "author_id", "sort_by"):
            if params.get(key):
                kwargs[key] = str(params[key])
        for key in ("tags", "language", "title_language"):
            value = as_list(params.get(key) or params.get("tag" if key == "tags" else key))
            if value:
                kwargs[key] = value
        page = client.voices.list(**kwargs)
    except ImportError:
        return 503, "application/json", b'{"error": "fish-audio-sdk not installed on server"}'
    except (TypeError, ValueError):
        return 400, "application/json", b'{"error": "page_size/page_number must be numbers"}'
    except Exception as exc:
        return fish_error(exc)

    body = {
        "total": page.total,
        "total_is_exact": page.total_is_exact,
        "has_more": page.has_more,
        "page_size": kwargs["page_size"],
        "page_number": kwargs["page_number"],
        "items": [trim_voice(v) for v in page.items],
    }
    presets = voice_presets()
    if presets:
        body["presets"] = sorted(presets)
    return 200, "application/json", json.dumps(body, ensure_ascii=False).encode("utf-8")


FISH_DOCS_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fish Audio 转发接口使用说明</title>
<style>
body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:820px;margin:40px auto;padding:0 20px;line-height:1.7;color:#222}
code{background:#f2f2f2;padding:2px 6px;border-radius:4px}
pre{background:#1e1e1e;color:#e8e8e8;padding:16px;border-radius:8px;overflow-x:auto}
pre code{background:none;color:inherit;padding:0}
table{border-collapse:collapse;width:100%}
th,td{border:1px solid #ddd;padding:8px 10px;text-align:left;vertical-align:top}
th{background:#f7f7f7}
h2{margin-top:36px}
</style>
</head>
<body>
<h1>Fish Audio 转发接口使用说明</h1>
<p>本服务用官方 Python SDK（fish-audio-sdk）转发 Fish Audio 做语音合成。所有接口都是 <strong>POST</strong>，
请求头带 <code>X-API-Key: 你的PROXY_API_KEY</code>（或 <code>Authorization: Bearer 你的PROXY_API_KEY</code>）。</p>

<h2>1. 语音合成 POST /fish/tts</h2>
<p>请求体 JSON，成功时直接返回音频文件（默认 mp3）。</p>
<table>
<tr><th>参数</th><th>必填</th><th>说明</th></tr>
<tr><td><code>text</code></td><td>是</td><td>要合成的文本，最长 5000 字</td></tr>
<tr><td><code>voice</code> / <code>voice_type</code></td><td>否</td><td>音色类型：填预置音色名（见 /fish/voices），或直接填 Fish Audio 音色模型 ID</td></tr>
<tr><td><code>reference_id</code></td><td>否</td><td>Fish Audio 音色模型 ID，优先级高于 voice</td></tr>
<tr><td><code>model</code></td><td>否</td><td>合成模型，默认 s3-pro</td></tr>
<tr><td><code>format</code></td><td>否</td><td>mp3（默认）/ wav / opus / pcm</td></tr>
<tr><td><code>mp3_bitrate</code></td><td>否</td><td>64 / 128（默认）/ 192</td></tr>
<tr><td><code>speed</code></td><td>否</td><td>语速，如 1.2</td></tr>
<tr><td><code>volume</code></td><td>否</td><td>音量增益，如 0 / -5 / 5</td></tr>
<tr><td><code>latency</code></td><td>否</td><td>normal / balanced / low</td></tr>
</table>

<h3>curl 示例</h3>
<pre><code>curl -X POST https://feixianghs.new.cd/fish/tts \\
  -H "Content-Type: application/json" \\
  -H "X-API-Key: 你的PROXY_API_KEY" \\
  -d '{"text": "你好，世界", "voice": "音色名或音色ID", "format": "mp3"}' \\
  --output out.mp3</code></pre>

<h3>JavaScript 示例</h3>
<pre><code>const res = await fetch("https://feixianghs.new.cd/fish/tts", {
  method: "POST",
  headers: { "Content-Type": "application/json", "X-API-Key": "你的PROXY_API_KEY" },
  body: JSON.stringify({ text: "你好，世界", voice: "音色名或音色ID" }),
});
const blob = await res.blob();
new Audio(URL.createObjectURL(blob)).play();</code></pre>

<h3>Python 示例</h3>
<pre><code>import requests

resp = requests.post(
    "https://feixianghs.new.cd/fish/tts",
    headers={"X-API-Key": "你的PROXY_API_KEY"},
    json={"text": "你好，世界", "voice": "音色名或音色ID"},
    timeout=120,
)
resp.raise_for_status()
open("out.mp3", "wb").write(resp.content)</code></pre>

<h2>2. 音色列表 / 单个音色 POST /fish/voices</h2>
<p>对应官方 SDK 的 <code>client.voices.list()</code> / <code>client.voices.get()</code>，
返回字段已精简（id、title、description、languages、tags、visibility、state、author、sample_audio、task_count）。</p>
<table>
<tr><th>参数</th><th>说明</th></tr>
<tr><td><code>model_id</code></td><td>传音色模型 ID 时只返回这一个音色（也可用 id / reference_id）</td></tr>
<tr><td><code>title</code></td><td>按名称/描述/标签搜索</td></tr>
<tr><td><code>language</code></td><td>语言过滤，如 "zh" 或 ["zh","en"]</td></tr>
<tr><td><code>tags</code></td><td>标签过滤，如 ["female","narration"]</td></tr>
<tr><td><code>self_only</code></td><td>true 时只查自己账号的音色，默认查公开音色库</td></tr>
<tr><td><code>author_id</code> / <code>title_language</code></td><td>作者 / 标题语言过滤</td></tr>
<tr><td><code>sort_by</code></td><td>score（默认搜索排序）/ task_count / created_at</td></tr>
<tr><td><code>page_size</code> / <code>page_number</code></td><td>分页，默认 10 / 1，page_size 最大 100</td></tr>
</table>
<pre><code># 搜中文女声音色
curl -X POST https://feixianghs.new.cd/fish/voices \
  -H "Content-Type: application/json" \
  -H "X-API-Key: 你的PROXY_API_KEY" \
  -d '{"language": "zh", "tags": ["female"], "page_size": 10}'

# 查单个音色模型
curl -X POST https://feixianghs.new.cd/fish/voices \
  -H "Content-Type: application/json" \
  -H "X-API-Key: 你的PROXY_API_KEY" \
  -d '{"model_id": "音色模型ID"}'</code></pre>
<p>服务器预置音色名在环境变量 <code>FISH_VOICES</code> 里配置，格式
<code>{"女声": "音色ID", "男声": "音色ID"}</code>，合成时写 <code>"voice": "女声"</code> 即可；
列表响应里会带 <code>presets</code> 显示已配置的名字。</p>

<h2>3. 音色模型列表 POST /fish/models</h2>
<p>与 /fish/voices 相同（官方 API 里音色本身就是 model），参数和精简返回一致。</p>

<h2>错误返回</h2>
<table>
<tr><th>状态码</th><th>含义</th></tr>
<tr><td>400</td><td>参数错误，如 text 为空、voice 音色名不存在</td></tr>
<tr><td>401</td><td>X-API-Key 不对或没带</td></tr>
<tr><td>405</td><td>用了 GET，请改 POST</td></tr>
<tr><td>503</td><td>服务器还没配置 Fish Audio 密钥</td></tr>
<tr><td>其他</td><td>Fish Audio 上游返回的错误，原样透传</td></tr>
</table>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        if path == "/healthz":
            self.send_json(200, {"status": "ok"})
        elif path == "/":
            self.send_json(200, {
                "message": "Hello from Render!",
                "service": "render-hello",
                "time_utc": datetime.now(timezone.utc).isoformat(),
                "endpoints": ["/healthz", "/visits", "/fish/docs", "POST /fish/tts", "POST /fish/voices", "POST /fish/models"],
            })
        elif path == "/visits":
            try:
                count = visits()
            except Exception as exc:
                self.send_json(502, {"error": f"database error: {exc}"})
                return
            if count is None:
                self.send_json(
                    503,
                    {"error": "Turso not configured: set TURSO_DATABASE_URL and TURSO_AUTH_TOKEN"},
                )
                return
            self.send_json(200, {"visits": count, "database": "turso"})
        elif path in ("/fish", "/fish/docs"):
            self.send_bytes(200, "text/html; charset=utf-8", FISH_DOCS_HTML.encode("utf-8"))
        elif path in ("/fish/tts", "/fish/voices", "/fish/models"):
            self.send_json(405, {"error": "use POST, see /fish/docs"})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/fish/tts", "/fish/voices", "/fish/models"):
            self.send_json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length < 0 or length > 1024 * 1024:
            self.send_json(400, {"error": "JSON body too large (max 1 MB)"})
            return
        raw = self.rfile.read(length) if length else b"{}"
        try:
            params = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            self.send_json(400, {"error": "invalid JSON body"})
            return
        if not isinstance(params, dict):
            self.send_json(400, {"error": "JSON object body required"})
            return
        if not self.check_fish_auth():
            return
        if parsed.path == "/fish/tts":
            status, content_type, data = fish_tts(params)
            self.send_bytes(status, content_type, data)
        else:
            # /fish/voices and /fish/models: official voice-model list/detail,
            # trimmed to the fields callers need.
            status, content_type, data = fish_voices(params)
            self.send_bytes(status, content_type, data)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def check_fish_auth(self):
        error = fish_config_error()
        if error:
            self.send_json(503, {"error": error})
            return False
        expected = os.environ["PROXY_API_KEY"].strip()
        provided = (
            self.headers.get("X-API-Key", "").strip()
            or self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        )
        if not provided or not hmac.compare_digest(provided, expected):
            self.send_json(401, {"error": "invalid or missing proxy API key"})
            return False
        return True

    def send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key, Authorization")

    def send_bytes(self, status, content_type, data):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_cors_headers()
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, status, body):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_bytes(status, "application/json; charset=utf-8", data)

    def log_message(self, format, *args):
        print(f"{self.address_string()} - {format % args}", flush=True)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Listening on 0.0.0.0:{port}", flush=True)
    server.serve_forever()
