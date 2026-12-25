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


TTS_FIELDS = {
    "text", "voice", "voice_type", "reference_id", "references", "model",
    "format", "sample_rate", "mp3_bitrate", "opus_bitrate", "normalize",
    "language", "chunk_length", "latency", "speed", "volume",
    "normalize_loudness", "prosody", "top_p", "temperature",
    "max_new_tokens", "repetition_penalty", "min_chunk_length",
    "condition_on_previous_chunks", "early_stop_threshold", "config",
}
VOICES_FIELDS = {
    "model_id", "id", "reference_id", "title", "language", "tags", "tag",
    "self_only", "self", "author_id", "title_language", "sort_by",
    "page_size", "page_number", "visibility", "licensed", "source",
}


def unknown_fields(params, allowed):
    unknown = sorted(set(params) - allowed)
    if not unknown:
        return None
    body = json.dumps(
        {"error": f"unknown fields: {', '.join(unknown)}", "allowed": sorted(allowed)},
        ensure_ascii=False,
    ).encode("utf-8")
    return 400, "application/json", body


def fish_tts(params):
    """Synthesize speech via the official SDK. All params come from the JSON body."""
    bad = unknown_fields(params, TTS_FIELDS)
    if bad:
        return bad
    # Nested config object is merged under top-level fields.
    merged = {}
    if isinstance(params.get("config"), dict):
        merged.update(params["config"])
    merged.update({k: v for k, v in params.items() if k != "config"})
    params = merged
    bad = unknown_fields(params, TTS_FIELDS - {"config"})
    if bad:
        return bad

    text = str(params.get("text") or "").strip()
    if not text:
        return 400, "application/json", b'{"error": "text is required"}'
    if len(text) > 5000:
        return 400, "application/json", b'{"error": "text too long (max 5000 chars)"}'

    fmt = str(params.get("format") or "mp3").lower()
    if fmt not in AUDIO_CONTENT_TYPES:
        return 400, "application/json", b'{"error": "format must be mp3, wav, opus or pcm"}'

    # reference_id may be a list for multi-speaker dialogue.
    raw_ref = params.get("reference_id")
    if isinstance(raw_ref, list):
        reference_id = [str(r) for r in raw_ref]
        voice_error = None
    else:
        reference_id, voice_error = resolve_reference_id(params)
    if voice_error:
        body = json.dumps({"error": voice_error}, ensure_ascii=False).encode("utf-8")
        return 400, "application/json", body

    # Instant voice cloning references: [{audio_base64, text}, ...]
    references = None
    if params.get("references"):
        import base64

        try:
            from fishaudio.types import ReferenceAudio

            references = [
                ReferenceAudio(
                    audio=base64.b64decode(item["audio_base64"]),
                    text=str(item.get("text") or ""),
                )
                for item in params["references"]
            ]
        except Exception as exc:
            body = json.dumps(
                {"error": f"invalid references (need audio_base64 + text): {exc}"},
                ensure_ascii=False,
            ).encode("utf-8")
            return 400, "application/json", body

    prosody_in = params.get("prosody") if isinstance(params.get("prosody"), dict) else {}
    speed = params.get("speed", prosody_in.get("speed"))
    volume = params.get("volume", prosody_in.get("volume"))
    normalize_loudness = params.get(
        "normalize_loudness", prosody_in.get("normalize_loudness")
    )

    model = str(params.get("model") or os.environ.get("FISH_MODEL", "").strip() or "s3-pro")
    try:
        from fishaudio.types import Prosody, TTSConfig

        config_kwargs = {"format": fmt, "normalize": params.get("normalize", True)}
        for key in (
            "sample_rate", "mp3_bitrate", "opus_bitrate", "chunk_length",
            "top_p", "temperature", "max_new_tokens", "repetition_penalty",
            "min_chunk_length", "condition_on_previous_chunks",
            "early_stop_threshold",
        ):
            if params.get(key) is not None:
                config_kwargs[key] = params[key]
        if speed is not None or volume is not None or normalize_loudness is not None:
            config_kwargs["prosody"] = Prosody(
                speed=float(speed) if speed is not None else 1.0,
                volume=float(volume) if volume is not None else 0.0,
                normalize_loudness=normalize_loudness,
            )
        config = TTSConfig(**config_kwargs)
        audio = fish_client().tts.convert(
            text=text,
            reference_id=reference_id,
            references=references,
            format=fmt,
            latency=params.get("latency") or None,
            speed=float(speed) if speed is not None else None,
            language=params.get("language") or None,
            config=config,
            model=model,
        )
    except ImportError:
        return 503, "application/json", b'{"error": "fish-audio-sdk not installed on server"}'
    except Exception as exc:
        # SDK/pydantic validation errors are caller errors.
        if exc.__class__.__name__ in ("ValidationError", "ValueError", "TypeError"):
            body = json.dumps(
                {"error": f"invalid parameters: {exc}"}, ensure_ascii=False
            ).encode("utf-8")
            return 400, "application/json", body
        return fish_error(exc)
    return 200, AUDIO_CONTENT_TYPES[fmt], audio


