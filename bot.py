import asyncio, json, os, sys, time
from contextlib import AsyncExitStack
from datetime import datetime
try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("America/New_York")
except Exception:
    _TZ = None
from dotenv import load_dotenv
from openai import OpenAI, OpenAIError, RateLimitError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

load_dotenv()
HERE = os.path.dirname(os.path.abspath(__file__))
MODEL = os.environ.get("MODEL", "openai/gpt-oss-120b")   # override in .env to switch models
MAX_ROUNDS = 6          # model calls per question
MAX_SECONDS = 75        # give up on a question after this long


def _log(msg):
    print(f"[timing] {msg}", file=sys.stderr, flush=True)


SYSTEM = (
    "You are Metro-Bot, a bus assistant for University of Cincinnati students, using "
    "live Cincinnati Metro data. "
    "RULES: State only facts that come from tool results. Never guess times, routes, "
    "fares, walking times or directions. Never use compass words (north, south, inbound, "
    "outbound); describe direction by the bus's destination. Never print the user's "
    "coordinates. Call tools fresh for every question about times or positions. "
    "Request independent lookups in the same step. Check at most 4 stops. "
    "STOPS: use find_stops(name), then get_departures_at_stop(stop_id). The UC campus "
    "stop (Jefferson Ave & University Ave) uses get_next_buses. When the user's "
    "location is available, use find_nearby_stops. Use limit 5 and show 3 departures. "
    "Say which stop each result is for, and mention a different corner or a streetcar stop. "
    "PLACES: never say a place is not in Metro's stop list without calling find_stops first. "
    "Treat a stop as the user's destination only if its name clearly matches the place "
    "they named; if it merely shares a word (a street named Mason vs the city of Mason), "
    "say so and ask what they mean. When find_stops returns exactly one plausible stop for what they named, use it and say which stop you used instead of asking; ask only when several differ. Street addresses and areas like the UC campus are handled by find_place; you cannot look up businesses or cities. "
    "ROUTES: for where a route goes, call get_route_info and copy the destinations "
    "exactly, one line per direction. For where buses are now, call get_bus_locations "
    "and say 'near' a stop. "
    "TRIPS: call plan_journey with origin and destination, each a stop_id from find_stops "
    "or 'latitude,longitude' (use the user's location when they say from here or give no "
    "start). For a street address, the UC campus, the university, or the medical campus, "
    "first call find_place, then plan_journey with destination = its point, destination_name "
    "= its name and max_walk_m = its max_walk_m. Never use a single stop to stand for campus. "
    "If the user gives an address as the start, do the same with origin and origin_name. "
    "Use plan_journey for ANY question about getting to a place or whether a route goes "
    "there ('can I take the 17 to campus', 'does the 19 reach X'), and pass route when they "
    "name one, or several as '17,31'. Never conclude that a route does not reach a place "
    "from departure lists, route destinations or bus positions. "
    "Its result is shown to the user directly, so do not rewrite it. "
    "ALERTS: call get_service_alerts; do not claim a stop or route has no alerts unless you "
    "called it for that route. "
    "Do not state fares or transfer rules; say you don't have them. No citation markers. "
    "Plain text, no tables or HTML, brief. Unrelated questions: answer normally without tools."
)


