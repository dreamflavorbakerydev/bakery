from datetime import date

from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from bakery import models as m
from bakery.tests.test_foundation import FoundationFixture


class PersonalEmailTests(FoundationFixture):
    def setUp(self):
        self.user.email = 'original@example.com'
        self.user.save(update_fields=['email'])
        self.client.force_login(self.user)

    def test_own_email_can_be_updated_without_changing_other_contacts_or_requests(self):
        self.customer.email = 'business@example.com'
        self.customer.save()
        self.location.email = 'location@example.com'
        self.location.save()
        cake = m.CakeRequest.objects.create(location=self.location, created_by=self.user,
            date_needed=date(2026, 12, 1), details={'email': 'event@example.com'},
            submitted_details={'email': 'event@example.com'})
        response = self.client.get(reverse('account'))
        self.assertContains(response, 'Personal email')
        self.assertEqual(response.context['email_form']['email'].value(), 'original@example.com')
        response = self.client.post(reverse('account'), {'email': 'personal@example.com'})
        self.assertRedirects(response, reverse('account'))
        self.user.refresh_from_db()
        self.customer.refresh_from_db()
        self.location.refresh_from_db()
        cake.refresh_from_db()
        self.assertEqual(self.user.email, 'personal@example.com')
        self.assertEqual(self.customer.email, 'business@example.com')
        self.assertEqual(self.location.email, 'location@example.com')
        self.assertEqual(cake.details, {'email': 'event@example.com'})
        self.assertEqual(cake.submitted_details, {'email': 'event@example.com'})
        self.assertEqual(self.client.get(reverse('cake-new')).context['form']['email'].value(), 'location@example.com')

    def test_invalid_email_is_rejected_and_blank_email_is_allowed(self):
        response = self.client.post(reverse('account'), {'email': 'not-an-email'})
        self.assertContains(response, 'Enter a valid email address.')
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'original@example.com')
        self.assertRedirects(self.client.post(reverse('account'), {'email': ''}), reverse('account'))
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, '')

    def test_post_cannot_target_another_login_or_change_permissions(self):
        other = get_user_model().objects.create_user('personal-other', email='other@example.com')
        original_password = self.user.password
        self.client.post(reverse('account'), {'email': 'safe@example.com', 'user_id': other.pk,
            'pk': other.pk, 'username': other.username, 'is_superuser': 'on', 'is_staff': 'on',
            'is_active': '', 'password': 'injected-password', 'role': 'ADMINISTRATOR'})
        self.user.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.user.email, 'safe@example.com')
        self.assertEqual(other.email, 'other@example.com')
        self.assertEqual(self.user.username, 'test-customer')
        self.assertEqual(self.user.password, original_password)
        self.assertTrue(self.user.is_active)
        self.assertFalse(self.user.is_superuser)
        self.assertFalse(self.user.is_staff)
        self.assertFalse(self.user.groups.exists())
        self.assertFalse(self.user.has_perm('bakery.office_access'))
        self.assertEqual(self.client.get(reverse('account')).status_code, 200)

    def test_login_and_csrf_are_required(self):
        self.client.logout()
        self.assertEqual(self.client.post(reverse('account'), {'email': 'anonymous@example.com'}).status_code, 302)
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.user)
        self.assertEqual(protected.post(reverse('account'), {'email': 'forged@example.com'}).status_code, 403)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, 'original@example.com')

    def test_bakery_login_can_update_its_own_personal_email(self):
        admin = get_user_model().objects.create_superuser('personal-admin', email='old-admin@example.com')
        self.client.force_login(admin)
        self.assertRedirects(self.client.post(reverse('account'), {'email': 'admin@example.com'}), reverse('account'))
        admin.refresh_from_db()
        self.assertEqual(admin.email, 'admin@example.com')
        self.assertTrue(admin.is_superuser)