def trim_voice(voice):
    """Keep only the fields callers need from a Fish Audio voice model."""
    if isinstance(voice, dict):
        samples = voice.get("samples") or []
        author = voice.get("author") or {}
        return {
            "id": voice.get("_id") or voice.get("id"),
            "title": voice.get("title"),
            "description": (voice.get("description") or "")[:200],
            "languages": voice.get("languages") or [],
            "tags": voice.get("tags") or [],
            "visibility": voice.get("visibility"),
            "state": voice.get("state"),
            "author": author.get("nickname"),
            "sample_audio": samples[0].get("audio") if samples else None,
            "task_count": voice.get("task_count"),
        }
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


def fish_voices_raw(params, page_size, page_number):
    """Direct GET /model for filters the SDK list() does not expose
    (visibility / licensed / source), trimmed the same way."""
    query = {"page_size": page_size, "page_number": page_number}
    mapping = {
        "title": "title", "author_id": "author_id", "sort_by": "sort_by",
        "visibility": "visibility", "licensed": "licensed", "source": "source",
    }
    for src, dst in mapping.items():
        if params.get(src) is not None:
            value = params[src]
            query[dst] = str(value).lower() if isinstance(value, bool) else value
    if params.get("self_only", params.get("self")) is not None:
        query["self"] = str(bool(params.get("self_only", params.get("self")))).lower()
    for key in ("language", "title_language"):
        if params.get(key):
            query[key] = params[key]
    if params.get("tags") or params.get("tag"):
        query["tag"] = params.get("tags") or params.get("tag")
    url = FISH_API_BASE + "/model?" + urllib.parse.urlencode(query, doseq=True)
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {os.environ['FISH_AUDIO_API_KEY'].strip()}"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, "application/json", exc.read() or b'{"error": "fish audio error"}'
    except Exception as exc:
        return fish_error(exc)
    body = {
        "total": data.get("total"),
        "total_is_exact": data.get("total_is_exact"),
        "has_more": data.get("has_more"),
        "page_size": page_size,
        "page_number": page_number,
        "items": [trim_voice(v) for v in data.get("items") or []],
    }
    return 200, "application/json", json.dumps(body, ensure_ascii=False).encode("utf-8")


