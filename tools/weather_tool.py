"""Pronóstico del día en Villa María con Open-Meteo. No usa API key."""

from __future__ import annotations

import asyncio
import json
import logging
import urllib.request
from typing import Any

logger = logging.getLogger("jarvis.weather")

_URL = (
    "https://api.open-meteo.com/v1/forecast"
    "?latitude=-32.4075&longitude=-63.2402"
    "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
    "&timezone=America%2FArgentina%2FCordoba"
    "&forecast_days=1"
)


def _fetch() -> dict[str, Any]:
    request = urllib.request.Request(_URL, headers={"User-Agent": "jarvis-personal"})
    with urllib.request.urlopen(request, timeout=12) as response:
        return json.loads(response.read().decode("utf-8"))


async def today_forecast() -> dict[str, Any]:
    try:
        payload = await asyncio.to_thread(_fetch)
        daily = payload.get("daily") or {}
        minimum = daily.get("temperature_2m_min") or [None]
        maximum = daily.get("temperature_2m_max") or [None]
        rain = daily.get("precipitation_probability_max") or [None]
        if minimum[0] is None or maximum[0] is None:
            return {"ok": False, "error": "Open-Meteo no devolvió temperaturas."}
        rain_text = "sin dato de lluvia" if rain[0] is None else f"lluvia {int(rain[0])}%"
        line = (
            f"Villa María: mínima {round(float(minimum[0]))}°C, "
            f"máxima {round(float(maximum[0]))}°C, {rain_text}."
        )
        return {
            "ok": True,
            "line": line,
            "min_c": round(float(minimum[0])),
            "max_c": round(float(maximum[0])),
            "rain_percent": None if rain[0] is None else int(rain[0]),
        }
    except Exception as exc:
        logger.warning("No pude leer el clima: %s", exc)
        return {"ok": False, "error": "No pude leer el clima de Villa María."}
