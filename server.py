import asyncio, os
from contextlib import asynccontextmanager
from typing import Optional
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from bot import MetroBot

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_SESSIONS = 200

bot = MetroBot()
sessions = {}   # session_id -> {"messages": [...], "lock": asyncio.Lock()}

@asynccontextmanager
async def lifespan(app):
    await bot.start()      # launches metro_server.py once, when the web server boots
    yield
    await bot.stop()       # shuts it down when the web server stops

app = FastAPI(lifespan=lifespan)

class ChatIn(BaseModel):
    session_id: str = Field(min_length=8, max_length=64)
    message: str = Field(min_length=1, max_length=500)
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)

@app.get("/")
async def index():
    return FileResponse(os.path.join(HERE, "static", "index.html"))

@app.post("/api/chat")
async def chat(body: ChatIn):
    s = sessions.get(body.session_id)
    if s is None:
        if len(sessions) >= MAX_SESSIONS:
            sessions.pop(next(iter(sessions)))      # drop the oldest conversation
        s = sessions[body.session_id] = {
            "messages": bot.new_conversation(),
            "lock": asyncio.Lock(),
        }
    loc = None
    if body.latitude is not None and body.longitude is not None:
        loc = (body.latitude, body.longitude)
    async with s["lock"]:        # one question at a time per conversation
        answer = await bot.ask(s["messages"], body.message, location=loc)
    return {"answer": answer}


@app.post("/api/transcribe")
async def transcribe(request: Request):
    """Raw audio in the request body (recorded by the page); returns the spoken text."""
    ctype = request.headers.get("content-type", "audio/webm")
    if not ctype.split(";")[0].strip().lower().startswith(("audio/", "video/webm")):
        raise HTTPException(status_code=415, detail="Send audio.")
    data = await request.body()
    if len(data) < 800:
        return {"text": ""}
    if len(data) > 4_000_000:
        raise HTTPException(status_code=413, detail="Recording too long.")
    try:
        text = await bot.transcribe(data, ctype)
    except Exception as e:
        print(f"[stt] failed: {type(e).__name__}: {str(e)[:200]}", flush=True)
        raise HTTPException(status_code=502, detail="Could not transcribe that.")
    return {"text": text[:500]}