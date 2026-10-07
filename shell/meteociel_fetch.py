#!/usr/bin/env python3
"""Fetch hourly rain forecasts from Meteociel for Villebon-sur-Yvette.

Scrapes the "Pluie sur 1h" row of the hourly forecast tables for the
configured models, keeps the next 48 hours and stores the result as JSON.

The JSON is refreshed by the "Meteociel - Rain forecast update" automation.
`--query` prints a flat JSON payload used by the command_line sensors.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo

    TZ = ZoneInfo("Europe/Paris")
except Exception:  # pragma: no cover - fallback when tzdata is unavailable
    TZ = None

LOCATION = "Villebon-sur-Yvette"
HORIZON_HOURS = 48
MIN_POINTS = 24
DEFAULT_OUT = "/config/www/meteociel/forecast.json"

MODELS = {
    "wrf": (
        "WRF",
        "https://www.meteociel.fr/previsions-wrf-1h/33176/villebon_sur_yvette.htm",
    ),
    "arome": (
        "AROME",
        "https://www.meteociel.fr/previsions-arome-1h/33176/villebon_sur_yvette.htm",
    ),
    "arpege": (
        "ARPEGE",
        "https://www.meteociel.fr/previsions-arpege-1h/33176/villebon_sur_yvette.htm",
    ),
    "iconeu": (
        "ICON-EU",
        "https://www.meteociel.fr/previsions-iconeu/33176/villebon_sur_yvette.htm",
    ),
    "icond2": (
        "ICON-D2",
        "https://www.meteociel.fr/previsions-icond2/33176/villebon_sur_yvette.htm",
    ),
}

DAY_RE = re.compile(r"^[A-Z][a-z]{2}(\d{2})$")
HOUR_RE = re.compile(r"^(\d{2}):00$")
RAIN_RE = re.compile(r"^(?P<value>[\d.,]+)\s*mm$|^--$")
CELL_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
TAG_RE = re.compile(r"<[^>]+>")


def _is_dst(naive: datetime) -> bool:
    year = naive.year

    def last_sunday(month: int) -> int:
        last = datetime(year, month, 31)
        return 31 - (last.weekday() + 1) % 7

    return datetime(year, 3, last_sunday(3)) <= naive < datetime(year, 10, last_sunday(10))


def _make_aware(naive: datetime) -> datetime:
    if TZ is not None:
        return naive.replace(tzinfo=TZ)
    offset = timedelta(hours=2 if _is_dst(naive) else 1)
    return naive.replace(tzinfo=timezone(offset))


def now_paris() -> datetime:
    if TZ is not None:
        return datetime.now(TZ)
    utc = datetime.now(timezone.utc).replace(tzinfo=None)
    offset = timedelta(hours=2 if _is_dst(utc + timedelta(hours=2)) else 1)
    return (utc + offset).replace(tzinfo=timezone(offset))


def fetch(url: str, timeout: float = 25.0) -> str:
    headers = {"User-Agent": "Mozilla/5.0 (HomeAssistant meteociel_fetch)"}
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout, context=_ssl_context()) as response:
        return response.read().decode("iso-8859-1", errors="replace")


def _ssl_context():
    try:
        import ssl

        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001 - fall back to the default SSL context
        return None


def parse_model(html: str, now: datetime) -> list[tuple[datetime, float]]:
    """Extract (datetime, mm) pairs from the hourly forecast table."""
    base_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    current_day = base_day
    points: list[tuple[datetime, float]] = []

    for row in ROW_RE.findall(html):
        cells = [
            TAG_RE.sub("", cell).replace("&nbsp;", " ").strip()
            for cell in CELL_RE.findall(row)
        ]

        for cell in cells:
            match = DAY_RE.match(cell)
            if match:
                day = int(match.group(1))
                for delta in (0, 1, -1, 2, -2):
                    candidate = base_day + timedelta(days=delta)
                    if candidate.day == day:
                        current_day = candidate
                        break
                break

        hour = None
        for cell in cells:
            match = HOUR_RE.match(cell)
            if match:
                hour = int(match.group(1))
                break
        if hour is None:
            continue

        rain = None
        for cell in cells:
            match = RAIN_RE.match(cell)
            if match:
                rain = (
                    0.0
                    if cell == "--"
                    else float(match.group("value").replace(",", "."))
                )
                break
        if rain is None:
            continue

        points.append((_make_aware(current_day.replace(hour=hour)), rain))

    return points


def _model_stats(points: list[dict]) -> dict:
    total_24h = round(sum(p["mm"] for p in points[:24]), 1)
    total_48h = round(sum(p["mm"] for p in points), 1)
    peak = max(points, key=lambda p: p["mm"])
    return {
        "total_24h": total_24h,
        "total_48h": total_48h,
        "peak_1h": round(peak["mm"], 1),
        "peak_t": peak["t"],
    }


def build_forecast(now: datetime, previous: dict | None = None) -> dict:
    base = now.replace(minute=0, second=0, microsecond=0)
    slots = [base + timedelta(hours=offset) for offset in range(HORIZON_HOURS)]
    slot_ts = [int(slot.timestamp()) for slot in slots]

    series_by_model: dict[str, dict[int, float]] = {}
    models_out: dict[str, dict] = {}

    for key, (label, url) in MODELS.items():
        error = None
        series: dict[int, float] = {}
        try:
            parsed = parse_model(fetch(url), now)
            series = {int(stamp.timestamp()): value for stamp, value in parsed}
            if len(series) < MIN_POINTS:
                raise ValueError(f"only {len(series)} hourly points parsed")
        except Exception as exc:  # noqa: BLE001 - report any fetch/parse failure
            error = str(exc)
            old = (previous or {}).get("models", {}).get(key, {})
            if old.get("points"):
                series = {int(p["t"]): p["mm"] for p in old["points"]}
                error = f"using previous data: {exc}"

        if not series:
            models_out[key] = {
                "label": label,
                "url": url,
                "error": error or "no data",
                "points": [],
            }
            continue

        series_by_model[key] = series
        points = [{"t": ts, "mm": round(series[ts], 1)} for ts in slot_ts if ts in series]
        models_out[key] = {
            "label": label,
            "url": url,
            "error": error,
            "points": points,
            **_model_stats(points),
        }

    ensemble_points = []
    for ts in slot_ts:
        values = [series[ts] for series in series_by_model.values() if ts in series]
        if values:
            ensemble_points.append(
                {
                    "t": ts,
                    "min": round(min(values), 1),
                    "max": round(max(values), 1),
                    "mean": round(sum(values) / len(values), 1),
                }
            )
        else:
            ensemble_points.append({"t": ts, "min": None, "max": None, "mean": None})

    stats = [m for m in models_out.values() if m["points"]]
    totals_24h = [m["total_24h"] for m in stats]
    totals_48h = [m["total_48h"] for m in stats]
    peaks = [m["peak_1h"] for m in stats]
    peak_model = max(stats, key=lambda m: m["peak_1h"]) if stats else None

    ensemble = {
        "points": ensemble_points,
        "total_24h_pessimistic": max(totals_24h) if totals_24h else 0.0,
        "total_24h_optimistic": min(totals_24h) if totals_24h else 0.0,
        "total_48h_pessimistic": max(totals_48h) if totals_48h else 0.0,
        "total_48h_optimistic": min(totals_48h) if totals_48h else 0.0,
        "peak_1h_pessimistic": max(peaks) if peaks else 0.0,
        "peak_t_pessimistic": peak_model["peak_t"] if peak_model else None,
    }

    return {
        "updated": now.isoformat(timespec="seconds"),
        "updated_ts": int(now.timestamp()),
        "location": LOCATION,
        "source": "meteociel.fr",
        "horizon_hours": HORIZON_HOURS,
        "models": models_out,
        "ensemble": ensemble,
    }


def write_json(path: str, payload: dict) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
        handle.write("\n")
    os.replace(tmp_path, path)


def query(path: str) -> None:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}

    ensemble = data.get("ensemble", {}) or {}
    models = {
        key: {
            field: model.get(field)
            for field in ("total_24h", "total_48h", "peak_1h")
        }
        for key, model in (data.get("models", {}) or {}).items()
    }
    payload = {
        "rain_24h_pessimistic": ensemble.get("total_24h_pessimistic") or 0,
        "rain_48h_pessimistic": ensemble.get("total_48h_pessimistic") or 0,
        "rain_48h_optimistic": ensemble.get("total_48h_optimistic") or 0,
        "peak_1h": ensemble.get("peak_1h_pessimistic") or 0,
        "updated": data.get("updated"),
        "models": models,
    }
    print(json.dumps(payload, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Meteociel rain forecast scraper")
    parser.add_argument("--out", default=DEFAULT_OUT, help="output JSON file")
    parser.add_argument(
        "--query",
        action="store_true",
        help="print the sensor payload from the stored JSON and exit",
    )
    args = parser.parse_args(argv)

    if args.query:
        query(args.out)
        return 0

    previous = None
    try:
        with open(args.out, encoding="utf-8") as handle:
            previous = json.load(handle)
    except (OSError, ValueError):
        previous = None

    now = now_paris()
    forecast = build_forecast(now, previous)

    has_data = any(model["points"] for model in forecast["models"].values())
    if not has_data:
        for key, model in forecast["models"].items():
            print(f"{key}: {model['error']}", file=sys.stderr)
        print("no model could be fetched, keeping existing file", file=sys.stderr)
        return 1

    write_json(args.out, forecast)

    for key, model in forecast["models"].items():
        if model["points"]:
            suffix = f"  [{model['error']}]" if model["error"] else ""
            print(
                f"{key:7s} {len(model['points']):2d} points"
                f"  {model['total_48h']:5.1f} mm/48h"
                f"  peak {model['peak_1h']:.1f} mm/h{suffix}"
            )
        else:
            print(f"{key:7s} ERROR: {model['error']}", file=sys.stderr)

    ensemble = forecast["ensemble"]
    print(
        "ensemble"
        f"  48h optimistic {ensemble['total_48h_optimistic']:.1f} mm"
        f"  pessimistic {ensemble['total_48h_pessimistic']:.1f} mm"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
