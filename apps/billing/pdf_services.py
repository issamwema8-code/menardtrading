import io
import logging
from django.conf import settings
from django.core.files.base import ContentFile
from django.template.loader import render_to_string
from pypdf import PdfReader, PdfWriter
from xhtml2pdf import pisa

logger = logging.getLogger(__name__)


def _get_company_branding():
    try:
        from apps.accounts.models import CompanySettings
        return CompanySettings.get_settings().as_branding_dict()
    except Exception:
        return getattr(settings, 'EMAIL_BRANDING', {})


def render_html_to_pdf_bytes(template_src, context_dict={}):
    """
    Renders a Django template to a PDF binary buffer using xhtml2pdf.
    """
    company_branding = context_dict.get('branding')
    if company_branding is None:
        company_branding = _get_company_branding()

    full_context = {
        'branding': company_branding,
        'company': company_branding,
        'base_url': getattr(settings, 'BASE_URL', 'https://menardtrading.com'),
        **context_dict
    }

    html_string = render_to_string(template_src, full_context)
    result_buffer = io.BytesIO()
    
    # Render PDF
    pisa_status = pisa.pisaDocument(
        src=io.BytesIO(html_string.encode("UTF-8")),
        dest=result_buffer,
        encoding="UTF-8"
    )

    if pisa_status.err:
        logger.error(f"Error rendering PDF template {template_src}: {pisa_status.err}")
        return None

    return result_buffer.getvalue()


def _add_quotation_footer(pdf_bytes, branding):
    from reportlab.lib.colors import HexColor
    from reportlab.lib.units import cm
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfgen import canvas

    branding = branding or {}
    reader = PdfReader(io.BytesIO(pdf_bytes))
    if not reader.pages:
        return pdf_bytes

    page = reader.pages[-1]
    page_width = float(page.mediabox.width)
    page_height = float(page.mediabox.height)
    left = 1.2 * cm
    right = page_width - left
    max_text_width = right - left
    brand_line = '{} \u2022 {}'.format(
        branding.get('brand_name') or branding.get('company_name') or 'MENARD TRADING CC',
        branding.get('tagline') or 'ALWAYS ON TIME',
    )
    contact_line = '{} \u2022 Email: {} \u2022 Tel: {}'.format(
        branding.get('company_address') or 'P O BOX 497-19001, RUNDU - NAMIBIA',
        branding.get('support_email') or 'support@menardtrading.com',
        branding.get('phone') or '+264 81 445 5188',
    )
    footer_lines = simpleSplit(brand_line, 'Helvetica', 7.5, max_text_width)
    footer_lines.extend(simpleSplit(contact_line, 'Helvetica', 7.5, max_text_width))

    overlay_buffer = io.BytesIO()
    overlay = canvas.Canvas(overlay_buffer, pagesize=(page_width, page_height))
    overlay.setStrokeColor(HexColor('#e2e8f0'))
    overlay.setLineWidth(0.5)
    overlay.setFillColor(HexColor('#94a3b8'))
    baseline = 0.8 * cm
    overlay.setFont('Helvetica', 6.8)
    overlay.drawCentredString(page_width / 2, baseline, 'Developed by CoSMOS AI Labs')

    baseline += 11
    overlay.setFont('Helvetica', 7.5)
    for line in reversed(footer_lines):
        overlay.drawCentredString(page_width / 2, baseline, line)
        baseline += 10
    overlay.line(left, baseline + 7, right, baseline + 7)
    overlay.save()

    overlay_reader = PdfReader(io.BytesIO(overlay_buffer.getvalue()))
    page.merge_page(overlay_reader.pages[0])
    writer = PdfWriter()
    for source_page in reader.pages:
        writer.add_page(source_page)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _add_quotation_summary(pdf_bytes, summary_pdf_bytes):
    import pdfplumber

    content_reader = PdfReader(io.BytesIO(pdf_bytes))
    summary_reader = PdfReader(io.BytesIO(summary_pdf_bytes))
    if not content_reader.pages or not summary_reader.pages:
        raise ValueError('Quotation content and summary must both render to at least one PDF page.')

    if len(summary_reader.pages) > 1:
        writer = PdfWriter()
        for page in content_reader.pages:
            writer.add_page(page)
        for page in summary_reader.pages:
            writer.add_page(page)
        output = io.BytesIO()
        writer.write(output)
        return output.getvalue()

    page_width = float(content_reader.pages[-1].mediabox.width)
    page_height = float(content_reader.pages[-1].mediabox.height)
    summary_page = summary_reader.pages[0]

    with pdfplumber.open(io.BytesIO(summary_pdf_bytes)) as summary_document:
        summary_words = summary_document.pages[0].extract_words()
        if not summary_words:
            raise ValueError('Quotation summary rendered without any text.')
        summary_top = min(word['top'] for word in summary_words)
        summary_bottom = max(word['bottom'] for word in summary_words)
        summary_height = summary_bottom - summary_top
        summary_bottom_from_page_edge = page_height - summary_bottom

    target_bottom = 100
    gap = 14
    summary_top_from_page_edge = target_bottom + summary_height
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as content_document:
        content_words = content_document.pages[-1].extract_words()
        content_bottom_from_page_edge = (
            page_height - max(word['bottom'] for word in content_words)
            if content_words else page_height
        )

    pages = list(content_reader.pages)
    if content_bottom_from_page_edge < summary_top_from_page_edge + gap:
        blank_writer = PdfWriter()
        summary_target = blank_writer.add_blank_page(width=page_width, height=page_height)
        pages.append(summary_target)
    else:
        summary_target = pages[-1]

    summary_target.merge_translated_page(
        summary_page,
        tx=0,
        ty=target_bottom - summary_bottom_from_page_edge,
    )
    writer = PdfWriter()
    for page in pages:
        writer.add_page(page)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def generate_quotation_pdf(quotation) -> bytes:
    """
    Generates and saves the PDF file for a Quotation.
    """
    branding = _get_company_branding()
    context = {'quote': quotation, 'branding': branding, 'company': branding}
    pdf_bytes = render_html_to_pdf_bytes(
        'pdfs/quotation_pdf.html',
        {**context, 'hide_summary': True},
    )
    if pdf_bytes:
        summary_pdf_bytes = render_html_to_pdf_bytes(
            'pdfs/quotation_pdf.html',
            {**context, 'summary_only': True},
        )
        if not summary_pdf_bytes:
            raise RuntimeError('Quotation summary PDF generation failed.')
        pdf_bytes = _add_quotation_summary(pdf_bytes, summary_pdf_bytes)
        pdf_bytes = _add_quotation_footer(pdf_bytes, branding)
        filename = f"{quotation.quote_number}.pdf"
        quotation.quote_pdf.save(filename, ContentFile(pdf_bytes), save=True)
    return pdf_bytes


