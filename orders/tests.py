from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from accounts.models import Role, User
from marketplace.models import Block, Compound, Product, Vendor

from .models import Order, OrderEvent, PaymentMethod, PaymentStatus, Status


class OrderFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.customer = User.objects.create_user("0911000011", "test-password", is_phone_verified=True)
        cls.owner = User.objects.create_user("0911000012", role=Role.VENDOR)
        cls.stranger = User.objects.create_user("0911000013", is_phone_verified=True)
        cls.admin = User.objects.create_superuser("0911000014", "test-password")
        cls.compound = Compound.objects.create(name="C1", latitude=9, longitude=38)
        cls.block = Block.objects.create(compound=cls.compound, number=1)
        cls.address = cls.customer.add_address(cls.block, 0, "2")
        cls.vendor = Vendor.objects.create(
            name="Local shop", owner=cls.owner, block=cls.block, latitude=9, longitude=38.001,
            is_open=True, commission_rate=Decimal("10.00"),
        )
        cls.product = Product.objects.create(vendor=cls.vendor, name="Bread", price=Decimal("100.00"))

    def place(self, **kwargs):
        return Order.create_from_cart(self.customer, self.vendor, [(self.product, 2)], self.address, **kwargs)

    def test_only_cash_and_same_gps_coverage_as_discovery(self):
        with self.assertRaises(ValidationError):
            self.place(payment_method="telebirr")
        order = self.place()
        self.assertEqual(order.payment_method, PaymentMethod.CASH)
        self.assertEqual(order.distance_km, Decimal("0.110"))
        self.assertEqual(order.commission_amount, Decimal("20.00"))
        self.vendor.max_delivery_km = Decimal("0.05")
        self.vendor.save(update_fields=["max_delivery_km"])
        self.assertFalse(Vendor.objects.nearest_to(self.compound).exists())
        with self.assertRaises(ValidationError):
            self.place()

    def test_acceptance_and_receipt_are_repeat_safe(self):
        order = self.place()
        with self.assertRaises(PermissionDenied):
            order.accept(self.stranger)
        with self.assertRaises(ValidationError):
            order.deliver(self.customer)
        order.accept(self.owner)
        order.accept(self.owner)
        self.assertEqual(order.status, Status.ON_THE_WAY)
        self.assertEqual(order.events.filter(to_status=Status.ON_THE_WAY).count(), 1)
        with self.assertRaises(PermissionDenied):
            order.deliver(self.owner)
        order.deliver(self.customer)
        order.deliver(self.customer)
        self.assertEqual(order.status, Status.DELIVERED)
        self.assertTrue(order.is_paid)
        self.assertEqual(order.shop_owes_amount, Decimal("20.00"))
        self.assertEqual(
            list(order.events.filter(kind=OrderEvent.Kind.STATUS).values_list("to_status", flat=True)),
            [Status.PENDING, Status.ON_THE_WAY, Status.DELIVERED],
        )
        self.vendor.refresh_from_db()
        self.assertEqual(self.vendor.total_orders, 1)

    def test_platform_orders_still_use_a_rider_without_extra_delivery_steps(self):
        self.vendor.delivery_mode = Vendor.DeliveryMode.PLATFORM
        self.vendor.save(update_fields=["delivery_mode"])
        order = self.place()
        with self.assertRaises(ValidationError):
            order.accept(self.owner)
        order.refresh_from_db()
        self.assertEqual(order.status, Status.PENDING)
        rider = User.objects.create_user("0911000015", role=Role.RIDER)
        rider.get_rider_profile().go_on_duty(self.compound)
        order.accept(self.owner)
        self.assertEqual(order.rider_id, rider.pk)
        self.assertEqual(order.status, Status.ON_THE_WAY)
        order.deliver(self.customer)
        self.assertEqual(order.shop_owes_amount, Decimal("20.00"))
        self.assertFalse(order.cash_with_rider)

    def test_checkout_notifications_and_monthly_settlement(self):
        self.client.force_login(self.customer)
        menu = reverse("marketplace:menu", args=[self.vendor.pk])
        self.assertContains(self.client.get(menu), "Add to cart")
        payload = {
            "checkout_key": str(uuid4()), "address": self.address.pk,
            f"quantity_{self.product.pk}": 2,
        }
        response = self.client.post(menu, payload)
        order = Order.objects.get(customer=self.customer)
        detail = reverse("orders:detail", args=[order.code])
        self.assertRedirects(response, detail)
        self.assertRedirects(self.client.post(menu, payload), detail)
        self.assertEqual(Order.objects.count(), 1)
        self.client.force_login(self.owner)
        decision = reverse("orders:vendor_decision", args=[order.code])
        self.assertContains(self.client.get(reverse("orders:vendor")), "Accept and start delivery")
        self.assertRedirects(self.client.post(decision, {"decision": "accept"}), reverse("orders:vendor"))
        updates = reverse("orders:updates")
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(updates).json()["data"], [])
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.client.force_login(self.customer)
        events = self.client.get(updates).json()["data"]
        self.assertEqual([event["code"] for event in events], [order.code])
        self.assertEqual(events[0]["status_label"], "On the way")
        self.assertEqual(self.client.get(updates, {"after": events[0]["id"]}).json()["data"], [])
        self.assertRedirects(self.client.post(reverse("orders:confirm", args=[order.code])), detail)
        self.assertContains(self.client.get(detail), "Delivered")
        report = reverse("orders:commissions")
        payload = {"shop": self.vendor.pk, "month": timezone.localdate().strftime("%Y-%m")}
        self.client.force_login(self.owner)
        page = self.client.get(report, payload)
        self.assertContains(page, "Outstanding commission")
        self.assertContains(page, "20.00 ETB", count=3)
        self.assertEqual(page.context["totals"]["due"], Decimal("20.00"))
        self.assertEqual(page.context["totals"]["received"], Decimal("0.00"))
        self.assertEqual(self.client.post(report, payload).status_code, 403)
        self.client.force_login(self.admin)
        admin_page = self.client.get(report, payload)
        payload["as_of"] = admin_page.context["report_at"]
        self.assertEqual(self.client.post(report, payload).status_code, 302)
        self.assertEqual(self.client.post(report, payload).status_code, 302)
        order.refresh_from_db()
        self.assertTrue(order.vendor_is_settled)
        self.assertEqual(order.events.filter(kind=OrderEvent.Kind.PAYMENT).count(), 1)
        self.assertEqual(Order.objects.vendor_balance(self.vendor)["shop_owes_us"], 0)
        self.client.force_login(self.owner)
        settled = self.client.get(report, {"shop": self.vendor.pk, "month": payload["month"]})
        self.assertContains(settled, "Recorded as received")
        self.assertEqual(settled.context["totals"]["received"], Decimal("20.00"))
        self.assertEqual(settled.context["totals"]["due"], Decimal("0.00"))

    def test_inbox_expires_unanswered_orders_and_customer_gets_alternatives(self):
        inbox = reverse("orders:inbox")
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(inbox), "0 waiting")
        order = self.place()
        self.assertContains(self.client.get(inbox), order.code)
        stranger_vendor = User.objects.create_user("0911000018", role=Role.VENDOR)
        self.client.force_login(stranger_vendor)
        self.assertNotContains(self.client.get(inbox), order.code)
        Order.objects.filter(pk=order.pk).update(created_at=timezone.now() - timedelta(minutes=11))
        self.client.force_login(self.customer)
        events = self.client.get(reverse("orders:updates")).json()["data"]
        self.assertEqual([event["status"] for event in events], [Status.CANCELLED])
        self.assertEqual(events[0]["status_label"], "Timed out")
        self.assertEqual(events[0]["reason"], "The shop did not answer in time.")
        order.refresh_from_db()
        self.assertTrue(order.was_unanswered)
        page = self.client.get(reverse("orders:detail", args=[order.code]))
        self.assertContains(page, "The shop did not answer in time.")
        self.assertContains(page, "Find another shop near this address")
        response = self.client.get(reverse("marketplace:shops"), {"compound": self.compound.pk, "exclude": self.vendor.pk})
        self.assertNotContains(response, self.vendor.name)
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get(inbox), order.code)
        with self.assertRaises(ValidationError):
            order.accept(self.owner)

    def test_vendor_stock_and_pause_controls_update_checkout(self):
        self.client.force_login(self.owner)
        portal = self.client.get(reverse("orders:vendor"))
        self.assertContains(portal, "Pause orders")
        products = self.client.get(reverse("orders:vendor", query={"tab": "products"}))
        self.assertContains(products, "Mark Bread sold out")
        product_action = reverse("marketplace:product_availability", args=[self.vendor.pk, self.product.pk])
        self.assertEqual(self.client.post(product_action, {"action": "sold_out"}).status_code, 302)
        with self.assertRaises(ValidationError):
            self.place()
        self.assertEqual(self.client.post(product_action, {"action": "available"}).status_code, 302)
        shop_action = reverse("marketplace:availability", args=[self.vendor.pk])
        self.assertEqual(self.client.post(shop_action, {"action": "pause"}).status_code, 302)
        self.assertFalse(Vendor.objects.nearest_to(self.compound).exists())
        with self.assertRaises(ValidationError):
            self.place()
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.post(shop_action, {"action": "open"}).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(shop_action, {"action": "open"}).status_code, 302)
        self.assertEqual(self.place().status, Status.PENDING)

    def test_role_detail_links_and_rider_compound_work_without_drawers(self):
        order = self.place()
        vendor_detail = reverse("orders:vendor_order", args=[order.code])
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(vendor_detail).status_code, 404)
        self.client.force_login(self.owner)
        page = self.client.get(vendor_detail)
        self.assertContains(page, "Accept and start delivery")
        self.assertContains(page, "image/logo/LOGO.png")

        rider = User.objects.create_user("0911000019", role=Role.RIDER)
        rider_detail = reverse("orders:rider_delivery", args=[order.code])
        compound = reverse("orders:rider_compound")
        self.client.force_login(rider)
        self.assertEqual(self.client.get(rider_detail).status_code, 404)
        self.assertRedirects(self.client.post(compound, {"compound": self.compound.pk}), reverse("orders:rider"))
        self.assertEqual(rider.get_rider_profile().current_compound_id, self.compound.pk)

        Order.objects.filter(pk=order.pk).update(rider=rider, status=Status.ON_THE_WAY)
        self.assertContains(self.client.get(rider_detail), self.vendor.name)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(rider_detail).status_code, 403)

    def test_vendor_cards_show_cash_and_limit_drop_off_to_shop_deliveries(self):
        self.address.note = "Use the side entrance"
        self.address.save(update_fields=["note"])
        shop_order = self.place(customer_note="Please ring when you arrive")
        shop_order.refresh_from_db()
        self.vendor.delivery_mode = Vendor.DeliveryMode.PLATFORM
        self.vendor.save(update_fields=["delivery_mode"])
        rider_order = self.place()
        self.client.force_login(self.owner)

        inbox = self.client.get(reverse("orders:inbox"))
        self.assertContains(inbox, shop_order.code)
        self.assertContains(inbox, rider_order.code)
        self.assertContains(inbox, "Cash to collect", count=1)
        self.assertContains(inbox, "Cash the rider collects", count=1)
        self.assertContains(inbox, "Use the side entrance", count=1)
        self.assertContains(inbox, "Please ring when you arrive", count=1)
        self.assertContains(inbox, self.customer.call_link, count=1)
        self.assertContains(inbox, escape(shop_order.directions_link), count=1)
        rider_detail = self.client.get(reverse("orders:vendor_order", args=[rider_order.code]))
        self.assertNotContains(rider_detail, self.customer.call_link)
        self.assertNotContains(rider_detail, rider_order.readable_address)

    def test_rider_duty_controls_assignment_without_removing_active_deliveries(self):
        rider = User.objects.create_user("0911000020", role=Role.RIDER)
        duty = reverse("orders:rider_duty")
        dashboard = reverse("orders:rider")
        self.client.force_login(self.customer)
        self.assertEqual(self.client.post(duty, {"on_duty": "on"}).status_code, 403)
        self.client.force_login(rider)
        self.assertContains(self.client.get(dashboard), 'aria-checked="false"')
        self.assertEqual(self.client.get(duty).status_code, 405)
        self.assertRedirects(self.client.post(duty, {"on_duty": "on"}), dashboard)
        self.assertContains(self.client.get(dashboard), "No deliveries assigned yet.")
        self.assertRedirects(self.client.post(reverse("orders:rider_compound"), {"compound": self.compound.pk}), dashboard)
        profile = rider.get_rider_profile()
        self.assertEqual(profile.current_compound, self.compound)
        self.assertRedirects(self.client.post(duty, {"on_duty": "on"}), dashboard)
        self.assertEqual(rider.get_rider_profile().on_duty_since, profile.on_duty_since)

        self.vendor.delivery_mode = Vendor.DeliveryMode.PLATFORM
        self.vendor.save(update_fields=["delivery_mode"])
        self.block.entrance_note = "South gate desk"
        self.block.save(update_fields=["entrance_note"])
        self.address.note = "Call from the front step"
        self.address.save(update_fields=["note"])
        order = self.place(customer_note="Ring the bell once")
        order.accept(self.owner)
        self.assertEqual(order.rider, rider)
        self.assertRedirects(self.client.post(duty, {"on_duty": "off"}), dashboard)

        page = self.client.get(dashboard)
        for text in (order.readable_address, "South gate desk", "Call from the front step", "Ring the bell once",
                     "Cash to collect", "For the shop", self.customer.call_link, escape(order.directions_link)):
            self.assertContains(page, text)
        self.assertNotContains(page, "Confirm receipt")
        self.assertFalse(rider.get_rider_profile().is_on_duty)
        self.assertEqual(rider.get_rider_profile().current_compound, self.compound)
        with self.assertRaises(ValidationError):
            self.place().accept(self.owner)
        Order.objects.filter(pk=order.pk).update(payment_status=PaymentStatus.PAID)
        self.assertNotContains(self.client.get(dashboard), "Cash to collect")
        order.deliver(self.customer)
        self.assertNotContains(self.client.get(dashboard), order.code)

    def test_reorder_reviews_current_menu_and_any_later_price_change(self):
        milk = Product.objects.create(vendor=self.vendor, name="Milk", price=Decimal("70.00"))
        old = Order.create_from_cart(self.customer, self.vendor, [(self.product, 2), (milk, 1)], self.address)
        old.accept(self.owner)
        old.deliver(self.customer)
        milk.mark_finished()
        self.product.set_price(Decimal("110.00"))
        self.client.force_login(self.customer)
        reorder = reverse("orders:reorder", args=[old.code])
        cart = reverse("marketplace:cart")
        old_link = reverse("marketplace:menu", args=[self.vendor.pk], query={"reorder": old.code})
        self.assertRedirects(self.client.get(old_link), reorder)
        self.assertContains(self.client.get(reorder), "Unavailable items left out")
        self.assertContains(self.client.get(cart), "Your cart is empty")
        response = self.client.post(reorder, follow=True)
        self.assertEqual(response.request["PATH_INFO"], cart)
        self.assertContains(response, "Unavailable items left out")
        self.assertContains(response, "Milk")
        self.assertContains(response, "110.00 ETB")
        self.assertEqual(response.context["lines"][0].quantity, 2)
        self.assertEqual(Order.objects.for_customer(self.customer).count(), 1)
        checkout = reverse("marketplace:cart_checkout")
        form = self.client.get(checkout).context["form"]
        payload = {
            "checkout_key": form["checkout_key"].value(),
            "menu_version": form["menu_version"].value(),
            "address": self.address.pk,
        }
        self.product.set_price(Decimal("120.00"))
        stale = self.client.post(checkout, payload)
        self.assertContains(stale, "The menu changed")
        self.assertEqual(Order.objects.for_customer(self.customer).count(), 1)
        payload["menu_version"] = stale.context["form"]["menu_version"].value()
        self.assertEqual(self.client.post(checkout, payload).status_code, 302)
        self.assertEqual(Order.objects.for_customer(self.customer).exclude(pk=old.pk).get().subtotal, Decimal("240.00"))

    def test_reorder_requires_confirmation_to_replace_a_changed_cart(self):
        old = self.place()
        old.accept(self.owner)
        old.deliver(self.customer)
        self.client.force_login(self.customer)
        add = reverse("marketplace:add_to_cart", args=[self.vendor.pk, self.product.pk])
        self.client.post(add)
        reorder = reverse("orders:reorder", args=[old.code])
        review = self.client.post(reorder)
        self.assertContains(review, "Replace cart and review")
        cart_key = review.context["cart"].checkout_key
        self.client.post(add)
        changed = self.client.post(reorder, {"replace_cart_key": cart_key})
        self.assertContains(changed, "Replace cart and review")
        self.assertEqual(changed.context["cart"].count, 2)
        self.assertRedirects(self.client.post(reorder, {
            "replace_cart_key": changed.context["cart"].checkout_key,
        }), reverse("marketplace:cart"))

    def test_decline_reason_is_shown_in_detail_and_live_updates(self):
        order = self.place()
        self.client.force_login(self.owner)
        self.client.post(reverse("orders:vendor_decision", args=[order.code]), {
            "decision": "reject", "reason": "We sold out of bread.",
        })
        self.client.force_login(self.customer)
        detail = self.client.get(reverse("orders:detail", args=[order.code]))
        self.assertContains(detail, "Declined")
        self.assertContains(detail, "We sold out of bread.")
        self.assertContains(detail, f"?compound={self.compound.pk}&amp;exclude={self.vendor.pk}")
        self.assertNotContains(detail, "Confirm receipt")
        event, = self.client.get(reverse("orders:updates")).json()["data"]
        self.assertEqual(event["reason"], "We sold out of bread.")

    def test_admin_overview_collects_only_relevant_exceptions(self):
        self.client.force_login(self.customer)
        overview = reverse("operations_overview")
        self.assertEqual(self.client.get(overview).status_code, 302)
        missing = Compound.objects.create(name="Unmapped Hill")
        building = Block.objects.create(compound=missing, number=1)
        unmapped = Vendor.objects.create(name="Unmapped Shop", owner=self.owner, block=building)
        missed = self.place()
        Order.objects.filter(pk=missed.pk).update(created_at=timezone.now() - timedelta(minutes=11))
        completed = self.place()
        completed.accept(self.owner)
        completed.deliver(self.customer)
        last_month = timezone.now() - timedelta(days=35)
        Order.objects.filter(pk=completed.pk).update(delivered_at=last_month)
        self.client.force_login(self.admin)
        page = self.client.get(overview)
        self.assertContains(page, missing.display_name)
        self.assertContains(page, unmapped.name)
        self.assertContains(page, missed.code)
        self.assertContains(page, "20.00 ETB outstanding")
        self.assertContains(self.client.get(reverse("admin:index")), "Open operations overview")
