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


def prepare_tts(params):
    """Validate TTS body params. Returns (kwargs, format) or an error tuple."""
    bad = unknown_fields(params, TTS_FIELDS)
    if bad:
        return bad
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

    raw_ref = params.get("reference_id")
    if isinstance(raw_ref, list):
        reference_id, voice_error = [str(r) for r in raw_ref], None
    else:
        reference_id, voice_error = resolve_reference_id(params)
    if voice_error:
        body = json.dumps({"error": voice_error}, ensure_ascii=False).encode("utf-8")
        return 400, "application/json", body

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
        except ImportError:
            return 503, "application/json", b'{"error": "fish-audio-sdk not installed on server"}'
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
    except ImportError:
        return 503, "application/json", b'{"error": "fish-audio-sdk not installed on server"}'
    except Exception as exc:
        body = json.dumps(
            {"error": f"invalid parameters: {exc}"}, ensure_ascii=False
        ).encode("utf-8")
        return 400, "application/json", body

    kwargs = {
        "text": text,
        "reference_id": reference_id,
        "references": references,
        "format": fmt,
        "latency": params.get("latency") or None,
        "speed": float(speed) if speed is not None else None,
        "language": params.get("language") or None,
        "config": config,
        "model": model,
    }
    return kwargs, fmt


def _tts_error(exc):
    if exc.__class__.__name__ in ("ValidationError", "ValueError", "TypeError"):
        body = json.dumps(
            {"error": f"invalid parameters: {exc}"}, ensure_ascii=False
        ).encode("utf-8")
        return 400, "application/json", body
    return fish_error(exc)


def fish_tts(params):
    """Synthesize speech via the official SDK. All params from the JSON body."""
    prepared = prepare_tts(params)
    if len(prepared) == 3:
        return prepared
    kwargs, fmt = prepared
    try:
        audio = fish_client().tts.convert(**kwargs)
    except ImportError:
        return 503, "application/json", b'{"error": "fish-audio-sdk not installed on server"}'
    except Exception as exc:
        return _tts_error(exc)
    return 200, AUDIO_CONTENT_TYPES[fmt], audio


def fish_tts_timestamps(params):
    """Synthesize with word timestamps. Returns JSON with audio_base64."""
    import base64

    prepared = prepare_tts(params)
    if len(prepared) == 3:
        return prepared
    kwargs, fmt = prepared
    try:
        result = fish_client().tts.convert_with_timestamps(**kwargs)
    except ImportError:
        return 503, "application/json", b'{"error": "fish-audio-sdk not installed on server"}'
    except Exception as exc:
        return _tts_error(exc)
    body = {
        "format": fmt,
        "duration": result.duration,
        "segments": [s.model_dump() for s in result.segments],
        "audio_base64": base64.b64encode(result.audio).decode("ascii"),
    }
    return 200, "application/json", json.dumps(body, ensure_ascii=False).encode("utf-8")


ASR_FIELDS = {
    "audio_base64", "language", "include_timestamps", "tag_audio_events",
    "diarize", "num_speakers", "min_speakers", "max_speakers",
    "text_format", "verbatim", "keyterms", "model",
}


def fish_asr(params):
    """Speech to text via the official SDK. Audio as base64 in the body."""
    import base64

    bad = unknown_fields(params, ASR_FIELDS)
    if bad:
        return bad
    if not params.get("audio_base64"):
        return 400, "application/json", b'{"error": "audio_base64 is required"}'
    try:
        audio = base64.b64decode(params["audio_base64"])
    except Exception as exc:
        body = json.dumps(
            {"error": f"invalid audio_base64: {exc}"}, ensure_ascii=False
        ).encode("utf-8")
        return 400, "application/json", body
    kwargs = {"audio": audio, "model": params.get("model") or "transcribe-2-pro"}
    for key in ASR_FIELDS - {"audio_base64", "model"}:
        if params.get(key) is not None:
            kwargs[key] = params[key]
    try:
        result = fish_client().asr.transcribe(**kwargs)
    except ImportError:
        return 503, "application/json", b'{"error": "fish-audio-sdk not installed on server"}'
    except Exception as exc:
        return _tts_error(exc)
    body = {
        "text": result.text,
        "duration": result.duration,
        "language": result.language,
        "language_code": result.language_code,
        "request_id": result.request_id,
        "segments": [s.model_dump() for s in result.segments],
        "speaker_turns": (
            [t.model_dump() for t in result.speaker_turns]
            if result.speaker_turns
            else None
        ),
    }
    return 200, "application/json", json.dumps(body, ensure_ascii=False).encode("utf-8")


