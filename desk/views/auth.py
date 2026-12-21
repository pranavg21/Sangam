"""Password plus a user-verified WebAuthn ceremony. Demo switching is deliberately separate."""

import json
import time
from datetime import timedelta
from uuid import UUID

import webauthn
from django.conf import settings
from django.contrib import auth, messages
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import Resolver404, resolve
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    UserVerificationRequirement,
)

from desk.middleware import bind
from desk.models import Authenticator, AuthLog, Enrollment, Membership, Throttle
from desk.services.base import active_members
from desk.views.errors import error


def csrf_failure(request, reason=""):
    return error(
        request,
        403,
        "Refresh this page",
        "Your sign-in or form has expired. Reload the page and review your change again.",
    )


def protect(value):
    return salted_hmac("sangam-auth", value, algorithm="sha256").hexdigest()


def client_ip(request):
    if settings.SECURE_PROXY_SSL_HEADER and request.META.get("HTTP_X_FORWARDED_FOR"):
        return request.META["HTTP_X_FORWARDED_FOR"].split(",")[-1].strip()[:64]
    return (request.META.get("REMOTE_ADDR") or "").strip()[:64]


def throttle_buckets(request, prefix, username):
    ip = client_ip(request)
    return (
        (protect(f"{prefix}:{ip}:{username}"), 6),
        (protect(f"{prefix}:ip:{ip}"), 24),
    )


def limited(buckets):
    cutoff = timezone.now() - timedelta(minutes=10)
    counts = dict(
        Throttle.objects.filter(key__in=[key for key, _ in buckets], start__gt=cutoff).values_list(
            "key", "count"
        )
    )
    return any(counts.get(key, 0) >= cap for key, cap in buckets)


def record_failure(buckets):
    now = timezone.now()
    with transaction.atomic():
        for key, _ in sorted(buckets):
            item, _ = Throttle.objects.select_for_update().get_or_create(
                key=key, defaults={"start": now}
            )
            if now - item.start >= timedelta(minutes=10):
                item.count = 0
                item.start = now
            item.count = min(item.count + 1, 10000)
            item.save()


def safe_back(path):
    if (
        not path
        or not path.startswith("/")
        or path.startswith("//")
        or "\\" in path
        or any(ord(c) < 32 for c in path)
    ):
        return "/"
    try:
        m = resolve(path)
    except Resolver404:
        return "/"
    if m.url_name not in {
        "overview",
        "settlements",
        "run",
        "exceptions",
        "exception",
        "approvals",
        "approval",
        "reports",
        "team",
        "bank",
        "credit",
        "member",
        "close",
        "rules",
        "guide",
        "coverage",
        "activity",
        "line",
    }:
        return "/"
    return path


def begin(request, user, stage, **data):
    if stage == "enroll":
        opts = webauthn.generate_registration_options(
            rp_id=settings.RP_ID,
            rp_name="Sangam",
            user_name=user.username,
            user_id=bytes.fromhex(protect(str(user.pk))),
            authenticator_selection=AuthenticatorSelectionCriteria(
                user_verification=UserVerificationRequirement.REQUIRED
            ),
        )
    else:
        allow = [PublicKeyCredentialDescriptor(id=bytes(k.credential_id)) for k in user.keys.all()]
        if not allow:
            return error(
                request,
                403,
                "No key available",
                "Contact the hospital administrator to confirm enrolment.",
            )
        opts = webauthn.generate_authentication_options(
            rp_id=settings.RP_ID,
            allow_credentials=allow,
            user_verification=UserVerificationRequirement.REQUIRED,
        )
    request.session.cycle_key()
    request.session["ceremony"] = {
        "uid": user.pk,
        "hash": user.get_session_auth_hash(),
        "stage": stage,
        "challenge": bytes_to_base64url(opts.challenge),
        "start": int(time.time()),
        **data,
    }
    return render(
        request, "auth/verify.html", {"options": webauthn.options_to_json(opts), "stage": stage}
    )


