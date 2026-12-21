import re
import logging
from decimal import Decimal
from django.shortcuts import render, get_object_or_404, redirect
from django.http import HttpResponse, HttpResponseServerError, JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.contrib import messages
from apps.accounts.permissions import PermissionRequiredMixin
from apps.quotes.models import Quotation
from apps.logistics.models import LogisticsJob
from apps.billing.models import Invoice, InvoiceLineItem
from apps.billing.pdf_services import generate_quotation_pdf, generate_invoice_pdf
from apps.billing.payment_services import apply_customer_credit
from menard_core.brevo_email import send_departmental_email

logger = logging.getLogger(__name__)


def normalize_quotation_payment_schedule(percentages, descriptions):
    """Validate and normalize a quotation payment schedule."""
    if not percentages:
        return [{'percentage': '100.00', 'description': 'Full payment'}]
    schedule = []
    for index, percentage_raw in enumerate(percentages):
        description = str(descriptions[index] if index < len(descriptions) else '').strip()
        try:
            percentage = Decimal(str(percentage_raw).strip())
        except Exception:
            return None
        if percentage <= 0 or percentage > 100 or not description:
            return None
        schedule.append({
            'percentage': str(percentage.quantize(Decimal('0.01'))),
            'description': description[:180],
        })
    if not schedule or len(schedule) > 20:
        return None
    total = sum((Decimal(row['percentage']) for row in schedule), Decimal('0.00'))
    if abs(total - Decimal('100.00')) > Decimal('0.01'):
        return None
    return schedule


def get_quotation_payment_schedule(quote):
    schedule = quote.payment_schedule if isinstance(quote.payment_schedule, list) else []
    normalized = []
    for index, row in enumerate(schedule):
        if not isinstance(row, dict):
            continue
        try:
            percentage = Decimal(str(row.get('percentage', '0')))
        except Exception:
            continue
        description = str(row.get('description', '')).strip()
        if percentage <= 0 or percentage > 100 or not description:
            continue
        normalized.append({'percentage': str(percentage.quantize(Decimal('0.01'))), 'description': description[:180]})
    if normalized and sum((Decimal(row['percentage']) for row in normalized), Decimal('0.00')) == Decimal('100.00'):
        return normalized
    return [{'percentage': '100.00', 'description': 'Full payment'}]


def allocate_quotation_schedule_amount(total, schedule):
    remaining = total.quantize(Decimal('0.01'))
    allocations = []
    for index, row in enumerate(schedule):
        if index == len(schedule) - 1:
            amount = remaining
        else:
            amount = (total * Decimal(row['percentage']) / Decimal('100.00')).quantize(Decimal('0.01'))
        allocations.append(amount)
        remaining = (remaining - amount).quantize(Decimal('0.01'))
    return allocations


class CustomerQuotePortalView(View):
    """
    Public customer-facing portal to view and review a quotation via a secure token.
    """
    def get(self, request, token):
        quote = get_object_or_404(Quotation, approval_token=token)
        return render(request, 'portal/quote_view.html', {
            'quote': quote,
            'active_tab': 'quotes'
        })


@method_decorator(xframe_options_sameorigin, name='dispatch')
class CustomerQuotePDFView(View):
    def get(self, request, token):
        quote = get_object_or_404(Quotation, approval_token=token)
        pdf_bytes = generate_quotation_pdf(quote)
        if not pdf_bytes:
            logger.error("PDF generation failed for customer quote portal %s", quote.quote_number)
            return HttpResponseServerError('Unable to generate the quotation PDF.')

        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{quote.quote_number}.pdf"'
        return response



