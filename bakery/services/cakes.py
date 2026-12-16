import json
import uuid
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone

from bakery import models as m
from bakery.cake_forms import CakeRequestForm, CakeReviewForm, DETAIL_FIELDS
from bakery.services.access import is_office, is_production, locations_for
from bakery.services.accounting import snapshot_order
from bakery.services.orders import FULFILLMENT_STATUSES


REVIEW_FIELDS = ['order_label', 'production_date', 'cake_price', 'decoration_charge', 'other_charge',
    'delivery_fee', 'deposit_paid', 'staff_notes']


def requests_for(user):
    if is_office(user):
        return m.CakeRequest.objects.all()
    if is_production(user):
        return m.CakeRequest.objects.filter(order__isnull=False).exclude(order__status__in=[m.OrderStatus.CANCELLED, m.OrderStatus.DRAFT])
    return m.CakeRequest.objects.filter(location__in=locations_for(user))


def json_data(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


def snapshot(cake):
    return json_data({'location': cake.location_id, 'date_needed': cake.date_needed, 'details': cake.details,
        'status': cake.status, **{key: getattr(cake, key) for key in REVIEW_FIELDS},
        'decline_reason': cake.decline_reason, 'order_id': cake.order_id})


def clean_form(form):
    if not form.is_valid():
        raise ValidationError([f'{form.fields[key].label or key}: {error}' if key in form.fields else str(error)
            for key, errors in form.errors.items() for error in errors])
    return form.cleaned_data


@transaction.atomic
def submit_request(user, data, submission_key):
    if not user.is_authenticated or not user.is_active:
        raise PermissionDenied
    values = clean_form(CakeRequestForm(data, user=user))
    # Lock the location so simultaneous repeats of the same signed form serialize.
    location = m.CustomerLocation.objects.select_for_update().get(pk=values['location'].pk)
    prior = m.CakeRequest.objects.filter(submission_key=submission_key).first()
    if prior:
        if prior.created_by_id != user.pk or prior.location_id != location.pk:
            raise PermissionDenied
        return prior
    cake = m.CakeRequest(location=location, created_by=user, submission_key=submission_key,
        date_needed=values['date_needed'], details=json_data({k: values[k] for k in DETAIL_FIELDS if k in values}))
    cake.submitted_details = snapshot(cake)
    cake.save()
    m.CakeRequestChange.objects.create(request=cake, user=user, action='Request submitted', after=snapshot(cake))
    return cake


def order_notes(cake, *, include_prices=True, include_payment=True):
    labels = {name: field.label or name.replace('_', ' ').capitalize()
        for name, field in CakeRequestForm(user=cake.reviewed_by, instance=cake).fields.items()}
    parts = [f'Custom cake request {cake.reference}', f'Needed: {cake.date_needed}']
    for key, value in cake.details.items():
        if not include_payment and key in ('payment_method', 'payment_due_date'):
            continue
        if value not in ('', None, False):
            if key == 'pickup_time':
                value = cake.pickup_time_display
            parts.append(f'{labels.get(key, key.replace("_", " ").capitalize())}: {value}')
    if include_prices:
        parts.append(f'Price includes cake ${cake.cake_price:.2f}, decorations ${cake.decoration_charge:.2f}, '
            f'other charges ${cake.other_charge:.2f}, delivery ${cake.delivery_fee:.2f}.')
        # Deposits describe money recorded by the office; they do not reduce invoice revenue.
        parts.append(f'Deposit recorded: ${cake.deposit_paid:.2f}. Invoice total is the full fulfilled amount.')
    return '\n'.join(parts)


@transaction.atomic
def review_request(user, pk, data, *, create_order=False):
    if not is_office(user):
        raise PermissionDenied
    # Use the same order-first locking order as fulfillment/accounting to prevent deadlocks.
    order_id = m.CakeRequest.objects.values_list('order_id', flat=True).get(pk=pk)
    order = m.Order.objects.select_for_update().filter(pk=order_id).first() if order_id else None
    cake = m.CakeRequest.objects.select_for_update(of=('self',)).select_related('location__customer', 'order').get(pk=pk)
    if cake.order_id != order_id:
        raise ValidationError('An order was just created for this request. Refresh before continuing.')
    values = clean_form(CakeReviewForm(data, user=user, instance=cake))
    if values['updated_at'] != cake.updated_at:
        raise ValidationError('This cake request changed. Refresh before saving your review.')
    if cake.status == 'DECLINED':
        raise ValidationError('This request has been declined. Submit a new request if needed.')
    if order and order.status not in FULFILLMENT_STATUSES:
        raise ValidationError('Cake details can only be edited from Submitted through Delivered.')
    if order or create_order:
        if values['cake_price'] is None or not values['production_date']:
            raise ValidationError('Enter a cake price and production date before creating or updating the order.')
        if create_order and not order and values['date_needed'] < timezone.localdate():
            raise ValidationError('Confirm a current or future date needed before creating the order.')
    before = snapshot(cake)
    cake.location = values['location']
    cake.date_needed = values['date_needed']
    cake.details = json_data({k: values[k] for k in DETAIL_FIELDS if k in values})
    for key in REVIEW_FIELDS:
        setattr(cake, key, values[key])
    cake.reviewed_by = user
    cake.status = 'ORDERED' if cake.order_id else 'REVIEWING'
    if create_order and not order:
        # A unique, inactive product preserves this cake's recipe in production without adding it to the regular catalog.
        product = m.Product.objects.create(internal_product_code=f'CUSTOM-CAKE-{cake.pk}',
            product_name=cake.order_label, description=order_notes(cake), category='Cakes',
            size=cake.details.get('cake_size', ''), pack_size=1, unit_of_measure='cake', active=False)
        now = timezone.now()
        order = m.Order.objects.create(order_number='B-' + uuid.uuid4().hex[:24].upper(),
            customer=cake.location.customer, customer_location=cake.location, created_by=cake.created_by,
            order_date=timezone.localdate(), submitted_at=now, status=m.OrderStatus.SUBMITTED,
            requested_delivery_date=cake.date_needed, required_production_date=cake.production_date,
            customer_po_number=cake.details.get('customer_po_number', ''), notes=order_notes(cake),
            subtotal=cake.quoted_total, total=cake.quoted_total)
        order.order_number = f'B-{order.pk:06d}'
        order.save(update_fields=['order_number'])
        m.OrderItem.objects.create(order=order, product=product, quantity=1, unit_price=cake.quoted_total,
            line_total=cake.quoted_total, price_source='CUSTOM_CAKE', product_name=cake.order_label,
            pack_size=1, unit_of_measure='cake', required_production_date=cake.production_date,
            notes=order_notes(cake))
        cake.order, cake.product, cake.status = order, product, 'ORDERED'
        m.OrderChangeLog.objects.create(order=order, user=user,
            details={'action': 'custom_cake_created', 'request': cake.reference})
    elif order:
        exported_before = snapshot_order(order)
        line = order.items.select_for_update().get(product_id=cake.product_id)
        line.unit_price = cake.quoted_total
        line.product_name = cake.order_label
        line.required_production_date = cake.production_date
        line.notes = order_notes(cake)
        line.line_total = line.unit_price * line.effective_quantity
        line.save(update_fields=['unit_price', 'product_name', 'required_production_date', 'notes', 'line_total'])
        m.Product.objects.filter(pk=cake.product_id).update(product_name=cake.order_label,
            description=line.notes, size=cake.details.get('cake_size', ''), updated_at=timezone.now())
        order.requested_delivery_date = cake.date_needed
        order.required_production_date = cake.production_date
        order.customer_po_number = cake.details.get('customer_po_number', '')
        order.notes = line.notes
        order.subtotal = order.total = line.line_total
        # Only changes to exported data require another accounting export.
        # Review notes, payments and unchanged saves still retain their audit history.
        if snapshot_order(order) != exported_before:
            order.fulfillment_revision += 1
        order.save(update_fields=['requested_delivery_date', 'required_production_date', 'customer_po_number',
            'notes', 'subtotal', 'total', 'fulfillment_revision', 'updated_at'])
        m.OrderChangeLog.objects.create(order=order, user=user,
            details={'action': 'custom_cake_updated', 'request': cake.reference})
    if order:
        cake.order = order
    cake.save()
    m.CakeRequestChange.objects.create(request=cake, user=user, before=before, after=snapshot(cake),
        action='Order created' if not order_id and cake.order_id else 'Bakery review saved')
    return cake


@transaction.atomic
def decline_request(user, pk, reason, expected_updated_at):
    if not is_office(user):
        raise PermissionDenied
    cake = m.CakeRequest.objects.select_for_update().get(pk=pk)
    if cake.updated_at != expected_updated_at:
        raise ValidationError('This cake request changed. Refresh before declining it.')
    if cake.order_id:
        raise ValidationError('An order already exists. Use its normal order status controls.')
    if not reason.strip() or len(reason) > 2000:
        raise ValidationError('Enter a reason of up to 2,000 characters for the customer.')
    before = snapshot(cake)
    cake.status, cake.decline_reason, cake.reviewed_by = 'DECLINED', reason.strip(), user
    cake.save()
    m.CakeRequestChange.objects.create(request=cake, user=user, action='Request declined', before=before, after=snapshot(cake))
    return cake