@require_http_methods(["GET", "POST"])
def login(request):
    if settings.DEMO:
        return render(request, "auth/demo.html")
    if request.user.is_authenticated:
        return redirect("overview")
    problem = None
    status = 200
    if request.method == "POST":
        username = request.POST.get("username", "").lower().strip()[:150]
        principal = protect(username)
        buckets = throttle_buckets(request, "login", username)
        if limited(buckets):
            AuthLog.objects.create(principal=principal, event="sign-in.limited")
            return error(
                request, 429, "Too many attempts", "Wait ten minutes before signing in again."
            )
        user = auth.authenticate(
            request, username=username, password=request.POST.get("password", "")[:256]
        )
        if (
            user
            and active_members().filter(user=user, site__organisation__synthetic=False).exists()
            and user.keys.exists()
        ):
            return begin(request, user, "login")
        record_failure(buckets)
        AuthLog.objects.create(principal=principal, event="sign-in.failed")
        problem = "Check your credentials or contact your administrator."
        status = 401
    return render(request, "auth/login.html", {"problem": problem}, status=status)


@require_http_methods(["GET", "POST"])
def enroll(request):
    if settings.DEMO:
        raise Http404
    if request.user.is_authenticated:
        return redirect("overview")
    problem = None
    if request.method == "POST":
        value = protect(request.POST.get("invite", "")[:128])
        username = request.POST.get("username", "").strip().lower()[:150]
        buckets = throttle_buckets(request, "invite", username)
        if limited(buckets):
            return error(
                request, 429, "Too many attempts", "Wait ten minutes and check your invitation."
            )
        e = (
            Enrollment.objects.filter(
                user__username=username,
                user__is_active=True,
                token_hash=value,
                expires__gt=timezone.now(),
            )
            .select_related("user")
            .first()
        )
        if (
            not e
            or e.user.keys.exists()
            or not active_members()
            .filter(user=e.user, site__organisation__synthetic=False)
            .exists()
        ):
            record_failure(buckets)
            AuthLog.objects.create(principal=protect(username), event="enrolment.failed")
            problem = "Check the invitation, account name and expiry with your administrator."
        else:
            password = request.POST.get("password", "")
            try:
                if len(password) > 256:
                    raise ValidationError("Use a password of at most 256 characters.")
                validate_password(password, e.user)
            except ValidationError as exc:
                problem = " ".join(exc.messages)
            else:
                return begin(
                    request, e.user, "enroll", invite=value, password=make_password(password)
                )
    return render(request, "auth/enroll.html", {"problem": problem}, status=422 if problem else 200)


@require_GET
def reauth(request):
    if settings.DEMO:
        return redirect("overview")
    return begin(
        request,
        request.user,
        "reauth",
        back=safe_back(request.GET.get("back")),
        membership=str(request.actor.pk),
    )


