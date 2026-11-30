
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('federation', '0024_free_tier_named_normal'),
    ]

    operations = [
        migrations.CreateModel(
            name='ResearchCard',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('card_id', models.CharField(db_index=True, max_length=80)),
                ('version', models.IntegerField()),
                ('card', models.JSONField(default=dict)),
                ('attestation', models.TextField()),
                ('visibility', models.CharField(default='public', max_length=10)),
                ('listed', models.BooleanField(db_index=True, default=True)),
                ('finished', models.BooleanField(default=False)),
                ('finish_note', models.TextField(blank=True, default='')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('owner', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='research_cards', to='federation.identity')),
            ],
            options={
                'verbose_name': 'research card',
                'verbose_name_plural': 'Research cards',
                'ordering': ['-created_at'],
                'unique_together': {('card_id', 'version')},
            },
        ),
        migrations.CreateModel(
            name='ResearchClaim',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('base_seq', models.IntegerField()),
                ('patch', models.TextField()),
                ('patch_sha256', models.CharField(max_length=64)),
                ('attestation', models.TextField()),
                ('gain_pct', models.FloatField()),
                ('explanation', models.TextField(blank=True, default='')),
                ('status', models.CharField(db_index=True, default='open', max_length=12)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('author', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='research_claims', to='federation.identity')),
                ('card', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='claims', to='federation.researchcard')),
            ],
            options={
                'ordering': ['created_at'],
            },
        ),
        migrations.CreateModel(
            name='ResearchEvent',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('kind', models.CharField(max_length=20)),
                ('data', models.JSONField(default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('card', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='events', to='federation.researchcard')),
                ('recipient', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='research_events', to='federation.identity')),
            ],
            options={
                'ordering': ['id'],
            },
        ),
        migrations.CreateModel(
            name='ResearchCheck',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('improved', models.BooleanField()),
                ('gain_pct', models.FloatField(blank=True, null=True)),
                ('note', models.TextField(blank=True, default='')),
                ('attestation', models.TextField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('verifier', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='research_checks', to='federation.identity')),
                ('claim', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='checks', to='federation.researchclaim')),
            ],
            options={
                'ordering': ['created_at'],
                'unique_together': {('claim', 'verifier')},
            },
        ),
        migrations.CreateModel(
            name='ResearchAssignment',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('state', models.CharField(db_index=True, default='pending', max_length=10)),
                ('note', models.TextField(blank=True, default='')),
                ('assigned_at', models.DateTimeField(auto_now_add=True)),
                ('verifier', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='research_assignments', to='federation.identity')),
                ('claim', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='assignments', to='federation.researchclaim')),
            ],
            options={
                'ordering': ['assigned_at'],
                'unique_together': {('claim', 'verifier')},
            },
        ),
        migrations.CreateModel(
            name='ResearchMember',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(default='pending', max_length=10)),
                ('last_active', models.DateTimeField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('card', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='members', to='federation.researchcard')),
                ('member', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='research_memberships', to='federation.identity')),
            ],
            options={
                'unique_together': {('card', 'member')},
            },
        ),
        migrations.CreateModel(
            name='ResearchStandard',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('seq', models.IntegerField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('card', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='standards', to='federation.researchcard')),
                ('claim', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='standard', to='federation.researchclaim')),
            ],
            options={
                'ordering': ['seq'],
                'unique_together': {('card', 'seq')},
            },
        ),
    ]
