from django.conf import settings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse


class SessionInactivityTimeoutTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username='session-timeout-user',
            password='test-password',
            is_superuser=True,
            is_staff=True,
        )
        self.client.force_login(self.user)

    def test_authenticated_dashboard_shows_idle_countdown_and_keep_button(self):
        response = self.client.get(reverse('customers_list'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Are you still there?')
        self.assertContains(response, 'session-timeout-countdown')
        self.assertContains(response, 'Keep me in')
        self.assertContains(response, '10 * 60 * 1000')
        self.assertContains(response, '60 * 1000')
        self.assertContains(response, '[hidden]')
        self.assertContains(response, 'setInterval(updateCountdown, 1000)')

    def test_session_activity_endpoint_refreshes_authenticated_session(self):
        response = self.client.post(reverse('session_activity'))

        self.assertEqual(response.status_code, 204)
        self.assertEqual(
            self.client.session.get_expiry_age(),
            settings.SESSION_COOKIE_AGE,
        )

    def test_session_activity_endpoint_requires_authentication(self):
        self.client.logout()

        response = self.client.post(reverse('session_activity'))

        self.assertRedirects(
            response,
            f"{reverse('login')}?next={reverse('session_activity')}",
        )
