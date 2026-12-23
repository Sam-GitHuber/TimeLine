"""Image validation + processing for post photos and avatars (Phase 4).

Everything that touches an uploaded image funnels through here so the safety
rules live in one place:

- **Validate by decoding, never by trusting the extension or Content-Type.**
  A file is only accepted if Pillow can actually open it *and* its detected
  format is one of a small raster allow-list. SVG is deliberately excluded — it
  can carry script and become stored XSS when served.
- **Strip all metadata (EXIF, incl. GPS).** Phone photos routinely embed the
  location they were taken — a real privacy leak for family photos. We first
  apply the EXIF orientation (so the photo isn't stored sideways), then rebuild
  the image from raw pixels, which carries no metadata into the saved file.
- **Bound size + dimensions.** Reject oversized uploads and downscale the stored
  original, so one post can't balloon storage/bandwidth.

Processing is synchronous (fine at family scale). If image volume ever grows,
move it to a background worker (Celery/RQ) — see docs/SHARED.md's "add later".
"""

from io import BytesIO
from pathlib import Path
from uuid import uuid4

from django.core.files.base import ContentFile
from PIL import Image, ImageOps, UnidentifiedImageError
from pillow_heif import register_heif_opener
from rest_framework import serializers

from .media_cleanup import delete_files_on_commit

# Teach Pillow to decode HEIC/HEIF — the default photo format on iPhones, and so
# the format most of this app's actual users' photos arrive in (issue #41).
#
# Done at import of *this* module rather than in an AppConfig.ready(): every code
# path that decodes an upload goes through here, so registering here means the
# opener cannot be missing at the moment it's needed, whatever the app-loading
# order. It's idempotent and cheap.
#
# Nothing else changes downstream — _strip_and_encode re-encodes every accepted
# image to JPEG/PNG from raw pixels, so a HEIC is stored as an ordinary JPEG with
# its EXIF (including GPS) gone, exactly like any other upload.
register_heif_opener()

# Hard cap on a single uploaded file. This is a DoS/memory guard only — it stops
# a client streaming an unbounded file into Pillow — NOT a storage limit. Every
# accepted photo is downscaled (POST_IMAGE_MAX_EDGE) and re-encoded at JPEG q85
# below, so the *stored* file is typically well under 1 MB regardless of how big
# the upload was. Set it to a realistic phone-photo ceiling: modern iPhone/Android
# cameras routinely produce single 12–25 MB photos, so a lower cap would wrongly
# reject ordinary camera-roll uploads (the whole "up to 10 photos" flow) even
# though compression would have handled the size moments later. See issue #40.
MAX_UPLOAD_BYTES = 30 * 1024 * 1024  # 30 MB

# Raster formats we accept. SVG is intentionally absent (script vector → XSS);
# so is anything Pillow can't identify. MPO is included because phones/cameras
# routinely save "JPEGs" as Multi-Picture Objects (a primary image plus an
# embedded second frame) — Pillow reports their format as "MPO", not "JPEG". It's
# JPEG-based and safe: _strip_and_encode flattens it to a plain JPEG (primary
# frame only). Without it, a normal phone photo gets wrongly rejected.
# HEIF covers .heic/.heif from iPhones (Pillow reports both as "HEIF" once
# pillow-heif is registered above).
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP", "GIF", "MPO", "HEIF"}

# What the allow-list is called when we have to explain it to a person. Kept
# beside ALLOWED_FORMATS so the two can't drift — an error message listing a
# format we no longer accept is worse than no list at all.
SUPPORTED_FORMATS_HUMAN = "JPEG, PNG, WebP, GIF or HEIC"

# Cap photos per post — bounds the work one request can trigger and the size of
# a feed payload.
MAX_IMAGES_PER_POST = 10

