import csv
import hashlib
import io
from datetime import date
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, OuterRef, Subquery
from django.db.models import Prefetch, prefetch_related_objects
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from bakery import models as m
from bakery.services.access import is_accounting


FORMATS = {'data': ('Accounting CSV', 'text/csv; charset=utf-8', 'items.csv'),
           'xlsx': ('Excel workbook', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'xlsx')}
LEGACY_FORMATS = {'csv': ('Original legacy CSV', 'text/csv; charset=utf-8', 'netsuite.csv')}
ITEM_HEADERS = ['Order', 'ExternalID', 'Customer', 'Location', 'Delivery date', 'Order date', 'PO / reference',
                'Product', 'SKU', 'Product ID', 'Ordered quantity', 'Fulfilled quantity', 'Short quantity',
                'Unit', 'Pack size', 'Unit price', 'Ordered amount', 'Fulfilled amount',
                'Order line ID', 'Store name', 'Location ID', 'Store code', 'Store number',
                'Address', 'City', 'State', 'ZIP']


def require_accounting(user):
    if not is_accounting(user):
        raise PermissionDenied


def snapshot_location(location):
    return {'location_id': str(location.pk), 'location_code': location.location_code,
            'store_number': location.store_number, 'address': location.address,
            'city': location.city, 'state': location.state, 'zip': location.zip}


def delivery_location(snapshot):
    region = ' '.join(value.strip() for value in [snapshot.get('state', ''), snapshot.get('zip', '')] if value.strip())
    city_region = ', '.join(value.strip() for value in [snapshot.get('city', ''), region] if value.strip())
    address = ', '.join(value.strip() for value in [snapshot.get('address', ''), city_region] if value.strip())
    return address or snapshot.get('location', '')


def location_columns(snapshot):
    return [snapshot.get('location', ''), snapshot.get('location_id', ''), snapshot.get('location_code', ''),
            snapshot.get('store_number', ''), snapshot.get('address', ''), snapshot.get('city', ''),
            snapshot.get('state', ''), snapshot.get('zip', '')]


def delivered_orders(filters=None):
    filters = filters or {}
    latest = m.AccountingExportOrder.objects.filter(order_id=OuterRef('pk')).order_by('-pk')
    records = m.Order.objects.filter(status=m.OrderStatus.DELIVERED).annotate(
        last_export_id=Subquery(latest.values('batch_id')[:1]),
        last_export_at=Subquery(latest.values('batch__created_at')[:1]),
        last_export_revision=Subquery(latest.values('fulfillment_revision')[:1]))
    if filters.get('from_date'):
        records = records.filter(requested_delivery_date__gte=filters['from_date'])
    if filters.get('to_date'):
        records = records.filter(requested_delivery_date__lte=filters['to_date'])
    if filters.get('customer'):
        records = records.filter(customer_id=filters['customer'])
    if filters.get('q'):
        records = records.filter(order_number__icontains=filters['q'])
    scope = filters.get('scope', 'new')
    if scope == 'new':
        records = records.filter(last_export_id__isnull=True)
    elif scope == 'changed':
        records = records.filter(last_export_id__isnull=False).exclude(fulfillment_revision=F('last_export_revision'))
    elif scope == 'exported':
        records = records.filter(last_export_id__isnull=False, fulfillment_revision=F('last_export_revision'))
    return records.order_by('pk')


def selection_digest(records):
    digest = hashlib.sha256()
    for pk, revision, updated_at, export_id in records.values_list(
            'pk', 'fulfillment_revision', 'updated_at', 'last_export_id').iterator(chunk_size=2000):
        digest.update(f'{pk}:{revision}:{updated_at.isoformat()}:{export_id}\n'.encode())
    return digest.hexdigest()


def snapshot_order(order):
    lines = []
    for line in order.items.all():
        amount = line.unit_price * line.effective_quantity
        if amount != line.line_total:
            raise ValidationError(f'{order.order_number} has inconsistent line totals. Review fulfillment before exporting.')
        lines.append({'id': line.pk, 'product': line.product_name,
            'sku': line.customer_sku or line.product.sku or line.upc or '',
            'product_id': ', '.join(dict.fromkeys(mapping.external_product_id for mapping in line.product.id_mappings.all())),
            'ordered': line.quantity, 'fulfilled': line.effective_quantity,
            'unit': line.unit_of_measure, 'pack_size': line.pack_size,
            'unit_price': str(line.unit_price), 'ordered_amount': str(line.unit_price * line.quantity),
            'amount': str(amount)})
    total = sum((Decimal(line['amount']) for line in lines), Decimal('0'))
    if not lines or total != order.total:
        raise ValidationError(f'{order.order_number} has inconsistent totals. Review the order before exporting.')
    return {'id': order.pk, 'order_number': order.order_number, 'external_id': f'DFB-ORDER-{order.pk}',
        'customer': order.customer.customer_name, 'location': order.customer_location.location_name,
        **snapshot_location(order.customer_location),
        'delivery_date': order.requested_delivery_date.isoformat(), 'order_date': order.order_date.isoformat(),
        'po': order.customer_po_number, 'revision': order.fulfillment_revision,
        'total': str(total), 'ordered_total': str(sum((Decimal(line['ordered_amount']) for line in lines), Decimal('0'))),
        'lines': lines}


