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
    path("coordinator/batches/", views.batch_list, name="batch_list"),
    path("coordinator/invites/", views.create_invite, name="create_invite"),
    path("coordinator/batches/<int:batch_id>/import/", views.roster_import, name="roster_import"),
    path("coordinator/batches/<int:batch_id>/import/confirm/", views.confirm_roster_import, name="confirm_roster_import"),
    path("coordinator/batches/<int:batch_id>/teams/", views.coordinator_batch_teams, name="coordinator_batch_teams"),
    path("coordinator/batches/<int:batch_id>/teams/<int:team_id>/place/<int:student_id>/", views.place_student, name="place_student"),
    path("batches/<int:batch_id>/teams/", views.batch_teams, name="batch_teams"),
    path("batches/<int:batch_id>/teams/create/", views.create_team, name="create_team"),
    path("teams/<int:team_id>/invite/", views.invite_to_team, name="invite_to_team"),
    path("team-invites/<str:token>/accept/", views.accept_team_invite, name="accept_team_invite"),
    path("student/batches/", views.student_batches, name="student_batches"),
    path("teams/<int:team_id>/topic/", views.topic_proposal, name="topic_proposal"),
    path("teams/<int:team_id>/preferences/", views.guide_preferences, name="guide_preferences"),
    path("coordinator/teams/<int:team_id>/guide-assignment/", views.guide_assignment, name="guide_assignment"),
    path("guide/teams/", views.guide_teams, name="guide_teams"),
    path("guide/teams/<int:team_id>/topic-decision/", views.topic_decision, name="topic_decision"),
    path("invites/<str:token>/", views.accept_invite, name="accept_invite"),
]
