from django.contrib import admin, messages
from .models import (
    CustomerCreditAccount,
    CustomerCreditApplication,
    CustomerCreditLot,
    Invoice,
    InvoiceLineItem,
    PaymentAllocation,
    PaymentReceipt,
)
from .payment_services import apply_customer_credit


class InvoiceLineItemInline(admin.TabularInline):
    model = InvoiceLineItem
    extra = 1


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    list_display = ['invoice_number', 'customer', 'invoice_type', 'status', 'total_amount', 'amount_paid', 'balance_due', 'issue_date', 'due_date']
    list_filter = ['invoice_type', 'status', 'issue_date', 'due_date']
    search_fields = ['invoice_number', 'customer__company_name']
    inlines = [InvoiceLineItemInline]
    actions = ['recalculate_balances']

    @admin.action(description="Recalculate Totals, Receipts & Balances for Selected Invoices")
    def recalculate_balances(self, request, queryset):
        count = 0
        for inv in queryset:
            inv.recalculate_totals()
            count += 1
        self.message_user(request, f"Successfully recalculated totals, payments, and balances for {count} invoice(s).", messages.SUCCESS)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        form.instance.recalculate_totals()
        apply_customer_credit(form.instance.customer_id)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        obj.recalculate_totals()
        apply_customer_credit(obj.customer_id)


class PaymentAllocationInline(admin.TabularInline):
    model = PaymentAllocation
    fields = ['invoice', 'amount', 'created_at']
    readonly_fields = fields
    extra = 0
    can_delete = False


@admin.register(PaymentReceipt)
class PaymentReceiptAdmin(admin.ModelAdmin):
    list_display = ['receipt_number', 'customer', 'amount_paid', 'payment_method', 'payment_date', 'transaction_reference', 'is_reversed']
    list_filter = ['payment_method', 'payment_date']
    search_fields = ['receipt_number', 'invoice__invoice_number', 'customer__company_name', 'transaction_reference']
    readonly_fields = [
        'receipt_number', 'invoice', 'customer', 'amount_paid', 'payment_method',
        'payment_date', 'transaction_reference', 'receipt_pdf', 'allocation_based',
        'is_reversed', 'reversed_at', 'reversed_by', 'reversal_reason', 'created_at',
    ]
    inlines = [PaymentAllocationInline]

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if obj.invoice:
            obj.invoice.recalculate_totals()

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CustomerCreditAccount)
class CustomerCreditAccountAdmin(admin.ModelAdmin):
    list_display = ['customer', 'balance', 'updated_at']
    search_fields = ['customer__company_name', 'customer__email']
    readonly_fields = ['customer', 'balance', 'updated_at']

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CustomerCreditLot)
class CustomerCreditLotAdmin(admin.ModelAdmin):
    list_display = ['account', 'source_receipt', 'original_amount', 'remaining_amount', 'is_voided', 'created_at']
    list_filter = ['is_voided', 'created_at']
    search_fields = ['account__customer__company_name', 'source_receipt__receipt_number']
    readonly_fields = [
        'account', 'source_receipt', 'original_amount', 'remaining_amount',
        'is_voided', 'created_at',
    ]
    list_select_related = ['account', 'source_receipt']

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(CustomerCreditApplication)
class CustomerCreditApplicationAdmin(admin.ModelAdmin):
    list_display = ['credit_lot', 'invoice', 'amount', 'is_reversed', 'created_at']
    list_filter = ['is_reversed', 'created_at']
    search_fields = ['credit_lot__account__customer__company_name', 'invoice__invoice_number']
    readonly_fields = [
        'credit_lot', 'invoice', 'amount', 'is_reversed', 'reversed_at', 'created_at',
    ]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
