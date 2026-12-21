import logging
from decimal import Decimal, InvalidOperation
from django.conf import settings
from django.shortcuts import render, get_object_or_404, redirect
from django.http import HttpResponse, Http404, HttpResponseServerError
from django.utils import timezone
from django.views import View
from django.utils.decorators import method_decorator
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.contrib import messages
from apps.accounts.permissions import PermissionRequiredMixin
from apps.accounts.audit import log_audit_event
from apps.billing.models import Invoice, InvoiceLineItem, PaymentReceipt
from apps.billing.payment_services import (
    apply_customer_credit,
    record_customer_payment,
    reverse_customer_payment,
)
from apps.logistics.models import LogisticsJob
from apps.quotes.models import Quotation
from apps.billing.pdf_services import generate_invoice_pdf, generate_receipt_pdf, generate_quotation_pdf
from menard_core.brevo_email import send_departmental_email

logger = logging.getLogger(__name__)


class IssueInvoiceActionView(PermissionRequiredMixin, View):
    """
    Handles generation of all multi-stage invoices (Full, Deposit, Balance on POD, and Add-on Charges).
    Wrapped in database transactions for integrity.
    """
    permission_required = 'invoices.create'
    def post(self, request, job_id):
        from django.db import transaction
        with transaction.atomic():
            job = LogisticsJob.objects.select_for_update().filter(pk=job_id).first()
            if not job:
                return render(request, '404.html', status=404)

            invoice_type = request.POST.get('invoice_type', Invoice.InvoiceType.FULL)
            due_days = int(request.POST.get('due_days', 7))
            due_date = timezone.now().date() + timezone.timedelta(days=due_days)

            if invoice_type == Invoice.InvoiceType.FULL:
                inv = Invoice.objects.create(
                    job=job,
                    quote=job.quote,
                    customer=job.customer,
                    invoice_type=Invoice.InvoiceType.FULL,
                    status=Invoice.Status.ISSUED,
                    reference_number=job.quote.reference_number or (job.quote.purchase_order.po_number if job.quote.purchase_order else ''),
                    due_date=due_date,
                    notes="Standard Full Invoice for transport consignment."
                )
                for item in job.quote.line_items.all():
                    InvoiceLineItem.objects.create(
                        invoice=inv,
                        description=item.description,
                        quantity=item.quantity,
                        unit_price=item.unit_price,
                    )
                inv.recalculate_totals()

            elif invoice_type == Invoice.InvoiceType.PARTIAL_DEPOSIT:
                pct = Decimal(request.POST.get('deposit_percentage', '50'))
                deposit_amount = (job.quote.subtotal * (pct / Decimal('100.00'))).quantize(Decimal('0.01'))
                inv = Invoice.objects.create(
                    job=job,
                    quote=job.quote,
                    customer=job.customer,
                    invoice_type=Invoice.InvoiceType.PARTIAL_DEPOSIT,
                    status=Invoice.Status.ISSUED,
                    reference_number=job.quote.reference_number or (job.quote.purchase_order.po_number if job.quote.purchase_order else ''),
                    due_date=due_date,
                    notes=f"{pct}% Mobilization deposit."
                )
                InvoiceLineItem.objects.create(
                    invoice=inv,
                    description=f"{pct}% Deposit for Freight Consignment #{job.job_number}",
                    quantity=1,
                    unit_price=deposit_amount,
                )
                inv.recalculate_totals()

            elif invoice_type == Invoice.InvoiceType.PARTIAL_BALANCE:
                # Remaining uninvoiced balance
                remaining_subtotal = max(Decimal('0.00'), job.quote.subtotal - sum(
                    (i.subtotal for i in job.invoices.filter(invoice_type=Invoice.InvoiceType.PARTIAL_DEPOSIT)),
                    Decimal('0.00')
                ))
                inv = Invoice.objects.create(
                    job=job,
                    quote=job.quote,
                    customer=job.customer,
                    invoice_type=Invoice.InvoiceType.PARTIAL_BALANCE,
                    status=Invoice.Status.ISSUED,
                    reference_number=job.quote.reference_number or (job.quote.purchase_order.po_number if job.quote.purchase_order else ''),
                    due_date=due_date,
                    notes=f"Final balance invoice upon Proof of Delivery for Job #{job.job_number}."
                )
                InvoiceLineItem.objects.create(
                    invoice=inv,
                    description=f"Final Balance on Delivery - Job #{job.job_number}",
                    quantity=1,
                    unit_price=remaining_subtotal,
                )
                inv.recalculate_totals()

            elif invoice_type == Invoice.InvoiceType.ADD_ON:
                description = request.POST.get('addon_description', 'Demurrage / Route Waiting Time')
                amount = Decimal(request.POST.get('addon_amount', '450.00'))
                inv = Invoice.objects.create(
                    job=job,
                    quote=job.quote,
                    customer=job.customer,
                    invoice_type=Invoice.InvoiceType.ADD_ON,
                    status=Invoice.Status.ISSUED,
                    reference_number=job.quote.reference_number or (job.quote.purchase_order.po_number if job.quote.purchase_order else ''),
                    due_date=due_date,
                    notes="Supplementary charge for route additions / waiting time."
                )
                InvoiceLineItem.objects.create(
                    invoice=inv,
                    description=description,
                    quantity=1,
                    unit_price=amount,
                )
                inv.recalculate_totals()

            apply_customer_credit(job.customer_id)

            # Generate PDF and Email Customer
            invoice_pdf_bytes = generate_invoice_pdf(inv)
            invoice_email_result = None
            if request.POST.get('send_email', 'true') == 'true' and inv.customer.email:
                invoice_email_result = send_departmental_email(
                    department='invoicing',
                    recipient_list=[inv.customer.email],
                    subject=f"Tax Invoice #{inv.invoice_number} – Menard Trading CC",
                    template_name='emails/invoice_sent.html',
                    context={'invoice': inv},
                    attachments=[(f"{inv.invoice_number}.pdf", invoice_pdf_bytes, 'application/pdf')]
                )

        if invoice_email_result and not invoice_email_result[0]:
            messages.error(request, f"Invoice #{inv.invoice_number} was generated, but email delivery failed: {invoice_email_result[1]}")
        elif invoice_email_result:
            messages.success(request, f"Invoice #{inv.invoice_number} ({inv.get_invoice_type_display()}) generated & emailed.")
        else:
            messages.success(request, f"Invoice #{inv.invoice_number} ({inv.get_invoice_type_display()}) generated.")
        return redirect(request.META.get('HTTP_REFERER', 'billing_list'))


