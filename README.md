# render-hello

Python standard library only, no dependencies. Also contains `fastapi_app.py`,
deployed as a separate Render service.

## Endpoints

- `GET /` — JSON hello message with the current UTC time.
- `GET /healthz` — `{"status": "ok"}`.
- `GET /visits` — Turso-backed counter (needs `TURSO_DATABASE_URL` / `TURSO_AUTH_TOKEN`).
- `GET|POST /fish/tts` — Fish Audio text-to-speech proxy. Returns audio bytes.
- `GET /fish/models` — Fish Audio voice model list proxy.

## Fish Audio proxy

Required environment variables (set in the Render dashboard, never in code):

- `FISH_AUDIO_API_KEY` — your Fish Audio API key.
- `PROXY_API_KEY` — a password you invent; callers must send it as the
  `X-API-Key` header, `Authorization: Bearer ...`, or `?key=...`.
  This stops strangers from spending your Fish Audio credits via the public domain.

Optional:

- `FISH_MODEL` — default model header, defaults to `s3-pro`
  (per-request `model` overrides it).
- `FISH_REFERENCE_ID` — default voice model id
  (per-request `reference_id` overrides it).

Examples:

```bash
# POST JSON
curl -X POST https://feixianghs.new.cd/fish/tts \
  -H "Content-Type: application/json" \
  -H "X-API-Key: YOUR_PROXY_API_KEY" \
  -d '{"text": "你好，世界", "reference_id": "VOICE_ID", "format": "mp3"}' \
  --output out.mp3

# GET (handy for a browser <audio> tag)
# https://feixianghs.new.cd/fish/tts?text=你好&key=YOUR_PROXY_API_KEY
```

TTS parameters: `text` (required, max 5000 chars), `reference_id`, `model`,
`format` (`mp3`/`wav`/`opus`/`pcm`), `mp3_bitrate`, `speed`, `volume`, `latency`.

Run locally:

```bash
PORT=10000 python main.py
```

Deploy on Render as a Python web service with start command `python main.py`.
