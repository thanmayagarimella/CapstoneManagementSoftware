from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import Client, override_settings
from django.urls import reverse

import pytest

from core.models import Batch, LoginThrottle, SubmissionFile, Team, University, User


pytestmark = pytest.mark.django_db


def test_demo_seed_is_fake_passwordless_and_idempotent(tmp_path):
    with override_settings(PRIVATE_UPLOAD_ROOT=tmp_path):
        call_command("seed_demo", verbosity=0)
        call_command("seed_demo", verbosity=0)

    university = University.objects.get(is_demo=True)
    assert university.status == University.Status.APPROVED
    assert Batch.objects.filter(department__university=university).count() == 2
    assert Team.objects.filter(batch__department__university=university).count() == 3
    assert User.objects.filter(university=university).count() == 9
    assert all(not user.has_usable_password() for user in User.objects.filter(university=university))
    assert SubmissionFile.objects.filter(submission__team__batch__department__university=university).count() == 1


def test_only_one_university_can_be_marked_as_demo():
    University.objects.create(name="Demo University", is_demo=True, status=University.Status.APPROVED)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            University.objects.create(name="Second Demo University", is_demo=True, status=University.Status.APPROVED)


def test_demo_seed_refuses_to_take_over_an_existing_account():
    other = University.objects.create(name="Existing University", status=University.Status.APPROVED)
    original = User.objects.create_user(
        email="coordinator@demo.capstone.test", name="Real Coordinator",
        role=User.Role.COORDINATOR, university=other,
    )
    with pytest.raises(CommandError, match="Refusing to take over non-demo account"):
        call_command("seed_demo", verbosity=0)
    original.refresh_from_db()
    assert original.university == other
    assert original.name == "Real Coordinator"


def test_non_demo_users_cannot_receive_a_demo_role_login(client):
    university = University.objects.create(name="Regular University", status=University.Status.APPROVED)
    user = User.objects.create_user(
        email="regular-coordinator@example.test", name="Regular Coordinator",
        role=User.Role.COORDINATOR, university=university,
    )
    with override_settings(DEMO_LOGIN_ENABLED=True):
        assert client.post(reverse("demo_login", args=[User.Role.COORDINATOR])).status_code == 404
    assert "_auth_user_id" not in client.session


@override_settings(LOGIN_RATE_LIMIT_ATTEMPTS=2, LOGIN_RATE_LIMIT_WINDOW_SECONDS=900, LOGIN_RATE_LIMIT_LOCK_SECONDS=300)
def test_password_login_is_rate_limited_per_client_ip(client):
    university = University.objects.create(name="Login University", status=University.Status.APPROVED)
    user = User.objects.create_user(
        email="login-coordinator@example.test", password="StrongPass-1234!", name="Login Coordinator",
        role=User.Role.COORDINATOR, university=university,
    )
    for _ in range(2):
        response = client.post(reverse("login"), {"email": user.email, "password": "incorrect"})
        assert response.status_code == 400
    throttle = LoginThrottle.objects.get()
    assert throttle.attempt_count == 2
    assert throttle.blocked_until is not None
    assert len(throttle.key_digest) == 64
    assert user.email not in throttle.key_digest
    assert client.post(reverse("login"), {"email": user.email, "password": "StrongPass-1234!"}).status_code == 429

    other_ip_client = Client()
    response = other_ip_client.post(
        reverse("login"), {"email": user.email, "password": "StrongPass-1234!"}, REMOTE_ADDR="127.0.0.2",
    )
    assert response.status_code == 302