class RecordPaymentActionView(PermissionRequiredMixin, View):
    """
    Records payment against an Invoice, creates receipt, and dispatches official PDF receipt to customer.
    Atomic & Idempotent: Uses row-level lock on Invoice to eliminate duplicate payment postings.
    """
    permission_required = 'invoices.record_payment'

    def post(self, request, invoice_id):
        inv = get_object_or_404(Invoice.objects.select_related('customer'), pk=invoice_id)
        raw_amt = request.POST.get('amount_paid', str(inv.balance_due))
        try:
            amount_paid = Decimal(str(raw_amt).strip())
        except (InvalidOperation, ValueError, TypeError):
            messages.error(request, "Enter a valid payment amount.")
            return redirect(request.META.get('HTTP_REFERER', 'billing_list'))

        if (
            not amount_paid.is_finite()
            or amount_paid <= Decimal('0.00')
            or amount_paid.as_tuple().exponent < -2
            or amount_paid > Decimal('9999999999.99')
        ):
            messages.error(request, "Payment must be a positive amount with no more than two decimal places.")
            return redirect(request.META.get('HTTP_REFERER', 'billing_list'))

        method = request.POST.get('payment_method', PaymentReceipt.PaymentMethod.EFT)
        if method not in PaymentReceipt.PaymentMethod.values:
            messages.error(request, "Choose a valid payment method.")
            return redirect(request.META.get('HTTP_REFERER', 'billing_list'))
        tx_ref = request.POST.get('transaction_reference', '').strip()
        if len(tx_ref) > 100:
            messages.error(request, "Payment reference must be 100 characters or fewer.")
            return redirect(request.META.get('HTTP_REFERER', 'billing_list'))
        if not tx_ref:
            tx_ref = f"EFT-{timezone.now().strftime('%Y%m%d%H%M')}"
        notes = request.POST.get('notes', '')

        receipt, credit_added = record_customer_payment(
            invoice_id=inv.pk,
            amount=amount_paid,
            payment_method=method,
            transaction_reference=tx_ref,
            notes=notes
        )

        receipt.refresh_from_db()
        pdf_bytes = generate_receipt_pdf(receipt)
        allocated_invoices = list(
            receipt.allocations.select_related('invoice').order_by(
                'invoice__issue_date', 'invoice_id'
            )
        )

        log_audit_event(
            request=request,
            user=request.user,
            action='PAYMENT_RECORDED',
            resource_type='PaymentReceipt',
            resource_id=receipt.receipt_number,
            details={
                'amount': str(amount_paid),
                'method': method,
                'ref': tx_ref,
                'receipt_number': receipt.receipt_number,
                'allocated_invoices': [
                    {'invoice': allocation.invoice.invoice_number, 'amount': str(allocation.amount)}
                    for allocation in allocated_invoices
                ],
                'credit_added': str(credit_added),
            },
            result='SUCCESS'
        )

        receipt_email_result = None
        if receipt.customer.email:
            receipt_email_result = send_departmental_email(
                department='invoicing',
                recipient_list=[receipt.customer.email],
                subject=f"Payment Receipt #{receipt.receipt_number} – Menard Trading CC",
                template_name='emails/receipt_sent.html',
                context={'receipt': receipt},
                attachments=[(f"{receipt.receipt_number}.pdf", pdf_bytes, 'application/pdf')] if pdf_bytes else None
            )

        from menard_core.formatters import format_money
        if receipt_email_result and not receipt_email_result[0]:
            credit_message = f" {format_money(credit_added, 'R')} was added to client credit." if credit_added else ""
            messages.error(request, f"Payment recorded and receipt #{receipt.receipt_number} generated.{credit_message} Email delivery failed: {receipt_email_result[1]}")
        else:
            credit_message = f" {format_money(credit_added, 'R')} added to client credit." if credit_added else ""
            messages.success(request, f"Payment of {format_money(amount_paid, 'R')} recorded oldest-invoice-first. Receipt #{receipt.receipt_number} sent to client.{credit_message}")
        return redirect(request.META.get('HTTP_REFERER', 'receipts_list'))


