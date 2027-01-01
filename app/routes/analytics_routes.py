"""Routes for operational monitoring, performance analytics, and CSV exports."""

from datetime import datetime
from flask import (
    Blueprint,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from app.models.delivery_request import EmergencyType, RequestPriority, RequestStatus
from app.models.user import UserRole
from app.extensions import csrf
from app.services.analytics_service import AnalyticsService
from app.services.auth_service import AuthService, login_required, role_required

analytics_bp = Blueprint("analytics", __name__, url_prefix="/analytics")


@analytics_bp.route("")
@analytics_bp.route("/")
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR, "DEVELOPER")
def index():
    """Route optimization and algorithmic benchmarking analytics dashboard."""
    user = AuthService.get_current_user()
    metrics = AnalyticsService.get_dashboard_metrics(user)
    from app.services.delivery_recovery_service import DeliveryRecoveryService
    recovery_summary = DeliveryRecoveryService.get_recovery_dashboard_summary(user)
    route_analytics = AnalyticsService.get_route_analytics_comparison()
    from app.services.prediction_service import FlightPredictionService
    ml_report = FlightPredictionService.get_evaluation_report()
    booking_analytics = AnalyticsService.get_smart_booking_and_financial_analytics()

    return render_template(
        "analytics/overview.html",
        current_user=user,
        user=user,
        metrics=metrics,
        analytics=route_analytics,
        ml_report=ml_report,
        booking_analytics=booking_analytics,
    )


@analytics_bp.route("/financial-data")
@login_required
def financial_data_api():
    """API endpoint providing chart data for booking counts, drone utilization, and monthly revenue."""
    data = AnalyticsService.get_smart_booking_and_financial_analytics()
    return jsonify({"status": "success", "analytics": data}), 200


