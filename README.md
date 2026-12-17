# render-hello

The simplest possible Render web service: Python standard library only, no dependencies.

- `GET /` returns a JSON hello message with the current UTC time.
- `GET /healthz` returns `{"status": "ok"}`.

Run locally:

```bash
PORT=10000 python main.py
```

Deploy on Render as a Python web service with start command `python main.py`.
