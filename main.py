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
    reference_id = params.get("reference_id") or os.environ.get("FISH_REFERENCE_ID", "").strip()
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
                "endpoints": ["/healthz", "/visits", "/fish/tts", "/fish/models"],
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
        elif path == "/fish/tts":
            params = {key: values[0] for key, values in query.items()}
            self.handle_fish_tts(params, query)
        elif path == "/fish/models":
            if not self.check_fish_auth(query):
                return
            status, content_type, data = fish_models(parsed.query)
            self.send_bytes(status, content_type, data)
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/fish/tts":
            self.send_json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 1024 * 1024:
            self.send_json(400, {"error": "JSON body required (max 1 MB)"})
            return
        try:
            params = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self.send_json(400, {"error": "invalid JSON body"})
            return
        if not isinstance(params, dict):
            self.send_json(400, {"error": "JSON object body required"})
            return
        query = urllib.parse.parse_qs(parsed.query)
        self.handle_fish_tts(params, query)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def check_fish_auth(self, query):
        error = fish_config_error()
        if error:
            self.send_json(503, {"error": error})
            return False
        expected = os.environ["PROXY_API_KEY"].strip()
        provided = (
            self.headers.get("X-API-Key", "").strip()
            or self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            or (query.get("key") or [""])[0]
        )
        if not provided or not hmac.compare_digest(provided, expected):
            self.send_json(401, {"error": "invalid or missing proxy API key"})
            return False
        return True

    def handle_fish_tts(self, params, query):
        if not self.check_fish_auth(query):
            return
        status, content_type, data = fish_tts(params)
        self.send_bytes(status, content_type, data)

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
