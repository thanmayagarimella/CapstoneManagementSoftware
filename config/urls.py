from django.contrib import admin
from django.urls import path

from core import views

urlpatterns = [
    path("admin/universities/", views.university_list, name="university_list"),
    path("admin/universities/<int:university_id>/approve/", views.approve_university, name="approve_university"),
    path("admin/", admin.site.urls),
    path("", views.home, name="home"),
    path("accounts/login/", views.login_view, name="login"),
    path("accounts/logout/", views.logout_view, name="logout"),
    path("register/university/", views.register_university, name="register_university"),
    path("coordinator/departments/", views.department_list, name="department_list"),
    path("coordinator/invites/", views.create_invite, name="create_invite"),
    path("invites/<str:token>/", views.accept_invite, name="accept_invite"),
]