def complete(request, ceremony):
    stage = ceremony["stage"]
    user = auth.get_user_model().objects.select_for_update().get(pk=ceremony["uid"], is_active=True)
    if user.get_session_auth_hash() != ceremony["hash"]:
        raise ValueError
    assignment = active_members().filter(user=user, site__organisation__synthetic=False)
    if stage == "reauth":
        if (
            not request.user.is_authenticated
            or request.user.pk != user.pk
            or ceremony.get("membership") != request.session.get("assignment")
            or time.time() - request.session.get("signed", 0) > 8 * 3600
        ):
            raise ValueError
        assignment = assignment.filter(
            pk=ceremony["membership"], version=request.session.get("role_version")
        )
    member = assignment.order_by("site__name").first()
    raw = request.POST.get("credential", "")
    if not member or len(raw) > 32768:
        raise ValueError
    credential = json.loads(raw)
    if not isinstance(credential, dict):
        raise ValueError
    args = {
        "credential": credential,
        "expected_challenge": base64url_to_bytes(ceremony["challenge"]),
        "expected_rp_id": settings.RP_ID,
        "expected_origin": settings.ORIGIN,
        "require_user_verification": True,
    }
    if stage == "enroll":
        invite = Enrollment.objects.get(
            user=user, token_hash=ceremony["invite"], expires__gt=timezone.now()
        )
        if user.keys.exists():
            raise ValueError
        reg = webauthn.verify_registration_response(**args)
        Authenticator.objects.create(
            user=user,
            credential_id=reg.credential_id,
            public_key=reg.credential_public_key,
            counter=reg.sign_count,
            label="Primary passkey",
            last_used=timezone.now(),
        )
        user.password = ceremony["password"]
        user.save(update_fields=["password"])
        invite.delete()
    else:
        key = Authenticator.objects.select_for_update().get(
            user=user, credential_id=base64url_to_bytes(credential["id"])
        )
        result = webauthn.verify_authentication_response(
            credential_public_key=bytes(key.public_key),
            credential_current_sign_count=key.counter,
            **args,
        )
        key.counter = result.new_sign_count
        key.last_used = timezone.now()
        key.save(update_fields=["counter", "last_used"])
    AuthLog.objects.create(principal=protect(user.username), event=stage + ".verified")
    if stage == "reauth":
        request.session.cycle_key()
        request.session["verified"] = int(time.time())
        messages.success(
            request, "Identity verified. Sensitive actions are available for five minutes."
        )
        return redirect(safe_back(ceremony["back"]))
    auth.login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    bind(request, member, fresh=True)
    ip = client_ip(request)
    Throttle.objects.filter(
        key__in=[protect(f"login:{ip}:{user.username}"), protect(f"invite:{ip}:{user.username}")]
    ).delete()
    return redirect("overview")


@require_POST
def verify(request):
    if settings.DEMO:
        raise Http404
    challenge = request.session.pop("ceremony", None)
    try:
        if not challenge or not 0 <= time.time() - challenge["start"] <= 120:
            raise ValueError
        with transaction.atomic():
            return complete(request, challenge)
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        WebAuthnException,
        IntegrityError,
        auth.get_user_model().DoesNotExist,
        Enrollment.DoesNotExist,
        Authenticator.DoesNotExist,
    ):
        AuthLog.objects.create(
            principal=protect(str((challenge or {}).get("uid", ""))), event="key.failed"
        )
        return error(
            request,
            403,
            "Passkey verification failed",
            "Restart sign-in or contact the hospital administrator.",
        )


@require_POST
def logout(request):
    if request.user.is_authenticated:
        AuthLog.objects.create(principal=protect(request.user.username), event="signed-out")
    auth.logout(request)
    response = redirect("login")
    response["Clear-Site-Data"] = '"cache", "storage"'
    return response


@require_POST
def switch(request):
    try:
        member = active_members().get(
            pk=UUID(request.POST.get("member", "")), site__organisation__synthetic=settings.DEMO
        )
    except (ValueError, Membership.DoesNotExist) as exc:
        raise PermissionDenied from exc
    if settings.DEMO:
        if not member.user.username.startswith("demo."):
            raise PermissionDenied
        auth.logout(request)
        auth.login(request, member.user, backend="django.contrib.auth.backends.ModelBackend")
    elif request.user.pk != member.user_id:
        raise PermissionDenied
    bind(request, member, fresh=settings.DEMO)
    if not settings.DEMO:
        request.session["verified"] = 0
    AuthLog.objects.create(principal=str(member.pk), event="workspace.changed")
    messages.info(request, f"{member.name} · {member.site.name}")
    return redirect(
        safe_back(request.POST.get("back")) if request.site.pk == member.site_id else "/"
    )


@require_GET
def live(request):
    return HttpResponse("ok", content_type="text/plain")


@require_GET
def ready(request):
    from django.db import connection

    with connection.cursor() as c:
        c.execute("SELECT 1 FROM desk_run LIMIT 0")
    return HttpResponse("ready", content_type="text/plain")
