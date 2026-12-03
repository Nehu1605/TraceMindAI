import pytest
from tracemind.normalize import (normalize_log, normalize_metric, normalize_severity, normalize_span, percentile,
                                 span_is_error, to_ns)

GOOD = {"trace_id": "a" * 32, "span_id": "b" * 16, "service": "svc", "start_ns": 1_900_000_000_000_000_000,
        "end_ns": 1_900_000_000_050_000_000}


@pytest.mark.parametrize("v,expected", [
    (1_900_000_000, 1_900_000_000 * 10**9), (1_900_000_000_000, 1_900_000_000 * 10**9),
    (1_900_000_000_000_000, 1_900_000_000 * 10**9), (1_900_000_000_000_000_000, 1_900_000_000_000_000_000),
    ("2030-03-17T17:46:40Z", 1_900_000_000 * 10**9), ("1900000000", 1_900_000_000 * 10**9)])
def test_to_ns_units(v, expected):
    assert to_ns(v) == expected


@pytest.mark.parametrize("bad", [None, "", "not-a-date", -5, 0, True, float("nan")])
def test_to_ns_rejects(bad):
    with pytest.raises(ValueError):
        to_ns(bad)


def test_severity():
    assert normalize_severity("warning") == "WARN" and normalize_severity(None, 17) == "ERROR"
    assert normalize_severity("bogus", None) == "INFO" and normalize_severity(None, 9) == "INFO"


def test_span_valid_and_duration():
    s = normalize_span(GOOD)
    assert s["duration_ms"] == 50 and s["parent_span_id"] == "" and s["status_code"] == "UNSET"


@pytest.mark.parametrize("mut", [{"trace_id": ""}, {"trace_id": "zz"}, {"span_id": "0" * 16}, {"service": " "},
                                 {"end_ns": 1}, {"start_ns": None}, {"trace_id": "a" * 40}])
def test_span_invalid(mut):
    with pytest.raises(ValueError):
        normalize_span({**GOOD, **mut})


def test_span_non_dict():
    with pytest.raises(ValueError):
        normalize_span("nope")


def test_http_500_error_rules():
    s = normalize_span({**GOOD, "kind": "SERVER", "http_status": 503})
    assert span_is_error(s)
    internal = normalize_span({**GOOD, "kind": "INTERNAL", "attrs": {"http.status_code": 500}})
    assert not span_is_error(internal)                     # framework-internal span copies status
    asgi = normalize_span({**GOOD, "kind": "INTERNAL", "name": "POST /x http send", "status_code": "ERROR"})
    assert not span_is_error(asgi)                         # ASGI plumbing never an origin
    assert span_is_error(normalize_span({**GOOD, "kind": "INTERNAL", "status_code": "ERROR"}))


def test_log_normalisation_and_dedup_id():
    a = normalize_log({"service": "s", "ts_ns": 1_900_000_000_000_000_000, "body": "x", "severity": "error"})
    b = normalize_log({"service": "s", "ts_ns": 1_900_000_000_000_000_000, "body": "x", "severity": "error"})
    assert a["id"] == b["id"] and a["severity"] == "ERROR" and a["trace_id"] == ""
    assert normalize_log({"service": "s", "timestamp": "2030-03-17T17:46:40Z", "body": {"k": 1}})["body"] == '{"k": 1}'
    for bad in ({"service": "s", "ts_ns": 1_900_000_000_000_000_000}, {"body": "x", "ts_ns": 1_900_000_000_000_000_000},
                {"service": "s", "body": "x"}, {"service": "s", "body": "x", "ts_ns": 1_900_000_000_000_000_000, "trace_id": "XYZ"}):
        with pytest.raises(ValueError):
            normalize_log(bad)


def test_metric_validation():
    ok = normalize_metric({"service": "s", "name": "cpu", "value": "0.5", "ts_ns": 1_900_000_000_000_000_000})
    assert ok["value"] == 0.5
    for bad in ({"service": "s", "name": "cpu", "value": "abc", "ts_ns": 1}, {"service": "s", "name": "", "value": 1, "ts_ns": 1_900_000_000},
                {"service": "s", "name": "c", "value": float("inf"), "ts_ns": 1_900_000_000}):
        with pytest.raises(ValueError):
            normalize_metric(bad)


def test_percentile():
    assert percentile([], .95) == 0 and percentile([5], .95) == 5
    assert percentile(list(range(1, 101)), .5) == pytest.approx(50.5)