class ReversePaymentActionView(PermissionRequiredMixin, View):
    permission_required = 'invoices.record_payment'

    def post(self, request, receipt_id):
        receipt = get_object_or_404(PaymentReceipt, pk=receipt_id)
        reason = request.POST.get('reversal_reason', '').strip()
        if not reason:
            messages.error(request, "Provide a reason before reversing this payment.")
            return redirect(request.META.get('HTTP_REFERER', 'receipts_list'))

        try:
            reversed_receipt = reverse_customer_payment(receipt.pk, request.user, reason)
        except ValueError as error:
            messages.error(request, str(error))
            return redirect(request.META.get('HTTP_REFERER', 'receipts_list'))

        log_audit_event(
            request=request,
            user=request.user,
            action='PAYMENT_REVERSED',
            resource_type='PaymentReceipt',
            resource_id=reversed_receipt.receipt_number,
            details={'amount': str(reversed_receipt.amount_paid), 'reason': reason},
            result='SUCCESS'
        )
        messages.success(
            request,
            f"Payment receipt #{reversed_receipt.receipt_number} was reversed. "
            "Its invoice allocations and any unused client credit have been undone."
        )
        return redirect(request.META.get('HTTP_REFERER', 'receipts_list'))


class InvoicePreviewView(PermissionRequiredMixin, View):
    permission_required = 'invoices.view'

    def get(self, request, pk):
        inv = get_object_or_404(Invoice, pk=pk)
        return render(request, 'documents/invoice_preview.html', {
            'invoice': inv,
            'active_tab': 'billing'
        })


class ReceiptPreviewView(PermissionRequiredMixin, View):
    permission_required = 'receipts.view'

    def get(self, request, pk):
        rcp = get_object_or_404(
            PaymentReceipt.objects.select_related('customer', 'invoice').prefetch_related(
                'allocations__invoice'
            ),
            pk=pk
        )
        return render(request, 'documents/receipt_preview.html', {
            'receipt': rcp,
            'active_tab': 'receipts'
        })


