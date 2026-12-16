import csv
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models.deletion import ProtectedError
from django.test import Client
from django.urls import reverse
from openpyxl import load_workbook

from bakery import models as m
from bakery.services.accounting import create_export, delivered_orders, repeat_download, selection_digest, make_detail_csv
from bakery.services.orders import create_draft, submit_order, update_fulfillment
from bakery.tests.test_foundation import FoundationFixture


class AccountingTests(FoundationFixture):
    def setUp(self):
        clock = patch('django.utils.timezone.now', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.office = get_user_model().objects.create_user('accounting-office')
        self.office.user_permissions.add(Permission.objects.get(codename='office_access'))
        self.accountant = get_user_model().objects.create_user('accountant', first_name='Test', last_name='Accountant')
        self.accountant.groups.add(Group.objects.get(name='ACCOUNTING'))
        self.production = get_user_model().objects.create_user('accounting-production')
        self.production.user_permissions.add(Permission.objects.get(codename='production_access'))
        self.location.netsuite_customer_reference = 'Parent Customer : Store 01'
        self.location.save()
        self.product.netsuite_item_reference = 'BREAD-17'
        self.product.save()
        self.restricted.netsuite_item_reference = 'PASTRY-18'
        self.restricted.save()
        m.CustomerProduct.objects.create(customer=self.customer, product=self.restricted)
        m.ProductZonePrice.objects.create(product=self.restricted, zone=2, price='10.50', effective_date=date(2026, 1, 1))
        self.config = m.AccountingSettings.objects.get(pk=1)
        self.config.ar_account = '11000 Accounts Receivable'
        self.config.save()
        self.client.force_login(self.office)

    def order(self, status=m.OrderStatus.DELIVERED):
        order = create_draft(self.user, self.location.pk, date(2026, 10, 6),
                             {self.product.pk: 5, self.restricted.pk: 2}, po='PO-001')
        submit_order(self.user, order.pk)
        order.refresh_from_db()
        order.status = status
        order.save(update_fields=['status', 'updated_at'])
        return order

    def selections(self, *orders):
        result = {}
        for order in orders:
            order.refresh_from_db()
            last = order.accounting_exports.order_by('-pk').first()
            result[order.pk] = {'updated_at': order.updated_at.isoformat(), 'revision': order.fulfillment_revision,
                               'last_export_id': str(last.batch_id) if last else None}
        return result

    def fulfill(self, order, bread=3, pastry=2):
        return update_fulfillment(self.office, order.pk,
            {line.pk: bread if line.product_id == self.product.pk else pastry for line in order.items.all()},
            expected_updated_at=order.updated_at)

    def test_accounting_permissions_navigation_and_home_are_separate_from_customers(self):
        for user in [self.user, self.production]:
            self.client.force_login(user)
            for name in ['accounting', 'accounting-history', 'accounting-settings']:
                self.assertEqual(self.client.get(reverse(name)).status_code, 403)
            self.assertEqual(self.client.post(reverse('accounting-export')).status_code, 403)
        self.client.force_login(self.accountant)
        self.assertRedirects(self.client.get(reverse('dashboard')), reverse('accounting'))
        response = self.client.get(reverse('accounting'))
        self.assertContains(response, 'Accounting / Billing')
        self.assertNotContains(response, '>New order</a>')
        self.assertRedirects(self.client.get(reverse('accounting-settings')), reverse('accounting'))
        self.assertEqual(self.client.get(reverse('customers')).status_code, 403)
        with self.assertRaises(PermissionDenied):
            create_export(self.user, 'data', selections={})
        self.client.logout()
        self.assertEqual(self.client.get(reverse('accounting')).status_code, 302)

    def test_only_delivered_orders_are_eligible(self):
        orders = {status: self.order(status) for status in m.OrderStatus.values}
        response = self.client.get(reverse('accounting'), {'scope': 'all'})
        self.assertEqual(response.context['order_count'], 1)
        self.assertEqual(list(response.context['page'])[0].pk, orders[m.OrderStatus.DELIVERED].pk)
        with self.assertRaises(ValidationError):
            create_export(self.office, 'data', selections=self.selections(orders[m.OrderStatus.READY_TO_PICK]))
        self.assertFalse(m.AccountingDownload.objects.exists())

    def test_single_order_export_contains_every_line_and_uses_fulfilled_amounts(self):
        order = self.fulfill(self.order(), bread=3, pastry=0)
        batch, content = create_export(self.office, 'data', selections=self.selections(order))
        rows = list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
        self.assertEqual(len(rows), 2)
        by_product = {row['Product']: row for row in rows}
        self.assertEqual((by_product['Test bread']['Ordered quantity'], by_product['Test bread']['Fulfilled quantity']), ('5', '3'))
        self.assertEqual((by_product['Private pastry']['Fulfilled quantity'], by_product['Private pastry']['Fulfilled amount']), ('0', '0.00'))
        self.assertEqual(sum(Decimal(row['Fulfilled amount']) for row in rows), Decimal('63'))
        self.assertEqual(batch.total, Decimal('63'))
        self.assertEqual(batch.entries.get().snapshot['ordered_total'], '126.00')
        self.assertEqual(m.AccountingDownload.objects.count(), 1)
        order.refresh_from_db()
        self.assertEqual((order.status, order.total), (m.OrderStatus.DELIVERED, Decimal('63')))
        self.assertEqual(order.items.get(product=self.product).quantity, 5)
        response = self.client.get(reverse('accounting'))
        self.assertEqual(response.context['filter_form']['scope'].value(), 'all')
        self.assertEqual(response.context['order_count'], 1)
        self.assertContains(response, order.order_number)
        self.assertContains(response, '<span class="pill green">Exported</span>', html=True)
        response = self.client.get(reverse('accounting'), {'scope': 'new'})
        self.assertEqual(response.context['order_count'], 0)

    def test_data_export_repeats_external_order_key_and_uses_saved_prices(self):
        order = self.fulfill(self.order(), bread=3)
        self.price.price = 99
        self.price.save()
        batch, content = create_export(self.accountant, 'data', selections=self.selections(order))
        reader = csv.DictReader(StringIO(content.decode('utf-8-sig')))
        rows = list(reader)
        self.assertEqual(len(rows), 2)
        self.assertEqual({row['ExternalID'] for row in rows}, {f'DFB-ORDER-{order.pk}'})
        self.assertFalse(any('NetSuite' in column for column in reader.fieldnames))
        bread = next(row for row in rows if row['Product'] == 'Test bread')
        self.assertEqual((bread['Fulfilled quantity'], bread['Unit price'], bread['Fulfilled amount']), ('3', '21.00', '63.00'))
        self.assertEqual(sum(Decimal(row['Fulfilled amount']) for row in rows), batch.total)

    def test_downloads_need_no_netsuite_configuration(self):
        order = self.order()
        m.AccountingSettings.objects.all().delete()
        batch, content = create_export(self.office, 'data', selections=self.selections(order))
        rows = list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
        self.assertEqual(len(rows), 2)
        self.assertNotIn('Account', rows[0])
        self.assertNotIn('NetSuite customer', rows[0])
        self.assertNotIn('NetSuite item', rows[0])
        self.assertNotIn('Parent Customer : Store 01', content.decode('utf-8-sig'))
        self.assertNotIn('BREAD-17', content.decode('utf-8-sig'))
        self.assertEqual(sum(Decimal(row['Fulfilled amount']) for row in rows), batch.total)
        response = self.client.get(reverse('accounting'), {'scope': 'all'})
        self.assertNotContains(response, 'option value="csv"')
        self.assertNotContains(response, 'Export settings')
        _, excel = repeat_download(self.office, batch.pk, 'xlsx')
        workbook = load_workbook(BytesIO(excel))
        for sheet in workbook:
            headers = [cell.value for cell in sheet[4]]
            self.assertFalse(any('NetSuite' in str(value) for value in headers))

    def test_customer_codes_are_frozen_for_each_order_and_line(self):
        first, second = self.order(), self.order()
        second.customer, second.customer_location = self.other, self.other_location
        second.save()
        self.customer.customer_code = '00042'
        self.customer.save()
        batch, content = create_export(self.office, 'data', selections=self.selections(first, second))
        expected = {first.order_number: '00042', second.order_number: 'B001'}
        rows = list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
        self.assertEqual(len(rows), 4)
        self.assertEqual(list(rows[0])[2:5], ['Customer', 'Customer code', 'Location'])
        for row in rows:
            self.assertEqual(row['Customer code'], expected[row['Order']])

        self.customer.customer_code = None
        self.customer.save()
        self.assertEqual(repeat_download(self.office, batch.pk, 'data')[1], content)
        _, excel = repeat_download(self.office, batch.pk, 'xlsx')
        workbook = load_workbook(BytesIO(excel))
        for sheet in workbook:
            self.assertEqual([cell.value for cell in sheet[4][2:5]], ['Customer', 'Customer code', 'Location'])
            for row in sheet.iter_rows(min_row=5):
                self.assertEqual(row[3].value, expected[row[0].value])
                self.assertEqual(row[3].number_format, '@')
        workbook.close()

        _, fresh = create_export(self.office, 'data', selections=self.selections(first))
        self.assertEqual(next(csv.DictReader(StringIO(fresh.decode('utf-8-sig'))))['Customer code'], '')

    def test_location_is_the_selected_delivery_address_not_the_customer_name(self):
        self.customer.address = 'Wrong corporate address'
        self.customer.save()
        self.location.address = 'Wrong primary address'
        self.location.save()
        selected = self.second_location
        selected.location_name = self.customer.customer_name
        selected.address = '200 Delivery Ave'
        selected.city = 'Newark'
        selected.state = 'NJ'
        selected.zip = '07102'
        selected.location_code = 'STORE-02'
        selected.store_number = '002'
        selected.save()
        order = self.order()
        order.customer_location = selected
        order.save()
        batch, content = create_export(self.office, 'data', selections=self.selections(order))
        rows = list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
        for row in rows:
            self.assertEqual(row['Customer'], self.customer.customer_name)
            self.assertEqual(row['Location'], '200 Delivery Ave, Newark, NJ 07102')
            self.assertEqual(row['Store name'], self.customer.customer_name)
            self.assertEqual(row['Location ID'], str(selected.pk))
            self.assertEqual((row['Store code'], row['Store number']), ('STORE-02', '002'))
            self.assertEqual((row['Address'], row['City'], row['State'], row['ZIP']), ('200 Delivery Ave', 'Newark', 'NJ', '07102'))
        self.assertNotIn('Wrong corporate address', content.decode('utf-8-sig'))
        self.assertNotIn('Wrong primary address', content.decode('utf-8-sig'))
        _, excel = repeat_download(self.office, batch.pk, 'xlsx')
        workbook = load_workbook(BytesIO(excel))
        self.assertEqual(workbook['Orders']['E5'].value, '200 Delivery Ave, Newark, NJ 07102')
        self.assertEqual(workbook['Line items']['E5'].value, '200 Delivery Ave, Newark, NJ 07102')
        response = self.client.get(reverse('accounting'), {'scope': 'all'})
        self.assertContains(response, '200 Delivery Ave, Newark, NJ 07102')
        selected.address = 'Changed after export'
        selected.save()
        _, repeated = repeat_download(self.office, batch.pk, 'data')
        self.assertEqual(repeated, content)

    def test_original_legacy_files_remain_available_but_new_legacy_exports_are_disabled(self):
        order = self.order()
        batch, _ = create_export(self.office, 'data', selections=self.selections(order))
        original = 'Order,NetSuite customer,NetSuite item\r\nOLD-ORDER,Original customer,Original item\r\n'
        batch.detail_csv_content = original
        batch.csv_content = 'ExternalID,Customer,Item\r\nDFB-ORDER-1,Original customer,Original item\r\n'
        batch.settings_snapshot = {'schema_version': 1}
        batch.save(update_fields=['detail_csv_content', 'csv_content', 'settings_snapshot'])
        response = self.client.get(reverse('accounting-batch', args=[batch.pk]))
        self.assertContains(response, 'Download original legacy CSV')
        self.assertContains(response, 'original export saved in an earlier format')
        _, repeated = repeat_download(self.office, batch.pk, 'data')
        self.assertEqual(repeated, ('\ufeff' + original).encode('utf-8'))
        _, legacy = repeat_download(self.office, batch.pk, 'csv')
        self.assertEqual(legacy, ('\ufeff' + batch.csv_content).encode('utf-8'))
        with self.assertRaises(ValidationError):
            create_export(self.office, 'csv', selections=self.selections(order))

    def test_excel_has_original_and_fulfilled_line_data_with_numeric_money_and_text_identifiers(self):
        order = self.fulfill(self.order(), bread=3, pastry=0)
        _, content = create_export(self.office, 'xlsx', selections=self.selections(order))
        workbook = load_workbook(BytesIO(content))
        self.assertEqual(workbook.sheetnames, ['Orders', 'Line items'])
        rows = list(workbook['Line items'].iter_rows(min_row=5, values_only=True))
        self.assertEqual(len(rows), 2)
        bread = next(row for row in rows if row[8] == 'Test bread')
        self.assertEqual((bread[9], bread[11], bread[12], bread[13]), ('0009', 5, 3, 2))
        self.assertEqual((bread[16], bread[17], bread[18]), (21, 105, 63))
        self.assertEqual(workbook['Line items'].freeze_panes, 'C5')
        self.assertEqual(workbook['Orders']['J5'].value, 63)
        self.assertEqual(workbook['Line items']['J5'].data_type, 's')

    def test_full_skus_and_mapped_product_ids_are_frozen_in_csv_and_excel(self):
        self.link.customer_sku = '669423598725'
        self.link.save()
        self.restricted.sku = '000123456789'
        self.restricted.save()
        for identifier in ['000101', '000102']:
            m.ProductIdMapping.objects.create(product=self.product, sku='669423598725', external_product_id=identifier)
        order = self.fulfill(self.order(), bread=3, pastry=0)
        batch, content = create_export(self.office, 'data', selections=self.selections(order))
        rows = list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
        self.assertNotIn('Product code', rows[0])
        self.assertEqual([row['SKU'] for row in rows], ['669423598725', '000123456789'])
        self.assertEqual([row['Product ID'] for row in rows], ['000101, 000102', ''])
        self.assertEqual(rows[0]['Fulfilled amount'], '63.00')
        m.ProductIdMapping.objects.filter(product=self.product).delete()
        m.ProductIdMapping.objects.create(product=self.product, external_product_id='CHANGED', sku='OTHER')
        _, repeat = repeat_download(self.office, batch.pk, 'data')
        self.assertEqual(content, repeat)
        _, excel = repeat_download(self.office, batch.pk, 'xlsx')
        workbook = load_workbook(BytesIO(excel))
        sheet = workbook['Line items']
        self.assertEqual(sheet['K4'].value, 'Product ID')
        self.assertEqual(sheet['K5'].value, '000101, 000102')
        for coordinate, expected in [('J5', '669423598725'), ('J6', '000123456789')]:
            self.assertEqual(sheet[coordinate].value, expected)
            self.assertEqual(sheet[coordinate].data_type, 's')
            self.assertEqual(sheet[coordinate].number_format, '@')
        self.assertEqual(sheet['S5'].value, 63)
        workbook.close()

    def test_legacy_snapshot_keeps_product_code_in_saved_and_alternate_formats(self):
        order = self.order()
        batch, _ = create_export(self.office, 'data', selections=self.selections(order))
        entry = batch.entries.get()
        entry.snapshot.pop('customer_code')
        for line in entry.snapshot['lines']:
            line.pop('product_id')
            line['product_code'] = 'LEGACY-MASTER-CODE'
        entry.save()
        batch.detail_csv_content = make_detail_csv([entry.snapshot])
        batch.save()
        _, content = repeat_download(self.office, batch.pk, 'data')
        rows = list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
        self.assertEqual(rows[0]['Product code'], 'LEGACY-MASTER-CODE')
        self.assertEqual(rows[0]['Customer code'], '')
        self.assertNotIn('Product ID', rows[0])
        _, excel = repeat_download(self.office, batch.pk, 'xlsx')
        workbook = load_workbook(BytesIO(excel))
        self.assertEqual(workbook['Line items']['K4'].value, 'Product code')
        self.assertEqual(workbook['Line items']['K5'].value, 'LEGACY-MASTER-CODE')
        for sheet in workbook:
            self.assertIsNone(sheet[5][3].value)
        workbook.close()

    def test_all_matching_export_crosses_pagination_and_keeps_every_order_line(self):
        first = self.order()
        orders = [m.Order(order_number=f'BULK-{index:04d}', customer=self.customer, customer_location=self.location,
            order_date=first.order_date, requested_delivery_date=first.requested_delivery_date,
            required_production_date=first.required_production_date, status=m.OrderStatus.DELIVERED,
            subtotal=21, total=21) for index in range(65)]
        m.Order.objects.bulk_create(orders)
        m.OrderItem.objects.bulk_create([m.OrderItem(order=order, product=self.product, quantity=1,
            unit_price=21, line_total=21, product_name='Bulk bread', unit_of_measure='case', pack_size=6,
            price_source='ZONE_2', required_production_date=first.required_production_date) for order in orders])
        self.order(m.OrderStatus.READY_TO_PICK)
        response = self.client.get(reverse('accounting'), {'scope': 'new', 'customer': self.customer.pk,
            'from_date': '2026-10-06', 'to_date': '2026-10-06'})
        self.assertEqual(len(response.context['page']), 30)
        self.assertEqual(response.context['order_count'], 66)
        next_page = self.client.get(reverse('accounting'), {'page': 2})
        self.assertEqual(next_page.context['order_count'], 66)
        self.assertEqual(len(next_page.context['page']), 30)
        response = self.client.post(reverse('accounting-export'), {'selection_scope': 'all', 'file_format': 'data',
            'batch_token': response.context['batch_token']})
        self.assertEqual(response.status_code, 200)
        rows = list(csv.DictReader(StringIO(response.content.decode('utf-8-sig'))))
        self.assertEqual((len(rows), len({row['Order'] for row in rows})), (67, 66))
        batch = m.AccountingExport.objects.get()
        self.assertEqual((batch.order_count, batch.total), (66, Decimal('1491')))

    def test_every_repeat_download_is_logged_and_preserves_the_exact_original_bytes(self):
        order = self.order()
        batch, original = create_export(self.office, 'xlsx', selections=self.selections(order))
        self.fulfill(order, bread=1, pastry=0)
        for _ in range(2):
            _, repeated = repeat_download(self.accountant, batch.pk, 'xlsx')
            self.assertEqual(repeated, original)
        events = list(batch.downloads.order_by('pk'))
        self.assertEqual([event.is_repeat for event in events], [False, True, True])
        self.assertEqual(events[-1].user_name, 'Test Accountant')
        self.assertEqual(batch.entries.get().snapshot['total'], '126.00')
        _, other_format = repeat_download(self.accountant, batch.pk, 'data')
        rows = list(csv.DictReader(StringIO(other_format.decode('utf-8-sig'))))
        self.assertEqual(sum(Decimal(row['Fulfilled amount']) for row in rows), Decimal('126'))
        order.refresh_from_db()
        self.assertEqual(order.total, Decimal('21'))

    def test_large_batch_exports_one_thousand_complete_orders(self):
        orders = [m.Order(order_number=f'LARGE-{index:05d}', customer=self.customer, customer_location=self.location,
            order_date=date(2026, 10, 5), requested_delivery_date=date(2026, 10, 6),
            required_production_date=date(2026, 10, 5), status=m.OrderStatus.DELIVERED,
            subtotal=126, total=126) for index in range(1000)]
        m.Order.objects.bulk_create(orders, batch_size=200)
        lines = []
        for order in orders:
            for product, quantity, price in [(self.product, 5, Decimal('21')), (self.restricted, 2, Decimal('10.50'))]:
                lines.append(m.OrderItem(order=order, product=product, quantity=quantity, unit_price=price,
                    line_total=quantity * price, product_name=product.product_name, unit_of_measure='case',
                    price_source='ZONE_2', required_production_date=date(2026, 10, 5)))
        m.OrderItem.objects.bulk_create(lines, batch_size=200)
        records = delivered_orders({'scope': 'all'})
        batch, content = create_export(self.accountant, 'data', filters={'scope': 'all'},
                                       expected_digest=selection_digest(records))
        rows = list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
        self.assertEqual((batch.order_count, len(rows), len({row['Order'] for row in rows})), (1000, 2000, 1000))
        self.assertEqual(sum(Decimal(row['Fulfilled amount']) for row in rows), Decimal('126000'))
        self.assertEqual(batch.entries.count(), 1000)
        _, excel = repeat_download(self.accountant, batch.pk, 'xlsx')
        workbook = load_workbook(BytesIO(excel), read_only=True)
        self.assertEqual(sum(1 for _ in workbook['Line items'].iter_rows(min_row=5)), 2000)

    def test_fulfillment_changes_flag_exported_orders_and_a_new_export_captures_latest_values(self):
        order = self.order()
        old, _ = create_export(self.office, 'data', selections=self.selections(order))
        self.assertFalse(delivered_orders({'scope': 'new'}).exists())
        order = self.fulfill(order, bread=2)
        response = self.client.get(reverse('accounting'), {'scope': 'changed'})
        self.assertEqual(response.context['order_count'], 1)
        self.assertContains(response, 'Changed since export')
        self.assertTrue(delivered_orders({'scope': 'changed'}).exists())
        new, _ = create_export(self.office, 'data', selections=self.selections(order))
        self.assertEqual(new.total, Decimal('63'))
        self.assertEqual(old.entries.get().snapshot['total'], '126.00')
        self.assertFalse(delivered_orders({'scope': 'changed'}).exists())
        self.assertTrue(delivered_orders({'scope': 'exported'}).exists())
        self.assertContains(self.client.get(reverse('order-detail', args=[order.pk])), '$63.00')

    def test_stale_selections_and_double_exports_are_rejected_without_a_history_entry(self):
        order = self.order()
        selected = self.selections(order)
        self.fulfill(order, bread=2)
        with self.assertRaises(ValidationError):
            create_export(self.office, 'data', selections=selected)
        self.assertFalse(m.AccountingDownload.objects.exists())
        selected = self.selections(order)
        create_export(self.office, 'data', selections=selected)
        with self.assertRaises(ValidationError):
            create_export(self.office, 'data', selections=selected)
        self.assertEqual(m.AccountingDownload.objects.count(), 1)

    def test_stale_bulk_selection_and_tampered_or_empty_requests_do_not_export(self):
        order = self.order()
        digest = selection_digest(delivered_orders({'scope': 'new'}))
        self.fulfill(order, bread=2)
        with self.assertRaises(ValidationError):
            create_export(self.office, 'data', filters={'scope': 'new'}, expected_digest=digest)
        for data in [{}, {'selection_scope': 'all', 'batch_token': 'invalid'}, {'order': ['tampered']}]:
            self.assertEqual(self.client.post(reverse('accounting-export'), data).status_code, 302)
        self.assertFalse(m.AccountingExport.objects.exists())
        self.assertFalse(m.AccountingDownload.objects.exists())

    def test_zero_fulfillment_is_retained_in_csv_and_excel(self):
        order = self.fulfill(self.order(), bread=3, pastry=0)
        batch, content = create_export(self.office, 'data', selections=self.selections(order))
        self.assertEqual(len(list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))), 2)
        order = self.fulfill(order, bread=0, pastry=0)
        zero, content = create_export(self.office, 'data', selections=self.selections(order))
        self.assertEqual(zero.total, 0)
        rows = list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(Decimal(row['Fulfilled amount']) == 0 for row in rows))
        _, excel = repeat_download(self.office, zero.pk, 'xlsx')
        self.assertEqual(load_workbook(BytesIO(excel))['Orders']['J5'].value, 0)

    def test_generation_failure_rolls_back_export_and_download_history(self):
        order = self.order()
        with patch('bakery.services.accounting.make_excel', side_effect=ValidationError('Could not generate workbook')):
            with self.assertRaises(ValidationError):
                create_export(self.office, 'xlsx', selections=self.selections(order))
        self.assertFalse(m.AccountingExport.objects.exists())
        self.assertFalse(m.AccountingExportOrder.objects.exists())
        self.assertFalse(m.AccountingDownload.objects.exists())

    def test_download_routes_require_post_and_csrf_and_history_is_order_specific(self):
        first, second = self.order(), self.order()
        batch, _ = create_export(self.office, 'data', selections=self.selections(first))
        endpoint = reverse('accounting-redownload', args=[batch.pk])
        self.assertEqual(self.client.get(endpoint).status_code, 405)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.office)
        self.assertEqual(csrf.post(endpoint, {'file_format': 'data'}).status_code, 403)
        self.assertEqual(self.client.post(endpoint, {'file_format': 'data'}).status_code, 200)
        self.assertEqual(m.AccountingDownload.objects.count(), 2)
        self.assertContains(self.client.get(reverse('accounting-history'), {'order': first.pk}), batch.reference)
        self.assertNotContains(self.client.get(reverse('accounting-history'), {'order': second.pk}), batch.reference)
        with self.assertRaises(ProtectedError):
            first.delete()

    def test_old_settings_url_redirects_and_does_not_modify_references(self):
        endpoint = reverse('accounting-settings')
        self.assertRedirects(self.client.get(endpoint), reverse('accounting'))
        self.assertRedirects(self.client.post(endpoint, {'action': 'mapping', 'record': self.product.pk,
            'reference': 'NEW-ITEM'}), reverse('accounting'))
        self.product.refresh_from_db()
        self.assertEqual(self.product.netsuite_item_reference, 'BREAD-17')
        self.assertFalse(m.MasterDataChange.objects.filter(source='accounting:mapping').exists())

    def test_untrusted_text_is_not_interpreted_as_spreadsheet_formulas(self):
        order = self.order()
        m.OrderItem.objects.filter(order=order, product=self.product).update(product_name='=1+1')
        batch, content = create_export(self.office, 'data', selections=self.selections(order))
        self.assertIn("'=1+1", content.decode('utf-8-sig'))
        _, content = repeat_download(self.office, batch.pk, 'xlsx')
        workbook = load_workbook(BytesIO(content))
        self.assertEqual(workbook['Line items']['I5'].value, '=1+1')
        self.assertEqual(workbook['Line items']['I5'].data_type, 's')

    def test_invalid_date_filters_do_not_show_unfiltered_orders(self):
        self.order()
        for filters in [{'from_date': 'invalid'}, {'from_date': '2026-10-07', 'to_date': '2026-10-06'}]:
            response = self.client.get(reverse('accounting'), {'scope': 'all', **filters})
            self.assertTrue(response.context['filter_form'].errors)
            self.assertEqual(response.context['order_count'], 0)

    def test_large_download_response_streams_the_complete_saved_file(self):
        from bakery.accounting_views import attachment
        batch, _ = create_export(self.office, 'data', selections=self.selections(self.order()))
        payload = b'x' * (5 * 1024 * 1024 + 23)
        response = attachment(batch, payload, 'data')
        self.assertTrue(response.streaming)
        chunks = list(response.streaming_content)
        self.assertTrue(all(len(chunk) <= 65536 for chunk in chunks))
        self.assertEqual(b''.join(chunks), payload)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertIn(batch.reference, response['Content-Disposition'])
