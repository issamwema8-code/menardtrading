from decimal import Decimal
from django.test import SimpleTestCase

from apps.quotes.views import allocate_quotation_schedule_amount, normalize_quotation_payment_schedule


class PaymentScheduleTests(SimpleTestCase):
    def test_default_schedule_is_full_payment(self):
        schedule = normalize_quotation_payment_schedule([], [])

        self.assertEqual(schedule, [{'percentage': '100.00', 'description': 'Full payment'}])

    def test_split_schedule_must_total_exactly_100(self):
        schedule = normalize_quotation_payment_schedule(['70', '30'], ['Deposit', 'On delivery'])

        self.assertEqual(schedule[0]['percentage'], '70.00')
        self.assertEqual(schedule[1]['percentage'], '30.00')
        self.assertIsNone(normalize_quotation_payment_schedule(['70', '40'], ['Deposit', 'On delivery']))

    def test_split_amount_allocation_preserves_remaining_cents(self):
        schedule = [
            {'percentage': '70.00', 'description': 'Deposit'},
            {'percentage': '30.00', 'description': 'On delivery'},
        ]

        allocations = allocate_quotation_schedule_amount(Decimal('100.01'), schedule)

        self.assertEqual(allocations, [Decimal('70.01'), Decimal('30.00')])