VOICE_CREATE_FIELDS = {
    "title", "voices_base64", "description", "texts", "tags",
    "cover_image_base64", "visibility", "train_mode", "enhance_audio_quality",
}


def fish_voice_create(params):
    """Create/clone a voice model from base64 training audio in the body."""
    import base64

    bad = unknown_fields(params, VOICE_CREATE_FIELDS)
    if bad:
        return bad
    if not params.get("title") or not params.get("voices_base64"):
        return 400, "application/json", b'{"error": "title and voices_base64 are required"}'
    try:
        voices = [base64.b64decode(v) for v in params["voices_base64"]]
        cover = (
            base64.b64decode(params["cover_image_base64"])
            if params.get("cover_image_base64")
            else None
        )
    except Exception as exc:
        body = json.dumps(
            {"error": f"invalid base64 audio: {exc}"}, ensure_ascii=False
        ).encode("utf-8")
        return 400, "application/json", body
    kwargs = {"title": str(params["title"]), "voices": voices}
    for key in ("description", "texts", "tags", "visibility", "train_mode",
                "enhance_audio_quality"):
        if params.get(key) is not None:
            kwargs[key] = params[key]
    if cover is not None:
        kwargs["cover_image"] = cover
    try:
        voice = fish_client().voices.create(**kwargs)
    except ImportError:
        return 503, "application/json", b'{"error": "fish-audio-sdk not installed on server"}'
    except Exception as exc:
        return _tts_error(exc)
    return 200, "application/json", json.dumps(
        trim_voice(voice), ensure_ascii=False
    ).encode("utf-8")


def fish_account(params):
    """Credit balance and package info. Body: {check_free_credit?: bool}."""
    bad = unknown_fields(params, {"check_free_credit"})
    if bad:
        return bad
    try:
        client = fish_client()
        credits_kwargs = {}
        if params.get("check_free_credit") is not None:
            credits_kwargs["check_free_credit"] = bool(params["check_free_credit"])
        credits = client.account.get_credits(**credits_kwargs)
        package = client.account.get_package()
    except ImportError:
        return 503, "application/json", b'{"error": "fish-audio-sdk not installed on server"}'
    except Exception as exc:
        return _tts_error(exc)
    body = {
        "credit": str(credits.credit),
        "has_free_credit": credits.has_free_credit,
        "package": {
            "type": package.type,
            "total": package.total,
            "balance": package.balance,
            "finished_at": (
                package.finished_at.isoformat() if package.finished_at else None
            ),
        },
    }
    return 200, "application/json", json.dumps(body, ensure_ascii=False).encode("utf-8")


def fish_status(params):
    """Proxy configuration status (no secrets, no upstream call)."""
    bad = unknown_fields(params, set())
    if bad:
        return bad
    try:
        import fishaudio

        sdk_version = getattr(fishaudio, "__version__", "installed")
    except ImportError:
        sdk_version = None
    body = {
        "configured": fish_config_error() is None,
        "sdk": "fish-audio-sdk",
        "sdk_version": sdk_version,
        "default_model": os.environ.get("FISH_MODEL", "").strip() or "s3-pro",
        "default_voice_set": bool(os.environ.get("FISH_REFERENCE_ID", "").strip()),
        "presets": sorted(voice_presets()),
        "endpoints": [
            "POST /fish/tts", "POST /fish/tts/stream",
            "POST /fish/tts/timestamps", "POST /fish/asr",
            "POST /fish/voices", "POST /fish/voices/create",
            "POST /fish/models", "POST /fish/account", "POST /fish/status",
            "GET /fish/docs",
        ],
    }
    return 200, "application/json", json.dumps(body, ensure_ascii=False).encode("utf-8")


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


