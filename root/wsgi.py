import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "root.settings")

application = get_wsgi_application()

from apps.employees.auth import warm_jwks_cache  # noqa: E402

warm_jwks_cache()
