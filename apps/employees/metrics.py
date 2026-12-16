"""Lightweight in-process metrics and structured logs for OMS2 performers API."""

from __future__ import annotations

import logging
import threading
from collections import Counter
from uuid import uuid4

from django.http import HttpRequest, HttpResponse

logger = logging.getLogger("oms2.employees.api")

_LOCK = threading.Lock()
_COUNTERS: dict[str, Counter] = {
    "oms2_performer_registration_total": Counter(),
    "oms2_performer_self_service_request_total": Counter(),
    "oms2_rating_inbox_total": Counter(),
    "oms2_rating_recalc_run_total": Counter(),
    "oms2_rating_recalc_persons_total": Counter(),
    "oms2_rating_recalc_events_total": Counter(),
}
_GAUGES: dict[str, float] = {
    "oms2_rating_queue_size": 0,
    "oms2_rating_recalc_failed_persons": 0,
    "oms2_rating_unprocessed_oldest_age_seconds": 0,
}


def _increment(metric: str, **labels: str) -> None:
    key = ",".join(f"{name}={value}" for name, value in sorted(labels.items()))
    with _LOCK:
        _COUNTERS[metric][key] += 1


def record_registration(result: str) -> None:
    _increment("oms2_performer_registration_total", result=result)


def record_self_service_request(endpoint: str, status: int) -> None:
    _increment("oms2_performer_self_service_request_total", endpoint=endpoint, status=str(status))


def record_rating_inbox(event_type: str, result: str) -> None:
    _increment("oms2_rating_inbox_total", event_type=event_type or "unknown", result=result)


def record_rating_recalc_run(status: str) -> None:
    _increment("oms2_rating_recalc_run_total", status=status)


def record_rating_recalc_persons(count: int = 1) -> None:
    if count:
        _increment("oms2_rating_recalc_persons_total")


def record_rating_recalc_events(reason: str, count: int = 1) -> None:
    if count > 0:
        key = ",".join(f"{name}={value}" for name, value in sorted({"reason": reason}.items()))
        with _LOCK:
            _COUNTERS["oms2_rating_recalc_events_total"][key] += int(count)


def set_rating_gauge(metric: str, value: float) -> None:
    with _LOCK:
        _GAUGES[metric] = float(value)


def metric_value(metric: str, **labels: str) -> int:
    key = ",".join(f"{name}={value}" for name, value in sorted(labels.items()))
    with _LOCK:
        return int(_COUNTERS.get(metric, Counter()).get(key, 0))


def gauge_value(metric: str) -> float:
    with _LOCK:
        return float(_GAUGES.get(metric, 0))


def reset_metrics() -> None:
    with _LOCK:
        for counter in _COUNTERS.values():
            counter.clear()
        for gauge in _GAUGES:
            _GAUGES[gauge] = 0


_METRIC_HELP = {
    "oms2_performer_registration_total": "Performer registration results.",
    "oms2_performer_self_service_request_total": "Performer self-service requests by endpoint and status.",
    "oms2_rating_inbox_total": "Rating inbox events by event_type and result.",
    "oms2_rating_queue_size": "Number of per-person rows waiting for daily rating recalculation.",
    "oms2_rating_recalc_run_total": "Daily rating recalculation runs by status.",
    "oms2_rating_recalc_persons_total": "Performer profiles processed by rating recalculation.",
    "oms2_rating_recalc_events_total": "Applied rating events by reason.",
    "oms2_rating_recalc_failed_persons": "Performer profiles failed during the last rating recalculation.",
    "oms2_rating_unprocessed_oldest_age_seconds": "Age in seconds of the oldest unprocessed rating inbox event.",
}


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _render_labels(raw_key: str) -> str:
    if not raw_key:
        return ""
    labels = []
    for pair in raw_key.split(","):
        if "=" not in pair:
            continue
        name, value = pair.split("=", 1)
        labels.append(f'{name}="{_escape_label(value)}"')
    return "{" + ",".join(labels) + "}" if labels else ""


def render_prometheus_metrics() -> str:
    lines: list[str] = []
    with _LOCK:
        counter_snapshot = {metric: dict(counter) for metric, counter in _COUNTERS.items()}
        gauge_snapshot = dict(_GAUGES)
    for metric in sorted(counter_snapshot):
        lines.append(f"# HELP {metric} {_METRIC_HELP.get(metric, metric)}")
        lines.append(f"# TYPE {metric} counter")
        for raw_key, value in sorted(counter_snapshot[metric].items()):
            lines.append(f"{metric}{_render_labels(raw_key)} {int(value)}")
    for metric in sorted(gauge_snapshot):
        lines.append(f"# HELP {metric} {_METRIC_HELP.get(metric, metric)}")
        lines.append(f"# TYPE {metric} gauge")
        lines.append(f"{metric} {gauge_snapshot[metric]}")
    return "\n".join(lines) + "\n"


def metrics_view(request: HttpRequest) -> HttpResponse:
    try:
        from apps.employees.rating import refresh_rating_metrics

        refresh_rating_metrics()
    except Exception:
        logger.warning("Failed to refresh dynamic rating metrics", exc_info=True)
    return HttpResponse(
        render_prometheus_metrics(),
        content_type="text/plain; version=0.0.4; charset=utf-8",
    )


def request_id_for(request) -> str:
    supplied = request.headers.get("X-Request-ID") or request.headers.get("X-Correlation-ID")
    if supplied and len(supplied) <= 128:
        return supplied
    return uuid4().hex


def log_contract_event(
    event: str,
    *,
    request,
    person_id: str | None = None,
    status: int | None = None,
    code: str | None = None,
) -> None:
    extra = {
        "request_id": request_id_for(request),
        "person_id": person_id,
        "status": status,
        "error_code": code,
    }
    if status is not None and status >= 500:
        logger.error(event, extra=extra)
    else:
        logger.warning(event, extra=extra)
