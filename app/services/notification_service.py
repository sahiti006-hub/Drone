"""In-app multi-role notification dispatch and alert management service."""

from typing import List, Optional
from app.extensions import db
from app.models.notification import Notification, NotificationType


class NotificationService:
    """Dispatches and tracks persistent in-app notifications across operational roles."""

    @classmethod
    def _base_scope_query(cls, user_id: int, user_role: str):
        """Return query strictly scoped to the user's private or matching-role notifications."""
        role_upper = (user_role or "").upper()
        # ADMIN can see admin-role alerts and own alerts; REQUESTER only sees own + ALL broadcasts
        # (never another requester's private booking/payment notifications).
        return Notification.query.filter(
            db.or_(
                Notification.user_id == user_id,
                db.and_(
                    Notification.user_id.is_(None),
                    Notification.target_role.in_([role_upper, "ALL"]),
                ),
            )
        )

    @classmethod
    def create_notification(
        cls,
        title: str,
        message: str,
        notification_type: str = NotificationType.BOOKING_CONFIRMED.value,
        user_id: Optional[int] = None,
        target_role: Optional[str] = None,
        booking_id: Optional[int] = None,
        delivery_request_id: Optional[int] = None,
        severity: str = "INFO",
        deduplicate: bool = True,
    ) -> Notification:
        """Create and persist an in-app notification with safe retry deduplication."""
        if deduplicate:
            existing = Notification.query.filter_by(
                user_id=user_id,
                target_role=target_role,
                booking_id=booking_id,
                delivery_request_id=delivery_request_id,
                notification_type=notification_type,
                title=title,
                is_read=False,
            ).first()
            if existing:
                return existing

        notif = Notification(
            user_id=user_id,
            target_role=target_role,
            booking_id=booking_id,
            delivery_request_id=delivery_request_id,
            notification_type=notification_type,
            title=title,
            message=message,
            severity=severity,
            is_read=False,
        )
        db.session.add(notif)
        db.session.commit()
        return notif

    @classmethod
    def get_notifications_for_user(
        cls,
        user_id: int,
        user_role: str,
        limit: int = 50,
        unread_only: bool = False,
        read_only: bool = False,
        category: Optional[str] = None,
    ) -> List[Notification]:
        """Fetch notifications scoped strictly to user/role with optional read/category filters."""
        query = cls._base_scope_query(user_id, user_role)
        if unread_only:
            query = query.filter(Notification.is_read.is_(False))
        elif read_only:
            query = query.filter(Notification.is_read.is_(True))

        items = query.order_by(Notification.created_at.desc(), Notification.id.desc()).all()
        if category and category.upper() != "ALL":
            cat_upper = category.upper()
            items = [n for n in items if n.category == cat_upper]
        return items[:max(1, min(200, int(limit or 50)))]

    @classmethod
    def get_unread_count(cls, user_id: int, user_role: str) -> int:
        """Return total unread notifications for navigation badge counter."""
        return cls._base_scope_query(user_id, user_role).filter(Notification.is_read.is_(False)).count()

    @classmethod
    def _can_access(cls, notif: Optional[Notification], user_id: int, user_role: Optional[str] = None) -> bool:
        if not notif:
            return False
        if notif.user_id is not None:
            return notif.user_id == user_id
        role_upper = (user_role or "").upper()
        if role_upper:
            return (notif.target_role or "").upper() in (role_upper, "ALL")
        return False

    @classmethod
    def mark_as_read(cls, notification_id: int, user_id: int, user_role: Optional[str] = None) -> bool:
        """Mark single notification as read if owned by user or matching role broadcast."""
        notif = db.session.get(Notification, notification_id)
        if not cls._can_access(notif, user_id, user_role):
            return False
        notif.is_read = True
        db.session.commit()
        return True

    @classmethod
    def mark_as_unread(cls, notification_id: int, user_id: int, user_role: Optional[str] = None) -> bool:
        """Mark single notification as unread if owned by user or matching role broadcast."""
        notif = db.session.get(Notification, notification_id)
        if not cls._can_access(notif, user_id, user_role):
            return False
        notif.is_read = False
        db.session.commit()
        return True

    @classmethod
    def delete_notification(cls, notification_id: int, user_id: int, user_role: Optional[str] = None) -> bool:
        """Delete a notification if owned by user (requesters cannot delete broadcasts or others' alerts)."""
        notif = db.session.get(Notification, notification_id)
        if not notif:
            return False
        if notif.user_id is not None:
            if notif.user_id != user_id:
                return False
        else:
            if (user_role or "").upper() != "ADMIN":
                return False
        db.session.delete(notif)
        db.session.commit()
        return True

    @classmethod
    def mark_all_as_read(cls, user_id: int, user_role: str) -> int:
        """Mark all relevant unread notifications as read for current user session."""
        notifications = cls._base_scope_query(user_id, user_role).filter(Notification.is_read.is_(False)).all()
        count = len(notifications)
        for n in notifications:
            n.is_read = True
        db.session.commit()
        return count
