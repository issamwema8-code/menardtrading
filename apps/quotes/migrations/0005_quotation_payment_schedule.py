from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('quotes', '0004_quotation_payment_terms_snapshot'),
    ]

    operations = [
        migrations.AddField(
            model_name='quotation',
            name='payment_schedule',
            field=models.JSONField(blank=True, default=list, help_text='Quotation payment installments: percentage and milestone description.',),
        ),
    ]
