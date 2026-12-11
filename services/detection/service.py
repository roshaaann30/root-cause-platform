"""Live anomaly detection, incident creation and fault localization over ingested windows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from ml.baselines.localization import HEURISTICS
from ml.features import METRICS, MetricCube, build_cube, node_features
from ml.gnn.train import GraphSample
from rcp.config import get_settings
from rcp.logging import get_logger
from rcp.models import (
    Anomaly,
    Dependency,
    DetectionState,
    FaultInjection,
    Incident,
    LocalizationResult,
    Service,
    ServiceWindow,
)
from services.detection.models import load_detectors, load_ranker, primary_detector_name

log = get_logger(__name__)
_METRIC_FOR_DETECTOR = {
    "zscore": "err_rate|lat_p95",
    "latency": "lat_p95",
    "error_rate": "err_rate",
    "isolation_forest": "multivariate",
}


# Windows of history read before the watermark. The detectors' trailing baselines need 12 windows plus 4
# of warm-up; 24 leaves margin. Localization compares the incident with the preceding windows; the
# models were trained on episodes with 16-22 windows of history, so 20 keeps live features in that range.
DETECTION_HISTORY_WINDOWS = 24
LOCALIZATION_HISTORY_WINDOWS = 20
LOCALIZATION_FUTURE_WINDOWS = 10
_COLS = (
    ServiceWindow.service,
    ServiceWindow.window_start,
    ServiceWindow.request_count,
    ServiceWindow.error_count,
    ServiceWindow.latency_mean_ms,
    ServiceWindow.latency_p50_ms,
    ServiceWindow.latency_p95_ms,
    ServiceWindow.latency_p99_ms,
    ServiceWindow.cpu_percent,
    ServiceWindow.memory_mb,
    ServiceWindow.deploy_event,
)


def load_windows(
    session: Session, since: datetime | None = None, until: datetime | None = None
) -> pd.DataFrame:
    """Metric windows in [since, until] (columns only, no ORM objects)."""
    q = select(*_COLS)
    if since is not None:
        q = q.where(ServiceWindow.window_start >= since)
    if until is not None:
        q = q.where(ServiceWindow.window_start <= until)
    rows = session.execute(q).all()
    df = pd.DataFrame(rows, columns=[c.key for c in _COLS])
    if df.empty:
        return df
    df["window_start"] = pd.to_datetime(df["window_start"], utc=True)
    for c in ("cpu_percent", "memory_mb"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _watermark(session: Session) -> DetectionState | None:
    return session.get(DetectionState, "primary")


def graph(session: Session) -> tuple[list[str], list[str], np.ndarray]:
    services = session.scalars(select(Service).order_by(Service.name)).all()
    names = [s.name for s in services]
    kinds = [s.kind for s in services]
    idx = {n: i for i, n in enumerate(names)}
    deps = session.scalars(select(Dependency)).all()
    edges = [(idx[d.source], idx[d.target]) for d in deps if d.source in idx and d.target in idx]
    ei = np.array(edges, dtype=np.int64).T if edges else np.zeros((2, 0), dtype=np.int64)
    return names, kinds, ei


def _severity(cube: MetricCube, t0: int, t1: int) -> str:
    err = np.nanmax(cube.values["err_rate"][t0 : t1 + 1])
    base_p95 = np.nanmedian(cube.values["lat_p95"][: max(2, t0)], axis=0)
    p95_ratio = float(
        np.nanmax(np.expm1(cube.values["lat_p95"][t0 : t1 + 1]) / np.maximum(np.expm1(base_p95), 1))
    )
    if err > 0.2 or p95_ratio > 10:
        return "critical"
    if err > 0.05 or p95_ratio > 3:
        return "high"
    return "medium"


def detect(session: Session) -> list[Incident]:
    """Score new windows with every calibrated detector; open incidents from the primary one.

    Incremental: only windows after the stored watermark are scored (plus enough history before it for
    the detectors' trailing baselines), and the watermark advances to the newest window seen. Re-running
    over the same data opens nothing. Limitation: a window that arrives *later* than a newer one already
    processed is never scored; ingestion writes windows in time order, so this does not happen in practice.
    An alarm run that started before the watermark belongs to an incident opened earlier and is skipped."""
    state = _watermark(session)
    win_s = get_settings().window_seconds
    since = (
        state.watermark - timedelta(seconds=win_s * DETECTION_HISTORY_WINDOWS) if state is not None else None
    )
    windows = load_windows(session, since=since)
    if windows.empty:
        return []
    names, kinds, _ = graph(session)
    names = [n for n in names if n in set(windows["service"])]
    cube = build_cube(windows, names)
    new_from = 0
    if state is not None:
        wm = pd.Timestamp(state.watermark)
        wm = wm.tz_localize("UTC") if wm.tzinfo is None else wm
        new_from = next((i for i, t in enumerate(cube.times) if t > wm), len(cube.times))
    if new_from >= len(cube.times):
        return []
    newest = cube.times[-1].to_pydatetime()
    if state is None:
        session.add(DetectionState(name="primary", watermark=newest))
    else:
        state.watermark = newest
    detectors = load_detectors()
    primary = primary_detector_name()
    alarms_by_det: dict[str, np.ndarray] = {}
    for name, det in detectors.items():
        scores = det.scores(cube)
        alarms = det.alarms(scores)
        alarms[:4] = False  # warm-up: not enough history
        alarms_by_det[name] = alarms
        for t, v in zip(*np.nonzero(alarms), strict=True):
            if t < new_from:
                continue  # scored in an earlier pass
            metric = _METRIC_FOR_DETECTOR.get(name, "")
            base_m = "err_rate" if metric.startswith("err") else "lat_p95"
            hist = cube.values[base_m][max(0, t - 12) : t, v]
            session.add(
                Anomaly(
                    service=names[v],
                    window_start=cube.times[t].to_pydatetime(),
                    detector=name,
                    metric=metric,
                    score=float(scores[t, v]),
                    observed=_human(base_m, cube.values[base_m][t, v]),
                    baseline=_human(base_m, float(np.nanmedian(hist))) if hist.size else None,
                )
            )
    session.flush()

    system = alarms_by_det.get(primary, next(iter(alarms_by_det.values()))).any(axis=1)
    incidents: list[Incident] = []
    t, T = 0, len(system)
    while t < T:
        if not system[t]:
            t += 1
            continue
        start = t
        gap = 0
        while t < T and gap <= 2:
            gap = 0 if system[t] else gap + 1
            t += 1
        end = t - 1 - gap
        if start < new_from:
            continue  # this run was opened as an incident in an earlier pass
        incidents.append(_open_incident(session, cube, start, end, alarms_by_det, names, win_s))
    session.flush()
    for inc in incidents:
        localize(session, inc)
    return incidents


def _human(metric: str, v: float) -> float | None:
    if v is None or np.isnan(v):
        return None
    return float(v) if metric == "err_rate" else float(np.expm1(v))


def _open_incident(session, cube, start, end, alarms_by_det, names, win_s) -> Incident:
    started = cube.times[start].to_pydatetime()
    ended = cube.times[end].to_pydatetime() + timedelta(seconds=win_s)
    involved = np.zeros(len(names), dtype=int)
    for alarms in alarms_by_det.values():
        involved += alarms[start : end + 1].sum(axis=0)
    affected = [names[i] for i in np.argsort(-involved) if involved[i] > 0]
    title_kind = "errors" if np.nanmax(cube.values["err_rate"][start : end + 1]) > 0.02 else "latency"
    inc = Incident(
        title=f"Elevated {title_kind} on {', '.join(affected[:3])}" + (" +more" if len(affected) > 3 else ""),
        status="open",
        severity=_severity(cube, start, end),
        started_at=started,
        detected_at=datetime.now(UTC),
        affected_services=affected,
        summary={
            "window_range": [cube.times[start].isoformat(), cube.times[end].isoformat()],
            "onset_index": int(start),
            "detectors": sorted(k for k, a in alarms_by_det.items() if a[start : end + 1].any()),
        },
    )
    session.add(inc)
    session.flush()
    # link anomalies inside the incident window
    for a in session.scalars(
        select(Anomaly).where(
            Anomaly.incident_id.is_(None), Anomaly.window_start >= started, Anomaly.window_start < ended
        )
    ):
        a.incident_id = inc.id
    # ground-truth link (evaluation only; never read by the agent)
    label = session.scalars(
        select(FaultInjection)
        .where(
            FaultInjection.started_at <= ended, FaultInjection.started_at >= started - timedelta(seconds=60)
        )
        .order_by(FaultInjection.started_at.desc())
    ).first()
    if label:
        inc.injection_id = label.id
    log.info("incident opened", extra={"incident_id": inc.id, "affected": affected[:5]})
    return inc


def localize(session: Session, incident: Incident) -> dict[str, list[dict]]:
    win = timedelta(seconds=get_settings().window_seconds)
    windows = load_windows(
        session,
        since=incident.started_at - win * LOCALIZATION_HISTORY_WINDOWS,
        until=incident.started_at + win * LOCALIZATION_FUTURE_WINDOWS,
    )
    names, kinds, ei = graph(session)
    cube = build_cube(windows, names)
    onset = next(i for i, t in enumerate(cube.times) if t.to_pydatetime() >= incident.started_at)
    x = node_features(cube, kinds, ei, onset)
    sample = GraphSample(x=x, edge_index=ei, kinds=kinds, names=names, root=None)
    rng = np.random.default_rng(0)
    results: dict[str, np.ndarray] = {}
    primary = get_settings().localization_model
    for model in dict.fromkeys(
        [primary, "mlp", "graphsage", "gat"]
    ):  # primary first; all stored for comparison
        ranker = load_ranker(model)
        if ranker is not None:
            results[model] = ranker.predict_proba(sample)
    for h in ("graph_deepest_anomalous", "graph_pagerank", "zscore_sum"):
        results[h] = HEURISTICS[h](x, ei, kinds, rng)
    out = {}
    for method, scores in results.items():
        order = np.argsort(-scores)
        ranking = [{"service": names[i], "score": float(scores[i])} for i in order]
        session.add(LocalizationResult(incident_id=incident.id, method=method, ranking=ranking))
        out[method] = ranking
    incident.summary = {
        **incident.summary,
        "features": {
            names[i]: {k: round(float(x[i, j]), 3) for j, k in enumerate(["z_" + m for m in METRICS])}
            for i in range(len(names))
        },
    }
    session.flush()
    return out
