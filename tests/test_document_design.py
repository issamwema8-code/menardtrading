from decimal import Decimal
from io import BytesIO
from django.test import TestCase, Client
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.utils import timezone
from unittest.mock import patch
import datetime
from pypdf import PdfReader
import pdfplumber

from apps.customers.models import Customer
from apps.orders.models import PurchaseOrder, OrderCommunication
from apps.quotes.models import Quotation, QuoteLineItem
from apps.logistics.models import LogisticsJob
from apps.billing.models import Invoice, InvoiceLineItem, PaymentReceipt
from apps.billing.pdf_services import (
    generate_invoice_pdf,
    generate_quotation_pdf,
    generate_receipt_pdf,
    render_html_to_pdf_bytes
)

User = get_user_model()


class DocumentDesignSystemTestCase(TestCase):
    def setUp(self):
        self.client = Client()
        self.user = User.objects.create_superuser(
            username='admin_doc_test',
            email='admin@menardtrading.com',
            password='Password123!'
        )
        self.client.force_login(self.user)

        # Create sample customer
        self.customer = Customer.objects.create(
            company_name='Kalahari Trans-Logistics Ltd',
            contact_name='Johannes Amupolo',
            email='accounts@kalaharitrans.na',
            phone='+264 81 987 6543',
            vat_number='NA-99887766-V01',
            physical_address='Plot 44, Northern Industrial Area, Windhoek, Namibia',
            billing_address='PO Box 1029, Windhoek, Namibia',
            payment_terms='50% Deposit / 50% on POD'
        )

        # Create sample quotation
        self.quote = Quotation.objects.create(
            customer=self.customer,
            quote_number='QT-2026-TEST01',
            subtotal=Decimal('20000.00'),
            vat_rate=Decimal('15.00'),
            vat_amount=Decimal('3000.00'),
            total_amount=Decimal('23000.00'),
            valid_until=timezone.now().date() + datetime.timedelta(days=14),
            status='SENT',
            notes='Special escort required through B1 highway route.'
        )
        QuoteLineItem.objects.create(
            quote=self.quote,
            item_type='FREIGHT',
            description='Heavy Machinery Transport Windhoek to Walvis Bay Port',
            quantity=Decimal('1.00'),
            unit_price=Decimal('16000.00'),
            total_price=Decimal('16000.00')
        )
        QuoteLineItem.objects.create(
            quote=self.quote,
            item_type='FUEL_SURCHARGE',
            description='Cross-country fuel surcharge & port transit permit',
            quantity=Decimal('1.00'),
            unit_price=Decimal('4000.00'),
            total_price=Decimal('4000.00')
        )

        # Create sample job
        self.job = LogisticsJob.objects.create(
            job_number='JOB-2026-TEST01',
            quote=self.quote,
            customer=self.customer,
            status='DISPATCHED',
            vehicle_registration='N 8899 WB',
            driver_name='Kavango Shikongo',
            driver_phone='+264 81 223 3445'
        )

        # Create sample invoice
        self.invoice = Invoice.objects.create(
            customer=self.customer,
            job=self.job,
            invoice_number='INV-2026-TEST01',
            invoice_type='PARTIAL_DEPOSIT',
            subtotal=Decimal('10000.00'),
            vat_amount=Decimal('1500.00'),
            total_amount=Decimal('11500.00'),
            amount_paid=Decimal('5000.00'),
            balance_due=Decimal('6500.00'),
            status='PARTIALLY_PAID',
            due_date=timezone.now().date() + datetime.timedelta(days=7),
            notes='50% mobilization deposit before dispatch.'
        )
        InvoiceLineItem.objects.create(
            invoice=self.invoice,
            description='50% Initial Mobilization Deposit for Heavy Freight (Job #JOB-2026-TEST01)',
            quantity=Decimal('1.00'),
            unit_price=Decimal('10000.00'),
            total_price=Decimal('10000.00')
        )

        # Create sample payment receipt
        self.receipt = PaymentReceipt.objects.create(
            customer=self.customer,
            invoice=self.invoice,
            receipt_number='RCP-2026-TEST01',
            amount_paid=Decimal('5000.00'),
            payment_method='EFT_BANK_TRANSFER',
            transaction_reference='FNB-EFT-9928172',
            payment_date=timezone.now()
        )

        self.po = PurchaseOrder.objects.create(
            po_number='PO-2026-TEST01',
            direction=PurchaseOrder.Direction.OUTGOING,
            customer=self.customer,
            supplier=self.customer,
            issue_date=timezone.now().date(),
            quantity=Decimal('1.00'),
            unit_price=Decimal('2500.00'),
            total_amount=Decimal('2500.00'),
            currency='NAD',
            payment_terms='As agreed',
            notes='Supplier service confirmation.',
            recipient_email='supplier@example.com',
            load_reference='LOAD-PO-001',
            pickup_location='Windhoek',
            delivery_location='Walvis Bay',
            cargo_description='Representative freight service',
            status=PurchaseOrder.Status.DRAFT,
            source=PurchaseOrder.Source.MANUAL_UPLOAD,
            job=self.job
        )

    def test_invoice_preview_view(self):
        """Test the canonical Invoice preview view."""
        url = reverse('invoice_preview', kwargs={'pk': self.invoice.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'INV-2026-TEST01')
        pdf_url = reverse('invoice_pdf_download', kwargs={'pk': self.invoice.id})
        self.assertContains(response, pdf_url)
        pdf_response = self.client.get(pdf_url)
        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(pdf_response['Content-Type'], 'application/pdf')
        self.assertEqual(pdf_response['X-Frame-Options'], 'SAMEORIGIN')
        pdf_text = '\n'.join(page.extract_text() or '' for page in PdfReader(BytesIO(pdf_response.content)).pages)
        self.assertIn('Kalahari Trans-Logistics Ltd', pdf_text)
        self.assertIn('MENARD TRADING CC', pdf_text)
        self.assertIn('ALWAYS ON TIME', pdf_text)
        self.assertContains(response, 'Print')
        self.assertContains(response, 'Download PDF')


    def test_invoice_pdf_download(self):
        """Test downloading the canonical Invoice PDF."""
        url = reverse('invoice_pdf_download', kwargs={'pk': self.invoice.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF-'))
        self.assertGreater(len(response.content), 1000)

    def test_quotation_preview_view(self):
        """Test the canonical Quotation preview view."""
        url = reverse('quote_preview', kwargs={'pk': self.quote.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'QT-2026-TEST01')
        pdf_url = reverse('quote_pdf_download', kwargs={'pk': self.quote.id})
        self.assertContains(response, pdf_url)

        preview_pdf = self.client.get(pdf_url)
        self.assertEqual(preview_pdf.status_code, 200)
        self.assertEqual(preview_pdf['Content-Type'], 'application/pdf')
        self.assertEqual(preview_pdf['X-Frame-Options'], 'SAMEORIGIN')
        preview_pages = PdfReader(BytesIO(preview_pdf.content)).pages
        self.assertIn('Heavy Machinery Transport', preview_pages[0].extract_text())

        download_pdf = self.client.get(pdf_url)
        download_pages = PdfReader(BytesIO(download_pdf.content)).pages
        self.assertEqual(len(preview_pages), len(download_pages))
        self.assertEqual(
            [page.extract_text() for page in preview_pages],
            [page.extract_text() for page in download_pages],
        )

    def test_quote_edit_serialized_state_is_escaped_in_html_attributes(self):
        response = self.client.get(reverse('update_quotation', kwargs={'pk': self.quote.pk}))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '&quot;description&quot;')
        self.assertContains(response, '&quot;percentage&quot;')

    def test_quotations_list_loads_with_payment_account_metrics(self):
        response = self.client.get(reverse('quotes_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.quote.quote_number)

    def test_quotation_pdf_download(self):
        """Test downloading the canonical Quotation PDF."""
        url = reverse('quote_pdf_download', kwargs={'pk': self.quote.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF-'))
        self.assertGreater(len(response.content), 1000)

    def _assert_quotation_footer_at_page_bottom(self, pdf_bytes):
        with pdfplumber.open(BytesIO(pdf_bytes)) as document:
            for page in document.pages[:-1]:
                self.assertNotIn(
                    'Developed by CoSMOS AI Labs',
                    page.extract_text() or '',
                    'The quotation footer should appear only on the final page.'
                )

            last_page = document.pages[-1]
            footer_text = last_page.extract_text() or ''
            footer_words = [
                word for word in last_page.extract_words()
                if word['text'] == 'Developed'
            ]
            self.assertIn('Developed by CoSMOS AI Labs', footer_text)
            self.assertTrue(footer_words, 'The branded footer should appear on the final page.')
            self.assertGreater(
                footer_words[0]['top'],
                last_page.height - 60,
                'The branded footer should be positioned at the bottom of the final page.'
            )

    def _assert_quotation_summary_near_page_bottom(self, pdf_bytes):
        with pdfplumber.open(BytesIO(pdf_bytes)) as document:
            last_page = document.pages[-1]
            terms_words = [
                word for word in last_page.extract_words()
                if word['text'] == 'TRANSPORT'
            ]
            self.assertTrue(terms_words, 'The quotation terms should appear on the final page.')
            self.assertGreater(
                terms_words[0]['top'],
                last_page.height - 250,
                'The terms and totals block should be positioned near the bottom of the final page.'
            )

    def test_single_page_quotation_footer_stays_at_page_bottom(self):
        pdf_bytes = generate_quotation_pdf(self.quote)
        reader = PdfReader(BytesIO(pdf_bytes))

        self.assertEqual(len(reader.pages), 1)
        self._assert_quotation_summary_near_page_bottom(pdf_bytes)
        self._assert_quotation_footer_at_page_bottom(pdf_bytes)

    def test_invoice_and_quotation_amount_values_stay_on_one_line(self):
        documents = [
            (generate_quotation_pdf(self.quote), '16,000.00'),
            (generate_invoice_pdf(self.invoice), '10,000.00'),
        ]
        for pdf_bytes, amount_text in documents:
            with pdfplumber.open(BytesIO(pdf_bytes)) as document:
                amount_on_one_line = any(
                    abs(currency['top'] - amount['top']) < 2
                    for page in document.pages
                    for currency in page.extract_words()
                    if currency['text'] == 'N$' and currency['x0'] > page.width * 0.7
                    for amount in page.extract_words()
                    if amount['text'] == amount_text and amount['x0'] > page.width * 0.7
                )
            self.assertTrue(
                amount_on_one_line,
                f'The amount {amount_text} should share a line with its currency marker.',
            )

    def test_long_quotation_pdf_keeps_totals_after_all_line_items(self):
        """Long quotations should paginate without drawing totals over the item table."""
        for index in range(30):
            QuoteLineItem.objects.create(
                quote=self.quote,
                item_type='FREIGHT',
                description=f'Long quotation line item {index + 1:02d}',
                quantity=Decimal('1.00'),
                unit_price=Decimal('100.00'),
                total_price=Decimal('100.00')
            )

        pdf_bytes = generate_quotation_pdf(self.quote)
        reader = PdfReader(BytesIO(pdf_bytes))
        page_text = [page.extract_text() or '' for page in reader.pages]

        self.assertGreater(len(reader.pages), 1)
        last_item_page = next(
            index for index, text in enumerate(page_text)
            if 'Long quotation line item 30' in text
        )
        totals_page = next(
            index for index, text in enumerate(page_text)
            if 'TRANSPORT TERMS & SCOPE' in text
        )
        self.assertGreaterEqual(totals_page, last_item_page)
        if totals_page == last_item_page:
            self.assertLess(
                page_text[totals_page].index('Long quotation line item 30'),
                page_text[totals_page].index('TRANSPORT TERMS & SCOPE')
            )

        self._assert_quotation_summary_near_page_bottom(pdf_bytes)
        self._assert_quotation_footer_at_page_bottom(pdf_bytes)

    def test_receipt_preview_view(self):
        """Test the canonical Payment Receipt preview view."""
        url = reverse('receipt_preview', kwargs={'pk': self.receipt.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'RCP-2026-TEST01')
        pdf_url = reverse('receipt_pdf_download', kwargs={'pk': self.receipt.id})
        self.assertContains(response, pdf_url)
        pdf_response = self.client.get(pdf_url)
        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(pdf_response['Content-Type'], 'application/pdf')
        self.assertEqual(pdf_response['X-Frame-Options'], 'SAMEORIGIN')
        pdf_text = '\n'.join(page.extract_text() or '' for page in PdfReader(BytesIO(pdf_response.content)).pages)
        self.assertIn('RECEIPT', pdf_text)
        self.assertIn('FNB-EFT-9928172', pdf_text)

    def test_receipt_pdf_download(self):
        """Test downloading the canonical Payment Receipt PDF."""
        url = reverse('receipt_pdf_download', kwargs={'pk': self.receipt.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/pdf')
        self.assertTrue(response.content.startswith(b'%PDF-'))
        self.assertGreater(len(response.content), 1000)

    def test_public_quote_portal(self):
        """Test the public client quote approval portal uses the shared canonical application shell."""
        # Test as unauthenticated customer
        anon_client = Client()
        url = reverse('quote_portal', kwargs={'token': self.quote.approval_token})
        response = anon_client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'QT-2026-TEST01')
        self.assertContains(response, 'Approve Quotation')
        self.assertContains(response, 'Client Quotation Portal')
        self.assertContains(response, 'Print')
        self.assertContains(response, 'Download PDF')
        portal_pdf_url = reverse('quote_portal_pdf', kwargs={'token': self.quote.approval_token})
        self.assertContains(response, portal_pdf_url)

        portal_pdf_response = anon_client.get(portal_pdf_url)
        self.assertEqual(portal_pdf_response.status_code, 200)
        self.assertEqual(portal_pdf_response['Content-Type'], 'application/pdf')
        self.assertEqual(portal_pdf_response['X-Frame-Options'], 'SAMEORIGIN')
        portal_pdf_text = '\n'.join(
            page.extract_text() or ''
            for page in PdfReader(BytesIO(portal_pdf_response.content)).pages
        )
        self.assertIn('MENARD TRADING CC', portal_pdf_text)
        self.assertIn('ALWAYS ON TIME', portal_pdf_text)

    def test_customer_statement_preview_and_download_use_pdf(self):
        query = {'start_date': '2026-01-01', 'end_date': '2026-12-31'}
        preview_url = reverse(
            'accounting:customer_statement_detail',
            kwargs={'customer_id': self.customer.pk},
        )
        preview_response = self.client.get(preview_url, query)
        self.assertEqual(preview_response.status_code, 200)

        pdf_url = reverse(
            'accounting:customer_statement_pdf',
            kwargs={'customer_id': self.customer.pk},
        )
        self.assertContains(preview_response, pdf_url)
        pdf_response = self.client.get(pdf_url, query)
        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(pdf_response['Content-Type'], 'application/pdf')
        self.assertEqual(pdf_response['X-Frame-Options'], 'SAMEORIGIN')
        self.assertTrue(pdf_response.content.startswith(b'%PDF-'))
        pdf_text = '\n'.join(page.extract_text() or '' for page in PdfReader(BytesIO(pdf_response.content)).pages)
        self.assertIn('CLIENT STATEMENT', pdf_text)
        self.assertIn(self.customer.company_name, pdf_text)

    def test_pdf_endpoints_report_generation_failures(self):
        routes = [
            (
                reverse('invoice_pdf_download', kwargs={'pk': self.invoice.pk}),
                'apps.billing.views.generate_invoice_pdf',
            ),
            (
                reverse('quote_pdf_download', kwargs={'pk': self.quote.pk}),
                'apps.billing.views.generate_quotation_pdf',
            ),
            (
                reverse('receipt_pdf_download', kwargs={'pk': self.receipt.pk}),
                'apps.billing.views.generate_receipt_pdf',
            ),
            (
                reverse('purchase_order_pdf_download', kwargs={'pk': self.po.pk}),
                'apps.orders.views.generate_outgoing_po_pdf',
            ),
            (
                reverse('quote_portal_pdf', kwargs={'token': self.quote.approval_token}),
                'apps.quotes.views.generate_quotation_pdf',
            ),
            (
                reverse('accounting:customer_statement_pdf', kwargs={'customer_id': self.customer.pk}),
                'apps.accounting.views.render_html_to_pdf_bytes',
            ),
        ]
        for url, renderer_path in routes:
            with patch(renderer_path, return_value=None):
                response = self.client.get(url)
            self.assertEqual(response.status_code, 500, url)

    def test_direct_pdf_render_services(self):
        """Test direct PDF rendering functions in pdf_services.py."""
        invoice_pdf = generate_invoice_pdf(self.invoice)
        self.assertTrue(invoice_pdf.startswith(b'%PDF-'))

        quote_pdf = generate_quotation_pdf(self.quote)
        self.assertTrue(quote_pdf.startswith(b'%PDF-'))

        receipt_pdf = generate_receipt_pdf(self.receipt)
        self.assertTrue(receipt_pdf.startswith(b'%PDF-'))

    def test_generated_pdfs_include_cosmos_ai_labs_footer_attribution(self):
        """Ensure the required footer attribution is present in the document templates used for PDFs."""
        branding = {
            'company_name': 'MENARD TRADING CC',
            'brand_name': 'MENARD TRADING CC',
            'tagline': 'ALWAYS ON TIME',
            'company_address': 'P O BOX 497-19001, RUNDU - NAMIBIA',
            'support_email': 'support@menardtrading.com',
            'phone': '+264 81 445 5188',
            'accounts_email': 'accounts@menardtrading.com',
            'quotes_email': 'quotes@menardtrading.com',
            'orders_email': 'orders@menardtrading.com',
            'bank_details': {}
        }

        templates = [
            ('pdfs/invoice_pdf.html', {'branding': branding, 'company': branding, 'invoice': self.invoice}),
            ('pdfs/receipt_pdf.html', {'branding': branding, 'company': branding, 'receipt': self.receipt}),
            ('pdfs/outgoing_purchase_order.html', {'branding': branding, 'company': branding, 'po': self.po}),
            ('accounting/statement_pdf.html', {
                'branding': branding,
                'company': branding,
                'customer': self.customer,
                'statement': {
                    'opening_balance': Decimal('0.00'),
                    'total_invoiced': Decimal('0.00'),
                    'total_paid': Decimal('0.00'),
                    'closing_balance': Decimal('0.00'),
                    'start_date': timezone.now().date(),
                    'end_date': timezone.now().date(),
                    'transactions': []
                }
            }),
        ]

        for template_name, context in templates:
            html = render_to_string(template_name, context)
            self.assertIn('Developed by CoSMOS AI Labs', html)

    def test_create_custom_multi_item_quotation(self):
        """Test creating a new standalone quotation with multiple line items."""
        url = reverse('create_quotation')
        data = {
            'customer': self.customer.id,
            'descriptions[]': ['Aluminium Double Doors (Custom)', 'Tinted Glass Windows 1200x900', 'Delivery & Installation'],
            'quantities[]': ['2.00', '6.00', '1.00'],
            'unit_prices[]': ['4500.00', '1200.00', '2500.00'],
            'validity_days': '21',
            'notes': 'Fabrication timeline 5 working days upon deposit.'
        }
        response = self.client.post(url, data, follow=True)
        self.assertEqual(response.status_code, 200)

        # Retrieve created quote
        quote = Quotation.objects.filter(customer=self.customer, notes__icontains='Fabrication timeline').latest('created_at')
        self.assertIsNone(quote.purchase_order)
        self.assertEqual(quote.line_items.count(), 3)
        # Expected subtotal: (2 * 4500) + (6 * 1200) + (1 * 2500) = 9000 + 7200 + 2500 = 18700
        self.assertEqual(quote.subtotal, Decimal('18700.00'))
        # Default VAT 0% of 18700 = 0.00, Total = 18700.00
        self.assertEqual(quote.vat_amount, Decimal('0.00'))
        self.assertEqual(quote.total_amount, Decimal('18700.00'))

    def test_create_direct_multi_item_invoice(self):
        """Test creating a direct standalone invoice with multiple line items without requiring a quote."""
        url = reverse('create_invoice')
        data = {
            'customer': self.customer.id,
            'invoice_type': 'FULL',
            'payment_terms': 'Immediate EFT / Cash',
            'descriptions[]': ['Heavy Duty Steel Security Gate', 'Padlocks & Anchor Bolts'],
            'quantities[]': ['1.00', '4.00'],
            'unit_prices[]': ['8500.00', '350.00'],
            'notes': 'Direct walk-in counter sale.'
        }
        response = self.client.post(url, data, follow=True)
        self.assertEqual(response.status_code, 200)

        # Retrieve created invoice
        invoice = Invoice.objects.filter(customer=self.customer, notes__icontains='Direct walk-in').latest('created_at')
        self.assertIsNone(invoice.job)
        self.assertIsNone(invoice.quote)
        self.assertEqual(invoice.line_items.count(), 2)
        # Expected subtotal: (1 * 8500) + (4 * 350) = 8500 + 1400 = 9900.00
        self.assertEqual(invoice.subtotal, Decimal('9900.00'))
        # Default VAT 0% of 9900 = 0.00, Total = 9900.00
        self.assertEqual(invoice.vat_amount, Decimal('0.00'))
        self.assertEqual(invoice.total_amount, Decimal('9900.00'))
        self.assertEqual(invoice.balance_due, Decimal('9900.00'))
        self.assertEqual(invoice.status, 'ISSUED')

    def test_quotation_data_api(self):
        """Test the JSON data endpoint for a quotation."""
        url = reverse('quote_data_api', kwargs={'pk': self.quote.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['quote_number'], 'QT-2026-TEST01')
        self.assertEqual(data['customer_id'], self.customer.id)
        self.assertEqual(len(data['items']), 2)

    def test_update_quotation(self):
        """Test editing a quotation: modifying customer, notes, status, and replacing line items."""
        # Create a new draft quote
        new_quote = Quotation.objects.create(
            customer=self.customer,
            quote_number='QT-EDIT-001',
            status='DRAFT'
        )
        QuoteLineItem.objects.create(
            quote=new_quote,
            description='Original Item',
            quantity=Decimal('1.00'),
            unit_price=Decimal('1000.00'),
            total_price=Decimal('1000.00')
        )
        new_quote.recalculate_totals()

        url = reverse('update_quotation', kwargs={'pk': new_quote.id})
        data = {
            'customer_id': self.customer.id,
            'notes': 'Updated quotation terms with special discounts.',
            'status': 'SENT',
            'validity_days': '30',
            'descriptions[]': ['Custom Front Door', 'Double Glazed Window 1500x1200'],
            'quantities[]': ['2.00', '4.00'],
            'unit_prices[]': ['3500.00', '1500.00']
        }
        response = self.client.post(url, data, follow=True)
        self.assertEqual(response.status_code, 200)

        new_quote.refresh_from_db()
        self.assertEqual(new_quote.status, 'SENT')
        self.assertIn('special discounts', new_quote.notes)
        self.assertEqual(new_quote.line_items.count(), 2)
        # Expected subtotal: (2 * 3500) + (4 * 1500) = 7000 + 6000 = 13000
        self.assertEqual(new_quote.subtotal, Decimal('13000.00'))
        # Default VAT 0% of 13000 = 0.00, Total = 13000.00
        self.assertEqual(new_quote.vat_amount, Decimal('0.00'))
        self.assertEqual(new_quote.total_amount, Decimal('13000.00'))

    def test_delete_quotation(self):
        """Test deleting a standalone quotation without linked jobs."""
        standalone_quote = Quotation.objects.create(
            customer=self.customer,
            quote_number='QT-DEL-001',
            status='DRAFT'
        )
        QuoteLineItem.objects.create(
            quote=standalone_quote,
            description='Temporary Item to delete',
            quantity=Decimal('1.00'),
            unit_price=Decimal('500.00'),
            total_price=Decimal('500.00')
        )
        quote_id = standalone_quote.id

        url = reverse('delete_quotation', kwargs={'pk': quote_id})
        response = self.client.post(url, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Quotation.objects.filter(id=quote_id).exists())
        self.assertFalse(QuoteLineItem.objects.filter(quote_id=quote_id).exists())

    def test_delete_quotation_with_active_job_protected(self):
        """Test that deleting a quote with an active logistics job is blocked."""
        url = reverse('delete_quotation', kwargs={'pk': self.quote.id})
        response = self.client.post(url, follow=True)
        self.assertEqual(response.status_code, 200)
        # Quote must still exist because self.job is linked
        self.assertTrue(Quotation.objects.filter(id=self.quote.id).exists())

    def test_purchase_order_data_api(self):
        """Test the JSON data endpoint for a purchase order."""
        po = PurchaseOrder.objects.create(
            po_number='PO-API-001',
            customer=self.customer,
            cargo_description='Mining Drill Bits & Lubricants',
            weight_tons=Decimal('14.50'),
            volume_cbm=Decimal('22.00'),
            quantity_pallets=10,
            pickup_location='Swakopmund Yard',
            delivery_location='Rundu Logistics Depot'
        )
        url = reverse('po_data_api', kwargs={'pk': po.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data['success'])
        self.assertEqual(data['po_number'], 'PO-API-001')
        self.assertEqual(data['weight_tons'], '14.50')
        self.assertEqual(data['quantity_pallets'], 10)

    def test_merge_purchase_orders(self):
        """Test consolidating two separate customer POs into a single master order."""
        # Create Primary PO
        po1 = PurchaseOrder.objects.create(
            po_number='PO-MERGE-001',
            customer=self.customer,
            cargo_description='10x Steel Structural Beams',
            weight_tons=Decimal('12.00'),
            volume_cbm=Decimal('15.00'),
            quantity_pallets=4,
            pickup_location='Windhoek Industrial Hub',
            delivery_location='Walvis Bay Port',
            special_instructions='Crane required for offloading.'
        )
        quote1 = Quotation.objects.create(
            purchase_order=po1,
            customer=self.customer,
            quote_number='QT-MERGE-001',
            status='DRAFT'
        )
        QuoteLineItem.objects.create(
            quote=quote1,
            description='Steel Beams Freight transit',
            quantity=Decimal('12.00'),
            unit_price=Decimal('1000.00'),
            total_price=Decimal('12000.00')
        )
        quote1.recalculate_totals()

        # Create Secondary PO
        po2 = PurchaseOrder.objects.create(
            po_number='PO-MERGE-002',
            customer=self.customer,
            cargo_description='5x Anchor Bolts & Fittings',
            weight_tons=Decimal('3.50'),
            volume_cbm=Decimal('5.00'),
            quantity_pallets=2,
            pickup_location='Windhoek Industrial Hub',
            delivery_location='Walvis Bay Port',
            special_instructions='Handle with care.'
        )
        quote2 = Quotation.objects.create(
            purchase_order=po2,
            customer=self.customer,
            quote_number='QT-MERGE-002',
            status='DRAFT'
        )
        QuoteLineItem.objects.create(
            quote=quote2,
            description='Anchor Bolts Freight add-on',
            quantity=Decimal('3.50'),
            unit_price=Decimal('800.00'),
            total_price=Decimal('2800.00')
        )
        quote2.recalculate_totals()

        # Add communication on secondary PO
        OrderCommunication.objects.create(
            purchase_order=po2,
            sender_department='orders',
            recipient_email=self.customer.email,
            subject='PO Confirmation',
            message_body='Received second batch PO'
        )

        url = reverse('merge_purchase_orders')
        data = {
            'primary_po_id': po1.id,
            'secondary_po_id': po2.id,
            'combined_po_number': 'PO-MERGE-001 / PO-MERGE-002',
            'weight_tons': '15.50',
            'volume_cbm': '20.00',
            'quantity_pallets': '6',
        }
        response = self.client.post(url, data, follow=True)
        self.assertEqual(response.status_code, 200)

        po1.refresh_from_db()
        po2.refresh_from_db()

        # Verify Master PO is updated
        self.assertEqual(po1.po_number, 'PO-MERGE-001 / PO-MERGE-002')
        self.assertEqual(po1.weight_tons, Decimal('15.50'))
        self.assertEqual(po1.volume_cbm, Decimal('20.00'))
        self.assertEqual(po1.quantity_pallets, 6)
        self.assertIn('Steel Structural Beams', po1.cargo_description)
        self.assertIn('Anchor Bolts & Fittings', po1.cargo_description)

        # Verify Secondary PO is cancelled/archived
        self.assertEqual(po2.status, PurchaseOrder.Status.CANCELLED)
        self.assertIn('Merged into PO', po2.special_instructions)

        # Verify communication transfer
        self.assertEqual(po1.communications.count(), 1)

        # Verify Quotation line item transfer: primary quote now has both items
        quote1.refresh_from_db()
        self.assertEqual(quote1.line_items.count(), 2)
        # Expected subtotal: 12000 + 2800 = 14800.00
        self.assertEqual(quote1.subtotal, Decimal('14800.00'))
        self.assertFalse(Quotation.objects.filter(id=quote2.id).exists())

    def test_partial_payment_balance_calculation_and_receipt(self):
        """
        Verify that recording a partial payment against an invoice calculates exact remaining balance,
        sets status to PARTIALLY_PAID, and does not falsely claim the invoice is fully settled.
        """
        self.invoice.status = Invoice.Status.CANCELLED
        self.invoice.save(update_fields=['status'])

        # Create an invoice billed at N$ 3,000.00
        inv = Invoice.objects.create(
            customer=self.customer,
            invoice_number='INV-2026-0003-TEST',
            subtotal=Decimal('3000.00'),
            vat_rate=Decimal('0.00'),
            vat_amount=Decimal('0.00'),
            total_amount=Decimal('3000.00'),
            amount_paid=Decimal('0.00'),
            balance_due=Decimal('3000.00'),
            status=Invoice.Status.ISSUED,
            due_date=timezone.now().date() + datetime.timedelta(days=14)
        )
        InvoiceLineItem.objects.create(
            invoice=inv,
            description='Transport Freight Service',
            quantity=Decimal('1.00'),
            unit_price=Decimal('3000.00'),
            total_price=Decimal('3000.00')
        )
        inv.recalculate_totals()
        self.assertEqual(inv.total_amount, Decimal('3000.00'))
        self.assertEqual(inv.balance_due, Decimal('3000.00'))

        # Record partial payment of N$ 2,500.00 via the record payment action endpoint
        record_url = reverse('record_payment_action', kwargs={'invoice_id': inv.id})
        response = self.client.post(record_url, {
            'amount_paid': '2500.00',
            'payment_method': 'EFT_BANK_TRANSFER',
            'transaction_reference': '1244',
            'notes': 'Partial payment'
        }, follow=True)
        self.assertEqual(response.status_code, 200)

        inv.refresh_from_db()
        # Amount paid should be EXACTLY 2500.00, NOT double-counted (5000.00)
        self.assertEqual(inv.amount_paid, Decimal('2500.00'))
        self.assertEqual(inv.balance_due, Decimal('500.00'))
        self.assertEqual(inv.status, Invoice.Status.PARTIALLY_PAID)

        # Check receipt
        receipt = inv.receipts.latest('created_at')
        self.assertEqual(receipt.amount_paid, Decimal('2500.00'))
        self.assertEqual(receipt.invoice.balance_due, Decimal('500.00'))

        # Check receipt preview text
        preview_url = reverse('receipt_preview', kwargs={'pk': receipt.id})
        resp_preview = self.client.get(preview_url)
        self.assertEqual(resp_preview.status_code, 200)
        receipt_pdf_url = reverse('receipt_pdf_download', kwargs={'pk': receipt.id})
        self.assertContains(resp_preview, receipt_pdf_url)
        receipt_pdf_response = self.client.get(receipt_pdf_url)
        receipt_pdf_text = '\n'.join(
            page.extract_text() or ''
            for page in PdfReader(BytesIO(receipt_pdf_response.content)).pages
        )
        self.assertIn('The remaining balance due on this invoice is N$ 500.00.', receipt_pdf_text)
        self.assertNotIn('This invoice has been fully settled in our accounts ledger.', receipt_pdf_text)

        # Now pay remaining N$ 500.00
        response2 = self.client.post(record_url, {
            'amount_paid': '500.00',
            'payment_method': 'EFT_BANK_TRANSFER',
            'transaction_reference': '1245',
            'notes': 'Final settlement'
        }, follow=True)
        self.assertEqual(response2.status_code, 200)

        inv.refresh_from_db()
        self.assertEqual(inv.amount_paid, Decimal('3000.00'))
        self.assertEqual(inv.balance_due, Decimal('0.00'))
        self.assertEqual(inv.status, Invoice.Status.PAID)

        receipt2 = inv.receipts.latest('created_at')
        resp_preview2 = self.client.get(reverse('receipt_preview', kwargs={'pk': receipt2.id}))
        receipt_pdf_response2 = self.client.get(reverse('receipt_pdf_download', kwargs={'pk': receipt2.id}))
        receipt_pdf_text2 = '\n'.join(
            page.extract_text() or ''
            for page in PdfReader(BytesIO(receipt_pdf_response2.content)).pages
        )
        self.assertContains(resp_preview2, reverse('receipt_pdf_download', kwargs={'pk': receipt2.id}))
        self.assertIn('This invoice has been fully settled in our accounts ledger.', receipt_pdf_text2)




