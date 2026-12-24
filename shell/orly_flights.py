#!/usr/bin/env python3
"""List the planes that take off from or land at Orly and can be seen from home.

Prints JSON for the `orly_flights` command_line sensor: the planes visible now,
and the last ones that were.

- Positions: https://adsb.fi (personal use only, needs a link on the dashboard)
- Company, origin and destination: https://www.adsbdb.com, then https://hexdb.io
- Photos: links to https://airport-data.com, given by adsbdb

These services are only asked about the area around Orly. The position of home
comes from Home Assistant as arguments, so it stays out of this repository and
is never sent to them.

Usage: orly_flights.py <home latitude> <home longitude>
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# What can be seen from home
VISIBLE_KM = 6
VISIBLE_FEET = 6000
RECENT = 5

ORLY = "LFPO"
ORLY_POSITION = (48.7233, 2.3794)
AREA_NAUTICAL_MILES = 15
TIMEZONE = ZoneInfo("Europe/Paris")
# Orly is closed at night, so there is nothing to ask for
CLOSED_FROM = "23:45"
CLOSED_UNTIL = "05:50"

# Slower than this is level flight, in feet per minute
CLIMB = 300
# A plane is gone when it was not seen for this long, in seconds
GONE_AFTER = 60
UNAVAILABLE_AFTER = 300
# How long a route or a photo is kept, or a failed lookup is left alone
LOOKUP_LIFETIME = 24 * 3600
LOOKUP_RETRY = 60
# Home Assistant stops the command after 15 seconds
POSITIONS_TIMEOUT = 6
LOOKUPS_TIMEOUT = 6

# In memory, to spare the SD card. It starts empty when Home Assistant restarts.
STATE = Path("/dev/shm/orly_flights.json")

ADSBDB = "https://api.adsbdb.com/v0"
PHOTO = re.compile(r"https://([a-z]+\.)?airport-data\.com/[\w/-]+\.jpe?g")

KNOTS_TO_KMH = 1.852
FPM_TO_MS = 0.00508
COMPASS = (
    "north",
    "north-east",
    "east",
    "south-east",
    "south",
    "south-west",
    "west",
    "north-west",
)

# Airports known under the name of a small town, or of an island
CITIES = {
    "ACE": "Lanzarote",
    "ATH": "Athens",
    "BGY": "Bergamo",
    "CAY": "Cayenne",
    "DJE": "Djerba",
    "FEZ": "Fez",
    "FUE": "Fuerteventura",
    "LIN": "Milan",
    "LPA": "Gran Canaria",
    "LYS": "Lyon",
    "MRS": "Marseille",
    "MXP": "Milan",
    "ORN": "Oran",
    "OUD": "Oujda",
    "RUN": "Réunion",
    "SAW": "Istanbul",
    "TLM": "Tlemcen",
    "TLN": "Toulon",
    "VCE": "Venice",
    "VRN": "Verona",
}


def fetch(url):
    """Return the JSON of a page, or None if the service does not know it."""
    request = urllib.request.Request(url, headers={"User-Agent": "home-dashboard/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def run_all(function, items, timeout):
    """Run a function on each item at once. Failed or late ones are left out."""
    results = {}

    def run(item):
        try:
            results[item] = function(item)
        except Exception:  # noqa: BLE001 - a service is down or changed its format
            pass

    threads = [threading.Thread(target=run, args=(item,), daemon=True) for item in items]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    return dict(results)


def clean(text):
    """Keep plain text only, as it ends up in a Markdown card."""
    return " ".join(re.sub(r"[^\w\s.,'’&/()–-]|_", "", text or "").split())


# Positions


def positions(_):
    area = "https://opendata.adsb.fi/api/v3/lat/{}/lon/{}/dist/{}"
    return fetch(area.format(*ORLY_POSITION, AREA_NAUTICAL_MILES))["ac"]


def offset(start, end):
    """Return the kilometres to the east and to the north between two points."""
    east = (end[1] - start[1]) * 111.32 * math.cos(math.radians(start[0]))
    return east, (end[0] - start[0]) * 110.57


def climb_rate(plane):
    return plane.get("baro_rate", plane.get("geom_rate"))


def movement(plane, position):
    """Return "landing", "takeoff", or None if it is not clear."""
    climb = climb_rate(plane)
    track = plane.get("track")
    if climb is None or track is None:
        return None
    to_orly = math.degrees(math.atan2(*offset(position, ORLY_POSITION)))
    # 0 is straight to Orly, 180 is straight away from it
    angle = abs((track - to_orly + 180) % 360 - 180)
    if climb <= -CLIMB and angle < 45:
        return "landing"
    if climb >= CLIMB and angle > 60:
        return "takeoff"
    return None


def aircraft_name(description):
    """AIRBUS A-320neo -> Airbus A320neo."""
    words = clean(description).split()
    words = [w.capitalize() if w.isalpha() and w.isupper() and len(w) > 3 else w for w in words]
    return re.sub(r"\bA-(?=\d)", "A", " ".join(words))


def convert(value, factor=1, step=1):
    """Convert a measure and round it to a step, or return None if it is missing."""
    if not isinstance(value, (int, float)):
        return None
    return round(value * factor / step) * step


def details(plane, known):
    """Return the measures of a plane. The ones it does not send are None."""
    wind_from = plane.get("wd")
    measures = {
        "ground_speed": convert(plane.get("gs"), KNOTS_TO_KMH, 10),
        "air_speed": convert(plane.get("tas"), KNOTS_TO_KMH, 10),
        "climb": convert(climb_rate(plane), FPM_TO_MS),
    }
    # Sent now and then, and these change slowly
    weather = {
        "wind_speed": convert(plane.get("ws"), KNOTS_TO_KMH, 10),
        "wind_from": None if wind_from is None else COMPASS[round(wind_from / 45) % 8],
        "temperature": convert(plane.get("oat")),
    }
    for name, value in weather.items():
        measures[name] = known.get(name) if value is None else value
    return measures


def visible_plane(plane, home, known):
    """Return what to show about a plane, or None if it is not to be shown."""
    callsign = (plane.get("flight") or "").strip()
    feet = plane.get("alt_baro")
    if (
        "lat" not in plane
        or plane.get("seen_pos", 0) > GONE_AFTER
        or not isinstance(feet, (int, float))
        or feet > VISIBLE_FEET
        # Companies fly under three letters and a number, private planes do not
        or not re.fullmatch(r"[A-Z]{3}\d[A-Z0-9]*", callsign)
        # Light aircraft and helicopters
        or plane.get("category") in ("A1", "A7")
    ):
        return None
    position = (plane["lat"], plane["lon"])
    if math.hypot(*offset(home, position)) > VISIBLE_KM:
        return None
    # A plane that levels off for a moment is still landing or taking off
    direction = known.get("movement") or movement(plane, position)
    if not direction:
        return None
    return {
        "flight": callsign,
        "movement": direction,
        "aircraft": aircraft_name(plane.get("desc")) or plane.get("t"),
        "registration": clean(plane.get("r")),
        "height": max(0, convert(feet, 0.3048, 10)),
    } | details(plane, known)


# Company, origin and destination


def city(airport, name):
    """Return the short name of a city, from an adsbdb or hexdb airport."""
    code = airport.get("iata_code") or airport.get("iata")
    if code in CITIES:
        return CITIES[code]
    # Toulouse/Blagnac, Nice, Alpes-Maritimes, Ibiza (Eivissa), Malaga Airport
    name = re.split(r"\s*[,/(]", clean(name))[0]
    return re.sub(r"\s+(International\s+)?Airport$", "", name, flags=re.I) or code


def ask_adsbdb(callsign):
    """Return the company, and the stops as [airport code, city]."""
    company, stops = None, []
    known = fetch(f"{ADSBDB}/callsign/{callsign}")
    if known:
        route = known["response"]["flightroute"]
        company = (route["airline"] or {}).get("name")
        airports = [route.get(stop) for stop in ("origin", "midpoint", "destination")]
        stops = [[a["icao_code"], city(a, a["municipality"])] for a in airports if a]
    if not company:
        known = fetch(f"{ADSBDB}/airline/{callsign[:3]}")
        company = known["response"][0]["name"] if known else None
    return clean(company), stops


def ask_hexdb(callsign):
    """Return the stops as [airport code, city]."""
    known = fetch(f"https://hexdb.io/api/v2/routes/{callsign}")
    return None, [[a["icao"], city(a, a["name"])] for a in known["airports"]] if known else []


def find_route(callsign):
    """Ask for the company and the stops, until a route goes through Orly."""
    route = {"company": None, "stops": [], "complete": True}
    for ask in (ask_adsbdb, ask_hexdb):
        try:
            company, stops = ask(callsign)
        except Exception:  # noqa: BLE001 - a service is down or changed its format
            route["complete"] = False
            continue
        route["company"] = route["company"] or company
        if any(code == ORLY for code, _ in stops):
            route["stops"] = stops
            break
    return route


def other_city(route, direction):
    """Return the origin of a landing or the destination of a take-off.

    The routes are not always right. One that does not go through Orly, or goes
    the other way, is left out.
    """
    stops = route.get("stops", [])
    codes = [code for code, _ in stops]
    if ORLY not in codes:
        return None
    index = codes.index(ORLY) + (-1 if direction == "landing" else 1)
    return stops[index][1] if 0 <= index < len(stops) else None


# Photo


def find_photo(code):
    """Return the link to a photo of a plane, from its transponder code."""
    known = fetch(f"{ADSBDB}/aircraft/{code}")
    link = known["response"]["aircraft"]["url_photo_thumbnail"] if known else None
    return {"link": link if PHOTO.fullmatch(link or "") else None, "complete": True}


# Main


def look_up(item):
    kind, name = item.split()
    return find_route(name) if kind == "route" else find_photo(name)


def load_state():
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    return {"visible": {}, "recent": [], "lookups": {}, "updated": 0} | state


def save_state(state):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(json.dumps(state))
    os.replace(temporary, STATE)


def update(state, home, now):
    """Update the visible and recent planes."""
    visible, lookups = state["visible"], state["lookups"]
    clock = datetime.fromtimestamp(now, TIMEZONE).strftime("%H:%M")

    if CLOSED_UNTIL <= clock < CLOSED_FROM:
        planes = run_all(positions, ["orly"], POSITIONS_TIMEOUT).get("orly")
    else:
        planes = []
    if planes is not None:
        state["updated"] = now

    for plane in planes or []:
        code = plane.get("hex")
        shown = visible_plane(plane, home, visible.get(code, {}))
        if shown:
            visible[code] = visible.get(code, {}) | shown | {"time": clock, "seen": now}

    gone = [code for code, plane in visible.items() if now - plane["seen"] > GONE_AFTER]
    left = sorted((visible.pop(code) for code in gone), key=lambda p: -p["seen"])
    in_sight = {plane["flight"] for plane in visible.values()}
    recent = [p for p in left + state["recent"] if p["flight"] not in in_sight]
    state["recent"] = recent[:RECENT]

    for item in [i for i, found in lookups.items() if now > found["expires"]]:
        del lookups[item]
    wanted = {f"route {plane['flight']}" for plane in visible.values()}
    wanted |= {f"photo {code}" for code in visible}
    missing = wanted - lookups.keys()
    results = run_all(look_up, missing, LOOKUPS_TIMEOUT)
    for item in missing:
        found = results.get(item, {})
        lifetime = LOOKUP_LIFETIME if found.get("complete") else LOOKUP_RETRY
        lookups[item] = found | {"expires": now + lifetime}

    for code, plane in visible.items():
        route = lookups[f"route {plane['flight']}"]
        photo = lookups[f"photo {code}"]
        # Keep what is known if a later lookup fails
        plane["company"] = route.get("company") or plane.get("company")
        plane["city"] = other_city(route, plane["movement"]) or plane.get("city")
        plane["photo"] = photo.get("link") or plane.get("photo")


def main():
    state = load_state()
    try:
        home = (float(sys.argv[1]), float(sys.argv[2]))
    except (IndexError, ValueError):
        # Home Assistant is still starting
        print(json.dumps({"available": False}))
        return
    now = time.time()
    update(state, home, now)
    save_state(state)
    print(
        json.dumps(
            {
                "available": now - state["updated"] < UNAVAILABLE_AFTER,
                "count": len(state["visible"]),
                "visible": sorted(state["visible"].values(), key=lambda p: p["height"]),
                "recent": state["recent"],
            }
        )
    )


if __name__ == "__main__":
    main()
    sys.stdout.flush()
    # Do not wait for a request that is still running
    os._exit(0)
