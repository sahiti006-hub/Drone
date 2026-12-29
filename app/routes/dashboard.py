from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    abort,
)
from app.extensions import db
from app.models.user import User, UserRole
from app.models.drone import Drone, DroneStatus
from app.models.delivery_request import (
    DeliveryRequest,
    RequestPriority,
    RequestStatus,
    EmergencyType,
)
from app.models.route import Route
from app.models.drone_assignment import DroneAssignment, AssignmentStatus
from app.models.simulation_run import SimulationRun
from app.models.analysis_log import AnalysisLog
from app.models.drone_booking import DroneBooking, BookingStatus
from app.models.payment_transaction import PaymentTransaction, PaymentStatus, RefundTransaction
from app.models.weather_intelligence import WeatherAlert
from app.services.auth_service import AuthService, login_required, role_required
from app.services.analytics_service import AnalyticsService
from app.services.notification_service import NotificationService
from app.services.pricing_service import PricingService
from app.services.delivery_service import DeliveryService, DeliveryServiceError
from app.services.assignment_service import (
    AssignmentService,
    ConflictingAssignmentError,
    InfeasibleAssignmentError,
    AssignmentServiceError,
)

dashboard_bp = Blueprint("dashboard", __name__)


@dashboard_bp.route("/dashboard")
@login_required
def index():
    """Direct authenticated users to their respective role-specific dashboard."""
    user = AuthService.get_current_user()
    if user.role == "DEVELOPER":
        return redirect(url_for("dashboard.developer_dashboard"))
    elif user.role == UserRole.ADMIN.value:
        return redirect(url_for("dashboard.admin_dashboard"))
    elif user.role == UserRole.OPERATOR.value:
        return redirect(url_for("dashboard.operator_dashboard"))
    else:
        return redirect(url_for("dashboard.requester_dashboard"))


# ==============================================================================
# DEVELOPER DASHBOARD (DEVELOPMENT MODE ONLY)
# ==============================================================================
@dashboard_bp.route("/developer/dashboard")
@login_required
@role_required("DEVELOPER")
def developer_dashboard():
    """Read-only developer diagnostics console (safe metadata only — zero secrets)."""
    import importlib.metadata
    import sys
    from sqlalchemy import inspect as sa_inspect, text
    from flask import current_app
    from app.services.dev_auth_service import DevAuthService

    flask_version = importlib.metadata.version("flask")

    user = AuthService.get_current_user()
    db_dialect = None
    db_connected = False
    table_count = 0
    alembic_rev = "unknown"

    try:
        engine = db.engine
        if current_app.config.get("STORAGE_BACKEND") == "csv":
            db_dialect = "csv"
            db_connected = True
            table_count = len(sa_inspect(engine).get_table_names())
            alembic_rev = "N/A (CSV local store)"
        else:
            db_dialect = engine.dialect.name
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                db_connected = True
                insp = sa_inspect(engine)
                tables = insp.get_table_names()
                table_count = len(tables)
                if "alembic_version" in tables:
                    row = conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).fetchone()
                    if row:
                        alembic_rev = row[0]
    except Exception:
        db_connected = False

    route_rules = sorted(
        (
            {
                "rule": r.rule,
                "endpoint": r.endpoint,
                "methods": ", ".join(sorted(m for m in r.methods if m not in ("HEAD", "OPTIONS"))),
            }
            for r in current_app.url_map.iter_rules()
            if r.endpoint != "static"
        ),
        key=lambda x: x["rule"],
    )

    return render_template(
        "dashboard/developer_dashboard.html",
        current_user=user,
        runtime={
            "python_version": sys.version.split()[0],
            "flask_version": flask_version,
            "env": current_app.config.get("ENV", "unknown"),
            "debug": bool(current_app.config.get("DEBUG", False)),
            "dev_login_enabled": DevAuthService.is_enabled(),
            "db_dialect": db_dialect or "unavailable",
            "db_connected": db_connected,
            "table_count": table_count,
            "alembic_revision": alembic_rev,
            "route_count": len(route_rules),
        },
        role_options=DevAuthService.get_public_role_options(),
        route_rules=route_rules[:25],
    )


