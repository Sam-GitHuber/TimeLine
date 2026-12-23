from django.contrib import admin
from django.db.models import Case, Value, When
from django.urls import reverse
from django.utils.html import format_html

from accounts.admin_actions import (
    Button,
    ButtonsMixin,
    QuietDeleteMixin,
    ReadOnlyMixin,
    account_buttons,
    account_link,
    history,
    lines,
    profile_photo,
    show_photos,
)
from accounts.models import User
from accounts.suspension import CannotSuspend

from . import hiding, reports
from .models import (
    Block,
    Comment,
    Connection,
    ContentKind,
    Conversation,
    ConversationRead,
    EventPhoto,
    EventReminder,
    Group,
    GroupMembership,
    KeptContent,
    Notification,
    Participant,
    Post,
    PostNotificationSubscription,
    Report,
)

# Posts, comments and event photos can't be edited or deleted here. The buttons hide
# them instead, which can be undone, tells the author and keeps a record.

# NOTE: ``Message`` is deliberately **not** imported or registered here, and
# neither is ``MessageAttachment`` — a browsable list of chat photos is the same
# window M0 closed, with pictures in it. There is no admin route to message
# content except a ``Report``'s snapshot (text) and the thumbnails of the exact
# message that was reported (``ReportAdmin.photos``) — see
# ``ConversationAdmin``. Don't add one.


def content_buttons(kind, number):
    """What can be done to one thing: hide it, put it back, or keep a copy."""
    kind = ContentKind(kind)
    what = f"the {kind.label.lower()}"
    copies = KeptContent.objects.filter(kind=kind, number=number)
    can_hide = hiding.can_hide(kind, number)
    found = []
    if can_hide:
        found.append(
            Button(
                f"hide-{kind}", f"Hide {what}",
                lambda **why: hiding.hide(kind, number, **why),
            )
        )
    if copies.filter(hidden_at__isnull=False).exists():
        found.append(
            Button(
                f"restore-{kind}", f"Put {what} back",
                lambda **why: hiding.restore(kind, number, **why),
            )
        )
    kept = copies.filter(keep=True).exists()
    if kept or can_hide or copies.exists():
        found.append(
            Button(
                f"unkeep-{kind}" if kept else f"keep-{kind}",
                f"Stop keeping a copy of {what}" if kept else f"Keep a copy of {what}",
                lambda **why: hiding.set_keep(kind, number, not kept, **why),
            )
        )
    return found


class ContentAdmin(ButtonsMixin, ReadOnlyMixin, admin.ModelAdmin):
    """One kind of thing a member shares, to look at and to hide."""

    kind = None
    problems = (hiding.CannotHide,)

    def buttons(self, obj):
        return content_buttons(self.kind, obj.pk)

    @admin.display(description="Text")
    def short_text(self, obj):
        return obj.text[:60] + ("…" if len(obj.text) > 60 else "")

    @admin.display(description="Photos")
    def photos(self, obj):
        found = hiding.photos_of(self.kind, obj)
        return show_photos(thumbnail for _, _, thumbnail in found) or "None"


@admin.register(Post)
class PostAdmin(ContentAdmin):
    kind = ContentKind.POST
    list_display = ("id", "author", "short_text", "image_count", "created_at")
    list_select_related = ("author",)
    fields = ("author", "group", "text", "photos", "hidden_at", "created_at")
    readonly_fields = fields
    search_fields = (
        "text",
        "author__email",
        "author__first_name",
        "author__last_name",
    )
    list_filter = ("created_at",)
    ordering = ("-created_at",)

    @admin.display(description="photos")
    def image_count(self, obj):
        return obj.images.count()


@admin.register(Connection)
class ConnectionAdmin(admin.ModelAdmin):
    list_display = ("id", "requester", "requestee", "status", "created_at")
    list_select_related = ("requester", "requestee")
    list_filter = ("status",)
    search_fields = ("requester__email", "requestee__email")
    ordering = ("-created_at",)


@admin.register(PostNotificationSubscription)
class PostNotificationSubscriptionAdmin(admin.ModelAdmin):
    """Who has asked to be told when whom posts (issue #382).

    Registered beside ``Connection`` because it is read in the same breath as
    one — "why is this person getting pushes about that person" is answerable
    only if both tables are visible. It grants no access, so unlike
    ``Connection`` there is nothing here whose absence would hide content:
    deleting a row from this page silences a notification, nothing more.
    """

    list_display = ("id", "follower", "followee", "created_at")
    list_select_related = ("follower", "followee")
    search_fields = ("follower__email", "followee__email")
    ordering = ("-created_at",)


