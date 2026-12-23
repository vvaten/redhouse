"""The Grafana dashboards keep their "now" cursor and solar prediction line."""

import datetime
import json
import re
from pathlib import Path

import pytest

from src.aggregation.air_quality_fields import AIR_QUALITY_FIELDS

DASHBOARDS = Path(__file__).parents[2] / "grafana" / "dashboards"
CURSOR_PANELS = {
    "Spot Price",
    "Local Weather Forecast",
    "Energy Meters",
    "CheckWatt",
    "Water Temperature",
    "Wind Power (Finland) MW",
    "Heating Schedule (Geothermal Pump)",
}
PREDICTION_BUCKET = {
    "production_dashboard.json": "solar_prediction",
    "staging_dashboard.json": "solar_prediction_staging",
}
LOAD_CONTROL_BUCKET = {
    "production_dashboard.json": "load_control",
    "staging_dashboard.json": "load_control_staging",
}
# Staging reads the production air data too: the staging buckets get only copies made
# at a staging deploy, and the data of a staging logger that runs now and then
AIR_QUALITY_BUCKET = {
    "production_dashboard.json": "air_quality",
    "staging_dashboard.json": "air_quality",
}
SMOKE_BUCKET = "load_control"
AIR_PANELS = ("PM2.5 Indoor and Outdoor", "Indoor Air (office)", "Outdoor PM")
# (panel, refId) -> the analytics fields it shows on a range longer than 48 h
AIR_TIER_FIELDS = {
    ("Outdoor Temperatures", "C"): {"aq_outdoor_temp"},
    ("Humidity", "B"): {"aq_outdoor_humidity"},
    ("PM2.5 Indoor and Outdoor", "A"): {"aq_office_pm25", "aq_outdoor_pm25"},
    ("Indoor Air (office)", "A"): {"aq_office_co2", "aq_office_pm10", "aq_office_pm1"},
    ("Outdoor PM", "A"): {"aq_outdoor_pm25", "aq_outdoor_pm10", "aq_outdoor_pm1"},
}


def _panels(name):
    def walk(node):
        for panel in node.get("panels", []):
            yield panel
            yield from walk(panel)

    dashboard = json.loads((DASHBOARDS / name).read_text(encoding="utf-8"))
    return {panel["title"]: panel for panel in walk(dashboard) if "title" in panel}


def _target(panel, ref):
    return next(t for t in panel["targets"] if t["refId"] == ref)


def _override(panel, matcher_id, options):
    overrides = panel["fieldConfig"]["overrides"]
    return next(o for o in overrides if o["matcher"] == {"id": matcher_id, "options": options})


@pytest.mark.parametrize("name", sorted(PREDICTION_BUCKET))
def test_every_forecast_panel_has_a_hidden_now_cursor(name):
    panels = _panels(name)
    for title in CURSOR_PANELS:
        query = _target(panels[title], "Now")["query"]
        assert "now()" in query and "array.from" in query, title
        props = {
            p["id"]: p["value"]
            for p in _override(panels[title], "byFrameRefID", "Now")["properties"]
        }
        assert props["custom.hideFrom"] == {"legend": True, "tooltip": True, "viz": False}, title
        # Its own hidden 0..1 axis, so it spans the panel and moves no data axis
        assert (props["custom.axisPlacement"], props["min"], props["max"]) == ("hidden", 0, 1)
        assert "current_time: 0}" in query and "current_time: 1}" in query, title


@pytest.mark.parametrize("name", sorted(PREDICTION_BUCKET))
def test_energy_meters_shows_the_solar_prediction_in_watts(name):
    panel = _panels(name)["Energy Meters"]
    assert panel["fieldConfig"]["defaults"]["unit"] == "watt"
    query = _target(panel, "Prediction")["query"]
    assert f'from(bucket: "{PREDICTION_BUCKET[name]}")' in query
    assert '"solar_yield_avg_prediction"' in query and "* 3600.0" in query
    _override(panel, "byName", "solar_yield_avg_prediction")


@pytest.mark.parametrize("name", sorted(PREDICTION_BUCKET))
def test_spot_price_draws_each_price_over_the_quarter_it_starts(name):
    """A price is stored at the start of its quarter, so its step goes forward."""
    custom = _panels(name)["Spot Price"]["fieldConfig"]["defaults"]["custom"]
    assert custom["lineInterpolation"] == "stepAfter"


