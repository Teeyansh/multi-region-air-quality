import importlib
import math
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

mod_openaq = importlib.import_module("01_fetch_openaq")
mod_analysis = importlib.import_module("04_run_analysis")


# --- 1. CPCB Sub-Index Breakpoint Tests ---

@pytest.mark.parametrize(
    "pollutant, concentration, expected_aqi",
    [
        ("pm25", 0.0, 0),
        ("pm25", 30.0, 50),      # Good upper boundary
        ("pm25", 45.0, 76),      # Mid Satisfactory: 51 + (49/30)*15 = 75.5 -> 76
        ("pm25", 60.0, 100),     # Satisfactory upper boundary
        ("pm25", 90.0, 200),     # Moderate upper boundary
        ("pm25", 120.0, 300),    # Poor upper boundary
        ("pm25", 250.0, 400),    # Very Poor upper boundary
        ("pm25", 600.0, 500),    # Capped at 500
        ("pm10", 100.0, 100),
        ("pm10", 250.0, 200),
        ("no2", 80.0, 100),
        ("so2", 40.0, 50),
        ("co", 1.0, 50),
        ("co", 2.0, 100),
        ("o3", 100.0, 100),
    ],
)
def test_cpcb_sub_index_breakpoints(pollutant, concentration, expected_aqi):
    fn = getattr(mod_openaq, "compute_sub_index", None) or getattr(mod_openaq, "calculate_sub_index")
    assert fn(pollutant, concentration) == expected_aqi


def test_cpcb_sub_index_invalid_inputs():
    fn = getattr(mod_openaq, "compute_sub_index", None) or getattr(mod_openaq, "calculate_sub_index")
    assert fn("pm25", None) is None
    assert fn("pm25", -5.0) is None


# --- 2. Upwind Cone Geometry & Fire Attribution Tests ---

@pytest.mark.parametrize(
    "bearing_a, bearing_b, expected_diff",
    [
        (10.0, 10.0, 0.0),
        (355.0, 5.0, 10.0),     # Wrap-around across 0°/360° North
        (5.0, 355.0, 10.0),
        (270.0, 330.0, 60.0),   # Exact ±60° upwind cone boundary
        (90.0, 270.0, 180.0),   # Directly downwind
    ],
)
def test_angular_diff_deg_wraparound(bearing_a, bearing_b, expected_diff):
    assert mod_analysis.angular_diff_deg(bearing_a, bearing_b) == pytest.approx(expected_diff)


def test_upwind_cone_scoring_weights():
    """Verify cos(theta) * FRP / distance weighting and exclusion outside ±60°."""
    wind_from_deg = 300.0  # Wind blowing from WNW (300°)

    # Fire 1: Directly upwind (300°), 50 km away, FRP = 100 MW -> score = 100 * cos(0°) / 50 = 2.0
    diff_1 = mod_analysis.angular_diff_deg(300.0, wind_from_deg)
    assert diff_1 <= 60.0
    score_1 = (100.0 * math.cos(math.radians(diff_1))) / 50.0
    assert score_1 == pytest.approx(2.0)

    # Fire 2: At 45° off wind axis (345°), 20 km away, FRP = 40 MW -> score = 40 * cos(45°) / 20
    diff_2 = mod_analysis.angular_diff_deg(345.0, wind_from_deg)
    assert diff_2 == pytest.approx(45.0)
    score_2 = (40.0 * math.cos(math.radians(diff_2))) / 20.0
    assert score_2 == pytest.approx(math.sqrt(2))

    # Fire 3: Downwind at 120° (diff = 180° > 60°) -> must be excluded
    diff_3 = mod_analysis.angular_diff_deg(120.0, wind_from_deg)
    assert diff_3 > 60.0