import secrets
from datetime import timedelta

from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.utils import timezone

from api.imaging import avatar_thumb_upload_to, avatar_upload_to

from .managers import UserManager


def generate_code(length=6):
    """A cryptographically-random, zero-padded numeric code (e.g. ``"048213"``).

    ``secrets`` (not ``random``) because this is a credential — it must not be
    predictable from a seeded/observed PRNG.
    """
    return f"{secrets.randbelow(10 ** length):0{length}d}"


class User(AbstractUser):
    """Custom user model, set from the start (see docs/reference/accounts.md).

    Django strongly recommends defining a custom user model at project start:
    swapping it in later — once real accounts exist — is a painful data
    migration. We do it now while the dev DB is empty.

    Differences from the default user:
    - ``email`` is the login identifier (``USERNAME_FIELD``) and is unique.
    - The ``username`` field is dropped entirely.

    Profile fields (display name, bio — already shown in the Phase 1 wireframe)
    will be added here in Phase 4; this model is their natural home.
    """

    # Drop the inherited username field; email identifies the user.
    username = None
    email = models.EmailField("email address", unique=True)

    USERNAME_FIELD = "email"
    # Fields prompted for by `createsuperuser` in addition to USERNAME_FIELD +
    # password. Email is already the identifier, so nothing extra is required.
    REQUIRED_FIELDS = []

    # Profile fields (Phase 4). A short free-text bio, and an avatar with a small
    # square thumbnail generated at upload (the size the feed/lists render). Both
    # avatar fields are set together via api.imaging.process_image — never by the
    # client directly — so a stored avatar is always validated + metadata-stripped.
    bio = models.TextField(blank=True, default="")
    avatar = models.ImageField(
        upload_to=avatar_upload_to, null=True, blank=True
    )
    avatar_thumb = models.ImageField(
        upload_to=avatar_thumb_upload_to, null=True, blank=True
    )
    # Bytes, both files together. Counts towards their photo storage.
    avatar_size = models.PositiveIntegerField(default=0, editable=False)

    # Whether *you* share read receipts in messaging (Phase 9b M4).
    #
    # **It lives here, not in ``NotificationPreference``**, and that placement is
    # deliberate rather than convenient: a preference row is keyed by a
    # notification *kind*, and there is no "someone read your message"
    # notification to hang this off — nothing is ever created, sent or buzzed.
    # Same reasoning that put ``Participant.muted_at`` on the participant rather
    # than in the preference table. (Contrast the M8 mentions-override setting,
    # which *is* a notification kind and so does belong there.)
    #
    # **Default on.** It's what people arriving from any mainstream messenger
    # expect, and a feature nobody discovers is a feature nobody has. Turning it
    # off is **symmetric and enforced server-side**: your read marker is left out
    # of everyone else's payload *and* theirs out of yours — you stop reporting
    # and stop being told, in one switch. See ``docs/reference/messaging.md``.
    send_read_receipts = models.BooleanField(default=True)

    # Whether other members can find this person by searching their full name.
    # Off means the invite link / QR code is the only way a stranger reaches
    # them. See docs/reference/connections.md § Finding people.
    findable_by_name = models.BooleanField(default=True)

    # The secret part of this person's invite link (``/i/<code>``, also what
    # their QR code holds). Null until they first open the "Find people" tab, so
    # nobody has a live link they never asked for. Holding one shows a member
    # their *name* and a Connect button, nothing more, and it can be reset.
    invite_code = models.CharField(
        max_length=43, unique=True, null=True, blank=True, editable=False
    )

    # When this person accepted the Terms of Service + privacy policy (Phase 7).
    # Stamped at sign-up (registration is gated on ticking the box) — a defensible
    # record of consent, which we need as a data controller under UK GDPR. Nullable
    # because accounts created before this existed (e.g. the maintainer's own,
    # created via createsuperuser) won't have it; a NULL means "no recorded
    # acceptance", not "accepted at the epoch".
    tos_accepted_at = models.DateTimeField(null=True, blank=True)

    # Set while someone is suspended, which is different from waiting to be
    # approved: both are ``is_active=False``, so everything that already leaves
    # out inactive people leaves them out too. Change these only through
    # ``accounts.suspension``. The reason is for us; the person never sees it here.
    suspended_at = models.DateTimeField(null=True, blank=True, editable=False)
    suspension_reason = models.TextField(blank=True, default="", editable=False)

    objects = UserManager()

    class Meta(AbstractUser.Meta):
        constraints = [
            # Whatever activates an account can't let a suspended person back in.
            models.CheckConstraint(
                condition=models.Q(suspended_at__isnull=True)
                | models.Q(is_active=False),
                name="suspended_accounts_are_inactive",
            ),
        ]

    def __str__(self):
        return self.email

    @property
    def display_name(self):
        """The human label shown for this user across the app.

        Real first + last name once set (the maintainer fills these in when
        approving a sign-up, and the Phase 4 profile UI lets users edit them).
        Until then we fall back to the email's local-part (the bit before the
        ``@``) rather than the full address, so members don't see each other's
        email addresses in the feed or the people list (privacy-first).
        """
        full_name = f"{self.first_name} {self.last_name}".strip()
        return full_name or self.email.split("@", 1)[0]