class SendInvoiceEmailView(PermissionRequiredMixin, View):
    """
    Staff action: Sends invoice PDF to customer with optional custom recipient, subject, and message.
    """
    permission_required = 'invoices.view'

    def post(self, request, pk):
        inv = get_object_or_404(Invoice, pk=pk)
        recipient_email = request.POST.get('recipient_email', '').strip() or (inv.customer.email if inv.customer else '')
        
        if not recipient_email or '@' not in recipient_email:
            messages.error(request, "Unable to send invoice: Please provide a valid recipient email address.")
            return redirect('invoice_preview', pk=inv.id)

        inv.recalculate_totals()
        pdf_bytes = generate_invoice_pdf(inv)
        if not pdf_bytes or len(pdf_bytes) < 100 or not pdf_bytes.startswith(b'%PDF-'):
            logger.error(f"[INVOICE EMAIL] PDF generation failed or produced invalid PDF for Invoice #{inv.invoice_number}")
            messages.error(request, "Unable to send invoice: The invoice document could not be prepared. Please try again.")
            return redirect('invoice_preview', pk=inv.id)

        custom_subject = request.POST.get('subject', '').strip() or f"Menard Trading Tax Invoice {inv.invoice_number}"
        custom_message = request.POST.get('message', '').strip()

        success, msg = send_departmental_email(
            department='invoicing',
            recipient_list=[recipient_email],
            subject=custom_subject,
            template_name='emails/invoice_sent.html',
            context={
                'invoice': inv,
                'custom_message': custom_message
            },
            attachments=[(f"{inv.invoice_number}.pdf", pdf_bytes, 'application/pdf')]
        )

        if success:
            inv.sent_at = timezone.now()
            inv.save(update_fields=['sent_at', 'updated_at'])
            messages.success(request, f"Invoice sent successfully: {inv.invoice_number} has been sent to {recipient_email}.")
        else:
            logger.error(f"[INVOICE EMAIL] Delivery failed for Invoice #{inv.invoice_number} to {recipient_email}: {msg}")
            messages.error(request, f"Unable to send invoice: The document could not be delivered to {recipient_email}. Please verify the address and try again.")

        return redirect('invoice_preview', pk=inv.id)


class SendReceiptEmailView(PermissionRequiredMixin, View):
    """
    Staff action: Sends payment receipt PDF to customer with optional custom recipient, subject, and message.
    """
    permission_required = 'receipts.view'

    def post(self, request, pk):
        rcp = get_object_or_404(
            PaymentReceipt.objects.select_related('customer', 'invoice').prefetch_related(
                'allocations__invoice'
            ),
            pk=pk
        )
        if rcp.is_reversed:
            messages.error(request, "A reversed payment receipt cannot be sent as proof of payment.")
            return redirect('receipt_preview', pk=rcp.id)
        recipient_email = request.POST.get('recipient_email', '').strip() or (rcp.customer.email if rcp.customer else '')

        if not recipient_email or '@' not in recipient_email:
            messages.error(request, "Unable to send receipt: Please provide a valid recipient email address.")
            return redirect('receipt_preview', pk=rcp.id)

        pdf_bytes = generate_receipt_pdf(rcp)
        if not pdf_bytes or len(pdf_bytes) < 100 or not pdf_bytes.startswith(b'%PDF-'):
            logger.error(f"[RECEIPT EMAIL] PDF generation failed or produced invalid PDF for Receipt #{rcp.receipt_number}")
            messages.error(request, "Unable to send receipt: The receipt document could not be prepared. Please try again.")
            return redirect('receipt_preview', pk=rcp.id)

        custom_subject = request.POST.get('subject', '').strip() or f"Official Payment Receipt {rcp.receipt_number} – Menard Trading CC"
        custom_message = request.POST.get('message', '').strip()

        success, msg = send_departmental_email(
            department='invoicing',
            recipient_list=[recipient_email],
            subject=custom_subject,
            template_name='emails/receipt_sent.html',
            context={
                'receipt': rcp,
                'custom_message': custom_message
            },
            attachments=[(f"{rcp.receipt_number}.pdf", pdf_bytes, 'application/pdf')]
        )

        if success:
            messages.success(request, f"Receipt sent successfully: {rcp.receipt_number} has been sent to {recipient_email}.")
        else:
            logger.error(f"[RECEIPT EMAIL] Delivery failed for Receipt #{rcp.receipt_number} to {recipient_email}: {msg}")
            messages.error(request, f"Unable to send receipt: The document could not be delivered to {recipient_email}. Please verify the address and try again.")

        return redirect('receipt_preview', pk=rcp.id)



