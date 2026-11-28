from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client
from django.urls import reverse

from bakery import models as m
from bakery.services.catalog import catalog_links, default_product_ids, update_default_product
from bakery.services.orders import create_draft, submit_order, update_fulfillment, change_status
from bakery.services.accounting import create_export
from bakery.tests.test_foundation import FoundationFixture


class DefaultProductTests(FoundationFixture):
    def setUp(self):
        clock = patch('django.utils.timezone.now', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.client.force_login(self.user)
        self.peer = get_user_model().objects.create_user('same-location-customer')
        m.CustomerAccess.objects.create(user=self.peer, customer=self.customer, location=self.location)
        self.endpoint = reverse('order-default-product')
        m.ProductZonePrice.objects.create(product=self.restricted, zone=2, price='12.50', effective_date=date(2026, 1, 1))

    def update(self, product, action, location=None):
        return self.client.post(self.endpoint, {'location': (location or self.location).pk,
            'product': product.pk, 'action': action})

    def test_existing_office_selection_starts_default_but_full_catalog_is_available(self):
        self.assertEqual(default_product_ids(self.location), {self.product.pk})
        self.assertEqual({link.product_id for link in catalog_links(self.customer)}, {self.product.pk, self.restricted.pk})
        page = self.client.get(reverse('order-new'), {'location': self.location.pk})
        self.assertTrue(page.context['default_scope'])
        self.assertEqual(page.context['default_count'], 1)
        self.assertEqual(len(page.context['rows']), 2)
        self.assertContains(page, 'Default list')
        self.assertContains(page, 'Full catalog')
        self.assertFalse(m.LocationProductList.objects.exists())

    def test_add_remove_and_empty_list_persist_without_reverting_to_starter(self):
        self.assertEqual(self.update(self.restricted, 'add').json()['product_ids'], [self.product.pk, self.restricted.pk])
        self.update(self.product, 'remove')
        self.assertEqual(default_product_ids(self.location), {self.restricted.pk})
        self.update(self.restricted, 'remove')
        self.assertEqual(default_product_ids(self.location), set())
        self.assertTrue(m.LocationProductList.objects.filter(location=self.location).exists())
        page = self.client.get(reverse('order-new'), {'location': self.location.pk})
        self.assertFalse(page.context['default_scope'])
        self.assertEqual(len(page.context['rows']), 2)
        self.link.refresh_from_db()
        self.assertTrue(self.link.active)
        self.assertEqual(self.link.customer_sku, '0009')

    def test_list_is_shared_by_logins_at_same_location_and_isolated_from_sibling(self):
        self.update(self.restricted, 'add')
        peer = Client()
        peer.force_login(self.peer)
        self.assertEqual(peer.get(reverse('order-new'), {'location': self.location.pk}).context['default_count'], 2)
        peer.post(self.endpoint, {'location': self.location.pk, 'product': self.product.pk, 'action': 'remove'})
        self.assertEqual(default_product_ids(self.location), {self.restricted.pk})
        self.assertEqual(default_product_ids(self.second_location), {self.product.pk})
        self.assertFalse(m.LocationProductList.objects.filter(location=self.second_location).exists())

    def test_cannot_read_or_change_foreign_location_list(self):
        for location in [self.second_location, self.other_location]:
            self.assertEqual(self.update(self.restricted, 'add', location).status_code, 403)
            self.assertEqual(self.client.get(reverse('order-new'), {'location': location.pk}).status_code, 404)
        self.assertFalse(m.LocationProductList.objects.exists())
        with self.assertRaises(PermissionDenied):
            update_default_product(self.user, self.other_location.pk, self.product.pk, 'add')

    def test_default_membership_does_not_restrict_order_or_price_metadata(self):
        self.customer.catalog_mode = 'CUSTOM'
        self.customer.save()
        self.link.active = False
        self.link.save()
        self.assertEqual(default_product_ids(self.location), set())
        order = create_draft(self.user, self.location.pk, date(2026, 10, 6), {self.product.pk: 1, self.restricted.pk: 2})
        self.assertEqual(order.total, Decimal('46.00'))
        self.assertEqual(order.items.get(product=self.product).customer_sku, '0009')
        submit_order(self.user, order.pk)
        order.refresh_from_db()
        self.assertEqual(order.status, m.OrderStatus.SUBMITTED)

    def test_full_view_survives_validation_errors_and_reorder_outside_default(self):
        page = self.client.get(reverse('order-new'), {'location': self.location.pk, 'catalog_scope': 'full'})
        self.assertFalse(page.context['default_scope'])
        response = self.client.post(reverse('order-new'), {'location': self.location.pk, 'catalog_scope': 'full',
            'delivery_date': 'bad', f'qty_{self.restricted.pk}': 2})
        self.assertFalse(response.context['default_scope'])
        self.assertEqual(response.context['form'][f'qty_{self.restricted.pk}'].value(), '2')
        order = create_draft(self.user, self.location.pk, date(2026, 10, 6), {self.restricted.pk: 2})
        page = self.client.get(reverse('order-new'), {'location': self.location.pk, 'reorder': order.pk})
        self.assertFalse(page.context['default_scope'])
        self.assertEqual(page.context['form'][f'qty_{self.restricted.pk}'].value(), 2)

    def test_price_refresh_returns_full_catalog_and_rejects_unpriced_order(self):
        self.assertEqual(self.client.get(reverse('order-prices'), {'location': self.location.pk,
            'date': '2026-10-06'}).json()['prices'], {str(self.product.pk): '2100', str(self.restricted.pk): '1250'})
        unpriced = m.Product.objects.create(internal_product_code='UNPRICED-DEFAULT', product_name='Unpriced product')
        self.assertEqual(self.update(unpriced, 'add').status_code, 200)
        with self.assertRaisesRegex(ValidationError, 'no price'):
            create_draft(self.user, self.location.pk, date(2026, 10, 6), {unpriced.pk: 1})

    def test_inactive_and_custom_cake_products_cannot_be_added(self):
        self.restricted.active = False
        self.restricted.save()
        self.assertEqual(self.update(self.restricted, 'add').status_code, 400)
        cake_product = m.Product.objects.create(internal_product_code='BESPOKE', product_name='Bespoke cake')
        m.CakeRequest.objects.create(location=self.location, date_needed=date(2026, 10, 10), product=cake_product)
        self.assertEqual(self.update(cake_product, 'add').status_code, 400)
        self.assertNotIn(cake_product.pk, {link.product_id for link in catalog_links(self.customer)})
        self.assertFalse(m.LocationProductList.objects.exists())

    def test_per_product_updates_preserve_other_selections_and_do_not_create_orders(self):
        self.update(self.restricted, 'add')
        self.update(self.restricted, 'add')
        third = m.Product.objects.create(internal_product_code='THIRD-DEFAULT', product_name='Third product')
        update_default_product(self.peer, self.location.pk, third.pk, 'add')
        self.update(self.product, 'remove')
        self.assertEqual(default_product_ids(self.location), {self.restricted.pk, third.pk})
        self.assertEqual(m.LocationProductList.objects.get(location=self.location).products.count(), 2)
        self.assertFalse(m.Order.objects.exists())

    def test_routes_validate_action_ids_authentication_and_csrf(self):
        self.assertEqual(self.client.get(self.endpoint).status_code, 405)
        for data in [{}, {'location': self.location.pk, 'product': self.product.pk, 'action': 'replace'},
                     {'location': self.location.pk, 'product': 'nonsense', 'action': 'add'}]:
            self.assertEqual(self.client.post(self.endpoint, data).status_code, 400)
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.user)
        self.assertEqual(protected.post(self.endpoint, {'location': self.location.pk,
            'product': self.product.pk, 'action': 'add'}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.update(self.product, 'add').status_code, 302)
        self.assertFalse(m.LocationProductList.objects.exists())

    def test_deactivating_location_prevents_updates_and_product_hides_from_saved_list(self):
        self.update(self.restricted, 'add')
        self.restricted.active = False
        self.restricted.save()
        self.assertEqual(default_product_ids(self.location), {self.product.pk})
        self.location.active = False
        self.location.save()
        self.assertEqual(self.update(self.product, 'remove').status_code, 403)

    def test_customer_overrides_apply_in_both_views_and_survive_default_list_changes(self):
        for product, amount in [(self.product, '17.25'), (self.restricted, '9.50')]:
            m.CustomerPriceOverride.objects.create(customer=self.customer, product=product,
                override_price=amount, effective_date=date(2026, 1, 1))
        m.CustomerPriceOverride.objects.create(customer=self.other, product=self.product,
            override_price='0.01', effective_date=date(2026, 1, 1))
        for scope in ['default', 'full']:
            page = self.client.get(reverse('order-new'), {'location': self.location.pk, 'catalog_scope': scope})
            prices = {link.product_id: price for link, price, field in page.context['rows']}
            self.assertEqual(prices[self.product.pk].price, Decimal('17.25'))
            self.assertEqual(prices[self.restricted.pk].price, Decimal('9.50'))
            self.assertTrue(all(price.price_source == 'CUSTOMER_OVERRIDE' for price in prices.values()))
        self.update(self.restricted, 'add')
        self.update(self.product, 'remove')
        page = self.client.get(reverse('order-new'), {'location': self.location.pk})
        self.assertTrue(page.context['default_scope'])
        self.assertEqual(default_product_ids(self.location), {self.restricted.pk})
        self.assertEqual({link.product_id: price.price for link, price, field in page.context['rows']},
            {self.product.pk: Decimal('17.25'), self.restricted.pk: Decimal('9.50')})
        response = self.client.get(reverse('order-prices'), {'location': self.location.pk, 'date': '2026-10-06'})
        self.assertEqual(response.json()['prices'], {str(self.product.pk): '1725', str(self.restricted.pk): '950'})
        self.assertEqual(m.CustomerPriceOverride.objects.filter(customer=self.customer).count(), 2)

    def test_zero_expired_future_and_inactive_overrides_follow_delivery_date_in_full_catalog(self):
        m.CustomerPriceOverride.objects.create(customer=self.customer, product=self.restricted,
            override_price='0.00', effective_date=date(2026, 10, 6), expiration_date=date(2026, 10, 6))
        m.CustomerPriceOverride.objects.create(customer=self.customer, product=self.restricted,
            override_price='2.00', effective_date=date(2026, 10, 15))
        m.CustomerPriceOverride.objects.create(customer=self.customer, product=self.restricted,
            override_price='99.00', effective_date=date(2026, 1, 1), active=False)
        for day, cents in [('2026-10-06', '0'), ('2026-10-08', '1250'), ('2026-10-15', '200')]:
            response = self.client.get(reverse('order-prices'), {'location': self.location.pk, 'date': day})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['prices'][str(self.restricted.pk)], cents)
        self.update(self.restricted, 'add')
        order = create_draft(self.user, self.location.pk, date(2026, 10, 6), {self.restricted.pk: 2})
        self.assertEqual(order.total, 0)
        self.assertEqual(order.items.get().price_source, 'CUSTOMER_OVERRIDE')

    def test_override_outside_default_applies_without_zone_price_and_does_not_leak(self):
        m.ProductZonePrice.objects.filter(product=self.restricted, zone=2).delete()
        m.CustomerPriceOverride.objects.create(customer=self.other, product=self.restricted,
            override_price='1.00', effective_date=date(2026, 1, 1))
        with self.assertRaisesRegex(ValidationError, 'no price'):
            create_draft(self.user, self.location.pk, date(2026, 10, 6), {self.restricted.pk: 1})
        m.CustomerPriceOverride.objects.create(customer=self.customer, product=self.restricted,
            override_price='9.50', effective_date=date(2026, 1, 1))
        order = create_draft(self.user, self.location.pk, date(2026, 10, 6), {self.restricted.pk: 2})
        self.assertEqual(order.total, Decimal('19.00'))
        self.assertEqual(default_product_ids(self.location), {self.product.pk})

    def test_saved_override_prices_flow_through_fulfillment_print_and_accounting(self):
        for product, amount in [(self.product, '17.25'), (self.restricted, '9.50')]:
            m.CustomerPriceOverride.objects.create(customer=self.customer, product=product,
                override_price=amount, effective_date=date(2026, 1, 1))
        response = self.client.post(reverse('order-new'), {'location': self.location.pk, 'catalog_scope': 'full',
            'delivery_date': '2026-10-06', f'qty_{self.product.pk}': 2, f'qty_{self.restricted.pk}': 3,
            'unit_price': '0.01', 'total': '0.01'})
        order = m.Order.objects.get()
        self.assertRedirects(response, reverse('order-detail', args=[order.pk]))
        self.assertEqual(order.total, Decimal('63.00'))
        submit_order(self.user, order.pk)
        order.refresh_from_db()
        m.CustomerPriceOverride.objects.filter(customer=self.customer).update(override_price='99.00')
        office = get_user_model().objects.create_superuser('override-flow-office')
        order = update_fulfillment(office, order.pk,
            {line.pk: 1 if line.product_id == self.product.pk else 2 for line in order.items.all()},
            expected_updated_at=order.updated_at)
        self.assertEqual(order.total, Decimal('36.25'))
        detail = self.client.get(reverse('order-detail', args=[order.pk]))
        for amount in ['$17.25', '$9.50', '$36.25']:
            self.assertContains(detail, amount)
        self.assertContains(detail, 'Print order')
        for status in [m.OrderStatus.CONFIRMED, m.OrderStatus.PRODUCTION, m.OrderStatus.READY_TO_PICK, m.OrderStatus.DELIVERED]:
            order = change_status(office, order.pk, status)
        batch, content = create_export(office, 'data', selections={order.pk: {
            'updated_at': order.updated_at.isoformat(), 'revision': order.fulfillment_revision, 'last_export_id': None}})
        self.assertEqual(batch.total, Decimal('36.25'))
        lines = batch.entries.get().snapshot['lines']
        self.assertEqual({line['unit_price'] for line in lines}, {'17.25', '9.50'})
        self.assertEqual(sum(Decimal(line['amount']) for line in lines), Decimal('36.25'))

    def editor(self):
        return reverse('default-list-editor') + f'?location={self.location.pk}'

    def test_editor_saves_which_products_appear_on_future_orders(self):
        page = self.client.get(self.editor())
        self.assertEqual({link.product_id for link, checked in page.context['rows'] if checked}, {self.product.pk})
        self.assertContains(page, 'Save default list')
        self.assertContains(page, 'name="products"')
        self.assertNotContains(page, 'name="qty_')
        response = self.client.post(self.editor(), {'location': self.location.pk, 'products': [self.restricted.pk],
            'selection_token': page.context['form']['selection_token'].value()})
        self.assertRedirects(response, self.editor())
        self.assertEqual(default_product_ids(self.location), {self.restricted.pk})
        future = self.client.get(reverse('order-new'), {'location': self.location.pk})
        self.assertTrue(future.context['default_scope'])
        self.assertEqual({link.product_id for link, price, field in future.context['rows'] if link.is_default}, {self.restricted.pk})
        self.assertFalse(m.Order.objects.exists())
        self.price.refresh_from_db()
        self.assertEqual(self.price.price, Decimal('21.00'))

    def test_editor_allows_empty_list_and_works_without_delivery_calendar(self):
        self.rule.delete()
        page = self.client.get(self.editor())
        self.assertRedirects(self.client.post(self.editor(), {'location': self.location.pk,
            'selection_token': page.context['form']['selection_token'].value()}), self.editor())
        self.assertEqual(default_product_ids(self.location), set())
        self.assertTrue(m.LocationProductList.objects.filter(location=self.location).exists())
        self.assertEqual(len(self.client.get(self.editor()).context['rows']), 2)

    def test_editor_rejects_another_users_newer_list_without_overwriting_it(self):
        page = self.client.get(self.editor())
        update_default_product(self.peer, self.location.pk, self.restricted.pk, 'add')
        response = self.client.post(self.editor(), {'location': self.location.pk, 'products': [self.product.pk],
            'selection_token': page.context['form']['selection_token'].value()})
        self.assertContains(response, 'changed while you were editing')
        self.assertEqual(default_product_ids(self.location), {self.product.pk, self.restricted.pk})

    def test_editor_rejects_foreign_locations_tampered_tokens_and_invalid_products(self):
        page = self.client.get(self.editor())
        token = page.context['form']['selection_token'].value()
        for location in [self.second_location, self.other_location]:
            self.assertEqual(self.client.get(reverse('default-list-editor'), {'location': location.pk}).status_code, 404)
            self.assertEqual(self.client.post(self.editor(), {'location': location.pk, 'products': [self.product.pk],
                'selection_token': token}).status_code, 404)
        response = self.client.post(self.editor(), {'location': self.location.pk, 'products': [self.product.pk],
            'selection_token': token + 'tampered'})
        self.assertContains(response, 'expired or is invalid')
        response = self.client.post(self.editor(), {'location': self.location.pk, 'products': ['999999999'],
            'selection_token': token})
        self.assertContains(response, 'Select a valid choice')
        self.assertFalse(m.LocationProductList.objects.exists())
        peer = Client()
        peer.force_login(self.peer)
        response = peer.post(self.editor(), {'location': self.location.pk, 'products': [self.restricted.pk],
            'selection_token': token})
        self.assertContains(response, 'expired or is invalid')
        self.assertFalse(m.LocationProductList.objects.exists())

    def test_editor_requires_login_and_csrf(self):
        page = self.client.get(self.editor())
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.user)
        self.assertEqual(protected.post(self.editor(), {'location': self.location.pk,
            'selection_token': page.context['form']['selection_token'].value()}).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.editor()).status_code, 302)