class CustomerApproveQuoteView(View):
    """
    1-Click Quote Approval by the Customer.
    Atomic & Idempotent: Automatically creates a LogisticsJob and initiates the first-stage invoice.
    Protected against concurrent double-clicks and race conditions via select_for_update.
    """
    def post(self, request, token):
        from django.db import transaction
        with transaction.atomic():
            quote = Quotation.objects.select_for_update().filter(approval_token=token).first()
            if not quote:
                return render(request, '404.html', status=404)
            
            if quote.status == Quotation.Status.APPROVED:
                messages.info(request, "This quotation has already been approved.")
                return redirect('quote_portal', token=token)

            quote.status = Quotation.Status.APPROVED
            quote.approved_at = timezone.now()
            quote.save(update_fields=['status', 'approved_at'])

            # 1. Automatically create Logistics Job
            po = quote.purchase_order
            job = LogisticsJob.objects.create(
                quote=quote,
                customer=quote.customer,
                status=LogisticsJob.Status.BOOKED,
                pickup_address=po.pickup_location if po else quote.customer.physical_address,
                delivery_address=po.delivery_location if po else 'As specified',
                cargo_summary=po.cargo_description if po else 'General Freight',
                weight_tons=po.weight_tons if po else None,
                scheduled_date=timezone.now().date(),
                notes=f"Auto-generated from approved Quote #{quote.quote_number} (PO #{po.po_number if po else 'N/A'})"
            )

            # 2. Generate every invoice installment from the schedule stored on this quotation.
            schedule = get_quotation_payment_schedule(quote)
            subtotal_allocations = allocate_quotation_schedule_amount(quote.subtotal, schedule)
            due_date = timezone.now().date() + timezone.timedelta(days=7)
            created_invoices = []
            invoice_email_failed = None

            for index, row in enumerate(schedule):
                percentage = Decimal(row['percentage'])
                subtotal = subtotal_allocations[index]
                if subtotal <= 0:
                    continue

                invoice_type = Invoice.InvoiceType.FULL
                if len(schedule) > 1:
                    invoice_type = (
                        Invoice.InvoiceType.PARTIAL_DEPOSIT
                        if index == 0
                        else Invoice.InvoiceType.PARTIAL_BALANCE
                    )

                inv = Invoice.objects.create(
                    job=job,
                    quote=quote,
                    customer=quote.customer,
                    invoice_type=invoice_type,
                    status=Invoice.Status.ISSUED,
                    due_date=due_date,
                    notes=f"Installment {index + 1} of {len(schedule)}: {percentage}% - {row['description']}",
                )
                InvoiceLineItem.objects.create(
                    invoice=inv,
                    description=f"{row['description']} - {percentage}% of Quotation #{quote.quote_number}",
                    quantity=Decimal('1.00'),
                    unit_price=subtotal,
                )
                inv.recalculate_totals()
                apply_customer_credit(quote.customer_id)
                created_invoices.append(inv)

                invoice_pdf_bytes = generate_invoice_pdf(inv)
                if quote.customer.email:
                    invoice_email_result = send_departmental_email(
                        department='invoicing',
                        recipient_list=[quote.customer.email],
                        subject=f"Tax Invoice #{inv.invoice_number} – Menard Trading CC",
                        template_name='emails/invoice_sent.html',
                        context={'invoice': inv},
                        attachments=[(f"{inv.invoice_number}.pdf", invoice_pdf_bytes, 'application/pdf')]
                    )
                    if not invoice_email_result[0]:
                        invoice_email_failed = invoice_email_result[1]

            if invoice_email_failed:
                messages.error(request, f"Quotation approved and Job #{job.job_number} created, but one or more invoice emails failed: {invoice_email_failed}")
            else:
                count_text = f"{len(created_invoices)} invoice(s)" if len(created_invoices) != 1 else "invoice"
                messages.success(request, f"Quotation #{quote.quote_number} approved! Job #{job.job_number} and {count_text} created.")
            return redirect('quote_portal', token=token)


