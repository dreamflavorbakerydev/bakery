from functools import wraps

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Sum
from django.http import HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from bakery import models as m
from bakery.services.access import is_accounting
from bakery.services.accounting import (
    FORMATS, LEGACY_FORMATS, create_export, delivered_orders, repeat_download, selection_digest,
    delivery_location, snapshot_location,
)
from bakery.views import paginate


def accounting_required(view):
    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not is_accounting(request.user):
            raise PermissionDenied
        response = view(request, *args, **kwargs)
        response['Cache-Control'] = 'private, no-store'
        return response
    return wrapped


class AccountingFilter(forms.Form):
    from_date = forms.DateField(label='Delivery from', required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    to_date = forms.DateField(label='Delivery through', required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    customer = forms.ModelChoiceField(queryset=m.Customer.objects.all(), required=False, empty_label='All customers')
    scope = forms.ChoiceField(label='Export status', choices=[('all', 'All delivered orders'), ('new', 'Not exported'),
        ('exported', 'Exported'), ('changed', 'Changed since export')], initial='all')
    q = forms.CharField(label='Order number', required=False, max_length=100)

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('from_date') and cleaned.get('to_date') and cleaned['from_date'] > cleaned['to_date']:
            raise forms.ValidationError('Delivery from must be on or before Delivery through.')
        return cleaned


def filter_values(form):
    values = dict(form.cleaned_data)
    values['customer'] = values['customer'].pk if values.get('customer') else None
    for name in ['from_date', 'to_date']:
        values[name] = values[name].isoformat() if values.get(name) else None
    return values


def attachment(batch, content, file_format):
    formats = FORMATS | LEGACY_FORMATS
    extension = formats[file_format][2]
    if len(content) >= 1024 * 1024:
        chunks = (content[offset:offset + 65536] for offset in range(0, len(content), 65536))
        response = StreamingHttpResponse(chunks, content_type=formats[file_format][1])
    else:
        response = HttpResponse(content, content_type=formats[file_format][1])
    response['Content-Disposition'] = f'attachment; filename="{batch.reference}.{extension}"'
    response['Cache-Control'] = 'private, no-store'
    response['X-Accounting-Export'] = str(batch.pk)
    return response


@accounting_required
def accounting(request):
    data = request.GET.copy()
    data.setdefault('scope', 'all')
    form = AccountingFilter(data)
    values = filter_values(form) if form.is_valid() else None
    records = delivered_orders(values) if values is not None else m.Order.objects.none()
    totals = records.aggregate(total=Sum('total'))
    count = records.count()
    token = signing.dumps({'filters': values, 'digest': selection_digest(records)}, salt='accounting-batch') if values is not None else ''
    page = paginate(request, records.select_related('customer', 'customer_location').order_by('-requested_delivery_date', 'pk'))
    for order in page:
        order.delivery_location = delivery_location({'location': order.customer_location.location_name,
            **snapshot_location(order.customer_location)})
        order.total_cents = int(order.total * 100)
        order.selection_token = signing.dumps({'id': order.pk, 'updated_at': order.updated_at.isoformat(),
            'revision': order.fulfillment_revision,
            'last_export_id': str(order.last_export_id) if order.last_export_id else None}, salt='accounting-order')
        order.export_changed = order.last_export_revision is not None and order.last_export_revision != order.fulfillment_revision
    response = render(request, 'bakery/accounting.html', {'filter_form': form, 'page': page, 'order_count': count,
        'fulfilled_total': totals['total'] or 0, 'batch_token': token})
    response['Cache-Control'] = 'private, no-store'
    return response


@require_POST
@accounting_required
def accounting_export(request):
    try:
        file_format = request.POST.get('file_format', 'xlsx')
        scope = request.POST.get('selection_scope', 'selected')
        if scope == 'all':
            data = signing.loads(request.POST.get('batch_token', ''), salt='accounting-batch', max_age=86400)
            batch, content = create_export(request.user, file_format,
                filters=data['filters'], expected_digest=data['digest'])
        elif scope == 'selected':
            selections = {}
            for token in request.POST.getlist('order'):
                data = signing.loads(token, salt='accounting-order', max_age=86400)
                if data['id'] in selections:
                    raise ValidationError('An order was selected more than once. Refresh and try again.')
                selections[data['id']] = {'updated_at': data['updated_at'], 'revision': data['revision'],
                                         'last_export_id': data['last_export_id']}
            batch, content = create_export(request.user, file_format, selections=selections)
        else:
            raise ValidationError('Choose selected orders or all matching orders.')
    except (signing.BadSignature, KeyError, TypeError):
        messages.error(request, 'The selection expired or is invalid. Refresh the accounting page and try again.')
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
    else:
        return attachment(batch, content, file_format)
    return redirect('accounting')


@accounting_required
def accounting_history(request):
    records = m.AccountingDownload.objects.select_related('batch').defer(
        'batch__excel_content', 'batch__csv_content', 'batch__detail_csv_content',
        'batch__settings_snapshot', 'batch__csv_errors').order_by('-created_at', '-pk')
    order = None
    if request.GET.get('order'):
        order = get_object_or_404(m.Order, pk=request.GET['order']) if request.GET['order'].isdigit() else None
        if order is None:
            records = records.none()
        else:
            records = records.filter(batch__entries__order=order)
    response = render(request, 'bakery/accounting_history.html', {'page': paginate(request, records), 'history_order': order})
    response['Cache-Control'] = 'private, no-store'
    return response


@accounting_required
def accounting_batch(request, batch_id):
    batch = get_object_or_404(m.AccountingExport.objects.defer('excel_content', 'csv_content', 'detail_csv_content'), pk=batch_id)
    entries = batch.entries.select_related('order').order_by('order_id')
    page = paginate(request, entries)
    for entry in page:
        entry.delivery_location = delivery_location(entry.snapshot)
    response = render(request, 'bakery/accounting_batch.html', {'batch': batch, 'page': page,
        'legacy_format': batch.settings_snapshot.get('schema_version', 1) < 2,
        'saved_legacy_csv': m.AccountingExport.objects.filter(pk=batch_id).exclude(csv_content='').exists(),
        'downloads': batch.downloads.order_by('-created_at', '-pk')[:50]})
    response['Cache-Control'] = 'private, no-store'
    return response


@require_POST
@accounting_required
def accounting_redownload(request, batch_id):
    get_object_or_404(m.AccountingExport.objects.only('id'), pk=batch_id)
    file_format = request.POST.get('file_format', 'xlsx')
    try:
        batch, content = repeat_download(request.user, batch_id, file_format)
    except ValidationError as exc:
        for message in exc.messages:
            messages.error(request, message)
        return redirect('accounting-batch', batch_id=batch_id)
    return attachment(batch, content, file_format)



@accounting_required
def accounting_settings(request):
    # Old bookmarks redirect to the data export page; no integration setup is needed.
    return redirect('accounting')
