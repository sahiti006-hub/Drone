"""Temporary Development-Only Role Login Service.

Provides isolated, in-memory temporary login sessions for local development
without creating fake database users, modifying existing records, or weakening
production authentication.

Security guarantees:
- STRICTLY disabled when VERCEL=1 or FLASK_ENV=production or app config ENV=='production',
  even if ENABLE_DEV_LOGIN=1 is set.
- Credentials are read strictly from environment variables (DEV_LOGIN_<ROLE>_PASSWORD)
  or the gitignored local file `dev_auth.local.json`.
- Zero hardcoded fallback passwords; unconfigured roles fail closed.
- Constant-time password verification using hmac.compare_digest.
- Passwords are never exposed to templates, JSON responses, or logs.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flask import current_app, has_app_context

from app.models.user import ROLE_PERMISSIONS, UserRole

logger = logging.getLogger(__name__)

DEV_CONFIG_FILE = Path(__file__).resolve().parent.parent.parent / "dev_auth.local.json"

DEVELOPER_ROLE = "DEVELOPER"

DEV_ROLES: dict[str, dict[str, str]] = {
    "DEVELOPER": {
        "role": "DEVELOPER",
        "label": "Developer Login",
        "icon": "🛠️",
        "description": "Diagnostics, routes & local runtime overview",
        "env_password": "DEV_LOGIN_DEVELOPER_PASSWORD",
        "env_email": "DEV_LOGIN_DEVELOPER_EMAIL",
        "default_email": "dev@local.invalid",
        "default_name": "Local Developer (Dev Session)",
        "dashboard_endpoint": "dashboard.developer_dashboard",
    },
    "ADMIN": {
        "role": "ADMIN",
        "label": "Admin Login",
        "icon": "🛡️",
        "description": "Fleet oversight, pricing, weather & analytics",
        "env_password": "DEV_LOGIN_ADMIN_PASSWORD",
        "env_email": "DEV_LOGIN_ADMIN_EMAIL",
        "default_email": "admin@dev.local.invalid",
        "default_name": "Dev Admin (Dev Session)",
        "dashboard_endpoint": "dashboard.admin_dashboard",
    },
    "OPERATOR": {
        "role": "OPERATOR",
        "label": "Operator Login",
        "icon": "🎮",
        "description": "Dispatch console, allocation & mission control",
        "env_password": "DEV_LOGIN_OPERATOR_PASSWORD",
        "env_email": "DEV_LOGIN_OPERATOR_EMAIL",
        "default_email": "operator@dev.local.invalid",
        "default_name": "Dev Operator (Dev Session)",
        "dashboard_endpoint": "dashboard.operator_dashboard",
    },
    "REQUESTER": {
        "role": "REQUESTER",
        "label": "Requester Login",
        "icon": "📦",
        "description": "Booking workflow, requests & delivery tracking",
        "env_password": "DEV_LOGIN_REQUESTER_PASSWORD",
        "env_email": "DEV_LOGIN_REQUESTER_EMAIL",
        "default_email": "requester@dev.local.invalid",
        "default_name": "Dev Requester (Dev Session)",
        "dashboard_endpoint": "dashboard.requester_dashboard",
    },
}

DEVELOPER_PERMISSIONS = {
    "view_developer_dashboard",
    "view_analytics",
    "run_simulation",
}


class _EmptyRelation:
    """Read-only empty stand-in for SQLAlchemy dynamic relationships on DevSessionUser."""

    def all(self) -> list[Any]:
        return []

    def count(self) -> int:
        return 0

    def first(self) -> None:
        return None

    def order_by(self, *args: Any, **kwargs: Any) -> "_EmptyRelation":
        return self


@dataclass(frozen=True)
class DevSessionUser:
    """In-memory temporary session identity (never persisted to the database)."""

    role: str
    full_name: str
    email: str
    id: int = 0
    is_active: bool = True
    is_dev_session: bool = True

    @property
    def saved_locations(self) -> _EmptyRelation:
        return _EmptyRelation()

    @property
    def is_admin(self) -> bool:
        return self.role == UserRole.ADMIN.value

    @property
    def is_operator(self) -> bool:
        return self.role == UserRole.OPERATOR.value

    @property
    def is_requester(self) -> bool:
        return self.role == UserRole.REQUESTER.value

    @property
    def is_developer(self) -> bool:
        return self.role == DEVELOPER_ROLE

    def has_permission(self, permission: str) -> bool:
        if self.role == DEVELOPER_ROLE:
            return permission in DEVELOPER_PERMISSIONS
        try:
            role_enum = UserRole(self.role)
        except ValueError:
            return False
        return permission in ROLE_PERMISSIONS.get(role_enum, set())

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "full_name": self.full_name,
            "email": self.email,
            "role": self.role,
            "is_active": self.is_active,
            "is_dev_session": True,
        }


class DevAuthService:
    """Manages development-only temporary credential lookup and verification."""

    @staticmethod
    def is_enabled() -> bool:
        """Return True ONLY in local development (or explicit flag outside production/Vercel)."""
        # Hard deny on Vercel or any production environment — non-overridable
        if os.getenv("VERCEL") == "1":
            return False

        env_var = os.getenv("FLASK_ENV", "").strip().lower()
        app_env = ""
        if has_app_context():
            app_env = str(current_app.config.get("ENV", "")).strip().lower()

        if env_var == "production" or app_env == "production":
            return False

        if os.getenv("ENABLE_DEV_LOGIN", "0").strip() == "1":
            return True

        return app_env == "development" or env_var == "development"

    @staticmethod
    def _load_local_config() -> dict[str, Any]:
        """Read gitignored dev_auth.local.json if present (never logged)."""
        if not DEV_CONFIG_FILE.exists():
            return {}
        try:
            data = json.loads(DEV_CONFIG_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @classmethod
    def get_role_credentials_with_source(cls, role: str) -> tuple[str | None, str, str, str]:
        """Return (password_or_None, normalized_email, full_name, password_source) for the requested role."""
        meta = DEV_ROLES[role]
        local_cfg = cls._load_local_config()
        role_cfg = local_cfg.get(role.lower(), {}) if isinstance(local_cfg.get(role.lower()), dict) else {}

        env_pwd = os.getenv(meta["env_password"])
        raw_file_pwd = role_cfg.get("password")
        file_pwd = raw_file_pwd if isinstance(raw_file_pwd, str) else ""
        # Preserve password characters verbatim — never strip or alter passwords
        if env_pwd:
            password, source = env_pwd, "env"
        elif file_pwd:
            password, source = file_pwd, "file"
        else:
            password, source = None, "none"

        env_email = os.getenv(meta["env_email"], "").strip().lower()
        file_email = str(role_cfg.get("email", "")).strip().lower()
        email = env_email or file_email or meta["default_email"].strip().lower()
        full_name = str(role_cfg.get("full_name", "")).strip() or meta["default_name"]
        return password, email, full_name, source

    @classmethod
    def get_role_credentials(cls, role: str) -> tuple[str | None, str, str]:
        """Return (password_or_None, normalized_email, full_name) for the requested role."""
        password, email, full_name, _ = cls.get_role_credentials_with_source(role)
        return password, email, full_name

    @classmethod
    def get_public_role_options(cls) -> list[dict[str, Any]]:
        """Return non-sensitive metadata for rendering the role selector UI (never includes passwords)."""
        options: list[dict[str, Any]] = []
        for role_key in ("DEVELOPER", "ADMIN", "OPERATOR", "REQUESTER"):
            meta = DEV_ROLES[role_key]
            pwd, email, _ = cls.get_role_credentials(role_key)
            options.append({
                "role": meta["role"],
                "label": meta["label"],
                "icon": meta["icon"],
                "description": meta["description"],
                "email": email,
                "env_password": meta["env_password"],
                "configured": bool(pwd),
            })
        return options

    @staticmethod
    def _log_local_diag(
        role: str,
        config_found: bool,
        source: str,
        email_matched: bool,
        password_matched: bool,
        succeeded: bool,
        reason: str,
    ) -> None:
        """Emit safe local-only dev-login diagnostics (never logs passwords, hashes, or secrets)."""
        if os.getenv("VERCEL") == "1":
            return
        if os.getenv("FLASK_ENV", "").strip().lower() == "production":
            return
        logger.info(
            "[DEV_AUTH_DIAG] role=%s config_found=%s source=%s email_matched=%s password_matched=%s succeeded=%s reason=%s",
            role,
            config_found,
            source,
            email_matched,
            password_matched,
            succeeded,
            reason,
        )

    @classmethod
    def authenticate(cls, role: str, password: str, email: str = "") -> tuple[DevSessionUser | None, str | None]:
        """Authenticate a temporary dev role login against both configured email and password.

        Returns:
            (DevSessionUser, None) on success
            (None, error_code) where error_code is 'disabled', 'invalid_role', 'unconfigured', or 'invalid_credentials'
        """
        role_key = (role or "").strip().upper()
        if not cls.is_enabled():
            return None, "disabled"

        if role_key not in DEV_ROLES:
            cls._log_local_diag(role_key or "EMPTY", False, "none", False, False, False, "invalid_role")
            return None, "invalid_role"

        expected_password, expected_email, full_name, source = cls.get_role_credentials_with_source(role_key)
        if not expected_password:
            cls._log_local_diag(role_key, False, source, False, False, False, "unconfigured")
            return None, "unconfigured"

        normalized_email = (email or "").strip().lower()
        email_ok = bool(normalized_email) and hmac.compare_digest(
            normalized_email.encode("utf-8"),
            expected_email.encode("utf-8"),
        )
        password_ok = isinstance(password, str) and bool(password) and hmac.compare_digest(
            password.encode("utf-8"),
            expected_password.encode("utf-8"),
        )

        if not (email_ok and password_ok):
            if not email_ok and not password_ok:
                reason = "email_and_password_mismatch"
            elif not email_ok:
                reason = "email_mismatch"
            else:
                reason = "password_mismatch"
            cls._log_local_diag(role_key, True, source, email_ok, password_ok, False, reason)
            return None, "invalid_credentials"

        cls._log_local_diag(role_key, True, source, True, True, True, "ok")
        return DevSessionUser(
            role=role_key,
            full_name=full_name,
            email=expected_email,
        ), None