class SendQuoteEmailView(PermissionRequiredMixin, View):
    """
    Staff action: Sends quotation PDF with interactive 1-click approval link to customer via Brevo.
    """
    permission_required = 'quotations.send'

    def post(self, request, pk):
        quote = get_object_or_404(Quotation, pk=pk)
        recipient_email = request.POST.get('recipient_email', '').strip() or (quote.customer.email if quote.customer else '')

        if not recipient_email or '@' not in recipient_email:
            messages.error(request, "Unable to send quotation: Please provide a valid recipient email address.")
            return redirect(request.META.get('HTTP_REFERER', 'quotes_list'))

        # Ensure totals and PDF exist
        quote.recalculate_totals()
        pdf_bytes = generate_quotation_pdf(quote)

        if not pdf_bytes or len(pdf_bytes) < 100 or not pdf_bytes.startswith(b'%PDF-'):
            logger.error(f"[QUOTE EMAIL] PDF generation failed or produced invalid PDF for Quotation #{quote.quote_number}")
            messages.error(request, "Unable to send quotation: The quotation document could not be prepared. Please try again.")
            return redirect(request.META.get('HTTP_REFERER', 'quotes_list'))

        approval_url = request.build_absolute_uri(f"/portal/quotes/{quote.approval_token}/")
        custom_subject = request.POST.get('subject', '').strip() or f"Quotation #{quote.quote_number} – Menard Trading CC"
        custom_message = request.POST.get('message', '').strip()

        success, msg = send_departmental_email(
            department='quotes',
            recipient_list=[recipient_email],
            subject=custom_subject,
            template_name='emails/quote_sent.html',
            context={
                'quote': quote,
                'approval_url': approval_url,
                'custom_message': custom_message
            },
            attachments=[(f"{quote.quote_number}.pdf", pdf_bytes, 'application/pdf')]
        )

        if success:
            quote.status = Quotation.Status.SENT
            quote.sent_at = timezone.now()
            quote.save(update_fields=['status', 'sent_at'])
            messages.success(request, f"Quotation sent successfully: {quote.quote_number} has been sent to {recipient_email}.")
        else:
            logger.error(f"[QUOTE EMAIL] Delivery failed for Quotation #{quote.quote_number} to {recipient_email}: {msg}")
            messages.error(request, f"Unable to send quotation: The document could not be delivered to {recipient_email}. Please verify the address and try again.")

        return redirect(request.META.get('HTTP_REFERER', 'quotes_list'))


