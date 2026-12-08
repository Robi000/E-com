from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from marketplace.models import Block, Compound

from .models import LoginCode, Role, User


class CustomerSignupTests(TestCase):
    def setUp(self):
        self.compound = Compound.objects.create(name="Harbor", latitude=9, longitude=38)
        self.block = Block.objects.create(compound=self.compound, number=3, floors=4)
        self.other = Compound.objects.create(name="Terrace", latitude=9.01, longitude=38)
        self.other_block = Block.objects.create(compound=self.other, number=1)
        self.address = {
            "compound": self.compound.pk, "block": self.block.pk, "floor": 2,
            "door": "e12", "label": "home", "note": "Green gate",
        }

    @patch("accounts.views.send_operator_message")
    def test_signup_saves_verified_account_and_default_address_together(self, send):
        signup = reverse("accounts:signup")
        verify = reverse("accounts:signup_verify")
        self.assertContains(self.client.get(signup), "Request verification code")
        details = {**self.address, "phone": "0911000051", "full_name": "Aster Bekele", "language": "en"}
        self.assertRedirects(self.client.post(signup, details), verify)
        self.assertFalse(User.objects.get_by_phone("0911000051"))
        code = send.call_args.args[1]
        password = "Kites-over-the-market-31"
        wrong_code = "111111" if code != "111111" else "222222"
        verification = {"code": wrong_code, "password": password, "confirm_password": password}
        incorrect = self.client.post(verify, verification)
        self.assertContains(incorrect, "Invalid or expired code")
        self.assertEqual(LoginCode.objects.get().attempts, 1)
        self.assertFalse(User.objects.get_by_phone("0911000051"))
        self.assertRedirects(self.client.post(verify, {**verification, "code": code}), reverse("marketplace:shops"))
        user = User.objects.get_by_phone("0911000051")
        self.assertTrue(user.is_phone_verified)
        self.assertTrue(user.check_password(password))
        self.assertEqual(user.default_address.code, "HARBOR-B3-F2-DE12")
        self.assertEqual(self.client.get(reverse("marketplace:shops")).context["compound"], self.compound)

    @patch("accounts.views.send_operator_message")
    def test_signup_rejects_building_outside_selected_compound(self, send):
        response = self.client.post(reverse("accounts:signup"), {
            **self.address, "compound": self.other.pk, "phone": "0911000052",
            "full_name": "Test Customer", "language": "en",
        })
        self.assertContains(response, "Choose a building in the selected compound")
        send.assert_not_called()

    def test_address_book_supports_edit_default_and_removal(self):
        user = User.objects.create_user("0911000053", is_phone_verified=True)
        home = user.add_address(self.block, 0, "A1")
        self.client.force_login(user)
        address_list = reverse("marketplace:addresses")
        self.assertRedirects(self.client.post(reverse("marketplace:address"), {
            "compound": self.other.pk, "block": self.other_block.pk, "floor": 0,
            "door": "B2", "label": "work",
        }), address_list)
        work = user.addresses.exclude(pk=home.pk).get()
        self.assertEqual(user.default_address, home)
        edit = reverse("marketplace:address_edit", args=[work.pk])
        self.assertContains(self.client.get(edit), "Edit delivery address")
        self.assertRedirects(self.client.post(edit, {
            "compound": self.other.pk, "block": self.other_block.pk, "floor": 0,
            "door": "B3", "label": "work",
        }), address_list)
        self.assertEqual(user.addresses.get(pk=work.pk).door, "B3")
        action = reverse("marketplace:address_action", args=[work.pk])
        self.assertRedirects(self.client.post(action, {"action": "default"}), address_list)
        self.assertEqual(user.default_address, work)
        self.assertRedirects(self.client.post(action, {"action": "remove"}), address_list)
        self.assertEqual(user.default_address, home)
        stranger = User.objects.create_user("0911000054", is_phone_verified=True)
        self.client.force_login(stranger)
        self.assertEqual(self.client.get(reverse("marketplace:address_edit", args=[home.pk])).status_code, 404)


class AccountMenuTests(TestCase):
    def test_account_settings_keep_the_session_and_show_telegram_only_when_linked(self):
        user = User.objects.create_user("0911000055", "market-account-753", is_phone_verified=True)
        self.client.force_login(user)
        account = reverse("accounts:account")
        self.assertNotContains(self.client.get(account), "Disconnect Telegram")
        self.assertContains(self.client.get(account), "Saved addresses")
        user.link_telegram(5032, "tester")
        self.assertContains(self.client.get(account), "Disconnect Telegram")
        profile = reverse("accounts:profile")
        self.assertRedirects(self.client.post(profile, {
            "full_name": "Aster Buyer", "email": "aster@example.com", "language": "en", "role": Role.VENDOR,
        }), account)
        user.refresh_from_db()
        self.assertEqual(user.email, "aster@example.com")
        self.assertEqual(user.role, Role.CUSTOMER)
        password = "north-gate-flowers-243"
        self.assertRedirects(self.client.post(reverse("accounts:password"), {
            "old_password": "market-account-753", "password": password, "confirm_password": password,
        }), account)
        user.refresh_from_db()
        self.assertTrue(user.check_password(password))
        self.assertContains(self.client.get(account), "Aster Buyer")
        disconnect = reverse("accounts:disconnect_telegram")
        self.assertEqual(self.client.get(disconnect).status_code, 405)
        self.assertRedirects(self.client.post(disconnect), account)
        self.assertNotContains(self.client.get(account), "Disconnect Telegram")
        self.assertRedirects(self.client.post(reverse("accounts:sign_out")), reverse("marketplace:shops"))
        self.assertEqual(self.client.get(account).status_code, 302)

    @patch("accounts.views.send_operator_message")
    def test_customer_recovery_does_not_send_codes_for_vendor_accounts(self, send):
        user = User.objects.create_user("0911000056", "vendor-test-password", role=Role.VENDOR)
        response = self.client.post(reverse("accounts:recovery"), {"phone": user.phone})
        self.assertContains(response, "Password recovery is unavailable")
        send.assert_not_called()
