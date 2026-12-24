#!/usr/bin/env python3
"""Estimate the chance that the river passes 2.0 m, hour by hour for 48 hours.

1. Work out how wet the ground is, from the rain of the last three months.
2. Run a river model on about 120 rain forecasts, from the level measured now.
3. Add the errors the model made in the past to each result. The chance is the
   share of the results above 2.0 m.

The river model and its errors are in flood_model.json, learned once from
hourly river levels and official rain gauges.

- River level: https://hubeau.eaufrance.fr and https://www.vigicrues.gouv.fr
- Rain: https://open-meteo.com (free for personal use, needs a link on the
  dashboard), and the models that meteociel_fetch.py has downloaded

This is a home estimate, not an official warning.

The river station comes from Home Assistant as an argument, so it stays out of
this repository. Rain is asked for around that station, not at home.

`--update` is run by the "Flood - Forecast update" automation.
`--query` prints the last forecast for the command_line sensors.

Usage: flood_forecast.py --update <station> <rain at home in the last hour, mm>
       flood_forecast.py --query
"""

from __future__ import annotations

import gzip
import json
import math
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from bisect import bisect_right
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

LIMIT = 2.0
HOURS = 48
PAST_DAYS = 92
TIMEZONE = ZoneInfo("Europe/Paris")

MODEL = Path(__file__).with_name("flood_model.json")
FORECAST = Path("/config/flood/forecast.json")
# One line per forecast, to compare it later with what the river did
HISTORY = Path("/config/flood/history.jsonl")
HISTORY_SIZE = 10_000_000
RECENT_HISTORY = 200_000
GRAPH = Path("/config/www/flood/forecast.svg")
GRAPH_URL = "/local/flood/forecast.svg"
METEOCIEL = Path("/config/www/meteociel/forecast.json")
# In memory, to spare the SD card. It starts empty when Home Assistant restarts.
ANSWERS = Path("/dev/shm/flood_forecast.json")

# Rain forecasts, and the share of the result each group makes
RECENT_RAIN = ("meteofrance_arome_france_hd", "icon_d2")
SINGLE_MODELS = (
    "meteofrance_arome_france_hd",
    "meteofrance_arpege_europe",
    "icon_d2",
    "icon_eu",
    "ecmwf_ifs025",
    "gfs_seamless",
)
ENSEMBLES = ("icon_d2", "icon_eu", "ecmwf_ifs025")
SHARES = {"models": 0.3, "meteociel": 0.1} | dict.fromkeys(ENSEMBLES, 0.2)
# Storms often land a few kilometres off, so rain forecast nearby counts too
NEARBY_SHARE = 0.3

# Home Assistant stops the command after 60 seconds
REQUEST_TIMEOUT = 12
ATTEMPTS = 2
# When a service is down, its last answer is used for this long, in seconds
ANSWER_LIFETIME = 12 * 3600
LEVEL_LIFETIME = 12 * 3600
# After this long without a new forecast, the sensors are unavailable
FORECAST_LIFETIME = 3 * 3600

# From this chance on, the forecast says when the river would pass the limit
WORTH_A_TIME = 0.05
# Half of the likely range, in metres
HIGH_CONFIDENCE = 0.1
MEDIUM_CONFIDENCE = 0.25
CONFIDENCE = ("low", "medium", "high")

# Colours that can be read on both the light and the dark theme
INK = "#7d7d7d"
LEVEL_COLOUR = "#257de0"
CHANCE_COLOUR = "#e76624"


def fetch(url):
    """Return the JSON of a page."""
    headers = {"User-Agent": "home-dashboard/1.0", "Accept-Encoding": "gzip"}
    request = urllib.request.Request(url, headers=headers)
    for attempt in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                body = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except (OSError, ValueError):
            if attempt == ATTEMPTS - 1:
                raise


def fetch_all(urls):
    """Fetch all pages at once. Failed ones are left out."""
    answers = {}

    def run(name, url):
        try:
            answers[name] = fetch(url)
        except Exception as error:  # noqa: BLE001 - a service is down
            print(f"{name}: {error}", file=sys.stderr)

    threads = [threading.Thread(target=run, args=item, daemon=True) for item in urls.items()]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + ATTEMPTS * REQUEST_TIMEOUT + 2
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    return dict(answers)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text)
    os.replace(temporary, path)