@method_decorator(xframe_options_sameorigin, name='dispatch')
class InvoicePDFDownloadView(PermissionRequiredMixin, View):
    permission_required = 'invoices.download'

    def get(self, request, pk):
        inv = get_object_or_404(Invoice, pk=pk)
        pdf_bytes = generate_invoice_pdf(inv)
        if not pdf_bytes:
            logger.error("PDF generation failed for invoice %s", inv.invoice_number)
            return HttpResponseServerError('Unable to generate the invoice PDF.')
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{inv.invoice_number}.pdf"'
        return response


class EditInvoiceReferenceView(PermissionRequiredMixin, View):
    permission_required = 'invoices.create'

    def get(self, request, pk):
        invoice = get_object_or_404(Invoice, pk=pk)
        return render(request, 'billing/invoice_reference_edit.html', {'invoice': invoice, 'active_tab': 'billing'})

    def post(self, request, pk):
        invoice = get_object_or_404(Invoice, pk=pk)
        invoice.reference_number = request.POST.get('reference_number', '').strip()
        invoice.save(update_fields=['reference_number', 'updated_at'])
        log_audit_event(
            request=request,
            user=request.user,
            action='INVOICE_REFERENCE_UPDATED',
            resource_type='Invoice',
            resource_id=invoice.invoice_number,
            details={'reference_number': invoice.reference_number},
        )
        messages.success(request, f'Invoice #{invoice.invoice_number} reference updated.')
        return redirect('invoice_preview', pk=invoice.pk)


@method_decorator(xframe_options_sameorigin, name='dispatch')
class ReceiptPDFDownloadView(PermissionRequiredMixin, View):
    permission_required = 'receipts.download'

    def get(self, request, pk):
        rcp = get_object_or_404(
            PaymentReceipt.objects.select_related('customer', 'invoice').prefetch_related(
                'allocations__invoice'
            ),
            pk=pk
        )
        pdf_bytes = generate_receipt_pdf(rcp)
        if not pdf_bytes:
            logger.error("PDF generation failed for receipt %s", rcp.receipt_number)
            return HttpResponseServerError('Unable to generate the receipt PDF.')
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{rcp.receipt_number}.pdf"'
        return response


@method_decorator(xframe_options_sameorigin, name='dispatch')
class QuotationPDFDownloadView(PermissionRequiredMixin, View):
    permission_required = 'quotations.download'

    def get(self, request, pk):
        quote = get_object_or_404(Quotation, pk=pk)
        pdf_bytes = generate_quotation_pdf(quote)
        if not pdf_bytes:
            logger.error("PDF generation failed for quotation %s", quote.quote_number)
            return HttpResponseServerError('Unable to generate the quotation PDF.')
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{quote.quote_number}.pdf"'
        return response


