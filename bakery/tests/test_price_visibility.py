from datetime import date
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.management import call_command
from django.test import Client
from django.urls import reverse

from bakery import models as m
from bakery.services.access import can_view_prices
from bakery.services.orders import create_draft
from bakery.tests.test_foundation import FoundationFixture


class PriceVisibilityTests(FoundationFixture):
    def setUp(self):
        clock = patch('django.utils.timezone.now', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        call_command('setup_roles', stdout=StringIO())
        self.admin_user = get_user_model().objects.create_superuser('visibility-admin')
        self.client.force_login(self.user)
        self.delivery = date(2026, 10, 6)

    def hide(self):
        return m.LoginPreferences.objects.create(user=self.user, hide_prices=True)

    def login_data(self, **overrides):
        return {'username': self.user.username, 'role': Group.objects.get(name='CUSTOMER').pk,
                'is_active': 'on', **overrides}

    def test_existing_logins_keep_prices_and_hidden_prices_are_absent_from_html(self):
        order = create_draft(self.user, self.location.pk, self.delivery, {self.product.pk: 3})
        self.assertTrue(can_view_prices(self.user))
        self.assertContains(self.client.get(reverse('order-detail', args=[order.pk])), '$63.00')
        self.hide()
        self.assertFalse(can_view_prices(self.user))
        for url in [reverse('catalog', args=[self.customer.pk]), reverse('order-new') + f'?location={self.location.pk}',
                    reverse('order-detail', args=[order.pk]), reverse('orders'), reverse('dashboard')]:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, '$')
                self.assertNotContains(response, 'data-unit-cents')
                self.assertFalse(response.context['show_prices'])
                self.assertIn('no-store', response['Cache-Control'])
        detail = self.client.get(reverse('order-detail', args=[order.pk]))
        self.assertContains(detail, 'Print order')
        self.assertNotContains(detail, 'Unit price')
        self.assertContains(detail, '3 case')

    def test_hidden_price_endpoint_only_returns_availability_and_honors_location_access(self):
        params = {'location': self.location.pk, 'date': self.delivery.isoformat()}
        url = reverse('order-prices')
        self.assertEqual(self.client.get(url, params).json()['prices'][str(self.product.pk)], '2100')
        self.hide()
        response = self.client.get(url, params)
        self.assertEqual(set(response.json()), {'date', 'availability'})
        self.assertIs(response.json()['availability'][str(self.product.pk)], True)
        self.assertIs(response.json()['availability'][str(self.restricted.pk)], False)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertEqual(self.client.get(url, {**params, 'location': self.other_location.pk}).status_code, 404)
        self.assertEqual(self.client.get(url, {**params, 'date': 'bad'}).status_code, 400)

    def test_hidden_login_can_order_with_real_customer_override_and_cannot_change_setting(self):
        preferences = self.hide()
        m.CustomerPriceOverride.objects.create(customer=self.customer, product=self.product,
            override_price='17.25', effective_date=self.delivery)
        response = self.client.post(reverse('order-new'), {
            'location': self.location.pk, 'delivery_date': self.delivery.isoformat(),
            f'qty_{self.product.pk}': 2, 'unit_price': '0.01', 'hide_prices': ''})
        order = m.Order.objects.get()
        self.assertRedirects(response, reverse('order-detail', args=[order.pk]))
        self.assertEqual(order.total, Decimal('34.50'))
        self.assertNotContains(self.client.get(response.url), '$')
        self.assertRedirects(self.client.post(reverse('order-submit', args=[order.pk])),
                             reverse('order-detail', args=[order.pk]))
        self.assertNotContains(self.client.get(reverse('dashboard')), '$')
        self.assertEqual(self.client.post(reverse('workspace-user-edit', args=[self.user.pk]),
                                         self.login_data(hide_prices='')).status_code, 403)
        preferences.refresh_from_db()
        self.assertTrue(preferences.hide_prices)

    def test_admin_toggle_is_per_login_and_audited(self):
        other = get_user_model().objects.create_user('same-location-customer')
        m.CustomerAccess.objects.create(user=other, customer=self.customer, location=self.location)
        other_client = Client()
        other_client.force_login(other)
        admin = Client()
        admin.force_login(self.admin_user)
        url = reverse('workspace-user-edit', args=[self.user.pk])
        self.assertContains(admin.get(url), 'Hide prices for this login')
        self.assertRedirects(admin.post(url, self.login_data(hide_prices='on')), reverse('workspace-users'))
        self.assertNotContains(self.client.get(reverse('catalog', args=[self.customer.pk])), '$21.00')
        self.assertContains(other_client.get(reverse('catalog', args=[self.customer.pk])), '$21.00')
        self.assertTrue(admin.get(url).context['form']['hide_prices'].value())
        audit = m.MasterDataChange.objects.get(source='workspace:login-prices')
        self.assertEqual(audit.actor, self.admin_user)
        self.assertEqual(audit.after['hide_prices'], 'True')
        self.assertRedirects(admin.post(url, self.login_data()), reverse('workspace-users'))
        self.assertContains(self.client.get(reverse('catalog', args=[self.customer.pk])), '$21.00')

    def test_new_login_setting_and_staff_access(self):
        self.client.force_login(self.admin_user)
        response = self.client.post(reverse('workspace-user-create'), {
            'username': 'hidden-new-customer', 'role': Group.objects.get(name='CUSTOMER').pk,
            'password1': 'Test-only-visibility-428!', 'password2': 'Test-only-visibility-428!', 'hide_prices': 'on'})
        person = get_user_model().objects.get(username='hidden-new-customer')
        self.assertRedirects(response, reverse('workspace-user-edit', args=[person.pk]))
        self.assertFalse(can_view_prices(person))
        person.groups.set([Group.objects.get(name='BAKERY OFFICE')])
        self.assertTrue(can_view_prices(get_user_model().objects.get(pk=person.pk)))
        person.groups.set([Group.objects.get(name='ACCOUNTING')])
        self.assertTrue(can_view_prices(get_user_model().objects.get(pk=person.pk)))

    def test_access_manager_cannot_change_price_visibility(self):
        self.user.groups.add(Group.objects.get(name='BAKERY OFFICE'))
        response = self.client.post(reverse('workspace-user-edit', args=[self.admin_user.pk]), {'hide_prices': 'on'})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(m.LoginPreferences.objects.exists())
