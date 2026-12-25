from django.db import migrations


def create_flag(apps, schema_editor):
    """
    The flag that shows links to the games. It starts switched off for everyone except superusers.
    """
    apps.get_model("waffle", "Flag").objects.get_or_create(name="games", defaults={
        "superusers": True,
        "note": "Shows the games in the menu and on the profile page. The pages of the games themselves always work "
                "for people who have a link.",
    })


class Migration(migrations.Migration):

    dependencies = [
        ("games", "0001_initial"),
        ("waffle", "0004_update_everyone_nullbooleanfield"),
    ]

    operations = [
        # Reversing keeps the flag, because it may hold choices made in the admin
        migrations.RunPython(create_flag, migrations.RunPython.noop),
    ]
