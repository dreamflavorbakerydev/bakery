import uuid
from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from bakery import models as m
from bakery.cake_forms import CakeRequestForm, CakeReviewForm, SPECIFICATIONS
from bakery.services.access import is_office, is_production
from bakery.services.cakes import requests_for, submit_request, review_request, decline_request
from bakery.services.notifications import has_new_cake_requests, mark_cake_requests_seen
from bakery.services.orders import FULFILLMENT_STATUSES
from bakery.views import office_required, paginate


TOKEN_SALT = 'bakery.custom-cake.submit'


def field_groups(form):
    groups = [
        ('Customer information', ['location', 'contact_name', 'phone', 'email', 'customer_po_number']),
        ('Order details', ['occasion', 'occasion_other', 'date_needed', 'pickup_time', 'fulfillment', 'delivery_address']),
        ('Cake specifications', ['cake_size', 'cake_size_other', 'servings', 'cake_shape', 'cake_shape_other',
            'cake_flavor', 'cake_flavor_other', 'filling', 'filling_other', 'frosting', 'frosting_other',
            'theme_colors', 'cake_message', 'decorations', 'design_instructions']),
        ('Special requirements', ['allergies', 'additional_notes']),
        ('Bakery pricing and schedule', ['order_label', 'production_date', 'cake_price', 'decoration_charge', 'other_charge', 'delivery_fee']),
        ('Payment and confirmation', ['deposit_paid', 'payment_method', 'payment_due_date', 'design_approved', 'pickup_confirmed']),
        ('Internal bakery notes', ['staff_notes']),
    ]
    return [(label, [form[key] for key in keys if key in form.fields]) for label, keys in groups
        if any(key in form.fields for key in keys)]


@login_required
@never_cache
def cake_list(request):
    opened_at = timezone.now()
    records = requests_for(request.user).select_related('location__customer', 'created_by', 'order').order_by('-created_at')
    if request.GET.get('scope') == 'pending':
        records = records.filter(status__in=['REQUESTED', 'REVIEWING'])
    else:
        mark_cake_requests_seen(request.user, opened_at)
    return render(request, 'bakery/cakes.html', {'page': paginate(request, records),
        'can_submit': is_office(request.user) or not is_production(request.user)})


@login_required
@never_cache
def cake_new(request):
    initial = {'contact_name': request.user.get_full_name(), 'email': '', 'fulfillment': 'pickup'}
    if request.method == 'GET' and request.GET.get('repeat', '').isdigit():
        prior = get_object_or_404(requests_for(request.user), pk=request.GET['repeat'])
        initial.update({key: value for key, value in prior.details.items() if key in CakeRequestForm.base_fields or key.endswith('_other')})
        # Choice fields are added dynamically, rather than being declared on base_fields.
        initial.update({key: prior.details.get(key, '') for key, _, _ in SPECIFICATIONS})
        initial['location'] = prior.location_id
        messages.info(request, 'Review the copied cake details and choose a new date. The bakery will confirm a new price.')
    form = CakeRequestForm(request.POST if request.method == 'POST' else None, user=request.user, initial=initial)
    contacts = {str(location.pk): {
        'phone': location.phone or location.customer.phone,
        'email': location.email or location.customer.email,
    } for location in form.fields['location'].queryset}
    if request.method == 'GET':
        requested_location = request.GET.get('location', '')
        if requested_location in contacts and not request.GET.get('repeat'):
            form.initial['location'] = requested_location
        selected = contacts.get(str(form['location'].value()), {})
        if 'phone' not in initial:
            form.initial['phone'] = selected.get('phone', '')
        if not request.GET.get('repeat'):
            form.initial['email'] = selected.get('email', '')
    token = request.POST.get('submission_token', '') if request.method == 'POST' else signing.dumps(
        {'user': request.user.pk, 'key': str(uuid.uuid4())}, salt=TOKEN_SALT)
    if request.method == 'POST' and form.is_valid():
        try:
            payload = signing.loads(token, salt=TOKEN_SALT, max_age=172800)
            if payload['user'] != request.user.pk:
                raise signing.BadSignature
            key = uuid.UUID(payload['key'])
            cake = submit_request(request.user, request.POST, key)
        except (signing.BadSignature, KeyError, ValueError):
            form.add_error(None, 'This form expired. Open a new cake request and submit again.')
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Cake request submitted. The bakery will review the details, availability and price.')
            return redirect('cake-detail', pk=cake.pk)
    return render(request, 'bakery/cake_form.html', {'form': form, 'field_groups': field_groups(form),
        'submission_token': token, 'cake_location_contacts': contacts})


def detail_context(request, cake, form=None):
    office = is_office(request.user)
    editable = office and cake.status != 'DECLINED' and (not cake.order_id or cake.order.status in FULFILLMENT_STATUSES)
    if editable and form is None:
        form = CakeReviewForm(user=request.user, instance=cake)
        if not cake.production_date:
            form.initial['production_date'] = cake.date_needed - timedelta(days=1)
    source = CakeRequestForm(user=request.user, instance=cake)
    detail_rows = []
    for key, field in source.fields.items():
        if key in ('location', 'date_needed'):
            continue
        value = cake.details.get(key)
        if value in ('', None, False):
            continue
        if key == 'pickup_time':
            value = cake.pickup_time_display
        if isinstance(field, forms.ChoiceField):
            value = dict(field.choices).get(value, value)
        detail_rows.append((field.label or key.replace('_', ' ').capitalize(), value))
    return {'cake': cake, 'form': form, 'field_groups': field_groups(form) if form else [], 'editable': editable, 'detail_rows': detail_rows,
        'production_only': is_production(request.user) and not office,
        'changes': cake.changes.select_related('user').order_by('-created_at') if office else []}


@login_required
@never_cache
def cake_detail(request, pk):
    cake = get_object_or_404(requests_for(request.user).select_related('location__customer', 'created_by', 'order'), pk=pk)
    return render(request, 'bakery/cake_detail.html', detail_context(request, cake))


@require_POST
@office_required
@never_cache
def cake_review(request, pk):
    cake = get_object_or_404(m.CakeRequest.objects.select_related('location__customer', 'order'), pk=pk)
    form = CakeReviewForm(request.POST, user=request.user, instance=cake)
    if form.is_valid():
        try:
            cake = review_request(request.user, pk, request.POST, create_order=request.POST.get('action') == 'create')
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, f'{cake.order.order_number} is available in Orders.' if cake.order_id else 'Bakery review saved.')
            return redirect('cake-detail', pk=pk)
    cake.refresh_from_db()
    return render(request, 'bakery/cake_detail.html', detail_context(request, cake, form), status=400)


@require_POST
@office_required
def cake_decline(request, pk):
    get_object_or_404(m.CakeRequest, pk=pk)
    try:
        expected = forms.DateTimeField().clean(request.POST.get('updated_at'))
        decline_request(request.user, pk, request.POST.get('reason', ''), expected)
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
    else:
        messages.success(request, 'Request declined. The customer can see the reason.')
    return redirect('cake-detail', pk=pk)


@require_GET
@office_required
def cake_notifications(request):
    response = JsonResponse({'has_new_orders': has_new_cake_requests(request.user)})
    response['Cache-Control'] = 'private, no-store'
    return response
