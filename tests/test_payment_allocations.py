import datetime
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.billing.models import (
    CustomerCreditAccount,
    Invoice,
    PaymentAllocation,
    PaymentReceipt,
)
from apps.billing.payment_services import (
    apply_customer_credit,
    record_customer_payment,
    reverse_customer_payment,
)
from apps.accounting.services import get_balance_sheet
from apps.customers.models import Customer


class CustomerPaymentAllocationTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(
            company_name='FIFO Freight Client',
            contact_name='Accounts Contact',
            email='accounts@example.test',
            phone='',
            physical_address='',
        )
        self.first_invoice = self.create_invoice('INV-FIFO-001', '600.00', 1)
        self.second_invoice = self.create_invoice('INV-FIFO-002', '200.00', 2)
        self.third_invoice = self.create_invoice('INV-FIFO-003', '200.00', 3)

    def create_invoice(self, number, total, day):
        invoice = Invoice.objects.create(
            customer=self.customer,
            invoice_number=number,
            issue_date=datetime.date(2026, 1, day),
            due_date=datetime.date(2026, 2, day),
            subtotal=Decimal(total),
            vat_rate=Decimal('0.00'),
            total_amount=Decimal(total),
            balance_due=Decimal(total),
            status=Invoice.Status.ISSUED,
        )
        invoice.recalculate_totals()
        return invoice

    def record(self, invoice, amount):
        return record_customer_payment(
            invoice_id=invoice.pk,
            amount=Decimal(amount),
            payment_method=PaymentReceipt.PaymentMethod.EFT,
            transaction_reference='TEST-PAYMENT',
        )

    def resize_invoice(self, invoice, amount):
        invoice.subtotal = Decimal(amount)
        invoice.total_amount = Decimal(amount)
        invoice.balance_due = Decimal(amount)
        invoice.save(update_fields=['subtotal', 'total_amount', 'balance_due'])
        invoice.recalculate_totals()

    def test_payment_allocates_oldest_invoice_first_and_carries_partial_amount(self):
        receipt, credit_added = self.record(self.third_invoice, '700.00')

        self.first_invoice.refresh_from_db()
        self.second_invoice.refresh_from_db()
        self.third_invoice.refresh_from_db()
        allocations = {
            allocation.invoice_id: allocation.amount
            for allocation in PaymentAllocation.objects.filter(receipt=receipt)
        }

        self.assertEqual(credit_added, Decimal('0.00'))
        self.assertEqual(allocations[self.first_invoice.pk], Decimal('600.00'))
        self.assertEqual(allocations[self.second_invoice.pk], Decimal('100.00'))
        self.assertNotIn(self.third_invoice.pk, allocations)
        self.assertEqual(self.first_invoice.status, Invoice.Status.PAID)
        self.assertEqual(self.second_invoice.balance_due, Decimal('100.00'))
        self.assertEqual(self.third_invoice.balance_due, Decimal('200.00'))

    def test_overpayment_becomes_credit_and_pays_a_future_invoice(self):
        self.second_invoice.delete()
        self.third_invoice.delete()
        self.resize_invoice(self.first_invoice, '100.00')
        receipt, credit_added = self.record(self.first_invoice, '150.00')

        self.assertEqual(credit_added, Decimal('50.00'))
        account = CustomerCreditAccount.objects.get(customer=self.customer)
        self.assertEqual(account.balance, Decimal('50.00'))
        self.assertEqual(receipt.credit_lot.original_amount, Decimal('50.00'))
        balance_sheet = get_balance_sheet()
        self.assertEqual(balance_sheet['customer_credit_liability'], Decimal('50.00'))
        self.assertTrue(balance_sheet['is_balanced'])

        future_invoice = self.create_invoice('INV-FIFO-004', '40.00', 4)
        applied = apply_customer_credit(self.customer.pk)
        future_invoice.refresh_from_db()
        account.refresh_from_db()

        self.assertEqual(applied, Decimal('40.00'))
        self.assertEqual(future_invoice.status, Invoice.Status.PAID)
        self.assertEqual(account.balance, Decimal('10.00'))

    def test_reversing_payment_reopens_invoices_and_removes_its_credit(self):
        self.second_invoice.delete()
        self.third_invoice.delete()
        self.resize_invoice(self.first_invoice, '100.00')

        receipt, credit_added = self.record(self.first_invoice, '150.00')
        self.assertEqual(credit_added, Decimal('50.00'))
        future_invoice = self.create_invoice('INV-FIFO-004', '40.00', 4)
        apply_customer_credit(self.customer.pk)
        future_invoice.refresh_from_db()
        self.assertEqual(future_invoice.status, Invoice.Status.PAID)
        self.assertEqual(CustomerCreditAccount.objects.get(customer=self.customer).balance, Decimal('10.00'))

        user = get_user_model().objects.create_user(username='payment_reviewer')
        reverse_customer_payment(receipt.pk, user, 'Duplicate bank entry')

        self.first_invoice.refresh_from_db()
        future_invoice.refresh_from_db()
        receipt.refresh_from_db()
        self.assertTrue(receipt.is_reversed)
        self.assertEqual(self.first_invoice.balance_due, Decimal('100.00'))
        self.assertEqual(future_invoice.balance_due, Decimal('40.00'))
        self.assertEqual(CustomerCreditAccount.objects.get(customer=self.customer).balance, Decimal('0.00'))