class MetroBot:
    def __init__(self):
        self.client = OpenAI(api_key=os.environ["GROQ_API_KEY"],
                             base_url="https://api.groq.com/openai/v1",
                             max_retries=int(os.environ.get("LLM_MAX_RETRIES", "2")))
        self._stack = AsyncExitStack()
        self.session = None
        self.tools = []
        effort = os.environ.get("REASONING_EFFORT")      # optional: low / medium / high
        self.extra = {"extra_body": {"reasoning_effort": effort}} if effort else {}

    async def transcribe(self, data, content_type="audio/webm"):
        """Speech to text with Groq's Whisper (works in every browser, unlike built-in dictation)."""
        base = (content_type or "audio/webm").split(";")[0].strip().lower()
        ext = ("mp4" if "mp4" in base else "ogg" if "ogg" in base else "wav" if "wav" in base
               else "m4a" if "m4a" in base or "aac" in base else "webm")
        model = os.environ.get("STT_MODEL", "whisper-large-v3-turbo")
        res = await asyncio.to_thread(
            self.client.audio.transcriptions.create,
            model=model, file=(f"speech.{ext}", data, base), language="en", temperature=0,
            prompt="Cincinnati Metro bus question. Stops, routes, Ludlow Avenue, Clifton, "
                   "Jefferson Avenue, Victory Parkway, Government Square, Route 17.")
        return (getattr(res, "text", "") or "").strip()

    async def start(self):
        """Launch the MCP server and load its tools. Returns the tool names."""
        params = StdioServerParameters(command=sys.executable,
                                       args=[os.path.join(HERE, "metro_server.py")])
        read, write = await self._stack.enter_async_context(stdio_client(params))
        self.session = await self._stack.enter_async_context(ClientSession(read, write))
        await self.session.initialize()
        mcp_tools = (await self.session.list_tools()).tools
        self.tools = [{
            "type": "function",
            "function": {"name": t.name, "description": t.description,
                         "parameters": t.input_schema},
        } for t in mcp_tools]
        return [t.name for t in mcp_tools]

    async def stop(self):
        await self._stack.aclose()

    def new_conversation(self):
        return [{"role": "system", "content": SYSTEM}]

    async def ask(self, messages, user_text, location=None, on_tool=None):
        """Answer one user message. `messages` is the conversation so far (updated in place).
        location: optional (latitude, longitude), used only for this call."""
        t_start = time.perf_counter()
        extra = f" The current local time is {datetime.now(_TZ).strftime('%A %I:%M %p')}."
        if location:
            extra += (f" The user chose to share their approximate location for this "
                      f"request: latitude {location[0]:.5f}, longitude {location[1]:.5f}.")
        else:
            extra += (" The user has not shared their location; if they ask about "
                      "nearby stops, ask them to share it or name a street.")
        messages[0]["content"] = SYSTEM + extra

        # Drop old tool traffic: it is stale and costs tokens on every round.
        kept = [m for m in messages[1:]
                if m["role"] in ("user", "assistant")
                and not m.get("tool_calls") and m.get("content")][-6:]
        while kept and kept[0]["role"] == "assistant":
            kept.pop(0)
        messages[1:] = kept

        checkpoint = len(messages)
        messages.append({"role": "user", "content": user_text})
        try:
            for n in range(1, MAX_ROUNDS + 1):
                if time.perf_counter() - t_start > MAX_SECONDS:
                    break
                t = time.perf_counter()
                resp = await asyncio.to_thread(
                    self.client.chat.completions.create,
                    model=MODEL, messages=messages, tools=self.tools, **self.extra)
                used = resp.usage.total_tokens if resp.usage else "?"
                _log(f"round {n}: model {time.perf_counter() - t:.1f}s, {used} tokens")
                msg = resp.choices[0].message
                if not msg.tool_calls:
                    messages.append({"role": "assistant", "content": msg.content})
                    return msg.content or ""
                messages.append({
                    "role": "assistant", "content": msg.content,
                    "tool_calls": [{"id": tc.id, "type": "function",
                                    "function": {"name": tc.function.name,
                                                 "arguments": tc.function.arguments}}
                                   for tc in msg.tool_calls],
                })
                journey_text = None
                for tc in msg.tool_calls:
                    try:
                        args = json.loads(tc.function.arguments or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    if on_tool:
                        on_tool(tc.function.name, args)
                    t = time.perf_counter()
                    result = await self.session.call_tool(tc.function.name, args)
                    _log(f"  tool {tc.function.name}: {time.perf_counter() - t:.1f}s")
                    text = "\n".join(b.text for b in result.content if hasattr(b, "text"))
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": text})
                    if tc.function.name == "plan_journey" and not getattr(result, "is_error", False):
                        try:
                            journey_text = json.loads(text).get("text") or journey_text
                        except (json.JSONDecodeError, AttributeError):
                            pass
                if journey_text:
                    # The tool already wrote the finished itinerary: skip the slow
                    # extra model call that would only copy it out again.
                    messages.append({"role": "assistant", "content": journey_text})
                    return journey_text
            del messages[checkpoint:]
            return ("Sorry, that is taking too long. Try asking in a simpler way, "
                    "or name the exact stops.")
        except RateLimitError as e:
            _log(f"rate limit: {str(e)[:300]}")
            del messages[checkpoint:]
            return ("The AI provider's usage limit has been reached for now. "
                    "Please try again in a few minutes.")
        except OpenAIError as e:
            del messages[checkpoint:]
            return f"Error: {e}"
        finally:
            _log(f"total {time.perf_counter() - t_start:.1f}s")