from django.shortcuts import render


def error(request, status, title, detail):
    request.no_context = True
    return render(
        request, "error.html", {"status": status, "title": title, "detail": detail}, status=status
    )


def bad_request(request, exception=None):
    return error(request, 400, "Check the request", "Choose a permitted file and try again.")


def forbidden(request, exception=None):
    return error(
        request,
        403,
        "Access unavailable",
        "This action needs a different role or an active site assignment.",
    )


def missing(request, exception=None):
    return error(
        request, 404, "Record unavailable", "Check your selected hospital and the reference."
    )


def failed(request):
    return error(
        request,
        500,
        "We couldn't complete the request",
        "Check the latest activity before you retry. If this persists, use your continuity sheet.",
    )