@pytest.mark.parametrize("name", sorted(PREDICTION_BUCKET))
def test_hot_water_annotations_show_only_on_the_hot_water_panel(name):
    """Several cycles a day would put lines across every other panel."""
    dashboard = json.loads((DASHBOARDS / name).read_text(encoding="utf-8"))
    hot_water = [a for a in dashboard["annotations"]["list"] if a["name"].startswith("Hot water:")]
    assert len(hot_water) == 3
    only_hot_water = {"exclude": False, "ids": [_panels(name)["Hot Water"]["id"]]}
    for annotation in hot_water:
        assert annotation["filter"] == only_hot_water, annotation["name"]


@pytest.mark.parametrize("name", sorted(PREDICTION_BUCKET))
def test_the_heating_schedule_shows_a_days_replan_in_place_of_its_plan(name):
    """The executor follows the re-plan, which is stored as "adjusted"."""
    query = _target(_panels(name)["Heating Schedule (Geothermal Pump)"], "A")["query"]
    bucket = LOAD_CONTROL_BUCKET[name]
    assert query.count(f'from(bucket: "{bucket}")') == 2
    assert 'r["data_type"] == "plan" or r["data_type"] == "adjusted"' in query
    wider = "range(start: date.sub(d: 1d, from: v.timeRangeStart), "
    wider += "stop: date.add(d: 1d, to: v.timeRangeStop))"
    assert wider in query
    assert 'r["load_id"] == "geothermal_pump" and r["data_type"] == "adjusted"' in query
    assert '|> distinct(column: "program_date")' in query
    shown = 'r["data_type"] == "adjusted" or not contains(value: r["program_date"], '
    assert shown + "set: adjustedDays)" in query


@pytest.mark.parametrize("name", sorted(PREDICTION_BUCKET))
def test_a_bucket_is_picked_by_the_past_part_of_the_range(name):
    """Only the past holds data; with now/d+2d the full range is 3 days."""
    tiered = 0
    for title, panel in _panels(name).items():
        if "targets" not in panel:
            continue
        for target in panel["targets"]:
            if "query" not in target or "windowDuration" not in target["query"]:
                continue
            tiered += 1
            query = target["query"]
            past = "pastStop = if v.timeRangeStop > now() then now() else v.timeRangeStop"
            assert past in query, title
            assert "windowDuration = int(v: pastStop) - int(v: v.timeRangeStart)" in query, title
    assert tiered == 22


@pytest.mark.parametrize(
    "name, hourly",
    [
        ("production_dashboard.json", "network_1hour"),
        ("staging_dashboard.json", "network_1hour_staging"),
    ],
)
def test_network_ping_reads_the_hourly_bucket_for_long_or_old_ranges(name, hourly):
    """Raw ping data is kept 30 days, so a short range from long ago is hourly too."""
    query = _target(_panels(name)["Network Ping"], "A")["query"]
    assert 'from(bucket: "network")' in query and f'from(bucket: "{hourly}")' in query
    use_hours = (
        "useHours = windowDuration > eightDaysNs or "
        "int(v: v.timeRangeStart) < int(v: now()) - int(v: 29d)"
    )
    assert use_hours in query
    assert "rawStart = if useHours then 1970-01-01T00:00:00Z else v.timeRangeStart" in query


@pytest.mark.parametrize("name", sorted(PREDICTION_BUCKET))
def test_next_boost_sits_beside_hot_water_and_ignores_the_time_range(name):
    panels = _panels(name)
    stat, hot_water = panels["Next Legionella Boost"], panels["Hot Water"]
    beside = hot_water["gridPos"]["x"] + hot_water["gridPos"]["w"]
    assert (stat["gridPos"]["x"], stat["gridPos"]["y"]) == (beside, hot_water["gridPos"]["y"])
    assert beside + stat["gridPos"]["w"] == 24
    query = _target(stat, "A")["query"]
    assert query.startswith(f'from(bucket: "{LOAD_CONTROL_BUCKET[name]}")')
    # A point comes every 15 min at least, so a stopped controller shows no data
    assert "range(start: -1h)" in query and "v.timeRange" not in query
    assert 'r._measurement == "hot_water" and r.data_type == "actual"' in query
    assert "|> last()" in query and "|> pivot(" in query
    assert "next_expiry: int(v: time(v: r.next_expiry)) / 1000000" in query
    assert "boost_due: if r.pending then 1 else 0" in query
    props = {p["id"]: p["value"] for p in _override(stat, "byName", "next_expiry")["properties"]}
    assert props == {"displayName": "Next timer expiry", "unit": "dateTimeAsIso"}
    props = {p["id"]: p["value"] for p in _override(stat, "byName", "boost_due")["properties"]}
    texts = {k: v["text"] for k, v in props["mappings"][0]["options"].items()}
    assert texts == {"0": "No", "1": "Yes, due now"}