@override_settings(LOGIN_RATE_LIMIT_ATTEMPTS=1, LOGIN_RATE_LIMIT_TRUST_X_REAL_IP=True)
def test_login_throttle_uses_proxy_ip_only_when_explicitly_trusted(client):
    university = University.objects.create(name="Proxy Login University", status=University.Status.APPROVED)
    user = User.objects.create_user(
        email="proxy-login@example.test", password="StrongPass-1234!", name="Proxy Coordinator",
        role=User.Role.COORDINATOR, university=university,
    )
    client.post(reverse("login"), {"email": user.email, "password": "incorrect"}, REMOTE_ADDR="10.0.0.2", HTTP_X_REAL_IP="198.51.100.14")
    other_client = Client()
    response = other_client.post(
        reverse("login"), {"email": user.email, "password": "StrongPass-1234!"},
        REMOTE_ADDR="10.0.0.3", HTTP_X_REAL_IP="198.51.100.14",
    )
    assert response.status_code == 429


@override_settings(LOGIN_RATE_LIMIT_ATTEMPTS=1)
def test_admin_login_route_uses_the_same_rate_limit(client):
    admin = User.objects.create_superuser(email="platform-login@example.test", password="StrongPass-1234!", name="Platform Admin")
    assert client.post("/admin/login/", {"email": admin.email, "password": "incorrect"}).status_code == 400
    assert client.post("/admin/login/", {"email": admin.email, "password": "StrongPass-1234!"}).status_code == 429


def test_health_endpoint_is_plain_text(client):
    response = client.get(reverse("healthz"))
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/plain")
    assert response.content == b"ok"


def test_dashboard_returns_an_html_fragment_for_htmx_filters(client):
    university = University.objects.create(name="HTMX University", status=University.Status.APPROVED)
    coordinator = User.objects.create_user(
        email="htmx-coordinator@example.test", name="HTMX Coordinator",
        role=User.Role.COORDINATOR, university=university,
    )
    client.force_login(coordinator)
    response = client.get(reverse("dashboard"), {"status": "no_topic_submitted"}, HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    assert b'<section id="dashboard-results"' in response.content
    assert b"<!doctype html>" not in response.content.lower()
    assert "HX-Request" in response["Vary"]


def test_demo_logins_are_off_by_default_and_only_work_for_demo_users(client):
    demo = University.objects.create(name="Demo University", is_demo=True, status=University.Status.APPROVED)
    user = User.objects.create_user(email="demo-coordinator@example.test", name="Demo Coordinator", role=User.Role.COORDINATOR, university=demo)
    assert client.post(reverse("demo_login", args=[User.Role.COORDINATOR])).status_code == 404

    with override_settings(DEMO_LOGIN_ENABLED=True):
        assert client.get(reverse("login")).context["demo_login_enabled"] is True
        assert client.get(reverse("demo_login", args=[User.Role.COORDINATOR])).status_code == 404
        assert client.post(reverse("demo_login", args=["platform_admin"])).status_code == 404
        response = client.post(reverse("demo_login", args=[User.Role.COORDINATOR]))
        assert response.status_code == 302
        assert int(client.session["_auth_user_id"]) == user.pk

    other = University.objects.create(name="Regular University", status=University.Status.APPROVED)
    regular = User.objects.create_user(email="regular-coordinator@example.test", name="Regular Coordinator", role=User.Role.COORDINATOR, university=other)
    with override_settings(DEMO_LOGIN_ENABLED=True):
        client.logout()
        response = client.post(reverse("demo_login", args=[User.Role.COORDINATOR]))
        assert response.status_code == 302
        assert int(client.session["_auth_user_id"]) != regular.pk
        assert User.objects.get(pk=int(client.session["_auth_user_id"])).university.is_demo


def test_seeded_demo_logins_cover_all_three_roles(client, tmp_path):
    with override_settings(PRIVATE_UPLOAD_ROOT=tmp_path, DEMO_LOGIN_ENABLED=True):
        call_command("seed_demo", verbosity=0)
        for role in (User.Role.COORDINATOR, User.Role.GUIDE, User.Role.STUDENT):
            response = client.post(reverse("demo_login", args=[role]))
            assert response.status_code == 302
            logged_in = User.objects.get(pk=int(client.session["_auth_user_id"]))
            assert logged_in.role == role
            assert logged_in.university.is_demo
            client.logout()
