from django.test import Client, SimpleTestCase
from django.urls import resolve

from apps.healthcheck.views import health, live, ready


class HealthUrlTest(SimpleTestCase):
    def test_both_variants_resolve_to_the_same_view(self):
        for path, view in (
            ("/health", health),
            ("/health/", health),
            ("/health/live", live),
            ("/health/live/", live),
            ("/health/ready", ready),
            ("/health/ready/", ready),
        ):
            with self.subTest(path=path):
                self.assertIs(resolve(path).func, view)

    def test_cheap_health_endpoints_do_not_redirect(self):
        client = Client()
        for path in ("/health", "/health/", "/health/live", "/health/live/"):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("Location", response.headers)