# ==============================================================================
# ADMIN DASHBOARD
# ==============================================================================
@dashboard_bp.route("/admin/dashboard")
@login_required
@role_required(UserRole.ADMIN)
def admin_dashboard():
    """System-wide administration, telemetry, fleet oversight, and health audit."""
    user = AuthService.get_current_user()
    metrics = AnalyticsService.get_dashboard_metrics(user)

    total_users = User.query.count()

    # Financial metrics calculated strictly from actual recorded simulated transactions
    paid_txns = PaymentTransaction.query.filter_by(payment_status=PaymentStatus.PAID.value).all()
    actual_revenue = sum((float(t.final_amount) for t in paid_txns), 0.0)
    pending_payments_count = PaymentTransaction.query.filter_by(payment_status=PaymentStatus.PENDING.value).count()
    failed_payments_count = PaymentTransaction.query.filter_by(payment_status=PaymentStatus.FAILED.value).count()

    refund_txns = RefundTransaction.query.all()
    total_refunds = sum((float(r.amount) for r in refund_txns), 0.0)

    total_bookings = DroneBooking.query.count()
    weather_blocked_count = DroneBooking.query.filter_by(status=BookingStatus.WEATHER_BLOCKED.value).count()
    cancelled_bookings_count = DroneBooking.query.filter_by(status=BookingStatus.CANCELLED.value).count()
    rerouted_count = DroneBooking.query.filter_by(status=BookingStatus.REROUTED.value).count()

    recent_drones = Drone.query.order_by(Drone.created_at.desc()).limit(6).all()
    recent_requests = DeliveryRequest.query.order_by(DeliveryRequest.created_at.desc()).limit(6).all()
    recent_assignments = DroneAssignment.query.order_by(DroneAssignment.assigned_at.desc()).limit(6).all()
    recent_simulations = SimulationRun.query.order_by(SimulationRun.created_at.desc()).limit(5).all()
    recent_analysis = AnalysisLog.query.order_by(AnalysisLog.created_at.desc()).limit(5).all()
    recent_bookings = DroneBooking.query.order_by(DroneBooking.created_at.desc()).limit(6).all()
    recent_weather_alerts = WeatherAlert.query.order_by(WeatherAlert.created_at.desc()).limit(6).all()

    return render_template(
        "dashboard/admin_dashboard.html",
        current_user=user,
        metrics=metrics,
        stats={
            "total_drones": metrics["total_active_drones"],
            "available_drones": metrics["available_drones"],
            "in_transit_drones": metrics["in_transit_drones"],
            "charging_drones": metrics["charging_drones"],
            "maintenance_drones": metrics["maintenance_drones"],
            "total_requests": metrics["total_requests"],
            "pending_requests": metrics["pending_requests"],
            "delivered_requests": metrics["completed_deliveries"],
            "active_assignments": metrics["assigned_deliveries"],
            "total_users": total_users,
            # Uber-Style Booking & Financial Metrics
            "total_bookings": total_bookings,
            "actual_revenue": round(actual_revenue, 2),
            "pending_payments_count": pending_payments_count,
            "failed_payments_count": failed_payments_count,
            "total_refunds": round(total_refunds, 2),
            "weather_blocked_count": weather_blocked_count,
            "cancelled_bookings_count": cancelled_bookings_count,
            "rerouted_count": rerouted_count,
        },
        recent_drones=recent_drones,
        recent_requests=recent_requests,
        recent_assignments=recent_assignments,
        recent_simulations=recent_simulations,
        recent_analysis=recent_analysis,
        recent_bookings=recent_bookings,
        recent_weather_alerts=recent_weather_alerts,
    )


# ==============================================================================
# OPERATOR DASHBOARD
# ==============================================================================
@dashboard_bp.route("/operator/dashboard")
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR)
def operator_dashboard():
    """Operational console: dispatch eligible drones, monitor missions, and simulate."""
    user = AuthService.get_current_user()
    metrics = AnalyticsService.get_dashboard_metrics(user)

    # Requests that need assignment
    pending_requests = (
        DeliveryRequest.query.filter(
            DeliveryRequest.status.in_([RequestStatus.PENDING.value, RequestStatus.ROUTE_CALCULATED.value])
        )
        .order_by(DeliveryRequest.created_at.asc())
        .all()
    )

    # Drones ready for deployment
    available_drones = Drone.query.filter_by(
        status=DroneStatus.AVAILABLE.value,
        is_decommissioned=False,
    ).all()

    # Active missions in progress
    active_assignments = (
        DroneAssignment.query.filter_by(status=AssignmentStatus.ACTIVE.value)
        .order_by(DroneAssignment.assigned_at.desc())
        .all()
    )

    # Feasible routes available for assignment
    all_routes = Route.query.filter_by(feasibility_status="FEASIBLE").all()

    # Simulation runs
    recent_simulations = SimulationRun.query.order_by(SimulationRun.created_at.desc()).limit(5).all()

    # Uber-style Booking & Weather additions
    pending_bookings = DroneBooking.query.filter(
        DroneBooking.status.in_([BookingStatus.CONFIRMED.value, BookingStatus.PAID.value])
    ).order_by(DroneBooking.created_at.asc()).all()

    operator_weather_alerts = WeatherAlert.query.order_by(WeatherAlert.created_at.desc()).limit(6).all()
    diverted_missions = DroneBooking.query.filter_by(status=BookingStatus.DIVERTED.value).limit(5).all()

    return render_template(
        "dashboard/operator_dashboard.html",
        current_user=user,
        metrics=metrics,
        pending_requests=pending_requests,
        available_drones=available_drones,
        active_assignments=active_assignments,
        available_routes=all_routes,
        recent_simulations=recent_simulations,
        pending_bookings=pending_bookings,
        weather_alerts=operator_weather_alerts,
        diverted_missions=diverted_missions,
    )