PLAYGROUND_HTML = "<!DOCTYPE html>\n<html lang=\"zh-CN\">\n<head>\n<meta charset=\"utf-8\">\n<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n<title>Fish Audio 接口调试</title>\n<style>\nbody{font-family:system-ui,-apple-system,\"PingFang SC\",\"Microsoft YaHei\",sans-serif;max-width:960px;margin:32px auto;padding:0 20px 60px;line-height:1.6;color:#222}\nh1{font-size:24px} .sub{color:#666}\n.keybar{display:flex;gap:10px;flex-wrap:wrap;align-items:center;background:#f7f7f7;border:1px solid #e3e3e3;border-radius:10px;padding:14px 16px;margin:18px 0}\n.keybar input[type=password]{flex:1;min-width:220px;padding:9px 12px;border:1px solid #ccc;border-radius:8px;font-size:15px}\n.card{border:1px solid #e3e3e3;border-radius:12px;padding:18px;margin:16px 0}\n.card h2{font-size:17px;margin:0 0 4px}\n.method{background:#1a7f37;color:#fff;border-radius:5px;padding:2px 8px;font-size:13px;font-weight:600}\n.path{font-family:ui-monospace,Menlo,monospace}\n.desc{color:#555;margin:4px 0 10px}\n.fields{color:#777;font-size:13px;margin:6px 0}\ntextarea{width:100%;box-sizing:border-box;min-height:110px;font-family:ui-monospace,Menlo,monospace;font-size:13.5px;padding:12px;border:1px solid #ccc;border-radius:8px;background:#fbfbfb}\nbutton{background:#0969da;color:#fff;border:0;border-radius:8px;padding:9px 22px;font-size:15px;cursor:pointer;margin-top:10px}\nbutton:disabled{background:#999;cursor:wait}\n.status{margin-left:12px;color:#555;font-size:14px}\npre{background:#1e1e1e;color:#e8e8e8;padding:14px;border-radius:8px;overflow:auto;max-height:420px;font-size:13px;white-space:pre-wrap;word-break:break-all}\naudio{width:100%;margin-top:12px}\n.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}\n.file{font-size:14px;color:#555}\na{color:#0969da}\n</style>\n</head>\n<body>\n<h1>Fish Audio 接口调试</h1>\n<p class=\"sub\">render-hello 在线调试页，参数说明见 <a href=\"/fish/docs\">/fish/docs</a>。所有接口 POST，正文 JSON，密码放请求头。</p>\n<div class=\"keybar\">\n  <label for=\"apikey\"><strong>PROXY_API_KEY</strong></label>\n  <input type=\"password\" id=\"apikey\" placeholder=\"填你自己设的密码，只在本页使用\">\n  <label><input type=\"checkbox\" id=\"remember\"> 记住（存浏览器本地）</label>\n</div>\n<div id=\"cards\"></div>\n<script>\nconst ENDPOINTS = [\n {path:\"/fish/status\", name:\"服务状态（先测这个）\", desc:\"配置状态、SDK 版本、默认模型、预置音色，不调上游。\",\n  fields:\"无参数，正文传 {}\", body:{}},\n {path:\"/fish/tts\", name:\"语音合成\", desc:\"返回音频，可直接播放/下载。\",\n  fields:\"text(必填) voice/voice_type reference_id(可数组) references model format sample_rate mp3_bitrate opus_bitrate normalize language latency speed volume normalize_loudness prosody chunk_length min_chunk_length top_p temperature max_new_tokens repetition_penalty condition_on_previous_chunks early_stop_threshold config\",\n  body:{text:\"你好，这是网页调试合成的测试。\", model:\"s3-pro\", format:\"mp3\", speed:1.0}, audio:true},\n {path:\"/fish/tts/stream\", name:\"流式语音合成\", desc:\"边生成边返回，长文本首包更快。参数同合成。\",\n  fields:\"同 /fish/tts\", body:{text:\"这是一段流式合成测试文本。\", latency:\"low\"}, audio:true},\n {path:\"/fish/tts/timestamps\", name:\"合成带逐词时间戳\", desc:\"返回 audio_base64 + segments + duration，页面会自动解码播放。\",\n  fields:\"同 /fish/tts\", body:{text:\"你好，世界\"}, timestamps:true},\n {path:\"/fish/asr\", name:\"语音转文字 ASR\", desc:\"选音频文件会自动填 audio_base64，也可手动粘贴。\",\n  fields:\"audio_base64(必填) model language include_timestamps diarize num_speakers min_speakers max_speakers tag_audio_events text_format verbatim keyterms\",\n  body:{audio_base64:\"\", language:\"zh\", model:\"transcribe-2-pro\"}, fileField:\"audio_base64\"},\n {path:\"/fish/voices\", name:\"音色列表 / 单个音色\", desc:\"传 model_id 查单个；不传按筛选条件查列表，返回精简字段。\",\n  fields:\"model_id title language tags self_only author_id title_language visibility licensed source sort_by page_size page_number\",\n  body:{language:\"zh\", tags:[\"female\"], page_size:10, page_number:1}},\n {path:\"/fish/models\", name:\"音色模型列表（同 voices）\", desc:\"官方 API 里音色就是 model，参数与 voices 一致。\",\n  fields:\"同 /fish/voices\", body:{self_only:true, page_size:10}},\n {path:\"/fish/voices/create\", name:\"创建 / 克隆音色\", desc:\"选训练音频会自动填 voices_base64。返回的 id 可作 reference_id。\",\n  fields:\"title(必填) voices_base64(必填) texts description tags visibility train_mode enhance_audio_quality cover_image_base64\",\n  body:{title:\"我的音色\", voices_base64:[], texts:[\"训练音频里说的话\"], visibility:\"private\"}, fileField:\"voices_base64\", fileArray:true},\n {path:\"/fish/account\", name:\"余额与套餐\", desc:\"查 Fish Audio 账号 credit 余额和套餐。\",\n  fields:\"check_free_credit\", body:{check_free_credit:true}},\n];\n\nconst keyInput = document.getElementById(\"apikey\");\nconst remember = document.getElementById(\"remember\");\nconst saved = localStorage.getItem(\"fish_proxy_key\");\nif (saved) { keyInput.value = saved; remember.checked = true; }\nremember.addEventListener(\"change\", () => {\n  if (remember.checked) localStorage.setItem(\"fish_proxy_key\", keyInput.value);\n  else localStorage.removeItem(\"fish_proxy_key\");\n});\nkeyInput.addEventListener(\"input\", () => {\n  if (remember.checked) localStorage.setItem(\"fish_proxy_key\", keyInput.value);\n});\n\nfunction fileToBase64(file) {\n  return new Promise((resolve, reject) => {\n    const reader = new FileReader();\n    reader.onload = () => resolve(String(reader.result).split(\",\")[1] || \"\");\n    reader.onerror = reject;\n    reader.readAsDataURL(file);\n  });\n}\n\nconst cards = document.getElementById(\"cards\");\nENDPOINTS.forEach((ep, idx) => {\n  const card = document.createElement(\"section\");\n  card.className = \"card\";\n  card.innerHTML = `\n    <h2><span class=\"method\">POST</span> <span class=\"path\">${ep.path}</span> · ${ep.name}</h2>\n    <p class=\"desc\">${ep.desc}</p>\n    <p class=\"fields\">允许字段：${ep.fields}</p>\n    ${ep.fileField ? `<div class=\"row file\"><label>选择音频文件自动填入 ${ep.fileField}：<input type=\"file\" accept=\"audio/*\" id=\"file-${idx}\"></label></div>` : \"\"}\n    <textarea id=\"body-${idx}\" spellcheck=\"false\">${JSON.stringify(ep.body, null, 2)}</textarea>\n    <div class=\"row\"><button id=\"send-${idx}\">发送</button><span class=\"status\" id=\"status-${idx}\"></span></div>\n    <div id=\"result-${idx}\"></div>`;\n  cards.appendChild(card);\n\n  if (ep.fileField) {\n    card.querySelector(`#file-${idx}`).addEventListener(\"change\", async (e) => {\n      const file = e.target.files[0];\n      if (!file) return;\n      const b64 = await fileToBase64(file);\n      const ta = card.querySelector(`#body-${idx}`);\n      let obj = {};\n      try { obj = JSON.parse(ta.value || \"{}\"); } catch {}\n      obj[ep.fileField] = ep.fileArray ? [b64] : b64;\n      ta.value = JSON.stringify(obj, null, 2);\n    });\n  }\n\n  card.querySelector(`#send-${idx}`).addEventListener(\"click\", async () => {\n    const btn = card.querySelector(`#send-${idx}`);\n    const status = card.querySelector(`#status-${idx}`);\n    const result = card.querySelector(`#result-${idx}`);\n    const ta = card.querySelector(`#body-${idx}`);\n    let bodyText = ta.value.trim() || \"{}\";\n    try { JSON.parse(bodyText); } catch (err) {\n      status.textContent = \"正文不是合法 JSON：\" + err.message; return;\n    }\n    btn.disabled = true; status.textContent = \"请求中…\"; result.innerHTML = \"\";\n    const started = performance.now();\n    try {\n      const res = await fetch(ep.path, {\n        method: \"POST\",\n        headers: {\"Content-Type\": \"application/json\", \"X-API-Key\": keyInput.value.trim()},\n        body: bodyText,\n      });\n      const ms = Math.round(performance.now() - started);\n      const ctype = res.headers.get(\"Content-Type\") || \"\";\n      status.textContent = `HTTP ${res.status} · ${ms} ms · ${ctype}`;\n      if (res.ok && ctype.startsWith(\"audio/\")) {\n        const blob = await res.blob();\n        const url = URL.createObjectURL(blob);\n        result.innerHTML = `<audio controls autoplay src=\"${url}\"></audio>\n          <p><a href=\"${url}\" download=\"fish_tts.mp3\">下载音频</a>（${blob.size} 字节）</p>`;\n      } else {\n        const text = await res.text();\n        let shown = text;\n        try {\n          const obj = JSON.parse(text);\n          if (ep.timestamps && obj.audio_base64) {\n            const bin = atob(obj.audio_base64);\n            const bytes = new Uint8Array(bin.length);\n            for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);\n            const url = URL.createObjectURL(new Blob([bytes], {type: \"audio/mpeg\"}));\n            result.innerHTML = `<audio controls src=\"${url}\"></audio>`;\n            obj.audio_base64 = obj.audio_base64.slice(0, 60) + \"…（已省略，见上方播放器）\";\n          }\n          shown = JSON.stringify(obj, null, 2);\n        } catch {}\n        const pre = document.createElement(\"pre\");\n        pre.textContent = shown;\n        result.appendChild(pre);\n      }\n    } catch (err) {\n      status.textContent = \"请求失败：\" + err.message;\n    } finally {\n      btn.disabled = false;\n    }\n  });\n});\n</script>\n</body>\n</html>\n"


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
<p>本服务用官方 Python SDK（<code>fish-audio-sdk</code>）转发 Fish Audio。在线调试页：<a href="/docs">/docs</a>。</p><p>
所有接口都是 <strong>POST</strong>，参数全部放在 <strong>JSON 正文（body）</strong>里，
请求头带 <code>Content-Type: application/json</code> 和
<code>X-API-Key: 你的PROXY_API_KEY</code>（或 <code>Authorization: Bearer 你的PROXY_API_KEY</code>）。
传了未定义的参数会返回 400 并列出允许的参数名，不会静默忽略。</p>
<table>
<tr><th>接口</th><th>用途</th><th>返回</th></tr>
<tr><td><code>POST /fish/tts</code></td><td>语音合成</td><td>音频文件（mp3/wav/opus/pcm）</td></tr>
<tr><td><code>POST /fish/voices</code></td><td>音色列表 / 单个音色</td><td>JSON（精简字段）</td></tr>
<tr><td><code>POST /fish/models</code></td><td>同 /fish/voices（官方 API 里音色就是 model）</td><td>JSON（精简字段）</td></tr>
<tr><td><code>POST /fish/tts/stream</code></td><td>流式语音合成</td><td>音频流（chunked）</td></tr>
<tr><td><code>POST /fish/tts/timestamps</code></td><td>合成 + 逐词时间戳</td><td>JSON（audio_base64 + segments）</td></tr>
<tr><td><code>POST /fish/asr</code></td><td>语音转文字</td><td>JSON（text + segments）</td></tr>
<tr><td><code>POST /fish/voices/create</code></td><td>创建/克隆音色模型</td><td>JSON（精简音色）</td></tr>
<tr><td><code>POST /fish/account</code></td><td>余额与套餐</td><td>JSON</td></tr>
<tr><td><code>POST /fish/status</code></td><td>服务配置状态</td><td>JSON</td></tr>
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

