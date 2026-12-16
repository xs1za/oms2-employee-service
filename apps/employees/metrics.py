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
}


def _increment(metric: str, **labels: str) -> None:
    key = ",".join(f"{name}={value}" for name, value in sorted(labels.items()))
    with _LOCK:
        _COUNTERS[metric][key] += 1


def record_registration(result: str) -> None:
    _increment("oms2_performer_registration_total", result=result)


def record_self_service_request(endpoint: str, status: int) -> None:
    _increment("oms2_performer_self_service_request_total", endpoint=endpoint, status=str(status))


def metric_value(metric: str, **labels: str) -> int:
    key = ",".join(f"{name}={value}" for name, value in sorted(labels.items()))
    with _LOCK:
        return int(_COUNTERS.get(metric, Counter()).get(key, 0))


def reset_metrics() -> None:
    with _LOCK:
        for counter in _COUNTERS.values():
            counter.clear()


_METRIC_HELP = {
    "oms2_performer_registration_total": "Performer registration results.",
    "oms2_performer_self_service_request_total": "Performer self-service requests by endpoint and status.",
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
        snapshot = {metric: dict(counter) for metric, counter in _COUNTERS.items()}
    for metric in sorted(snapshot):
        lines.append(f"# HELP {metric} {_METRIC_HELP.get(metric, metric)}")
        lines.append(f"# TYPE {metric} counter")
        for raw_key, value in sorted(snapshot[metric].items()):
            lines.append(f"{metric}{_render_labels(raw_key)} {int(value)}")
    return "\n".join(lines) + "\n"


def metrics_view(request: HttpRequest) -> HttpResponse:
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
