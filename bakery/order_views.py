from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Sum
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.views.decorators.cache import never_cache

from bakery import models as m
from bakery.services.access import (
    default_list_locations_for, ordering_locations_for, orders_for, is_office, is_production,
    can_view_prices, production_read_only,
)
from bakery.services.delivery import available_delivery_dates
from bakery.services.orders import (
    create_draft, submit_order, change_status, update_fulfillment, TRANSITIONS, FULFILLMENT_STATUSES,
)
from bakery.services.pricing import PricingBook
from bakery.services.catalog import catalog_links, default_product_ids, update_default_product, default_list_state, replace_default_products
from bakery.services.notifications import has_new_orders, mark_orders_seen
from bakery.views import office_required, paginate


class OrderForm(forms.Form):
    delivery_date = forms.ChoiceField(label='Delivery date')
    customer_po_number = forms.CharField(label='Your PO / reference', max_length=100, required=False)
    notes = forms.CharField(label='Delivery notes', max_length=2000, required=False, widget=forms.Textarea(attrs={'rows': 2}))

    def __init__(self, *args, dates, links, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['delivery_date'].choices = [(item.delivery_date.isoformat(),
            f'{item.delivery_date:%a, %b %d} — order by {item.cutoff_display}' + (' (bakery approval needed)' if item.requires_approval else '')) for item in dates]
        for link in links:
            self.fields[f'qty_{link.product_id}'] = forms.IntegerField(min_value=0, max_value=100000,
                required=False, initial=0, widget=forms.NumberInput(attrs={'min': 0, 'step': 1, 'inputmode': 'numeric', 'class': 'quantity-input'}))


class DateFilter(forms.Form):
    date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))


class BakePlanFilter(DateFilter):
    category = forms.ChoiceField(required=False, label='Category')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        categories = m.Product.objects.exclude(category='').order_by('category').values_list('category', flat=True).distinct()
        self.fields['category'].choices = [('', 'All categories')] + [(value, value) for value in categories]


class DefaultListForm(forms.Form):
    selection_token = forms.CharField(widget=forms.HiddenInput)
    products = forms.MultipleChoiceField(required=False)

    def __init__(self, *args, links, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['products'].choices = [(str(link.product_id), link.product.product_name) for link in links]


@login_required
@require_http_methods(['GET', 'POST'])
@never_cache
def default_list_editor(request):
    chosen = request.POST.get('location', '') if request.method == 'POST' else request.GET.get('location', '')
    if not chosen.isdecimal():
        raise Http404
    location = get_object_or_404(default_list_locations_for(request.user).select_related('customer'),
        pk=chosen, active=True, customer__active=True)
    links = catalog_links(location.customer)
    state = default_list_state(location)
    initial = {'products': [str(pk) for pk in state['product_ids']], 'selection_token': signing.dumps(
        {'user': request.user.pk, 'location': location.pk, 'state': state}, salt='default-list-editor', compress=True)}
    form = DefaultListForm(request.POST if request.method == 'POST' else None, links=links, initial=initial)
    if request.method == 'POST' and form.is_valid():
        try:
            token = signing.loads(form.cleaned_data['selection_token'], salt='default-list-editor', max_age=43200)
            if token['user'] != request.user.pk or token['location'] != location.pk:
                raise signing.BadSignature
            replace_default_products(request.user, location.pk, {int(pk) for pk in form.cleaned_data['products']},
                expected_state=token['state'])
        except (signing.BadSignature, KeyError, TypeError):
            form.add_error(None, 'This selection expired or is invalid. Reload the page before saving again.')
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, 'Default list saved. Checked products will appear in your default list.')
            return redirect(reverse('default-list-editor') + f'?location={location.pk}')
    selected = set(form['products'].value() or [])
    return render(request, 'bakery/default_list_editor.html', {'form': form, 'location': location,
        'can_order': ordering_locations_for(request.user).filter(pk=location.pk).exists(),
        'rows': [(link, str(link.product_id) in selected) for link in links], 'selected_count': len(selected)})


