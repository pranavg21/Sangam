from django.urls import include, path

urlpatterns = [path("", include("desk.urls"))]

handler400 = "desk.views.errors.bad_request"
handler403 = "desk.views.errors.forbidden"
handler404 = "desk.views.errors.missing"
handler500 = "desk.views.errors.failed"
