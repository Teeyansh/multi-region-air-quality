import math

CPCB_BREAKPOINTS: dict[str, list[tuple[float, float, int, int]]] = {
    "pm25": [(0, 30, 0, 50), (30, 60, 51, 100), (60, 90, 101, 200), (90, 120, 201, 300), (120, 250, 301, 400), (250, 500, 401, 500)],
    "pm10": [(0, 50, 0, 50), (50, 100, 51, 100), (100, 250, 101, 200), (250, 350, 201, 300), (350, 430, 301, 400), (430, 1000, 401, 500)],
    "no2": [(0, 40, 0, 50), (40, 80, 51, 100), (80, 180, 101, 200), (180, 280, 201, 300), (280, 400, 301, 400), (400, 1000, 401, 500)],
    "so2": [(0, 40, 0, 50), (40, 80, 51, 100), (80, 380, 101, 200), (380, 800, 201, 300), (800, 1600, 301, 400), (1600, 3000, 401, 500)],
    "co": [(0.0, 1.0, 0, 50), (1.0, 2.0, 51, 100), (2.0, 10.0, 101, 200), (10.0, 17.0, 201, 300), (17.0, 34.0, 301, 400), (34.0, 100.0, 401, 500)],
    "o3": [(0, 50, 0, 50), (50, 100, 51, 100), (100, 168, 101, 200), (168, 208, 201, 300), (208, 748, 301, 400), (748, 1500, 401, 500)],
}


def compute_sub_index(pollutant: str, val: float | None) -> int | None:
    """Compute the CPCB sub-index for a single pollutant concentration."""
    if val is None or (isinstance(val, float) and math.isnan(val)) or val < 0:
        return None
    for bp_lo, bp_hi, i_lo, i_hi in CPCB_BREAKPOINTS.get(pollutant, []):
        if bp_lo <= val <= bp_hi:
            return round(i_lo + ((i_hi - i_lo) / (bp_hi - bp_lo)) * (val - bp_lo))
    return 500


def compute_cpcb_aqi(concentrations: dict[str, float | None]) -> int | None:
    """Return the overall CPCB AQI (maximum sub-index across available pollutants)."""
    sub_indices = [
        idx
        for pollutant, val in concentrations.items()
        if (idx := compute_sub_index(pollutant, val)) is not None
    ]
    return max(sub_indices) if sub_indices else None


def pm25_to_aqi(pm25: float | None) -> int | None:
    """Convert a PM2.5 concentration (µg/m³) into its CPCB sub-index."""
    return compute_sub_index("pm25", pm25)


def aqi_category(aqi: float | int | None) -> str:
    """Map a numeric CPCB AQI value to its official health category."""
    if aqi is None or (isinstance(aqi, float) and math.isnan(aqi)):
        return "Unknown"
    val = int(aqi)
    if val <= 50:
        return "Good"
    if val <= 100:
        return "Satisfactory"
    if val <= 200:
        return "Moderate"
    if val <= 300:
        return "Poor"
    if val <= 400:
        return "Very Poor"
    return "Severe"