class FulfillmentForm(forms.Form):
    updated_at = forms.DateTimeField(widget=forms.HiddenInput)

    def __init__(self, *args, order, lines, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial['updated_at'] = order.updated_at.isoformat()
        for line in lines:
            self.fields[f'fulfilled_{line.pk}'] = forms.IntegerField(
                label=f'Fulfilled quantity for {line.product_name}', min_value=0, max_value=line.quantity,
                initial=line.effective_quantity,
                widget=forms.NumberInput(attrs={'min': 0, 'max': line.quantity, 'step': 1, 'inputmode': 'numeric'}))


@login_required
@never_cache
def new_order(request):
    if production_read_only(request.user):
        raise PermissionDenied
    locations = ordering_locations_for(request.user).select_related('customer')
    chosen = request.POST.get('location') if request.method == 'POST' else request.GET.get('location')
    if not chosen:
        if locations.count() == 1:
            return redirect(f'{request.path}?location={locations.first().pk}')
        return render(request, 'bakery/order_locations.html', {'locations': locations})
    prior = None
    reorder = request.GET.get('reorder')
    if reorder:
        if not reorder.isdigit() or not chosen.isdigit():
            raise Http404
        prior = get_object_or_404(orders_for(request.user), pk=reorder, customer_location_id=chosen)
        custom_cake = m.CakeRequest.objects.filter(order=prior).first()
        if custom_cake:
            return redirect(reverse('cake-new') + f'?repeat={custom_cake.pk}')
    location = get_object_or_404(locations, pk=chosen) if str(chosen).isdigit() else None
    if not location:
        raise PermissionDenied
    error = None
    try:
        dates = available_delivery_dates(location.customer, location, horizon=60)
    except ValidationError as exc:
        dates, error = [], '; '.join(exc.messages)
    links = catalog_links(location.customer)
    defaults = default_product_ids(location)
    for link in links:
        link.is_default = link.product_id in defaults
    mapped_ids = defaultdict(list)
    for product_id, external_id in m.ProductIdMapping.objects.filter(
        product_id__in=[link.product_id for link in links]
    ).values_list('product_id', 'external_product_id'):
        mapped_ids[product_id].append(external_id)
    for link in links:
        link.product.mapped_product_ids = mapped_ids[link.product_id]
    initial = {}
    if prior:
        allowed = {link.product_id for link in links}
        removed = []
        for line in prior.items.all():
            if line.product_id in allowed:
                initial[f'qty_{line.product_id}'] = line.quantity
            else:
                removed.append(line.product_name)
        if removed:
            messages.warning(request, 'Unavailable products omitted from reorder: ' + ', '.join(removed))
    form = OrderForm(request.POST if request.method == 'POST' else None, initial=initial, dates=dates, links=links)
    if request.method == 'POST' and form.is_valid():
        allowed_keys = {f'qty_{link.product_id}' for link in links}
        if any(key.startswith('qty_') and key not in allowed_keys for key in request.POST):
            form.add_error(None, 'A selected product is no longer available. Refresh this page.')
        else:
            try:
                order = create_draft(request.user, location.pk,
                    forms.DateField().clean(form.cleaned_data['delivery_date']),
                    {link.product_id: form.cleaned_data[f'qty_{link.product_id}'] or 0 for link in links},
                    form.cleaned_data['customer_po_number'], form.cleaned_data['notes'])
                return redirect('order-detail', pk=order.pk)
            except ValidationError as exc:
                form.add_error(None, '; '.join(exc.messages))
    pricing_date = next((item.delivery_date for item in dates if item.delivery_date.isoformat() == form['delivery_date'].value()),
        dates[0].delivery_date if dates else timezone.localdate())
    if request.method != 'POST' and dates:
        form.initial['delivery_date'] = pricing_date.isoformat()
    rows = []
    try:
        book = PricingBook(location.customer, pricing_date, links=links)
        for link in links:
            rows.append((link, book.resolve(link.product), form[f'qty_{link.product_id}']))
    except ValidationError as exc:
        error = '; '.join(exc.messages)
    return render(request, 'bakery/order_form.html', {'form': form, 'rows': rows, 'location': location,
        'setup_error': error, 'has_dates': bool(dates), 'pricing_date': pricing_date,
        'categories': sorted({link.product.category for link in links if link.product.category}),
        'product_count': len(links), 'default_count': len(defaults),
        'default_scope': (request.POST if request.method == 'POST' else request.GET).get('catalog_scope') != 'full'
        and bool(defaults) and not any(
            value and key.startswith('qty_') and int(key[4:]) not in defaults for key, value in initial.items())})


@require_POST
@login_required
def order_default_product(request):
    location = request.POST.get('location', '')
    product = request.POST.get('product', '')
    if not location.isdecimal() or not product.isdecimal():
        return JsonResponse({'error': 'Choose a valid customer location and product.'}, status=400)
    try:
        ids = update_default_product(request.user, int(location), int(product), request.POST.get('action'))
    except ValidationError as exc:
        response = JsonResponse({'error': '; '.join(exc.messages)}, status=400)
    else:
        response = JsonResponse({'product_ids': sorted(ids), 'count': len(ids)})
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
def order_prices(request):
    chosen = request.GET.get('location', '')
    if not chosen.isdecimal():
        raise Http404
    location = get_object_or_404(ordering_locations_for(request.user).select_related('customer'), pk=chosen)
    try:
        day = forms.DateField().clean(request.GET.get('date'))
        dates = available_delivery_dates(location.customer, location, horizon=60)
        if day not in {item.delivery_date for item in dates}:
            raise ValidationError('Choose an available delivery date.')
        book = PricingBook(location.customer, day)
        prices = {str(product_id): (str(int(result.price * 100)) if result.price is not None else None)
                  for product_id, link in book.links.items() for result in [book.resolve(link.product)]}
    except ValidationError as exc:
        return JsonResponse({'error': '; '.join(exc.messages)}, status=400)
    if can_view_prices(request.user):
        payload = {'date': day.isoformat(), 'prices': prices}
    else:
        payload = {'date': day.isoformat(), 'availability': {key: value is not None for key, value in prices.items()}}
    response = JsonResponse(payload)
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
@never_cache
def order_list(request):
    opened_at = timezone.now()
    records = orders_for(request.user).select_related('customer', 'customer_location')
    form = DateFilter(request.GET)
    if form.is_valid() and form.cleaned_data['date']:
        records = records.filter(requested_delivery_date=form.cleaned_data['date'])
    elif form.errors:
        records = records.none()
    staff_view = is_office(request.user) or is_production(request.user)
    scope = request.GET.get('scope', 'pending' if staff_view else 'all')
    if scope == 'pending':
        records = records.exclude(status__in=[m.OrderStatus.DRAFT, m.OrderStatus.CANCELLED, m.OrderStatus.DELIVERED, m.OrderStatus.INVOICED])
    elif scope == 'approval':
        records = records.filter(status=m.OrderStatus.SUBMITTED, requires_approval=True)
    else:
        scope = 'all'
    delivery_sort = '-requested_delivery_date' if scope == 'all' else 'requested_delivery_date'
    records = records.order_by(delivery_sort, '-created_at', '-pk')
    total = (records.aggregate(value=Sum('total'))['value'] or Decimal('0')) if can_view_prices(request.user) else None
    if not form.errors and not request.GET.get('date') and scope in ('all', 'pending'):
        mark_orders_seen(request.user, opened_at)
    return render(request, 'bakery/orders.html', {'page': paginate(request, records), 'filter_form': form,
        'scope': scope,
        'selected_date': form.cleaned_data.get('date') if form.is_valid() else None,
        'order_count': records.count(), 'order_total': total, 'staff_view': staff_view})


@require_GET
@office_required
def order_notifications(request):
    response = JsonResponse({'has_new_orders': has_new_orders(request.user)})
    response['Cache-Control'] = 'private, no-store'
    return response


@login_required
@never_cache
def order_detail(request, pk):
    order = get_object_or_404(orders_for(request.user).select_related('customer', 'customer_location'), pk=pk)
    return _order_detail_response(request, order)


def _order_detail_response(request, order, fulfillment_form=None, status=200):
    lines = list(order.items.select_related('product').prefetch_related('product__id_mappings'))
    actions = [(status, m.OrderStatus(status).label) for status in TRANSITIONS.get(order.status, [])] if is_office(request.user) else []
    editable = is_office(request.user) and order.status in FULFILLMENT_STATUSES
    if editable and fulfillment_form is None:
        fulfillment_form = FulfillmentForm(order=order, lines=lines)
    rows = [(line, fulfillment_form[f'fulfilled_{line.pk}']) for line in lines] if editable else []
    custom_cake = m.CakeRequest.objects.filter(order=order).first()
    display_notes = order.notes
    if custom_cake and not can_view_prices(request.user):
        from bakery.services.cakes import order_notes
        display_notes = order_notes(custom_cake, include_prices=False, include_payment=not production_read_only(request.user))
    return render(request, 'bakery/order_detail.html', {'order': order, 'lines': lines,
        'custom_cake': custom_cake, 'display_notes': display_notes,
        'can_order': ordering_locations_for(request.user).filter(
            pk=order.customer_location_id, customer_id=order.customer_id).exists(),
        'actions': actions, 'changes': order.changes.select_related('user').order_by('-created_at'),
        'fulfillment_form': fulfillment_form, 'fulfillment_rows': rows}, status=status)


@require_POST
@office_required
def order_fulfillment(request, pk):
    order = get_object_or_404(m.Order.objects.select_related('customer', 'customer_location'), pk=pk)
    lines = list(order.items.all())
    form = FulfillmentForm(request.POST, order=order, lines=lines)
    if any(key.startswith('fulfilled_') and key not in form.fields for key in request.POST):
        form.add_error(None, 'The order items changed. Refresh the order and try again.')
    if form.is_valid():
        try:
            update_fulfillment(request.user, pk,
                {line.pk: form.cleaned_data[f'fulfilled_{line.pk}'] for line in lines},
                expected_updated_at=form.cleaned_data['updated_at'])
        except ValidationError as exc:
            form.add_error(None, exc)
            order.refresh_from_db()
        else:
            messages.success(request, 'Fulfillment quantities and order totals updated.')
            return redirect('order-detail', pk=pk)
    return _order_detail_response(request, order, fulfillment_form=form, status=400)


@require_POST
@login_required
def order_submit(request, pk):
    if production_read_only(request.user):
        raise PermissionDenied
    get_object_or_404(orders_for(request.user), pk=pk)
    try:
        order = submit_order(request.user, pk)
        messages.success(request, 'Order submitted. The bakery will review this late order.' if order.requires_approval else 'Order submitted to the bakery.')
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
    return redirect('order-detail', pk=pk)


@require_POST
@office_required
def order_status(request, pk):
    get_object_or_404(m.Order, pk=pk)
    try:
        change_status(request.user, pk, request.POST.get('status'))
        messages.success(request, 'Order status updated.')
    except ValidationError as exc:
        messages.error(request, '; '.join(exc.messages))
    return redirect('order-detail', pk=pk)


@login_required
def bake_plan(request):
    if not (is_office(request.user) or is_production(request.user)):
        raise PermissionDenied
    form = BakePlanFilter({'date': timezone.localdate().isoformat(), **request.GET.dict()})
    selected = form.cleaned_data.get('date') if form.is_valid() else None
    selected = selected or timezone.localdate()
    basis = 'delivery' if request.GET.get('basis') == 'delivery' else 'production'
    field = 'order__requested_delivery_date' if basis == 'delivery' else 'required_production_date'
    active = [m.OrderStatus.SUBMITTED, m.OrderStatus.CONFIRMED, m.OrderStatus.PRODUCTION, m.OrderStatus.READY_TO_PICK,
        m.OrderStatus.PICKED, m.OrderStatus.LOADED, m.OrderStatus.OUT_FOR_DELIVERY]
    base = m.OrderItem.objects.filter(order__status__in=active)
    category = form.cleaned_data.get('category', '') if form.is_valid() else ''
    if form.errors:
        base = base.none()
    elif category:
        base = base.filter(product__category=category)
    items = base.filter(**{field: selected}).select_related('product', 'order').prefetch_related('product__id_mappings') if not form.errors else base.none()
    grouped = {}
    cake_by_product = dict(m.CakeRequest.objects.filter(order__status__in=active).values_list('product_id', 'pk'))
    for item in items:
        key = (item.product_id, item.pack_size, item.unit_of_measure, item.units_per_tray)
        row = grouped.setdefault(key, {'product': item.product, 'cake_request_id': cake_by_product.get(item.product_id), 'pack_size': item.pack_size,
            'unit': item.unit_of_measure, 'units_per_tray': item.units_per_tray, 'quantity': 0,
            'approval_quantity': 0, 'units': 0, 'orders': set(), 'customers': set(), 'delivery_dates': set()})
        if item.order.requires_approval:
            row['approval_quantity'] += item.effective_quantity
        else:
            row['quantity'] += item.effective_quantity
            row['units'] += item.effective_quantity * item.pack_size
        row['orders'].add(item.order_id)
        row['customers'].add(item.order.customer_id)
        row['delivery_dates'].add(item.order.requested_delivery_date)
    rows = sorted(grouped.values(), key=lambda row: (row['product'].category.casefold(),
        row['product'].product_name.casefold(), row['unit'], row['pack_size'], row['product'].pk))
    for row in rows:
        row['trays'] = (row['units'] + row['units_per_tray'] - 1) // row['units_per_tray'] if row['units_per_tray'] else None
    upcoming = base.order_by(field).values_list(field, flat=True).distinct()[:30]
    return render(request, 'bakery/bake_plan.html', {'rows': rows, 'filter_form': form, 'selected_date': selected,
        'basis': basis, 'category': category, 'upcoming': upcoming, 'previous_date': selected - timedelta(days=1), 'next_date': selected + timedelta(days=1),
        'units_total': sum(row['units'] for row in rows), 'product_count': len({row['product'].pk for row in rows})})
