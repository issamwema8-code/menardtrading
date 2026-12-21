from rest_framework import serializers
from apps.customers.models import Customer
from apps.orders.models import PurchaseOrder
from apps.quotes.models import Quotation, QuoteLineItem
from apps.logistics.models import LogisticsJob
from apps.billing.models import Invoice, InvoiceLineItem, PaymentAllocation, PaymentReceipt


class CustomerSerializer(serializers.ModelSerializer):
    available_credit = serializers.SerializerMethodField()

    class Meta:
        model = Customer
        fields = '__all__'

    def get_available_credit(self, customer):
        account = getattr(customer, 'credit_account', None)
        return account.balance if account else 0


class PurchaseOrderSerializer(serializers.ModelSerializer):
    customer_name = serializers.ReadOnlyField(source='customer.company_name')

    class Meta:
        model = PurchaseOrder
        fields = '__all__'


class QuoteLineItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = QuoteLineItem
        fields = '__all__'


class QuotationSerializer(serializers.ModelSerializer):
    customer_name = serializers.ReadOnlyField(source='customer.company_name')
    line_items = QuoteLineItemSerializer(many=True, read_only=True)

    class Meta:
        model = Quotation
        fields = '__all__'


class LogisticsJobSerializer(serializers.ModelSerializer):
    customer_name = serializers.ReadOnlyField(source='customer.company_name')
    quote_total = serializers.ReadOnlyField()
    total_invoiced = serializers.ReadOnlyField()
    total_paid = serializers.ReadOnlyField()
    remaining_uninvoiced = serializers.ReadOnlyField()

    class Meta:
        model = LogisticsJob
        fields = '__all__'


class InvoiceLineItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = InvoiceLineItem
        fields = '__all__'


class InvoiceSerializer(serializers.ModelSerializer):
    customer_name = serializers.ReadOnlyField(source='customer.company_name')
    line_items = InvoiceLineItemSerializer(many=True, read_only=True)

    class Meta:
        model = Invoice
        fields = '__all__'


class PaymentAllocationSerializer(serializers.ModelSerializer):
    invoice_number = serializers.ReadOnlyField(source='invoice.invoice_number')

    class Meta:
        model = PaymentAllocation
        fields = ['invoice', 'invoice_number', 'amount']


class PaymentReceiptSerializer(serializers.ModelSerializer):
    customer_name = serializers.ReadOnlyField(source='customer.company_name')
    invoice_number = serializers.ReadOnlyField(source='invoice.invoice_number')
    allocations = PaymentAllocationSerializer(many=True, read_only=True)

    class Meta:
        model = PaymentReceipt
        fields = '__all__'
        read_only_fields = [
            'allocation_based',
            'is_reversed',
            'reversed_at',
            'reversed_by',
            'reversal_reason',
        ]

    def validate(self, attrs):
        invoice = attrs.get('invoice')
        customer = attrs.get('customer')
        if invoice and customer and invoice.customer_id != customer.pk:
            raise serializers.ValidationError(
                {'customer': 'The customer must match the selected invoice.'}
            )
        amount = attrs.get('amount_paid')
        if amount is not None and amount <= 0:
            raise serializers.ValidationError(
                {'amount_paid': 'Payment amount must be greater than zero.'}
            )
        return attrs