class CreateQuotationView(PermissionRequiredMixin, View):
    """
    Manually create a real quotation for a customer with custom line items.
    """
    permission_required = 'quotations.create'

    def get(self, request):
        from apps.customers.models import Customer, PaymentTermOption
        from apps.accounts.models import CompanySettings
        customers = list(Customer.objects.all().order_by('company_name'))
        payment_terms = list(PaymentTermOption.get_all_terms())
        branding_vat = CompanySettings.get_settings().vat_rate or Decimal('0.00')

        return render(request, 'quotes/quote_create.html', {
            'active_tab': 'quotes',
            'customers': customers,
            'payment_terms': payment_terms,
            'default_vat_rate': branding_vat,
        })

    def post(self, request):
        from django.db import transaction
        from apps.customers.models import Customer, PaymentTermOption
        from apps.quotes.models import QuoteLineItem
        from decimal import Decimal

        customer_id = request.POST.get('customer_id') or request.POST.get('customer')
        customer = get_object_or_404(Customer, pk=customer_id)
        
        notes = request.POST.get('notes', 'Standard freight transport terms apply.')
        from apps.accounts.models import CompanySettings
        vat_rate_post = request.POST.get('vat_rate')
        if vat_rate_post is not None and str(vat_rate_post).strip() != '':
            try:
                vat_rate = Decimal(str(vat_rate_post).strip())
            except Exception:
                vat_rate = CompanySettings.get_settings().vat_rate
        else:
            vat_rate = CompanySettings.get_settings().vat_rate

        valid_days = int(request.POST.get('validity_days') or request.POST.get('valid_days') or 14)
        payment_schedule = normalize_quotation_payment_schedule(
            request.POST.getlist('payment_percentages[]'),
            request.POST.getlist('payment_descriptions[]'),
        )
        if not payment_schedule:
            messages.error(request, 'Payment percentages must total 100% and every milestone needs a description.')
            return redirect(request.META.get('HTTP_REFERER', 'create_quotation'))

        with transaction.atomic():
            quote = Quotation.objects.create(
                customer=customer,
                reference_number=request.POST.get('reference_number', '').strip(),
                valid_until=timezone.now().date() + timezone.timedelta(days=valid_days),
                notes=notes,
                vat_rate=vat_rate,
                status=Quotation.Status.DRAFT,
                payment_schedule=payment_schedule,
                payment_terms_snapshot=' | '.join(
                    f"{row['percentage'].rstrip('0').rstrip('.')}% - {row['description']}"
                    for row in payment_schedule
                ),
            )

            descriptions = request.POST.getlist('descriptions[]') or request.POST.getlist('description')
            quantities = request.POST.getlist('quantities[]') or request.POST.getlist('quantity')
            unit_prices = request.POST.getlist('unit_prices[]') or request.POST.getlist('unit_price')
            item_types = request.POST.getlist('item_types[]') or request.POST.getlist('item_type')

            items_created = 0
            if descriptions:
                for idx, desc in enumerate(descriptions):
                    desc_str = str(desc).strip()
                    if not desc_str:
                        continue
                    qty_raw = quantities[idx] if idx < len(quantities) else '1.00'
                    price_raw = unit_prices[idx] if idx < len(unit_prices) else '0.00'
                    itype = item_types[idx] if idx < len(item_types) else QuoteLineItem.ItemType.OTHER
                    try:
                        qty = Decimal(str(qty_raw).strip() or '1.00')
                    except Exception:
                        qty = Decimal('1.00')
                    try:
                        price = Decimal(str(price_raw).strip() or '0.00')
                    except Exception:
                        price = Decimal('0.00')

                    QuoteLineItem.objects.create(
                        quote=quote,
                        description=desc_str,
                        quantity=qty,
                        unit_price=price,
                        item_type=itype if itype in QuoteLineItem.ItemType.values else QuoteLineItem.ItemType.OTHER
                    )
                    items_created += 1

            if items_created == 0:
                QuoteLineItem.objects.create(
                    quote=quote,
                    description=request.POST.get('description', 'General Supply & Logistics Service') or 'General Supply & Logistics Service',
                    quantity=Decimal(request.POST.get('quantity', '1.00') or '1.00'),
                    unit_price=Decimal(request.POST.get('unit_price', '0.00') or '0.00'),
                    item_type=QuoteLineItem.ItemType.OTHER
                )

            quote.recalculate_totals()
            generate_quotation_pdf(quote)

        from menard_core.formatters import format_money
        messages.success(request, f"Created Quotation #{quote.quote_number} for {customer.company_name} (Total: {format_money(quote.total_amount, 'N$')}).")
        return redirect('quote_preview', pk=quote.id)


class QuotationPreviewView(PermissionRequiredMixin, View):
    permission_required = 'quotations.view'

    def get(self, request, pk):
        quote = get_object_or_404(Quotation, pk=pk)
        return render(request, 'documents/quotation_preview.html', {
            'quote': quote,
            'active_tab': 'quotes'
        })


