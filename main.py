import asyncio
import json
import logging
import os
import time

import anthropic
from anthropic import AsyncAnthropic
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from memory import DAILY_BUDGET_TOKENS, MemoryManager

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(levelname)s  %(name)s  %(message)s")
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# App + rate limiter
# ---------------------------------------------------------------------------

limiter = Limiter(key_func=get_remote_address)
app = FastAPI(title="Personal Chatbot with Memory")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

templates = Jinja2Templates(directory="templates")

_api_key = os.getenv("ANTHROPIC_API_KEY")
if not _api_key:
    raise RuntimeError("ANTHROPIC_API_KEY is not set. Add it to your .env file.")

claude  = AsyncAnthropic(api_key=_api_key)
memory  = MemoryManager()

MODEL            = os.getenv("CLAUDE_MODEL",    "claude-sonnet-4-6")
MAX_REPLY_TOKENS = int(os.getenv("MAX_REPLY_TOKENS", "1024"))
MAX_RETRIES      = 3
RETRY_BASE_DELAY = 1.5

SYSTEM_PROMPT = (
    "You are a helpful, friendly personal assistant. "
    "You have access to the full conversation history provided in each request. "
    "Reference past topics naturally when relevant — the user appreciates continuity."
)

_RETRYABLE = (anthropic.APIConnectionError, anthropic.APITimeoutError)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    message:    str
    session_id: str

class ClearRequest(BaseModel):
    session_id: str

class TitleRequest(BaseModel):
    title: str


# ---------------------------------------------------------------------------
# Routes — UI
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")


@app.get("/health")
async def health():
    redis_ok = False
    if memory.redis_client:
        try:
            memory.redis_client.ping()
            redis_ok = True
        except Exception:
            pass
    return {"status": "ok", "backend": memory.backend, "redis": redis_ok,
            "model": MODEL, "ts": time.time()}


# ---------------------------------------------------------------------------
# Routes — Session management
# ---------------------------------------------------------------------------

@app.get("/sessions")
async def list_sessions():
    return {"sessions": memory.get_all_sessions()}


@app.post("/sessions/new")
async def new_session():
    sid = memory.new_session()
    return {"session_id": sid}


@app.delete("/sessions/{session_id}")
async def delete_session(session_id: str):
    memory.delete_session(session_id)
    return {"status": "deleted"}


@app.patch("/sessions/{session_id}/title")
async def rename_session(session_id: str, body: TitleRequest):
    memory.set_session_title(session_id, body.title)
    return {"status": "updated"}


# ---------------------------------------------------------------------------
# Routes — Chat
# ---------------------------------------------------------------------------

@app.post("/chat")
@limiter.limit("20/minute")
async def chat(request: Request, req: ChatRequest):
    if not req.message.strip():
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    client_ip = request.client.host
    within_budget, _ = memory.check_budget(client_ip)
    if not within_budget:
        raise HTTPException(
            status_code=429,
            detail=f"Daily token budget of {DAILY_BUDGET_TOKENS:,} reached. Try again tomorrow.",
        )

    async def generate():
        # Create or touch session metadata
        memory.ensure_session(req.session_id, req.message)

        memory.add_message(req.session_id, "user", req.message)
        stored      = memory.get_messages(req.session_id)
        api_messages = [{"role": m["role"], "content": m["content"]} for m in stored]

        full_reply    = ""
        input_tokens  = 0
        output_tokens = 0
        last_exc: Exception | None = None

        for attempt in range(MAX_RETRIES):
            full_reply = ""
            try:
                async with claude.messages.stream(
                    model=MODEL,
                    max_tokens=MAX_REPLY_TOKENS,
                    system=SYSTEM_PROMPT,
                    messages=api_messages,
                ) as stream:
                    async for text in stream.text_stream:
                        full_reply += text
                        yield f"data: {json.dumps({'token': text})}\n\n"

                    final_msg     = await stream.get_final_message()
                    input_tokens  = final_msg.usage.input_tokens
                    output_tokens = final_msg.usage.output_tokens

                last_exc = None
                break

            except _RETRYABLE as exc:
                last_exc = exc
                logger.warning("Transient error (attempt %d/%d): %s", attempt + 1, MAX_RETRIES, exc)
                if attempt < MAX_RETRIES - 1:
                    await asyncio.sleep(RETRY_BASE_DELAY * (2 ** attempt))

            except anthropic.APIError as exc:
                logger.error("API error: %s", exc)
                yield f"data: {json.dumps({'error': str(exc)})}\n\n"
                return

        if last_exc is not None:
            logger.error("All retries exhausted: %s", last_exc)
            yield f"data: {json.dumps({'error': 'Service temporarily unavailable. Please try again.'})}\n\n"
            return

        memory.add_message(req.session_id, "assistant", full_reply, actual_tokens=output_tokens)
        memory.add_budget_usage(client_ip, input_tokens + output_tokens)

        # Auto-set title from first user message (only once)
        meta = memory.get_session_meta(req.session_id)
        session_title = meta.get("title", "New Chat") if meta else "New Chat"

        stats = memory.stats(req.session_id)
        stats["tokens_used_today"] = memory.get_budget_usage(client_ip)
        stats["daily_budget"]      = DAILY_BUDGET_TOKENS
        stats["call_tokens"]       = {"input": input_tokens, "output": output_tokens}
        stats["session_title"]     = session_title

        yield f"data: {json.dumps({'done': True, 'stats': stats})}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# Routes — Memory
# ---------------------------------------------------------------------------

@app.post("/memory/clear")
async def clear_memory(req: ClearRequest):
    memory.clear_messages(req.session_id)
    return {"status": "cleared"}


@app.get("/memory/stats/{session_id}")
async def get_stats(session_id: str):
    return memory.stats(session_id)


@app.get("/memory/history/{session_id}")
async def get_history(session_id: str):
    messages = memory.get_messages(session_id)
    return {"messages": messages, "count": len(messages)}