@pytest.mark.parametrize("name", sorted(AIR_QUALITY_BUCKET))
def test_the_air_quality_row_reads_the_airvisual_devices(name):
    panels = _panels(name)
    assert panels["Air quality"]["type"] == "row"
    source = f'from(bucket: "{AIR_QUALITY_BUCKET[name]}")'
    pm25 = _target(panels["PM2.5 Indoor and Outdoor"], "A")["query"]
    assert pm25.count(source) == 2 and '"airvisual_pro"' in pm25 and '"airvisual_outdoor"' in pm25
    # The detector baseline shows why a smoke event started
    assert f'from(bucket: "{SMOKE_BUCKET}")' in pm25 and 'r._field == "base"' in pm25
    assert '"airvisual_pro"' in _target(panels["Indoor Air (office)"], "A")["query"]
    assert '"airvisual_outdoor"' in _target(panels["Outdoor PM"], "A")["query"]
    co2 = _override(panels["Indoor Air (office)"], "byName", "Indoor CO2")["properties"]
    assert {"id": "unit", "value": "ppm"} in co2


@pytest.mark.parametrize("name", sorted(AIR_QUALITY_BUCKET))
def test_the_outdoor_device_shows_nothing_from_its_indoor_spell(name):
    """It stood indoors from 2025-12-31 to 2026-01-19."""
    panels = _panels(name)
    targets = [
        ("Outdoor Temperatures", "C"),
        ("Humidity", "B"),
        ("PM2.5 Indoor and Outdoor", "A"),
        ("Outdoor PM", "A"),
    ]
    for title, ref in targets:
        query = _target(panels[title], ref)["query"]
        assert f'from(bucket: "{AIR_QUALITY_BUCKET[name]}")' in query, title
        assert 'r.location != "indoor"' in query, title


@pytest.mark.parametrize("panel, fields", sorted(AIR_TIER_FIELDS.items()))
@pytest.mark.parametrize("name", sorted(AIR_QUALITY_BUCKET))
def test_a_long_range_reads_the_air_quality_aggregates(name, panel, fields):
    """Staging reads the production tiers, as it reads the production raw data."""
    title, ref = panel
    query = _target(_panels(name)[title], ref)["query"]
    raw, *tiers = re.split(r"^t[23] = ", query, flags=re.MULTILINE)
    assert f'from(bucket: "{AIR_QUALITY_BUCKET[name]}")' in raw
    assert "range(start: rawStart, stop: rawStop)" in raw
    assert "range(start: v.timeRangeStart" not in raw
    assert len(tiers) == 2
    for tier, bucket, start in zip(tiers, ("analytics_15min", "analytics_1hour"), ("t2", "t3")):
        assert tier.startswith(f'from(bucket: "{bucket}")')
        assert f"range(start: {start}Start, stop: {start}Stop)" in tier
        assert set(re.findall(r"aq_\w+", tier)) == fields <= set(AIR_QUALITY_FIELDS)
    assert re.search(r"union\(tables: \[.*\bt2, t3\b.*\]\)", query)


@pytest.mark.parametrize("name", sorted(AIR_QUALITY_BUCKET))
def test_a_smoke_event_is_a_band_on_the_air_quality_panels_only(name):
    dashboard = json.loads((DASHBOARDS / name).read_text(encoding="utf-8"))
    smoke = [a for a in dashboard["annotations"]["list"] if a["name"].startswith("Smoke")]
    assert len(smoke) == 1
    panels = _panels(name)
    assert smoke[0]["filter"] == {"exclude": False, "ids": [panels[t]["id"] for t in AIR_PANELS]}
    assert smoke[0]["mappings"]["timeEnd"] == {"source": "field", "value": "stop"}
    query = smoke[0]["target"]["query"]
    events = _target(panels["Smoke Events (dry run)"], "A")["query"]
    for flux in (query, events):
        assert f'from(bucket: "{SMOKE_BUCKET}")' in flux
        assert 'r.load_id == "ac_smoke"' in flux
        # Start: the only step with would_off; stop: the step that ends the hold
        assert "if r.would_off == 1 then 1 else 0" in flux
        assert 'r.reason == "cleared" or r.reason == "manual_on"' in flux
        # 12 h on each side of the range, never past now
        assert "range(start: date.sub(d: 12h, from: v.timeRangeStart), stop: readStop)" in flux
        assert "date.add(d: 12h, to: v.timeRangeStop) > now() then now()" in flux
        # A hold reset with no end point stops at its last active point, not at now:
        # an idle point closes the event, and so do 2 h with no point
        assert "closed: if accumulator.closed == 1 or r.state == 0 then 1 else 0" in flux
        assert "going: r.closed == 0 and int(v: now()) - int(v: r.stop) < int(v: 2h)" in flux
        assert 'else if r.going then "ongoing" else "unknown"' in flux


