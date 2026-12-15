"""Tests for reading county attributes straight from a shapefile.

These need numpy, pyogrio and shapely, which the ingest extra provides; they
are skipped where those are not installed.
"""

import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("pyogrio")
shapely = pytest.importorskip("shapely")

import pyogrio.raw  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common import is_missing, read_attribute_rows  # noqa: E402
from load_population import read_counties  # noqa: E402
from reconcile_population import read_counties_and_legacy  # noqa: E402

FIELDS = ["STATEFP", "GEOID", "COUNTYNS", "NAME", "NAMELSAD"]
POP_FIELDS = ["POP10", "POP15", "POP20", "POP25", "POP30"]


@pytest.fixture
def county_shp(tmp_path):
    """Fulton and Gwinnett (GA), one Alaska borough, and Autauga (AL).

    Gwinnett has no 2030 figure. Alaska is outside the contiguous US.
    """
    path = tmp_path / "counties.shp"
    text = [
        ["13", "13", "02", "01"],
        ["13121", "13135", "02020", "01001"],
        ["01694833", "01688166", "01416061", "00161526"],
        ["Fulton", "Gwinnett", "Anchorage", "Autauga"],
        ["Fulton County", "Gwinnett County", "Anchorage Municipality", "Autauga County"],
    ]
    pops = [
        [925632.0, 808007.0, 293370.0, 54754.4],
        [1005127.0, 888494.0, 298695.0, 55347.0],
        [1072696.0, 949438.0, 291247.0, 58805.0],
        [1145768.0, 1029880.0, 289600.0, 61000.6],
        [1216292.0, float("nan"), 290000.0, 63000.5],
    ]
    pyogrio.raw.write(
        path,
        geometry=shapely.to_wkb(shapely.points([(-84.4, 33.8)] * 4)),
        field_data=[np.array(c, dtype=object) for c in text]
        + [np.array(c, dtype="float64") for c in pops],
        fields=FIELDS + POP_FIELDS,
        geometry_type="Point",
        crs="EPSG:4326",
    )
    return path


def test_attribute_rows_are_plain_python_values(county_shp):
    rows = read_attribute_rows(county_shp, columns=["GEOID", "POP30"])
    assert [r["GEOID"] for r in rows] == ["13121", "13135", "02020", "01001"]
    assert all(type(r["POP30"]) is float for r in rows)
    assert [is_missing(r["POP30"]) for r in rows] == [False, True, False, False]
    assert is_missing(None) and not is_missing(0) and not is_missing("")


def test_read_counties_keeps_the_contiguous_states(county_shp):
    assert read_counties(county_shp) == [
        {
            "geoid": 13121,
            "countyns": 1694833,
            "name": "Fulton",
            "namelsad": "Fulton County",
            "stusps": "GA",
        },
        {
            "geoid": 13135,
            "countyns": 1688166,
            "name": "Gwinnett",
            "namelsad": "Gwinnett County",
            "stusps": "GA",
        },
        {
            "geoid": 1001,
            "countyns": 161526,
            "name": "Autauga",
            "namelsad": "Autauga County",
            "stusps": "AL",
        },
    ]


def test_legacy_figures_need_every_year(county_shp):
    counties, legacy = read_counties_and_legacy(county_shp)
    assert counties == read_counties(county_shp)
    # Gwinnett is left out because its 2030 figure is missing; the figures
    # that are kept are rounded to whole people.
    assert legacy == {
        13121: {2010: 925632, 2015: 1005127, 2020: 1072696, 2025: 1145768, 2030: 1216292},
        1001: {2010: 54754, 2015: 55347, 2020: 58805, 2025: 61001, 2030: 63000},
    }
    assert all(type(v) is int for pops in legacy.values() for v in pops.values())
