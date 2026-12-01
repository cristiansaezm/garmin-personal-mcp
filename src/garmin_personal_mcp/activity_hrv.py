"""Heart-rate source and beat-to-beat (HRV) analysis from an activity's FIT
file: which sensor measured the heart rate, and RMSSD and DFA alpha1 per
window from the RR intervals a chest strap logs."""

import bisect
import math
import statistics

# FIT profile values for device_info.source_type and device_type.
ANT_SOURCES = {0, 1}
BLE_SOURCES = {2, 3}
LOCAL_SOURCE = 5
ANTPLUS_HEART_RATE = 120
BLE_HEART_RATE = 1
LOCAL_WRIST_HEART_RATE = 10
CONNECTIONS = {0: "ant", 1: "ant+", 2: "bluetooth", 3: "bluetooth_le", 5: "local"}
MANUFACTURERS = {1: "garmin", 23: "suunto", 32: "wahoo", 123: "polar", 294: "coros"}

MIN_RR_MS, MAX_RR_MS = 300, 2000
ARTIFACT_TOLERANCE = 0.2
NEIGHBORS = 5
ALPHA1_SCALES = range(4, 17)
ALPHA1_MAX_ARTIFACT_PCT = 5.0
ALPHA1_MIN_BEATS = 50
THRESHOLD_FIT_MIN_WINDOWS = 6
THRESHOLD_FIT_MIN_HR_SPREAD = 10
THRESHOLD_FIT_MAX_R = -0.5
THRESHOLD_FIT_MARGIN_BPM = 10


def rr_intervals(fit: dict) -> list[float]:
    """RR intervals in milliseconds, in the order the watch logged them."""
    rows = []
    for message in fit.get("hrv", []):
        times = message.get("time")
        if times is None:
            continue
        if not isinstance(times, list):
            times = [times]
        rows.extend(t * 1000 for t in times)
    return rows


def _external_heart_rate(device: dict) -> bool:
    source, kind = device.get("source_type"), device.get("device_type")
    if source in ANT_SOURCES:
        return kind == ANTPLUS_HEART_RATE
    if source in BLE_SOURCES:
        return kind == BLE_HEART_RATE
    return False


def _wrist_heart_rate(device: dict) -> bool:
    return (
        device.get("source_type") == LOCAL_SOURCE
        and device.get("device_type") == LOCAL_WRIST_HEART_RATE
    )


def heart_rate_source(fit: dict) -> dict:
    """Which sensor measured the heart rate. The watch lists every connected
    sensor in device_info messages, usually twice (start and end)."""
    sensors = {}
    wrist = False
    for device in fit.get("device_info", []):
        if _wrist_heart_rate(device):
            wrist = True
        if not _external_heart_rate(device):
            continue
        key = (
            device.get("manufacturer"),
            device.get("product"),
            device.get("source_type"),
        )
        manufacturer = device.get("manufacturer")
        sensors[key] = {
            "manufacturer": MANUFACTURERS.get(manufacturer, manufacturer),
            "product": device.get("product"),
            "product_name": device.get("product_name"),
            "connection": CONNECTIONS.get(device.get("source_type")),
        }
    has_rr = bool(rr_intervals(fit))
    source = "unknown"
    if sensors and has_rr:
        source = "chest_strap"
    elif sensors:
        source = "external_sensor"
    elif wrist:
        source = "wrist"
    return {"source": source, "has_rr": has_rr, "sensors": list(sensors.values())}


def flag_artifacts(rr: list[float]) -> list[bool]:
    """True for beats that look real: inside 300-2000 ms and within 20% of
    the median of the five beats on each side."""
    plausible = [MIN_RR_MS <= v <= MAX_RR_MS for v in rr]
    good = []
    for i, value in enumerate(rr):
        if not plausible[i]:
            good.append(False)
            continue
        around = [
            rr[j]
            for j in range(max(0, i - NEIGHBORS), min(len(rr), i + NEIGHBORS + 1))
            if j != i and plausible[j]
        ]
        if not around:
            good.append(True)
            continue
        median = statistics.median(around)
        good.append(abs(value - median) <= ARTIFACT_TOLERANCE * median)
    return good


def rmssd(rr: list[float], good: list[bool]) -> float | None:
    diffs = [
        (rr[i] - rr[i - 1]) ** 2 for i in range(1, len(rr)) if good[i] and good[i - 1]
    ]
    if not diffs:
        return None
    return math.sqrt(sum(diffs) / len(diffs))


def _fluctuation(profile: list[float], size: int) -> float | None:
    boxes = len(profile) // size
    if boxes < 2:
        return None
    center = (size - 1) / 2
    sxx = sum((k - center) ** 2 for k in range(size))
    squares = 0.0
    for b in range(boxes):
        segment = profile[b * size : (b + 1) * size]
        mean = sum(segment) / size
        slope = sum((k - center) * (y - mean) for k, y in enumerate(segment)) / sxx
        squares += sum(
            (y - mean - slope * (k - center)) ** 2 for k, y in enumerate(segment)
        )
    return math.sqrt(squares / (boxes * size))


def dfa_alpha1(rr: list[float]) -> float | None:
    """Short-term scaling exponent of detrended fluctuation analysis over box
    sizes of 4 to 16 beats."""
    if len(rr) < 2 * max(ALPHA1_SCALES):
        return None
    mean = sum(rr) / len(rr)
    profile, total = [], 0.0
    for value in rr:
        total += value - mean
        profile.append(total)
    points = []
    for size in ALPHA1_SCALES:
        fluctuation = _fluctuation(profile, size)
        if fluctuation:
            points.append((math.log(size), math.log(fluctuation)))
    if len(points) < 3:
        return None
    return _slope(points)


