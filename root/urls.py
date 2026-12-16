from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import path

from apps.employees.api import (
    change_legal_name,
    create_person,
    create_person_document,
    create_person_identifier,
    create_work_period,
    me_documents,
    me_engagement_type,
    me_identifiers,
    me_performer_profile,
    merge_person_api,
    internal_performer_booking_state,
    performer_profile,
    performer_rating_unblock,
    person_addresses,
    register_person,
    replace_person_document,
    set_primary_address,
    terminate_work_period,
    verify_engagement_type,
    verify_person_contact,
    verify_person_document,
    verify_person_identifier,
)
from apps.employees.metrics import metrics_view
from apps.employees.views import about_page, employees_page, index_page
from apps.healthcheck.views import health, live, ready

urlpatterns = [
    path("health", health),
    path("health/", health),
    path("health/live", live),
    path("health/live/", live),
    path("health/ready", ready),
    path("health/ready/", ready),
    path("metrics", metrics_view),
    path("metrics/", metrics_view),
    path("admin/", admin.site.urls),
    path("", index_page),
    path("about/", about_page),
    path("employees/", employees_page),
    path("api/v1/people", create_person),
    path("api/v1/people/registration", register_person),
    path("api/v1/me/performer-profile", me_performer_profile),
    path("api/v1/me/performer-profile/engagement-type", me_engagement_type),
    path("api/v1/me/documents", me_documents),
    path("api/v1/me/identifiers/<str:identifier_type>", me_identifiers),
    path("api/v1/people/<int:person_id>/contacts/<int:contact_id>/verify", verify_person_contact),
    path("api/v1/people/<int:person_id>/performer-profile", performer_profile),
    path("api/v1/people/<int:person_id>/performer-rating/unblock", performer_rating_unblock),
    path("api/v1/internal/people/<int:person_id>/booking-state", internal_performer_booking_state),
    path("api/v1/people/<int:person_id>/performer-profile/engagement-type/verify", verify_engagement_type),
    path("api/v1/people/<int:person_id>/work-periods", create_work_period),
    path("api/v1/work-periods/<int:work_period_id>/terminate", terminate_work_period),
    path("api/v1/people/<int:person_id>/addresses", person_addresses),
    path("api/v1/people/<int:person_id>/addresses/<int:address_id>/set-primary", set_primary_address),
    path("api/v1/people/<int:duplicate_person_id>/merge", merge_person_api),
    path("api/v1/people/<int:person_id>/documents", create_person_document),
    path("api/v1/people/<int:person_id>/documents/<int:document_id>/verify", verify_person_document),
    path("api/v1/people/<int:person_id>/documents/<int:document_id>/replace", replace_person_document),
    path("api/v1/people/<int:person_id>/identifiers", create_person_identifier),
    path("api/v1/people/<int:person_id>/identifiers/<int:identifier_id>/verify", verify_person_identifier),
    path("api/v1/people/<int:person_id>/legal-name-changes", change_legal_name),
] + static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
