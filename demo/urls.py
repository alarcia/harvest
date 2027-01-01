"""The public demo's URLs: the landing page, and the app under /demo/ without
its admin."""

from django.urls import include, path
from django.views.generic import TemplateView

from . import views

urlpatterns = [
    path("", TemplateView.as_view(template_name="demo/landing.html"), name="landing"),
    path("demo/reviews/<int:pk>/propuesta/", views.review_suggest),
    path("demo/reviews/", include("reviews.urls")),
    path("demo/", include("packages.urls")),
]
