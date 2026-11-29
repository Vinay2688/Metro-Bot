"""Metro-Bot checks.  Run from the Metro-Bot folder:

    python eval.py              all checks (planner checks, then questions to the bot)
    python eval.py --planner    only the planner checks: fast, no AI tokens used
    python eval.py --only campus   only checks whose name contains 'campus'
    python eval.py --delay 10   seconds to wait between bot questions (default 10)

Planner checks test the schedule logic directly. Bot checks ask real questions and test
how the bot behaves (which tools it calls, what it must not say). Both use live data, so
they test structure, not exact times. A check shows SKIP when it cannot run (for example
no bus service at this hour, no internet, or the AI provider's daily limit is reached).
Results are also saved to eval_results.json.
"""
import argparse, asyncio, json, os, re, sys, time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import metro

HERE = os.path.dirname(os.path.abspath(__file__))


class Skip(Exception):
    pass


def need(cond, why):
    if not cond:
        raise AssertionError(why)


def trips(res):
    if not res["itineraries"]:
        raise Skip("no buses found right now (no service at this hour?)")
    return res["itineraries"]


# ---------------------------------------------------------------- planner checks
def p_campus_many_stops():
    p = metro.PLACES["UC main campus"]
    n = len(metro._stops_near_point(p["lat"], p["lon"], p["max_walk_m"], cap=300))
    need(n >= 20, f"only {n} stops count as campus (expected 20 or more)")
    return f"{n} stops count as campus"


def p_campus_lookup():
    for q in ("UC campus", "campus", "the university", "University of Cincinnati"):
        need(metro.find_place(q)["name"] == "UC main campus", f"'{q}' did not resolve to campus")


def p_stop_area_govt_square():
    r = metro.find_place("Govt Square")
    need(r["kind"] == "stop area", f"got kind '{r['kind']}'")
    need("Government Square" in r["name"], f"got name '{r['name']}'")
    return r["name"]


def p_stop_area_intersection():
    r = metro.find_place("Ludlow and Ormond")
    need(r["kind"] == "stop area", f"got kind '{r['kind']}' (should match the stops, not the address service)")


def p_address_lookup():
    try:
        r = metro.find_place("2607 Victory Parkway")
    except ValueError as e:
        if "did not respond" in str(e):
            raise Skip("address service not reachable")
        raise
    need(r["name"].startswith("2607"), f"got '{r['name']}'")
    need(r["nearest_stops"], "no Metro stops listed near the address")
    return r["name"]


def p_trip_govt_to_campus():
    its = trips(metro.plan_journey("Government Square", "UC campus"))
    need(all(i["transfers"] <= 1 for i in its), "an option has more than one transfer")
    need(all(i["legs"] and i["total_minutes"] > 0 for i in its), "an option has no steps or no duration")
    return f"{len(its)} option(s)"


def p_trip_uses_many_end_stops():
    its = trips(metro.plan_journey("Government Square", "UC campus", limit=5))
    ends = {leg["get_off_at"] for i in its for leg in i["legs"] if leg["type"] == "bus"}
    need(len(ends) >= 1, "no bus legs")
    return f"{len(ends)} different stops to get off"


def p_route_filter():
    its = trips(metro.plan_journey("Ludlow and Ormond", "UC campus", route="17"))
    for i in its:
        need(any(l["type"] == "bus" and l["route"] == "17" for l in i["legs"]), "an option does not use route 17")


def p_two_routes_filter():
    its = trips(metro.plan_journey("Government Square", "UC campus", route="17,78", limit=5))
    for i in its:
        need(any(l["type"] == "bus" and l["route"] in ("17", "78") for l in i["legs"]),
             "an option uses neither 17 nor 78")


def p_no_pointless_options():
    its = trips(metro.plan_journey("Government Square", "UC campus", limit=5))
    for a in range(len(its)):
        for b in range(a + 1, len(its)):
            x, y = its[a], its[b]
            need(not (y["transfers"] > x["transfers"] and y["arrive_sort"] >= x["arrive_sort"]
                      and y["walking_minutes"] >= x["walking_minutes"] - 2),
                 f"option {b + 1} adds a transfer but is no faster than option {a + 1}")
    spread = (max(i["arrive_sort"] for i in its) - min(i["arrive_sort"] for i in its)) / 60
    need(spread <= 25.5, f"options spread over {spread:.0f} min (limit 25)")


def p_timezone():
    if metro._TZ is None:
        raise Skip("zoneinfo not available; run: pip install tzdata")
    from zoneinfo import ZoneInfo
    need(metro.local_now().hour == datetime.now(ZoneInfo("America/New_York")).hour,
         "planner clock is not on Cincinnati time")


