"""In-app notification system across Requester, Operator, and Admin dashboards."""

import enum
from datetime import datetime, timezone
from app.extensions import db


class NotificationType(str, enum.Enum):
    DRONE_SEARCH = "DRONE_SEARCH"
    BOOKING_CONFIRMED = "BOOKING_CONFIRMED"
    BOOKING_REJECTED = "BOOKING_REJECTED"
    DRONE_ASSIGNED = "DRONE_ASSIGNED"
    PAYMENT_INITIATED = "PAYMENT_INITIATED"
    PAYMENT_SUCCESS = "PAYMENT_SUCCESS"
    PAYMENT_FAILURE = "PAYMENT_FAILURE"
    WEATHER_WARNING = "WEATHER_WARNING"
    WEATHER_DETERIORATION = "WEATHER_DETERIORATION"
    DYNAMIC_REROUTING = "DYNAMIC_REROUTING"
    DELIVERY_DISPATCHED = "DELIVERY_DISPATCHED"
    DRONE_STARTED = "DRONE_STARTED"
    DELIVERY_DELAY = "DELIVERY_DELAY"
    EMERGENCY_DIVERSION = "EMERGENCY_DIVERSION"
    DELIVERY_COMPLETED = "DELIVERY_COMPLETED"
    DELIVERY_RECOVERY = "DELIVERY_RECOVERY"
    BOOKING_CANCELLED = "BOOKING_CANCELLED"
    REFUND_INITIATED = "REFUND_INITIATED"
    REFUND_COMPLETED = "REFUND_COMPLETED"
    SYSTEM = "SYSTEM"


class Notification(db.Model):
    """In-app alert persisted for users or operational roles."""
    __tablename__ = "notifications"

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    target_role = db.Column(db.String(20), nullable=True, index=True)  # ADMIN, OPERATOR, REQUESTER, or None (user-specific)
    booking_id = db.Column(
        db.Integer,
        db.ForeignKey("drone_bookings.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    delivery_request_id = db.Column(
        db.Integer,
        db.ForeignKey("delivery_requests.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    notification_type = db.Column(
        db.String(40),
        nullable=False,
        default=NotificationType.BOOKING_CONFIRMED.value,
        index=True,
    )
    title = db.Column(db.String(150), nullable=False)
    message = db.Column(db.Text, nullable=False)
    severity = db.Column(db.String(20), nullable=False, default="INFO")  # INFO, WARNING, SUCCESS, DANGER
    is_read = db.Column(db.Boolean, default=False, nullable=False, index=True)
    created_at = db.Column(
        db.DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    user = db.relationship("User", backref=db.backref("notifications", lazy="dynamic"))
    booking = db.relationship("DroneBooking", back_populates="notifications")
    delivery_request = db.relationship("DeliveryRequest")

    @property
    def category(self) -> str:
        t = (self.notification_type or "").upper()
        if t.startswith("PAYMENT") or t.startswith("REFUND"):
            return "PAYMENT"
        if t.startswith("BOOKING"):
            return "BOOKING"
        if t.startswith("DRONE"):
            return "DRONE"
        if t.startswith("WEATHER") or "DIVERSION" in t or "REROUT" in t:
            return "WEATHER"
        if t.startswith("DELIVERY"):
            return "DELIVERY"
        return "SYSTEM"

    @property
    def action_url(self) -> str:
        t = (self.notification_type or "").upper()
        if t in ("PAYMENT_INITIATED", "PAYMENT_FAILURE") and self.booking_id:
            return f"/payment/{self.booking_id}"
        if t == "BOOKING_REJECTED":
            return "/booking/new"
        if self.booking_id and t in (
            "BOOKING_CONFIRMED",
            "PAYMENT_SUCCESS",
            "BOOKING_CANCELLED",
            "REFUND_INITIATED",
            "REFUND_COMPLETED",
        ):
            return f"/booking/{self.booking_id}"
        if self.delivery_request_id:
            return f"/analytics/deliveries?delivery_id={self.delivery_request_id}"
        if self.booking_id:
            return f"/booking/{self.booking_id}"
        return "/notifications"

    @property
    def reference_label(self) -> str:
        if self.booking and self.booking.booking_reference:
            return self.booking.booking_reference
        if self.delivery_request_id:
            return f"Delivery #{self.delivery_request_id}"
        if self.booking_id:
            return f"Booking #{self.booking_id}"
        return "System"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "target_role": self.target_role,
            "booking_id": self.booking_id,
            "delivery_request_id": self.delivery_request_id,
            "notification_type": self.notification_type,
            "category": self.category,
            "action_url": self.action_url,
            "reference_label": self.reference_label,
            "title": self.title,
            "message": self.message,
            "severity": self.severity,
            "is_read": self.is_read,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
