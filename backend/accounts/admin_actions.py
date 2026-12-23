"""Shared by the admin pages: buttons that do what the moderation commands do."""

import base64
from typing import NamedTuple

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseNotAllowed
from django.shortcuts import redirect
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join

from .models import ModerationAction, User
from .suspension import CannotSuspend, reinstate, suspend

BIGGEST_PHOTO = 2 * 1024 * 1024


class Button(NamedTuple):
    name: str
    label: str
    run: callable  # Called with ``reason`` and ``done_by``.


class ButtonsMixin:
    """Adds buttons under a page, each needing a reason. Superusers only.

    ``buttons`` says which make sense now. It's asked again when one is pressed, so
    a page left open can't do something that no longer applies.
    """

    change_form_template = "accounts/change_with_buttons.html"
    problems = (CannotSuspend,)

    def buttons(self, obj):
        return []

    def _url_name(self, what):
        return f"{self.opts.app_label}_{self.opts.model_name}_{what}"

    def get_urls(self):
        view = self.admin_site.admin_view(self.press)
        return [
            path("<int:number>/press/", view, name=self._url_name("press")),
            *super().get_urls(),
        ]

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        extra = dict(extra_context or {})
        if obj is not None and request.user.is_superuser:
            extra["buttons"] = self.buttons(obj)
            extra["press_url"] = reverse(
                f"admin:{self._url_name('press')}", args=[obj.pk]
            )
        return super().change_view(request, object_id, form_url, extra)

    def press(self, request, number):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        if not request.user.is_superuser:
            raise PermissionDenied
        obj = self.get_object(request, str(number))
        changelist = f"admin:{self._url_name('changelist')}"
        if obj is None:
            messages.error(request, "That's gone.")
            return redirect(changelist)
        reason = request.POST.get("reason", "").strip()
        button = next(
            (b for b in self.buttons(obj) if b.name == request.POST.get("button")), None
        )
        if button is None:
            messages.error(request, "That no longer applies. Nothing was changed.")
        elif not reason:
            messages.error(request, "Give a reason. Nothing was changed.")
        else:
            try:
                button.run(reason=reason, done_by=request.user.display_name[:100])
            except self.problems as problem:
                messages.error(request, str(problem))
            else:
                messages.success(request, f"Done: {button.label.lower()}.")
        if self.get_object(request, str(number)) is None:
            return redirect(changelist)  # Hiding an event photo deletes its row.
        return redirect(f"admin:{self._url_name('change')}", number)


class ReadOnlyMixin:
    """Nothing to add, edit or delete by hand."""

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class QuietDeleteMixin:
    """For pages whose delete takes other things with it.

    Django's confirmation page lists every one with a preview, private messages
    included, so this names only what was chosen. The page still has the totals.
    It also refuses if any of them has a read-only page, which isn't what
    ``ReadOnlyMixin`` means.
    """

    def get_deleted_objects(self, objs, request):
        _, counts, refused, protected = super().get_deleted_objects(objs, request)
        if request.user.is_superuser:
            refused = set()
        return [str(obj) for obj in objs], counts, refused, protected


def account_buttons(user):
    if user is None or user.is_staff or user.is_superuser:
        return []
    if user.suspended_at:
        return [
            Button("reinstate", "Let them back in", lambda **why: reinstate(user, **why))
        ]
    return [Button("suspend", "Suspend them", lambda **why: suspend(user, **why))]


def account_link(number):
    """A link to an account's page, or its number if it's been deleted."""
    user = User.objects.filter(pk=number).first()
    if user is None:
        return f"account {number} (deleted)"
    return format_html(
        '<a href="{}">{} (account {}{})</a>',
        reverse("admin:accounts_user_change", args=[user.pk]),
        user.display_name,
        user.pk,
        ", suspended" if user.suspended_at else "",
    )


def lines(rows):
    return format_html_join("", "<div>{}</div>", ((row,) for row in rows)) or "None"


def history(number):
    """What we've done about an account before."""
    return lines(
        f"{a.created_at:%d %b %Y}: {a.get_kind_display()} {a.about} "
        f"({a.done_by}). {a.reason}"
        for a in ModerationAction.objects.filter(user_number=number)
    )


def show_photos(files):
    """Draw photos inside the page itself.

    Not as links to ``/media/``: that asks for a member's sign-in, which the admin
    doesn't have, and never serves kept photos. Nor could a chat photo run anything
    this way, whatever its bytes turn out to be. We never check those.
    """
    drawn = []
    for file in files:
        try:
            with file.open("rb") as handle:
                data = handle.read(BIGGEST_PHOTO + 1)
        except (OSError, ValueError):
            continue  # The row outlived its file.
        if len(data) <= BIGGEST_PHOTO:
            drawn.append((base64.b64encode(data).decode("ascii"),))
    return format_html_join(
        " ",
        '<img alt="" src="data:image/jpeg;base64,{}" '
        'style="max-width:100%;max-height:360px;border-radius:6px">',
        drawn,
    )


@admin.display(description="Photo")
def profile_photo(obj):
    return show_photos([obj.avatar]) if obj.avatar else "None"
