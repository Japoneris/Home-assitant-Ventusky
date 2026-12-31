#!/usr/bin/env python3
"""
Parse Ventusky weather HTML into structured JSON.

The HTML embeds a JSON blob inside a <custom-forecast data-forecast='...'> element,
covering 8 days × 8 time slots (01:00, 04:00, 07:00, 10:00, 13:00, 16:00, 19:00, 22:00).
Dates are extracted from <select id="date_selector">.

The <div id="forecast_24"> section contains hour-by-hour data for the next 24 hours,
starting from the current hour.
"""

import json
import re
import sys
from datetime import datetime, timedelta
from bs4 import BeautifulSoup

TIME_SLOTS = ["01:00", "04:00", "07:00", "10:00", "13:00", "16:00", "19:00", "22:00"]


def parse_ventusky_date(date_str: str) -> datetime:
    """Parse a Ventusky selector date.

    The site has used both ``YYYY/MM/DD`` and ``DD/MM/YYYY``. The position of
    the four-digit year decides which format applies, so ambiguous values such
    as ``01/02/2027`` are not guessed.
    """
    value = date_str.strip()
    parts = value.split("/")
    if len(parts) == 3 and len(parts[0]) == 4:
        return datetime.strptime(value, "%Y/%m/%d")
    if len(parts) == 3 and len(parts[2]) == 4:
        return datetime.strptime(value, "%d/%m/%Y")
    for date_format in ("%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value, date_format)
        except ValueError:
            continue
    raise ValueError(f"Unrecognised Ventusky date: {date_str!r}")


def _first_number(text: str) -> float | None:
    """Return the first number in *text*, accepting a comma decimal separator."""
    match = re.search(r"-?\d+(?:[.,]\d+)?", text)
    if not match:
        return None
    return float(match.group().replace(",", "."))


def _convert_temperature(value: float | None, units: dict) -> float | None:
    """Convert a temperature to Celsius."""
    if value is None:
        return None
    unit = (units.get("t") or "°C").strip().lower()
    if unit.startswith("°f") or unit in ("f", "fahrenheit"):
        return round((value - 32) * 5 / 9, 1)
    return value


def _convert_precipitation(value: float | None, units: dict) -> float | None:
    """Convert precipitation to millimetres."""
    if value is None:
        return None
    unit = (units.get("ws") or "mm").strip().lower()
    if "inch" in unit or unit in ('"', "in", "inches"):
        return round(value * 25.4, 2)
    return value


def _convert_wind(value: float | None, units: dict) -> float | None:
    """Convert wind speed to km/h."""
    if value is None:
        return None
    unit = (units.get("s") or "km/h").strip().lower().replace(" ", "")
    if "mph" in unit:
        return round(value * 1.609344, 1)
    if "m/s" in unit:
        return round(value * 3.6, 1)
    return value


def parse_weather_html(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    # --- Extract dates from the day selector ---
    date_map = {}  # "d_1" -> "01/01/2027" (or "YYYY/MM/DD" on older pages)
    date_selector = soup.find("select", id="date_selector")
    if date_selector:
        for option in date_selector.find_all("option"):
            value = option.get("value")
            if value:
                text = option.get_text(" ", strip=True)
                match = re.search(r"\d{1,4}/\d{1,2}/\d{1,4}", text)
                date_map[f"d_{value}"] = match.group(0) if match else text

    # --- Extract embedded forecast JSON ---
    forecast_elem = soup.find("custom-forecast")
    if not forecast_elem:
        raise ValueError("Could not find <custom-forecast> element in the HTML.")

    raw_json = forecast_elem.get("data-forecast")
    if not raw_json:
        raise ValueError("<custom-forecast> element has no data-forecast attribute.")

    raw = json.loads(raw_json)

    units = raw.get("units", {})
    s_desc = raw.get("sDesc", {})  # weather code -> description

    # --- Build structured output ---
    forecast_days = []

    for day_key in sorted(k for k in raw if k.startswith("d_")):
        day_data = raw[day_key]
        date_raw = date_map.get(day_key)
        date_dt = parse_ventusky_date(date_raw) if date_raw else None
        date = date_dt.strftime("%Y/%m/%d") if date_dt else "unknown"

        # "sr" is always in mm; "srd" is the display string in the page's units.
        slots = []
        for i, time in enumerate(TIME_SLOTS):
            weather_code = day_data["s"][i]
            # Negative codes are nighttime variants of the same condition
            is_night = weather_code < 0
            desc_key = str(abs(weather_code))
            slots.append({
                "time": time,
                "temperature_c": _convert_temperature(day_data["td"][i], units),
                "weather_code": weather_code,
                "weather_description": s_desc.get(desc_key, "unknown"),
                "is_night": is_night,
                "precipitation_mm": day_data["sr"][i],
                "precipitation_probability_pct": day_data["rp"][i],
                "wind_speed_kmh": _convert_wind(day_data["vsd"][i], units),
                "wind_gust_kmh": _convert_wind(day_data.get("vg", [None] * 8)[i], units),
                "wind_direction_deg": day_data["vd45"][i],
                "wind_direction": day_data["vdId"][i],
            })

        forecast_days.append({
            "day": day_key,
            "date": date,
            "hourly": slots,
        })

    return {
        "location": _extract_location(soup),
        # Values are normalised to metric; report the units actually used.
        "units": {
            "temperature": "°C",
            "precipitation": "mm",
            "wind_speed": "km/h",
        },
        "hourly_24h": _parse_hourly_24h(soup, date_map, units),
        "forecast": forecast_days,
    }


def _parse_hourly_24h(soup: BeautifulSoup, date_map: dict, units: dict) -> list:
    """Parse the next-24-hours table from <div id='forecast_24'>."""
    section = soup.find("div", id="forecast_24")
    if not section:
        return []

    table = section.find("table")
    if not table:
        return []

    # Derive today's date from d_1 (tomorrow) minus 1 day
    today = None
    tomorrow = None
    if "d_1" in date_map:
        tomorrow = parse_ventusky_date(date_map["d_1"])
        today = tomorrow - timedelta(days=1)

    # Parse time headers; detect which slots belong to "tomorrow"
    headers = []
    for th in table.find("thead").find_all("th"):
        time_str = th.get_text(separator=" ").strip()
        is_tomorrow = "tomorrow" in time_str
        hour = time_str.split()[0]  # e.g. "14:00"
        date = tomorrow if is_tomorrow else today
        headers.append({
            "time": hour,
            "date": date.strftime("%Y/%m/%d") if date else "unknown",
        })

    # Parse each cell in the single tbody row
    row = table.find("tbody").find("tr")
    cells = row.find_all("td")

    slots = []
    for i, td in enumerate(cells):
        header = headers[i] if i < len(headers) else {"time": "??:??", "date": "unknown"}

        img = td.find("img")
        weather_desc = img["alt"] if img else "unknown"

        temp_div = td.find("div", class_=re.compile(r"temperature_line"))
        temp_text = temp_div.get_text(strip=True) if temp_div else ""
        temp_c = _convert_temperature(_first_number(temp_text), units)

        spans = td.find_all("span")
        precip_raw = None
        precip_pct = None
        for span in spans:
            text = span.get_text(strip=True)
            lowered = text.lower()
            if "mm" in lowered or "inch" in lowered:
                precip_raw = _first_number(text)
            elif "%" in text:
                m = re.search(r"\d+", text)
                precip_pct = int(m.group()) if m else None
        precip_mm = _convert_precipitation(precip_raw, units)

        wind_div = td.find("div", class_=re.compile(r"wind_ico"))
        wind_dir = wind_div.get_text(strip=True) if wind_div else None
        wind_deg = None
        if wind_div:
            m = re.search(r"arrow_(\d+)", " ".join(wind_div.get("class", [])))
            wind_deg = int(m.group(1)) if m else None

        speed_divs = td.find_all("div")
        wind_raw = None
        for div in speed_divs:
            text = div.get_text(strip=True)
            lowered = text.lower()
            if "km/h" in lowered or "mph" in lowered or "m/s" in lowered:
                wind_raw = _first_number(text)
                break
        wind_speed_kmh = _convert_wind(wind_raw, units)

        slots.append({
            "date": header["date"],
            "time": header["time"],
            "weather_description": weather_desc,
            "temperature_c": temp_c,
            "precipitation_mm": precip_mm,
            "precipitation_probability_pct": precip_pct,
            "wind_direction": wind_dir,
            "wind_direction_deg": wind_deg,
            "wind_speed_kmh": wind_speed_kmh,
        })

    return slots


def _extract_location(soup: BeautifulSoup) -> str:
    """Try to extract location name from the page title."""
    title = soup.find("title")
    if title:
        # Title format: "Weather - Sartrouville - 14-Day Forecast & Rain | Ventusky"
        parts = title.text.split(" - ")
        if len(parts) >= 2:
            return parts[1].strip()
    return "unknown"


def main():
    html_path = sys.argv[1] if len(sys.argv) > 1 else "test.html"
    output_path = sys.argv[2] if len(sys.argv) > 2 else "weather.json"

    with open(html_path, encoding="utf-8") as f:
        html = f.read()

    result = parse_weather_html(html)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)

    print(f"Parsed {len(result['forecast'])} days → {output_path}")
    print(f"Location: {result['location']}")
    print(f"Date range: {result['forecast'][0]['date']} to {result['forecast'][-1]['date']}")


if __name__ == "__main__":
    main()
