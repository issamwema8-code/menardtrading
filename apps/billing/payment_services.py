from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.billing.models import (
    CustomerCreditAccount,
    CustomerCreditApplication,
    CustomerCreditLot,
    Invoice,
    PaymentAllocation,
    PaymentReceipt,
)
from apps.customers.models import Customer


ZERO = Decimal('0.00')


def get_customer_credit_liability(as_of_date=None):
    """Return client credit still outstanding on a given date."""
    as_of_date = as_of_date or timezone.localdate()
    lots = CustomerCreditLot.objects.filter(
        source_receipt__payment_date__lte=as_of_date
    ).select_related('source_receipt')

    liability = ZERO
    for lot in lots:
        receipt = lot.source_receipt
        if (
            receipt.is_reversed
            and receipt.reversed_at
            and timezone.localtime(receipt.reversed_at).date() <= as_of_date
        ):
            continue
        applications = lot.applications.filter(
            created_at__date__lte=as_of_date
        ).filter(
            Q(is_reversed=False) | Q(reversed_at__date__gt=as_of_date)
        )
        applied = sum(
            applications.values_list('amount', flat=True),
            ZERO
        )
        liability += max(ZERO, lot.original_amount - applied)
    return liability


@transaction.atomic
def apply_customer_credit(customer_id):
    """Apply available credit to the customer's oldest outstanding invoices."""
    Customer.objects.select_for_update().get(pk=customer_id)
    account = CustomerCreditAccount.objects.select_for_update().filter(
        customer_id=customer_id
    ).first()
    if not account or account.balance <= ZERO:
        return ZERO

    invoices = list(
        Invoice.objects.select_for_update()
        .filter(customer_id=customer_id, balance_due__gt=ZERO)
        .exclude(status=Invoice.Status.CANCELLED)
        .order_by('issue_date', 'created_at', 'pk')
    )
    lots = list(
        CustomerCreditLot.objects.select_for_update()
        .filter(account=account, is_voided=False, remaining_amount__gt=ZERO)
        .order_by('created_at', 'pk')
    )

    applied_total = ZERO
    changed_invoices = []
    for invoice in invoices:
        invoice.recalculate_totals()
        invoice_balance = invoice.balance_due
        if invoice_balance <= ZERO:
            continue

        for lot in lots:
            if invoice_balance <= ZERO:
                break
            if lot.remaining_amount <= ZERO:
                continue

            amount = min(invoice_balance, lot.remaining_amount)
            CustomerCreditApplication.objects.create(
                credit_lot=lot,
                invoice=invoice,
                amount=amount
            )
            lot.remaining_amount -= amount
            lot.save(update_fields=['remaining_amount'])
            account.balance -= amount
            applied_total += amount
            invoice_balance -= amount
            if invoice not in changed_invoices:
                changed_invoices.append(invoice)

    if applied_total:
        account.save(update_fields=['balance', 'updated_at'])
        for invoice in changed_invoices:
            invoice.recalculate_totals()
    return applied_total


@transaction.atomic
def record_customer_payment(
    invoice_id,
    amount,
    payment_method,
    transaction_reference,
    notes='',
    payment_date=None
):
    """Record a customer payment and distribute it oldest-invoice-first."""
    initial_invoice = Invoice.objects.select_related('customer').get(pk=invoice_id)
    customer = Customer.objects.select_for_update().get(pk=initial_invoice.customer_id)
    initial_invoice = Invoice.objects.select_for_update().get(pk=invoice_id)

    apply_customer_credit(customer.pk)

    open_invoices = list(
        Invoice.objects.select_for_update()
        .filter(customer=customer, balance_due__gt=ZERO)
        .exclude(status=Invoice.Status.CANCELLED)
        .order_by('issue_date', 'created_at', 'pk')
    )

    receipt = PaymentReceipt.objects.create(
        invoice=None,
        customer=customer,
        amount_paid=amount,
        payment_method=payment_method,
        transaction_reference=transaction_reference,
        payment_date=payment_date or timezone.localdate(),
        notes=notes,
        allocation_based=True
    )

    remaining = amount
    allocated_invoices = []
    for invoice in open_invoices:
        if remaining <= ZERO:
            break
        amount_for_invoice = min(invoice.balance_due, remaining)
        if amount_for_invoice <= ZERO:
            continue
        PaymentAllocation.objects.create(
            receipt=receipt,
            invoice=invoice,
            amount=amount_for_invoice
        )
        remaining -= amount_for_invoice
        allocated_invoices.append(invoice)

    credit_added = ZERO
    if remaining > ZERO:
        account, _ = CustomerCreditAccount.objects.get_or_create(customer=customer)
        account = CustomerCreditAccount.objects.select_for_update().get(pk=account.pk)
        CustomerCreditLot.objects.create(
            account=account,
            source_receipt=receipt,
            original_amount=remaining,
            remaining_amount=remaining
        )
        account.balance += remaining
        account.save(update_fields=['balance', 'updated_at'])
        credit_added = remaining

    primary_invoice = allocated_invoices[0] if allocated_invoices else initial_invoice
    PaymentReceipt.objects.filter(pk=receipt.pk).update(invoice=primary_invoice)
    receipt.invoice = primary_invoice

    for invoice in allocated_invoices:
        invoice.recalculate_totals()
    return receipt, credit_added


@transaction.atomic
def reverse_customer_payment(receipt_id, user, reason):
    """Reverse a payment, restoring invoice balances and voiding its unused credit."""
    receipt = PaymentReceipt.objects.select_related('customer').get(pk=receipt_id)
    customer = Customer.objects.select_for_update().get(pk=receipt.customer_id)
    account = CustomerCreditAccount.objects.select_for_update().filter(
        customer=customer
    ).first()
    receipt = PaymentReceipt.objects.select_for_update().get(pk=receipt_id)
    if receipt.is_reversed:
        raise ValueError('This payment has already been reversed.')

    affected_invoice_ids = set(
        receipt.allocations.values_list('invoice_id', flat=True)
    )
    if receipt.invoice_id:
        affected_invoice_ids.add(receipt.invoice_id)

    credit_lot = CustomerCreditLot.objects.select_for_update().filter(
        source_receipt=receipt,
        is_voided=False
    ).first()
    if credit_lot:
        applications = list(
            CustomerCreditApplication.objects.select_for_update()
            .filter(credit_lot=credit_lot, is_reversed=False)
        )
        affected_invoice_ids.update(application.invoice_id for application in applications)
        for application in applications:
            application.is_reversed = True
            application.reversed_at = timezone.now()
            application.save(update_fields=['is_reversed', 'reversed_at'])

        if account:
            account.balance = max(ZERO, account.balance - credit_lot.remaining_amount)
            account.save(update_fields=['balance', 'updated_at'])
        credit_lot.remaining_amount = ZERO
        credit_lot.is_voided = True
        credit_lot.save(update_fields=['remaining_amount', 'is_voided'])

    receipt.is_reversed = True
    receipt.reversed_at = timezone.now()
    receipt.reversed_by = user
    receipt.reversal_reason = reason
    receipt.save(update_fields=[
        'is_reversed', 'reversed_at', 'reversed_by', 'reversal_reason'
    ])

    for invoice in Invoice.objects.filter(pk__in=affected_invoice_ids):
        invoice.recalculate_totals()

    apply_customer_credit(customer.pk)
    return receipt
