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


def fish_tts(params):
    """Forward a TTS request to Fish Audio. Returns (status, content_type, data)."""
    text = str(params.get("text") or "").strip()
    if not text:
        return 400, "application/json", b'{"error": "text is required"}'
    if len(text) > 5000:
        return 400, "application/json", b'{"error": "text too long (max 5000 chars)"}'

    fmt = str(params.get("format") or "mp3").lower()
    if fmt not in AUDIO_CONTENT_TYPES:
        return 400, "application/json", b'{"error": "format must be mp3, wav, opus or pcm"}'

    payload = {"text": text, "format": fmt, "normalize": True}
    reference_id, voice_error = resolve_reference_id(params)
    if voice_error:
        body = json.dumps({"error": voice_error}, ensure_ascii=False).encode("utf-8")
        return 400, "application/json", body
    if reference_id:
        payload["reference_id"] = reference_id
    if fmt == "mp3":
        try:
            payload["mp3_bitrate"] = int(params.get("mp3_bitrate") or 128)
        except (TypeError, ValueError):
            return 400, "application/json", b'{"error": "mp3_bitrate must be a number"}'
    prosody = {}
    if params.get("speed") is not None:
        try:
            prosody["speed"] = float(params["speed"])
        except (TypeError, ValueError):
            return 400, "application/json", b'{"error": "speed must be a number"}'
    if params.get("volume") is not None:
        try:
            prosody["volume"] = float(params["volume"])
        except (TypeError, ValueError):
            return 400, "application/json", b'{"error": "volume must be a number"}'
    if prosody:
        payload["prosody"] = prosody
    if params.get("latency"):
        payload["latency"] = str(params["latency"])

    model = str(params.get("model") or os.environ.get("FISH_MODEL", "").strip() or "s3-pro")
    request = urllib.request.Request(
        FISH_API_BASE + "/v1/tts",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {os.environ['FISH_AUDIO_API_KEY'].strip()}",
            "Content-Type": "application/json",
            "model": model,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            data = response.read()
            content_type = response.headers.get_content_type() or AUDIO_CONTENT_TYPES[fmt]
            if content_type in ("application/json", "text/html"):
                content_type = AUDIO_CONTENT_TYPES[fmt]
            return response.status, content_type, data
    except urllib.error.HTTPError as exc:
        return exc.code, "application/json", exc.read() or b'{"error": "fish audio error"}'
    except Exception as exc:
        body = json.dumps({"error": f"fish audio request failed: {exc}"}).encode("utf-8")
        return 502, "application/json", body


def fish_models(query):
    """Forward a voice-model list request to Fish Audio."""
    url = FISH_API_BASE + "/model"
    if query:
        url += "?" + query
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {os.environ['FISH_AUDIO_API_KEY'].strip()}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, "application/json", response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, "application/json", exc.read() or b'{"error": "fish audio error"}'
    except Exception as exc:
        body = json.dumps({"error": f"fish audio request failed: {exc}"}).encode("utf-8")
        return 502, "application/json", body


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
<p>本服务把请求转发到 Fish Audio 官方 API 做语音合成。所有接口都是 <strong>POST</strong>，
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

<h2>2. 预置音色列表 POST /fish/voices</h2>
<p>返回服务器预置的音色类型名、默认音色和默认模型。请求体可为空 <code>{}</code>。</p>
<pre><code>curl -X POST https://feixianghs.new.cd/fish/voices \\
  -H "Content-Type: application/json" \\
  -H "X-API-Key: 你的PROXY_API_KEY" -d '{}'</code></pre>
<p>预置音色在服务器环境变量 <code>FISH_VOICES</code> 里配置，格式
<code>{"女声": "音色ID", "男声": "音色ID"}</code>，之后请求里写
<code>"voice": "女声"</code> 即可。</p>

<h2>3. 音色模型列表 POST /fish/models</h2>
<p>转发 Fish Audio 音色库列表，用来查 reference_id。请求体可带
<code>page_size</code>、<code>page_number</code>、<code>title</code> 等筛选参数。</p>
<pre><code>curl -X POST https://feixianghs.new.cd/fish/models \\
  -H "Content-Type: application/json" \\
  -H "X-API-Key: 你的PROXY_API_KEY" \\
  -d '{"page_size": 10}'</code></pre>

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
        elif parsed.path == "/fish/voices":
            self.send_json(200, {
                "voices": sorted(voice_presets()),
                "default_voice": os.environ.get("FISH_REFERENCE_ID", "").strip() or None,
                "default_model": os.environ.get("FISH_MODEL", "").strip() or "s3-pro",
            })
        else:
            query = urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None}
            )
            status, content_type, data = fish_models(query)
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