<h2>4. 流式合成 POST /fish/tts/stream</h2>
<p>正文参数与 /fish/tts 完全相同，音频边生成边返回（chunked 传输），长文本首包更快。
curl 保存文件用法不变；前端可用 fetch 的 ReadableStream 边收边播。</p>
<pre><code>curl -N -X POST https://feixianghs.new.cd/fish/tts/stream \
  -H "Content-Type: application/json" -H "X-API-Key: 你的PROXY_API_KEY" \
  -d '{"text": "这是一段比较长的文本，流式返回。", "latency": "low"}' \
  --output out.mp3</code></pre>

<h2>5. 合成带时间戳 POST /fish/tts/timestamps</h2>
<p>正文参数与 /fish/tts 相同，返回 JSON：<code>format</code>、<code>duration</code>（秒）、
<code>segments</code>（逐词起止时间，适合做字幕/口型同步）、<code>audio_base64</code>。</p>
<pre><code>curl -X POST https://feixianghs.new.cd/fish/tts/timestamps \
  -H "Content-Type: application/json" -H "X-API-Key: 你的PROXY_API_KEY" \
  -d '{"text": "你好，世界"}'</code></pre>

<h2>6. 语音转文字 POST /fish/asr</h2>
<table>
<tr><th>正文参数</th><th>类型</th><th>必填</th><th>默认</th><th>说明</th></tr>
<tr><td><code>audio_base64</code></td><td>string</td><td>是</td><td>-</td><td>音频文件 base64（mp3/wav 等）</td></tr>
<tr><td><code>model</code></td><td>string</td><td>否</td><td>transcribe-2-pro</td><td>识别模型</td></tr>
<tr><td><code>language</code></td><td>string</td><td>否</td><td>自动检测</td><td>语言代码，如 zh、en</td></tr>
<tr><td><code>include_timestamps</code></td><td>bool</td><td>否</td><td>true</td><td>是否返回分段时间戳</td></tr>
<tr><td><code>diarize</code></td><td>bool/string</td><td>否</td><td>auto</td><td>说话人分离（Pro 模型），false 关闭</td></tr>
<tr><td><code>num_speakers</code> / <code>min_speakers</code> / <code>max_speakers</code></td><td>int</td><td>否</td><td>-</td><td>说话人数提示（Pro 模型）</td></tr>
<tr><td><code>tag_audio_events</code></td><td>bool</td><td>否</td><td>true</td><td>是否保留 [laughter] 等情绪标记（Pro 模型）</td></tr>
<tr><td><code>text_format</code></td><td>string</td><td>否</td><td>written</td><td>written / spoken，数字日期的写法</td></tr>
<tr><td><code>verbatim</code></td><td>bool</td><td>否</td><td>true</td><td>false 时去掉口头禅和重复</td></tr>
<tr><td><code>keyterms</code></td><td>string[]</td><td>否</td><td>-</td><td>专有名词表（最多 128 个），按给定拼写输出</td></tr>
</table>
<p>返回 JSON：<code>text</code>、<code>duration</code>、<code>language</code>、<code>language_code</code>、
<code>segments</code>、<code>speaker_turns</code>、<code>request_id</code>。</p>

