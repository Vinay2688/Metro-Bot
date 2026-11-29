# Metro-Bot

A chatbot for Cincinnati Metro buses. Ask it in plain English (typed or spoken) and it answers from live transit data: next buses, where a route goes, stops near you, service alerts, and door-to-door trips with transfers to any Cincinnati address or the UC campus.

![Metro-Bot](docs/screenshot.png)

## What it does

- **Live departures.** "Next bus at Government Square?" Uses Metro's real-time predictions, with delays shown.
- **Trip planning like a transit app.** "How do I get to 2607 Victory Parkway?" Walk, bus, at most one transfer, a time for every step, the next buses if you miss one, and live delay status. Several options are compared and near-duplicates are removed.
- **Addresses and areas.** Street addresses are geocoded; "UC campus" searches every stop around campus instead of a single one.
- **Route questions.** "Can I take the 17 and 31 to campus?" The planner filters trips to those routes.
- **Nearby stops and alerts.** Uses your browser location (optional) and Metro's service alerts feed.
- **Voice input.** Tap the mic, speak, review the text, send.

## How it works

```
Browser (static/index.html)
   |  POST /api/chat, /api/transcribe
FastAPI server (server.py)
   |
Bot (bot.py): LLM tool-calling loop, OpenAI-compatible API (Groq, gpt-oss-120b)
   |  MCP over stdio
MCP server (metro_server.py): 9 tools
   |
metro.py: GTFS schedule + GTFS-realtime feeds, journey planner, geocoding
```

**Tools exposed over MCP:** `get_next_buses`, `get_route_info`, `get_bus_locations`, `find_stops`, `get_departures_at_stop`, `find_nearby_stops`, `find_place`, `plan_journey`, `get_service_alerts`.

### Design decisions

- **MCP server as the data layer.** The bus logic is a standalone MCP server, so any MCP client can use it, not only this chat UI.
- **The model never writes trip details.** `plan_journey` returns finished, human-readable text and the bot passes it through. Early versions let the model rewrite trips and it invented times and routes. Passing tool text through removed that failure and cut a trip answer to roughly 2 to 3.5 seconds (one model call to pick the tool, no second call to rewrite).
- **Own journey planner.** Round-based earliest-arrival search over the GTFS schedule: access stops by walking radius, one optional transfer (with a walking transfer between nearby stops), then a Pareto filter on arrival time, transfers and walking so only options that are actually different are shown. Times after midnight are handled with service-day logic, and live delays are attached to the boarding buses.
- **Small prompt, pruned history, capped rounds.** Keeps latency and token use low on a free-tier model.
- **Safe rendering.** The page builds text with DOM nodes, never `innerHTML` for model output.

## Limitations

- Walking times are straight-line distance x 1.3 at about 4.8 km/h, not street routing.
- Transfers use scheduled times, not live ones. The answer says so.
- At most one transfer.
- Addresses come from the US Census geocoder: street addresses only, not businesses or intersections.
- No fares.
- The campus and medical campus are fixed center points (see `PLACES` in `metro.py`); `scratch/campus_stops.py` lists the stops each one covers.

## Privacy

- If you turn location on, your coordinates are sent with each message and shared with the AI provider (Groq). The app does not store them.
- Voice recordings are sent to the AI provider (Groq Whisper) to be turned into text. The app does not store them.
- Conversations are kept in server memory only, per session, and are dropped on restart.

## Run it locally

Requires Python 3.10+.

```powershell
git clone https://github.com/Vinay2688/Metro-Bot.git
cd Metro-Bot
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

1. Create a `.env` file in the project folder:
   ```
   GROQ_API_KEY=your_key_here
   ```
   Optional: `MODEL` (default `openai/gpt-oss-120b`), `STT_MODEL` (default `whisper-large-v3-turbo`), `REASONING_EFFORT`.
2. Download the Metro schedule data into `gtfs/`:
   ```powershell
   python get_gtfs.py
   ```
3. Start the web app:
   ```powershell
   python -m uvicorn server:app --port 8000
   ```
   Open http://127.0.0.1:8000. The bot starts the MCP server itself.

Terminal version: `python chat.py` (use `/loc 39.1015 -84.5108` to test with a location).

The mic and location need `http://localhost` or HTTPS.

## Project layout

| File | Purpose |
| --- | --- |
| `metro.py` | GTFS loading, live feeds, journey planner, place lookup, formatting |
| `metro_server.py` | MCP server exposing the tools |
| `bot.py` | LLM tool-calling loop, speech-to-text |
| `server.py` | FastAPI app (`/api/chat`, `/api/transcribe`) |
| `chat.py` | Terminal client |
| `static/index.html` | Chat UI |
| `feed.py`, `get_gtfs.py` | Realtime feed fetching, schedule download |

## Data

Cincinnati Metro (SORTA) GTFS static schedule and GTFS-realtime feeds. Address lookup: US Census Geocoder.

## Roadmap

- Deploy behind HTTPS
- Evaluation set of fixed questions to track answer accuracy
- Model fallback when the free-tier limit is hit
- Hands-free voice mode