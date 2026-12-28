from django.contrib import admin
from django.contrib.auth.admin import UserAdmin

from .models import Department, Invite, University, User


@admin.register(User)
class CapstoneUserAdmin(UserAdmin):
    fieldsets = UserAdmin.fieldsets + (("Capstone", {"fields": ("name", "role", "university", "department", "managed_departments", "roll_number")}),)
    add_fieldsets = UserAdmin.add_fieldsets + (("Capstone", {"fields": ("email", "name", "role", "university")}),)
    list_display = ("email", "name", "role", "university", "is_active")
    ordering = ("email",)


admin.site.register(University)
admin.site.register(Department)
admin.site.register(Invite)
