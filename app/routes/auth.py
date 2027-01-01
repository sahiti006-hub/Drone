from urllib.parse import urlparse
from flask import Blueprint, render_template, request, redirect, url_for, flash, abort
from app.services.auth_service import AuthService
from app.services.dev_auth_service import DevAuthService
from app.services.user_service import UserService

auth_bp = Blueprint("auth", __name__)


def _login_template_context(
    email: str = "",
    selected_dev_role: str = "DEVELOPER",
    dev_email: str = "",
    focus_dev_login: bool = False,
) -> dict:
    dev_enabled = DevAuthService.is_enabled()
    normalized_dev_role = (selected_dev_role or "DEVELOPER").strip().upper()
    if normalized_dev_role not in ("DEVELOPER", "ADMIN", "OPERATOR", "REQUESTER"):
        normalized_dev_role = "DEVELOPER"
    dev_roles = DevAuthService.get_public_role_options() if dev_enabled else []
    selected_email = dev_email
    if not selected_email and dev_roles:
        for opt in dev_roles:
            if opt["role"] == normalized_dev_role:
                selected_email = opt.get("email", "")
                break
    return {
        "email": email,
        "dev_login_enabled": dev_enabled,
        "dev_roles": dev_roles,
        "selected_dev_role": normalized_dev_role,
        "dev_email": selected_email,
        "focus_dev_login": bool(dev_enabled and focus_dev_login),
    }


def is_safe_redirect_url(target: str) -> bool:
    """Ensure the target redirection URL is local to prevent open-redirect vulnerabilities."""
    if not target:
        return False
    ref_url = urlparse(request.host_url)
    test_url = urlparse(target)
    return test_url.scheme in ("", "http", "https") and ref_url.netloc == (test_url.netloc or ref_url.netloc) and not target.startswith("//")


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    """Handle user authentication (redirects directly to dashboard in Public Demo Mode)."""
    from app.services.auth_service import is_public_demo_mode
    if is_public_demo_mode():
        return redirect(url_for("dashboard.index"))

    # If already logged in, redirect straight to dashboard
    current_user = AuthService.get_current_user()
    if current_user:
        return redirect(url_for("dashboard.index"))

    if request.method == "POST":
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        remember = bool(request.form.get("remember"))
        next_url = request.args.get("next") or request.form.get("next")

        if not email or not password:
            flash("Please enter both email and password.", "danger")
            return render_template("auth/login.html", **_login_template_context(email=email)), 400

        # Check rate-limiting
        is_locked, remaining_seconds = AuthService.is_rate_limited(email)
        if is_locked:
            flash(
                f"Too many failed login attempts. Account temporarily locked. Please retry in {remaining_seconds} seconds.",
                "danger",
            )
            return render_template("auth/login.html", **_login_template_context(email=email)), 429

        # Verify credentials
        try:
            user = UserService.authenticate(email, password)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error(f"Authentication database connectivity error: {exc}", exc_info=True)
            flash("Authentication service is temporarily unavailable. Database connection could not be established.", "danger")
            return render_template("auth/login.html", **_login_template_context(email=email)), 503

        if not user:
            AuthService.record_login_failure(email)
            flash("Invalid email or password. Please verify your credentials.", "danger")
            return render_template("auth/login.html", **_login_template_context(email=email)), 401

        if not user.is_active:
            flash("Your account has been deactivated. Contact the system administrator.", "danger")
            return render_template("auth/login.html", **_login_template_context(email=email)), 403

        # Login and establish session
        AuthService.login_user(user, remember=remember)
        flash(f"Welcome back, {user.full_name}.", "success")

        if next_url and is_safe_redirect_url(next_url):
            return redirect(next_url)
        return redirect(url_for("dashboard.index"))

    return render_template(
        "auth/login.html",
        **_login_template_context(focus_dev_login=(request.args.get("dev") == "1")),
    )


