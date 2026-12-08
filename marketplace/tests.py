import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import LoginCode, Role, User

from orders.models import Order

from .models import Block, Compound, Product, Vendor


class NearbyShopsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.origin = Compound.objects.create(name="C1", latitude=0, longitude=0)
        cls.local = Block.objects.create(compound=cls.origin, number=1, latitude=0, longitude=0.02)
        another = Compound.objects.create(name="C2", latitude=0, longitude=0.03)
        cls.remote = Block.objects.create(compound=another, number=1)
        cls.unmapped = Compound.objects.create(name="C3", address="By the market")
        cls.owner = User.objects.create_user("0911000001", role=Role.VENDOR)
        cls.fallback = Vendor.objects.create(name="Building pin", owner=cls.owner, block=cls.local, is_open=True)
        cls.closest = Vendor.objects.create(
            name="Shop pin", owner=cls.owner, block=cls.remote, is_open=True, latitude=0, longitude=0.001,
        )
        Vendor.objects.create(
            name="Far away", owner=cls.owner, block=cls.local, is_open=True, latitude=0, longitude=0.1,
        )
        Vendor.objects.create(name="No pin", owner=cls.owner, block=cls.remote, is_open=True)
        Vendor.objects.create(name="Closed", owner=cls.owner, block=cls.local)

    def test_distance_uses_shop_pin_and_falls_back_to_building_pin(self):
        nearest = list(Vendor.objects.nearest_to(self.origin))
        self.assertEqual([shop.pk for shop in nearest], [self.closest.pk, self.fallback.pk])
        self.assertAlmostEqual(nearest[0].distance_km, 0.111, places=3)
        self.assertAlmostEqual(nearest[1].distance_km, 2.224, places=3)
        self.assertIn("0.001", nearest[0].map_link)
        self.local.refresh_from_db()
        self.assertEqual(nearest[1].map_link, self.local.map_link)
        self.assertEqual(
            list(Vendor.objects.nearest_to(self.origin, max_km=Decimal("1")).values_list("pk", flat=True)),
            [self.closest.pk],
        )

    def test_serving_requires_gps_and_active_compounds(self):
        self.assertFalse(Vendor.objects.nearest_to(self.unmapped).exists())
        self.assertFalse(self.closest.serves(self.unmapped))
        self.origin.pause()
        self.assertFalse(self.closest.serves(self.origin))

    def test_admin_and_models_reject_incomplete_pins(self):
        self.closest.latitude = None
        with self.assertRaises(ValidationError):
            self.closest.full_clean()

    def test_nearby_page_and_api_use_the_same_ranking(self):
        page = self.client.get(reverse("marketplace:shops"), {"compound": self.origin.pk})
        self.assertContains(page, "0.11 km")
        self.assertNotContains(page, "Far away")
        api = self.client.get(reverse("marketplace:nearby"), {"compound": self.origin.pk})
        self.assertEqual([shop["id"] for shop in api.json()["data"]["shops"]], [self.closest.pk, self.fallback.pk])

    def test_only_shop_owner_can_edit_the_pickup_pin_and_radius(self):
        stranger = User.objects.create_user("0911000002", role=Role.VENDOR)
        location = reverse("marketplace:location", args=[self.closest.pk])
        payload = {"address": "South gate", "latitude": "0", "longitude": "0.005", "max_delivery_km": "2"}
        self.client.force_login(stranger)
        self.assertEqual(self.client.post(location, payload).status_code, 404)
        self.client.force_login(self.owner)
        self.assertRedirects(self.client.post(location, payload), location)
        self.closest.refresh_from_db()
        self.assertEqual(self.closest.coordinates, (Decimal("0"), Decimal("0.005")))
        self.assertEqual(self.closest.address, "South gate")
        self.assertEqual(self.closest.max_delivery_km, Decimal("2"))


class GuestCartTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.compound = Compound.objects.create(name="Hill", latitude=9, longitude=38, delivery_fee=30)
        cls.block = Block.objects.create(compound=cls.compound, number=1)
        cls.owner = User.objects.create_user("0911000161", role=Role.VENDOR)
        cls.customer = User.objects.create_user("0911000162", "cart-test-password", is_phone_verified=True)
        cls.address = cls.customer.add_address(cls.block, 0, "1")
        cls.shop = Vendor.objects.create(
            owner=cls.owner, block=cls.block, name="Hill Market", latitude=9, longitude=38.001, is_open=True,
        )
        cls.other = Vendor.objects.create(
            owner=cls.owner, block=cls.block, name="Outside Market", latitude=9, longitude=38.1, is_open=True,
        )
        cls.tomato = Product.objects.create(vendor=cls.shop, name="Tomatoes", price=100)
        cls.bread = Product.objects.create(vendor=cls.shop, name="Fresh bread", price=75)
        cls.milk = Product.objects.create(vendor=cls.other, name="Milk", price=80)

    def add(self, product, **data):
        return self.client.post(reverse("marketplace:add_to_cart", args=[product.vendor_id, product.pk]), data,
                                HTTP_ACCEPT="application/json")

    def quantities(self):
        return {f"quantity_{self.tomato.pk}": 1, f"quantity_{self.bread.pk}": 2}

    def test_language_switch_localizes_checkout_and_uses_catalog_names(self):
        self.tomato.name_am = "ቲማቲም"
        self.tomato.save(update_fields=["name_am"])
        self.add(self.tomato)
        self.client.force_login(self.customer)
        checkout = reverse("marketplace:cart_checkout")
        response = self.client.post(reverse("set_language"), {"language": "am", "next": checkout}, follow=True)
        self.assertContains(response, '<html lang="am">')
        self.assertContains(response, "ትዕዛዝ አስገባ")
        self.assertContains(response, "1 × ቲማቲም")
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.language, "am")
        english = self.client.post(reverse("set_language"), {"language": "en", "next": checkout}, follow=True)
        self.assertContains(english, '<html lang="en">')
        self.assertContains(english, "Place order")

    def test_offline_menu_snapshot_is_public_and_has_a_menu_timestamp(self):
        self.add(self.bread)
        self.client.force_login(self.customer)
        url = reverse("marketplace:public_menu", args=[self.shop.pk], query={"lang": "am"})
        page = self.client.get(url)
        self.assertEqual(page["X-Tulu-Public-Menu"], "1")
        self.assertEqual(page["Content-Language"], "am")
        self.assertContains(page, "Fresh bread")
        self.assertContains(page, "የመጨረሻ የዝርዝሩ ማሻሻያ")
        self.assertContains(page, "<time datetime=")
        self.assertNotContains(page, "csrfmiddlewaretoken")
        self.assertNotContains(page, self.customer.phone)
        self.assertNotContains(page, "data-shell-user")
        self.assertFalse(page.cookies)

    def test_offline_draft_requires_confirmation_and_uses_live_prices_and_stock(self):
        self.add(self.bread)
        self.bread.mark_finished()
        self.tomato.set_price(Decimal("120.00"))
        draft = {"id": str(uuid4()), "shop": self.shop.pk, "items": [
            {"id": self.tomato.pk, "quantity": 2, "name": "Tomatoes", "price": "1.00"},
            {"id": self.bread.pk, "quantity": 1, "name": "Fresh bread"},
            {"id": self.milk.pk, "quantity": 1, "name": "Milk"},
        ]}
        url = reverse("marketplace:draft")
        review = self.client.get(url)
        cart_key = review.context["cart"].checkout_key
        data = {"draft": json.dumps(draft), "cart_key": cart_key}
        refused = self.client.post(url, data)
        self.assertContains(refused, "Review and confirm before replacing your current cart.")
        self.assertEqual(refused.context["cart"].count, 1)
        restored = self.client.post(url, {**data, "replace": "on"}, follow=True)
        self.assertContains(restored, "240.00 ETB")
        self.assertContains(restored, "Fresh bread, Milk")
        self.assertEqual(restored.context["imported_draft"], draft["id"])
        self.assertFalse(Order.objects.exists())

    def test_install_manifest_and_worker_use_the_local_shell(self):
        manifest = self.client.get(reverse("manifest"))
        self.assertEqual(manifest["Content-Type"], "application/manifest+json")
        self.assertEqual(manifest.json()["scope"], "/")
        self.assertEqual({icon["sizes"] for icon in manifest.json()["icons"]}, {"192x192", "512x512"})
        worker = self.client.get(reverse("serviceworker"))
        self.assertContains(worker, "tulu-public-menus")
        self.assertContains(worker, '/offline/?lang=am')
        self.assertEqual(worker["Cache-Control"], "no-cache")

    def test_public_product_search_and_compound_filter(self):
        browse = reverse("marketplace:shops")
        public = self.client.get(browse, {"q": "Fresh bread"})
        self.assertContains(public, "Hill Market")
        self.assertContains(public, "Fresh bread")
        self.assertNotContains(public, "Outside Market")
        self.assertContains(self.client.get(browse), "Outside Market")
        pick = self.client.post(reverse("marketplace:compound"), {"compound": self.compound.pk}, follow=True)
        self.assertContains(pick, "30.00 ETB delivery")
        self.assertContains(pick, "0.11 km")
        self.assertNotContains(pick, "Outside Market")

    def test_guest_cart_survives_login_and_a_checkout_retry(self):
        menu = reverse("marketplace:menu", args=[self.shop.pk])
        self.assertContains(self.client.get(menu), "Fresh bread")
        self.assertEqual(self.add(self.tomato).json()["count"], 1)
        self.assertEqual(self.add(self.bread).json()["count"], 2)
        cart = reverse("marketplace:cart")
        self.assertContains(self.client.get(cart), "175.00 ETB")
        checkout = reverse("marketplace:cart_checkout")
        login = reverse("accounts:auth", query={"next": checkout})
        self.assertRedirects(self.client.post(cart, {**self.quantities(), "action": "checkout"}), login)
        self.assertRedirects(self.client.post(login, {
            "phone": self.customer.phone, "password": "cart-test-password", "next": checkout,
        }), checkout)
        review = self.client.get(checkout)
        self.assertContains(review, "1 × Tomatoes")
        self.assertContains(review, "2 × Fresh bread")
        self.assertContains(review, "280.00")
        self.assertFalse(Order.objects.exists())
        form = review.context["form"]
        payload = {name: form[name].value() for name in ("checkout_key", "menu_version")}
        payload["address"] = self.address.pk
        placed = self.client.post(checkout, payload)
        order = Order.objects.get()
        self.assertRedirects(placed, reverse("orders:detail", args=[order.code]))
        self.assertRedirects(self.client.post(checkout, payload), reverse("orders:detail", args=[order.code]))
        self.assertEqual(Order.objects.count(), 1)
        self.assertContains(self.client.get(cart), "Your cart is empty")

    def test_cart_removal_and_explicit_shop_replacement(self):
        self.add(self.bread)
        self.add(self.tomato)
        cart = reverse("marketplace:cart")
        self.assertRedirects(self.client.post(cart, {"remove": self.tomato.pk}), cart)
        self.assertNotContains(self.client.get(cart), "Tomatoes")
        conflict = self.add(self.milk)
        self.assertEqual(conflict.status_code, 409)
        self.assertTrue(conflict.json()["confirm"])
        self.assertContains(self.client.get(cart), "Fresh bread")
        confirmation = self.client.get(conflict.json()["url"])
        result = self.add(self.milk, replace_cart_key=confirmation.context["cart_key"])
        self.assertEqual(result.status_code, 200)
        self.assertContains(self.client.get(cart), "Milk")
        self.assertNotContains(self.client.get(cart), "Fresh bread")

    def test_checkout_can_edit_and_select_an_address_and_review_a_new_fee(self):
        other = Compound.objects.create(name="Garden", latitude=9, longitude=38.002, delivery_fee=45)
        block = Block.objects.create(compound=other, number=2)
        work = self.customer.add_address(block, 0, "7", label="work")
        self.add(self.tomato)
        self.add(self.bread)
        self.client.force_login(self.customer)
        checkout = reverse("marketplace:cart_checkout")
        address_book = reverse("marketplace:addresses", query={"next": checkout})
        selected_checkout = reverse("marketplace:cart_checkout", query={"address": work.pk})
        self.assertContains(self.client.get(address_book), selected_checkout)
        self.assertEqual(self.client.get(selected_checkout).context["selected_address"], work)
        edit = reverse("marketplace:address_edit", args=[work.pk])
        self.assertRedirects(self.client.post(edit, {
            "compound": other.pk, "block": block.pk, "floor": 0, "door": "8", "label": "work", "next": checkout,
        }), selected_checkout)
        review = self.client.get(selected_checkout)
        self.assertEqual(review.context["selected_address"].door, "8")
        self.assertEqual(review.context["total"], Decimal("220.00"))
        self.assertContains(review, "1 × Fresh bread")
        self.assertContains(review, "Cash on delivery")
        form = review.context["form"]
        payload = {name: form[name].value() for name in ("checkout_key", "menu_version", "address", "delivery_fee")}
        Compound.objects.filter(pk=other.pk).update(delivery_fee=50)
        changed = self.client.post(selected_checkout, payload)
        self.assertContains(changed, "The delivery fee changed")
        self.assertEqual(changed.context["total"], Decimal("225.00"))
        self.assertFalse(Order.objects.exists())
        payload["delivery_fee"] = changed.context["form"]["delivery_fee"].value()
        placed = self.client.post(selected_checkout, payload)
        order = Order.objects.get()
        self.assertRedirects(placed, reverse("orders:detail", args=[order.code]))
        self.assertEqual(order.address_id, work.pk)
        self.assertEqual(order.total, Decimal("225.00"))
        self.assertEqual(self.customer.default_address, self.address)

    @patch("accounts.views.send_operator_message")
    def test_password_recovery_returns_to_checkout_with_the_guest_cart(self, send):
        self.add(self.tomato)
        checkout = reverse("marketplace:cart_checkout")
        recovery = reverse("accounts:recovery", query={"next": checkout})
        verify = reverse("accounts:recovery_verify", query={"next": checkout})
        self.assertRedirects(self.client.post(recovery, {"phone": self.customer.phone}), verify)
        resend = reverse("accounts:recovery_resend")
        throttled = self.client.post(resend, {"next": checkout}, follow=True)
        self.assertContains(throttled, "Please wait before requesting another code.")
        send.assert_called_once()
        LoginCode.objects.filter(phone=self.customer.phone).update(created_at=timezone.now() - timedelta(minutes=2))
        cache.delete("accounts:otp:issue:" + self.customer.phone)
        self.assertContains(self.client.post(resend, {"next": checkout}, follow=True), "A new verification code was requested.")
        self.assertEqual(send.call_count, 2)
        code = send.call_args.args[1]
        password = "saffron-forest-782"
        fields = {"password": password, "confirm_password": password}
        wrong_code = "000000" if code != "000000" else "111111"
        self.assertContains(self.client.post(verify, {**fields, "code": wrong_code}), "Invalid or expired code")
        login = reverse("accounts:auth", query={"next": checkout})
        self.assertRedirects(self.client.post(verify, {**fields, "code": code}), login)
        self.assertRedirects(self.client.post(login, {"phone": self.customer.phone, "password": password}), checkout)
        self.assertContains(self.client.get(checkout), "1 × Tomatoes")

    @patch("accounts.views.send_operator_message")
    def test_cart_survives_signup_and_flags_catalog_changes(self, send):
        self.add(self.tomato)
        self.add(self.bread)
        checkout = reverse("marketplace:cart_checkout")
        signup = reverse("accounts:signup", query={"next": checkout})
        response = self.client.post(signup, {
            "phone": "0911000163", "full_name": "Guest Buyer", "language": "en", "next": checkout,
            "compound": self.compound.pk, "block": self.block.pk, "floor": 0, "door": "2", "label": "home",
        })
        verify = reverse("accounts:signup_verify", query={"next": checkout})
        self.assertRedirects(response, verify)
        self.assertRedirects(self.client.post(verify, {
            "code": send.call_args.args[1], "password": "market-guest-pass-71", "confirm_password": "market-guest-pass-71",
            "next": checkout,
        }), checkout)
        review = self.client.get(checkout)
        self.assertEqual(review.context["selected_address"].door, "2")
        self.assertContains(review, "1 × Fresh bread")
        self.tomato.price = Decimal("125.00")
        self.tomato.save(update_fields=["price"])
        self.bread.mark_finished()
        response = self.client.get(checkout, follow=True)
        self.assertContains(response, "This item is no longer available.")
        self.assertContains(response, "Price updated from 100.00 ETB")
        self.client.post(reverse("marketplace:cart"), {"remove": self.bread.pk})
        self.assertContains(self.client.get(checkout), "155.00")
