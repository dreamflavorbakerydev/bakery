import csv
import uuid
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client
from django.urls import reverse

from bakery import models as m
from bakery.services.accounting import create_export, delivered_orders, repeat_download
from bakery.services.cakes import submit_request, review_request, decline_request
from bakery.services.catalog import catalog_links, product_is_available
from bakery.services.orders import change_status, update_fulfillment
from bakery.tests.test_foundation import FoundationFixture


class CakeTests(FoundationFixture):
    def setUp(self):
        clock = patch('django.utils.timezone.now', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.office = get_user_model().objects.create_user('cake-office')
        self.office.user_permissions.add(Permission.objects.get(codename='office_access'))
        self.production = get_user_model().objects.create_user('cake-production')
        self.production.user_permissions.add(Permission.objects.get(codename='production_access'))
        self.client.force_login(self.user)

    def data(self, **overrides):
        return {'location': str(self.location.pk), 'contact_name': 'Cake customer', 'phone': '201-555-0199',
            'email': 'cake@example.com', 'date_needed': '2026-10-10', 'pickup_time': '14:30',
            'fulfillment': 'delivery', 'delivery_address': '25 Cake Delivery Street',
            'occasion': 'Birthday', 'cake_size': '8 inch', 'servings': '12',
            'cake_shape': 'Round', 'cake_flavor': 'Vanilla', 'filling': 'Strawberry', 'frosting': 'Bettercream',
            'theme_colors': 'Blue and gold', 'cake_message': 'Happy birthday!', 'allergies': 'No peanuts',
            'customer_po_number': 'CAKE-PO-1', **overrides}

    def cake(self):
        return submit_request(self.user, self.data(), uuid.uuid4())

    def review_data(self, cake, **overrides):
        return self.data(**{'updated_at': cake.updated_at.isoformat(), 'order_label': 'Blue birthday cake',
            'production_date': '2026-10-09', 'cake_price': '80.00', 'decoration_charge': '12.00', 'other_charge': '3.00',
            'delivery_fee': '5.00', 'deposit_paid': '20.00', 'staff_notes': 'Internal assembly note',
            'design_approved': 'on', 'pickup_confirmed': 'on', 'payment_method': 'Card', **overrides})

    def ordered(self):
        cake = self.cake()
        return review_request(self.office, cake.pk, self.review_data(cake), create_order=True)

    def test_hidden_price_login_cannot_see_cake_payments_or_prices_in_order_notes(self):
        cake = self.ordered()
        self.assertContains(self.client.get(reverse('order-detail', args=[cake.order_id])), '$80.00')
        m.LoginPreferences.objects.create(user=self.user, hide_prices=True)
        for url in [reverse('cakes'), reverse('cake-detail', args=[cake.pk]),
                    reverse('order-detail', args=[cake.order_id])]:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, '$')
                self.assertNotContains(response, 'Deposit recorded')
                self.assertNotContains(response, 'Pricing and payment')
                self.assertNotContains(response, 'Balance due')
        self.assertContains(self.client.get(reverse('order-detail', args=[cake.order_id])), 'Happy birthday!')
        self.client.force_login(self.office)
        self.assertContains(self.client.get(reverse('cake-detail', args=[cake.pk])), '$80.00')

    def selection(self, order):
        order.refresh_from_db()
        last = order.accounting_exports.order_by('-pk').first()
        return {order.pk: {'updated_at': order.updated_at.isoformat(), 'revision': order.fulfillment_revision,
            'last_export_id': str(last.batch_id) if last else None}}

    def deliver(self, order):
        for status in [m.OrderStatus.CONFIRMED, m.OrderStatus.PRODUCTION, m.OrderStatus.READY_TO_PICK, m.OrderStatus.DELIVERED]:
            order = change_status(self.office, order.pk, status)
        return order

    def test_submission_is_linked_to_login_and_location_with_immutable_original(self):
        key = uuid.uuid4()
        cake = submit_request(self.user, self.data(cake_price='0.01', staff_notes='Injected'), key)
        self.assertEqual(cake.created_by, self.user)
        self.assertEqual(cake.location, self.location)
        self.assertIsNone(cake.cake_price)
        self.assertEqual(cake.staff_notes, '')
        original = cake.submitted_details.copy()
        same = submit_request(self.user, self.data(), key)
        self.assertEqual(same.pk, cake.pk)
        self.assertEqual(m.CakeRequest.objects.count(), 1)
        review_request(self.office, cake.pk, self.review_data(cake, cake_message='Edited message'))
        cake.refresh_from_db()
        self.assertEqual(cake.submitted_details, original)
        self.assertEqual(cake.details['cake_message'], 'Edited message')
        self.assertEqual(cake.changes.count(), 2)

    def test_cross_location_and_account_isolation(self):
        cake = self.cake()
        for location in [self.second_location, self.other_location]:
            with self.assertRaises(ValidationError):
                submit_request(self.user, self.data(location=str(location.pk)), uuid.uuid4())
        other = get_user_model().objects.create_user('other-cake-user')
        m.CustomerAccess.objects.create(user=other, customer=self.customer, location=self.second_location)
        self.client.force_login(other)
        self.assertNotContains(self.client.get(reverse('cakes')), cake.reference)
        self.assertEqual(self.client.get(reverse('cake-detail', args=[cake.pk])).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(reverse('cake-new')).status_code, 302)

    def test_customer_cannot_review_decline_or_create_normal_order(self):
        cake = self.cake()
        for user in [self.user, self.production]:
            with self.assertRaises(PermissionDenied):
                review_request(user, cake.pk, self.review_data(cake), create_order=True)
            with self.assertRaises(PermissionDenied):
                decline_request(user, cake.pk, 'Unavailable', cake.updated_at)
            self.client.force_login(user)
            self.assertEqual(self.client.post(reverse('cake-review', args=[cake.pk]), self.review_data(cake)).status_code, 403)
            self.assertEqual(self.client.post(reverse('cake-decline', args=[cake.pk])).status_code, 403)
        self.assertFalse(m.Order.objects.exists())

    def test_invalid_dates_delivery_address_other_specifications_and_money(self):
        for overrides in [dict(date_needed='2026-10-04'), dict(fulfillment='delivery', delivery_address=''),
                          dict(cake_flavor='Other', cake_flavor_other=''), dict(servings='0')]:
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                submit_request(self.user, self.data(**overrides), uuid.uuid4())
        cake = self.cake()
        for overrides in [dict(cake_price='-1'), dict(deposit_paid='101'), dict(production_date='2026-10-11'),
                          dict(cake_price=''), dict(production_date='')]:
            with self.subTest(overrides=overrides), self.assertRaises(ValidationError):
                review_request(self.office, cake.pk, self.review_data(cake, **overrides), create_order=True)
        self.assertFalse(m.Order.objects.exists())

    def test_quote_without_order_then_conversion_to_normal_order(self):
        cake = self.cake()
        cake = review_request(self.office, cake.pk, self.review_data(cake, cake_price='', production_date=''))
        self.assertEqual(cake.status, 'REVIEWING')
        self.assertFalse(m.Order.objects.exists())
        cake = review_request(self.office, cake.pk, self.review_data(cake), create_order=True)
        order = cake.order
        self.assertEqual(order.order_number, f'B-{order.pk:06d}')
        self.assertEqual(order.status, m.OrderStatus.SUBMITTED)
        self.assertEqual(order.created_by, self.user)
        self.assertEqual(order.customer_location, self.location)
        self.assertEqual(order.total, Decimal('100'))
        self.assertEqual(cake.balance_due, Decimal('80'))
        line = order.items.get()
        self.assertEqual(line.product_name, 'Blue birthday cake')
        self.assertEqual(line.unit_price, Decimal('100'))
        self.assertEqual(line.quantity, 1)
        self.assertIn('No peanuts', order.notes)
        self.assertIn('Happy birthday!', order.notes)
        self.assertNotIn('Internal assembly note', order.notes)
        self.assertFalse(delivered_orders({'scope': 'all'}).exists())

    def test_conversion_repeat_and_stale_review_do_not_duplicate_or_overwrite(self):
        cake = self.cake()
        data = self.review_data(cake)
        with patch('django.utils.timezone.now', return_value=self.now + timedelta(seconds=1)):
            current = review_request(self.office, cake.pk, data, create_order=True)
        with self.assertRaises(ValidationError):
            review_request(self.office, cake.pk, data, create_order=True)
        review_request(self.office, cake.pk, self.review_data(current), create_order=True)
        self.assertEqual(m.Order.objects.count(), 1)
        self.assertEqual(m.OrderItem.objects.count(), 1)
        self.assertEqual(m.Product.objects.filter(cake_request__isnull=False).count(), 1)

    def test_conversion_failure_rolls_back_order_product_and_request(self):
        cake = self.cake()
        with patch('bakery.models.OrderItem.objects.create', side_effect=ValidationError('Failure')):
            with self.assertRaises(ValidationError):
                review_request(self.office, cake.pk, self.review_data(cake), create_order=True)
        cake.refresh_from_db()
        self.assertIsNone(cake.order_id)
        self.assertFalse(m.Order.objects.exists())
        self.assertFalse(m.Product.objects.filter(internal_product_code__startswith='CUSTOM-CAKE-').exists())
        self.assertEqual(cake.changes.count(), 1)

    def test_regular_catalog_never_offers_custom_cake_product(self):
        cake = self.ordered()
        self.assertFalse(product_is_available(self.customer, cake.product))
        cake.product.active = True  # Even accidentally enabling it cannot turn a bespoke cake into a catalog item.
        cake.product.save()
        self.customer.catalog_mode = 'FULL'
        self.customer.save()
        self.assertNotIn(cake.product_id, [link.product_id for link in catalog_links(self.customer)])
        m.CustomerProduct.objects.create(customer=self.customer, product=cake.product)
        self.customer.catalog_mode = 'CUSTOM'
        self.customer.save()
        self.assertNotIn(cake.product_id, [link.product_id for link in catalog_links(self.customer)])

    def test_order_details_and_production_include_cake_and_customer_status(self):
        cake = self.ordered()
        response = self.client.get(reverse('order-detail', args=[cake.order_id]))
        self.assertContains(response, 'Cake details')
        self.assertContains(response, 'Happy birthday!')
        self.assertNotContains(response, 'Internal assembly note')
        self.assertNotContains(self.client.get(reverse('cake-detail', args=[cake.pk])), 'Internal assembly note')
        self.client.force_login(self.production)
        response = self.client.get(reverse('order-detail', args=[cake.order_id]))
        self.assertContains(response, 'Happy birthday!')
        for text in ('$', 'Deposit recorded', 'Payment method', 'Payment due date', 'Internal assembly note'):
            self.assertNotContains(response, text)
        response = self.client.get(reverse('bake-plan'), {'date': '2026-10-09'})
        self.assertContains(response, 'Blue birthday cake')
        self.assertContains(response, reverse('cake-detail', args=[cake.pk]))
        response = self.client.get(reverse('cake-detail', args=[cake.pk]))
        self.assertContains(response, 'No peanuts')
        self.assertNotContains(response, 'Pricing and payment')
        self.assertNotContains(response, 'Internal assembly note')
        unconverted = self.cake()
        self.assertEqual(self.client.get(reverse('cake-detail', args=[unconverted.pk])).status_code, 404)
        order = self.deliver(cake.order)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse('cake-detail', args=[cake.pk])), 'Delivered')
        self.assertContains(self.client.get(reverse('orders')), order.order_number)

    def test_repricing_delivered_order_updates_accounting_and_preserves_old_download(self):
        cake = self.ordered()
        order = self.deliver(cake.order)
        batch, original = create_export(self.office, 'data', selections=self.selection(order))
        self.assertEqual(batch.total, Decimal('100'))
        cake = review_request(self.office, cake.pk, self.review_data(cake, cake_price='90.00'))
        self.assertEqual(cake.order.total, Decimal('110'))
        self.assertTrue(delivered_orders({'scope': 'changed'}).filter(pk=order.pk).exists())
        self.assertEqual(repeat_download(self.office, batch.pk, 'data')[1], original)
        revised, content = create_export(self.office, 'data', selections=self.selection(cake.order))
        rows = list(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
        self.assertEqual(Decimal(rows[0]['Fulfilled amount']), Decimal('110'))
        self.assertEqual(revised.total, Decimal('110'))
        self.assertEqual(batch.entries.get().snapshot['total'], '100.00')

    def test_zero_fulfillment_survives_later_price_edit_and_exports_zero(self):
        cake = self.ordered()
        order = self.deliver(cake.order)
        line = order.items.get()
        update_fulfillment(self.office, order.pk, {line.pk: 0}, expected_updated_at=order.updated_at)
        cake = review_request(self.office, cake.pk, self.review_data(cake, cake_price='120.00'))
        self.assertEqual(cake.order.total, 0)
        self.assertEqual(cake.order.items.get().effective_quantity, 0)
        batch, content = create_export(self.office, 'data', selections=self.selection(cake.order))
        self.assertEqual(batch.total, 0)
        row = next(csv.DictReader(StringIO(content.decode('utf-8-sig'))))
        self.assertEqual(row['Ordered quantity'], '1')
        self.assertEqual(row['Fulfilled quantity'], '0')
        self.assertEqual(Decimal(row['Fulfilled amount']), 0)

    def test_unchanged_and_internal_review_saves_do_not_flag_accounting(self):
        cake = self.ordered()
        order = self.deliver(cake.order)
        batch, original = create_export(self.office, 'data', selections=self.selection(order))
        revision = order.fulfillment_revision
        for overrides in [{}, {'staff_notes': 'Office follow-up only'}, {'deposit_paid': '25.00'}]:
            with self.subTest(overrides=overrides):
                cake = review_request(self.office, cake.pk, self.review_data(cake, **overrides))
                self.assertEqual(cake.order.fulfillment_revision, revision)
                self.assertEqual(cake.order.total, Decimal('100.00'))
                self.assertFalse(delivered_orders({'scope': 'changed'}).filter(pk=order.pk).exists())
                self.assertTrue(delivered_orders({'scope': 'exported'}).filter(pk=order.pk).exists())
        self.assertEqual(repeat_download(self.office, batch.pk, 'data')[1], original)
        self.assertEqual(cake.changes.count(), 5)

    def test_switching_delivered_cake_to_pickup_clears_fee_and_updates_accounting(self):
        cake = self.ordered()
        order = self.deliver(cake.order)
        batch, original = create_export(self.office, 'data', selections=self.selection(order))
        cake = review_request(self.office, cake.pk, self.review_data(cake,
            fulfillment='pickup', delivery_fee='99.00', delivery_address='Stale delivery address'))
        self.assertEqual(cake.delivery_fee, Decimal('0.00'))
        self.assertEqual(cake.details['delivery_address'], '')
        self.assertEqual(cake.quoted_total, Decimal('95.00'))
        self.assertEqual(cake.order.total, Decimal('95.00'))
        self.assertEqual(cake.order.items.get().unit_price, Decimal('95.00'))
        self.assertTrue(delivered_orders({'scope': 'changed'}).filter(pk=order.pk).exists())
        self.assertEqual(repeat_download(self.office, batch.pk, 'data')[1], original)
        revised, content = create_export(self.office, 'data', selections=self.selection(cake.order))
        self.assertEqual(revised.total, Decimal('95.00'))
        self.assertEqual(Decimal(next(csv.DictReader(StringIO(content.decode('utf-8-sig'))))['Fulfilled amount']), Decimal('95.00'))
        cake = review_request(self.office, cake.pk, self.review_data(cake, fulfillment='pickup', delivery_fee='123.00'))
        self.assertEqual(cake.delivery_fee, 0)
        self.assertFalse(delivered_orders({'scope': 'changed'}).filter(pk=order.pk).exists())

    def test_pickup_order_creation_never_accepts_a_delivery_fee(self):
        for posted_fee in ['5.00', '', '-1.00']:
            with self.subTest(posted_fee=posted_fee):
                cake = self.cake()
                data = self.review_data(cake, fulfillment='pickup', delivery_fee=posted_fee)
                cake = review_request(self.office, cake.pk, data, create_order=True)
                self.assertEqual(cake.delivery_fee, 0)
                self.assertEqual(cake.order.total, Decimal('95.00'))

    def test_cancelled_orders_reject_edits_and_cannot_relocate_converted_order(self):
        cake = self.ordered()
        cake = review_request(self.office, cake.pk, self.review_data(cake, location=str(self.other_location.pk)))
        self.assertEqual(cake.location_id, self.location.pk)
        self.assertEqual(cake.order.customer_location_id, self.location.pk)
        change_status(self.office, cake.order_id, m.OrderStatus.CANCELLED)
        with self.assertRaises(ValidationError):
            review_request(self.office, cake.pk, self.review_data(cake))

    def test_decline_is_visible_to_customer_without_creating_order(self):
        cake = self.cake()
        decline_request(self.office, cake.pk, 'Date unavailable; please request another day.', cake.updated_at)
        response = self.client.get(reverse('cake-detail', args=[cake.pk]))
        self.assertContains(response, 'Date unavailable; please request another day.')
        cake.refresh_from_db()
        with self.assertRaises(ValidationError):
            review_request(self.office, cake.pk, self.review_data(cake), create_order=True)
        self.assertFalse(m.Order.objects.exists())

    def test_submission_http_signed_token_repeat_and_no_upload_or_customer_pricing(self):
        response = self.client.get(reverse('cake-new'))
        self.assertNotContains(response, 'type="file"')
        self.assertNotContains(response, 'name="cake_price"')
        token = response.context['submission_token']
        data = self.data(submission_token=token)
        response = self.client.post(reverse('cake-new'), data)
        cake = m.CakeRequest.objects.get()
        self.assertRedirects(response, reverse('cake-detail', args=[cake.pk]))
        self.client.post(reverse('cake-new'), data)
        self.assertEqual(m.CakeRequest.objects.count(), 1)
        self.client.post(reverse('cake-new'), self.data(submission_token='bad'))
        self.assertEqual(m.CakeRequest.objects.count(), 1)

    def test_office_form_review_validation_and_request_notification(self):
        office = Client()
        office.force_login(self.office)
        endpoint = reverse('cake-notifications')
        self.assertFalse(office.get(endpoint).json()['has_new_orders'])
        cake = self.cake()
        self.assertTrue(office.get(endpoint).json()['has_new_orders'])
        self.assertTrue(office.get(reverse('account')).context['has_new_cake_requests'])
        office.get(reverse('cakes'), {'scope': 'pending'})
        self.assertTrue(office.get(endpoint).json()['has_new_orders'])
        office.get(reverse('cakes'))
        self.assertFalse(office.get(endpoint).json()['has_new_orders'])
        self.assertEqual(self.client.get(endpoint).status_code, 403)
        self.assertEqual(office.get(endpoint)['Cache-Control'], 'private, no-store')
        response = office.get(reverse('cake-detail', args=[cake.pk]))
        self.assertContains(response, 'Bakery review and pricing')
        response = office.post(reverse('cake-review', args=[cake.pk]), self.review_data(cake, action='create', cake_price='-1'))
        self.assertEqual(response.status_code, 400)
        response = office.post(reverse('cake-review', args=[cake.pk]), self.review_data(cake, action='create'))
        self.assertRedirects(response, reverse('cake-detail', args=[cake.pk]))
        cake.refresh_from_db()
        self.assertIsNotNone(cake.order_id)

    def test_reorder_starts_new_cake_request_with_no_previous_price(self):
        cake = self.ordered()
        response = self.client.get(reverse('order-new'), {'location': self.location.pk, 'reorder': cake.order_id})
        self.assertRedirects(response, reverse('cake-new') + f'?repeat={cake.pk}')
        response = self.client.get(reverse('cake-new'), {'repeat': cake.pk})
        self.assertEqual(response.context['form']['cake_flavor'].value(), 'Vanilla')
        self.assertNotContains(response, 'name="cake_price"')
        self.assertIsNone(response.context['form']['date_needed'].value())

    def test_new_form_prefills_saved_location_contacts_before_customer_or_login(self):
        self.customer.phone, self.customer.email = '2015550100', 'customer@example.com'
        self.customer.save()
        self.user.email = 'login@example.com'
        self.user.save()
        response = self.client.get(reverse('cake-new'))
        self.assertEqual(response.context['form']['phone'].value(), '2015550100')
        self.assertEqual(response.context['form']['email'].value(), 'customer@example.com')
        self.location.phone, self.location.email = '2015550101', 'store@example.com'
        self.location.save()
        response = self.client.get(reverse('cake-new'))
        self.assertEqual(response.context['form']['phone'].value(), '2015550101')
        self.assertEqual(response.context['form']['email'].value(), 'store@example.com')
        contacts = response.context['cake_location_contacts']
        self.assertEqual(set(contacts), {str(self.location.pk)})
        self.assertNotContains(response, str(self.other_location.pk) + '\": {')

    def test_location_selection_uses_its_contacts_and_respects_assignments(self):
        self.location.phone, self.location.email = '2015550101', 'first@example.com'
        self.location.save()
        self.second_location.phone, self.second_location.email = '2015550102', 'second@example.com'
        self.second_location.save()
        m.CustomerAccess.objects.create(user=self.user, customer=self.customer, location=self.second_location)
        response = self.client.get(reverse('cake-new'), {'location': self.second_location.pk})
        self.assertEqual(response.context['form']['phone'].value(), '2015550102')
        self.assertEqual(response.context['form']['email'].value(), 'second@example.com')
        self.assertEqual(set(response.context['cake_location_contacts']), {str(self.location.pk), str(self.second_location.pk)})
        self.other_location.email = 'private@example.com'
        self.other_location.save()
        response = self.client.get(reverse('cake-new'), {'location': self.other_location.pk})
        self.assertNotContains(response, 'private@example.com')

    def test_per_request_contact_overrides_and_existing_requests_are_preserved(self):
        self.location.phone, self.location.email = '2015550101', 'stored@example.com'
        self.location.save()
        page = self.client.get(reverse('cake-new'))
        response = self.client.post(reverse('cake-new'), self.data(phone='2015550199', email='event@example.com',
            submission_token=page.context['submission_token']))
        cake = m.CakeRequest.objects.get()
        self.assertRedirects(response, reverse('cake-detail', args=[cake.pk]))
        self.assertEqual((cake.details['phone'], cake.details['email']), ('2015550199', 'event@example.com'))
        self.location.email = 'new-default@example.com'
        self.location.save()
        self.client.force_login(self.office)
        review = self.client.get(reverse('cake-detail', args=[cake.pk])).context['form']
        self.assertEqual(review['email'].value(), 'event@example.com')
        self.assertEqual(review['phone'].value(), '2015550199')

    def test_missing_business_email_stays_blank_even_with_personal_login_email(self):
        self.user.email = 'personal-only@example.com'
        self.user.save()
        self.customer.email = ''
        self.customer.save()
        self.location.email = ''
        self.location.save()
        response = self.client.get(reverse('cake-new'))
        self.assertEqual(response.context['form']['email'].value(), '')
        self.assertEqual(response.context['cake_location_contacts'][str(self.location.pk)]['email'], '')
        self.assertNotContains(response, 'personal-only@example.com')
        self.customer.email = 'business@example.com'
        self.customer.save()
        self.assertEqual(self.client.get(reverse('cake-new')).context['form']['email'].value(), 'business@example.com')