@dashboard_bp.route("/operator/multi-allocation", methods=["GET"])
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR)
def multi_drone_allocation():
    """Operator console to evaluate multi-drone allocation across all pending requests."""
    user = AuthService.get_current_user()
    from app.services.drone_allocation_service import DroneAllocationService

    priority_plan = DroneAllocationService.evaluate_multi_drone_allocation(
        algorithm_name="PRIORITY_BEST_FIT"
    )
    baseline_plan = DroneAllocationService.evaluate_multi_drone_allocation(
        algorithm_name="FCFS_GREEDY_BASELINE"
    )

    return render_template(
        "dashboard/multi_allocation.html",
        current_user=user,
        priority_plan=priority_plan,
        baseline_plan=baseline_plan,
    )


@dashboard_bp.route("/operator/multi-allocation/dispatch", methods=["POST"])
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR)
def dispatch_multi_drone_allocation():
    """Execute batch dispatch for the evaluated multi-drone allocation plan."""
    from app.services.drone_allocation_service import DroneAllocationService, AllocationServiceError

    algo = request.form.get("algorithm", "PRIORITY_BEST_FIT")
    plan = DroneAllocationService.evaluate_multi_drone_allocation(algorithm_name=algo)

    try:
        assignments = DroneAllocationService.execute_batch_dispatch(plan)
        flash(
            f"Batch dispatch successful: {len(assignments)} missions allocated and dispatched under {algo}.",
            "success",
        )
    except AllocationServiceError as e:
        flash(f"Batch dispatch failed: {str(e)}", "danger")

    return redirect(url_for("dashboard.operator_dashboard"))


# ==============================================================================
# REQUESTER DASHBOARD
# ==============================================================================
@dashboard_bp.route("/requester/dashboard")
@login_required
@role_required(UserRole.ADMIN, UserRole.REQUESTER)
def requester_dashboard():
    """Requester portal: submit emergency orders and track personal dispatch history."""
    user = AuthService.get_current_user()
    metrics = AnalyticsService.get_dashboard_metrics(user)

    # Query only the authenticated requester's requests
    my_requests = (
        DeliveryRequest.query.filter_by(requester_id=user.id)
        .order_by(DeliveryRequest.created_at.desc())
        .all()
    )

    # Query requester's smart bookings
    my_bookings = (
        DroneBooking.query.filter_by(requester_id=user.id)
        .order_by(DroneBooking.created_at.desc())
        .all()
    )

    active_booking = DroneBooking.query.filter(
        DroneBooking.requester_id == user.id,
        DroneBooking.status.in_([
            BookingStatus.CONFIRMED.value,
            BookingStatus.PAID.value,
            BookingStatus.DISPATCHED.value,
            BookingStatus.IN_FLIGHT.value,
            BookingStatus.WEATHER_CAUTION.value,
            BookingStatus.REROUTED.value,
        ]),
    ).order_by(DroneBooking.created_at.desc()).first()

    my_payments = PaymentTransaction.query.filter_by(requester_id=user.id).order_by(PaymentTransaction.created_at.desc()).limit(5).all()
    my_notifications = NotificationService.get_notifications_for_user(user.id, user.role, limit=5)

    total_count = metrics["total_requests"]
    in_transit_count = sum(1 for r in my_requests if r.status in {RequestStatus.ASSIGNED.value, RequestStatus.IN_TRANSIT.value})
    delivered_count = metrics["completed_deliveries"]
    items_sent_count = sum(1 for b in my_bookings if (getattr(b, "delivery_direction", None) or "SEND") == "SEND")
    items_received_count = sum(1 for b in my_bookings if (getattr(b, "delivery_direction", None) or "SEND") == "RECEIVE")

    return render_template(
        "dashboard/requester_dashboard.html",
        current_user=user,
        metrics=metrics,
        my_requests=my_requests,
        my_bookings=my_bookings,
        active_booking=active_booking,
        my_payments=my_payments,
        my_notifications=my_notifications,
        total_count=total_count,
        in_transit_count=in_transit_count,
        delivered_count=delivered_count,
        items_sent_count=items_sent_count,
        items_received_count=items_received_count,
        emergency_types=[e.value for e in EmergencyType],
        priorities=[p.value for p in RequestPriority],
    )