def generate_invoice_pdf(invoice) -> bytes:
    """
    Generates and saves the PDF file for an Invoice.
    """
    pdf_bytes = render_html_to_pdf_bytes('pdfs/invoice_pdf.html', {'invoice': invoice})
    if pdf_bytes:
        filename = f"{invoice.invoice_number.replace('/', '_')}.pdf"
        invoice.invoice_pdf.save(filename, ContentFile(pdf_bytes), save=True)
    return pdf_bytes


def generate_receipt_pdf(receipt) -> bytes:
    """
    Generates and saves the PDF file for a Payment Receipt.
    """
    pdf_bytes = render_html_to_pdf_bytes('pdfs/receipt_pdf.html', {'receipt': receipt})
    if pdf_bytes:
        filename = f"{receipt.receipt_number}.pdf"
        receipt.receipt_pdf.save(filename, ContentFile(pdf_bytes), save=True)
    return pdf_bytes


def generate_purchase_order_pdf(purchase_order) -> bytes:
    """
    Generates and saves the PDF file for a Purchase Order (outgoing service/supplier order).
    """
    pdf_bytes = render_html_to_pdf_bytes('pdfs/outgoing_purchase_order.html', {'po': purchase_order})
    if pdf_bytes:
        filename = f"{purchase_order.po_number.replace('/', '_')}.pdf"
        purchase_order.po_file.save(filename, ContentFile(pdf_bytes), save=True)
    return pdf_bytes

