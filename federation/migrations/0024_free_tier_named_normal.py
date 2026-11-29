from django.db import migrations


def up(apps, schema_editor):
    T = apps.get_model("federation", "QuotaTier")
    if not T.objects.filter(name="normal").exists():
        T.objects.filter(name="nobody").update(name="normal")


def down(apps, schema_editor):
    T = apps.get_model("federation", "QuotaTier")
    if not T.objects.filter(name="nobody").exists():
        T.objects.filter(name="normal").update(name="nobody")


class Migration(migrations.Migration):

    dependencies = [("federation", "0023_spawn_kit")]

    operations = [migrations.RunPython(up, down)]