class EmailCode(models.Model):
    """Shared machinery for the short-lived, hashed 6-digit codes we email.

    Both concrete subclasses — sign-up email verification and forgotten-password
    reset — want the same primitive: a single per-user row holding only a *hash*
    of a random 6-digit code, with an expiry, a small wrong-guess budget, and a
    resend cooldown. This abstract base holds that logic once; each subclass just
    declares its own ``user`` relation (with its own ``related_name``).

    Two deliberate choices baked in here:

    - **Only a hash of the code is stored** (``django.contrib.auth.hashers``),
      never the plaintext — so a database leak can't hand out live codes. Volumes
      are tiny, so PBKDF2's cost is irrelevant.
    - The code is a *transient challenge*: one row per user, replaced on reissue
      and deleted once redeemed. The durable outcome (a verified address, a new
      password) lives elsewhere.
    """

    CODE_LENGTH = 6
    # A code is valid for this long after it's issued.
    EXPIRY = timedelta(minutes=15)
    # After this many wrong guesses the code is dead (online-guessing guard: with
    # 6 digits and 5 tries the odds of a hit are 5-in-a-million).
    MAX_ATTEMPTS = 5
    # Don't send a fresh code more often than this, even across rotating IPs —
    # blunts using "resend" to flood someone's inbox.
    RESEND_COOLDOWN = timedelta(seconds=60)

    code_hash = models.CharField(max_length=128)
    # Set explicitly on (re)issue rather than auto_now_add, so reissuing resets
    # the clock (auto_now_add only fires on first insert).
    created_at = models.DateTimeField(default=timezone.now)
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        abstract = True

    @property
    def is_expired(self):
        return timezone.now() - self.created_at >= self.EXPIRY

    @classmethod
    def issue(cls, user):
        """Replace any existing code for ``user`` with a fresh one.

        Returns the **plaintext** code (the only place it exists in the clear) for
        the caller to email; the DB keeps only its hash.
        """
        code = generate_code(cls.CODE_LENGTH)
        cls.objects.update_or_create(
            user=user,
            defaults={
                "code_hash": make_password(code),
                "created_at": timezone.now(),
                "attempts": 0,
            },
        )
        return code

    @classmethod
    def issue_if_due(cls, user):
        """Like :meth:`issue`, but returns ``None`` (issuing nothing) if a code
        was sent within ``RESEND_COOLDOWN`` — the anti-flood guard for resend."""
        existing = cls.objects.filter(user=user).first()
        if existing and timezone.now() - existing.created_at < cls.RESEND_COOLDOWN:
            return None
        return cls.issue(user)

    def verify(self, code):
        """Return whether ``code`` matches; a wrong guess burns one attempt.

        A dead code (too many attempts, or expired) always fails without leaking
        which. The attempt counter is bumped atomically (``F``) so racing
        submissions can't get extra tries.
        """
        if self.attempts >= self.MAX_ATTEMPTS or self.is_expired:
            return False
        if check_password(code, self.code_hash):
            return True
        self.attempts = models.F("attempts") + 1
        self.save(update_fields=["attempts"])
        self.refresh_from_db(fields=["attempts"])
        return False