@admin.register(Comment)
class CommentAdmin(ContentAdmin):
    kind = ContentKind.COMMENT
    list_display = ("id", "author", "post", "parent", "short_text", "created_at")
    list_select_related = ("author", "post", "parent")
    search_fields = ("text", "author__email")
    list_filter = ("created_at",)
    ordering = ("-created_at",)


class ParticipantInline(admin.TabularInline):
    """A thread's membership — the *metadata* half of what the removed
    ``MessageInline`` used to show, and the half that's actually useful for
    support: status (``active``/``pending``), who invited whom, whether they
    left, whether they've muted it. Read-only; membership is driven by the
    clique state machine in ``views.py``, never edited by hand."""

    model = Participant
    extra = 0
    fields = ("user", "status", "invited_by", "left_at", "muted_at", "created_at")
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request, obj):
        return False


@admin.register(Conversation)
class ConversationAdmin(ReadOnlyMixin, admin.ModelAdmin):
    """Conversation **metadata only** — who's in a thread and when it was
    active. Deliberately no message text (Phase 9b M0).

    There used to be a ``MessageInline`` here that rendered every message in a
    thread, and the docstring called that a disclosed design property. It's gone,
    and it must not come back. Being *able* to browse a private conversation is
    not a feature: the realistic failure mode isn't an attacker, it's a bored
    maintainer reading a thread they have no business reading. Nothing in
    operating the site needs it.

    What's kept, because it answers real support questions ("why can't Dad see
    this chat?") while revealing no content: the participants, statuses,
    timestamps and kind. ``Participant`` rows are the useful part — they carry
    the clique state machine's status/``left_at``, which is what support
    questions are actually about.

    **The one legitimate reason to read a message is an abuse report**, so that's
    the only route: a reporter attaches the specific message, ``Report`` stores
    its own text snapshot (see ``Report`` in ``models.py``), and the maintainer
    reads *that* in ``ReportAdmin``. Content access is scoped to what someone
    deliberately showed you.

    This narrows **who looks**, not what's stored — messages are still plaintext
    rows in Postgres, so anyone with a shell on the box can still read them. Only
    E2E encryption fixes that; see ``docs/reference/messaging.md``.
    """

    list_display = (
        "id",
        "kind",
        "title",
        "participant_names",
        "group",
        "updated_at",
        "created_at",
    )
    list_select_related = ("group", "user_a", "user_b")
    list_filter = ("kind",)
    search_fields = (
        "user_a__email",
        "user_b__email",
        "participants__user__email",
        "title",
    )
    ordering = ("-updated_at",)
    inlines = (ParticipantInline,)

    def get_queryset(self, request):
        # Prefetch so the participants column is one extra query for the page,
        # not one per row.
        return (
            super()
            .get_queryset(request)
            .prefetch_related("participants__user")
        )

    @admin.display(description="participants")
    def participant_names(self, obj):
        """Who's in the thread — the metadata that makes a support question
        answerable. Falls back to the legacy 1:1 columns for a pre-Phase-6a
        thread that never got ``Participant`` rows."""
        names = [str(p.user) for p in obj.participants.all() if p.left_at is None]
        if not names and obj.user_a_id:
            names = [str(u) for u in (obj.user_a, obj.user_b) if u]
        return ", ".join(names) or "—"


@admin.register(Block)
class BlockAdmin(admin.ModelAdmin):
    list_display = ("id", "blocker", "blocked", "created_at")
    list_select_related = ("blocker", "blocked")
    search_fields = ("blocker__email", "blocked__email")
    ordering = ("-created_at",)


admin.site.register(ConversationRead)


class GroupMembershipInline(admin.TabularInline):
    """Show a group's members inline so the maintainer can see/moderate
    membership (roles, invited vs active) from the group admin page."""

    model = GroupMembership
    extra = 0
    fields = ("user", "role", "status", "invited_by", "created_at")
    readonly_fields = ("created_at",)
    autocomplete_fields = ("user", "invited_by")