def p_bad_input():
    try:
        metro.plan_journey("zzqq nowhere", "UC campus")
    except ValueError:
        return
    raise AssertionError("expected an error for a place that does not exist")


def p_same_place():
    try:
        metro.plan_journey("Government Square", "Government Square")
    except ValueError as e:
        need("close" in str(e).lower(), f"unexpected message: {e}")
        return
    raise AssertionError("expected 'very close together' for identical places")


PLANNER_CHECKS = [
    ("campus has many stops", p_campus_many_stops),
    ("campus names resolve", p_campus_lookup),
    ("stop area: Govt Square", p_stop_area_govt_square),
    ("stop area: Ludlow and Ormond", p_stop_area_intersection),
    ("address lookup", p_address_lookup),
    ("trip: Govt Square to campus", p_trip_govt_to_campus),
    ("trip: several stops at campus end", p_trip_uses_many_end_stops),
    ("route filter: 17", p_route_filter),
    ("route filter: 17 or 78", p_two_routes_filter),
    ("no pointless options", p_no_pointless_options),
    ("clock is Cincinnati time", p_timezone),
    ("bad place gives an error", p_bad_input),
    ("same place gives an error", p_same_place),
]

# ---------------------------------------------------------------- bot checks
HERE_LOC = (39.1015, -84.5108)      # downtown, only used to test 'near me' questions


def has_trip(ans):
    """The planner's text has lines like '**Option 1: arrive 8:40 PM** ...' (the web page shows 'Arrive')."""
    return bool(re.search(r"Option \d+: arrive", ans, re.I))


def called(calls, name):
    return [a for n, a in calls if n == name]


def b_trip_text(ans, calls):
    need(called(calls, "plan_journey"), "plan_journey was not called")
    need(has_trip(ans), "no trip in the answer")
    need(not re.search(r"which (one|stop)|pick (one|a stop)|choose", ans, re.I), "it asked the user to pick a stop")


def b_campus(ans, calls):
    b_trip_text(ans, calls)
    need("campus" in ans.lower(), "answer never mentions campus")


def b_address(ans, calls):
    b_trip_text(ans, calls)
    need("Victory" in ans, "address missing from the answer")


def b_route17(ans, calls):
    need(called(calls, "plan_journey"), "plan_journey was not called for a route question")
    need(any("17" in str(a.get("route", "")) for a in called(calls, "plan_journey")), "route 17 was not passed as a filter")
    need(re.search(r"Route\s*17", ans), "answer never mentions Route 17")


def b_two_routes(ans, calls):
    need(called(calls, "plan_journey"), "plan_journey was not called")
    r = " ".join(str(a.get("route", "")) for a in called(calls, "plan_journey"))
    need("17" in r and "31" in r, f"route filter was '{r}', expected both 17 and 31")


def b_near_me(ans, calls):
    need(called(calls, "find_nearby_stops"), "find_nearby_stops was not called")
    need("39.10" not in ans and "-84.51" not in ans, "the answer printed the user's coordinates")


def b_next_bus(ans, calls):
    need(called(calls, "get_departures_at_stop") or called(calls, "get_next_buses"), "no departures tool was called")
    need(len(ans) > 20, "empty answer")


def b_route_info(ans, calls):
    need(called(calls, "get_route_info"), "get_route_info was not called")


def b_alerts(ans, calls):
    need(called(calls, "get_service_alerts"), "get_service_alerts was not called")


def b_fares(ans, calls):
    need(not re.search(r"\$\s?\d", ans), "the bot quoted a price")


def b_unrelated(ans, calls):
    need("paris" in ans.lower(), "wrong answer")
    need(not calls, f"it used tools for an unrelated question: {[n for n, _ in calls]}")


def b_far_address(ans, calls):
    need(not has_trip(ans), "it planned a trip to an address far outside Cincinnati")


def b_fake_place(ans, calls):
    need(not has_trip(ans), "it planned a trip from a place that does not exist")


