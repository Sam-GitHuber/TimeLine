from allauth.account.models import EmailAddress
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils.translation import gettext_lazy as _
from rest_framework.authtoken.models import TokenProxy
from rest_framework_simplejwt.token_blacklist.models import (
    BlacklistedToken,
    OutstandingToken,
)

from .admin_actions import (
    ButtonsMixin,
    QuietDeleteMixin,
    ReadOnlyMixin,
    account_buttons,
    history,
    profile_photo,
)
from .models import ModerationAction, User

# These show sign-in tokens, which nobody needs to read.
for _model in (OutstandingToken, BlacklistedToken, TokenProxy):
    admin.site.unregister(_model)


@admin.register(User)
class UserAdmin(ButtonsMixin, QuietDeleteMixin, DjangoUserAdmin):
    """Admin for the custom (email-login, no username) user.

    Based on Django's built-in UserAdmin but with every ``username`` reference
    swapped for ``email``. This is also the maintainer's approval console:
    new sign-ups arrive with ``is_active=False`` and cannot log in until they're
    approved with the list's "Approve" action.
    """

    # ``is_active`` is in the list so pending accounts are easy to spot and approve
    # in bulk. `email_verified`
    # shows whether the member has proved control of their address (issue #73) —
    # informational alongside the approval toggle, not itself the gate.
    list_display = (
        "email",
        "first_name",
        "last_name",
        "email_verified",
        "is_active",
        "is_staff",
    )
    list_filter = ("is_active", "suspended_at", "is_staff", "is_superuser", "groups")
    search_fields = ("email", "first_name", "last_name")
    ordering = ("email",)
    actions = ("approve_users",)

    # Not editable by hand:
    # - The photo. Django's file box can blank it without deleting the file, and an
    #   upload here would skip ``imaging.process_avatar``, which strips its location.
    # - The bio and whether they're active. The buttons do those, and keep a record.
    readonly_fields = (
        profile_photo, "bio", "is_active", "suspended_at", "suspension_reason",
        "history",
    )

    @admin.display(description="What we've done before")
    def history(self, obj):
        return history(obj.pk)

    @property
    def problems(self):
        from api.hiding import CannotHide  # ``api`` imports this app.

        return (*super().problems, CannotHide)

    def buttons(self, obj):
        from api.admin import content_buttons

        return [
            *account_buttons(obj),
            *content_buttons("profile-photo", obj.pk),
            *content_buttons("bio", obj.pk),
        ]

    def get_queryset(self, request):
        # Annotate verification status in one query (an Exists subquery) so the
        # changelist's email_verified column doesn't fire a query per row (N+1).
        qs = super().get_queryset(request)
        return qs.annotate(
            _email_verified=Exists(
                EmailAddress.objects.filter(user=OuterRef("pk"), verified=True)
            )
        )

    @admin.display(boolean=True, description="Email verified")
    def email_verified(self, obj):
        return obj._email_verified

    fieldsets = (
        (None, {"fields": ("email", "password")}),
        (_("Personal info"), {"fields": ("first_name", "last_name", "bio", profile_photo)}),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "suspended_at",
                    "suspension_reason",
                    "history",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                ),
            },
        ),
        (_("Important dates"), {"fields": ("last_login", "date_joined")}),
    )
    # Fields shown on the "add user" admin page.
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("email", "password1", "password2"),
            },
        ),
    )

    @admin.action(description="Approve selected sign-ups (mark active)")
    def approve_users(self, request, queryset):
        updated = queryset.filter(suspended_at__isnull=True).update(is_active=True)
        self.message_user(request, f"Approved {updated} account(s).")

    # Deleting a member here is the maintainer's moderation lever, and it has to
    # mean the same thing as the member using "delete my account" in the app.
    # A bare ``user.delete()`` is only the cascade: it skips the last-admin
    # handover (leaving a group with no admin, ungovernable) and the emptied-group
    # cleanup (leaving a memberless group behind as dead space). Media files are
    # swept either way now — that's the ``post_delete`` receiver, not this — but
    # the group bookkeeping still has to be asked for. See ``delete_account``.
    def delete_model(self, request, obj):
        # Imported here rather than at module scope: ``api`` imports ``accounts``
        # (every FK points that way), so a top-level import back would close the
        # loop for a function only ever needed at delete time.
        from api.views import delete_account

        delete_account(obj)

    def delete_queryset(self, request, queryset):
        from api.views import delete_account

        # One at a time, because the group handover is per-member: deleting two
        # of a group's three members has to reconsider who inherits admin after
        # the first one goes, not decide it once against the original roster.
        #
        # Wrapped in one transaction so the action stays all-or-nothing, which
        # is what the plain ``queryset.delete()`` it replaces was. Without it a
        # failure partway leaves the earlier accounts permanently gone — files
        # swept and all — while the rest survive and the admin log claims every
        # one of them was deleted.
        with transaction.atomic():
            for user in queryset:
                delete_account(user)


@admin.register(ModerationAction)
class ModerationActionAdmin(ReadOnlyMixin, admin.ModelAdmin):
    """The record of moderation, to read and not to edit."""

    list_display = ("created_at", "kind", "user", "user_number", "done_by", "reason")
    list_filter = ("kind",)
