"""OTLP decoding: JSON and the real protobuf wire format produced by OpenTelemetry SDK types."""
import base64

from google.protobuf.json_format import ParseDict
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from tracemind import otlp

T = "0af7651916cd43dd8448eb211c80319c"; S1 = "b7ad6b7169203331"; S2 = "00f067aa0ba902b7"
RES = {"attributes": [{"key": "service.name", "value": {"stringValue": "pay"}},
                      {"key": "tracemind.simulated", "value": {"stringValue": "true"}}]}
TRACES = {"resourceSpans": [{"resource": RES, "scopeSpans": [{"spans": [
    {"traceId": T, "spanId": S1, "parentSpanId": "", "name": "POST /pay", "kind": 2, "startTimeUnixNano": "1900000000000000000",
     "endTimeUnixNano": "1900000000050000000", "status": {"code": 2, "message": "boom"},
     "attributes": [{"key": "http.status_code", "value": {"intValue": "500"}}],
     "events": [{"name": "exception", "timeUnixNano": "1900000000040000000"}]},
    {"traceId": T, "spanId": S2, "parentSpanId": S1, "name": "db", "kind": "SPAN_KIND_CLIENT", "startTimeUnixNano": "1900000000010000000",
     "endTimeUnixNano": "1900000000020000000"}]}]}]}


def test_traces_json():
    spans, errs = otlp.decode_traces(TRACES)
    assert not errs and len(spans) == 2
    a = spans[0]
    assert a["service"] == "pay" and a["kind"] == "SERVER" and a["status_code"] == "ERROR" and a["http_status"] == 500
    assert a["simulated"] is True and spans[1]["parent_span_id"] == S1 and spans[1]["kind"] == "CLIENT"


def test_traces_protobuf_roundtrip():
    msg = ExportTraceServiceRequest()
    d = {"resourceSpans": [{"resource": RES, "scopeSpans": [{"spans": [{
        "traceId": base64.b64encode(bytes.fromhex(T)).decode(), "spanId": base64.b64encode(bytes.fromhex(S1)).decode(),
        "name": "POST /pay", "kind": 2, "startTimeUnixNano": "1900000000000000000", "endTimeUnixNano": "1900000000050000000",
        "status": {"code": 2}}]}]}]}
    ParseDict(d, msg)
    payload = otlp.parse_protobuf("traces", msg.SerializeToString())
    spans, errs = otlp.decode_traces(payload, proto=True)
    assert not errs and spans[0]["trace_id"] == T and spans[0]["span_id"] == S1 and spans[0]["status_code"] == "ERROR"


def test_bad_spans_counted_not_fatal():
    bad = {"resourceSpans": [{"resource": RES, "scopeSpans": [{"spans": [
        {"traceId": "zz", "spanId": S1, "startTimeUnixNano": "1", "endTimeUnixNano": "2"},
        {"traceId": T, "spanId": S2, "startTimeUnixNano": "5", "endTimeUnixNano": "2"},
        {"traceId": T, "spanId": S1, "name": "ok", "startTimeUnixNano": "1900000000000000000", "endTimeUnixNano": "1900000000001000000"}]}]}]}
    spans, errs = otlp.decode_traces(bad)
    assert len(spans) == 1 and len(errs) == 2
    assert otlp.decode_traces({}) == ([], []) and otlp.decode_traces({"resourceSpans": None}) == ([], [])


def test_logs_json_and_protobuf():
    d = {"resourceLogs": [{"resource": RES, "scopeLogs": [{"logRecords": [
        {"timeUnixNano": "1900000000000000000", "severityNumber": 17, "severityText": "ERROR", "body": {"stringValue": "db down"},
         "traceId": T, "spanId": S1, "attributes": [{"key": "k", "value": {"stringValue": "v"}}]}]}]}]}
    logs, errs = otlp.decode_logs(d)
    assert not errs and logs[0]["severity"] == "ERROR" and logs[0]["trace_id"] == T and logs[0]["attrs"] == {"k": "v"}
    msg = ExportLogsServiceRequest()
    pd = {"resourceLogs": [{"resource": RES, "scopeLogs": [{"logRecords": [{"timeUnixNano": "1900000000000000000", "severityNumber": 13,
          "body": {"stringValue": "slow"}, "traceId": base64.b64encode(bytes.fromhex(T)).decode()}]}]}]}
    ParseDict(pd, msg)
    logs, _ = otlp.decode_logs(otlp.parse_protobuf("logs", msg.SerializeToString()), proto=True)
    assert logs[0]["severity"] == "WARN" and logs[0]["trace_id"] == T and logs[0]["span_id"] == ""


def test_metrics_gauge_sum_histogram():
    d = {"resourceMetrics": [{"resource": RES, "scopeMetrics": [{"metrics": [
        {"name": "cpu", "gauge": {"dataPoints": [{"asDouble": 0.4, "timeUnixNano": "1900000000000000000"}]}},
        {"name": "reqs", "sum": {"dataPoints": [{"asInt": "10", "timeUnixNano": "1900000000000000000"}]}},
        {"name": "lat", "histogram": {"dataPoints": [{"sum": 5.0, "count": "2", "timeUnixNano": "1900000000000000000"}]}}]}]}]}
    m, errs = otlp.decode_metrics(d)
    assert not errs and {x["name"] for x in m} == {"cpu", "reqs", "lat_sum", "lat_count"}
    msg = ExportMetricsServiceRequest(); ParseDict(d, msg)
    m2, _ = otlp.decode_metrics(otlp.parse_protobuf("metrics", msg.SerializeToString()), proto=True)
    assert len(m2) == 4
