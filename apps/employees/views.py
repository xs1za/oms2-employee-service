from django.http import HttpRequest
from django.shortcuts import render

from apps.employees.auth import READ_ROLES, authorize
from apps.employees.models import Person


def index_page(request: HttpRequest):
    return render(request, "index.html")


def about_page(request: HttpRequest):
    return render(request, "about.html")


def employees_page(request: HttpRequest):
    _, error = authorize(request, roles=READ_ROLES)
    if error:
        return error
    return render(request, "employees.html", context={"data": Person.objects.all()})