def test_production_and_staging_have_the_same_panels_and_queries():
    production, staging = _panels("production_dashboard.json"), _panels("staging_dashboard.json")
    assert production.keys() == staging.keys()
    for title, panel in production.items():
        ours = {t["refId"]: t.get("query", "") for t in panel.get("targets", [])}
        theirs = {t["refId"]: t.get("query", "") for t in staging[title].get("targets", [])}
        assert ours.keys() == theirs.keys(), title
        for ref, query in theirs.items():
            assert ours[ref] == query.replace('_staging"', '"'), (title, ref)


def _quick_ranges(name):
    dashboard = json.loads((DASHBOARDS / name).read_text(encoding="utf-8"))
    return dashboard["timepicker"]["quick_ranges"]


def _months_later(t, months):
    """Like Grafana, a day past the target month's end becomes its last day."""
    month = t.month - 1 + months
    year, month = t.year + month // 12, month % 12 + 1
    first_of_next = datetime.date(year + month // 12, month % 12 + 1, 1)
    last_day = (first_of_next - datetime.timedelta(days=1)).day
    return t.replace(year=year, month=month, day=min(t.day, last_day))


def _start_of(t, unit):
    day = t.replace(hour=0, minute=0, second=0, microsecond=0)
    if unit == "d":
        return day
    if unit == "w":
        return day - datetime.timedelta(days=day.weekday())
    if unit == "M":
        return day.replace(day=1)
    return day.replace(month=1, day=1)


def _resolve(expr, now, is_to):
    """A Grafana relative time; a rounded "to" ends where the next unit starts."""
    match = re.fullmatch(r"now(?:([+-]\d+)([mhdwMy]))?(?:/([dwMy]))?", expr)
    assert match, expr
    t = now
    if match.group(1):
        n, unit = int(match.group(1)), match.group(2)
        if unit in ("M", "y"):
            t = _months_later(t, n * (12 if unit == "y" else 1))
        else:
            minutes = {"m": 1, "h": 60, "d": 1440, "w": 10080}[unit]
            t = t + datetime.timedelta(minutes=n * minutes)
    if match.group(3):
        unit = match.group(3)
        t = _start_of(t, unit)
        if is_to:
            step = {"d": 1, "w": 7}
            if unit in step:
                t = t + datetime.timedelta(days=step[unit])
            else:
                t = _months_later(t, 12 if unit == "y" else 1)
    return t


def test_production_and_staging_have_the_same_quick_ranges():
    production = _quick_ranges("production_dashboard.json")
    assert production == _quick_ranges("staging_dashboard.json")
    for quick_range in production:
        assert quick_range.keys() == {"display", "from", "to"}, quick_range
    # The most used ranges look ahead to the spot prices and the plan
    assert [(r["from"], r["to"]) for r in production[:3]] == [
        ("now/d", "now+1d/d"),
        ("now/d", "now+2d/d"),
        ("now-2d/d", "now+3d/d"),
    ]


@pytest.mark.parametrize(
    "now", [datetime.datetime(2026, 11, 22, 10, 0), datetime.datetime(2026, 12, 31, 23, 50)]
)
def test_every_quick_range_starts_before_it_ends(now):
    for r in _quick_ranges("production_dashboard.json"):
        start, end = _resolve(r["from"], now, False), _resolve(r["to"], now, True)
        # Each range holds now or lies in the past; none starts in the future
        assert start <= now < end or end <= now, r
        assert start < end, r


def test_production_reads_no_staging_bucket():
    for title, panel in _panels("production_dashboard.json").items():
        for target in panel.get("targets", []):
            assert "_staging" not in target.get("query", ""), (title, target["refId"])