@auth_bp.route("/login/dev", methods=["GET", "POST"])
def dev_login():
    """Temporary role-based login strictly restricted to local development mode."""
    import logging
    from app.services.auth_service import is_public_demo_mode
    if is_public_demo_mode():
        return redirect(url_for("dashboard.index"))

    if not DevAuthService.is_enabled():
        abort(404)

    next_url = request.args.get("next") or request.form.get("next")
    if request.method == "GET":
        if next_url and is_safe_redirect_url(next_url):
            return redirect(url_for("auth.login", dev="1", next=next_url) + "#devLoginSection")
        return redirect(url_for("auth.login", dev="1") + "#devLoginSection")

    role = request.form.get("dev_role", "").strip().upper()
    dev_email = request.form.get("dev_email", "").strip().lower()
    # Do not modify passwords during comparison
    password = request.form.get("dev_password", "")
    diag_log = logging.getLogger(__name__)

    if not role or not dev_email or not password:
        diag_log.info(
            "[DEV_LOGIN_ROUTE] role=%s email_present=%s password_present=%s outcome=missing_fields",
            role or "EMPTY",
            bool(dev_email),
            bool(password),
        )
        flash("Please select a role and enter both its configured email and temporary password.", "danger")
        return (
            render_template(
                "auth/login.html",
                **_login_template_context(
                    selected_dev_role=role or "DEVELOPER",
                    dev_email=dev_email,
                    focus_dev_login=True,
                ),
            ),
            400,
        )

    rate_key = f"dev:{role.lower()}"
    is_locked, remaining_seconds = AuthService.is_rate_limited(rate_key)
    if is_locked:
        diag_log.info("[DEV_LOGIN_ROUTE] role=%s outcome=rate_limited remaining_s=%s", role, remaining_seconds)
        flash(
            f"Too many failed development login attempts. Please retry in {remaining_seconds} seconds.",
            "danger",
        )
        return (
            render_template(
                "auth/login.html",
                **_login_template_context(
                    selected_dev_role=role,
                    dev_email=dev_email,
                    focus_dev_login=True,
                ),
            ),
            429,
        )

    dev_user, err_code = DevAuthService.authenticate(role, password, email=dev_email)
    if err_code == "disabled":
        abort(404)
    if err_code == "invalid_role":
        flash("Invalid development role selected.", "danger")
        return (
            render_template(
                "auth/login.html",
                **_login_template_context(dev_email=dev_email, focus_dev_login=True),
            ),
            400,
        )
    if err_code == "unconfigured":
        flash(
            f"Temporary password for {role} is not configured. "
            f"Set DEV_LOGIN_{role}_PASSWORD or configure dev_auth.local.json.",
            "warning",
        )
        return (
            render_template(
                "auth/login.html",
                **_login_template_context(
                    selected_dev_role=role,
                    dev_email=dev_email,
                    focus_dev_login=True,
                ),
            ),
            503,
        )
    if not dev_user:
        AuthService.record_login_failure(rate_key)
        flash("Invalid temporary development credentials for the selected role.", "danger")
        return (
            render_template(
                "auth/login.html",
                **_login_template_context(
                    selected_dev_role=role,
                    dev_email=dev_email,
                    focus_dev_login=True,
                ),
            ),
            401,
        )

    AuthService.login_dev_user(dev_user)
    flash(f"Signed in via Development Mode as {dev_user.role}. Temporary session active.", "info")

    if next_url and is_safe_redirect_url(next_url):
        return redirect(next_url)
    return redirect(url_for("dashboard.index"))


@auth_bp.route("/logout", methods=["GET", "POST"])
def logout():
    from app.services.auth_service import is_public_demo_mode
    if is_public_demo_mode():
        return redirect(url_for("dashboard.index"))
    """Terminate the authenticated user session."""
    AuthService.logout_user()
    flash("You have been signed out safely.", "info")
    return redirect(url_for("auth.login"))
