# render-hello

Python standard library only, no dependencies. Also contains `fastapi_app.py`,
deployed as a separate Render service.

## Endpoints

- `GET /` — JSON hello message with the current UTC time.
- `GET /healthz` — `{"status": "ok"}`.
- `GET /visits` — Turso-backed counter (needs `TURSO_DATABASE_URL` / `TURSO_AUTH_TOKEN`).
- `GET /fish/docs` — Fish Audio proxy usage documentation (HTML, Chinese).
- `POST /fish/tts` — Fish Audio text-to-speech proxy. Returns audio bytes.
- `POST /fish/voices` — voice list (official `voices.list` filters: title, language, tags, self_only, sort_by, page_size, page_number) or single voice by `model_id`; response trimmed.
- `POST /fish/models` — same trimmed voice-model list (in the official API a voice is a model).

Full usage documentation: https://feixianghs.new.cd/fish/docs

## Fish Audio proxy

Backend uses the official Python SDK (`fish-audio-sdk`). All Fish endpoints are POST with header `X-API-Key: <PROXY_API_KEY>`
(or `Authorization: Bearer <PROXY_API_KEY>`).

Required environment variables (set in the Render dashboard, never in code):

- `FISH_AUDIO_API_KEY` — your Fish Audio API key.
- `PROXY_API_KEY` — a password you invent; callers must send it in the header.
  This stops strangers from spending your Fish Audio credits via the public domain.

Optional:

- `FISH_MODEL` — default model, defaults to `s3-pro` (per-request `model` overrides).
- `FISH_REFERENCE_ID` — default voice model id.
- `FISH_VOICES` — preset voice types as JSON, e.g.
  `{"female": "<reference_id>", "male": "<reference_id>"}`.
  Callers then pass `"voice": "female"` (or `"voice_type": "female"`).

Example:

```bash
curl -X POST https://feixianghs.new.cd/fish/tts \
  -H "Content-Type: application/json" \
  -H "X-API-Key: YOUR_PROXY_API_KEY" \
  -d '{"text": "你好，世界", "voice": "female", "format": "mp3"}' \
  --output out.mp3
```

TTS parameters: `text` (required, max 5000 chars), `voice` / `voice_type`
(preset name or voice model id), `reference_id`, `model`,
`format` (`mp3`/`wav`/`opus`/`pcm`), `mp3_bitrate`, `speed`, `volume`, `latency`.

Run locally:

```bash
PORT=10000 python main.py
```

Deploy on Render as a Python web service with start command `python main.py`.
Note: GitHub auto-deploy is not linked; trigger deploys manually.