def mean(values):
    known = [value for value in values if value is not None]
    return sum(known) / len(known) if known else None


def interpolate(x, xs, ys):
    """Read a curve given by its points. Flat before the first and after the last."""
    i = bisect_right(xs, x)
    if i == 0:
        return ys[0]
    if i == len(xs):
        return ys[-1]
    return ys[i - 1] + (ys[i] - ys[i - 1]) * (x - xs[i - 1]) / (xs[i] - xs[i - 1])


# What the services give


def hubeau(path, **options):
    return (
        "https://hubeau.eaufrance.fr/api/v2/hydrometrie/"
        f"{path}?{urllib.parse.urlencode(options, safe=',')}"
    )


def vigicrues(station):
    return (
        "https://www.vigicrues.gouv.fr/services/observations.json/index.php?"
        f"CdStationHydro={station}&GrdSerie=H&FormatDate=iso"
    )


def open_meteo(host, position, offsets, **options):
    latitude, longitude = position
    options |= {
        "latitude": ",".join(f"{latitude + north:.3f}" for north, _ in offsets),
        "longitude": ",".join(f"{longitude + east:.3f}" for _, east in offsets),
        "hourly": "precipitation",
        "timezone": "GMT",
        "timeformat": "unixtime",
    }
    return f"https://{host}?{urllib.parse.urlencode(options, safe=',')}"


def rain_urls(position, basin, everywhere):
    forecast, ensemble = "api.open-meteo.com/v1/forecast", "ensemble-api.open-meteo.com/v1/ensemble"
    urls = {
        "past": open_meteo(
            forecast,
            position,
            basin,
            models=",".join(RECENT_RAIN),
            past_days=PAST_DAYS,
            forecast_days=1,
        ),
        "models": open_meteo(
            forecast, position, everywhere, models=",".join(SINGLE_MODELS), forecast_days=4
        ),
    }
    for name in ENSEMBLES:
        urls[name] = open_meteo(ensemble, position, everywhere, models=name, forecast_days=4)
    return urls


def rain_series(answer, offsets):
    """Return the rain of each forecast, by place and by hour."""
    series = {}
    for offset, place in zip(offsets, answer):
        hourly = place["hourly"]
        for name, values in hourly.items():
            if name != "time":
                series.setdefault(name, {})[offset] = dict(zip(hourly["time"], values))
    return list(series.values())


