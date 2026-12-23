"""The small calculation a browser does before it can sign up.

One sign-up barely notices the work; thousands of them do. The sign-up page
fetches a challenge, solves it in the background with ALTCHA and sends the answer
with the form. Nothing is stored until a sign-up uses one, and no third party is
involved. See docs/reference/accounts.md § Limits on sign-up.
"""

import secrets
from datetime import timedelta

import altcha
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import ValidationError

from .models import UsedBotCheck

# Long enough to fill in the form slowly.
LIFETIME = timedelta(hours=1)
ALGORITHM = "PBKDF2/SHA-256"
# How hard each try is, and how many tries a browser needs. The number of tries
# is picked from a range so that every browser gets a similar amount of work,
# rather than some getting lucky and some waiting.
COST = 5_000
MIN_TRIES, MAX_TRIES = 1_000, 2_000
# Ours are around 600 characters.
MAX_ANSWER_LENGTH = 4_000


def _key():
    return salted_hmac("accounts.bot_check", "challenge").hexdigest()


def new_challenge(tries=None):
    """A signed challenge, as the dict ALTCHA's solver takes."""
    if tries is None:
        tries = MIN_TRIES + secrets.randbelow(MAX_TRIES - MIN_TRIES)
    return altcha.create_challenge(
        ALGORITHM,
        COST,
        counter=tries,
        expires_at=timezone.now() + LIFETIME,
        hmac_secret=_key(),
    ).to_dict()


def _refuse():
    raise ValidationError(
        {"detail": "We couldn't check that you're not a bot. Please try again."}
    )


def check(answer):
    """Raise unless ``answer`` solves a challenge of ours. Returns the challenge's
    id, for ``use_up`` once the rest of the form is known to be good."""
    if not isinstance(answer, str) or len(answer) > MAX_ANSWER_LENGTH:
        _refuse()
    try:
        payload = altcha.Payload.from_base64(answer)
        solved = altcha.verify_solution(payload, _key()).verified
        nonce = payload.challenge.parameters.nonce
    except Exception:  # whatever shape of nonsense was sent, it isn't an answer
        _refuse()
    if not solved:
        _refuse()
    return nonce


def use_up(nonce):
    """Each answer is good for one sign-up."""
    now = timezone.now()
    UsedBotCheck.objects.filter(expires_at__lte=now).delete()
    try:
        with transaction.atomic():
            UsedBotCheck.objects.create(nonce=nonce, expires_at=now + LIFETIME)
    except IntegrityError:
        _refuse()