def fish_voices(params):
    """List voices, or fetch one voice by model_id, via the official SDK.

    All params come from the JSON body. List params follow the official
    voices.list() plus visibility/licensed/source from the REST API.
    Passing model_id (or id / reference_id) returns that single voice.
    """
    bad = unknown_fields(params, VOICES_FIELDS)
    if bad:
        return bad
    try:
        page_size = int(params.get("page_size") or 10)
        page_number = int(params.get("page_number") or 1)
    except (TypeError, ValueError):
        return 400, "application/json", b'{"error": "page_size/page_number must be numbers"}'
    if not 1 <= page_size <= 100 or page_number < 1:
        return 400, "application/json", b'{"error": "page_size must be 1-100, page_number >= 1"}'

    model_id = params.get("model_id") or params.get("id") or params.get("reference_id")
    try:
        client = fish_client()
        if model_id:
            voice = client.voices.get(str(model_id))
            return 200, "application/json", json.dumps(
                trim_voice(voice), ensure_ascii=False
            ).encode("utf-8")
        if any(params.get(k) is not None for k in ("visibility", "licensed", "source")):
            return fish_voices_raw(params, page_size, page_number)

        def as_list(value):
            if value is None:
                return None
            return value if isinstance(value, list) else [value]

        kwargs = {
            "page_size": page_size,
            "page_number": page_number,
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
    except Exception as exc:
        if exc.__class__.__name__ in ("ValidationError", "ValueError", "TypeError"):
            body = json.dumps(
                {"error": f"invalid parameters: {exc}"}, ensure_ascii=False
            ).encode("utf-8")
            return 400, "application/json", body
        return fish_error(exc)

    body = {
        "total": page.total,
        "total_is_exact": page.total_is_exact,
        "has_more": page.has_more,
        "page_size": page_size,
        "page_number": page_number,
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
body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:900px;margin:40px auto;padding:0 20px;line-height:1.7;color:#222}
code{background:#f2f2f2;padding:2px 6px;border-radius:4px}
pre{background:#1e1e1e;color:#e8e8e8;padding:16px;border-radius:8px;overflow-x:auto}
pre code{background:none;color:inherit;padding:0}
table{border-collapse:collapse;width:100%;margin:12px 0}
th,td{border:1px solid #ddd;padding:8px 10px;text-align:left;vertical-align:top}
th{background:#f7f7f7}
h2{margin-top:40px;border-bottom:2px solid #eee;padding-bottom:6px}
.note{background:#fff8e6;border:1px solid #f0d48a;padding:12px 16px;border-radius:8px}
</style>
</head>
<body>
<h1>Fish Audio 转发接口使用说明</h1>
<p>本服务用官方 Python SDK（<code>fish-audio-sdk</code>）转发 Fish Audio。
所有接口都是 <strong>POST</strong>，参数全部放在 <strong>JSON 正文（body）</strong>里，
请求头带 <code>Content-Type: application/json</code> 和
<code>X-API-Key: 你的PROXY_API_KEY</code>（或 <code>Authorization: Bearer 你的PROXY_API_KEY</code>）。
传了未定义的参数会返回 400 并列出允许的参数名，不会静默忽略。</p>
<table>
<tr><th>接口</th><th>用途</th><th>返回</th></tr>
<tr><td><code>POST /fish/tts</code></td><td>语音合成</td><td>音频文件（mp3/wav/opus/pcm）</td></tr>
<tr><td><code>POST /fish/voices</code></td><td>音色列表 / 单个音色</td><td>JSON（精简字段）</td></tr>
<tr><td><code>POST /fish/models</code></td><td>同 /fish/voices（官方 API 里音色就是 model）</td><td>JSON（精简字段）</td></tr>
<tr><td><code>GET /fish/docs</code></td><td>本说明页</td><td>HTML</td></tr>
</table>

<h2>1. 语音合成 POST /fish/tts</h2>
<p>成功时直接返回音频字节，Content-Type 按 format 返回（audio/mpeg 等）。</p>
<table>
<tr><th>正文参数</th><th>类型</th><th>必填</th><th>默认</th><th>说明</th></tr>
<tr><td><code>text</code></td><td>string</td><td>是</td><td>-</td><td>要合成的文本，最长 5000 字。多角色对话用 <code>&lt;|speaker:0|&gt;</code>、<code>&lt;|speaker:1|&gt;</code> 标记</td></tr>
<tr><td><code>voice</code> / <code>voice_type</code></td><td>string</td><td>否</td><td>服务器默认音色</td><td>音色类型：预置音色名（服务器 FISH_VOICES 配置）或音色模型 ID</td></tr>
<tr><td><code>reference_id</code></td><td>string 或 string[]</td><td>否</td><td>-</td><td>音色模型 ID，优先级高于 voice；传数组为多角色对话，与 text 里的 speaker 标记对应</td></tr>
<tr><td><code>references</code></td><td>array</td><td>否</td><td>-</td><td>即时声音克隆样本：<code>[{"audio_base64": "...", "text": "样本里说的话"}]</code>，建议 10-30 秒干净语音</td></tr>
<tr><td><code>model</code></td><td>string</td><td>否</td><td>s3-pro</td><td>合成模型：s3-pro（推荐）/ s3-pro-free（免费测试）/ drama-3 / s2.1-pro / s2-pro / s1（已弃用）</td></tr>
<tr><td><code>format</code></td><td>string</td><td>否</td><td>mp3</td><td>mp3 / wav / opus / pcm</td></tr>
<tr><td><code>sample_rate</code></td><td>int</td><td>否</td><td>格式默认</td><td>采样率 Hz</td></tr>
<tr><td><code>mp3_bitrate</code></td><td>int</td><td>否</td><td>128</td><td>64 / 128 / 192</td></tr>
<tr><td><code>opus_bitrate</code></td><td>int</td><td>否</td><td>-1000（自动）</td><td>-1000 / 24 / 32 / 48 / 64</td></tr>
<tr><td><code>normalize</code></td><td>bool</td><td>否</td><td>true</td><td>是否做文本规范化（数字、日期读法等）</td></tr>
<tr><td><code>language</code></td><td>string</td><td>否</td><td>自动检测</td><td>文本语言 BCP-47 标签，如 zh-CN、en、es-MX，只影响规范化读法</td></tr>
<tr><td><code>latency</code></td><td>string</td><td>否</td><td>balanced</td><td>normal（质量优先）/ balanced / low（s3-pro 首包更快）</td></tr>
<tr><td><code>speed</code></td><td>float</td><td>否</td><td>1.0</td><td>语速倍率，范围 0.5-2.0</td></tr>
<tr><td><code>volume</code></td><td>float</td><td>否</td><td>0</td><td>音量增益 dB，范围 -20 到 20</td></tr>
<tr><td><code>normalize_loudness</code></td><td>bool</td><td>否</td><td>官方默认</td><td>是否做响度均衡</td></tr>
<tr><td><code>prosody</code></td><td>object</td><td>否</td><td>-</td><td>也可把 speed/volume/normalize_loudness 放在这里：<code>{"speed":1.1,"volume":2}</code>，顶层字段优先</td></tr>
<tr><td><code>chunk_length</code></td><td>int</td><td>否</td><td>200</td><td>分段长度（字），范围 100-300，越小首包越快</td></tr>
<tr><td><code>min_chunk_length</code></td><td>int</td><td>否</td><td>50</td><td>最小分段长度</td></tr>
<tr><td><code>top_p</code></td><td>float</td><td>否</td><td>0.7</td><td>采样参数，范围 0-1</td></tr>
<tr><td><code>temperature</code></td><td>float</td><td>否</td><td>0.7</td><td>随机性，范围 0-1</td></tr>
<tr><td><code>max_new_tokens</code></td><td>int</td><td>否</td><td>1024</td><td>最大生成 token 数</td></tr>
<tr><td><code>repetition_penalty</code></td><td>float</td><td>否</td><td>1.2</td><td>重复惩罚</td></tr>
<tr><td><code>condition_on_previous_chunks</code></td><td>bool</td><td>否</td><td>true</td><td>分段间是否参考上一段</td></tr>
<tr><td><code>early_stop_threshold</code></td><td>float</td><td>否</td><td>1.0</td><td>提前停止阈值</td></tr>
<tr><td><code>config</code></td><td>object</td><td>否</td><td>-</td><td>以上配置参数也可整体放在 config 对象里，顶层字段优先</td></tr>
</table>

<h3>正文示例：最小调用</h3>
<pre><code>curl -X POST https://feixianghs.new.cd/fish/tts \
  -H "Content-Type: application/json" \
  -H "X-API-Key: 你的PROXY_API_KEY" \
  -d '{"text": "你好，世界"}' \
  --output out.mp3</code></pre>

<h3>正文示例：完整参数</h3>
<pre><code>{
  "text": "你好，这是完整参数示例。",
  "voice": "女声",
  "model": "s3-pro",
  "format": "mp3",
  "mp3_bitrate": 192,
  "sample_rate": 44100,
  "language": "zh-CN",
  "latency": "balanced",
  "normalize": true,
  "prosody": {"speed": 1.1, "volume": 2, "normalize_loudness": true},
  "chunk_length": 200,
  "top_p": 0.7,
  "temperature": 0.7
}</code></pre>

<h3>正文示例：多角色对话</h3>
<pre><code>{
  "text": "&lt;|speaker:0|&gt;你好呀。&lt;|speaker:1|&gt;你好，今天怎么样？",
  "reference_id": ["音色ID_A", "音色ID_B"],
  "model": "s3-pro"
}</code></pre>

<h3>正文示例：即时声音克隆</h3>
<pre><code>{
  "text": "用克隆的声音读这句话。",
  "references": [
    {"audio_base64": "参考音频的base64", "text": "参考音频里实际说的话"}
  ]
}</code></pre>

<h3>JavaScript 示例</h3>
<pre><code>const res = await fetch("https://feixianghs.new.cd/fish/tts", {
  method: "POST",
  headers: { "Content-Type": "application/json", "X-API-Key": "你的PROXY_API_KEY" },
  body: JSON.stringify({ text: "你好，世界", voice: "女声", speed: 1.1 }),
});
if (!res.ok) throw new Error(await res.text());
const blob = await res.blob();
new Audio(URL.createObjectURL(blob)).play();</code></pre>

<h3>Python 示例</h3>
<pre><code>import requests

resp = requests.post(
    "https://feixianghs.new.cd/fish/tts",
    headers={"X-API-Key": "你的PROXY_API_KEY"},
    json={"text": "你好，世界", "voice": "女声", "speed": 1.1},
    timeout=120,
)
resp.raise_for_status()
open("out.mp3", "wb").write(resp.content)</code></pre>

<h2>2. 音色列表 / 单个音色 POST /fish/voices</h2>
<p>对应官方 SDK 的 <code>client.voices.list()</code> / <code>client.voices.get()</code>。
参数全部放 JSON 正文。返回字段已精简。</p>
<table>
<tr><th>正文参数</th><th>类型</th><th>默认</th><th>说明</th></tr>
<tr><td><code>model_id</code></td><td>string</td><td>-</td><td>传音色模型 ID 时只返回这一个音色（别名 id / reference_id），忽略其他筛选参数</td></tr>
<tr><td><code>title</code></td><td>string</td><td>-</td><td>搜索词，匹配音色名、描述和标签（self_only 时只匹配名称）</td></tr>
<tr><td><code>language</code></td><td>string 或 string[]</td><td>-</td><td>语言过滤，如 "zh" 或 ["zh","en"]</td></tr>
<tr><td><code>tags</code> / <code>tag</code></td><td>string 或 string[]</td><td>-</td><td>标签过滤，如 ["female","narration"]</td></tr>
<tr><td><code>self_only</code> / <code>self</code></td><td>bool</td><td>false</td><td>true 只查自己账号的音色，false 查公开音色库</td></tr>
<tr><td><code>author_id</code></td><td>string</td><td>-</td><td>按作者过滤（self_only 时忽略）</td></tr>
<tr><td><code>title_language</code></td><td>string 或 string[]</td><td>-</td><td>标题语言过滤</td></tr>
<tr><td><code>visibility</code></td><td>string</td><td>-</td><td>public / private / unlist，仅 self_only 时有效</td></tr>
<tr><td><code>licensed</code></td><td>bool</td><td>false</td><td>只返回 Fish Audio 已授权的音色（self_only 时忽略）</td></tr>
<tr><td><code>source</code></td><td>string 或 string[]</td><td>-</td><td>音色来源：pvc / licensed / voice_design / normal（self_only 时忽略）</td></tr>
<tr><td><code>sort_by</code></td><td>string</td><td>见说明</td><td>score / task_count / created_at。带 title 搜公开库默认 score，否则 task_count</td></tr>
<tr><td><code>page_size</code></td><td>int</td><td>10</td><td>每页数量，范围 1-100</td></tr>
<tr><td><code>page_number</code></td><td>int</td><td>1</td><td>页码，从 1 开始</td></tr>
</table>

<h3>正文示例</h3>
<pre><code># 搜中文女声音色
curl -X POST https://feixianghs.new.cd/fish/voices \
  -H "Content-Type: application/json" -H "X-API-Key: 你的PROXY_API_KEY" \
  -d '{"language": "zh", "tags": ["female"], "page_size": 10, "page_number": 1}'

# 查单个音色模型
curl -X POST https://feixianghs.new.cd/fish/voices \
  -H "Content-Type: application/json" -H "X-API-Key: 你的PROXY_API_KEY" \
  -d '{"model_id": "933563129e564b19a115bedd57b7406a"}'

# 只查自己账号的音色
curl -X POST https://feixianghs.new.cd/fish/voices \
  -H "Content-Type: application/json" -H "X-API-Key: 你的PROXY_API_KEY" \
  -d '{"self_only": true, "page_size": 20}'</code></pre>

<h3>列表返回示例（精简字段）</h3>
<pre><code>{
  "total": 200,
  "total_is_exact": true,
  "has_more": true,
  "page_size": 10,
  "page_number": 1,
  "items": [
    {
      "id": "933563129e564b19a115bedd57b7406a",
      "title": "Sarah",
      "description": "An engaged speaker.",
      "languages": ["en"],
      "tags": ["female", "narration"],
      "visibility": "public",
      "state": "trained",
      "author": "Fish Official",
      "sample_audio": "https://platform.r2.fish.audio/task/xxx.mp3",
      "task_count": 3033678
    }
  ],
  "presets": ["女声", "男声"]
}</code></pre>
<p class="note">分页说明：公开音色库只能翻到前 1000 个左右，<code>has_more</code> 为 false 就是最后一页；
<code>total_is_exact</code> 为 false 时 total 不是精确总数。带 title 搜索默认最多返回 200 个最佳匹配。
把选中的 <code>id</code> 作为合成时的 <code>reference_id</code> 或 <code>voice</code> 即可。
服务器预置音色名在环境变量 <code>FISH_VOICES</code> 配置（<code>{"女声": "音色ID"}</code>），
列表响应里的 <code>presets</code> 会显示已配置的名字。</p>

<h2>3. 音色模型列表 POST /fish/models</h2>
<p>与 /fish/voices 完全相同（官方 API 里音色本身就是 model，端点是 GET /model），
正文参数和精简返回一致，两个地址任选其一。</p>

<h2>错误返回</h2>
<p>错误统一返回 JSON：<code>{"error": "说明"}</code>，未知参数还会带 <code>allowed</code> 列表。</p>
<table>
<tr><th>状态码</th><th>含义</th></tr>
<tr><td>400</td><td>正文参数错误：text 为空、未知参数、参数值超范围、voice 音色名不存在等</td></tr>
<tr><td>401</td><td>X-API-Key 不对或没带</td></tr>
<tr><td>402</td><td>Fish Audio 账号余额不足（上游透传）</td></tr>
<tr><td>404</td><td>路径不存在，或 model_id 查不到</td></tr>
<tr><td>405</td><td>用了 GET，请改 POST 并把参数放正文</td></tr>
<tr><td>429</td><td>Fish Audio 限流（上游透传）</td></tr>
<tr><td>502</td><td>连接 Fish Audio 失败</td></tr>
<tr><td>503</td><td>服务器还没配置 Fish Audio 密钥</td></tr>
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
