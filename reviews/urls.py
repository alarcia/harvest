from django.urls import path

from . import views

urlpatterns = [
    path("", views.reviews_list, name="reviews_list"),
    path("como-funciona/", views.vine_rules, name="vine_rules"),
    path("<int:pk>/", views.review_detail, name="review_detail"),
    path("<int:pk>/borrador/", views.review_edit, name="review_edit"),
    path("<int:pk>/propuesta/", views.review_suggest, name="review_suggest"),
    path("<int:pk>/etiquetas/", views.review_tag_add, name="review_tag_add"),
    path(
        "<int:pk>/etiquetas/<int:tag_pk>/quitar/",
        views.review_tag_remove,
        name="review_tag_remove",
    ),
    path("<int:pk>/publicada/", views.review_approve, name="review_approve"),
    path("<int:pk>/confirmar-publicada/", views.review_mark_published, name="review_mark_published"),
    path("<int:pk>/eliminar/", views.review_delete, name="review_delete"),
]
