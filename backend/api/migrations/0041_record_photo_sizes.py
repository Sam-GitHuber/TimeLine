"""Record the size of every photo stored before sizes were kept."""

from django.db import migrations

PHOTOS = [
    ("api", "PostImage", ("image", "thumbnail"), "size"),
    ("api", "EventPhoto", ("image", "thumbnail"), "size"),
    ("api", "MessageAttachment", ("file", "thumbnail"), "size"),
    ("api", "Group", ("avatar", "avatar_thumb"), "avatar_size"),
    ("accounts", "User", ("avatar", "avatar_thumb"), "avatar_size"),
]


def _size(file):
    try:
        return file.size if file else 0
    except OSError:
        return 0  # the file is missing, so it takes up nothing


def record_sizes(apps, schema_editor):
    for app, model, files, size_field in PHOTOS:
        Model = apps.get_model(app, model)
        for row in Model.objects.exclude(**{files[0]: ""}).iterator():
            size = sum(_size(getattr(row, name)) for name in files)
            if size:
                Model.objects.filter(pk=row.pk).update(**{size_field: size})


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0040_usage_limits"),
        ("accounts", "0009_user_avatar_size"),
    ]

    operations = [
        migrations.RunPython(record_sizes, migrations.RunPython.noop),
    ]