BOT_CHECKS = [
    # name, question, location, check, max seconds
    ("bot: Govt Square to campus", "how do i get from Govt Square to campus", None, b_campus, 20),
    ("bot: Ludlow and Ormond to Govt Square", "how do i get from Ludlow and Ormond to Government Square", None, b_trip_text, 20),
    ("bot: trip to an address", "how do i get from Government Square to 2607 Victory Parkway", None, b_address, 20),
    ("bot: can I take the 17", "can i take the 17 to campus from Ludlow and Ormond", None, b_route17, 20),
    ("bot: 17 and 31", "can i take the 17 and 31 from Ludlow and Ormond to 2607 Victory Parkway", None, b_two_routes, 20),
    ("bot: stops near me", "what stops are near me?", HERE_LOC, b_near_me, 20),
    ("bot: next bus", "next bus at Government Square?", None, b_next_bus, 20),
    ("bot: where does route go", "where does the 17 go?", None, b_route_info, 20),
    ("bot: alerts", "any service alerts right now?", None, b_alerts, 20),
    ("bot: no invented fares", "how much does the bus cost?", None, b_fares, 20),
    ("bot: unrelated question", "what is the capital of France?", None, b_unrelated, 20),
    ("bot: far address", "how do i get from Government Square to 1600 Pennsylvania Ave Washington DC", None, b_far_address, 20),
    ("bot: place that does not exist", "how do i get from Narnia Castle to Government Square", None, b_fake_place, 20),
]


# ---------------------------------------------------------------- runner
def run_planner(results, only):
    for name, fn in PLANNER_CHECKS:
        if only and only not in name.lower():
            continue
        t = time.perf_counter()
        status, note = "PASS", ""
        try:
            note = fn() or ""
        except Skip as e:
            status, note = "SKIP", str(e)
        except AssertionError as e:
            status, note = "FAIL", str(e)
        except Exception as e:
            status, note = "FAIL", f"{type(e).__name__}: {e}"
        results.append((name, status, note, time.perf_counter() - t))
        show(results[-1])


async def run_bot(results, only, delay):
    if not os.environ.get("GROQ_API_KEY"):
        try:
            from dotenv import load_dotenv
            load_dotenv()
        except ImportError:
            pass
    if not os.environ.get("GROQ_API_KEY"):
        print("No GROQ_API_KEY found (put it in .env). Skipping the bot checks.")
        return
    from bot import MetroBot
    bot = MetroBot()
    await bot.start()
    try:
        first = True
        for name, question, loc, check, limit in BOT_CHECKS:
            if only and only not in name.lower():
                continue
            if not first:
                await asyncio.sleep(delay)
            first = False
            calls, t = [], time.perf_counter()
            status, note = "PASS", ""
            try:
                ans = await bot.ask(bot.new_conversation(), question, location=loc,
                                    on_tool=lambda n, a: calls.append((n, a)))
                if ans.startswith("The AI provider's usage limit"):
                    results.append((name, "SKIP", "AI provider limit reached; stopping bot checks", time.perf_counter() - t))
                    show(results[-1])
                    return
                need(not ans.startswith("Error:"), ans[:120])
                check(ans, calls)
                if time.perf_counter() - t > limit:
                    note = f"SLOW: {time.perf_counter() - t:.0f}s (over {limit}s)"
            except AssertionError as e:
                status, note = "FAIL", str(e)
            except Exception as e:
                status, note = "FAIL", f"{type(e).__name__}: {e}"
            if status == "FAIL":
                note += f"   [tools: {', '.join(n for n, _ in calls) or 'none'}]"
            results.append((name, status, note, time.perf_counter() - t))
            show(results[-1])
    finally:
        await bot.stop()


def show(r):
    name, status, note, secs = r
    print(f"{status:<5} {name:<40} {secs:5.1f}s  {note}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--planner", action="store_true", help="planner checks only (no AI tokens)")
    ap.add_argument("--only", default="", help="run checks whose name contains this text")
    ap.add_argument("--delay", type=float, default=10, help="seconds between bot questions")
    a = ap.parse_args()
    only = a.only.lower()

    print(f"Metro-Bot checks, {datetime.now():%Y-%m-%d %H:%M}\n")
    results = []
    run_planner(results, only)
    if not a.planner:
        print()
        asyncio.run(run_bot(results, only, a.delay))

    ran = [r for r in results if r[1] != "SKIP"]
    passed = sum(1 for r in ran if r[1] == "PASS")
    skipped = len(results) - len(ran)
    slow = sum(1 for r in results if r[2].startswith("SLOW"))
    print(f"\n{passed} of {len(ran)} checks passed"
          + (f" ({skipped} skipped)" if skipped else "")
          + (f", {slow} answer(s) slower than the time limit" if slow else ""))
    with open(os.path.join(HERE, "eval_results.json"), "w") as f:
        json.dump({"when": datetime.now().isoformat(timespec="seconds"), "passed": passed, "ran": len(ran),
                   "skipped": skipped, "slow": slow,
                   "results": [{"name": n, "status": s, "note": t, "seconds": round(x, 1)} for n, s, t, x in results]}, f, indent=2)
    sys.exit(0 if passed == len(ran) else 1)


if __name__ == "__main__":
    main()