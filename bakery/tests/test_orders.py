from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client
from django.urls import reverse

from bakery import models as m
from bakery.services.orders import (
    create_draft, submit_order, change_status, update_fulfillment, FULFILLMENT_STATUSES,
)
from bakery.tests.test_foundation import FoundationFixture


class OrderingTests(FoundationFixture):
    def setUp(self):
        self.clock = patch('django.utils.timezone.now', return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.delivery = date(2026, 10, 6)
        self.office = get_user_model().objects.create_user('order-office')
        self.office.user_permissions.add(Permission.objects.get(codename='office_access'))
        self.production = get_user_model().objects.create_user('order-production')
        self.production.user_permissions.add(Permission.objects.get(codename='production_access'))
        self.product.units_per_tray = 12
        self.product.save()
        self.client.force_login(self.user)

    def draft(self, qty=3):
        return create_draft(self.user, self.location.pk, self.delivery, {self.product.pk: qty})

    def test_production_reads_pending_and_completed_orders_across_customers(self):
        pending = submit_order(self.user, self.draft().pk)
        pending.notes = 'Leave at receiving desk'
        pending.save()
        completed = self.draft()
        completed.customer, completed.customer_location = self.other, self.other_location
        completed.status = m.OrderStatus.DELIVERED
        completed.requested_delivery_date = self.delivery + timedelta(days=2)
        completed.save()
        draft = self.draft()
        cancelled = submit_order(self.user, self.draft().pk)
        change_status(self.office, cancelled.pk, m.OrderStatus.CANCELLED)
        self.client.force_login(self.production)
        url = reverse('orders')
        page = self.client.get(url)
        self.assertContains(page, f'href="{url}">Orders')
        self.assertContains(page, 'Pending orders')
        self.assertContains(page, 'Print orders')
        self.assertContains(page, self.customer.customer_name)
        self.assertContains(page, pending.order_number)
        self.assertNotContains(page, completed.order_number)
        history = self.client.get(url, {'scope': 'all'})
        self.assertContains(history, self.other.customer_name)
        self.assertContains(history, completed.order_number)
        self.assertContains(history, pending.order_number)
        for hidden in (draft, cancelled):
            self.assertNotContains(history, hidden.order_number)
            self.assertEqual(self.client.get(reverse('order-detail', args=[hidden.pk])).status_code, 404)
        filtered = self.client.get(url, {'scope': 'all', 'date': completed.requested_delivery_date.isoformat()})
        self.assertContains(filtered, completed.order_number)
        self.assertNotContains(filtered, pending.order_number)
        detail = self.client.get(reverse('order-detail', args=[pending.pk]))
        self.assertContains(detail, 'Leave at receiving desk')
        self.assertContains(detail, self.product.product_name)
        self.assertContains(detail, 'Print order')
        for response in (page, history, detail, self.client.get(reverse('order-detail', args=[completed.pk]))):
            for text in ('$', 'New order', 'Reorder', 'Update order status', 'Adjust fulfillment quantities',
                         '<th>Total</th>', '<th>Unit price</th>', 'Accounting export history'):
                self.assertNotContains(response, text)

    def test_production_assignments_do_not_grant_order_writes(self):
        m.CustomerAccess.objects.create(user=self.production, customer=self.customer, location=self.location)
        self.client.force_login(self.production)
        draft = self.draft()
        order = submit_order(self.user, self.draft().pk)
        data = {'location': self.location.pk, 'delivery_date': self.delivery.isoformat(),
                f'qty_{self.product.pk}': 1}
        self.assertNotContains(self.client.get(reverse('order-detail', args=[order.pk])), 'Reorder')
        self.assertEqual(self.client.get(reverse('order-new'), {**data, 'reorder': order.pk}).status_code, 403)
        self.assertEqual(self.client.post(reverse('order-new'), data).status_code, 403)
        self.assertEqual(self.client.get(reverse('order-prices'), data).status_code, 404)
        self.assertEqual(self.client.get(reverse('default-list-editor'), data).status_code, 404)
        self.assertEqual(self.client.post(reverse('order-default-product'), {
            'location': self.location.pk, 'product': self.product.pk, 'action': 'add'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('order-submit', args=[draft.pk])).status_code, 403)
        for status in (m.OrderStatus.CANCELLED, m.OrderStatus.CONFIRMED):
            self.assertEqual(self.client.post(reverse('order-status', args=[order.pk]), {'status': status}).status_code, 403)
        with self.assertRaises(PermissionDenied):
            create_draft(self.production, self.location.pk, self.delivery, {self.product.pk: 1})
        with self.assertRaises(PermissionDenied):
            submit_order(self.production, draft.pk)
        self.assertEqual(m.Order.objects.count(), 2)
        draft.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual((draft.status, order.status), (m.OrderStatus.DRAFT, m.OrderStatus.SUBMITTED))

    def test_staff_ordering_uses_active_location_assignments(self):
        admin = get_user_model().objects.create_superuser('order-admin')
        new = reverse('order-new')
        data = {'location': self.location.pk, 'delivery_date': self.delivery.isoformat(),
                f'qty_{self.product.pk}': 2}
        for staff in (self.office, admin):
            with self.subTest(user=staff.username):
                self.client.force_login(staff)
                page = self.client.get(reverse('orders'))
                self.assertContains(page, f'href="{new}"', count=2)
                self.assertContains(page, 'Print orders')
                self.assertContains(self.client.get(new), 'No active locations assigned')
                self.assertEqual(self.client.post(new, data).status_code, 404)
                with self.assertRaises(PermissionDenied):
                    create_draft(staff, self.location.pk, self.delivery, {self.product.pk: 2})

                access = m.CustomerAccess.objects.create(user=staff, customer=self.customer, location=self.location)
                self.assertRedirects(self.client.get(new), f'{new}?location={self.location.pk}')
                catalog = self.client.get(reverse('catalog', args=[self.customer.pk]))
                self.assertContains(catalog, 'Start an order', count=1)
                self.assertEqual(self.client.get(new, {'location': self.second_location.pk}).status_code, 404)
                m.CustomerAccess.objects.create(user=staff, customer=self.customer, location=self.second_location)
                locations = self.client.get(new).context['locations']
                self.assertCountEqual(locations, [self.location, self.second_location])

                response = self.client.post(new, data)
                order = m.Order.objects.get(created_by=staff)
                detail = reverse('order-detail', args=[order.pk])
                submit = reverse('order-submit', args=[order.pk])
                self.assertRedirects(response, detail)
                self.assertContains(self.client.get(detail), 'Submit order')
                access.active = False
                access.save()
                self.assertNotContains(self.client.get(detail), 'Submit order')
                self.assertEqual(self.client.post(submit).status_code, 403)
                order.refresh_from_db()
                self.assertEqual(order.status, m.OrderStatus.DRAFT)
                access.active = True
                access.save()
                self.assertRedirects(self.client.post(submit), detail)
                reorder = {'location': self.location.pk, 'reorder': order.pk}
                self.assertEqual(self.client.get(new, reorder).status_code, 200)
                access.active = False
                access.save()
                self.assertEqual(self.client.get(new, reorder).status_code, 404)
                self.assertNotContains(self.client.get(detail), 'Reorder')
                change_status(staff, order.pk, m.OrderStatus.CONFIRMED)

    def test_order_numbers_are_short_sequential_and_stable(self):
        first = self.draft()
        second = self.draft()
        self.assertEqual(first.order_number, f'B-{first.pk:06d}')
        self.assertEqual(second.order_number, f'B-{second.pk:06d}')
        self.assertEqual(second.pk, first.pk + 1)
        number = first.order_number
        submit_order(self.user, first.pk)
        change_status(self.office, first.pk, m.OrderStatus.CANCELLED)
        first.refresh_from_db()
        self.assertEqual(first.order_number, number)
        third = self.draft()
        self.assertEqual(third.order_number, f'B-{second.pk + 1:06d}')

    def test_failed_order_creation_does_not_leave_a_number_or_partial_order(self):
        with patch('bakery.models.OrderItem.objects.bulk_create', side_effect=ValidationError('Test rollback')):
            with self.assertRaises(ValidationError):
                self.draft()
        self.assertFalse(m.Order.objects.exists())
        self.assertFalse(m.OrderChangeLog.objects.exists())
        order = self.draft()
        self.assertEqual(order.order_number, f'B-{order.pk:06d}')

    def test_new_order_notification_is_per_office_user_and_clears_on_orders(self):
        office = Client()
        office.force_login(self.office)
        other = get_user_model().objects.create_superuser('second-office')
        other_client = Client()
        other_client.force_login(other)
        endpoint = reverse('order-notifications')
        first = self.draft()
        older_draft = self.draft()
        self.assertFalse(office.get(endpoint).json()['has_new_orders'])
        submit_order(self.user, first.pk)
        self.assertTrue(office.get(endpoint).json()['has_new_orders'])
        self.assertFalse(m.OrderInboxState.objects.exists())
        response = office.get(reverse('account'))
        self.assertTrue(response.context['has_new_orders'])
        self.assertContains(response, 'title="New orders received"></i>')
        self.assertEqual(office.get(endpoint)['Cache-Control'], 'private, no-store')
        with patch('django.utils.timezone.now', return_value=self.now + timedelta(seconds=1)):
            response = office.get(reverse('orders'))
        self.assertFalse(response.context['has_new_orders'])
        self.assertFalse(office.get(endpoint).json()['has_new_orders'])
        self.assertTrue(other_client.get(endpoint).json()['has_new_orders'])
        # A previously created draft becomes new when submitted later.
        with patch('django.utils.timezone.now', return_value=self.now + timedelta(seconds=2)):
            submit_order(self.user, older_draft.pk)
        self.assertTrue(office.get(endpoint).json()['has_new_orders'])

    def test_status_changes_and_duplicate_submissions_do_not_trigger_new_order_dot(self):
        office = Client()
        office.force_login(self.office)
        order = self.draft()
        submit_order(self.user, order.pk)
        office.get(reverse('orders'))
        with patch('django.utils.timezone.now', return_value=self.now + timedelta(seconds=1)):
            change_status(self.office, order.pk, m.OrderStatus.CONFIRMED)
            submit_order(self.user, order.pk)
        self.assertFalse(office.get(reverse('order-notifications')).json()['has_new_orders'])

    def test_filtered_lists_do_not_clear_unseen_orders(self):
        office = Client()
        office.force_login(self.office)
        submit_order(self.user, self.draft().pk)
        for query in ({'date': '2026-10-08'}, {'date': 'bad'}, {'scope': 'approval'}):
            response = office.get(reverse('orders'), query)
            self.assertTrue(response.context['has_new_orders'])
        self.assertFalse(m.OrderInboxState.objects.exists())

    def test_notifications_are_office_only_and_read_time_never_moves_backwards(self):
        from bakery.services.notifications import mark_orders_seen
        endpoint = reverse('order-notifications')
        self.assertEqual(self.client.get(endpoint).status_code, 403)
        self.assertNotContains(self.client.get(reverse('account')), 'data-new-orders-url')
        production = Client()
        production.force_login(self.production)
        self.assertEqual(production.get(endpoint).status_code, 403)
        self.assertEqual(Client().get(endpoint).status_code, 302)
        mark_orders_seen(self.user, self.now)
        self.assertFalse(m.OrderInboxState.objects.exists())
        mark_orders_seen(self.office, self.now + timedelta(seconds=1))
        mark_orders_seen(self.office, self.now)
        self.assertEqual(m.OrderInboxState.objects.get(user=self.office).last_seen_at,
            self.now + timedelta(seconds=1))

    def test_full_customer_review_and_submit(self):
        response = self.client.post(reverse('order-new'), {'location': self.location.pk,
            'delivery_date': self.delivery.isoformat(), f'qty_{self.product.pk}': 3,
            'unit_price': '0.01', 'total': '0.01', 'customer_po_number': 'PO123'})
        order = m.Order.objects.get()
        self.assertRedirects(response, reverse('order-detail', args=[order.pk]))
        self.assertEqual(order.status, m.OrderStatus.DRAFT)
        self.assertEqual(order.total, Decimal('63'))
        self.assertContains(self.client.get(response.url), 'Submit order')
        self.client.post(reverse('order-submit', args=[order.pk]))
        order.refresh_from_db()
        self.assertEqual(order.status, m.OrderStatus.SUBMITTED)
        self.assertIsNotNone(order.submitted_at)
        self.assertEqual(order.items.get().required_production_date, date(2026, 10, 5))
        self.assertEqual(order.items.get().units_per_tray, 12)

    def test_duplicate_submit_creates_no_duplicate_order_or_audit(self):
        order = self.draft()
        for _ in range(3):
            submit_order(self.user, order.pk)
        self.assertEqual(m.Order.objects.count(), 1)
        self.assertEqual(order.changes.filter(details__action='submitted').count(), 1)

    def test_override_price_is_saved_and_history_is_stable(self):
        m.CustomerPriceOverride.objects.create(customer=self.customer, product=self.product,
            override_price=19, effective_date=date(2026, 1, 1))
        order = self.draft()
        submit_order(self.user, order.pk)
        m.CustomerPriceOverride.objects.update(override_price=99)
        self.product.product_name = 'New label'
        self.product.pack_size = 8
        self.product.save()
        line = order.items.get()
        self.assertEqual((line.unit_price, line.product_name, line.pack_size), (Decimal('19'), 'Test bread', 6))

    def test_price_for_delivery_date_and_review_price_change_block(self):
        self.price.expiration_date = date(2026, 10, 5)
        self.price.save()
        m.ProductZonePrice.objects.create(product=self.product, zone=2, price=25, effective_date=self.delivery)
        order = self.draft()
        self.assertEqual(order.total, 75)
        m.ProductZonePrice.objects.filter(effective_date=self.delivery).update(price=26)
        with self.assertRaisesRegex(ValidationError, 'changed since your review'):
            submit_order(self.user, order.pk)
        order.refresh_from_db()
        self.assertEqual(order.status, m.OrderStatus.DRAFT)

    def test_default_catalog_shows_all_active_products_and_honors_customer_prices(self):
        m.CustomerProduct.objects.filter(customer=self.customer).delete()
        extra = m.Product.objects.bulk_create([
            m.Product(internal_product_code=f'FULL-{number:02}', product_name=f'Full catalog {number:02}')
            for number in range(35)])
        m.Product.objects.create(internal_product_code='INACTIVE', product_name='Inactive product', active=False)
        m.CustomerPriceOverride.objects.create(customer=self.customer, product=self.product, override_price='19.25',
                                              effective_date=date(2026, 1, 1))
        response = self.client.get(reverse('order-new'), {'location': self.location.pk})
        self.assertEqual(len(response.context['rows']), 37)
        self.assertContains(response, extra[-1].product_name)
        self.assertContains(response, 'product-sku-label')
        self.assertContains(response, self.product.internal_product_code)
        self.assertNotContains(response, 'Inactive product')
        self.assertContains(response, 'data-unit-cents="1925"')
        self.assertFalse(m.CustomerProduct.objects.filter(customer=self.customer).exists())
        self.assertEqual(self.draft(2).total, Decimal('38.50'))

    def test_price_refresh_is_scoped_and_uses_selected_delivery_date(self):
        self.price.expiration_date = date(2026, 10, 5)
        self.price.save()
        m.ProductZonePrice.objects.create(product=self.product, zone=2, price=25, effective_date=self.delivery)
        m.CustomerPriceOverride.objects.create(customer=self.customer, product=self.product, override_price='23.75',
                                              effective_date=self.delivery)
        response = self.client.get(reverse('order-prices'), {'location': self.location.pk, 'date': self.delivery.isoformat()})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['prices'], {str(self.product.pk): '2375', str(self.restricted.pk): None})
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertEqual(self.client.get(reverse('order-prices'), {'location': self.other_location.pk,
            'date': self.delivery.isoformat()}).status_code, 404)
        self.assertEqual(self.client.get(reverse('order-prices'), {'location': self.location.pk, 'date': '2026-10-07'}).status_code, 400)
        self.assertFalse(m.Order.objects.exists())

    def test_empty_suggested_list_does_not_block_full_catalog(self):
        self.link.active = False
        self.link.save()
        response = self.client.get(reverse('order-new'), {'location': self.location.pk})
        self.assertEqual(response.context['default_count'], 0)
        self.assertFalse(response.context['default_scope'])
        self.assertEqual(len(response.context['rows']), 2)

    def test_product_list_can_be_browsed_before_calendar_is_configured(self):
        self.rule.delete()
        response = self.client.get(reverse('order-new'), {'location': self.location.pk})
        self.assertContains(response, 'Test bread')
        self.assertContains(response, 'data-can-order="false"')
        self.assertContains(response, 'No delivery dates available.')

    def test_new_order_hides_product_id_label_but_keeps_search_index(self):
        self.product.sku = 'TEST-SKU-17'
        self.product.save(update_fields=['sku'])
        m.ProductIdMapping.objects.create(product=self.product, external_product_id='101', sku=self.product.sku)
        response = self.client.get(reverse('order-new'), {'location': self.location.pk})
        self.assertNotContains(response, 'Product ID 101')
        self.assertContains(response, 'SKU 0009')
        self.assertRegex(response.content.decode(), r'data-search="[^"]*\b101\b[^"]*"')
        order = self.draft()
        for hidden in [False, True]:
            if hidden:
                m.LoginPreferences.objects.create(user=self.user, hide_prices=True)
            response = self.client.get(reverse('order-detail', args=[order.pk]))
            self.assertContains(response, '<th>Product ID</th>', html=True)
            self.assertContains(response, '<td>101</td>', html=True)
            self.assertContains(response, '<th>SKU</th>', html=True)
            self.assertNotContains(response, self.product.internal_product_code)

    def test_no_products_zero_negative_fractional_quantities(self):
        for qty in (0, -1, 1.5, 100001):
            with self.subTest(qty=qty), self.assertRaises(ValidationError):
                self.draft(qty)
        self.assertFalse(m.Order.objects.exists())

    def test_unassigned_product_and_location_are_rejected(self):
        with self.assertRaises(ValidationError):
            create_draft(self.user, self.location.pk, self.delivery, {self.restricted.pk: 2})
        with self.assertRaises(PermissionDenied):
            create_draft(self.user, self.other_location.pk, self.delivery, {self.product.pk: 2})
        self.assertEqual(self.client.get(reverse('order-new'), {'location': self.second_location.pk}).status_code, 404)
        self.assertFalse(m.Order.objects.exists())

    def test_unknown_quantity_post_is_rejected(self):
        response = self.client.post(reverse('order-new'), {'location': self.location.pk,
            'delivery_date': self.delivery.isoformat(), f'qty_{self.product.pk}': 3, 'qty_999999999': 1})
        self.assertContains(response, 'no longer available')
        self.assertFalse(m.Order.objects.exists())

    def test_missing_price_and_disallowed_date_rejected(self):
        self.price.delete()
        with self.assertRaisesRegex(ValidationError, 'no price'):
            self.draft()
        with self.assertRaises(ValidationError):
            create_draft(self.user, self.location.pk, date(2026, 10, 7), {self.product.pk: 3})

    def test_deactivated_product_blocks_submission(self):
        order = self.draft()
        self.product.active = False
        self.product.save()
        with self.assertRaises(ValidationError):
            submit_order(self.user, order.pk)

    def test_removing_product_from_suggested_default_does_not_block_submission(self):
        order = self.draft()
        self.link.active = False
        self.link.save()
        self.assertEqual(submit_order(self.user, order.pk).status, m.OrderStatus.SUBMITTED)

    def test_cutoff_rechecked_at_submission_and_approval(self):
        order = self.draft()
        with patch('django.utils.timezone.now', return_value=self.now + timedelta(minutes=2)):
            submit_order(self.user, order.pk)
        order.refresh_from_db()
        self.assertTrue(order.requires_approval)
        change_status(self.office, order.pk, m.OrderStatus.CONFIRMED)
        order.refresh_from_db()
        self.assertFalse(order.requires_approval)

    def test_prohibited_late_submit_rolls_back(self):
        order = self.draft()
        self.rule.late_order_policy = m.LatePolicy.PROHIBIT
        self.rule.save()
        with patch('django.utils.timezone.now', return_value=self.now + timedelta(minutes=2)), self.assertRaises(ValidationError):
            submit_order(self.user, order.pk)
        order.refresh_from_db()
        self.assertEqual(order.status, m.OrderStatus.DRAFT)

    def test_customer_cannot_change_status_or_view_production(self):
        order = self.draft()
        self.assertEqual(self.client.post(reverse('order-status', args=[order.pk]), {'status': 'CONFIRMED'}).status_code, 403)
        self.assertEqual(self.client.get(reverse('bake-plan')).status_code, 403)
        self.assertEqual(self.client.get(reverse('order-submit', args=[order.pk])).status_code, 405)

    def test_other_login_cannot_access_or_submit_order(self):
        order = self.draft()
        stranger = get_user_model().objects.create_user('order-stranger')
        m.CustomerAccess.objects.create(user=stranger, customer=self.other, location=self.other_location)
        self.client.force_login(stranger)
        for name in ('order-detail', 'order-submit'):
            response = self.client.post(reverse(name, args=[order.pk])) if name == 'order-submit' else self.client.get(reverse(name, args=[order.pk]))
            self.assertEqual(response.status_code, 404)
        self.assertNotContains(self.client.get(reverse('orders')), order.order_number)

    def test_bakery_pending_date_filter_and_status_lifecycle(self):
        order = submit_order(self.user, self.draft().pk)
        self.client.force_login(self.office)
        self.assertContains(self.client.get(reverse('orders')), order.order_number)
        self.assertNotContains(self.client.get(reverse('orders'), {'date': '2026-10-08'}), order.order_number)
        with self.assertRaises(ValidationError):
            change_status(self.office, order.pk, m.OrderStatus.DELIVERED)
        for status in (m.OrderStatus.CONFIRMED, m.OrderStatus.PRODUCTION, m.OrderStatus.READY_TO_PICK, m.OrderStatus.DELIVERED):
            change_status(self.office, order.pk, status)
        self.assertNotContains(self.client.get(reverse('orders')), order.order_number)
        self.assertContains(self.client.get(reverse('orders'), {'scope': 'all', 'date': '2026-10-06'}), order.order_number)

    def test_history_sorts_latest_delivery_first_across_pages_and_date_filters(self):
        orders = m.Order.objects.bulk_create([m.Order(order_number=f'HISTORY-{i}', customer=self.customer,
            customer_location=self.location, order_date=self.delivery, created_by=self.user,
            requested_delivery_date=self.delivery + timedelta(days=i % 4), status=m.OrderStatus.DELIVERED,
            total=1, subtotal=1) for i in range(36)])
        m.Order.objects.create(order_number='OTHER-CUSTOMER-HISTORY', customer=self.other,
            customer_location=self.other_location, order_date=self.delivery,
            requested_delivery_date=self.delivery + timedelta(days=100), status=m.OrderStatus.DELIVERED)
        expected = sorted(orders, key=lambda order: (order.requested_delivery_date, order.pk), reverse=True)
        first = self.client.get(reverse('orders'))
        second = self.client.get(reverse('orders'), {'page': 2})
        self.assertEqual([order.pk for order in first.context['page']], [order.pk for order in expected[:30]])
        self.assertEqual([order.pk for order in second.context['page']], [order.pk for order in expected[30:]])
        self.assertNotContains(first, 'OTHER-CUSTOMER-HISTORY')
        day = self.delivery + timedelta(days=1)
        filtered = self.client.get(reverse('orders'), {'date': day.isoformat()})
        self.assertEqual([order.pk for order in filtered.context['page']],
            [order.pk for order in expected if order.requested_delivery_date == day])

    def test_pending_orders_keep_earliest_delivery_first(self):
        records = [m.Order.objects.create(order_number=f'PENDING-SORT-{i}', customer=self.customer,
            customer_location=self.location, order_date=self.delivery,
            requested_delivery_date=self.delivery + timedelta(days=offset), status=m.OrderStatus.SUBMITTED)
            for i, offset in enumerate([3, 0, 2])]
        self.client.force_login(self.office)
        pending = self.client.get(reverse('orders'))
        self.assertEqual([order.pk for order in pending.context['page']], [records[i].pk for i in [1, 2, 0]])
        history = self.client.get(reverse('orders'), {'scope': 'all'})
        self.assertEqual([order.pk for order in history.context['page']], [records[i].pk for i in [0, 2, 1]])

    def test_office_dashboard_groups_orders_by_status_and_filters_delivery_date(self):
        first = submit_order(self.user, self.draft().pk)
        second = submit_order(self.user, self.draft(2).pk)
        change_status(self.office, first.pk, m.OrderStatus.CONFIRMED)
        self.client.force_login(self.office)

        response = self.client.get(reverse('dashboard'), {'date': self.delivery.isoformat()})
        groups = response.context['order_status_groups']
        self.assertEqual([group['label'] for group in groups], [
            'Submitted', 'Confirmed', 'Production', 'Ready to pick', 'Picked', 'Loaded',
            'Out for delivery', 'Delivered', 'Invoiced'])
        self.assertEqual(groups[0]['count'], 1)
        self.assertEqual(groups[0]['orders'][0].pk, second.pk)
        self.assertEqual(groups[1]['count'], 1)
        self.assertEqual(groups[1]['orders'][0].pk, first.pk)
        self.assertContains(response, first.order_number)
        self.assertContains(response, second.order_number)

        response = self.client.get(reverse('dashboard'), {'date': '2026-10-08'})
        self.assertTrue(all(group['count'] == 0 for group in response.context['order_status_groups']))
        self.assertNotContains(response, first.order_number)
        self.assertNotContains(response, second.order_number)

        orders_response = self.client.get(reverse('orders'))
        self.assertEqual(orders_response.context['scope'], 'pending')
        self.assertNotContains(orders_response, 'Status overview')

    def test_overview_default_and_historical_scope_keep_all_outstanding_orders(self):
        today = self.now.date()
        completed = [m.OrderStatus.DELIVERED, m.OrderStatus.INVOICED]
        excluded = [m.OrderStatus.DRAFT, m.OrderStatus.CANCELLED]
        records = []
        for offset in [-1, 0, 1]:
            for status in m.OrderStatus.values:
                records.append(m.Order(order_number=f'OV-{offset}-{status}', customer=self.customer,
                    customer_location=self.location, requested_delivery_date=today + timedelta(days=offset),
                    order_date=today, status=status, subtotal=21, total=21))
        for index in range(14):
            records.append(m.Order(order_number=f'OV-EXTRA-{index}', customer=self.customer,
                customer_location=self.location, requested_delivery_date=today + timedelta(days=2),
                order_date=today, status=m.OrderStatus.SUBMITTED, subtotal=21, total=21))
        m.Order.objects.bulk_create(records)
        original = list(m.Order.objects.order_by('pk').values())
        self.client.force_login(self.office)
        response = self.client.get(reverse('dashboard'))
        groups = response.context['order_status_groups']
        shown = [order for group in groups for order in group['orders']]
        expected = {order.pk for order in records if order.status not in excluded and (
            order.status not in completed or order.requested_delivery_date == today)}
        self.assertEqual({order.pk for order in shown}, expected)
        self.assertEqual(groups[0]['count'], 17)
        for group in groups:
            self.assertEqual(group['count'], len(group['orders']))
            dates = [order.requested_delivery_date for order in group['orders']]
            self.assertEqual(dates, sorted(dates))
        self.assertContains(response, 'Showing all outstanding orders')
        self.assertContains(response, 'Overdue', count=7)
        self.assertTrue(all(order.is_overdue == (order.requested_delivery_date < today and order.status not in completed)
                            for order in shown))
        past = today - timedelta(days=1)
        historical = self.client.get(reverse('dashboard'), {'date': past.isoformat()})
        shown = [order for group in historical.context['order_status_groups'] for order in group['orders']]
        self.assertEqual(len(shown), 9)
        self.assertEqual({order.status for order in shown}, set(m.OrderStatus.values) - set(excluded))
        self.assertTrue(all(order.requested_delivery_date == past for order in shown))
        self.assertContains(historical, 'grouped by their current status')
        self.assertNotContains(historical, 'Showing all outstanding orders')
        invalid = self.client.get(reverse('dashboard'), {'date': 'bad'})
        self.assertTrue(all(group['count'] == 0 for group in invalid.context['order_status_groups']))
        self.assertContains(invalid, 'Choose a valid delivery date')
        self.assertEqual(list(m.Order.objects.order_by('pk').values()), original)

    def test_reorder_uses_quantities_and_new_price(self):
        order = submit_order(self.user, self.draft(7).pk)
        response = self.client.get(reverse('order-new'), {'location': self.location.pk, 'reorder': order.pk})
        self.assertEqual(response.context['form'][f'qty_{self.product.pk}'].value(), 7)
        self.price.price = 29
        self.price.save()
        second = self.draft(7)
        self.assertEqual(second.total, 203)

    def test_reorder_warns_when_product_removed(self):
        order = submit_order(self.user, self.draft().pk)
        self.product.active = False
        self.product.save()
        self.assertContains(self.client.get(reverse('order-new'), {'location': self.location.pk, 'reorder': order.pk}), 'Unavailable products omitted')

    def test_all_new_screens_render(self):
        order = self.draft()
        for url in (reverse('order-new'), reverse('order-new') + f'?location={self.location.pk}', reverse('orders'), reverse('order-detail', args=[order.pk]), reverse('dashboard')):
            self.assertEqual(self.client.get(url, follow=True).status_code, 200)
        self.client.force_login(self.office)
        self.assertEqual(self.client.get(reverse('bake-plan')).status_code, 200)
        self.assertContains(self.client.get(reverse('dashboard')), 'Print status overview')
        self.assertContains(self.client.get(reverse('orders')), 'Print orders')
        self.assertContains(self.client.get(reverse('bake-plan')), 'Print bake totals')
        self.assertContains(self.client.get(reverse('order-detail', args=[order.pk])), 'Print order')

    def test_aggregate_across_customers_snapshots_and_trays(self):
        first = submit_order(self.user, self.draft(3).pk)
        m.CustomerDeliveryRule.objects.create(customer=self.other, location=self.other_location, delivery_days=[1])
        m.CustomerProduct.objects.create(customer=self.other, product=self.product)
        m.ProductZonePrice.objects.create(product=self.product, zone=1, price=11, effective_date=date(2026, 1, 1))
        m.CustomerAccess.objects.create(user=self.office, customer=self.other, location=self.other_location)
        second = create_draft(self.office, self.other_location.pk, self.delivery, {self.product.pk: 4})
        submit_order(self.office, second.pk)
        self.draft(99)  # Drafts never become bake demand.
        self.client.force_login(self.production)
        response = self.client.get(reverse('bake-plan'), {'date': '2026-10-05'})
        row = response.context['rows'][0]
        self.assertEqual((row['quantity'], row['units'], row['trays'], len(row['orders']), len(row['customers'])), (7, 42, 4, 2, 2))
        self.product.pack_size = 100
        self.product.units_per_tray = 100
        self.product.save()
        response = self.client.get(reverse('bake-plan'), {'date': '2026-10-05'})
        self.assertEqual(response.context['rows'][0]['units'], 42)
        change_status(self.office, first.pk, m.OrderStatus.CANCELLED)
        response = self.client.get(reverse('bake-plan'), {'date': '2026-10-06', 'basis': 'delivery'})
        self.assertEqual(response.context['rows'][0]['quantity'], 4)

    def test_bake_category_filters_totals_dates_and_preserves_navigation(self):
        self.product.category = 'Bread'
        self.product.save()
        self.restricted.category = 'Cake DFB'
        self.restricted.save()
        m.ProductZonePrice.objects.create(product=self.restricted, zone=2, price=10, effective_date=date(2026, 1, 1))
        m.Product.objects.create(internal_product_code='EMPTY-CATEGORY', product_name='No demand', category='Grocery')
        first = create_draft(self.user, self.location.pk, self.delivery, {self.product.pk: 3, self.restricted.pk: 2})
        submit_order(self.user, first.pk)
        later = create_draft(self.user, self.location.pk, date(2026, 10, 8), {self.restricted.pk: 4})
        submit_order(self.user, later.pk)
        url = reverse('bake-plan')
        for user in [self.office, self.production]:
            self.client.force_login(user)
            response = self.client.get(url, {'date': '2026-10-05', 'category': 'Bread'})
            self.assertEqual(response.context['units_total'], 18)
            self.assertEqual(response.context['product_count'], 1)
            self.assertEqual(list(response.context['upcoming']), [date(2026, 10, 5)])
            self.assertEqual(response.context['rows'][0]['trays'], 2)
            self.assertNotContains(response, '<strong>Private pastry</strong>', html=True)
            response = self.client.get(url, {'date': '2026-10-06', 'basis': 'delivery', 'category': 'Cake DFB'})
            self.assertEqual(response.context['units_total'], 2)
            self.assertEqual(list(response.context['upcoming']), [date(2026, 10, 6), date(2026, 10, 8)])
            self.assertContains(response, 'category=Cake%20DFB')
            self.assertContains(response, 'basis=delivery')
            self.assertContains(response, 'name="category"')
            self.assertEqual(response.context['filter_form']['category'].value(), 'Cake DFB')
            response = self.client.get(url, {'date': '2026-10-05'})
            self.assertEqual(response.context['units_total'], 20)
            self.assertContains(response, '<th>Category</th>', html=True)
            self.assertEqual([row['product'].pk for row in response.context['rows']],
                             [self.product.pk, self.restricted.pk])
            self.assertContains(response, '<td>Bread</td>', html=True)
            self.assertContains(response, '<td>Cake DFB</td>', html=True)
            for category in ['Grocery', 'Invalid category']:
                response = self.client.get(url, {'date': '2026-10-05', 'category': category})
                self.assertEqual(response.context['rows'], [])
                self.assertEqual(response.context['units_total'], 0)
            self.assertContains(response, 'Select a valid choice')

    def test_approval_demand_is_separate_until_approved(self):
        with patch('django.utils.timezone.now', return_value=self.now + timedelta(minutes=2)):
            order = submit_order(self.user, self.draft(5).pk)
        self.client.force_login(self.office)
        response = self.client.get(reverse('bake-plan'), {'date': '2026-10-05'})
        row = response.context['rows'][0]
        self.assertEqual((row['quantity'], row['approval_quantity'], row['units']), (0, 5, 0))
        change_status(self.office, order.pk, m.OrderStatus.CONFIRMED)
        response = self.client.get(reverse('bake-plan'), {'date': '2026-10-05'})
        self.assertEqual(response.context['rows'][0]['units'], 30)

    def fulfillment(self, order, amounts, user=None, **kwargs):
        return update_fulfillment(user or self.office, order.pk, amounts,
            expected_updated_at=kwargs.get('expected_updated_at', order.updated_at))

    def test_fulfillment_reduces_totals_preserves_requested_quantity_and_price_and_can_restore(self):
        order = submit_order(self.user, self.draft(5).pk)
        line = order.items.get()
        self.price.price = 100
        self.price.save()
        order = self.fulfillment(order, {line.pk: 2})
        line.refresh_from_db()
        self.assertEqual((line.quantity, line.fulfilled_quantity, line.effective_quantity), (5, 2, 2))
        self.assertEqual((line.unit_price, line.line_total, order.subtotal, order.total), (21, 42, 42, 42))
        change = order.changes.get(details__action='fulfillment_changed')
        self.assertEqual((change.user, change.product, change.original_quantity, change.new_quantity),
                         (self.office, self.product, 5, 2))
        self.fulfillment(order, {line.pk: 2})
        self.assertEqual(order.changes.filter(details__action='fulfillment_changed').count(), 1)
        order = self.fulfillment(order, {line.pk: 5})
        line.refresh_from_db()
        self.assertIsNone(line.fulfilled_quantity)
        self.assertEqual((line.effective_quantity, line.line_total, order.total), (5, 105, 105))

    def test_fulfillment_zero_is_not_treated_as_no_override(self):
        order = submit_order(self.user, self.draft(5).pk)
        line = order.items.get()
        order = self.fulfillment(order, {line.pk: 0})
        line.refresh_from_db()
        self.assertEqual((line.quantity, line.fulfilled_quantity, line.effective_quantity), (5, 0, 0))
        self.assertEqual((line.line_total, order.subtotal, order.total), (0, 0, 0))
        self.assertEqual(order.items.count(), 1)

    def test_fulfillment_database_constraint_prevents_over_fulfillment(self):
        from django.db import IntegrityError, transaction
        order = submit_order(self.user, self.draft().pk)
        line = order.items.get()
        with self.assertRaises(IntegrityError), transaction.atomic():
            m.OrderItem.objects.filter(pk=line.pk).update(fulfilled_quantity=line.quantity + 1)
        line.refresh_from_db()
        self.assertIsNone(line.fulfilled_quantity)

    def test_fulfillment_recalculates_multiple_lines_and_rejects_invalid_batches_atomically(self):
        m.CustomerProduct.objects.create(customer=self.customer, product=self.restricted)
        m.ProductZonePrice.objects.create(product=self.restricted, zone=2, price=10, effective_date=date(2026, 1, 1))
        order = create_draft(self.user, self.location.pk, self.delivery, {self.product.pk: 5, self.restricted.pk: 4})
        order = submit_order(self.user, order.pk)
        lines = {line.product_id: line for line in order.items.all()}
        first, second = lines[self.product.pk], lines[self.restricted.pk]
        for invalid in [-1, 5, 1.5, '2', True, None]:
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                self.fulfillment(order, {first.pk: 2, second.pk: invalid})
        with self.assertRaises(ValidationError):
            self.fulfillment(order, {first.pk: 2})
        with self.assertRaises(ValidationError):
            self.fulfillment(order, {first.pk: 2, second.pk: 1, -1: 0})
        self.assertFalse(order.items.exclude(fulfilled_quantity=None).exists())
        self.assertFalse(order.changes.filter(details__action='fulfillment_changed').exists())
        order = self.fulfillment(order, {first.pk: 2, second.pk: 1})
        self.assertEqual((order.subtotal, order.total), (52, 52))

    def test_fulfillment_permissions_and_status_boundaries(self):
        order = submit_order(self.user, self.draft().pk)
        line = order.items.get()
        for user in [self.user, self.production]:
            with self.subTest(user=user.username), self.assertRaises(PermissionDenied):
                self.fulfillment(order, {line.pk: 1}, user=user)
        for status in m.OrderStatus.values:
            m.Order.objects.filter(pk=order.pk).update(status=status)
            order.refresh_from_db()
            with self.subTest(status=status):
                if status in FULFILLMENT_STATUSES:
                    self.fulfillment(order, {line.pk: 1})
                else:
                    with self.assertRaises(ValidationError):
                        self.fulfillment(order, {line.pk: 1})

    def test_fulfillment_rejects_stale_form_without_losing_the_latest_update(self):
        order = submit_order(self.user, self.draft(5).pk)
        line = order.items.get()
        old_timestamp = order.updated_at
        with patch('django.utils.timezone.now', return_value=self.now + timedelta(seconds=1)):
            self.fulfillment(order, {line.pk: 2})
        with self.assertRaisesMessage(ValidationError, 'This order changed'):
            self.fulfillment(order, {line.pk: 1}, expected_updated_at=old_timestamp)
        line.refresh_from_db()
        self.assertEqual((line.fulfilled_quantity, line.line_total), (2, 42))

    def test_fulfillment_audit_failure_rolls_back_quantities_and_totals(self):
        order = submit_order(self.user, self.draft(5).pk)
        line = order.items.get()
        with patch('bakery.models.OrderChangeLog.objects.bulk_create', side_effect=ValidationError('Audit failed')):
            with self.assertRaises(ValidationError):
                self.fulfillment(order, {line.pk: 2})
        line.refresh_from_db()
        order.refresh_from_db()
        self.assertIsNone(line.fulfilled_quantity)
        self.assertEqual((line.line_total, order.total), (105, 105))

    def test_fulfillment_post_updates_customer_and_office_displays_bake_demand_and_keeps_reorder_original(self):
        order = submit_order(self.user, self.draft(5).pk)
        line = order.items.get()
        self.client.force_login(self.office)
        endpoint = reverse('order-fulfillment', args=[order.pk])
        response = self.client.post(endpoint, {'updated_at': order.updated_at.isoformat(), f'fulfilled_{line.pk}': '2'})
        self.assertRedirects(response, reverse('order-detail', args=[order.pk]))
        for user in [self.office, self.user]:
            self.client.force_login(user)
            response = self.client.get(reverse('order-detail', args=[order.pk]))
            self.assertContains(response, '2 case of 6')
            self.assertContains(response, 'Originally ordered 5')
            self.assertNotContains(response, self.product.internal_product_code)
            self.assertContains(response, '$42.00')
            self.assertContains(response, 'Fulfillment: Test bread 5')
            self.assertContains(response, 'Adjust fulfillment quantities', count=1 if user == self.office else 0)
            self.assertContains(self.client.get(reverse('orders')), '$42.00')
        self.client.force_login(self.office)
        response = self.client.get(reverse('bake-plan'), {'date': '2026-10-05'})
        self.assertEqual((response.context['rows'][0]['quantity'], response.context['units_total']), (2, 12))
        self.assertNotContains(response, self.product.internal_product_code)
        m.CustomerAccess.objects.create(user=self.office, customer=self.customer, location=self.location)
        response = self.client.get(reverse('order-new'), {'location': self.location.pk, 'reorder': order.pk})
        self.assertEqual(response.context['form'][f'qty_{self.product.pk}'].value(), 5)

    def test_fulfillment_post_denies_unprivileged_and_invalid_requests(self):
        order = submit_order(self.user, self.draft(5).pk)
        line = order.items.get()
        endpoint = reverse('order-fulfillment', args=[order.pk])
        data = {'updated_at': order.updated_at.isoformat(), f'fulfilled_{line.pk}': '2'}
        for user in [self.user, self.production]:
            self.client.force_login(user)
            self.assertEqual(self.client.post(endpoint, data).status_code, 403)
        self.client.force_login(self.office)
        self.assertEqual(self.client.get(endpoint).status_code, 405)
        for invalid in ['', '-1', '6', '1.5']:
            response = self.client.post(endpoint, {**data, f'fulfilled_{line.pk}': invalid})
            self.assertEqual(response.status_code, 400)
            self.assertContains(response, 'order-fulfillment-editor" open', status_code=400)
        for invalid_data in [{}, {**data, 'fulfilled_999999': '0'}, {f'fulfilled_{line.pk}': '2'}]:
            self.assertEqual(self.client.post(endpoint, invalid_data).status_code, 400)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.office)
        self.assertEqual(csrf_client.post(endpoint, data).status_code, 403)
        order.refresh_from_db()
        self.assertEqual(order.total, 105)

    def test_invalid_dates_show_errors_without_unfiltered_data(self):
        submit_order(self.user, self.draft().pk)
        self.client.force_login(self.office)
        for name in ('orders', 'bake-plan'):
            response = self.client.get(reverse(name), {'date': 'not-a-date'})
            self.assertContains(response, 'Enter a valid date')
            self.assertFalse(response.context.get('rows', response.context.get('page')).__len__())
