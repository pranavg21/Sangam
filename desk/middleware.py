"""Only login, enrollment, verification, logout and health probes are unscoped."""

import json
import logging
from time import monotonic, time
from uuid import uuid4

from django.conf import settings
from django.contrib import auth
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db import DatabaseError
from django.http import Http404
from django.shortcuts import redirect
from django.utils.deprecation import MiddlewareMixin

from desk.exports import PreparedExport
from desk.models import AuthLog
from desk.services.base import Invalid, active_members, initial_check, workspace
from desk.views.errors import error

LOG = logging.getLogger("sangam")
PUBLIC = {"login", "enroll", "verify", "logout", "live", "ready"}
LOCK_FREE_POSTS = {"advice", "bank-intake"}
DOWNLOADS = {"export", "close-copy"}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'self'; "
    "base-uri 'none'; object-src 'none'"
)


class SecurityHeaders:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.trace_id = uuid4().hex
        start = monotonic()
        response = self.get_response(request)
        response["Content-Security-Policy"] = CSP
        response["X-Content-Type-Options"] = "nosniff"
        response["X-Frame-Options"] = "DENY"
        response["Permissions-Policy"] = "geolocation=(), camera=(), microphone=(), payment=()"
        response["Referrer-Policy"] = "same-origin"
        response["X-Request-ID"] = request.trace_id
        if not request.path.startswith(settings.STATIC_URL):
            response["Cache-Control"] = "private, no-store, max-age=0"
            view = getattr(getattr(request, "resolver_match", None), "url_name", "unknown")
            if view not in ("live", "ready") or response.status_code >= 400:
                LOG.info(
                    json.dumps(
                        {
                            "route": view,
                            "status": response.status_code,
                            "duration_ms": round((monotonic() - start) * 1000),
                            "id": request.trace_id,
                        }
                    )
                )
        return response


def bind(request, membership, *, fresh=False):
    request.session.cycle_key()
    request.session["assignment"] = str(membership.pk)
    request.session["role_version"] = membership.version
    if fresh:
        request.session["signed"] = request.session["verified"] = int(time())


class WorkspaceAccess(MiddlewareMixin):
    def __init__(self, get_response=None):
        super().__init__(get_response)
        self._checked = False

    def process_view(self, request, view, args, kwargs):
        name = request.resolver_match.url_name
        if name not in ("live", "ready"):
            request.get_host()
        if name == "live":
            return None
        try:
            if settings.MODE != "test" and (name == "ready" or not self._checked):
                initial_check()
                self._checked = True
            if name in PUBLIC:
                return view(request, *args, **kwargs)
            if (
                settings.DEMO
                and not request.user.is_authenticated
                and name == "overview"
                and request.method == "GET"
            ):
                demo = (
                    active_members()
                    .filter(user__username="demo.meera", site__organisation__synthetic=True)
                    .order_by("site__name")
                    .first()
                )
                if demo:
                    auth.login(
                        request, demo.user, backend="django.contrib.auth.backends.ModelBackend"
                    )
                    bind(request, demo, fresh=True)
            if (
                not request.user.is_authenticated
                or time() - request.session.get("signed", 0) >= 8 * 3600
            ):
                if request.user.is_authenticated:
                    auth.logout(request)
                return redirect("overview" if settings.DEMO and name != "overview" else "login")
            actor = (
                active_members()
                .filter(
                    user=request.user,
                    pk=request.session.get("assignment"),
                    site__organisation__synthetic=settings.DEMO,
                    version=request.session.get("role_version"),
                )
                .first()
            )
            if not actor:
                auth.logout(request)
                return redirect("login")
            request.actor = actor
            request.site = actor.site
            request.fresh = settings.DEMO or (
                0 <= time() - request.session.get("verified", 0) < 300
            )
            download = request.method == "POST" and name in DOWNLOADS
            with workspace(
                actor.site,
                write=request.method == "POST" and not download and name not in LOCK_FREE_POSTS,
                snapshot=download or (request.method == "GET" and name != "reauth"),
            ):
                if request.method == "POST":
                    if not active_members().filter(pk=actor.pk, version=actor.version).exists():
                        raise PermissionDenied
                    if request.POST.get("acting_as") != str(actor.pk):
                        raise Invalid(
                            "This form belongs to a different session. Refresh the page first."
                        )
                response = view(request, *args, **kwargs)
            if isinstance(response, PreparedExport):
                return response.release()
            if download and response.status_code == 200:
                raise Invalid("Export could not be authorized. Reopen Reports and try again.")
            return response
        except DatabaseError:
            LOG.error(json.dumps({"event": "database_unavailable", "id": request.trace_id}))
            return error(
                request,
                503,
                "Temporarily unavailable",
                "Use your local continuity sheet. Check the activity log before retrying.",
            )
        except Invalid as exc:
            return error(request, 400, "Check the details", str(exc))
        except ObjectDoesNotExist as exc:
            raise Http404 from exc
        except PermissionDenied:
            if hasattr(request, "actor"):
                AuthLog.objects.create(
                    principal=str(request.actor.pk), event="forbidden." + name[:24]
                )
            raise
