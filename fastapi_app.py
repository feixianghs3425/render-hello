from datetime import datetime, timezone

from fastapi import FastAPI
from pydantic import BaseModel

app = FastAPI(title="FastAPI Demo on Render")


@app.get("/")
def read_root():
    return {
        "message": "Hello from FastAPI on Render!",
        "framework": "fastapi",
        "platform": "render",
        "time_utc": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


@app.get("/items/{item_id}")
def read_item(item_id: int, q: str | None = None):
    return {"item_id": item_id, "q": q}


class Echo(BaseModel):
    text: str
    repeat: int = 1


@app.post("/echo")
def echo(payload: Echo):
    return {"result": payload.text * max(1, min(payload.repeat, 10))}