# The same two bounds for an event's photo album (event photos), which differs
# from a post in one way that matters here: a post is written once and closed,
# whereas an album is added to by many people over the life of an event. So the
# per-request cap bounds the *work* (the number of images one POST makes Pillow
# decode, synchronously — same reasoning and same number as a post's), and a
# second, separate cap bounds the *album*, which no per-request limit can.
#
# 200 is deliberately generous — a weekend away genuinely produces that many —
# but it is not unbounded: photos land on a home PC's disk (see deploy.md) and
# every one of them is also a row a page of events has to count.
MAX_PHOTOS_PER_UPLOAD = 10
MAX_PHOTOS_PER_EVENT = 200

# Longest-edge caps. Originals are downscaled to keep storage sane; thumbnails
# are what the feed/profile render so pages stay light.
POST_IMAGE_MAX_EDGE = 2048
POST_THUMB_EDGE = 512
AVATAR_MAX_EDGE = 512
AVATAR_THUMB_EDGE = 128


# --- upload_to callables -----------------------------------------------------
# Must be module-level named functions (not closures) so Django migrations can
# serialise the reference. Each returns a UUID filename under a subdir, so a raw
# media URL can't be guessed by walking ids (defence in depth — dev serves media
# openly; real access control is Phase 7).


def _uuid_name(subdir, filename):
    ext = (Path(filename).suffix or ".jpg").lower()
    return f"{subdir}/{uuid4().hex}{ext}"


def post_image_upload_to(instance, filename):
    return _uuid_name("posts", filename)


def post_thumb_upload_to(instance, filename):
    return _uuid_name("posts/thumbs", filename)


# An event's album gets its own subdir rather than sharing "posts/". Nothing in
# the app reads the path, but ops does: the media tree is what backup-restore.md
# walks and what the Phase 11 bucket migration copies, and "which of these files
# belong to events" should be answerable without joining the database.
def event_photo_upload_to(instance, filename):
    return _uuid_name("events", filename)


def event_photo_thumb_upload_to(instance, filename):
    return _uuid_name("events/thumbs", filename)


def kept_file_upload_to(instance, filename):
    return _uuid_name("kept", filename)


def avatar_upload_to(instance, filename):
    return _uuid_name("avatars", filename)


def avatar_thumb_upload_to(instance, filename):
    return _uuid_name("avatars/thumbs", filename)


def group_avatar_upload_to(instance, filename):
    return _uuid_name("groups", filename)


def group_avatar_thumb_upload_to(instance, filename):
    return _uuid_name("groups/thumbs", filename)


# --- message attachments (Phase 9b M7) ---------------------------------------
# 🔒 These two are the *only* upload_to callables that ignore the uploaded
# filename's extension and force ``.jpg``, because they name bytes this module
# never decoded.
#
# Everything above is written by ``process_image`` below, which has already
# opened the file with Pillow and re-encoded it — so the extension it is handed
# is one we chose and is guaranteed to match the bytes. **Message attachments
# skip that path entirely**: they're processed on the phone (resized, stripped,
# re-encoded) so the same code works unchanged once the server is handed
# ciphertext under E2E — see messaging.md's *Photo messages*. The trade is that
# the server can no longer prove a blob is really an image.
#
# That matters because Caddy serves ``/media/*`` off disk with ``file_server``,
# which picks the Content-Type from the *extension*. An attachment stored as
# ``.html`` or ``.svg`` would be served as markup from our own origin — stored
# XSS with a session cookie next to it. Forcing ``.jpg`` means a browser is
# always told "this is a JPEG" whatever the bytes are, and a browser will not
# execute a JPEG. (``X-Content-Type-Options: nosniff`` on the media route is the
# second layer; see deploy/caddy/Caddyfile.)


def _forced_jpeg_name(subdir):
    return f"{subdir}/{uuid4().hex}.jpg"


def message_attachment_upload_to(instance, filename):
    return _forced_jpeg_name("messages")


def message_attachment_thumb_upload_to(instance, filename):
    return _forced_jpeg_name("messages/thumbs")


# --- processing --------------------------------------------------------------


