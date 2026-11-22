from decimal import Decimal

from django import forms
from django.utils import timezone

from bakery.services.access import locations_for


# The paper form's picture section is intentionally omitted.
SPECIFICATIONS = [
    ('occasion', 'Occasion', ['Birthday', 'Wedding', 'Anniversary', 'Baby shower', 'Graduation']),
    ('cake_size', 'Cake size', ['5 inch', '8 inch', '10 inch', '12 inch', 'Quarter sheet', 'Half sheet', 'Full sheet']),
    ('cake_shape', 'Cake shape', ['Round', 'Square', 'Rectangle', 'Custom']),
    ('cake_flavor', 'Cake flavor', ['Vanilla', 'Chocolate', 'Red velvet', 'Marble', 'Tres leches']),
    ('filling', 'Filling', ['Strawberry', 'Pineapple', 'Chocolate', 'Custard', 'Fruit', 'Dulce de leche', 'Sweet egg custard']),
    ('frosting', 'Frosting / icing', ['Bettercream', 'Chocolate mousse', 'Cream cheese icing', 'Fudge', 'Fondant']),
]
DETAIL_FIELDS = ['contact_name', 'phone', 'email', 'pickup_time', 'fulfillment', 'delivery_address',
    'occasion', 'occasion_other', 'cake_size', 'cake_size_other', 'servings', 'cake_shape', 'cake_shape_other',
    'cake_flavor', 'cake_flavor_other', 'filling', 'filling_other', 'frosting', 'frosting_other',
    'theme_colors', 'cake_message', 'decorations', 'design_instructions', 'allergies', 'additional_notes',
    'customer_po_number', 'payment_method', 'payment_due_date', 'design_approved', 'pickup_confirmed']


class CakeRequestForm(forms.Form):
    location = forms.ModelChoiceField(queryset=None, label='Customer / location')
    contact_name = forms.CharField(label='Contact / customer name', max_length=200)
    phone = forms.CharField(max_length=40)
    email = forms.EmailField(required=False)
    date_needed = forms.DateField(widget=forms.DateInput(attrs={'type': 'date'}))
    pickup_time = forms.TimeField(label='Pickup / delivery time', widget=forms.TimeInput(attrs={'type': 'time'}))
    fulfillment = forms.ChoiceField(choices=[('pickup', 'Customer pickup'), ('delivery', 'Delivery')])
    delivery_address = forms.CharField(max_length=500, required=False, widget=forms.Textarea(attrs={'rows': 2}))
    servings = forms.IntegerField(min_value=1, max_value=100000, required=False)
    theme_colors = forms.CharField(label='Theme / colors', max_length=500, required=False)
    cake_message = forms.CharField(max_length=500, required=False)
    decorations = forms.CharField(label='Decorations (fondant, fresh flowers, edible decorations, etc.)', max_length=1000, required=False)
    design_instructions = forms.CharField(label='Special design instructions', max_length=4000, required=False,
        widget=forms.Textarea(attrs={'rows': 3}))
    allergies = forms.CharField(label='Allergies / dietary requirements', max_length=2000, required=False,
        widget=forms.Textarea(attrs={'rows': 2}))
    additional_notes = forms.CharField(max_length=2000, required=False, widget=forms.Textarea(attrs={'rows': 2}))
    customer_po_number = forms.CharField(label='PO / reference', max_length=100, required=False)

    def __init__(self, *args, user, instance=None, **kwargs):
        initial = dict(kwargs.pop('initial', {}))
        if instance:
            initial.update(instance.details, location=instance.location_id, date_needed=instance.date_needed)
        super().__init__(*args, initial=initial, **kwargs)
        self.instance = instance
        self.fields['location'].queryset = locations_for(user).filter(active=True, customer__active=True).select_related('customer')
        if self.fields['location'].queryset.count() == 1:
            self.initial.setdefault('location', self.fields['location'].queryset.first().pk)
        for key, label, options in SPECIFICATIONS:
            self.fields[key] = forms.ChoiceField(label=label, choices=[('', 'Choose…')] + [(s, s) for s in options] + [('Other', 'Other')])
            self.fields[key + '_other'] = forms.CharField(label=f'Other {label.lower()} / details', max_length=300, required=False)
        self.order_fields(['location', 'contact_name', 'phone', 'email', 'customer_po_number', 'date_needed',
            'pickup_time', 'fulfillment', 'delivery_address', 'occasion', 'occasion_other',
            'cake_size', 'cake_size_other', 'servings', 'cake_shape', 'cake_shape_other',
            'cake_flavor', 'cake_flavor_other', 'filling', 'filling_other', 'frosting', 'frosting_other',
            'theme_colors', 'cake_message', 'decorations', 'design_instructions', 'allergies', 'additional_notes'])

    def clean(self):
        data = super().clean()
        # Existing dates can still be reviewed after the event, but a new request cannot be backdated.
        if not self.instance and data.get('date_needed') and data['date_needed'] < timezone.localdate():
            self.add_error('date_needed', 'Choose today or a future date. The bakery will confirm availability.')
        if data.get('fulfillment') == 'delivery' and not data.get('delivery_address'):
            self.add_error('delivery_address', 'Enter the requested delivery address.')
        elif data.get('fulfillment') == 'pickup':
            data['delivery_address'] = ''
        for key, label, _ in SPECIFICATIONS:
            if data.get(key) == 'Other' and not data.get(key + '_other'):
                self.add_error(key + '_other', f'Describe the {label.lower()}.')
        return data