# ==============================================================================
# REQUEST CREATION (VIA DELIVERY SERVICE)
# ==============================================================================
@dashboard_bp.route("/requester/requests", methods=["POST"])
@login_required
@role_required(UserRole.ADMIN, UserRole.REQUESTER)
def create_delivery_request():
    """Handle emergency delivery request submission by authenticated requesters."""
    user = AuthService.get_current_user()
    if getattr(user, "is_dev_session", False):
        flash("Temporary Development Mode sessions cannot create database delivery requests. Sign in with a real requester account.", "warning")
        return redirect(url_for("dashboard.requester_dashboard"))

    emergency_type = request.form.get("emergency_type", "").strip()
    priority = request.form.get("priority", RequestPriority.HIGH.value).strip()
    description = request.form.get("description", "").strip() or None

    try:
        pickup_lat = float(request.form.get("pickup_latitude", 0))
        pickup_lng = float(request.form.get("pickup_longitude", 0))
        dest_lat = float(request.form.get("destination_latitude", 0))
        dest_lng = float(request.form.get("destination_longitude", 0))
        payload_weight = float(request.form.get("payload_weight_kg", 0))

        req = DeliveryService.create_request(
            requester_id=user.id,
            emergency_type=emergency_type,
            pickup_latitude=pickup_lat,
            pickup_longitude=pickup_lng,
            destination_latitude=dest_lat,
            destination_longitude=dest_lng,
            payload_weight_kg=payload_weight,
            priority=priority,
            description=description,
        )

        flash(f"Emergency Delivery Request #{req.id} created successfully.", "success")
        return redirect(url_for("dashboard.requester_dashboard"))

    except (ValueError, DeliveryServiceError) as val_err:
        flash(f"Validation error: {val_err}", "danger")
        return redirect(url_for("dashboard.requester_dashboard"))
    except Exception as exc:
        flash(f"Database error while creating request: {exc}", "danger")
        return redirect(url_for("dashboard.requester_dashboard"))


# ==============================================================================
# OPERATOR DISPATCH ACTIONS
# ==============================================================================
@dashboard_bp.route("/operator/assign", methods=["POST"])
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR)
def assign_mission():
    """Dispatch an eligible drone to a delivery request and route."""
    try:
        request_id = int(request.form.get("delivery_request_id", 0))
        drone_id = int(request.form.get("drone_id", 0))
        route_id = int(request.form.get("route_id", 0))

        assignment = AssignmentService.create_assignment(request_id, drone_id, route_id)
        flash(
            f"Successfully assigned Drone #{assignment.drone_id} to Delivery Request #{assignment.delivery_request_id}!",
            "success",
        )
    except (ConflictingAssignmentError, InfeasibleAssignmentError, AssignmentServiceError) as err:
        flash(f"Assignment failed: {err}", "danger")
    except Exception as exc:
        flash(f"Unexpected error during assignment: {exc}", "danger")

    return redirect(url_for("dashboard.operator_dashboard"))


@dashboard_bp.route("/operator/assignments/<int:assignment_id>/complete", methods=["POST"])
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR)
def complete_mission(assignment_id: int):
    """Mark an active mission as completed."""
    try:
        assignment = AssignmentService.complete_assignment(assignment_id)
        flash(f"Assignment #{assignment.id} marked as COMPLETED. Drone returned to base.", "success")
    except Exception as exc:
        flash(f"Error completing assignment: {exc}", "danger")

    return redirect(url_for("dashboard.operator_dashboard"))


@dashboard_bp.route("/operator/assignments/<int:assignment_id>/abort", methods=["POST"])
@login_required
@role_required(UserRole.ADMIN, UserRole.OPERATOR)
def abort_mission(assignment_id: int):
    """Abort an active mission due to hazard or operator override."""
    try:
        assignment = AssignmentService.abort_assignment(assignment_id, reason="Aborted by operator")
        flash(f"Assignment #{assignment.id} ABORTED. Drone reassigned to Available.", "warning")
    except Exception as exc:
        flash(f"Error aborting assignment: {exc}", "danger")

    return redirect(url_for("dashboard.operator_dashboard"))