def _slope(points: list[tuple[float, float]]) -> float:
    mx = sum(x for x, _ in points) / len(points)
    my = sum(y for _, y in points) / len(points)
    sxx = sum((x - mx) ** 2 for x, _ in points)
    return sum((x - mx) * (y - my) for x, y in points) / sxx


def _km_at(fit: dict):
    rows = [
        (r["timestamp"], r["distance"])
        for r in fit.get("records", [])
        if r.get("timestamp") is not None and r.get("distance") is not None
    ]
    if not rows:
        return lambda seconds: None
    start = rows[0][0]
    times = [t for t, _ in rows]

    def km(seconds: float) -> float | None:
        index = max(bisect.bisect_right(times, start + seconds) - 1, 0)
        return round(rows[index][1] / 1000, 2)

    return km


def _rounded(value: float | None, digits: int) -> float | None:
    if value is None:
        return None
    return round(value, digits)


def _clock(seconds: float) -> str:
    seconds = round(seconds)
    return f"{seconds // 60}:{seconds % 60:02d}"


def windows(fit: dict, window_s: int = 120) -> list[dict]:
    rr = rr_intervals(fit)
    good = flag_artifacts(rr)
    km_at = _km_at(fit)
    result = []
    clock = 0.0
    start_index = 0
    window_start = 0.0
    for i, value in enumerate(rr):
        clock += value / 1000
        last = i == len(rr) - 1
        if clock - window_start < window_s and not last:
            continue
        beats = rr[start_index : i + 1]
        flags = good[start_index : i + 1]
        result.append(_window(beats, flags, window_start, clock, km_at))
        start_index, window_start = i + 1, clock
    return result


def _window(beats, flags, start, end, km_at) -> dict:
    clean = [b for b, ok in zip(beats, flags, strict=True) if ok]
    artifact_pct = round(100 * (1 - len(clean) / len(beats)), 1)
    alpha1 = None
    if artifact_pct <= ALPHA1_MAX_ARTIFACT_PCT and len(clean) >= ALPHA1_MIN_BEATS:
        alpha1 = dfa_alpha1(clean)
    heart_rate = None
    if clean:
        heart_rate = round(60000 / (sum(clean) / len(clean)))
    value = rmssd(beats, flags)
    return {
        "from": _clock(start),
        "to": _clock(end),
        "km_from": km_at(start),
        "km_to": km_at(end),
        "beats": len(beats),
        "artifact_pct": artifact_pct,
        "heart_rate": heart_rate,
        "rmssd_ms": _rounded(value, 1),
        "alpha1": _rounded(alpha1, 2),
    }


def threshold_estimate(rows: list[dict]) -> dict | None:
    """Heart rate where alpha1 crosses 0.75 (near the first ventilatory
    threshold) and 0.5 (near the second), from a straight-line fit of alpha1
    against heart rate across the windows. Without a clear downward relation
    (r above -0.5) there is no estimate, and a crossing more than 10 bpm
    outside the heart rates seen is null rather than extrapolated."""
    points = [
        (w["heart_rate"], w["alpha1"])
        for w in rows
        if w["alpha1"] is not None and w["heart_rate"] is not None
    ]
    if len(points) < THRESHOLD_FIT_MIN_WINDOWS:
        return None
    rates = [hr for hr, _ in points]
    if max(rates) - min(rates) < THRESHOLD_FIT_MIN_HR_SPREAD:
        return None
    slope = _slope(points)
    r = _correlation(points)
    if slope >= 0 or r > THRESHOLD_FIT_MAX_R:
        return None
    mx = sum(rates) / len(rates)
    my = sum(a for _, a in points) / len(points)
    low, high = (
        min(rates) - THRESHOLD_FIT_MARGIN_BPM,
        max(rates) + THRESHOLD_FIT_MARGIN_BPM,
    )

    def at(alpha: float) -> int | None:
        rate = round(mx + (alpha - my) / slope)
        if low <= rate <= high:
            return rate
        return None

    return {
        "hr_at_alpha1_0_75": at(0.75),
        "hr_at_alpha1_0_5": at(0.5),
        "r": round(r, 2),
        "windows_used": len(points),
        "hr_range": [min(rates), max(rates)],
    }


def _correlation(points: list[tuple[float, float]]) -> float:
    mx = sum(x for x, _ in points) / len(points)
    my = sum(y for _, y in points) / len(points)
    sxx = sum((x - mx) ** 2 for x, _ in points)
    syy = sum((y - my) ** 2 for _, y in points)
    if not sxx or not syy:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in points) / math.sqrt(sxx * syy)


def analyze(fit: dict, window_s: int = 120) -> dict:
    source = heart_rate_source(fit)
    if not source["has_rr"]:
        return {
            "heart_rate_source": source,
            "hrv": None,
            "note": (
                "This activity's file has no RR intervals. They are logged only "
                "with a chest strap and with the watch's HRV logging setting "
                "(Log HRV) turned on."
            ),
        }
    rows = windows(fit, window_s)
    rr = rr_intervals(fit)
    good = flag_artifacts(rr)
    alphas = [w["alpha1"] for w in rows if w["alpha1"] is not None]
    summary = {
        "beats": len(rr),
        "artifact_pct": round(100 * (1 - sum(good) / len(rr)), 1),
        "windows": len(rows),
        "windows_with_alpha1": len(alphas),
        "rmssd_ms": _rounded(rmssd(rr, good), 1),
        "alpha1_median": None,
        "thresholds": threshold_estimate(rows),
    }
    if alphas:
        summary["alpha1_median"] = round(statistics.median(alphas), 2)
    return {"heart_rate_source": source, "summary": summary, "windows": rows}