def timestamp(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def measured_levels(answers):
    """Return the measured levels as (time, metres), from the most up-to-date service."""
    hubeau_rows = (answers.get("hubeau") or {}).get("data")
    vigicrues_rows = ((answers.get("vigicrues") or {}).get("Serie") or {}).get("ObssHydro")
    found = []
    for rows, when, level, unit in (
        (hubeau_rows, "date_obs", "resultat_obs", 0.001),
        (vigicrues_rows, "DtObsHydro", "ResObsHydro", 1),
    ):
        levels = []
        for row in rows or []:
            try:
                levels.append((timestamp(row[when]), float(row[level]) * unit))
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
        # The station sometimes sends an impossible value, such as 301 m instead of 0.30 m
        found.append(sorted(row for row in levels if 0 < row[1] < 10))
    levels = max(found, key=lambda rows: rows[-1][0] if rows else 0)
    # Leave out a value that is far from the ones just before and after it
    kept = []
    for i, (when, level) in enumerate(levels):
        around = levels[max(0, i - 1) : i] + levels[i + 1 : i + 2]
        if any(abs(level - other) < 0.5 for _, other in around):
            kept.append((when, level))
    return kept


# River model


def evaporation(hour, model):
    moment = datetime.fromtimestamp(hour, timezone.utc)
    curve = model["evaporation"]
    return curve["mm_per_day_by_month"][moment.month - 1] * curve["share_by_hour"][moment.hour]


def advance(stores, lower, upper, evaporated, river):
    """Move the river by one hour, with the rain of that hour in mm. Return its level.

    `lower` is the rain on the towns near the station, `upper` on the countryside.
    """
    soil, fast_1, fast_2, slow_1, slow_2, slow_3, ground, storm_1, storm_2 = stores
    wet = min(max(soil / river["soil_mm"], 0), 1)
    if lower > 0 or upper > 0:
        # The wetter the soil, the more rain runs off
        runoff = upper * wet ** river["soil_curve"]
        soil += upper - runoff
        slow_1 += runoff * (1 - river["quick_share"])
        fast_1 += river["paved_share"] * lower + runoff * river["quick_share"]
        intense = lower - river["storm_from_mm"] * (1 - river["storm_wet"] * wet)
        storm_1 += river["storm_share"] * max(intense, 0)
    soil = min(max(soil - evaporated * wet, 0), river["soil_mm"])

    drained = river["drain_rate"] * soil
    soil -= drained
    ground += drained
    flow = ground * river["ground_rate"]
    ground -= flow

    rate = river["storm_rate"]
    moved = storm_1 * rate
    storm_1 -= moved
    storm_2 += moved
    moved = storm_2 * rate
    storm_2 -= moved
    flow += moved

    rate = river["fast_rate"]
    moved = fast_1 * rate
    fast_1 -= moved
    fast_2 += moved
    moved = fast_2 * rate
    fast_2 -= moved
    flow += moved

    rate = river["slow_rate"]
    moved = slow_1 * rate
    slow_1 -= moved
    slow_2 += moved
    moved = slow_2 * rate
    slow_2 -= moved
    slow_3 += moved
    moved = slow_3 * rate
    slow_3 -= moved
    flow += moved

    stores[:] = soil, fast_1, fast_2, slow_1, slow_2, slow_3, ground, storm_1, storm_2
    return river["lowest_m"] + river["level_scale"] * max(flow, 0) ** river["level_power"]


def expected_levels(stores, modelled, measured, rain, model):
    """Return the levels after the last measure, for one rain forecast.

    `rain` is a list of (lower, upper, evaporation), one for each hour.
    """
    stores, start = list(stores), model["start"]
    gap, levels = measured - modelled, []
    for lead, (lower, upper, evaporated) in enumerate(rain, 1):
        level = advance(stores, lower, upper, evaporated, model["river"])
        # Start from the measured level. The gap with the model then fades away.
        if gap > 0:
            level += gap * math.exp(-lead / start["above_hours"])
        else:
            rise = max(level - modelled, 0) / start["below_fades_over_m"]
            level += gap * math.exp(-lead / start["below_hours"]) / (1 + rise)
        levels.append(level)
    return levels


# Chances


class Mix:
    """Possible levels and how likely they are, counted by centimetre."""

    SIZE = 800

    def __init__(self):
        self.counts = [0.0] * self.SIZE

    def add(self, centre, spread, errors, weights):
        counts, last = self.counts, self.SIZE - 1
        for error, weight in zip(errors, weights):
            place = int((centre + spread * error) * 100)
            counts[0 if place < 0 else last if place > last else place] += weight

    def level(self, share):
        """Return the level that this share of the results stays under."""
        wanted, total = share * sum(self.counts), 0
        for place, count in enumerate(self.counts):
            total += count
            if total >= wanted:
                break
        return (place + 0.5) / 100


def chance_above(centre, spread, errors, quantiles):
    needed = (LIMIT - centre) / spread
    if needed <= errors[0]:
        return 1
    return 1 - interpolate(needed, errors, quantiles) if needed < errors[-1] else 0


def combine(paths, measured, late, model):
    """Turn the levels of all rain forecasts into chances and likely ranges.

    `paths` is a list of (weight, levels). The levels start after the last
    measure, which is `late` hours old.
    """
    known = model["errors"]
    by_hour, by_peak = known["hour"], known["peak"]
    quantiles, base = known["quantiles"], known["from_m"]
    edges = [0] + [(a + b) / 2 for a, b in zip(quantiles, quantiles[1:])] + [1]
    shares = [b - a for a, b in zip(edges, edges[1:])]

    # The further ahead, and the higher the river now, the larger the errors
    leads, lead_hours = range(1, late + HOURS + 1), by_hour["lead_hours"]
    floor, by_level, by_level_now = (
        [interpolate(lead, lead_hours, by_hour[name]) for lead in leads]
        for name in ("floor", "by_level", "by_level_now")
    )
    height = max(measured - base, 0)
    fixed = [low**2 + (share * height) ** 2 for low, share in zip(floor, by_level_now)]

    total = sum(weight for weight, _ in paths)
    levels, chances = [Mix() for _ in range(HOURS)], [0.0] * HOURS
    peaks, peak_chance = Mix(), 0.0
    for weight, path in paths:
        weight /= total
        weights = [weight * share for share in shares]
        lowest, highest, highest_climb, highest_chance = measured, 0, 0, 0
        for i, level in enumerate(path):
            lowest = min(lowest, level)
            if i < late:
                continue
            climb = level - lowest
            centre = level + interpolate(climb, known["climb_m"], by_hour["average"])
            spread = math.sqrt(
                fixed[i]
                + (by_level[i] * max(level - base, 0)) ** 2
                + (by_hour["by_climb"] * (1 - math.exp(-climb))) ** 2
            )
            errors = by_hour["rising" if climb > known["calm_until_m"] else "calm"]
            levels[i - late].add(centre, spread, errors, weights)
            chance = chance_above(centre, spread, errors, quantiles)
            chances[i - late] += weight * chance
            highest_chance = max(highest_chance, chance)
            highest = max(highest, level)
            highest_climb = max(highest_climb, climb)

        climb = highest_climb
        centre = highest + interpolate(climb, known["climb_m"], by_peak["average"])
        spread = math.sqrt(
            by_peak["floor"] ** 2
            + (by_peak["by_level"] * max(highest - base, 0)) ** 2
            + (by_peak["by_climb"] * (1 - math.exp(-climb))) ** 2
        )
        errors = by_peak["rising" if climb > known["calm_until_m"] else "calm"]
        peaks.add(centre, spread, errors, weights)
        peak_chance += weight * max(chance_above(centre, spread, errors, quantiles), highest_chance)
    return levels, chances, peaks, peak_chance


def likely(mix):
    return [round(mix.level(share), 2) for share in (0.5, 0.1, 0.9)]


# Forecast


def zones(rain, offsets, hour):
    """Return the rain of an hour on the lower and upper zones."""
    return [
        mean(rain[tuple(offset)].get(hour) for offset in offsets[zone])
        for zone in ("lower", "upper")
    ]


def past_rain(answer, basin, offsets, hours, home, model):
    """Return the rain on both zones for each past hour, with the gauge of the house."""
    services, gauge, result = rain_series(answer, basin), model["home_gauge"], []
    for hour in hours:
        by_service = [zones(service, offsets, hour) for service in services]
        rain = [mean(zone) or 0 for zone in zip(*by_service)]
        if home.get(hour) is not None:
            for zone, share in enumerate((gauge["lower_share"], gauge["upper_share"])):
                rain[zone] += share * (gauge["factor"] * home[hour] - rain[zone])
        result.append(rain)
    return result


def rain_forecasts(answers, everywhere, offsets, hours):
    """Return (group, weight in the group, rain on both zones for each hour)."""
    forecasts = []
    for group in ("models", *ENSEMBLES):
        for series in rain_series(answers.get(group, []), everywhere):
            basin = [zones(series, offsets, hour) for hour in hours]
            forecasts.append((group, 1 - NEARBY_SHARE, basin))
            for offset in offsets["nearby"]:
                nearby = [[series[tuple(offset)].get(hour)] * 2 for hour in hours]
                forecasts.append((group, NEARBY_SHARE / len(offsets["nearby"]), nearby))
    for forecast in answers.get("meteociel", {}).get("models", {}).values():
        rain = {point["t"]: point["mm"] for point in forecast.get("points") or []}
        forecasts.append(("meteociel", 1, [[rain.get(hour)] * 2 for hour in hours]))

    # Some models stop a few hours before the end: go on with one that does not
    def missing(forecast):
        return sum(None in rain for rain in forecast[2])

    complete = [forecast[2] for forecast in forecasts if not missing(forecast)]
    usable = [forecast for forecast in forecasts if missing(forecast) <= HOURS / 4]
    for i, (_, _, rain) in enumerate(usable):
        for h, both in enumerate(rain):
            if None in both:
                rain[h] = complete[i % len(complete)][h] if complete else [0, 0]
    return usable


def forecast(answers, home, now, model):
    """Return the forecast from the answers of all services.

    `home` is the rain measured at home by hour, `now` the current time.
    """
    offsets = model["offsets_from_station"]
    basin, everywhere = places(offsets)
    this_hour = int(now // 3600) * 3600

    levels = measured_levels(answers)
    if not levels or now - levels[-1][0] > LEVEL_LIFETIME:
        raise ValueError("no recent river level")
    if "past" not in answers:
        raise ValueError("no recent rain")
    last = int(levels[-1][0] // 3600) * 3600
    late = max(0, (this_hour - last) // 3600)
    measured = max(level for when, level in levels if when > levels[-1][0] - 3600)

    # From three months ago to the last measure
    past = range(this_hour - PAST_DAYS * 86400, this_hour + 1, 3600)
    measured_rain = past_rain(answers["past"], basin, offsets, past, home, model)
    rain = [(*both, evaporation(hour, model)) for hour, both in zip(past, measured_rain)]
    month = datetime.fromtimestamp(past[0], timezone.utc).month
    stores, modelled = [model["soil_mm_by_month"][month - 1]] + [0.0] * 8, 0
    for weather in rain[: len(rain) - late]:
        modelled = advance(stores, *weather, model["river"])

    ahead = [this_hour + 3600 * lead for lead in range(1, HOURS + 1)]
    evaporated = [evaporation(hour, model) for hour in ahead]
    forecasts = rain_forecasts(answers, everywhere, offsets, ahead)
    if not forecasts:
        raise ValueError("no rain forecast")
    sizes = {}
    for group, weight, _ in forecasts:
        sizes[group] = sizes.get(group, 0) + weight
    paths = []
    for group, weight, future in forecasts:
        hours = rain[len(rain) - late :] if late else []
        hours = hours + [(*both, e) for both, e in zip(future, evaporated)]
        path = expected_levels(stores, modelled, measured, hours, model)
        paths.append((SHARES[group] * weight / sizes[group], path))

    levels_ahead, chances, peaks, peak_chance = combine(paths, measured, late, model)

    # Late or missing data makes the forecast less sure than its range says
    doubts = (late > 2) + (len(sizes) < 3)

    def confidence(low, high):
        half = (high - low) / 2
        return CONFIDENCE[max(0, (half < HIGH_CONFIDENCE) + (half < MEDIUM_CONFIDENCE) - doubts)]

    rows = []
    for hour, mix, chance in zip(ahead, levels_ahead, chances):
        level, low, high = likely(mix)
        day, clock = local(hour)[:16].split("T")
        rows.append(
            {
                "day": day,
                "hour": clock,
                "chance": round(100 * chance),
                "level": level,
                "low": low,
                "high": high,
                "confidence": confidence(low, high),
            }
        )
    peak, peak_low, peak_high = likely(peaks)
    # The river most likely passes the limit when the chance has made half of its climb
    passing = next(i for i in range(HOURS) if chances[i] >= max(chances) / 2)
    highest = max(range(HOURS), key=lambda i: rows[i]["level"])
    return {
        "updated": local(now),
        "measured": round(measured, 2),
        "measured_time": local(levels[-1][0]),
        "chance": round(100 * peak_chance),
        "passing_time": local(ahead[passing]) if peak_chance >= WORTH_A_TIME else None,
        "peak": peak,
        "peak_low": peak_low,
        "peak_high": peak_high,
        "peak_time": local(ahead[highest]),
        "confidence": confidence(peak_low, peak_high),
        "forecasts": sum(1 for _, weight, _ in forecasts if weight > NEARBY_SHARE),
        "missing": sorted(SHARES.keys() - sizes.keys()),
        "hours": rows,
    }


def local(when):
    return datetime.fromtimestamp(when, TIMEZONE).isoformat(timespec="minutes")


def places(offsets):
    """Return the points of the river's basin, and those plus the ones nearby."""
    basin = list(dict.fromkeys(tuple(offset) for offset in offsets["lower"] + offsets["upper"]))
    return basin, basin + [tuple(offset) for offset in offsets["nearby"]]


# Graph


def graph(result):
    """Draw the level and the chance for the next 48 hours."""
    left, right, width = 38, 392, 400
    level_top, level_bottom, chance_top, chance_bottom = 30, 170, 212, 272
    rows = result["hours"]
    highest = max(LIMIT + 0.25, max(row["high"] for row in rows) + 0.15)
    step = 0.5 if highest < 3.2 else 1

    def x(i):
        return round(left + (right - left) * i / (HOURS - 1), 1)

    def y(level):
        return round(level_bottom - (level_bottom - level_top) * level / highest, 1)

    def text(horizontal, vertical, words, anchor="start", bold=False):
        weight = ' font-weight="600"' if bold else ""
        place = f'x="{horizontal}" y="{vertical}" text-anchor="{anchor}"'
        return f"<text {place}{weight}>{words}</text>"

    def line(x1, y1, x2, y2, style):
        return f'<path d="M{x1} {y1}L{x2} {y2}" stroke="{INK}" {style}/>'

    grid = 'stroke-width="1" stroke-opacity="0.3"'
    parts = [
        text(0, 14, "Expected level and likely range", bold=True),
        text(0, 196, "Chance of being above 2.0 m", bold=True),
    ]
    for i in range(int(highest / step) + 1):
        level = i * step
        if level != LIMIT:
            parts.append(line(left, y(level), right, y(level), grid))
        parts.append(text(left - 6, y(level) + 4, f"{level:g} m", "end", bold=level == LIMIT))
    for percent in (0, 50, 100):
        height = chance_bottom - (chance_bottom - chance_top) * percent / 100
        parts.append(line(left, height, right, height, grid))
        parts.append(text(left - 6, height + 4, f"{percent}%", "end"))
    for i, row in enumerate(rows):
        if row["hour"] not in ("00:00", "12:00"):
            continue
        parts.append(line(x(i), level_top, x(i), level_bottom, grid))
        parts.append(line(x(i), chance_top, x(i), chance_bottom, grid))
        if left + 12 < x(i) < right - 12:
            day = datetime.fromisoformat(row["day"])
            label = f"{day:%a} {day.day}" if row["hour"] == "00:00" else row["hour"]
            parts.append(text(x(i), chance_bottom + 17, label, "middle"))

    upper = " ".join(f"{x(i)},{y(row['high'])}" for i, row in enumerate(rows))
    lower = " ".join(f"{x(i)},{y(row['low'])}" for i, row in reversed(list(enumerate(rows))))
    middle = " ".join(f"{x(i)},{y(row['level'])}" for i, row in enumerate(rows))
    parts.append(f'<polygon points="{upper} {lower}" fill="{LEVEL_COLOUR}" fill-opacity="0.25"/>')
    parts.append(line(left, y(LIMIT), right, y(LIMIT), 'stroke-width="1.5" stroke-dasharray="6 4"'))
    parts.append(
        f'<polyline points="{middle}" fill="none" stroke="{LEVEL_COLOUR}" stroke-width="2" '
        'stroke-linejoin="round" stroke-linecap="round"/>'
    )
    for i, row in enumerate(rows):
        height = (chance_bottom - chance_top) * row["chance"] / 100
        if height:
            parts.append(
                f'<rect x="{x(i) - 2.75}" y="{chance_bottom - height:.1f}" width="5.5" '
                f'height="{height:.1f}" fill="{CHANCE_COLOUR}"/>'
            )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} 294" fill="{INK}" '
        'font-family="Roboto, -apple-system, Helvetica, Arial, sans-serif" font-size="12">'
        f"{''.join(parts)}</svg>\n"
    )


# Commands


def home_rain(rain_gauge, this_hour):
    """Return the rain measured at home by hour, from past runs and this one."""
    rain = {}
    try:
        with HISTORY.open("rb") as handle:
            handle.seek(max(0, HISTORY.stat().st_size - RECENT_HISTORY))
            rows = handle.read().decode(errors="ignore").splitlines()
    except OSError:
        rows = []
    for row in rows:
        try:
            row = json.loads(row)
            if row["rain_at_home"] is not None:
                rain[row["hour"]] = row["rain_at_home"]
        except (ValueError, KeyError, TypeError):
            # The first line can be cut
            continue
    try:
        value = float(rain_gauge)
    except ValueError:
        return rain
    if 0 <= value < 150:
        rain[this_hour] = value
    return rain


def keep_history(result, rain_at_home, this_hour):
    row = {
        "hour": this_hour,
        "rain_at_home": rain_at_home,
        "measured": result["measured"],
        "chance": result["chance"],
        "peak": [result["peak"], result["peak_low"], result["peak_high"]],
        "chances": [hour["chance"] for hour in result["hours"]],
        "levels": [hour["level"] for hour in result["hours"]],
    }
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    if HISTORY.exists() and HISTORY.stat().st_size > HISTORY_SIZE:
        rows = HISTORY.read_text().splitlines(keepends=True)
        write(HISTORY, "".join(rows[len(rows) // 2 :]))
    with HISTORY.open("a") as handle:
        handle.write(json.dumps(row, separators=(",", ":")) + "\n")


def update(station, rain_gauge):
    now = time.time()
    this_hour = int(now // 3600) * 3600
    model = json.loads(MODEL.read_text())
    basin, everywhere = places(model["offsets_from_station"])

    known = read_json(FORECAST)
    if not re.fullmatch(r"[A-Z]\d{9}", station):
        # Home Assistant hides it while the river sensor is unavailable
        station = known.get("station")
        if not station:
            raise ValueError("the river station is not known yet")
    position = known.get("position") if known.get("station") == station else None
    if not position:
        url = hubeau("referentiel/stations", code_station=station, format="json")
        place = fetch(url)["data"][0]
        position = [place["latitude_station"], place["longitude_station"]]

    urls = rain_urls(position, basin, everywhere) | {
        "hubeau": hubeau(
            "observations_tr",
            code_entite=station,
            grandeur_hydro="H",
            size=100,
            sort="desc",
            fields="date_obs,resultat_obs",
        ),
        "vigicrues": vigicrues(station),
    }
    fresh = {name: {"time": now, "answer": answer} for name, answer in fetch_all(urls).items()}
    kept = {
        name: old
        for name, old in read_json(ANSWERS).items()
        if name in urls and now - old["time"] < ANSWER_LIFETIME
    } | fresh
    write(ANSWERS, json.dumps(kept))
    answers = {name: old["answer"] for name, old in kept.items()}
    answers["meteociel"] = read_json(METEOCIEL)

    home = home_rain(rain_gauge, this_hour)
    result = forecast(answers, home, now, model)
    result |= {"station": station, "position": position}
    result["graph"] = f"{GRAPH_URL}?v={int(now)}"
    write(GRAPH, graph(result))
    write(FORECAST, json.dumps(result))
    keep_history(result, home.get(this_hour), this_hour)


def query():
    result = read_json(FORECAST)
    age = time.time() - timestamp(result["updated"]) if result else FORECAST_LIFETIME
    hidden = {"station", "position"}
    shown = {name: value for name, value in result.items() if name not in hidden}
    print(json.dumps(shown | {"available": age < FORECAST_LIFETIME}))


def main():
    if sys.argv[1:] == ["--query"]:
        query()
        return
    if len(sys.argv) != 4 or sys.argv[1] != "--update":
        sys.exit(__doc__)
    try:
        update(sys.argv[2], sys.argv[3])
    except Exception as error:  # noqa: BLE001 - the last forecast stays until it is too old
        sys.exit(f"No new flood forecast: {type(error).__name__}: {error}")


if __name__ == "__main__":
    main()