@analytics_bp.route("/deliveries")
@login_required
def delivery_monitor():
    """Centralized Delivery Operations Console with status dashboard, live simulator, filters, and bulk processing."""
    import math
    from app.services.delivery_management_service import (
        OPERATIONAL_STATUS_DEFS,
        compute_status_summary,
    )

    user = AuthService.get_current_user()

    # Load all role-scoped records first so dashboard summary cards & map selector are always complete
    all_deliveries = AnalyticsService.get_delivery_monitoring_data(user=user, sort_by="created_desc")
    status_summary = compute_status_summary(all_deliveries)

    status_filter = request.args.get("status", "ALL")
    op_status_filter = request.args.get("op_status", "ALL").strip().upper()
    priority_filter = request.args.get("priority", "ALL").strip().upper()
    emergency_type_filter = request.args.get("emergency_type", "ALL").strip().upper()
    drone_filter = request.args.get("drone", "ALL").strip()
    date_from = request.args.get("date_from", "").strip()
    date_to = request.args.get("date_to", "").strip()
    search_query = request.args.get("search", "").strip()
    sort_by = request.args.get("sort_by", "created_desc").strip()

    try:
        per_page = int(request.args.get("per_page", "25"))
    except ValueError:
        per_page = 25
    per_page = max(5, min(100, per_page))

    try:
        page = int(request.args.get("page", "1"))
    except ValueError:
        page = 1
    page = max(1, page)

    # Apply operational filters cleanly in memory on the role-scoped dataset
    filtered = list(all_deliveries)
    if op_status_filter and op_status_filter != "ALL":
        filtered = [d for d in filtered if d.get("operational_status") == op_status_filter]
    if status_filter and status_filter.upper() != "ALL":
        filtered = [d for d in filtered if d.get("status", "").upper() == status_filter.upper()]
    if priority_filter and priority_filter != "ALL":
        filtered = [d for d in filtered if d.get("priority", "").upper() == priority_filter]
    if emergency_type_filter and emergency_type_filter != "ALL":
        filtered = [d for d in filtered if d.get("emergency_type", "").upper() == emergency_type_filter]
    if drone_filter and drone_filter.upper() != "ALL":
        if drone_filter.upper() == "UNASSIGNED":
            filtered = [d for d in filtered if not d.get("drone_code")]
        else:
            filtered = [d for d in filtered if (d.get("drone_code") or "").upper() == drone_filter.upper()]
    if date_from:
        filtered = [d for d in filtered if (d.get("created_date_iso") or "") >= date_from]
    if date_to:
        filtered = [d for d in filtered if (d.get("created_date_iso") or "") <= date_to]
    if search_query:
        q = search_query.lower().lstrip("#")
        filtered = [
            d for d in filtered
            if (
                q in str(d.get("id", "")).lower()
                or q in str(d.get("request_reference", "")).lower()
                or q in str(d.get("pickup_label", "")).lower()
                or q in str(d.get("destination_label", "")).lower()
                or q in str(d.get("emergency_type", "")).lower()
                or q in str(d.get("description", "")).lower()
                or q in str(d.get("drone_code", "") or "").lower()
            )
        ]

    # Sorting
    prio_rank = {"CRITICAL": 1, "HIGH": 2, "MEDIUM": 3, "LOW": 4}
    if sort_by == "created_asc":
        filtered.sort(key=lambda d: (d.get("created_at", ""), d.get("id", 0)))
    elif sort_by == "priority_desc":
        filtered.sort(key=lambda d: (prio_rank.get(d.get("priority", ""), 5), -d.get("id", 0)))
    elif sort_by == "distance_desc":
        filtered.sort(key=lambda d: (-(d.get("estimated_distance_km") or -1.0), -d.get("id", 0)))
    elif sort_by == "distance_asc":
        filtered.sort(key=lambda d: (d.get("estimated_distance_km") if d.get("estimated_distance_km") is not None else 99999.0, -d.get("id", 0)))
    elif sort_by == "payload_desc":
        filtered.sort(key=lambda d: (-float(d.get("payload_weight_kg") or 0), -d.get("id", 0)))
    else:
        filtered.sort(key=lambda d: (d.get("created_at", ""), d.get("id", 0)), reverse=True)

    total_filtered = len(filtered)
    total_pages = max(1, math.ceil(total_filtered / per_page))
    page = min(page, total_pages)
    start_idx = (page - 1) * per_page
    end_idx = start_idx + per_page
    page_deliveries = filtered[start_idx:end_idx]

    drone_codes = sorted({d["drone_code"] for d in all_deliveries if d.get("drone_code")})

    metrics = AnalyticsService.get_dashboard_metrics(user)
    from app.services.delivery_recovery_service import DeliveryRecoveryService
    recovery_summary = DeliveryRecoveryService.get_recovery_dashboard_summary(user)

    # Determine initial selected delivery for the Live Tracking Map Studio
    requested_id_raw = request.args.get("delivery_id") or request.args.get("request_id")
    initial_delivery_id = None
    if requested_id_raw and str(requested_id_raw).isdigit():
        candidate_id = int(requested_id_raw)
        if any(d["id"] == candidate_id for d in all_deliveries):
            initial_delivery_id = candidate_id

    if initial_delivery_id is None:
        # Prefer the configured Visakhapatnam (Vizag) demonstration delivery first
        for d in all_deliveries:
            if (
                d.get("request_reference") == "DEMO-VIZAG-001"
                and d.get("assignment_id")
                and d.get("has_valid_route")
            ):
                initial_delivery_id = d["id"]
                break
    if initial_delivery_id is None:
        for d in all_deliveries:
            if d.get("assignment_id") and d.get("has_valid_route"):
                initial_delivery_id = d["id"]
                break
    if initial_delivery_id is None and all_deliveries:
        initial_delivery_id = all_deliveries[0]["id"]

    initial_tracking = None
    if initial_delivery_id is not None:
        try:
            initial_tracking = AnalyticsService.get_live_tracking_payload(user, initial_delivery_id)
        except (LookupError, PermissionError):
            initial_tracking = None

    return render_template(
        "analytics/delivery_monitor.html",
        current_user=user,
        user=user,
        is_developer=(user.role == "DEVELOPER"),
        can_bulk_manage=(user.role in (UserRole.ADMIN.value, UserRole.OPERATOR.value)),
        deliveries=page_deliveries,
        selector_deliveries=all_deliveries,
        total_filtered=total_filtered,
        pagination={
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "total_items": total_filtered,
            "start_item": (start_idx + 1) if total_filtered > 0 else 0,
            "end_item": min(end_idx, total_filtered),
        },
        status_summary=status_summary,
        recovery_summary=recovery_summary,
        operational_status_defs=OPERATIONAL_STATUS_DEFS,
        drone_codes=drone_codes,
        metrics=metrics,
        initial_delivery_id=initial_delivery_id,
        initial_tracking=initial_tracking,
        filters={
            "status": status_filter,
            "op_status": op_status_filter,
            "priority": priority_filter,
            "emergency_type": emergency_type_filter,
            "drone": drone_filter,
            "date_from": date_from,
            "date_to": date_to,
            "search": search_query,
            "sort_by": sort_by,
            "per_page": per_page,
        },
        emergency_types=[e.value for e in EmergencyType],
        priorities=[p.value for p in RequestPriority],
        statuses=[s.value for s in RequestStatus],
    )