class CakeReviewForm(CakeRequestForm):
    updated_at = forms.DateTimeField(widget=forms.HiddenInput)
    order_label = forms.CharField(label='Cake name on orders and accounting', max_length=200)
    production_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    cake_price = forms.DecimalField(min_value=0, max_digits=10, decimal_places=2, required=False)
    decoration_charge = forms.DecimalField(label='Decorations / customization', min_value=0, max_digits=10, decimal_places=2)
    other_charge = forms.DecimalField(label='Other charges', min_value=0, max_digits=10, decimal_places=2)
    delivery_fee = forms.DecimalField(min_value=0, max_digits=10, decimal_places=2)
    deposit_paid = forms.DecimalField(min_value=0, max_digits=10, decimal_places=2)
    payment_method = forms.CharField(max_length=100, required=False)
    payment_due_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    design_approved = forms.BooleanField(label='Design and details approved by customer', required=False)
    pickup_confirmed = forms.BooleanField(label='Pickup / delivery date and time confirmed', required=False)
    staff_notes = forms.CharField(label='Internal bakery notes', max_length=4000, required=False,
        widget=forms.Textarea(attrs={'rows': 3}))

    def __init__(self, *args, instance, **kwargs):
        super().__init__(*args, instance=instance, **kwargs)
        for name in ['order_label', 'production_date', 'cake_price', 'decoration_charge', 'other_charge', 'delivery_fee', 'deposit_paid', 'staff_notes']:
            self.initial[name] = getattr(instance, name)
        self.initial['order_label'] = instance.order_label or f'Custom cake · {instance.details.get("contact_name", "")} · {instance.reference}'
        self.initial['updated_at'] = instance.updated_at.isoformat()
        # Orders retain their original billing location after creation.
        if instance.order_id:
            self.fields['location'].disabled = True
        fulfillment = self.data.get(self.add_prefix('fulfillment')) if self.is_bound else self.initial.get('fulfillment')
        if fulfillment == 'pickup':
            # Ignore any posted fee, including a stale value from a delivery review.
            self.initial['delivery_fee'] = Decimal('0.00')
            self.fields['delivery_fee'].disabled = True
            self.fields['delivery_fee'].required = False

    def clean(self):
        data = super().clean()
        production, needed = data.get('production_date'), data.get('date_needed')
        if production and needed and production > needed:
            self.add_error('production_date', 'Production must be on or before the date needed.')
        amounts = [data.get(k) for k in ['cake_price', 'decoration_charge', 'other_charge', 'delivery_fee']]
        if all(v is not None for v in amounts):
            total = sum(amounts)
            if total > Decimal('9999999999.99'):
                self.add_error(None, 'The combined cake price is too large.')
            if data.get('deposit_paid', 0) > total:
                self.add_error('deposit_paid', 'The deposit cannot exceed the quoted total.')
        return data
