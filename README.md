# Personal Chatbot with Memory

A self-hosted chatbot powered by Claude (Anthropic) that maintains persistent conversation memory across sessions. Standard LLM APIs are stateless — this app solves that by storing history in **Redis** (with automatic JSON fallback) and replaying context on every turn.

---

## Architecture

```
┌─────────────────────────────────────────────────────────┐
│                       Browser (UI)                       │
│  ┌───────────────────────────────────────────────────┐  │
│  │  index.html  — Chat UI, token meter, Clear button │  │
│  │  session_id stored in localStorage (UUID)         │  │
│  └────────────────────┬──────────────────────────────┘  │
└───────────────────────│─────────────────────────────────┘
                        │ HTTP (JSON)
┌───────────────────────▼─────────────────────────────────┐
│               FastAPI Server  (main.py)                  │
│                                                          │
│  POST /chat              → send message, get reply       │
│  POST /memory/clear      → wipe session history          │
│  GET  /memory/stats/:id  → token count, backend info     │
│  GET  /memory/history/:id → full stored messages         │
└───────┬──────────────────────────┬───────────────────────┘
        │                          │
        ▼                          ▼
┌───────────────┐       ┌──────────────────────────────────┐
│  Anthropic    │       │     MemoryManager  (memory.py)   │
│  Claude API   │       │                                  │
│               │       │  1. get_messages(session_id)     │
│  Messages are │       │  2. add_message(role, content)   │
│  built from   │       │  3. _evict() — FIFO oldest-first │
│  stored       │◄──────│  4. Persist to Redis or JSON     │
│  history +    │       │                                  │
│  system prompt│       │  ┌──────────┐  ┌─────────────┐  │
└───────────────┘       │  │  Redis   │  │  JSON File  │  │
                        │  │(primary) │  │ (fallback)  │  │
                        │  └──────────┘  └─────────────┘  │
                        └──────────────────────────────────┘
```

### Memory flow (per turn)

```
User types message
        │
        ▼
 Append to storage ──► Eviction check
        │                    │
        │         total_tokens > MAX_CONTEXT_TOKENS?
        │                    │ yes → pop oldest message; repeat
        │                    │ no  → done
        ▼
 Build API payload: [stored messages] (role + content only)
        │
        ▼
 Claude API call (full conversation history as context)
        │
        ▼
 Append assistant reply to storage ──► Eviction check
        │
        ▼
 Return reply + stats to browser
```

### Context eviction (FIFO)

When the total estimated token count of stored messages exceeds `MAX_CONTEXT_TOKENS`:
- The **oldest message** is removed first (regardless of role).
- This repeats until the total is within budget.
- `MIN_MESSAGES_TO_KEEP` (default: 2) prevents the buffer from being emptied entirely.
- Token count is estimated at ~4 characters per token (no extra API call needed).

### Storage backends

| Backend | When used | Data location |
|---------|-----------|---------------|
| **Redis** | Redis reachable at `REDIS_URL` on startup | Key: `chat:<session_id>` |
| **JSON file** | Redis unavailable (auto-fallback) | `conversation_history.json` |

The active backend is shown in the UI badge (top-right, green = Redis, blue = JSON).

---

## Setup

### 1. Clone / enter the directory

```bash
cd personal-chatbot
```

### 2. Create and activate a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Set your API key

```bash
cp .env.example .env
# Open .env and replace "your-api-key-here" with your real key
```

Get your key from: https://console.anthropic.com/settings/keys

### 5. (Optional) Start Redis

Redis gives you persistence across server restarts and is free to install:

```bash
# macOS
brew install redis && brew services start redis

# Ubuntu / Debian
sudo apt install redis-server && sudo systemctl start redis

# Docker (no install required)
docker run -d -p 6379:6379 redis:alpine
```

If Redis is not running, the app automatically uses the JSON fallback — no configuration needed.

### 6. Run the server

```bash
uvicorn main:app --reload --port 8000
```

Open **http://localhost:8000** in your browser.

---

## Configuration

All settings live in `.env` (never committed):

| Variable | Default | Description |
|----------|---------|-------------|
| `ANTHROPIC_API_KEY` | *(required)* | Your Anthropic API key |
| `CLAUDE_MODEL` | `claude-sonnet-4-6` | Claude model to use |
| `MAX_REPLY_TOKENS` | `1024` | Max tokens in each assistant reply |
| `MAX_CONTEXT_TOKENS` | `4000` | Token budget for stored history before eviction |
| `MIN_MESSAGES_TO_KEEP` | `2` | Minimum messages to keep even when over budget |
| `REDIS_URL` | `redis://localhost:6379` | Redis connection string |
| `JSON_HISTORY_FILE` | `conversation_history.json` | JSON fallback file path |

---

## API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/` | Chat UI |
| `POST` | `/chat` | Send a message, receive a reply |
| `POST` | `/memory/clear` | Clear all messages for a session |
| `GET` | `/memory/stats/:id` | Token count, message count, backend |
| `GET` | `/memory/history/:id` | Full stored conversation |

### Example — POST /chat

```bash
curl -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"message": "What is 2+2?", "session_id": "my-session"}'
```

```json
{
  "reply": "2 + 2 equals 4.",
  "stats": {
    "message_count": 2,
    "total_tokens": 18,
    "token_limit": 4000,
    "backend": "redis"
  }
}
```

---

## Project structure

```
personal-chatbot/
├── main.py                    # FastAPI app + API routes
├── memory.py                  # MemoryManager (Redis/JSON + eviction)
├── templates/
│   └── index.html             # Chat UI (vanilla JS, no build step)
├── .env                       # Your secrets — gitignored
├── .env.example               # Template for new contributors
├── .gitignore                 # Excludes .env and conversation_history.json
├── requirements.txt           # Python dependencies
└── README.md                  # This file
```

---

## Security notes

- `.env` is in `.gitignore` — the API key is never committed.
- `conversation_history.json` is also gitignored (may contain personal data).
- Each browser tab gets its own `session_id` (UUID stored in `localStorage`); sessions are isolated.
- For production deployment, add authentication in front of the FastAPI app.
