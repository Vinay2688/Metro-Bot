import threading
from datetime import datetime
from typing import Literal, Optional

try:
    from mcp.server.mcpserver import MCPServer          # mcp 2.x
    from mcp.server.mcpserver.exceptions import ToolError
    mcp = MCPServer("metro-bot")
except ImportError:
    from mcp.server.fastmcp import FastMCP               # mcp 1.x
    from mcp.server.fastmcp.exceptions import ToolError
    mcp = FastMCP("metro-bot")

import metro

# Build the schedule index in the background so the first trip question is fast.
threading.Thread(target=metro.warm, daemon=True).start()


def _now():
    return metro.local_now().strftime("%I:%M:%S %p")


@mcp.tool()
def get_next_buses(direction: Literal["toward_downtown", "away_from_downtown", "both"] = "both",
                   route: Optional[str] = None, limit: int = 5) -> dict:
    """Live next buses at the UC campus stop (Jefferson Ave & University Ave).
    direction: 'toward_downtown', 'away_from_downtown' or 'both'.
    route: optional route number such as '19'. For any other stop use
    find_stops and get_departures_at_stop."""
    try:
        deps = metro.next_departures(direction, limit, route)
    except ValueError as e:
        raise ToolError(str(e))
    return {"as_of": _now(), "count": len(deps), "departures": deps}


@mcp.tool()
def get_route_info(route: str) -> dict:
    """Where a route goes: the destinations for each direction. Use for questions
    like 'where does the 19 go'."""
    try:
        return metro.route_info(route)
    except ValueError as e:
        raise ToolError(str(e))


@mcp.tool()
def get_bus_locations(route: str) -> dict:
    """Live positions of the buses on a route right now, each with the stop it is
    nearest to (an approximation), its destination, and how old the position is."""
    try:
        buses = metro.bus_locations(route)
    except ValueError as e:
        raise ToolError(str(e))
    return {"as_of": _now(), "count": len(buses), "buses": buses}


@mcp.tool()
def find_stops(query: str, limit: int = 10) -> dict:
    """Search for bus stops by name, e.g. 'Government Square' or 'Ludlow Telford'.
    All words must appear in the stop name. Returns stop_id, name and coordinates."""
    try:
        return metro.find_stops(query, limit)
    except ValueError as e:
        raise ToolError(str(e))


@mcp.tool()
def get_departures_at_stop(stop_id: str, route: Optional[str] = None, limit: int = 5) -> dict:
    """Live predicted departures at any stop, by stop_id (from find_stops or
    find_nearby_stops). Optionally filter by route number."""
    try:
        deps = metro.departures_at(stop_id, limit, route)
    except ValueError as e:
        raise ToolError(str(e))
    result = {"as_of": _now(), "count": len(deps), "departures": deps}
    if not deps:
        result["note"] = ("No predicted departures right now. Metro's live predictions "
                          "may not include trips that have not started yet.")
    return result


@mcp.tool()
def find_nearby_stops(latitude: float, longitude: float,
                      radius_m: int = 400, limit: int = 8) -> dict:
    """Stops near a point, closest first, with distance in meters. Use the
    user's shared location. Includes streetcar stops."""
    try:
        return metro.nearby_stops(latitude, longitude, radius_m, limit)
    except ValueError as e:
        raise ToolError(str(e))


@mcp.tool()
def find_place(query: str) -> dict:
    """Look up a street address ('2607 Victory Parkway'), an area ('UC campus') or a group of
    stops ('Government Square'). Returns a coordinate `point`, a `name` and `max_walk_m`;
    pass them to plan_journey for the origin or destination."""
    try:
        return metro.find_place(query)
    except ValueError as e:
        raise ToolError(str(e))


@mcp.tool()
def plan_journey(origin: str, destination: str, leave_in_minutes: int = 0,
                 max_walk_m: int = 700, limit: int = 3, route: Optional[str] = None,
                 origin_name: Optional[str] = None,
                 destination_name: Optional[str] = None,
                 origin_walk_m: Optional[int] = None,
                 destination_walk_m: Optional[int] = None) -> dict:
    """Door-to-door trip like a transit app: walking, buses and at most one transfer,
    with a time for every step. origin and destination: each the user's own words for a place
    ("Government Square", "UC campus", "2607 Victory Parkway", "Ludlow and Ormond"), a stop_id,
    or 'latitude,longitude' (the user's shared location). origin_name / destination_name: labels for coordinate points.
    origin_walk_m / destination_walk_m: walking radius at each end (from find_place).
    leave_in_minutes: 0 = leave now. max_walk_m: walking allowed at each end.
    route: optional route number(s) the trip must use, e.g. '17' or '17,31'.
    The finished answer is in `text` and is shown to the user directly."""
    try:
        res = metro.plan_journey(origin, destination, leave_in_minutes, max_walk_m, limit, route,
                                 origin_name, destination_name,
                                 origin_walk_m, destination_walk_m)
    except ValueError as e:
        raise ToolError(str(e))
    res["text"] = metro.format_journey(res)
    return res


@mcp.tool()
def get_service_alerts(route: Optional[str] = None, limit: int = 10) -> dict:
    """Get current Metro service alerts (detours, delays, disruptions). Optionally
    filter to one route number, e.g. '17'. Alerts marked system-wide affect all routes."""
    try:
        return metro.service_alerts(route, limit)
    except ValueError as e:
        raise ToolError(str(e))


if __name__ == "__main__":
    mcp.run()      # stdio transport: never print() in this file