class EmailVerificationCode(EmailCode):
    """A short-lived 6-digit code proving control of a sign-up email address.

    Email is our sole login identifier (there is no username), so we need to know
    a member actually controls the address they signed up with — otherwise a typo
    means an unrecoverable account, and a deliberately wrong address points the
    login identifier at someone else's inbox. See docs/reference/accounts.md.

    **Verification proves address *control* only.** Admin approval
    (``User.is_active``) remains the membership gate; *both* are required to log
    in (enforced in ``CustomLoginSerializer``). The durable "is this address
    verified" flag lives on allauth's ``EmailAddress.verified`` — this row is just
    the transient challenge (see :class:`EmailCode`) and is deleted once redeemed.

    One row per user (``OneToOneField``); issuing a new code replaces the old one.
    """

    user = models.OneToOneField(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="email_verification_code",
    )

    def __str__(self):
        return f"email verification code for user {self.user_id}"


class PasswordResetCode(EmailCode):
    """A short-lived 6-digit code authorising a forgotten-password reset (#38).

    Same machinery as :class:`EmailVerificationCode` — a hash of the code only, a
    15-minute expiry, a 5-attempt budget, a 60-second resend cooldown (all from
    :class:`EmailCode`). Kept as its own model/row so a pending reset and a
    pending verification for the same user never collide.

    The important difference is *consequence*: redeeming this code sets a **new
    password** and thus grants account access, so the confirm endpoint is the
    account-takeover surface. That's why the same online-guessing guards apply,
    with a per-IP throttle on top (see ``accounts/views.py``).

    One row per user (``OneToOneField``); requesting a new reset replaces the old.
    """

    user = models.OneToOneField(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="password_reset_code",
    )

    def __str__(self):
        return f"password reset code for user {self.user_id}"


class UsedBotCheck(models.Model):
    """A solved sign-up challenge that has been used, so it can't be again. Kept
    until the challenge would have expired. See ``accounts.bot_check``."""

    nonce = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField(db_index=True)

    def __str__(self):
        return self.nonce


class DailyTotal(models.Model):
    """How many of something the whole site has done today. See
    ``accounts.daily_limits``."""

    kind = models.CharField(max_length=32, unique=True)
    day = models.DateField()
    total = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"{self.kind} on {self.day}: {self.total}"


class ModerationAction(models.Model):
    """A record of something we did to a member: who did it, when and why.

    Kept if the account is later deleted, with ``user_number`` to say which
    account it was about. The person has a right to ask what we hold on them, so
    write reasons as if they will read them.
    """

    class Kind(models.TextChoices):
        SUSPENDED = "suspended", "Suspended"
        REINSTATED = "reinstated", "Reinstated"
        HIDDEN = "hidden", "Hid something"
        RESTORED = "restored", "Put something back"
        KEPT = "kept", "Kept a copy"
        NOT_KEPT = "not_kept", "Stopped keeping a copy"

    kind = models.CharField(max_length=20, choices=Kind.choices)
    user = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="moderation_actions"
    )
    user_number = models.PositiveBigIntegerField()
    # Which thing of theirs, such as "post 12". Empty if it was the account.
    about = models.CharField(max_length=60, blank=True, default="")
    # A name rather than an account: these are done with commands on the server.
    done_by = models.CharField(max_length=100)
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.kind} #{self.user_number} by {self.done_by}"