@admin.register(Group)
class GroupAdmin(QuietDeleteMixin, admin.ModelAdmin):
    """Lets the maintainer read/moderate/delete groups from the admin."""

    list_display = ("id", "name", "creator", "member_count", "created_at")
    list_select_related = ("creator",)
    search_fields = ("name", "creator__email")
    ordering = ("name",)
    inlines = (GroupMembershipInline,)
    # Read-only for the reasons in ``UserAdmin``.
    exclude = ("avatar", "avatar_thumb")
    readonly_fields = (profile_photo,)

    @admin.display(description="members")
    def member_count(self, obj):
        return obj.active_member_count()


@admin.register(GroupMembership)
class GroupMembershipAdmin(admin.ModelAdmin):
    list_display = ("id", "group", "user", "role", "status", "created_at")
    list_select_related = ("group", "user")
    list_filter = ("role", "status")
    search_fields = ("group__name", "user__email")
    ordering = ("-created_at",)


@admin.register(EventPhoto)
class EventPhotoAdmin(ContentAdmin):
    """Every photo in every event album.

    An album shows each person only photos from people they're connected to, group
    admins included, so nobody in the app may be able to remove one. That's
    deliberate (``docs/reference/events.md``) and works only because this page
    reaches them all. Don't answer it by loosening the album.
    """

    kind = ContentKind.EVENT_PHOTO
    list_display = ("id", "event", "uploader", "width", "height", "created_at")
    list_select_related = ("event", "uploader")
    list_filter = ("created_at",)
    search_fields = (
        "event__title",
        "uploader__email",
        "uploader__first_name",
        "uploader__last_name",
    )
    ordering = ("-created_at",)
    fields = ("event", "uploader", "photos", "created_at")
    readonly_fields = fields


@admin.register(EventReminder)
class EventReminderAdmin(admin.ModelAdmin):
    """Every "remind people who haven't answered" send (issue #417) — so the
    maintainer can see who reminded about what, when, and how many people it
    was addressed to, if someone says an organiser is nagging. Read-only: a
    row is the rate limit's record, so editing ``sent_at`` would hand out or
    take away an allowance by hand."""

    list_display = ("id", "event", "poll", "sent_by", "recipient_count", "sent_at")
    list_select_related = ("event", "poll", "sent_by")
    list_filter = ("sent_at",)
    search_fields = ("event__title", "sent_by__email")
    ordering = ("-sent_at",)
    fields = ("event", "poll", "sent_by", "recipient_count", "sent_at")
    readonly_fields = fields

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Report)
class ReportAdmin(ButtonsMixin, ReadOnlyMixin, admin.ModelAdmin):
    """Reports, open and urgent ones first, with what can be done about each.

    **For a reported message this is the only place its text appears**, and it's the
    copy made when it was reported. There's no way from here to the rest of the
    conversation, on purpose.

    Nothing is editable, and that matters for more than tidiness. An editable link to
    a message would draw a menu of every message in the database, with a preview of
    each. Anything added here must be read-only and shown by number.
    """

    problems = (hiding.CannotHide, CannotSuspend, reports.CannotClose)
    # The list has no text from the report: it might be private.
    list_display = ("id", "urgent", "status", "target", "category_name", "created_at")
    list_filter = ("status", "category", "kind", "created_at")
    # Nor can what was reported be searched, for the same reason.
    search_fields = ("reason", "reporter__email")
    fields = (
        "status",
        "urgent",
        "category_name",
        "created_at",
        "made_by",
        "they_wrote",
        "target",
        "reported_text",
        "photos",
        "whose",
        "other_reports",
        "before",
        "closed_at",
        "closed_by",
        "closing_note",
    )
    readonly_fields = fields

    def get_ordering(self, request):
        def first(**match):
            return Case(When(**match, then=Value(0)), default=Value(1)).asc()

        return [
            first(status=Report.Status.OPEN),
            first(category__in=Report.URGENT),
            "created_at",
        ]

    def buttons(self, obj):
        found = []
        if obj.kind == Report.Kind.PERSON:
            found += content_buttons(ContentKind.PROFILE_PHOTO, obj.number)
            found += content_buttons(ContentKind.BIO, obj.number)
        elif obj.kind in ContentKind.values:
            found += content_buttons(obj.kind, obj.number)
        if obj.reported_user_number:
            found += account_buttons(
                User.objects.filter(pk=obj.reported_user_number).first()
            )
        if obj.is_open:
            for name, label, acted in (
                ("close-acted", "Close: we took action", True),
                ("close-no-action", "Close: no action needed", False),
            ):
                found.append(Button(name, label, self._closer(obj.pk, acted)))
        return found

    def _closer(self, number, acted):
        return lambda *, reason, done_by: reports.close(
            [number], acted=acted, note=reason, done_by=done_by
        )

    @admin.display(description="Urgent", boolean=True)
    def urgent(self, obj):
        return obj.is_urgent

    @admin.display(description="Why")
    def category_name(self, obj):
        return obj.category_label()

    @admin.display(description="What they wrote")
    def they_wrote(self, obj):
        return obj.reason or "Nothing"

    @admin.display(description="About")
    def target(self, obj):
        return obj.target_label()

    @admin.display(description="Made by")
    def made_by(self, obj):
        return account_link(obj.reporter_id) if obj.reporter_id else "A deleted account"

    @admin.display(description="Whose it is")
    def whose(self, obj):
        numbers = [obj.reported_user_number] if obj.reported_user_number else []
        return lines(account_link(n) for n in numbers or obj.group_admins)

    @admin.display(description="Other reports about them")
    def other_reports(self, obj):
        if not obj.reported_user_number:
            return "None"
        return lines(
            format_html(
                '<a href="{}">Report {}</a> ({})',
                reverse("admin:api_report_change", args=[r.pk]),
                r.pk,
                r.get_status_display().lower(),
            )
            for r in Report.objects.filter(
                reported_user_number=obj.reported_user_number
            ).exclude(pk=obj.pk)
        )

    @admin.display(description="What we've done before")
    def before(self, obj):
        return history(obj.reported_user_number) if obj.reported_user_number else "None"

    @admin.display(description="Photos")
    def photos(self, obj):
        """Live and kept. Small ones, unless it's a profile or group photo, whose
        small version is too small to judge."""
        whole = obj.kind in (Report.Kind.PERSON, Report.Kind.GROUP)
        return (
            show_photos(
                image if whole else thumbnail
                for image, thumbnail in reports.photos(obj)
            )
            or "None"
        )