def absolute_media_url(file_field, request=None):
    """The absolute URL for a media ``FileField``, or ``None`` if it's empty.

    Serializers use this so clients get a full ``http(s)://host/media/...`` URL
    (built from the current request) rather than a bare path — which matters
    when the API is on a different origin from the SPA.
    """
    if not file_field:
        return None
    url = file_field.url
    return request.build_absolute_uri(url) if request is not None else url


def _load_verified(upload):
    """Return a loaded Pillow image for a trusted-only-after-decoding upload.

    Raises ``serializers.ValidationError`` (→ HTTP 400) on anything that isn't a
    real image in the allow-list, or is over the size cap.
    """
    size = getattr(upload, "size", None)
    if size is not None and size > MAX_UPLOAD_BYTES:
        raise serializers.ValidationError(
            f"Image is too large (max {MAX_UPLOAD_BYTES // (1024 * 1024)} MB)."
        )

    # verify() detects truncated/corrupt data but leaves the image unusable, so
    # we open a second time for the actual work.
    try:
        upload.seek(0)
        Image.open(upload).verify()
        upload.seek(0)
        img = Image.open(upload)
        img.load()
    except (UnidentifiedImageError, OSError, ValueError):
        # We genuinely don't know what this was — Pillow couldn't identify it —
        # so the message says what we *can* take rather than guessing. (This is
        # also where SVG lands: Pillow can't open it, which is the point.)
        raise serializers.ValidationError(
            f"That file isn't an image we can read. Use {SUPPORTED_FORMATS_HUMAN}."
        ) from None

    if img.format not in ALLOWED_FORMATS:
        # Name the format we detected. "Unsupported image type" on its own tells
        # someone nothing about which of their photos to convert, or to what.
        raise serializers.ValidationError(
            f"{img.format} images aren't supported. Use {SUPPORTED_FORMATS_HUMAN}."
        )
    return img


def _strip_and_encode(img):
    """Rebuild ``img`` from raw pixels (dropping all metadata) and encode it.

    Returns ``(ContentFile, ext)``. Images with transparency are saved as PNG to
    preserve the alpha channel; everything else becomes JPEG (smaller). The
    pixel rebuild is what guarantees no EXIF/GPS survives into the stored file.
    """
    has_alpha = img.mode in ("RGBA", "LA") or (
        img.mode == "P" and "transparency" in img.info
    )
    if has_alpha:
        img = img.convert("RGBA")
        fmt, ext, params = "PNG", ".png", {"optimize": True}
    else:
        img = img.convert("RGB")
        fmt, ext, params = "JPEG", ".jpg", {"quality": 85, "optimize": True}

    clean = Image.new(img.mode, img.size)
    clean.putdata(list(img.getdata()))

    buf = BytesIO()
    clean.save(buf, fmt, **params)
    return ContentFile(buf.getvalue()), ext


def process_image(upload, *, max_edge, thumb_edge, thumb_square=False):
    """Validate and process one uploaded image.

    Returns a dict with ``image``/``thumbnail`` (Django ``ContentFile``s ready to
    hand to an ``ImageField.save``), ``ext``, ``size`` (both files, in bytes),
    ``width`` and ``height`` (of the downscaled original). The original is bounded to ``max_edge`` on its longest
    side; the thumbnail to ``thumb_edge`` (centre-cropped square when
    ``thumb_square``, e.g. for avatars).
    """
    img = _load_verified(upload)
    # Honour the camera's rotation flag before we strip metadata, so a portrait
    # photo isn't stored on its side. Plain exif_transpose is correct for *both*
    # formats:
    #   - JPEG/MPO carry a real EXIF orientation with un-rotated pixels, so this
    #     rotates them upright.
    #   - A real HEIC is *already* decoded upright — pillow-heif/libheif apply the
    #     camera's rotation to the pixels on open and reset the EXIF orientation
    #     to 1 — so this correctly does nothing.
    #
    # Do NOT reach for info["original_orientation"] here (issue #41). On a real
    # iPhone HEIC that stashed value is the *original* flag whose rotation is
    # already baked into the decoded pixels; re-applying it rotates every portrait
    # photo a second time and stores it sideways, permanently. A HEIC written by
    # pillow-heif's own encoder behaves differently (no rotation baked in, pixels
    # left as-is) — the unrepresentative case that once hid this behind a green
    # test. Verified against a real iPhone HEIC.
    img = ImageOps.exif_transpose(img)

    original = img.copy()
    original.thumbnail((max_edge, max_edge), Image.LANCZOS)  # only ever shrinks
    image_file, ext = _strip_and_encode(original)

    if thumb_square:
        thumb = ImageOps.fit(img, (thumb_edge, thumb_edge), Image.LANCZOS)
    else:
        thumb = img.copy()
        thumb.thumbnail((thumb_edge, thumb_edge), Image.LANCZOS)
    thumb_file, _ = _strip_and_encode(thumb)

    return {
        "image": image_file,
        "thumbnail": thumb_file,
        "ext": ext,
        "width": original.width,
        "height": original.height,
        # Bytes on disk, kept on the row so a person's total can be added up.
        "size": image_file.size + thumb_file.size,
    }