class QuotationDataAPIView(PermissionRequiredMixin, View):
    """
    Returns full JSON representation of a quotation and its line items for interactive edit modals.
    """
    permission_required = ('quotes.view', 'quotations.view')

    def get(self, request, pk):
        quote = get_object_or_404(Quotation, pk=pk)
        items = []
        for item in quote.line_items.all():
            items.append({
                'id': item.id,
                'description': item.description,
                'quantity': str(item.quantity),
                'unit_price': str(item.unit_price),
                'total_price': str(item.total_price),
                'item_type': item.item_type,
            })
        return JsonResponse({
            'success': True,
            'id': quote.id,
            'quote_number': quote.quote_number,
            'reference_number': quote.reference_number or (quote.purchase_order.po_number if quote.purchase_order else ''),
            'customer_id': quote.customer_id,
            'customer_name': quote.customer.company_name,
            'customer_email': quote.customer.email,
            'customer_phone': quote.customer.phone or '',
            'status': quote.status,
            'status_display': quote.get_status_display(),
            'valid_until': quote.valid_until.strftime('%Y-%m-%d') if quote.valid_until else '',
            'notes': quote.notes or '',
            'subtotal': str(quote.subtotal),
            'vat_rate': str(quote.vat_rate),
            'vat_amount': str(quote.vat_amount),
            'total_amount': str(quote.total_amount),
            'payment_schedule': get_quotation_payment_schedule(quote),
            'items': items,
        })