@admin.register(KeptContent)
class KeptContentAdmin(ButtonsMixin, ReadOnlyMixin, admin.ModelAdmin):
    """What we've hidden or kept a copy of."""

    problems = (hiding.CannotHide,)
    list_display = ("id", "kind", "number", "whose", "hidden_at", "keep", "created_at")
    list_filter = ("kind", "keep")
    fields = (
        "kind", "number", "whose", "what", "photos", "reason", "hidden_at", "keep",
        "created_at",
    )
    readonly_fields = fields

    def buttons(self, obj):
        # A group's photo is only kept while there's a report about it.
        if obj.kind == ContentKind.GROUP_PHOTO:
            return []
        return content_buttons(obj.kind, obj.number)

    @admin.display(description="Whose it is")
    def whose(self, obj):
        return account_link(obj.user_number) if obj.user_number else "Nobody"

    @admin.display(description="Text")
    def what(self, obj):
        # A private message is only ever shown in a report of it.
        if obj.kind == ContentKind.MESSAGE:
            return "A private message. If it was reported, the report has it."
        return obj.text or "None"

    @admin.display(description="Photos")
    def photos(self, obj):
        if obj.kind == ContentKind.MESSAGE:
            return "Not shown"
        return show_photos(f.image if obj.kind in (
            ContentKind.PROFILE_PHOTO, ContentKind.GROUP_PHOTO
        ) else f.thumbnail for f in obj.files.all()) or "None"


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    """Read-only-ish view of the activity centre (Phase 8) for debugging — the
    maintainer never hand-writes notifications; they're generated by the app."""

    list_display = ("id", "recipient", "actor", "kind", "state", "created_at")
    list_select_related = ("recipient", "actor")
    list_filter = ("kind", "created_at")
    search_fields = ("recipient__email", "actor__email")
    ordering = ("-created_at",)

    @admin.display(description="state")
    def state(self, obj):
        if obj.addressed_at:
            return "addressed"
        return "seen" if obj.seen_at else "unread"
