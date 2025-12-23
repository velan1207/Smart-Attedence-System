from datetime import datetime, timedelta
from typing import Dict, Any, List, Tuple

from sqlalchemy import func

from app import db
from app.models import Attendance, FraudLog, User


class AttendanceIntelligence(db.Model):
    """Stores per-event trust scores and anomaly metadata.

    This avoids schema changes on existing tables and keeps storage minimal:
    one lightweight row per evaluated attendance decision.
    """

    __tablename__ = "attendance_intelligence"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    timestamp = db.Column(db.DateTime, default=datetime.utcnow, index=True)

    trust_score = db.Column(db.Float, nullable=False)
    recognition_confidence = db.Column(db.Float, nullable=False)
    liveness_score = db.Column(db.Float, nullable=False)
    behavior_score = db.Column(db.Float, nullable=False)

    risk_level = db.Column(db.String(20), nullable=False)  # low, medium, high
    decision = db.Column(db.String(20), nullable=False)    # marked, rejected
    anomalies = db.Column(db.String(255))                  # short, human-readable summary

    user = db.relationship("User", backref="intelligence_events", lazy=True)


def _compute_behavior_profile(user_id: int, now: datetime) -> Tuple[float, float, List[str]]:
    """Compute a behavioral consistency score and baseline threshold.

    Returns (behavior_score [0..1], baseline_threshold, anomaly_flags).
    """
    anomalies: List[str] = []

    window_days = 30
    since = now - timedelta(days=window_days)

    # Recent attendance for this user
    recent_attendance: List[Attendance] = (
        Attendance.query
        .filter(Attendance.user_id == user_id, Attendance.timestamp >= since)
        .order_by(Attendance.timestamp.desc())
        .all()
    )

    if not recent_attendance:
        # No history yet: be slightly more permissive so that
        # genuine first-time users are not blocked.
        return 0.8, 0.7, ["No history: using slightly permissive defaults"]

    times_of_day: List[float] = []  # hours since midnight
    for a in recent_attendance:
        ts = a.timestamp or a.check_in_time or now
        tod = ts.hour + ts.minute / 60.0
        times_of_day.append(tod)

    # Basic mean/std of arrival time
    mean_tod = sum(times_of_day) / len(times_of_day)
    var = sum((t - mean_tod) ** 2 for t in times_of_day) / max(len(times_of_day), 1)
    std_tod = var ** 0.5

    # Map arrival-time deviation for *current* event
    current_tod = now.hour + now.minute / 60.0
    if std_tod < 0.01:
        # Extremely consistent arrival time; treat as mildly suspicious
        time_score = 0.7
        anomalies.append("Suspiciously consistent arrival time window")
    else:
        z = abs(current_tod - mean_tod) / std_tod
        # Smooth mapping: 1.0 when z~0, decays as deviation grows
        time_score = max(0.0, min(1.0, 1.0 / (1.0 + z)))
        if z > 2.5:
            anomalies.append("Unusual check-in time vs. historical pattern")

    # Fraud rate in the same window
    fraud_count = (
        FraudLog.query
        .filter(FraudLog.user_id == user_id, FraudLog.timestamp >= since)
        .count()
    )
    att_count = len(recent_attendance)
    fraud_rate = fraud_count / max(att_count, 1)

    if fraud_rate > 0.3:
        anomalies.append("High fraud rate in recent history")

    # Behavior score combines timing and fraud history
    fraud_penalty = min(fraud_rate * 2.0, 0.7)  # cap penalty
    behavior_score = max(0.0, min(1.0, 0.7 * time_score + 0.3 * (1.0 - fraud_penalty)))

    # Baseline threshold adjusts with history (start a bit lower so
    # genuine users are rarely blocked once liveness is verified).
    baseline_threshold = 0.68
    if fraud_rate > 0.2:
        baseline_threshold += 0.06
    if att_count > 30 and fraud_rate < 0.05:
        baseline_threshold -= 0.06

    baseline_threshold = max(0.55, min(0.9, baseline_threshold))

    return behavior_score, baseline_threshold, anomalies


def _risk_level_from(trust_score: float, threshold: float) -> str:
    margin = trust_score - threshold
    if margin >= 0.1:
        return "low"
    if margin >= 0.0:
        return "medium"
    return "high"


def evaluate_and_decide_attendance(user_id: int, metrics: Dict[str, Any]) -> Tuple[bool, float, str, str]:
    """Core Attendance Intelligence Engine.

    Combines recognition confidence, liveness stability, and behavioral
    consistency into a single trust score and dynamic threshold.

    Returns (should_mark, trust_score, risk_level, anomaly_summary).
    """
    now = datetime.utcnow()

    recognition_confidence = float(metrics.get("recognition_confidence", 1.0))  # 0..1
    liveness_score = float(metrics.get("liveness_score", 1.0))                  # 0..1
    borderline = bool(metrics.get("borderline", False))

    behavior_score, baseline_threshold, behavior_anomalies = _compute_behavior_profile(user_id, now)

    # Weighted trust score
    trust_score = (
        0.5 * recognition_confidence +
        0.2 * liveness_score +
        0.3 * behavior_score
    )

    # Dynamic threshold tuning
    threshold = baseline_threshold
    anomaly_reasons: List[str] = list(behavior_anomalies)

    if borderline:
        threshold += 0.02
        anomaly_reasons.append("Repeated borderline recognitions")

    threshold = max(0.55, min(0.95, threshold))

    should_mark = trust_score >= threshold
    risk_level = _risk_level_from(trust_score, threshold)

    # Persist intelligence event (minimal fields, no raw images)
    event = AttendanceIntelligence(
        user_id=user_id,
        timestamp=now,
        trust_score=trust_score,
        recognition_confidence=recognition_confidence,
        liveness_score=liveness_score,
        behavior_score=behavior_score,
        risk_level=risk_level,
        decision="marked" if should_mark else "rejected",
        anomalies="; ".join(anomaly_reasons) if anomaly_reasons else None,
    )
    db.session.add(event)
    db.session.commit()

    return should_mark, trust_score, risk_level, event.anomalies or ""