@analytics_bp.route("/api/deliveries/management-summary", methods=["GET"])
@login_required
def api_delivery_management_summary():
    """Return live role-scoped operational status counts for dashboard cards."""
    from app.services.delivery_management_service import compute_status_summary

    user = AuthService.get_current_user()
    records = AnalyticsService.get_delivery_monitoring_data(user=user)
    return jsonify({
        "success": True,
        "summary": compute_status_summary(records),
    }), 200


@analytics_bp.route("/api/deliveries/bulk/preview", methods=["POST"])
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR)
def api_bulk_preview():
    """Read-only preview of eligible deliveries, routes, assignments, and skip reasons."""
    from app.services.delivery_management_service import DeliveryManagementService

    user = AuthService.get_current_user()
    body = request.get_json(silent=True) or {}
    req_ids = body.get("request_ids")
    if req_ids is not None and not isinstance(req_ids, list):
        return jsonify({"success": False, "error": "request_ids must be a list of integers."}), 400
    preview = DeliveryManagementService.build_bulk_preview(user=user, request_ids=req_ids)
    return jsonify({"success": True, "preview": preview}), 200


@analytics_bp.route("/api/deliveries/bulk/execute", methods=["POST"])
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR)
def api_bulk_execute():
    """Safely execute an idempotent bulk delivery management action."""
    from app.services.delivery_management_service import DeliveryManagementService

    user = AuthService.get_current_user()
    body = request.get_json(silent=True) or {}
    action = body.get("action", "")
    req_ids = body.get("request_ids")
    if req_ids is not None and not isinstance(req_ids, list):
        return jsonify({"success": False, "error": "request_ids must be a list of integers."}), 400

    try:
        report = DeliveryManagementService.execute_bulk_action(
            action=action,
            user=user,
            request_ids=req_ids,
        )
        return jsonify({"success": True, "report": report}), 200
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@analytics_bp.route("/api/deliveries/recovery/summary", methods=["GET"])
@login_required
def api_recovery_summary():
    """Return live role-scoped Failed Delivery Recovery dashboard counts."""
    from app.services.delivery_recovery_service import DeliveryRecoveryService

    user = AuthService.get_current_user()
    return jsonify({
        "success": True,
        "summary": DeliveryRecoveryService.get_recovery_dashboard_summary(user),
    }), 200


@analytics_bp.route("/api/deliveries/recovery/preview", methods=["POST"])
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR)
def api_recovery_preview():
    """Read-only preview & failure diagnosis for every failed delivery."""
    from app.services.delivery_recovery_service import DeliveryRecoveryService

    user = AuthService.get_current_user()
    body = request.get_json(silent=True) or {}
    req_ids = body.get("request_ids")
    if req_ids is not None and not isinstance(req_ids, list):
        return jsonify({"success": False, "error": "request_ids must be a list of integers."}), 400
    return jsonify({
        "success": True,
        "preview": DeliveryRecoveryService.build_recovery_preview(user=user, request_ids=req_ids),
    }), 200


