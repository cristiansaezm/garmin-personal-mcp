import asyncio
import random

import pytest
from conftest import FakeClient
from fitfile import FitWriter, device_info, hrv, record, session, zipped

from garmin_personal_mcp import activity_hrv, fit, garmin_client, server

ANT_PLUS, BLE, LOCAL = 1, 3, 5


def decoded(writer):
    return fit.decode(writer.bytes())


def noisy_beats(count, *, mean=500, spread=25, seed=1):
    rng = random.Random(seed)
    return [round(rng.gauss(mean, spread)) for _ in range(count)]


def strap_run(rr, *, km_per_s=0.003):
    writer = FitWriter()
    session(writer)
    device_info(writer, index=0, source=LOCAL, kind=10)
    device_info(writer, index=1, source=ANT_PLUS, kind=120, product=4227, name="HRM")
    seconds = round(sum(rr) / 1000) + 1
    for second in range(seconds):
        record(
            writer, second=second, distance_m=second * km_per_s * 1000, heart_rate=150
        )
    hrv(writer, rr)
    return writer


def test_hrv_intervals_decode_in_milliseconds_without_padding():
    writer = FitWriter()
    hrv(writer, [800, 810, 820])
    assert activity_hrv.rr_intervals(decoded(writer)) == [800, 810, 820]


def test_device_info_names_decode_as_text():
    writer = FitWriter()
    device_info(writer, index=1, source=ANT_PLUS, kind=120, name="HRM 600")
    [device] = decoded(writer)["device_info"]
    assert device["product_name"] == "HRM 600"
    assert device["device_type"] == 120


def test_a_strap_with_rr_intervals_is_a_chest_strap():
    source = activity_hrv.heart_rate_source(decoded(strap_run(noisy_beats(20))))
    assert source["source"] == "chest_strap"
    assert source["has_rr"] is True
    assert source["sensors"] == [
        {
            "manufacturer": "garmin",
            "product": 4227,
            "product_name": "HRM",
            "connection": "ant+",
        }
    ]


def test_repeated_device_info_lists_a_sensor_once():
    writer = strap_run(noisy_beats(20))
    device_info(writer, index=3, source=ANT_PLUS, kind=120, product=4227, name="HRM")
    assert len(activity_hrv.heart_rate_source(decoded(writer))["sensors"]) == 1


@pytest.mark.parametrize(
    ("source", "kind", "expected"),
    [
        (ANT_PLUS, 120, "external_sensor"),
        (BLE, 1, "external_sensor"),
        (ANT_PLUS, 124, "wrist"),
        (LOCAL, 10, "wrist"),
    ],
)
def test_heart_rate_source_without_rr(source, kind, expected):
    writer = FitWriter()
    device_info(writer, index=0, source=LOCAL, kind=10)
    device_info(writer, index=2, source=source, kind=kind)
    assert activity_hrv.heart_rate_source(decoded(writer))["source"] == expected


def test_no_device_info_is_unknown():
    assert activity_hrv.heart_rate_source({})["source"] == "unknown"


def test_spikes_and_impossible_beats_are_flagged():
    rr = [500] * 10 + [900] + [500] * 10 + [100]
    good = activity_hrv.flag_artifacts(rr)
    assert good[10] is False
    assert good[-1] is False
    assert sum(good) == len(rr) - 2


def test_alpha1_of_uncorrelated_beats_is_near_half():
    alpha1 = activity_hrv.dfa_alpha1(noisy_beats(600))
    assert 0.35 < alpha1 < 0.65


def test_alpha1_of_wandering_beats_is_high():
    rng = random.Random(2)
    rr, value = [], 600.0
    for _ in range(600):
        value += rng.gauss(0, 3)
        rr.append(value)
    assert activity_hrv.dfa_alpha1(rr) > 1.2


def test_alpha1_needs_enough_beats():
    assert activity_hrv.dfa_alpha1([500] * 20) is None


def test_windows_follow_beat_time_and_map_to_km():
    rows = activity_hrv.windows(decoded(strap_run(noisy_beats(1200))), 120)
    assert [w["from"] for w in rows[:3]] == ["0:00", "2:00", "4:00"]
    assert rows[1]["km_from"] == pytest.approx(0.36, abs=0.01)
    assert rows[0]["heart_rate"] == 120
    assert rows[0]["artifact_pct"] == 0
    assert rows[0]["alpha1"] is not None


def test_windows_with_many_artifacts_get_no_alpha1():
    rr = []
    for beat in noisy_beats(300):
        rr += [beat, 1900]
    rows = activity_hrv.windows(decoded(strap_run(rr)), 120)
    assert all(w["alpha1"] is None for w in rows)
    assert rows[0]["artifact_pct"] > 5


def test_thresholds_come_from_alpha1_against_heart_rate():
    rows = [
        {"heart_rate": hr, "alpha1": 1.2 - (hr - 130) * 0.02}
        for hr in range(130, 171, 5)
    ]
    estimate = activity_hrv.threshold_estimate(rows)
    assert estimate["hr_at_alpha1_0_75"] == 152
    assert estimate["hr_at_alpha1_0_5"] == 165
    assert estimate["windows_used"] == 9
    assert estimate["r"] == -1.0


def test_threshold_crossings_far_outside_the_data_are_not_extrapolated():
    rows = [
        {"heart_rate": hr, "alpha1": 0.6 - (hr - 160) * 0.01}
        for hr in range(160, 181, 2)
    ]
    estimate = activity_hrv.threshold_estimate(rows)
    assert estimate["hr_at_alpha1_0_75"] is None
    assert estimate["hr_at_alpha1_0_5"] == 170


def test_no_threshold_estimate_without_a_clear_downward_trend():
    rng = random.Random(3)
    rows = [{"heart_rate": 140 + i, "alpha1": rng.uniform(0.3, 0.7)} for i in range(30)]
    assert activity_hrv.threshold_estimate(rows) is None


def test_thresholds_need_a_spread_of_heart_rates():
    rows = [{"heart_rate": 150 + i % 3, "alpha1": 0.8} for i in range(10)]
    assert activity_hrv.threshold_estimate(rows) is None


def test_analysis_without_rr_explains_why():
    writer = FitWriter()
    device_info(writer, index=0, source=LOCAL, kind=10)
    result = activity_hrv.analyze(decoded(writer))
    assert result["hrv"] is None
    assert result["heart_rate_source"]["source"] == "wrist"
    assert "Log HRV" in result["note"]


def test_analysis_summarizes_the_whole_activity():
    result = activity_hrv.analyze(decoded(strap_run(noisy_beats(1200))))
    summary = result["summary"]
    assert summary["beats"] == 1200
    assert summary["windows"] == len(result["windows"])
    assert summary["windows_with_alpha1"] == summary["windows"]
    assert 0.35 < summary["alpha1_median"] < 0.65


def test_tool_reads_the_original_file(monkeypatch):
    client = FakeClient()
    client.downloads[9] = zipped(strap_run(noisy_beats(400)).bytes())
    monkeypatch.setattr(garmin_client, "call", lambda op: op(client))
    result = asyncio.run(server.garmin_get_activity_hrv(9))
    assert result["heart_rate_source"]["source"] == "chest_strap"


def test_tool_rejects_odd_windows():
    with pytest.raises(server.UserInputError, match="between 60 and 300"):
        asyncio.run(server.garmin_get_activity_hrv(9, window_s=30))
