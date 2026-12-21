from functools import wraps
from uuid import UUID

from django.contrib import messages
from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import redirect
from django.views.decorators.http import require_POST

from desk.models import Receipt
from desk.services.base import Conflict, Invalid, audit, digest, ensure_writer, require
from desk.views.errors import error


def command(fn):
    """Under the middleware site lock, changes and their replay result commit together."""

    @wraps(fn)
    @require_POST
    def wrapped(request, *args, **kwargs):
        try:
            operation = UUID(request.POST.get("operation", ""))
        except (ValueError, TypeError) as exc:
            raise Invalid("Reload this page to obtain a fresh confirmation.") from exc
        if any(len(v) != 1 for _, v in request.POST.lists()):
            raise Invalid("Remove duplicate fields and review the change again.")
        fp = digest(
            [
                request.path,
                str(request.actor.pk),
                request.actor.version,
                {
                    k: v
                    for k, v in request.POST.items()
                    if k not in ("csrfmiddlewaretoken", "operation")
                },
            ]
        )
        previous = Receipt.objects.filter(site=request.site, operation=operation).first()
        if previous:
            if previous.actor_id != request.actor.pk or previous.fingerprint != fp:
                return error(
                    request,
                    409,
                    "Already submitted",
                    "The earlier request differs. Reload before starting a new action.",
                )
            messages.info(request, "Already saved. Showing the original result.")
            return redirect(previous.result)
        try:
            with transaction.atomic():
                ensure_writer(request.actor)
                response = fn(request, *args, **kwargs)
                if (
                    response.status_code not in (302, 303)
                    or not response.url.startswith("/")
                    or response.url.startswith("//")
                ):
                    raise RuntimeError("A command must redirect to a local resource.")
                Receipt.objects.create(
                    site=request.site,
                    operation=operation,
                    actor=request.actor,
                    fingerprint=fp,
                    result=response.url,
                )
                return response
        except (Invalid, IntegrityError) as exc:
            if isinstance(exc, IntegrityError):
                exc = Conflict(
                    "The change conflicts with a saved record. Refresh and check the activity log."
                )
            audit(
                request.actor,
                "change.blocked",
                request.actor,
                "Stopped a change that did not pass review.",
                {"route": request.resolver_match.url_name, "conflict": isinstance(exc, Conflict)},
            )
            return error(
                request, 409 if isinstance(exc, Conflict) else 422, "Change not saved", str(exc)
            )
        except ObjectDoesNotExist as exc:
            raise Http404 from exc

    return wrapped


def sensitive(fn):
    @wraps(fn)
    def wrapped(request, *args, **kwargs):
        require(request.actor)
        if not request.fresh:
            messages.info(request, "Verify your passkey again, then repeat this action.")
            return redirect("reauth")
        return fn(request, *args, **kwargs)

    return wrapped