# --- avatars -----------------------------------------------------------------
# One place for the avatar lifecycle, shared by user profiles (accounts) and
# groups (api). Both models expose the three ``AVATAR_FIELDS``, so
# these operate on any such ``instance`` — the sizing, the square thumbnail, and
# the "drop the old files so replaced avatars don't pile up on disk" rule can't
# drift between the two. None of these call ``instance.save()``; the caller
# persists (with the right ``update_fields``) so it composes with other updates.


AVATAR_FIELDS = ("avatar", "avatar_thumb", "avatar_size")


def process_avatar(upload):
    """Validate + downscale + strip metadata from an avatar upload, using the
    shared avatar sizes and a centre-cropped square thumbnail. Returns the same
    dict as ``process_image``."""
    return process_image(
        upload,
        max_edge=AVATAR_MAX_EDGE,
        thumb_edge=AVATAR_THUMB_EDGE,
        thumb_square=True,
    )


# Replacing or clearing an avatar destroys the *previous* files, and that has to
# wait for the commit like every other file destruction in the app (issue #224).
# Doing it inline — as both of these did — means a handler that fails after the
# call (a validation error further down, a DB error on the follow-up ``save()``,
# ``ATOMIC_REQUESTS`` if it's ever switched on) rolls the row back to a
# ``avatar/<old-uuid>.jpg`` whose file no longer exists: a permanently broken
# avatar with no way to re-derive it, since the old image is gone.
#
# A row delete is handled by the ``post_delete`` receiver in ``media_cleanup``;
# this is the one case it can't cover, because no row is deleted. Note that both
# callers must have a transaction open for the deferral to mean anything —
# ``ATOMIC_REQUESTS`` is off, so ``on_commit`` outside one runs immediately.


def save_avatar(instance, processed):
    """Write a ``process_avatar`` result onto ``instance``'s avatar fields,
    dropping any old files once the transaction commits. Does not save the
    instance."""
    # Registered *before* the reassignment below, which is safe only because
    # ``delete_files_on_commit`` snapshots each file's storage + name on the way
    # in: ``instance.avatar`` is a live view onto the field, so ``.save()`` below
    # mutates the very object handed over, and holding it would sweep the new
    # avatar instead of the old one.
    delete_files_on_commit([instance.avatar, instance.avatar_thumb])
    instance.avatar.save(
        f"avatar{processed['ext']}", processed["image"], save=False
    )
    instance.avatar_thumb.save(
        f"thumb{processed['ext']}", processed["thumbnail"], save=False
    )
    instance.avatar_size = processed["size"]


def clear_avatar(instance):
    """Remove ``instance``'s avatar + thumbnail (fields now, files on commit).
    Does not save the instance."""
    delete_files_on_commit([instance.avatar, instance.avatar_thumb])
    instance.avatar = None
    instance.avatar_thumb = None
    instance.avatar_size = 0