<h2>7. 创建/克隆音色 POST /fish/voices/create</h2>
<table>
<tr><th>正文参数</th><th>类型</th><th>必填</th><th>默认</th><th>说明</th></tr>
<tr><td><code>title</code></td><td>string</td><td>是</td><td>-</td><td>音色名称</td></tr>
<tr><td><code>voices_base64</code></td><td>string[]</td><td>是</td><td>-</td><td>训练音频 base64 数组，建议干净语音</td></tr>
<tr><td><code>texts</code></td><td>string[]</td><td>否</td><td>-</td><td>每段训练音频对应的文本</td></tr>
<tr><td><code>description</code></td><td>string</td><td>否</td><td>-</td><td>音色描述</td></tr>
<tr><td><code>tags</code></td><td>string[]</td><td>否</td><td>-</td><td>标签</td></tr>
<tr><td><code>visibility</code></td><td>string</td><td>否</td><td>private</td><td>private / unlist（API 创建的音色不能公开）</td></tr>
<tr><td><code>train_mode</code></td><td>string</td><td>否</td><td>fast</td><td>训练模式，目前仅 fast</td></tr>
<tr><td><code>enhance_audio_quality</code></td><td>bool</td><td>否</td><td>true</td><td>是否增强音频质量</td></tr>
<tr><td><code>cover_image_base64</code></td><td>string</td><td>否</td><td>-</td><td>封面图 base64</td></tr>
</table>
<p>返回精简音色 JSON，其中的 <code>id</code> 之后可作 reference_id 使用；
也可用 /fish/voices 传 <code>{"self_only": true}</code> 查自己创建的音色。</p>

