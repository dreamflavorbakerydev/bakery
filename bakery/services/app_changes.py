"""Authoritative, audited product and customer-price replacement from App Changes."""
import hashlib
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from openpyxl import load_workbook

from bakery import models as m
from bakery.services.audit import record_change, snapshot
from bakery.services.imports import ImportFailure, integer, money

CATEGORIES = ('Cake DFB', 'Arcania', 'Fine Pastry', 'Grocery', 'Bread', 'Cakes')
PRODUCT_SHEET = 'Product List 10-24-26 '
HEADERS = ['Product ID', 'Product Name', 'Sku', 'Size', 'Category',
           'Price Zone 1', 'Price Zone 2', 'Price Zone 3', 'Retail Price 1', 'Retail Price 2',
           'Retail Price 3', 'Return Price 1', 'Return Price 2', 'Return Price 3', 'CostPrice', 'UnitsPerTray']


def identifier(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        raise ValueError('An identifier cannot be a Boolean.')
    if isinstance(value, (int, float)):
        value = str(integer(value))
    value = str(value).strip()
    if len(value) > 64:
        raise ValueError('Identifiers must be at most 64 characters.')
    return value


def customer_key(value):
    return re.sub(r'[^a-z0-9]', '', unicodedata.normalize('NFKD', str(value)).casefold())


def read_workbook(path):
    workbook = load_workbook(path, read_only=True, data_only=False)
    try:
        sheet = workbook[PRODUCT_SHEET]
        if list(next(sheet.values)) != HEADERS:
            raise ImportFailure('Product sheet headers differ from the verified App Changes layout.')
        products, seen = [], set()
        for cells in sheet.iter_rows(min_row=2, max_col=16):
            if all(cell.value is None for cell in cells):
                continue
            number = cells[0].row
            raw = dict(zip(HEADERS, [cell.value for cell in cells]))
            values, formulas = raw.copy(), {}
            for cell in cells:
                if cell.data_type != 'f':
                    continue
                column = cell.column
                expected = f'=+{"FGH"[column - 12]}{number}' if 12 <= column <= 14 else None
                if cell.value != expected:
                    raise ImportFailure(f'Product row {number}: unsupported formula {cell.coordinate}.')
                formulas[HEADERS[column - 1]] = cell.value
                values[HEADERS[column - 1]] = cells[column - 7].value
            try:
                product_id, sku = identifier(values['Product ID']), identifier(values['Sku'])
                if not product_id or not values['Product Name']:
                    raise ValueError('Product ID and product name are required.')
                key = (product_id, sku)
                if key in seen:
                    raise ValueError('Duplicate Product ID / SKU pair.')
                seen.add(key)
                category = str(values['Category'] or '').strip()
                if category not in CATEGORIES:
                    raise ValueError('Category must be one of the six verified categories.')
                tray = integer(values['UnitsPerTray']) if values['UnitsPerTray'] is not None else None
                if tray is not None and tray < 1:
                    raise ValueError('UnitsPerTray must be positive or blank.')
                prices = {}
                for zone in range(1, 4):
                    group = [values[f'{prefix}{zone}'] for prefix in ('Price Zone ', 'Retail Price ', 'Return Price ')]
                    group = tuple(money(value) if value is not None else None for value in group)
                    if any(value is not None and value < 0 for value in group):
                        raise ValueError('Prices cannot be negative.')
                    if group[0] is None and any(value is not None for value in group[1:]):
                        raise ValueError('Retail and return prices require a zone ordering price.')
                    prices[zone] = group
                if values['CostPrice'] is not None and money(values['CostPrice']) < 0:
                    raise ValueError('Cost cannot be negative.')
                products.append({'row': number, 'key': key, 'name': str(values['Product Name']).strip(),
                    'size': str(values['Size']) if values['Size'] is not None else '', 'category': category, 'tray': tray, 'prices': prices,
                    'values': {**values, '_formulas': formulas}})
            except (ValueError, ArithmeticError) as exc:
                raise ImportFailure(f'Product row {number}: {exc}') from exc
        if not products:
            raise ImportFailure('No products found; refusing to replace an empty catalog.')
        overrides = []
        sheet = workbook['Customer Overrides']
        if list(next(sheet.values)) != ['Customer/Project', 'Description', 'Item', 'Sales Price']:
            raise ImportFailure('Unexpected Customer Overrides headers.')
        for number, row in enumerate(sheet.iter_rows(min_row=2, max_col=4, values_only=True), 2):
            if all(value is None for value in row):
                continue
            try:
                customer, description, product_id, price = row
                product_id, price = identifier(product_id), money(price)
                if not customer or not product_id or price < 0:
                    raise ValueError('Customer, Product ID and nonnegative price are required.')
                overrides.append({'row': number, 'customer': str(customer).strip(), 'product_id': product_id,
                                  'price': price, 'description': str(description or '')})
            except (ValueError, ArithmeticError) as exc:
                raise ImportFailure(f'Override row {number}: {exc}') from exc
        if not overrides:
            raise ImportFailure('No customer overrides found; refusing an empty replacement.')
        return products, overrides
    except KeyError as exc:
        raise ImportFailure(f'Missing required worksheet: {exc}') from exc
    finally:
        workbook.close()


def save_audited(obj, source, actor, report, label, **values):
    before = snapshot(obj) if obj.pk else {}
    changes = {key: {'before': before.get(key), 'after': str(value) if value is not None else None}
               for key, value in values.items() if not obj.pk or getattr(obj, key) != value}
    if not changes:
        return
    for key, value in values.items():
        setattr(obj, key, value)
    obj.full_clean()
    obj.save()
    record_change(obj, before, source, actor)
    report['changes'].append({'model': obj._meta.model_name, 'id': obj.pk, 'label': label, 'fields': changes})


def retire(price, day, save):
    if price.effective_date >= day:
        save(price, active=False)
    else:
        save(price, expiration_date=day - timedelta(days=1))


def set_price(model, lookup, values, day, save):
    current = list(model.objects.filter(**lookup, active=True, effective_date__lte=day).filter(
        Q(expiration_date__isnull=True) | Q(expiration_date__gte=day)))
    if len(current) > 1:
        raise ImportFailure('Overlapping current prices must be resolved before replacement.')
    if current and all(getattr(current[0], key) == value for key, value in values.items()) and current[0].expiration_date is None:
        return
    for price in current:
        if price.effective_date < day:
            retire(price, day, save)
    price = model.objects.filter(**lookup, effective_date=day).first() or model(**lookup, effective_date=day)
    save(price, **values, active=True, expiration_date=None)


def import_app_changes(path, effective_date, *, dry_run=True, actor=None):
    products, overrides = read_workbook(path)
    report = {'dry_run': dry_run, 'effective_date': str(effective_date), 'product_rows': len(products),
              'new_products': 0, 'removed_products': [], 'override_rows': len(overrides), 'changes': []}
    source = f'app-changes:{Path(path).name}'[:255]
    with transaction.atomic():
        # Lock the product set so replacement cannot race another catalog replacement.
        list(m.Product.objects.select_for_update().values_list('pk', flat=True))
        ordinary = m.Product.objects.filter(cake_request__isnull=True)
        for model in (m.ProductZonePrice, m.CustomerPriceOverride):
            if model.objects.filter(product__in=ordinary, active=True, effective_date__gt=effective_date).exists():
                raise ImportFailure('Future price periods exist; reconcile them before importing.')
        by_customer = defaultdict(list)
        for customer in m.Customer.objects.all():
            by_customer[customer_key(customer.customer_name)].append(customer)
        desired = {}
        for row in overrides:
            customers = by_customer[customer_key(row['customer'])]
            if len(customers) != 1:
                raise ImportFailure(f"Override row {row['row']}: customer does not match exactly one account.")
            key = (customers[0].pk, row['product_id'])
            if key in desired and desired[key] != row['price']:
                raise ImportFailure(f"Override row {row['row']}: conflicting duplicate customer / Product ID prices.")
            desired[key] = row['price']
        known_ids = {row['key'][0] for row in products}
        if any(key[1] not in known_ids for key in desired):
            raise ImportFailure('An override refers to a Product ID absent from the product sheet.')
        retained, by_id = set(), defaultdict(list)
        duplicate_skus = Counter(row['key'][1] for row in products if row['key'][1])
        for row in products:
            product_id, sku = row['key']
            mapping = m.ProductIdMapping.objects.select_related('product').filter(external_product_id=product_id, sku=sku).first()
            product = mapping.product if mapping else m.Product(internal_product_code='APP-' + hashlib.sha256(
                f'{product_id}|{sku}'.encode()).hexdigest()[:24], pack_size=1, unit_of_measure='item')
            if product.pk in retained or (product.pk and m.CakeRequest.objects.filter(product=product).exists()):
                raise ImportFailure('A product identity is reused or belongs to a bespoke cake.')
            if not product.pk:
                report['new_products'] += 1
            def save(obj, **values):
                save_audited(obj, source, actor, report, f'{product_id} / {sku}', **values)
            save(product, product_name=row['name'], sku=sku, upc=sku, size=row['size'], category=row['category'],
                 units_per_tray=row['tray'], sort_order=row['row'] - 2,
                 active=all(row['prices'][zone][0] is not None for zone in (1, 2, 3)))
            retained.add(product.pk)
            by_id[product_id].append(product)
            mapping = mapping or m.ProductIdMapping(product=product)
            save(mapping, external_product_id=product_id, sku=sku)
            record = m.ProductSourceRecord.objects.filter(product=product).first() or m.ProductSourceRecord(
                product=product, source_key=f'app-changes:{product_id}|{sku}')
            save(record, workbook=Path(path).name, sheet=PRODUCT_SHEET, row_number=row['row'], values=row['values'],
                 review_notes='Duplicate source SKU: retain separate products.' if sku and duplicate_skus[sku] > 1 else '')
            for zone, (price, retail, returned) in row['prices'].items():
                lookup = {'product': product, 'zone': zone}
                if price is not None:
                    set_price(m.ProductZonePrice, lookup, {'price': price, 'retail_price': retail, 'return_price': returned}, effective_date, save)
                else:
                    for old in m.ProductZonePrice.objects.filter(**lookup, active=True).filter(
                            Q(expiration_date__isnull=True) | Q(expiration_date__gte=effective_date)):
                        retire(old, effective_date, save)
        for product in ordinary.exclude(pk__in=retained).filter(active=True, source_record__isnull=False):
            report['removed_products'].append({'id': product.pk, 'name': product.product_name})
            save_audited(product, source, actor, report, product.product_name, active=False)
        for product in m.Product.objects.filter(cake_request__isnull=False).exclude(category='Cakes'):
            save_audited(product, source, actor, report, 'Bespoke cake category', category='Cakes')
        wanted_pairs = set()
        for (customer_id, product_id), price in desired.items():
            for product in by_id[product_id]:
                wanted_pairs.add((customer_id, product.pk))
                def save(obj, **values):
                    if not obj.pk and isinstance(obj, m.CustomerPriceOverride):
                        obj.created_by = actor
                    save_audited(obj, source, actor, report, f'Customer {customer_id} / Product ID {product_id}', **values)
                set_price(m.CustomerPriceOverride, {'customer_id': customer_id, 'product': product},
                          {'override_price': price}, effective_date, save)
        current = m.CustomerPriceOverride.objects.filter(product__in=ordinary, active=True, effective_date__lte=effective_date).filter(
            Q(expiration_date__isnull=True) | Q(expiration_date__gte=effective_date))
        for old in current:
            if (old.customer_id, old.product_id) not in wanted_pairs:
                retire(old, effective_date, lambda obj, **values: save_audited(
                    obj, source, actor, report, 'Removed workbook override', **values))
        report['active_products'] = m.Product.objects.filter(pk__in=retained, active=True).count()
        report['customer_overrides'] = len(wanted_pairs)
        report['categories'] = sorted({row['category'] for row in products})
        if dry_run:
            transaction.set_rollback(True)
    return report
