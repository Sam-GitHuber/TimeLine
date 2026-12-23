"""Holding a row still while it's checked and changed."""

from rest_framework.exceptions import NotFound


def lock_row(row):
    """Lock ``row`` and read it again. Call inside ``transaction.atomic``.

    For edits to things we can hide or suspend, which lock the same row. Check
    whether the edit is allowed after this, not before.
    """
    model = type(row)
    try:
        row.refresh_from_db(from_queryset=model._default_manager.select_for_update())
    except model.DoesNotExist:
        raise NotFound() from None