<h2>8. 余额与状态</h2>
<p><code>POST /fish/account</code>：正文可传 <code>{"check_free_credit": true}</code>，
返回 <code>credit</code> 余额、<code>has_free_credit</code> 和套餐 <code>package</code>（total/balance）。</p>
<p><code>POST /fish/status</code>：正文传 <code>{}</code>，返回配置状态、SDK 版本、默认模型、
预置音色名和接口列表（不含任何密钥，也不调用上游）。</p>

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
                "endpoints": ["/healthz", "/visits", "/docs", "/fish/docs", "POST /fish/tts", "POST /fish/tts/stream", "POST /fish/tts/timestamps", "POST /fish/asr", "POST /fish/voices", "POST /fish/voices/create", "POST /fish/models", "POST /fish/account", "POST /fish/status"],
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
        elif path in ("/docs", "/fish/playground"):
            self.send_bytes(200, "text/html; charset=utf-8", PLAYGROUND_HTML.encode("utf-8"))
        elif path in ("/fish/tts", "/fish/tts/stream", "/fish/tts/timestamps", "/fish/asr", "/fish/voices", "/fish/voices/create", "/fish/models", "/fish/account", "/fish/status"):
            self.send_json(405, {"error": "use POST, see /fish/docs"})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/fish/tts", "/fish/tts/stream", "/fish/tts/timestamps", "/fish/asr", "/fish/voices", "/fish/voices/create", "/fish/models", "/fish/account", "/fish/status"):
            self.send_json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length < 0 or length > 25 * 1024 * 1024:
            self.send_json(400, {"error": "JSON body too large (max 25 MB)"})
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
        routes = {
            "/fish/tts": fish_tts,
            "/fish/tts/timestamps": fish_tts_timestamps,
            "/fish/asr": fish_asr,
            "/fish/voices": fish_voices,
            "/fish/voices/create": fish_voice_create,
            "/fish/models": fish_voices,
            "/fish/account": fish_account,
            "/fish/status": fish_status,
        }
        if parsed.path == "/fish/tts/stream":
            self.stream_tts(params)
            return
        status, content_type, data = routes[parsed.path](params)
        self.send_bytes(status, content_type, data)

    def stream_tts(self, params):
        """Stream synthesized audio chunk by chunk (chunked transfer)."""
        prepared = prepare_tts(params)
        if len(prepared) == 3:
            status, content_type, data = prepared
            self.send_bytes(status, content_type, data)
            return
        kwargs, fmt = prepared
        try:
            chunks = iter(fish_client().tts.stream(**kwargs))
            first = next(chunks, b"")
        except ImportError:
            self.send_json(503, {"error": "fish-audio-sdk not installed on server"})
            return
        except Exception as exc:
            status, content_type, data = _tts_error(exc)
            self.send_bytes(status, content_type, data)
            return
        self.send_response(200)
        self.send_header("Content-Type", AUDIO_CONTENT_TYPES[fmt])
        self.send_header("Transfer-Encoding", "chunked")
        self.send_cors_headers()
        self.end_headers()
        try:
            for chunk in [first, *chunks]:
                if chunk:
                    self.wfile.write(f"{len(chunk):X}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass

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