def item_rows(snapshots):
    for order in snapshots:
        for line in order['lines']:
            yield [order['order_number'], order['external_id'], order['customer'], delivery_location(order),
                order['delivery_date'], order['order_date'], order['po'], line['product'], line['sku'],
                line.get('product_id', line.get('product_code', '')), line['ordered'], line['fulfilled'], line['ordered'] - line['fulfilled'],
                line['unit'], line['pack_size'], Decimal(line['unit_price']), Decimal(line['ordered_amount']),
                Decimal(line['amount']), str(line['id']), *location_columns(order)]


def safe_csv(value):
    if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


def item_headers(snapshots):
    headers = ITEM_HEADERS.copy()
    # Alternate formats of historical batches must describe their saved identifiers.
    if any('product_id' not in line and 'product_code' in line
           for order in snapshots for line in order['lines']):
        headers[9] = 'Product code'
    return headers


def make_detail_csv(snapshots):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(item_headers(snapshots))
    writer.writerows([safe_csv(value) for value in row] for row in item_rows(snapshots))
    return stream.getvalue()


def make_excel(batch, snapshots):
    if len(snapshots) > 1048572 or sum(len(order['lines']) for order in snapshots) > 1048572:
        raise ValidationError('The Excel worksheet limit was reached. Use Accounting CSV for a larger batch or narrow the filters.')
    workbook = Workbook(write_only=True)
    workbook.properties.created = batch.created_at.replace(tzinfo=None)
    workbook.properties.modified = workbook.properties.created
    def sheet(name, headers, rows, money_columns, date_columns=()):
        target = workbook.create_sheet(name)
        target.freeze_panes = 'C5'
        for index, heading in enumerate(headers, 1):
            width = 46 if heading == 'Location' else 24
            target.column_dimensions[get_column_letter(index)].width = width if 'quantity' not in heading.lower() else 19
        target.append([f'Dream Flavor Bakery | {name}'])
        target.append([batch.reference, f'Generated {timezone.localtime(batch.created_at):%Y-%m-%d %H:%M %Z}',
                       f'Fulfilled total: ${batch.total:,.2f}'])
        target.append(['Original quantities are retained for reference. Billable amounts use fulfilled quantities only.'])
        head = []
        for value in headers:
            cell = WriteOnlyCell(target, value=value)
            cell.font = Font(name='Calibri', size=11, bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='213A36')
            cell.alignment = Alignment(wrap_text=True, vertical='center')
            head.append(cell)
        target.row_dimensions[4].height = 32
        target.append(head)
        count = 4
        for row in rows:
            count += 1
            if count > 1048576:
                raise ValidationError('The Excel worksheet limit was reached. Use Accounting CSV for a larger batch or narrow the filters.')
            cells = []
            for column, value in enumerate(row, 1):
                cell = WriteOnlyCell(target)
                if isinstance(value, str) and column not in date_columns:
                    cell.value = ILLEGAL_CHARACTERS_RE.sub('', value)
                    cell.data_type = 's'
                    cell.number_format = '@'
                else:
                    cell.value = date.fromisoformat(value) if column in date_columns else value
                cell.font = Font(name='Calibri', size=11)
                cell.alignment = Alignment(wrap_text=True, vertical='top')
                if column in money_columns:
                    cell.number_format = '$#,##0.00;[Red]($#,##0.00)'
                elif column in date_columns:
                    cell.number_format = 'mm/dd/yyyy'
                cells.append(cell)
            target.row_dimensions[count].height = max(30, min(100, max(len(str(value)) // 22 + 1 for value in row) * 15))
            target.append(cells)
        target.auto_filter.ref = f'A4:{get_column_letter(len(headers))}{count}'
    order_rows = ([order['order_number'], order['external_id'], order['customer'], delivery_location(order),
        order['delivery_date'], order['order_date'], order['po'], Decimal(order['ordered_total']),
        Decimal(order['total']), *location_columns(order)] for order in snapshots)
    sheet('Orders', ['Order', 'ExternalID', 'Customer', 'Location', 'Delivery date', 'Order date', 'PO / reference',
                     'Ordered amount', 'Fulfilled amount', 'Store name', 'Location ID', 'Store code', 'Store number',
                     'Address', 'City', 'State', 'ZIP'], order_rows, (8, 9), (5, 6))
    sheet('Line items', item_headers(snapshots), item_rows(snapshots), (16, 17, 18), (5, 6))
    output = io.BytesIO()
    workbook.save(output)
    return output.getvalue()


def _file_content(batch, snapshots, file_format):
    if file_format == 'csv':
        if not batch.csv_content:
            raise ValidationError('This export has no original legacy CSV. Download Accounting CSV or Excel instead.')
        return ('\ufeff' + batch.csv_content).encode('utf-8')
    if file_format == 'data':
        if not batch.detail_csv_content:
            batch.detail_csv_content = make_detail_csv(snapshots)
            batch.save(update_fields=['detail_csv_content'])
        return ('\ufeff' + batch.detail_csv_content).encode('utf-8')
    if not batch.excel_content:
        batch.excel_content = make_excel(batch, snapshots)
        batch.save(update_fields=['excel_content'])
    return bytes(batch.excel_content)


def user_name(user):
    return user.get_full_name() or user.username


@transaction.atomic
def create_export(user, file_format, *, selections=None, filters=None, expected_digest=None):
    require_accounting(user)
    if file_format not in FORMATS:
        raise ValidationError('Choose a supported download format.')
    records = delivered_orders(filters if selections is None else {'scope': 'all'})
    if selections is not None:
        if not selections:
            raise ValidationError('Select at least one order, or choose all matching orders.')
        records = records.filter(pk__in=selections)
    orders = list(records.select_for_update(of=('self',)).select_related('customer', 'customer_location'))
    if not orders:
        raise ValidationError('No delivered orders match this selection.')
    if selections is not None:
        latest_ids = dict(records.values_list('pk', 'last_export_id'))
        if {order.pk for order in orders} != set(selections) or any(
                order.updated_at.isoformat() != selections[order.pk]['updated_at'] or
                order.fulfillment_revision != selections[order.pk]['revision'] or
                (str(latest_ids[order.pk]) if latest_ids[order.pk] else None) != selections[order.pk]['last_export_id']
                for order in orders):
            raise ValidationError('The selected orders changed or were already exported. Refresh the accounting page before exporting.')
    else:
        if selection_digest(records) != expected_digest:
            raise ValidationError('The matching orders changed. Refresh the accounting page before exporting.')
    snapshots = []
    for offset in range(0, len(orders), 200):
        group = orders[offset:offset + 200]
        prefetch_related_objects(group, Prefetch('items', queryset=m.OrderItem.objects.select_related('product')
            .prefetch_related('product__id_mappings').order_by('pk')))
        snapshots.extend(snapshot_order(order) for order in group)
        for order in group:
            order._prefetched_objects_cache.clear()
    batch = m.AccountingExport.objects.create(created_by=user, created_by_name=user_name(user),
        order_count=len(orders), total=sum((Decimal(order['total']) for order in snapshots), Decimal('0')),
        settings_snapshot={'schema_version': 2})
    m.AccountingExportOrder.objects.bulk_create([m.AccountingExportOrder(batch=batch, order=order,
        fulfillment_revision=order.fulfillment_revision, snapshot=snapshot) for order, snapshot in zip(orders, snapshots)], batch_size=200)
    content = _file_content(batch, snapshots, file_format)
    m.AccountingDownload.objects.create(batch=batch, user=user, user_name=user_name(user), file_format=file_format)
    return batch, content


@transaction.atomic
def repeat_download(user, batch_id, file_format):
    require_accounting(user)
    if file_format not in FORMATS and file_format not in LEGACY_FORMATS:
        raise ValidationError('Choose a supported download format.')
    field = {'csv': 'csv_content', 'data': 'detail_csv_content', 'xlsx': 'excel_content'}[file_format]
    batch = m.AccountingExport.objects.select_for_update().only(
        'id', 'created_at', 'total', 'csv_errors', 'settings_snapshot', field).get(pk=batch_id)
    snapshots = [] if getattr(batch, field) else [entry.snapshot for entry in batch.entries.order_by('order_id')]
    content = _file_content(batch, snapshots, file_format)
    m.AccountingDownload.objects.create(batch=batch, user=user, user_name=user_name(user),
                                       file_format=file_format, is_repeat=True)
    return batch, content
