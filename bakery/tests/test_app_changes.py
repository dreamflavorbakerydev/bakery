import tempfile
from datetime import date
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from bakery import models as m
from bakery.services.app_changes import HEADERS, PRODUCT_SHEET, import_app_changes
from bakery.services.imports import ImportFailure
from bakery.services.orders import create_draft
from bakery.services.pricing import resolve_price
from bakery.tests.test_foundation import FoundationFixture


class AppChangesTests(FoundationFixture):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'App changes.xlsx'
        self.day = date(2026, 10, 6)
        for product, sku in [(self.product, '000123456789'), (self.restricted, '000987654321')]:
            product.sku = sku
            product.save()
            m.ProductIdMapping.objects.create(product=product, external_product_id='231068', sku=sku)
        with patch('django.utils.timezone.now', return_value=self.now):
            self.order = create_draft(self.user, self.location.pk, date(2026, 10, 6), {self.product.pk: 2})
        self.retired = m.Product.objects.create(internal_product_code='OLD', product_name='Nelson only', category='Old category')
        m.ProductSourceRecord.objects.create(product=self.retired, source_key='old', workbook='DFB_Products_Nelson.xlsx',
                                            sheet='dbo_Products', row_number=2)
        self.old_override = m.CustomerPriceOverride.objects.create(customer=self.customer, product=self.retired,
            effective_date=date(2026, 1, 1), override_price='1.00')
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = PRODUCT_SHEET
        sheet.append(HEADERS)
        for number, (identifier, sku, name, price) in enumerate([
                (231068, self.product.sku, 'Updated bread', 21),
                (231068, self.restricted.sku, 'Updated pastry', 22),
                (100, None, 'No barcode', 5), (101, None, 'Needs price', None)], 2):
            sheet.append([identifier, name, sku, 'Large', 'Bread', price, price, price,
                          None, None, None, f'=+F{number}', f'=+G{number}', f'=+H{number}', 2, None])
        sheet = workbook.create_sheet('Customer Overrides')
        sheet.append(['Customer/Project', 'Description', 'Item', 'Sales Price'])
        sheet.append([self.customer.customer_name, 'Cake variation one', 231068, 19])
        sheet.append([self.customer.customer_name, 'Cake variation two', 231068, 19])
        workbook.save(self.path)
        workbook.close()

    def edit(self, callback):
        workbook = load_workbook(self.path)
        callback(workbook)
        workbook.save(self.path)
        workbook.close()

    def test_dry_run_does_not_change_products_prices_overrides_or_orders(self):
        counts = [model.objects.count() for model in (m.Product, m.ProductZonePrice, m.CustomerPriceOverride, m.MasterDataChange)]
        result = import_app_changes(self.path, self.day)
        self.assertEqual(result['new_products'], 2)
        self.assertEqual(result['customer_overrides'], 2)
        self.assertEqual(counts, [model.objects.count() for model in (m.Product, m.ProductZonePrice, m.CustomerPriceOverride, m.MasterDataChange)])
        self.product.refresh_from_db()
        self.assertEqual(self.product.product_name, 'Test bread')
        self.assertEqual(self.order.total, 42)

    def test_authoritative_replacement_preserves_history_and_is_idempotent(self):
        result = import_app_changes(self.path, self.day, dry_run=False, actor=self.user)
        self.assertEqual(result['active_products'], 3)
        self.retired.refresh_from_db()
        self.assertFalse(self.retired.active)
        self.old_override.refresh_from_db()
        self.assertEqual(self.old_override.expiration_date, date(2026, 10, 5))
        self.product.refresh_from_db()
        self.assertEqual(self.product.product_name, 'Updated bread')
        self.assertIsNone(self.product.units_per_tray)
        self.assertEqual(self.product.source_record.values['_formulas']['Return Price 1'], '=+F2')
        self.assertEqual(self.product.source_record.values['CostPrice'], 2)
        for product in [self.product, self.restricted]:
            self.assertEqual(resolve_price(self.customer, product, self.day).price, 19)
        self.assertEqual(resolve_price(self.customer, self.product, date(2026, 10, 5)).price, 21)
        blank = m.ProductIdMapping.objects.get(external_product_id='100')
        self.assertEqual(blank.sku, '')
        self.assertTrue(blank.product.active)
        from bakery.services.accounting import snapshot_order
        with patch('django.utils.timezone.now', return_value=self.now):
            new_order = create_draft(self.user, self.location.pk, self.day, {blank.product_id: 1})
        exported = snapshot_order(new_order)['lines'][0]
        self.assertEqual(exported['sku'], '')
        self.assertEqual(exported['product_id'], '100')
        self.client.force_login(self.user)
        from django.urls import reverse
        catalog = self.client.get(reverse('catalog', args=[self.customer.pk]), {'q': 'No barcode'})
        self.assertNotContains(catalog, blank.product.internal_product_code)
        self.assertFalse(m.ProductIdMapping.objects.get(external_product_id='101').product.active)
        self.order.refresh_from_db()
        self.assertEqual(self.order.total, 42)
        self.assertEqual(self.order.items.get().product_name, 'Test bread')
        audit_count = m.MasterDataChange.objects.count()
        repeated = import_app_changes(self.path, self.day, dry_run=False, actor=self.user)
        self.assertEqual(repeated['changes'], [])
        self.assertEqual(audit_count, m.MasterDataChange.objects.count())

    def test_conflicting_overrides_and_unknown_customers_roll_back(self):
        self.edit(lambda w: w['Customer Overrides'].__setitem__('D3', 18))
        with self.assertRaisesRegex(ImportFailure, 'conflicting duplicate'):
            import_app_changes(self.path, self.day, dry_run=False)
        self.assertEqual(m.Product.objects.count(), 3)
        self.edit(lambda w: w['Customer Overrides'].__setitem__('A3', 'Unknown customer'))
        with self.assertRaisesRegex(ImportFailure, 'customer does not match'):
            import_app_changes(self.path, self.day, dry_run=False)
        self.assertEqual(m.Product.objects.count(), 3)

    def test_unsupported_formula_and_duplicate_identity_are_rejected(self):
        self.edit(lambda w: w[PRODUCT_SHEET].__setitem__('L2', '=SUM(F2:H2)'))
        with self.assertRaisesRegex(ImportFailure, 'unsupported formula'):
            import_app_changes(self.path, self.day, dry_run=False)
        self.edit(lambda w: w[PRODUCT_SHEET].__setitem__('L2', '=+F2'))
        self.edit(lambda w: w[PRODUCT_SHEET].__setitem__('C3', self.product.sku))
        with self.assertRaisesRegex(ImportFailure, 'Duplicate Product ID / SKU'):
            import_app_changes(self.path, self.day, dry_run=False)

    def test_future_prices_stop_replacement(self):
        m.ProductZonePrice.objects.create(product=self.product, zone=1, price=10, effective_date=date(2027, 1, 1))
        with self.assertRaisesRegex(ImportFailure, 'Future price periods'):
            import_app_changes(self.path, self.day, dry_run=False)

    def test_shared_sku_does_not_merge_distinct_product_ids(self):
        def append(workbook):
            sheet = workbook[PRODUCT_SHEET]
            row = [cell.value for cell in sheet[2]]
            row[0], row[1] = 102, 'Different product sharing a SKU'
            row[11:14] = ['=+F6', '=+G6', '=+H6']
            sheet.append(row)
        self.edit(append)
        import_app_changes(self.path, self.day, dry_run=False)
        shared = list(m.Product.objects.filter(sku=self.product.sku))
        self.assertEqual(len(shared), 2)
        self.assertEqual(set(m.ProductIdMapping.objects.filter(product__in=shared).values_list('external_product_id', flat=True)),
                         {'231068', '102'})

    def test_late_validation_error_rolls_back_all_changes(self):
        self.edit(lambda w: w[PRODUCT_SHEET].__setitem__('B5', 'x' * 201))
        from django.core.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            import_app_changes(self.path, self.day, dry_run=False)
        self.product.refresh_from_db()
        self.assertEqual(self.product.product_name, 'Test bread')
        self.assertEqual(m.Product.objects.count(), 3)