class UpdateQuotationView(PermissionRequiredMixin, View):
    """
    Updates an existing quotation: customer, validity, status, notes, and dynamic line items.
    Recalculates subtotals, VAT, and regenerates the branded PDF.
    """
    permission_required = ('quotes.create', 'quotations.create')

    def get(self, request, pk):
        quote = get_object_or_404(Quotation, pk=pk)
        from apps.customers.models import Customer, PaymentTermOption
        import json

        customers = list(Customer.objects.all().order_by('company_name'))
        payment_terms = list(PaymentTermOption.get_all_terms())
        
        items_data = [
            {
                'id': item.id,
                'description': item.description,
                'quantity': str(item.quantity),
                'unit_price': str(item.unit_price),
                'total_price': str(item.total_price),
                'item_type': item.item_type,
            }
            for item in quote.line_items.all()
        ]

        return render(request, 'quotes/quote_edit.html', {
            'active_tab': 'quotes',
            'quote': quote,
            'customers': customers,
            'payment_terms': payment_terms,
            'items_json': json.dumps(items_data),
            'payment_schedule_json': json.dumps(get_quotation_payment_schedule(quote)),
        })

    def post(self, request, pk):
        from django.db import transaction
        from apps.customers.models import Customer
        from apps.quotes.models import QuoteLineItem
        from apps.accounts.audit import log_audit_event
        from decimal import Decimal
        import datetime

        with transaction.atomic():
            quote = Quotation.objects.select_for_update().filter(pk=pk).first()
            if not quote:
                return render(request, '404.html', status=404)

            customer_id = request.POST.get('customer_id') or request.POST.get('customer')
            if customer_id:
                customer = get_object_or_404(Customer, pk=customer_id)
                quote.customer = customer

            if 'notes' in request.POST:
                quote.notes = request.POST.get('notes', '')

            if 'reference_number' in request.POST:
                quote.reference_number = request.POST.get('reference_number', '').strip()

            if request.POST.get('valid_until'):
                try:
                    quote.valid_until = datetime.datetime.strptime(request.POST.get('valid_until'), '%Y-%m-%d').date()
                except Exception:
                    pass
            elif request.POST.get('validity_days') or request.POST.get('valid_days'):
                valid_days = int(request.POST.get('validity_days') or request.POST.get('valid_days') or 14)
                quote.valid_until = timezone.now().date() + timezone.timedelta(days=valid_days)

            payment_schedule = normalize_quotation_payment_schedule(
                request.POST.getlist('payment_percentages[]'),
                request.POST.getlist('payment_descriptions[]'),
            )
            if not payment_schedule:
                messages.error(request, 'Payment percentages must total 100% and every milestone needs a description.')
                return redirect(request.META.get('HTTP_REFERER', 'quotes_list'))
            quote.payment_schedule = payment_schedule
            quote.payment_terms_snapshot = ' | '.join(
                f"{row['percentage'].rstrip('0').rstrip('.')}% - {row['description']}"
                for row in payment_schedule
            )

            new_status = request.POST.get('status')
            if new_status and new_status in Quotation.Status.values:
                quote.status = new_status

            vat_rate_post = request.POST.get('vat_rate')
            if vat_rate_post is not None and str(vat_rate_post).strip() != '':
                try:
                    quote.vat_rate = Decimal(str(vat_rate_post).strip())
                except Exception:
                    pass

            quote.save()

            # Update Line Items if provided
            descriptions = request.POST.getlist('descriptions[]') or request.POST.getlist('description')
            quantities = request.POST.getlist('quantities[]') or request.POST.getlist('quantity')
            unit_prices = request.POST.getlist('unit_prices[]') or request.POST.getlist('unit_price')
            item_types = request.POST.getlist('item_types[]') or request.POST.getlist('item_type')

            if descriptions:
                quote.line_items.all().delete()
                items_created = 0
                for idx, desc in enumerate(descriptions):
                    desc_str = str(desc).strip()
                    if not desc_str:
                        continue
                    qty_raw = quantities[idx] if idx < len(quantities) else '1.00'
                    price_raw = unit_prices[idx] if idx < len(unit_prices) else '0.00'
                    itype = item_types[idx] if idx < len(item_types) else QuoteLineItem.ItemType.OTHER
                    try:
                        qty = Decimal(str(qty_raw).strip() or '1.00')
                    except Exception:
                        qty = Decimal('1.00')
                    try:
                        price = Decimal(str(price_raw).strip() or '0.00')
                    except Exception:
                        price = Decimal('0.00')

                    QuoteLineItem.objects.create(
                        quote=quote,
                        description=desc_str,
                        quantity=qty,
                        unit_price=price,
                        item_type=itype if itype in QuoteLineItem.ItemType.values else QuoteLineItem.ItemType.OTHER
                    )
                    items_created += 1

            quote.recalculate_totals()
            generate_quotation_pdf(quote)

            log_audit_event(
                request=request,
                user=request.user,
                action='QUOTATION_UPDATED',
                resource_type='Quotation',
                resource_id=quote.quote_number,
                details={'customer': quote.customer.company_name, 'total_amount': str(quote.total_amount)},
                result='SUCCESS'
            )

        from menard_core.formatters import format_money
        messages.success(request, f"Quotation #{quote.quote_number} updated successfully (Total: {format_money(quote.total_amount, 'N$')}).")
        
        redirect_to = request.POST.get('next') or request.META.get('HTTP_REFERER') or 'quotes_list'
        if 'preview' in str(redirect_to):
            return redirect('quote_preview', pk=quote.id)
        return redirect('quotes_list')


class DeleteQuotationView(PermissionRequiredMixin, View):
    """
    Permanently deletes a quotation record and its line items.
    Prevents deletion if linked to an active logistics job.
    """
    permission_required = ('quotes.delete', 'quotations.delete', 'quotes.create')

    def post(self, request, pk):
        quote = get_object_or_404(Quotation, pk=pk)
        from apps.accounts.audit import log_audit_event
        
        if quote.jobs.exists():
            messages.error(request, f"Cannot delete Quotation #{quote.quote_number} because it is linked to an active Logistics Job.")
            return redirect('quotes_list')

        if quote.invoices.exists():
            messages.error(request, f"Cannot delete Quotation #{quote.quote_number} because it has associated Invoices.")
            return redirect('quotes_list')

        quote_num = quote.quote_number
        cust_name = quote.customer.company_name

        quote.delete()

        log_audit_event(
            request=request,
            user=request.user,
            action='QUOTATION_DELETED',
            resource_type='Quotation',
            resource_id=quote_num,
            details={'customer': cust_name},
            result='SUCCESS'
        )

        messages.success(request, f"Quotation #{quote_num} for {cust_name} has been permanently deleted.")
        return redirect('quotes_list')


