import csv
import math
import os
import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta

from feed import fetch

try:                                   # Metro runs on Cincinnati time, wherever this server is
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("America/New_York")
except Exception:                      # on Windows: pip install tzdata
    _TZ = None


def local_now():
    return datetime.now(_TZ).replace(tzinfo=None) if _TZ else datetime.now()

GTFS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gtfs")


# ---------------- loading the static schedule ----------------
def _rows(name):
    """Stream one GTFS text file row by row. Missing file -> no rows."""
    path = os.path.join(GTFS_DIR, name)
    if not os.path.exists(path):
        return
    with open(path, newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            yield {k.strip(): (v or "").strip() for k, v in r.items() if k}


def _load(name):
    return list(_rows(name))


STOPS = {}          # stop_id -> stop name
STOP_POINTS = {}    # stop_id -> (lat, lon)
for _r in _load("stops.txt"):
    STOPS[_r["stop_id"]] = _r["stop_name"]
    try:
        STOP_POINTS[_r["stop_id"]] = (float(_r["stop_lat"]), float(_r["stop_lon"]))
    except (KeyError, ValueError):
        pass

ROUTES = {}         # route_id -> "17 Hamilton Avenue"
ROUTE_SHORT = {}    # route_id -> "17"
for _r in _load("routes.txt"):
    short = _r.get("route_short_name", "")
    ROUTE_SHORT[_r["route_id"]] = short or _r["route_id"]
    ROUTES[_r["route_id"]] = f"{short} {_r.get('route_long_name', '')}".strip() or _r["route_id"]

TRIPS = {}          # trip_id -> {route_id, headsign, direction_id, service_id}
TRIP_HEADSIGN = {}
for _r in _load("trips.txt"):
    TRIPS[_r["trip_id"]] = {
        "route_id": _r["route_id"],
        "headsign": _r.get("trip_headsign", ""),
        "direction_id": _r.get("direction_id", ""),
        "service_id": _r.get("service_id", ""),
    }
    TRIP_HEADSIGN[_r["trip_id"]] = _r.get("trip_headsign", "")

# The UC campus stops (Jefferson Ave & University Ave)
STOP_DIRECTION = {"JEFUNIi": "toward_downtown", "JEFUNIo": "away_from_downtown"}


# ---------------- small helpers ----------------
def _route_ids(route):
    """Turn '19' into the set of matching route_ids, or raise ValueError."""
    route = str(route).strip()
    ids = {rid for rid, short in ROUTE_SHORT.items() if short.lower() == route.lower()}
    if not ids and route in ROUTE_SHORT:
        ids = {route}
    if not ids:
        raise ValueError(f"No Metro route numbered {route}")
    return ids


def _distance_m(lat1, lon1, lat2, lon2):
    """Haversine distance in meters."""
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _clock_from_epoch(t):
    return datetime.fromtimestamp(t, _TZ).strftime("%I:%M %p")


def _predicted_time(stu):
    # Metro puts predictions in departure.time; arrival is usually unset.
    return stu.departure.time or stu.arrival.time


def _predictions(stop_ids, route_ids=None):
    """Live predicted (time, route_id, trip_id, stop_id) at the given stops."""
    now = time.time()
    out = []
    for ent in fetch("/tripupdate/tripupdates.pb").entity:
        if not ent.HasField("trip_update"):
            continue
        tu = ent.trip_update
        trip_id = tu.trip.trip_id
        rid = tu.trip.route_id or TRIPS.get(trip_id, {}).get("route_id", "")
        if route_ids is not None and rid not in route_ids:
            continue
        for stu in tu.stop_time_update:
            if stu.stop_id not in stop_ids or stu.schedule_relationship == 1:
                continue
            t = _predicted_time(stu)
            if t and t >= now - 30:
                out.append((t, rid, trip_id, stu.stop_id))
    out.sort()
    return out


# ---------------- tools ----------------
def next_departures(direction="both", limit=5, route=None):
    """Next buses at the UC campus stop (Jefferson Ave & University Ave)."""
    if direction not in ("both", "toward_downtown", "away_from_downtown"):
        raise ValueError("direction must be 'toward_downtown', 'away_from_downtown' or 'both'")
    limit = max(1, min(int(limit), 20))
    stops = {s for s, d in STOP_DIRECTION.items() if direction in ("both", d)}
    route_ids = _route_ids(route) if route else None
    now = time.time()
    out = []
    for t, rid, trip_id, stop_id in _predictions(stops, route_ids)[:limit]:
        out.append({
            "route": ROUTES.get(rid, rid),
            "direction": STOP_DIRECTION[stop_id],
            "heading_to": TRIP_HEADSIGN.get(trip_id, ""),
            "stop": STOPS.get(stop_id, stop_id),
            "departs_at": _clock_from_epoch(t),
            "minutes_away": max(0, round((t - now) / 60)),
        })
    return out


def route_info(route):
    """Destinations of a route in each direction, from the static schedule."""
    route_ids = _route_ids(route)
    by_dir = {}
    for t in TRIPS.values():
        if t["route_id"] in route_ids and t["headsign"]:
            by_dir.setdefault(t["direction_id"], Counter())[t["headsign"]] += 1
    label = ROUTES.get(next(iter(route_ids)), str(route))
    return {
        "route": label,
        "directions": [
            {"direction_id": d, "destinations": [h for h, _ in c.most_common()]}
            for d, c in sorted(by_dir.items())
        ],
    }


def bus_locations(route):
    """Live positions of buses on a route, with the nearest stop to each."""
    route_ids = _route_ids(route)
    now = time.time()
    out = []
    for ent in fetch("/vehicle/vehiclepositions.pb").entity:
        if not ent.HasField("vehicle"):
            continue
        v = ent.vehicle
        rid = v.trip.route_id or TRIPS.get(v.trip.trip_id, {}).get("route_id", "")
        if rid not in route_ids or not v.HasField("position"):
            continue
        lat, lon = v.position.latitude, v.position.longitude
        best_id, best_d = None, None
        for sid, (slat, slon) in STOP_POINTS.items():
            d = _distance_m(lat, lon, slat, slon)
            if best_d is None or d < best_d:
                best_id, best_d = sid, d
        out.append({
            "bus_id": v.vehicle.id or v.vehicle.label,
            "heading_to": TRIP_HEADSIGN.get(v.trip.trip_id, ""),
            "near_stop": STOPS.get(best_id, best_id),
            "distance_from_stop_m": round(best_d) if best_d is not None else None,
            "latitude": round(lat, 5),
            "longitude": round(lon, 5),
            "last_update_seconds_ago": int(now - v.timestamp) if v.timestamp else None,
        })
    out.sort(key=lambda b: str(b["bus_id"]))
    return out


def find_stops(query, limit=10):
    """Find stops whose name contains every word of the query."""
    words = [w for w in query.lower().replace("&", " ").split() if w not in ("and", "at")]
    if not words:
        raise ValueError("Give a street or place name to search for.")
    limit = max(1, min(int(limit), 25))
    matches = [(sid, name) for sid, name in STOPS.items()
               if all(w in name.lower() for w in words)]
    matches.sort(key=lambda m: m[1])
    return {
        "total_matches": len(matches),
        "stops": [{"stop_id": sid, "name": name,
                   "latitude": STOP_POINTS.get(sid, (None, None))[0],
                   "longitude": STOP_POINTS.get(sid, (None, None))[1]}
                  for sid, name in matches[:limit]],
    }


def departures_at(stop_id, limit=5, route=None):
    """Live predicted departures at any stop."""
    if stop_id not in STOPS:
        raise ValueError(f"Unknown stop_id: {stop_id}")
    limit = max(1, min(int(limit), 20))
    route_ids = _route_ids(route) if route else None
    now = time.time()
    out = []
    for t, rid, trip_id, _ in _predictions({stop_id}, route_ids)[:limit]:
        out.append({
            "route": ROUTES.get(rid, rid),
            "heading_to": TRIP_HEADSIGN.get(trip_id, ""),
            "departs_at": _clock_from_epoch(t),
            "minutes_away": max(0, round((t - now) / 60)),
        })
    return out


def nearby_stops(lat, lon, radius_m=400, limit=8):
    """Stops within a radius of a point, closest first."""
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Invalid coordinates.")
    radius_m = max(50, min(float(radius_m), 2000))
    limit = max(1, min(int(limit), 25))
    found = []
    for sid, (slat, slon) in STOP_POINTS.items():
        d = _distance_m(lat, lon, slat, slon)
        if d <= radius_m:
            found.append((d, sid))
    found.sort()
    return {
        "total_matches": len(found),
        "stops": [{"stop_id": sid, "name": STOPS[sid], "distance_m": round(d)}
                  for d, sid in found[:limit]],
    }


# ---------------- schedule helpers ----------------
def _secs(t):
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def _clock(sec):
    sec %= 86400
    h, m = divmod(sec // 60, 60)
    return f"{(h % 12) or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


_SERVICE_CACHE = {}


def _active_services(day):
    """Service IDs running on this date, or None if the feed has no calendar files."""
    ymd = day.strftime("%Y%m%d")
    if ymd in _SERVICE_CACHE:
        return _SERVICE_CACHE[ymd]
    weekday = day.strftime("%A").lower()
    active, found = set(), False
    for r in _rows("calendar.txt"):
        found = True
        if r["start_date"] <= ymd <= r["end_date"] and r.get(weekday) == "1":
            active.add(r["service_id"])
    for r in _rows("calendar_dates.txt"):
        found = True
        if r["date"] == ymd:
            if r["exception_type"] == "1":
                active.add(r["service_id"])
            elif r["exception_type"] == "2":
                active.discard(r["service_id"])
    _SERVICE_CACHE[ymd] = active if found else None
    return _SERVICE_CACHE[ymd]


_NET_LOCK = threading.Lock()
_NET = None   # (trip_seq, stop_trips)


def _network():
    """Read stop_times.txt once.
    trip_seq:   trip_id -> (stops tuple, times tuple)   (times = seconds after service-day midnight)
    stop_trips: stop_id -> list of (trip_id, index of that stop within the trip)"""
    global _NET
    with _NET_LOCK:
        if _NET is None:
            rows = {}
            path = os.path.join(GTFS_DIR, "stop_times.txt")
            with open(path, newline="", encoding="utf-8-sig") as f:
                reader = csv.reader(f)
                head = [h.strip() for h in next(reader)]
                i_trip, i_stop = head.index("trip_id"), head.index("stop_id")
                i_seq = head.index("stop_sequence")
                i_dep, i_arr = head.index("departure_time"), head.index("arrival_time")
                for row in reader:
                    t = (row[i_dep] or row[i_arr]).strip()
                    if t:
                        rows.setdefault(sys.intern(row[i_trip]), []).append(
                            (int(row[i_seq]), sys.intern(row[i_stop]), _secs(t)))
            trip_seq, stop_trips = {}, {}
            for tid, lst in rows.items():
                lst.sort()
                stops = tuple(s for _, s, _ in lst)
                trip_seq[tid] = (stops, tuple(t for _, _, t in lst))
                for i, s in enumerate(stops):
                    stop_trips.setdefault(s, []).append((tid, i))
            rows.clear()
            _NET = (trip_seq, stop_trips)
        return _NET


def warm():
    """Build the schedule index ahead of time (called in the background at server start)."""
    _network()


def _occurrences(now):
    """trip_id -> list of time offsets. 0 = runs on today's service day; -86400 = runs on
    yesterday's service day but after midnight (stored as 25:10:00 and so on)."""
    today = _active_services(now)
    yesterday = _active_services(now - timedelta(days=1))
    no_calendar = today is None
    occ = {}
    for tid, t in TRIPS.items():
        sid = t["service_id"]
        offs = []
        if no_calendar or sid in today:
            offs.append(0)
        if not no_calendar and yesterday is not None and sid in yesterday:
            offs.append(-86400)
        if offs:
            occ[tid] = offs
    return occ


# ---------------- journey planner ----------------
WALK_DETOUR = 1.3            # streets are longer than straight lines
WALK_SPEED_MPS = 1.33        # about 4.8 km/h
MIN_TRANSFER_S = 120         # time to get from one bus to the next
BOARD_BUFFER_S = 60          # arrive at the stop this long before the bus
TRANSFER_WALK_M = 200        # max walk between two stops when transferring
FIRST_HORIZON_S = 90 * 60    # look for first buses up to 90 minutes ahead
SECOND_HORIZON_S = 60 * 60   # look for connecting buses up to 60 minutes after arrival
TRANSFER_PENALTY_S = 300     # rank a transfer trip as 5 minutes slower than it is


def _walk_s(d_m):
    return int(d_m * WALK_DETOUR / WALK_SPEED_MPS)


def _walk_m(d_m):
    return int(round(d_m * WALK_DETOUR))


def _parse_point(value, label):
    """A stop_id or 'latitude,longitude' -> (lat, lon, stop name or None)."""
    v = str(value).strip()
    if v in STOPS and v in STOP_POINTS:
        lat, lon = STOP_POINTS[v]
        return lat, lon, STOPS[v]
    try:
        a, b = v.split(",")
        lat, lon = float(a), float(b)
    except ValueError:
        raise ValueError(f"{label} must be a stop_id from find_stops or 'latitude,longitude'.")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError(f"{label} has invalid coordinates.")
    return lat, lon, None


# ---------------- places and addresses ----------------
# Well-known areas have many stops; searching around a centre finds all of them.
PLACES = {
    "UC main campus": {
        "aliases": {"uc", "campus", "main campus", "uc campus", "uc main campus", "the university",
                    "university", "university of cincinnati", "university of cincinnati campus",
                    "cincinnati university", "uc clifton campus"},
        "lat": 39.1320, "lon": -84.5160, "max_walk_m": 1000},
    "UC medical campus": {
        "aliases": {"medical campus", "uc medical campus", "uc medical center", "uc medical",
                    "uc health", "uc health medical center", "college of medicine"},
        "lat": 39.1378, "lon": -84.5053, "max_walk_m": 800},
}
_CINCY = (39.10, -84.51)


def _geocode(address):
    """US Census geocoder (free, no key). Returns (name, lat, lon) or raises ValueError."""
    import requests
    a = address.strip()
    low = a.lower()
    if "cincinnati" not in low and not re.search(r",\s*(oh|ohio|ky|kentucky)\b", low):
        a += ", Cincinnati, OH"
    try:
        r = requests.get("https://geocoding.geo.census.gov/geocoder/locations/onelineaddress",
                         params={"address": a, "benchmark": "Public_AR_Current", "format": "json"},
                         timeout=8)
        matches = r.json()["result"]["addressMatches"]
    except Exception:
        raise ValueError("The address lookup service did not respond. Try again, or name a Metro stop.")
    if not matches:
        raise ValueError(f"I couldn't find the address '{address}'. Check the street number and "
                         "spelling, or name a Metro stop or intersection.")
    m = matches[0]
    lat, lon = m["coordinates"]["y"], m["coordinates"]["x"]
    if _distance_m(lat, lon, *_CINCY) > 60000:
        raise ValueError("That address is outside the Cincinnati Metro area.")
    parts = [p.strip() for p in m["matchedAddress"].split(",")]
    name = parts[0].title() + (", " + parts[1].title() if len(parts) > 1 else "")
    return name, lat, lon


_ABBR = {"avenue": "ave", "street": "st", "drive": "dr", "road": "rd", "parkway": "pkwy",
         "boulevard": "blvd", "govt": "government", "gov": "government", "sq": "square",
         "center": "ctr", "centre": "ctr", "mlk": "martin"}
_DROP_TAIL = {"area", "shelter", "bay", "stop", "gate"}


_FILLER = {"and", "at", "the", "of", "to", "from", "near"}


def _tok(text):
    words = [_ABBR.get(w, w) for w in re.sub(r"[^a-z0-9 ]", " ", str(text).lower()).split()]
    return [w for w in words if w not in _FILLER] or words


def _stop_area(query):
    """If the words name a group of stops that sit together (Government Square, Ludlow & Ormond),
    return (name, lat, lon); otherwise None."""
    words = _tok(query)
    if not words or words[0][0].isdigit():
        return None
    hits = [sid for sid in STOP_POINTS if sid in STOPS and set(words) <= set(_tok(STOPS[sid]))]
    if not hits or len(hits) > 14:
        return None
    lat = sum(STOP_POINTS[h][0] for h in hits) / len(hits)
    lon = sum(STOP_POINTS[h][1] for h in hits) / len(hits)
    if max(_distance_m(lat, lon, *STOP_POINTS[h]) for h in hits) > 250:
        return None
    names = [_nice(STOPS[h]).split() for h in hits]
    common = []
    for parts in zip(*names):
        if len(set(parts)) != 1:
            break
        common.append(parts[0])
    while common and (common[-1].lower() in _DROP_TAIL or len(common[-1]) == 1):
        common.pop()
    name = " ".join(common) if len(common) >= 2 else _nice(STOPS[hits[0]])
    return name, lat, lon


def find_place(query):
    """Turn a place name (UC campus) or a street address into coordinates plus the
    nearest Metro stops, ready to pass to plan_journey."""
    q = " ".join(re.sub(r"[^a-z0-9 ]", " ", str(query).lower()).split())
    for name, p in PLACES.items():
        if q in p["aliases"]:
            lat, lon, walk, kind = p["lat"], p["lon"], p["max_walk_m"], "area"
            break
    else:
        area = _stop_area(query)
        if area:
            name, lat, lon = area
            walk, kind = 350, "stop area"
        else:
            name, lat, lon = _geocode(str(query))
            walk, kind = 800, "address"
    near = _stops_near_point(lat, lon, 1500, cap=4)
    return {
        "name": name, "kind": kind,
        "point": f"{lat:.5f},{lon:.5f}", "max_walk_m": walk,
        "nearest_stops": [{"stop_id": sid, "name": _nice(STOPS[sid]), "meters": round(d)}
                          for sid, d in near.items()],
        "next_step": "Call plan_journey using point as origin or destination, name as "
                     "origin_name or destination_name, and max_walk_m as origin_walk_m or "
                     "destination_walk_m.",
    }


def _stops_near_point(lat, lon, radius_m, cap=25):
    found = []
    for sid, (slat, slon) in STOP_POINTS.items():
        d = _distance_m(lat, lon, slat, slon)
        if d <= radius_m:
            found.append((d, sid))
    found.sort()
    return {sid: d for d, sid in found[:cap]}


_GRID = None


def _grid():
    global _GRID
    if _GRID is None:
        g = {}
        for sid, (lat, lon) in STOP_POINTS.items():
            g.setdefault((math.floor(lat * 200), math.floor(lon * 200)), []).append(sid)
        _GRID = g
    return _GRID


def _stops_near_stop(sid, radius_m):
    """Stops within radius_m of a stop (including itself), as (stop_id, meters)."""
    lat, lon = STOP_POINTS[sid]
    cx, cy = math.floor(lat * 200), math.floor(lon * 200)
    g = _grid()
    out = []
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            for other in g.get((cx + dx, cy + dy), ()):
                d = 0 if other == sid else _distance_m(lat, lon, *STOP_POINTS[other])
                if d <= radius_m:
                    out.append((other, d))
    return out


def _walk_leg(frm, to, d_m):
    if d_m < 15:
        return None
    return {"type": "walk", "from": frm, "to": to,
            "minutes": max(1, round(_walk_s(d_m) / 60)), "meters": _walk_m(d_m)}


def _resolve_point(value, label):
    """stop_id, 'latitude,longitude', or a place name / street address ->
    (lat, lon, name, walk radius or None, is_stop)."""
    v = str(value).strip()
    if v in STOPS and v in STOP_POINTS:
        lat, lon = STOP_POINTS[v]
        return lat, lon, STOPS[v], None, True
    if re.fullmatch(r"\s*-?\d+(\.\d+)?\s*,\s*-?\d+(\.\d+)?\s*", v):
        lat, lon, _ = _parse_point(v, label)
        return lat, lon, None, None, False
    if not v:
        raise ValueError(f"{label} is empty.")
    place = find_place(v)                      # stop areas, UC campus, street addresses
    lat, lon = (float(x) for x in place["point"].split(","))
    return lat, lon, place["name"], place["max_walk_m"], False


def plan_journey(origin, destination, leave_in_minutes=0, max_walk_m=700, limit=3, route=None,
                 origin_name=None, destination_name=None,
                 origin_walk_m=None, destination_walk_m=None):
    """Door-to-door trip: walk, bus, optional one transfer, walk. Earliest arrival first.
    route: optional route number; only itineraries that use it are returned."""
    route_ids = None
    if route:
        route_ids = set()
        for r in str(route).replace(" and ", ",").split(","):
            if r.strip():
                route_ids |= _route_ids(r)
    o_lat, o_lon, o_name, o_auto, _ = _resolve_point(origin, "origin")
    d_lat, d_lon, d_name, d_auto, to_is_stop = _resolve_point(destination, "destination")
    if o_name is None and origin_name:
        o_name = str(origin_name).strip()[:80]
    if d_name is None and destination_name:
        d_name = str(destination_name).strip()[:80]
    max_walk_m = max(100, min(int(max_walk_m), 1500))
    o_walk = max(100, min(int(origin_walk_m or o_auto or max_walk_m), 1500))
    d_walk = max(100, min(int(destination_walk_m or d_auto or max_walk_m), 1500))
    leave_in_minutes = max(0, min(int(leave_in_minutes), 180))
    limit = max(1, min(int(limit), 5))
    if _distance_m(o_lat, o_lon, d_lat, d_lon) < 150:
        raise ValueError("Origin and destination are very close together; just walk.")

    now = local_now()
    midnight_epoch = datetime(now.year, now.month, now.day, tzinfo=_TZ).timestamp()
    t0 = now.hour * 3600 + now.minute * 60 + now.second + leave_in_minutes * 60

    access = _stops_near_point(o_lat, o_lon, o_walk, cap=40)
    egress = _stops_near_point(d_lat, d_lon, d_walk, cap=80)
    if not access:
        raise ValueError("No Metro stops within walking distance of the origin.")
    if not egress:
        raise ValueError("No Metro stops within walking distance of the destination.")

    trip_seq, stop_trips = _network()
    occ = _occurrences(now)

    # ---- round 1: every bus reachable from the origin
    reach = {}         # stop -> earliest-arrival label for one bus ride
    candidates = []    # (kind, arrival_at_destination, leg1, transfer_info)
    for a, a_dist in access.items():
        ready = t0 + _walk_s(a_dist)
        for tid, i in stop_trips.get(a, ()):
            offs = occ.get(tid)
            if not offs:
                continue
            stops, times = trip_seq[tid]
            for off in offs:
                dep = times[i] + off
                if dep < ready or dep > ready + FIRST_HORIZON_S:
                    continue
                for j in range(i + 1, len(stops)):
                    s = stops[j]
                    arr = times[j] + off
                    lab = (arr, tid, off, i, j, a, a_dist)
                    cur = reach.get(s)
                    if cur is None or arr < cur[0]:
                        reach[s] = lab
                    if s in egress:
                        candidates.append(("direct", arr + _walk_s(egress[s]), lab, None))

    # ---- walking transfers: which stops can we be standing at, and when
    tx = {}            # stop -> (ready_time, leg1 label, alight stop, walk meters)
    for s, lab in reach.items():
        if s not in STOP_POINTS:
            continue
        for n, d in _stops_near_stop(s, TRANSFER_WALK_M):
            ready = lab[0] + _walk_s(d) + MIN_TRANSFER_S
            cur = tx.get(n)
            if cur is None or ready < cur[0]:
                tx[n] = (ready, lab, s, d)

    # ---- round 2: buses that reach the destination and pass a stop we can be at
    egress_trips = {}
    for e in egress:
        for tid, ie in stop_trips.get(e, ()):
            if tid in occ:
                egress_trips.setdefault(tid, []).append((ie, e))
    for tid, ends in egress_trips.items():
        stops, times = trip_seq[tid]
        route2 = TRIPS[tid]["route_id"]
        for off in occ[tid]:
            for ie, e in ends:
                for i in range(ie):
                    t = tx.get(stops[i])
                    if t is None:
                        continue
                    dep = times[i] + off
                    if dep < t[0] or dep > t[0] + SECOND_HORIZON_S:
                        continue
                    lab1 = t[1]
                    if lab1[1] == tid or TRIPS[lab1[1]]["route_id"] == route2:
                        continue
                    total = times[ie] + off + _walk_s(egress[e])
                    candidates.append(("transfer", total, lab1,
                                       (t[2], t[3], tid, off, i, ie, e)))
                    break

    if route_ids is not None:
        candidates = [c for c in candidates
                      if TRIPS[c[2][1]]["route_id"] in route_ids
                      or (c[3] and TRIPS[c[3][2]]["route_id"] in route_ids)]

    # ---- pick the best option per route combination
    def combo(c):
        r1 = TRIPS[c[2][1]]["route_id"]
        return (r1,) if c[0] == "direct" else (r1, TRIPS[c[3][2]]["route_id"])

    best = {}
    for c in candidates:
        k = combo(c)
        if k not in best or c[1] < best[k][1]:
            best[k] = c
    ordered = sorted(best.values(),
                     key=lambda c: c[1] + (TRANSFER_PENALTY_S if c[0] == "transfer" else 0))

    def metrics(c):
        """(arrival, transfers, total walking seconds) for an option."""
        kind, total, lab1, tr = c
        walk = _walk_s(lab1[6])
        if kind == "direct":
            walk += _walk_s(egress[trip_seq[lab1[1]][0][lab1[4]]])
            return total, 0, walk
        return total, 1, walk + _walk_s(tr[1]) + _walk_s(egress[tr[6]])

    # Keep real alternatives (a different route that arrives a bit later), but drop
    #  - near-duplicates: arrive within 2 min of a better option, no fewer transfers, no less walking
    #  - pointless transfers: more transfers than a better option, no earlier, no less walking
    #  - anything arriving more than 25 min after the best option
    ranked, kept_metrics = [], []
    for c in ordered:
        m = metrics(c)
        if kept_metrics and m[0] > kept_metrics[0][0] + 1500:
            continue
        dup = False
        for k in kept_metrics:
            if k[0] <= m[0] + 120 and k[1] <= m[1] and k[2] <= m[2] + 120 and m[0] - k[0] <= 120:
                dup = True
            if m[1] > k[1] and m[0] >= k[0] and k[2] <= m[2] + 120:
                dup = True
        if dup:
            continue
        ranked.append(c)
        kept_metrics.append(m)
    ranked = ranked[:limit]

    note = ("Times come from the schedule; live delays are shown for buses that have a prediction. "
            "Walking times are estimates (straight-line distance x 1.3 at about 4.8 km/h). "
            "At most one transfer.")
    if not ranked:
        return {"from": o_name or "your location", "to": d_name or "your destination",
                "itineraries": [],
                "note": ("No route%s found within about 90 minutes using at most one transfer "
                         "and walks of up to %d m." % (f" using route {route}" if route else "", max_walk_m))}

    # ---- live predictions for every boarding we are going to show
    wanted = set()
    for c in ranked:
        l1 = c[2]
        wanted.add(trip_seq[l1[1]][0][l1[3]])
        if c[3]:
            wanted.add(trip_seq[c[3][2]][0][c[3][4]])
    live = {}
    try:
        for t, _rid, tid, sid in _predictions(wanted):
            live.setdefault((tid, sid), t)
    except Exception:
        live = {}

    def bus_leg(tid, off, i, j):
        stops, times = trip_seq[tid]
        tr = TRIPS[tid]
        dep, arr = times[i] + off, times[j] + off
        leg = {
            "type": "bus",
            "route": ROUTE_SHORT.get(tr["route_id"], tr["route_id"]),
            "route_name": ROUTES.get(tr["route_id"], tr["route_id"]),
            "heading_to": tr["headsign"],
            "board_at": STOPS.get(stops[i], stops[i]),
            "board_stop_id": stops[i],
            "board_time": _clock(dep),
            "get_off_at": STOPS.get(stops[j], stops[j]),
            "alight_time": _clock(arr),
            "stops_on_ride": j - i,
            "ride_minutes": round((arr - dep) / 60),
        }
        pred = live.get((tid, stops[i]))
        if pred is not None:
            leg["live_departure"] = _clock_from_epoch(pred)
            leg["delay_minutes"] = round((pred - (midnight_epoch + dep)) / 60)
        return leg, dep, arr

    def later_buses(tid, off, i, count=2):
        """The next few buses on the same route and direction at the same stop."""
        sid = trip_seq[tid][0][i]
        cur = TRIPS[tid]
        cur_dep = trip_seq[tid][1][i] + off
        out = []
        for t2, i2 in stop_trips.get(sid, ()):
            if t2 == tid or t2 not in occ:
                continue
            tr2 = TRIPS[t2]
            if tr2["route_id"] != cur["route_id"] or tr2["direction_id"] != cur["direction_id"]:
                continue
            for off2 in occ[t2]:
                d2 = trip_seq[t2][1][i2] + off2
                if d2 > cur_dep:
                    out.append(d2)
        out.sort()
        return [_clock(x) for x in out[:count]]

    itineraries = []
    for kind, total_arr, lab1, tr in ranked:
        arr1, tid1, off1, i1, j1, a, a_dist = lab1
        leg1, dep1, alight1 = bus_leg(tid1, off1, i1, j1)
        leg1["later_buses_at_this_stop"] = later_buses(tid1, off1, i1)
        walk1 = _walk_s(a_dist)
        leave = max(t0, dep1 - walk1 - BOARD_BUFFER_S)
        legs = []
        w = _walk_leg(o_name or "your location", STOPS[a], a_dist)
        if w:
            legs.append(w)
        wait = dep1 - (leave + walk1)
        if wait >= 180:
            legs.append({"type": "wait", "minutes": round(wait / 60), "at": STOPS[a]})
        legs.append(leg1)

        if kind == "direct":
            last_stop = trip_seq[tid1][0][j1]
        else:
            s_alight, walk_d, tid2, off2, i2, ie2, e = tr
            leg2, dep2, alight2 = bus_leg(tid2, off2, i2, ie2)
            board2 = trip_seq[tid2][0][i2]
            w = _walk_leg(STOPS[s_alight], STOPS[board2], walk_d)
            if w:
                legs.append(w)
            wait2 = dep2 - (alight1 + (_walk_s(walk_d) if w else 0))
            legs.append({"type": "wait", "minutes": max(1, round(wait2 / 60)),
                         "at": STOPS[board2], "note": "transfer"})
            legs.append(leg2)
            last_stop = trip_seq[tid2][0][ie2]
            e_dist = egress[e]
        if kind == "direct":
            e_dist = egress[last_stop]
        w = _walk_leg(STOPS[last_stop], d_name or "your destination", e_dist)
        if w:
            legs.append(w)

        arrive = _clock(total_arr) + (" (next day)" if total_arr >= 86400 else "")
        itineraries.append({
            "leave_at": _clock(leave) + (" (next day)" if leave >= 86400 else ""),
            "arrive_at": arrive,
            "arrive_sort": total_arr,
            "total_minutes": round((total_arr - leave) / 60),
            "transfers": 0 if kind == "direct" else 1,
            "walking_minutes": sum(l["minutes"] for l in legs if l["type"] == "walk"),
            "legs": legs,
        })

    return {"from": o_name or "your location", "to": d_name or "your destination",
            "to_is_stop": to_is_stop,
            "itineraries": itineraries, "note": note}


_KEEP_UPPER = {"UC", "MLK", "EOL", "VA", "US", "OH", "SR", "CVG", "II", "III", "CCM"}


def _nice(name):
    """Metro writes stop names in capitals; make them easy to read (Ludlow Ave & Ormond Ave)."""
    if not name:
        return name
    name = " ".join(name.split())
    if not name.isupper():
        return name
    out = []
    for w in name.split(" "):
        if w in _KEEP_UPPER:
            out.append(w)
        elif re.match(r"^\d+(ST|ND|RD|TH)$", w):
            out.append(w.lower())
        elif any(ch.isdigit() for ch in w):
            out.append(w)
        elif w.startswith("MC") and len(w) > 2 and w.isalpha():
            out.append("Mc" + w[2:].capitalize())
        else:
            out.append(w.title())
    return " ".join(out)


def _and(items):
    items = list(items)
    if len(items) <= 1:
        return "".join(items)
    if len(items) == 2:
        return f"{items[0]} and {items[1]}"
    return ", ".join(items[:-1]) + f", and {items[-1]}"


def format_journey(result):
    """Turn plan_journey's result into a clear, friendly, step-by-step answer."""
    its = result.get("itineraries", [])
    origin = "where you are" if result["from"] == "your location" else _nice(result["from"])
    dest = _nice(result["to"])
    if not its:
        return (f"I couldn't find a way to get from {origin} to {dest}. {result.get('note', '')} "
                "Try a nearby stop, or allow a longer walk.").strip()

    # Short labels so the options are easy to compare
    tags = [[] for _ in its]
    if len(its) > 1:
        for label, key in (("arrives first", "arrive_sort"), ("shortest trip", "total_minutes"),
                           ("least walking", "walking_minutes")):
            vals = [i.get(key, 0) for i in its]
            if len(set(vals)) > 1:
                tags[vals.index(min(vals))].append(label)

    lines = [f"Here's how to get from {origin} to {dest}.", ""]
    for n, it in enumerate(its, 1):
        transfers = "no transfers" if not it["transfers"] else "1 transfer"
        head = f"**Option {n}: arrive {it['arrive_at']}** ({it['total_minutes']} min door to door, {transfers})"
        if tags[n - 1]:
            head += " - " + _and(tags[n - 1][:2])
        lines.append(head)

        steps = []                     # (text, [sub-lines])
        first_bus = True
        for idx, leg in enumerate(it["legs"]):
            starting = not steps
            lead = f"Leave at {it['leave_at']}. " if starting else ""
            if leg["type"] == "walk":
                to = _nice(leg["to"])
                is_last = idx == len(it["legs"]) - 1
                where = (f"the connecting stop at {to}"
                         if leg["from"] == leg["to"] and not is_last else to)
                steps.append((f"{lead}Walk {leg['minutes']} min ({leg['meters']} m) to {where}.", []))
            elif leg["type"] == "wait":
                nxt = next((l for l in it["legs"][idx + 1:] if l["type"] == "bus"), None)
                bus = f" for Route {nxt['route']}" if nxt else ""
                steps.append((f"{lead}Wait about {leg['minutes']} min at {_nice(leg['at'])}{bus}.", []))
            else:
                text = (f"{lead}Catch Route {leg['route']} toward {leg['heading_to']} at "
                        f"{_nice(leg['board_at'])}, due at {leg['board_time']}.")
                if "live_departure" in leg:
                    d = leg.get("delay_minutes", 0)
                    if d == 0:
                        text += " Live data says it is on time."
                    elif d > 0:
                        text += f" Live data says it is {d} min late (now expected at {leg['live_departure'].lstrip('0')})."
                    else:
                        text += (f" Live data says it is {-d} min early (now expected at "
                                 f"{leg['live_departure'].lstrip('0')}), so don't cut it close.")
                subs = []
                if first_bus and leg.get("later_buses_at_this_stop"):
                    subs.append(f"If you miss it, the next Route {leg['route']} buses there are at "
                                f"{_and(leg['later_buses_at_this_stop'])}.")
                first_bus = False
                steps.append((text, subs))
                k = leg["stops_on_ride"]
                stops_txt = f"{k} stop{'s' if k != 1 else ''}"
                how_long = (f"{leg['ride_minutes']} min ({stops_txt})" if leg["ride_minutes"] >= 1
                            else f"{stops_txt} (under a minute)")
                steps.append((f"Ride {how_long} and get off at "
                              f"{_nice(leg['get_off_at'])} at {leg['alight_time']}.", []))
        for i, (text, subs) in enumerate(steps, 1):
            lines.append(f"{i}. {text}")
            for s in subs:
                lines.append(f"  - {s}")
        lines.append("")

    lines.append("Bus times come from Metro's schedule, and I show live times when Metro reports them. "
                 "Walking times are estimates.")
    if any(i["transfers"] for i in its):
        lines.append("Transfers use scheduled times, so if your first bus runs late, check the live times "
                     "before you rely on the connection.")
    if result.get("to_is_stop"):
        lines.append(f"Your destination is shown as the Metro stop {dest}; the walk from that stop to "
                     "your exact door isn't included.")
    return "\n".join(lines)


# ---------------- service alerts ----------------
def service_alerts(route=None, limit=10):
    """Current Metro service alerts, optionally only those affecting one route."""
    wanted = _route_ids(route) if route else None

    def text(ts):
        return ts.translation[0].text if ts.translation else ""

    now = time.time()
    out = []
    for ent in fetch("/alert/alerts.pb").entity:
        if not ent.HasField("alert"):
            continue
        a = ent.alert
        if a.active_period and not any(
                (p.start == 0 or p.start <= now) and (p.end == 0 or now <= p.end)
                for p in a.active_period):
            continue
        affected = {e.route_id for e in a.informed_entity if e.route_id}
        if wanted is not None and affected and not (affected & wanted):
            continue
        out.append({
            "headline": text(a.header_text),
            "details": text(a.description_text)[:400],
            "routes": sorted(ROUTE_SHORT.get(r, r) for r in affected) or ["system-wide"],
        })
    return {"total": len(out), "alerts": out[:max(1, min(int(limit), 20))]}


if __name__ == "__main__":
    print(next_departures(limit=3))
    print(route_info("17"))
    print(find_stops("Ludlow Telford"))
    print(nearby_stops(39.1015, -84.5108, 300, 3))