class CreateDirectInvoiceView(PermissionRequiredMixin, View):
    """
    Directly create a new Tax Invoice without requiring a pre-existing Quotation or Logistics Job.
    Supports dedicated full-page UI and multi-row line items with descriptions, quantities, and unit prices.
    """
    permission_required = 'invoices.create'

    def get(self, request):
        from apps.customers.models import Customer
        from apps.accounts.models import CompanySettings

        customers = Customer.objects.filter(is_active=True).order_by('company_name')
        comp_settings = CompanySettings.get_settings()
        selected_customer_id = request.GET.get('customer_id', '')

        return render(request, 'billing/invoice_create.html', {
            'customers': customers,
            'selected_customer_id': selected_customer_id,
            'default_vat_rate': comp_settings.vat_rate,
            'active_tab': 'billing',
        })

    def post(self, request):
        from django.db import transaction
        from apps.customers.models import Customer
        from apps.accounts.models import CompanySettings

        customer_id = request.POST.get('customer_id') or request.POST.get('customer')
        customer = get_object_or_404(Customer, pk=customer_id)

        invoice_type = request.POST.get('invoice_type', Invoice.InvoiceType.FULL)
        if invoice_type not in Invoice.InvoiceType.values:
            invoice_type = Invoice.InvoiceType.FULL

        due_days = int(request.POST.get('due_days', 30))
        due_date = timezone.now().date() + timezone.timedelta(days=due_days)
        notes = request.POST.get('notes', 'Payment strictly according to agreed terms. Direct EFT into Menard Trading CC bank account.')

        # Get active company VAT rate or form input
        vat_rate_post = request.POST.get('vat_rate')
        if vat_rate_post is not None and str(vat_rate_post).strip() != '':
            try:
                settings_vat = Decimal(str(vat_rate_post).strip())
            except Exception:
                settings_vat = CompanySettings.get_settings().vat_rate
        else:
            settings_vat = CompanySettings.get_settings().vat_rate

        with transaction.atomic():
            inv = Invoice.objects.create(
                customer=customer,
                invoice_type=invoice_type,
                reference_number=request.POST.get('reference_number', '').strip(),
                due_date=due_date,
                vat_rate=settings_vat,
                notes=notes,
                status=Invoice.Status.ISSUED
            )

            descriptions = request.POST.getlist('descriptions[]') or request.POST.getlist('description')
            quantities = request.POST.getlist('quantities[]') or request.POST.getlist('quantity')
            unit_prices = request.POST.getlist('unit_prices[]') or request.POST.getlist('unit_price')

            items_created = 0
            if descriptions:
                for idx, desc in enumerate(descriptions):
                    desc_str = str(desc).strip()
                    if not desc_str:
                        continue
                    qty_raw = quantities[idx] if idx < len(quantities) else '1.00'
                    price_raw = unit_prices[idx] if idx < len(unit_prices) else '0.00'
                    try:
                        qty = Decimal(str(qty_raw).strip() or '1.00')
                    except Exception:
                        qty = Decimal('1.00')
                    try:
                        price = Decimal(str(price_raw).strip() or '0.00')
                    except Exception:
                        price = Decimal('0.00')

                    InvoiceLineItem.objects.create(
                        invoice=inv,
                        description=desc_str,
                        quantity=qty,
                        unit_price=price
                    )
                    items_created += 1

            if items_created == 0:
                InvoiceLineItem.objects.create(
                    invoice=inv,
                    description=request.POST.get('description', 'Direct Supply & Logistics Service') or 'Direct Supply & Logistics Service',
                    quantity=Decimal(request.POST.get('quantity', '1.00') or '1.00'),
                    unit_price=Decimal(request.POST.get('unit_price', '0.00') or '0.00')
                )

            inv.recalculate_totals()
            apply_customer_credit(customer.pk)
            pdf_bytes = generate_invoice_pdf(inv)

            log_audit_event(
                request=request,
                user=request.user,
                action='DIRECT_INVOICE_CREATED',
                resource_type='Invoice',
                resource_id=inv.invoice_number,
                details={'customer': customer.company_name, 'total_amount': str(inv.total_amount), 'items': items_created},
                result='SUCCESS'
            )

            # Send email to customer if requested
            invoice_email_result = None
            if request.POST.get('send_email') == '1' and inv.customer.email:
                invoice_email_result = send_departmental_email(
                    department='invoicing',
                    recipient_list=[inv.customer.email],
                    subject=f"Tax Invoice #{inv.invoice_number} – Menard Trading CC",
                    template_name='emails/invoice_sent.html',
                    context={'invoice': inv},
                    attachments=[(f"{inv.invoice_number}.pdf", pdf_bytes, 'application/pdf')]
                )

        from menard_core.formatters import format_money
        if invoice_email_result and not invoice_email_result[0]:
            messages.error(request, f"Created Tax Invoice #{inv.invoice_number}, but email delivery failed: {invoice_email_result[1]}")
        else:
            messages.success(request, f"Created Tax Invoice #{inv.invoice_number} for {customer.company_name} (Total: {format_money(inv.total_amount, 'N$')}).")
        return redirect('invoice_preview', pk=inv.id)


class RecalculateInvoiceBalancesActionView(PermissionRequiredMixin, View):
    """
    Staff action to audit and recalculate all invoice balances, line items, and payment receipts.
    """
    permission_required = 'invoices.view'

    def post(self, request):
        invoices = Invoice.objects.all()
        fixed_count = 0
        for inv in invoices:
            old_bal = inv.balance_due
            old_paid = inv.amount_paid
            old_status = inv.status
            inv.recalculate_totals()
            inv.refresh_from_db()
            if inv.balance_due != old_bal or inv.amount_paid != old_paid or inv.status != old_status:
                fixed_count += 1

        messages.success(
            request,
            f"Successfully audited {invoices.count()} invoice(s). {fixed_count} discrepancy/discrepancies synchronized."
        )
        return redirect(request.META.get('HTTP_REFERER', 'billing_list'))