@analytics_bp.route("/api/deliveries/recovery/execute", methods=["POST"])
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR)
def api_recovery_execute():
    """Safely execute failed delivery recovery, route regeneration, reassignment, or diagnosis refresh."""
    from app.services.delivery_recovery_service import DeliveryRecoveryService

    user = AuthService.get_current_user()
    body = request.get_json(silent=True) or {}
    action = body.get("action", "")
    req_ids = body.get("request_ids")
    if req_ids is not None and not isinstance(req_ids, list):
        return jsonify({"success": False, "error": "request_ids must be a list of integers."}), 400

    try:
        report = DeliveryRecoveryService.execute_recovery(
            action=action,
            user=user,
            request_ids=req_ids,
        )
        return jsonify({"success": True, "report": report}), 200
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 403
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400


@analytics_bp.route("/api/deliveries/<int:request_id>/recovery-history", methods=["GET"])
@login_required
def api_delivery_recovery_history(request_id: int):
    """Return chronological auditable recovery history for a delivery (role-scoped)."""
    from app.extensions import db
    from app.models.delivery_request import DeliveryRequest
    from app.services.delivery_recovery_service import DeliveryRecoveryService

    user = AuthService.get_current_user()
    req = db.session.get(DeliveryRequest, request_id)
    if not req:
        return jsonify({"success": False, "error": f"Delivery #{request_id} not found."}), 404
    if user.role == UserRole.REQUESTER.value and req.requester_id != user.id:
        return jsonify({"success": False, "error": "Permission denied."}), 403

    return jsonify({
        "success": True,
        "diagnosis": DeliveryRecoveryService.diagnose_delivery(req),
        "history": DeliveryRecoveryService.get_recovery_history(req.id),
    }), 200


@analytics_bp.route("/export/recovery-report.csv", methods=["GET"])
@login_required
def export_recovery_report_csv():
    """Export current failed delivery diagnosis and recovery report as CSV."""
    import csv
    import io
    from app.services.delivery_recovery_service import DeliveryRecoveryService

    user = AuthService.get_current_user()
    preview = DeliveryRecoveryService.build_recovery_preview(user=user)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Delivery ID", "Reference", "Pickup", "Destination", "Priority",
        "Drone", "Route Distance (km)", "Failure Category", "Failure Detail",
        "Failure Timestamp", "Retry Count", "Max Retries", "Eligibility",
        "Recovery Status", "Recommended Action",
    ])
    for item in preview["items"]:
        writer.writerow([
            item["id"], item["reference"], item["pickup_label"], item["destination_label"],
            item["priority"], item["drone_code"] or "Unassigned",
            item["route_distance_km"] if item["route_distance_km"] is not None else "",
            item["failure_label"], item["failure_detail"], item["failure_timestamp"] or "",
            item["retry_count"], item["max_retries"],
            "Manual Review" if item["requires_manual_intervention"] else ("Eligible" if item["is_eligible"] else "Hold"),
            item["recovery_status"], item["recommended_action"],
        ])

    filename = f"failed_delivery_recovery_{user.role.lower()}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@analytics_bp.route("/api/deliveries/<int:request_id>/tracking", methods=["GET"])
@login_required
def api_delivery_tracking(request_id: int):
    """Read-only JSON API returning real saved route waypoints, drone, and delivery info for live simulation."""
    user = AuthService.get_current_user()
    try:
        payload = AnalyticsService.get_live_tracking_payload(user, request_id)
        return jsonify({"success": True, "tracking": payload}), 200
    except LookupError as exc:
        return jsonify({"success": False, "error": str(exc)}), 404
    except PermissionError as exc:
        return jsonify({"success": False, "error": str(exc)}), 403


@analytics_bp.route("/export/deliveries.csv")
@login_required
def export_deliveries_csv():
    """Export delivery records to CSV with role-scoped authorization and optional selected IDs."""
    import csv
    import io

    user = AuthService.get_current_user()
    ids_raw = request.args.get("ids", "").strip()

    if ids_raw:
        selected_ids = {int(x) for x in ids_raw.split(",") if x.strip().isdigit()}
        records = [
            r for r in AnalyticsService.get_delivery_monitoring_data(user=user)
            if r["id"] in selected_ids
        ]
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "Delivery ID", "Request Reference", "Pickup", "Destination",
            "Category", "Priority", "Drone ID", "Operator",
            "Route Distance (km)", "Operational Status", "DB Status", "Created At",
        ])
        for r in records:
            writer.writerow([
                r["id"], r["request_reference"], r["pickup_label"], r["destination_label"],
                r["emergency_type"], r["priority"], r["drone_code"] or "Unassigned",
                r["assigned_operator"], r["estimated_distance_km"] or "",
                r["operational_label"], r["status"], r["created_at"],
            ])
        csv_data = buf.getvalue()
    else:
        filters = {
            "status": request.args.get("status", "ALL"),
            "priority": request.args.get("priority", "ALL"),
            "emergency_type": request.args.get("emergency_type", "ALL"),
            "search": request.args.get("search", ""),
            "sort_by": request.args.get("sort_by", "created_desc"),
        }
        csv_data = AnalyticsService.export_deliveries_csv(user=user, filters=filters)

    filename = f"emergency_drone_deliveries_{user.role.lower()}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
    return Response(
        csv_data,
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@analytics_bp.route("/api/summary", methods=["GET"])
@login_required
def api_summary():
    """JSON API returning high-level operational statistics and route performance data."""
    user = AuthService.get_current_user()
    metrics = AnalyticsService.get_dashboard_metrics(user)
    from app.services.delivery_recovery_service import DeliveryRecoveryService
    recovery_summary = DeliveryRecoveryService.get_recovery_dashboard_summary(user)
    route_analytics = AnalyticsService.get_route_analytics_comparison()

    return jsonify({
        "success": True,
        "metrics": metrics,
        "route_analytics": route_analytics,
    }), 200


@analytics_bp.route("/api/ml-model/evaluation", methods=["GET"])
@login_required
def api_ml_evaluation():
    """JSON API returning model validation metrics (MAE, RMSE, R2) vs analytical baseline."""
    from app.services.prediction_service import FlightPredictionService
    report = FlightPredictionService.get_evaluation_report()
    return jsonify({
        "success": True,
        "evaluation_report": report,
    }), 200


@analytics_bp.route("/api/ml-model/predict", methods=["POST"])
@csrf.exempt
@login_required
def api_ml_predict():
    """JSON API generating advisory flight duration and energy predictions alongside baseline physics."""
    from app.services.prediction_service import FlightPredictionService
    data = request.get_json(silent=True) or {}

    try:
        distance_km = float(data.get("distance_km", 10.0))
        payload_weight_kg = float(data.get("payload_weight_kg", 2.0))
        wind_speed_mps = float(data.get("wind_speed_mps", 4.0))
        cruise_speed_kmh = float(data.get("cruise_speed_kmh", 60.0))

        if distance_km <= 0:
            return jsonify({"success": False, "error": "distance_km must be positive"}), 400
        if payload_weight_kg < 0:
            return jsonify({"success": False, "error": "payload_weight_kg cannot be negative"}), 400
        if wind_speed_mps < 0:
            return jsonify({"success": False, "error": "wind_speed_mps cannot be negative"}), 400
        if cruise_speed_kmh <= 0:
            return jsonify({"success": False, "error": "cruise_speed_kmh must be positive"}), 400

        prediction = FlightPredictionService.predict_flight(
            distance_km=distance_km,
            payload_weight_kg=payload_weight_kg,
            wind_speed_mps=wind_speed_mps,
            cruise_speed_kmh=cruise_speed_kmh,
        )

        return jsonify({
            "success": True,
            "prediction": prediction.to_dict(),
        }), 200

    except (ValueError, TypeError) as e:
        return jsonify({"success": False, "error": str(e)}), 400

