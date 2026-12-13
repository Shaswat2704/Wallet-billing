from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from core import services
from core.models import Profile, RechargeTransaction, Session, Wallet, WalletEntry

User = get_user_model()
SECRET = {"HTTP_X_WEBHOOK_SECRET": "mock-secret"}


class BaseCase(APITestCase):
    def setUp(self):
        self.now = timezone.now()
        patcher = mock.patch("core.services.now", side_effect=lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.user = self.make_user("alice", "USER")
        self.provider = self.make_user("dr_bob", "PROVIDER", rate="50.00")
        self.uc = self.client_for(self.user)
        self.pc = self.client_for(self.provider)

    # helpers
    def make_user(self, name, role, rate="50.00"):
        u = User.objects.create_user(username=name, password="pass1234")
        Profile.objects.create(user=u, role=role, per_minute_rate=Decimal(rate))
        Wallet.objects.create(user=u)
        return u

    def client_for(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    def fund(self, amount, user=None):
        user = user or self.user
        w = Wallet.objects.get(user=user)
        w.balance = Decimal(str(amount))
        w.save()

    def balance(self, user=None):
        return Wallet.objects.get(user=user or self.user).balance

    def tick(self, seconds):
        self.now += timedelta(seconds=seconds)

    def accepted_session(self, user=None, provider=None):
        uc = self.client_for(user) if user else self.uc
        pc = self.client_for(provider) if provider else self.pc
        provider = provider or self.provider
        sid = uc.post("/api/sessions/", {"topic": "tax"}).data["id"]
        self.assertEqual(uc.post(f"/api/sessions/{sid}/assign/", {"provider_id": provider.id}).status_code, 200)
        self.assertEqual(pc.post(f"/api/sessions/{sid}/accept/").status_code, 200)
        return sid


class RequiredScenarios(BaseCase):
    # 1 -------------------------------------------------------------
    def test_1_insufficient_balance_cannot_start(self):
        self.fund("249.99")  # needs 5 x 50 = 250
        sid = self.accepted_session()
        r = self.uc.post(f"/api/sessions/{sid}/start/")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["code"], "insufficient_balance")
        self.assertEqual(Session.objects.get(pk=sid).status, "accepted_by_provider")
        self.assertEqual(self.balance(), Decimal("249.99"))

    def test_1b_exact_minimum_balance_can_start(self):
        self.fund("250.00")
        sid = self.accepted_session()
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/start/").status_code, 200)

    # 2 -------------------------------------------------------------
    def test_2_happy_path(self):
        # recharge -> callback
        r = self.uc.post("/api/wallet/recharge/", {"amount": "500.00"})
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.data["status"], "pending")
        ref = r.data["reference"]
        cb = APIClient().post("/api/wallet/recharge/callback/", {"reference": ref, "status": "success"}, **SECRET)
        self.assertEqual(cb.status_code, 200)
        self.assertEqual(self.balance(), Decimal("500.00"))

        sid = self.accepted_session()
        start = self.uc.post(f"/api/sessions/{sid}/start/")
        self.assertEqual(start.status_code, 200)
        self.assertEqual(start.data["status"], "in_progress")
        self.assertEqual(self.balance(), Decimal("450.00"))  # minute 1 owed immediately

        self.tick(120)  # 2 minutes of talk time
        b = self.uc.post(f"/api/sessions/{sid}/bill/")
        self.assertEqual(b.data["billed_minutes"], 2)
        self.assertEqual(self.balance(), Decimal("400.00"))

        end = self.uc.post(f"/api/sessions/{sid}/end/")
        self.assertEqual(end.status_code, 200)
        self.assertEqual(end.data["status"], "completed")
        self.assertEqual(end.data["ended_by"], "user")
        self.assertEqual(Decimal(end.data["total_billed"]), Decimal("100.00"))
        self.assertEqual(end.data["talk_seconds"], 120)
        self.assertEqual(self.balance(), Decimal("400.00"))  # 500 - 2 x 50
        # ledger: 1 credit + 2 debits
        self.assertEqual(WalletEntry.objects.filter(entry_type="debit").count(), 2)
        self.assertEqual(WalletEntry.objects.filter(entry_type="credit").count(), 1)

    # 3 -------------------------------------------------------------
    def test_3_balance_runs_out_ends_session(self):
        self.fund("260.00")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")  # minute 1 -> 210
        self.tick(300)  # minutes 2..5 are due -> 10 left
        self.uc.post(f"/api/sessions/{sid}/bill/")
        self.assertEqual(self.balance(), Decimal("10.00"))
        self.assertEqual(Session.objects.get(pk=sid).status, "in_progress")

        self.tick(1)  # minute 6 begins, only 10 left
        r = self.pc.post(f"/api/sessions/{sid}/bill/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["status"], "completed")
        self.assertEqual(r.data["ended_by"], "system")
        self.assertEqual(r.data["end_reason"], "insufficient_balance")
        self.assertEqual(r.data["ended_by_detail"], "system : Insufficient Balance")
        self.assertEqual(r.data["billed_minutes"], 5)
        self.assertEqual(r.data["talk_seconds"], 300)  # ended when minute 6 would have begun
        self.assertEqual(self.balance(), Decimal("10.00"))  # never negative

    def test_3b_spec_example_40_balance_50_cost(self):
        """Wallet 40, per-minute 50: the next minute can't be paid -> session ends, wallet stays 40."""
        self.fund("250.00")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        Wallet.objects.filter(user=self.user).update(balance=Decimal("40.00"))  # e.g. spent elsewhere
        self.tick(61)
        r = self.uc.post(f"/api/sessions/{sid}/bill/")
        self.assertEqual(r.data["status"], "completed")
        self.assertEqual(r.data["ended_by_detail"], "system : Insufficient Balance")
        self.assertEqual(self.balance(), Decimal("40.00"))

    def test_3c_user_ending_after_balance_ran_out_returns_system_end(self):
        self.fund("250.00")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        self.tick(300 + 30)  # 5 paid minutes, minute 6 unaffordable (balance 0)
        r = self.uc.post(f"/api/sessions/{sid}/end/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["ended_by"], "system")
        self.assertEqual(self.balance(), Decimal("0.00"))

    # 4 -------------------------------------------------------------
    def test_4_invalid_transitions_return_400(self):
        self.fund("500")
        sid = self.accepted_session()
        # end before started
        r = self.uc.post(f"/api/sessions/{sid}/end/")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["code"], "invalid_transition")
        self.assertIn("in_progress", r.data["error"])
        # accept twice
        self.assertEqual(self.pc.post(f"/api/sessions/{sid}/accept/").status_code, 400)
        # start a never-assigned session
        s2 = self.uc.post("/api/sessions/").data["id"]
        self.assertEqual(self.uc.post(f"/api/sessions/{s2}/start/").status_code, 400)
        # restart / re-end a completed session
        self.uc.post(f"/api/sessions/{sid}/start/")
        self.uc.post(f"/api/sessions/{sid}/end/")
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/start/").status_code, 400)
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/end/").status_code, 400)
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/cancel/").status_code, 400)

    # 5 -------------------------------------------------------------
    def test_5_duplicate_recharge_callback_credits_once(self):
        ref = self.uc.post("/api/wallet/recharge/", {"amount": "300"}).data["reference"]
        anon = APIClient()
        payload = {"reference": ref, "status": "success"}
        first = anon.post("/api/wallet/recharge/callback/", payload, **SECRET)
        second = anon.post("/api/wallet/recharge/callback/", payload, **SECRET)
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertTrue(first.data["credited_now"])
        self.assertFalse(second.data["credited_now"])
        self.assertEqual(self.balance(), Decimal("300.00"))
        self.assertEqual(WalletEntry.objects.filter(recharge__reference=ref).count(), 1)

    # 6 -------------------------------------------------------------
    def test_6_duplicate_billing_does_not_double_charge(self):
        self.fund("500")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")  # minute 1 charged
        self.tick(90)  # minute 2 in progress
        for _ in range(5):
            self.uc.post(f"/api/sessions/{sid}/bill/")
            self.pc.post(f"/api/sessions/{sid}/bill/")
        s = Session.objects.get(pk=sid)
        self.assertEqual(s.billed_minutes, 2)
        self.assertEqual(self.balance(), Decimal("400.00"))
        self.assertEqual(WalletEntry.objects.filter(session=sid).count(), 2)

    def test_6b_db_rejects_duplicate_minute_entry(self):
        self.fund("500")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        w = Wallet.objects.get(user=self.user)
        with self.assertRaises(IntegrityError), transaction.atomic():
            WalletEntry.objects.create(
                wallet=w, entry_type="debit", amount=50, balance_after=0, session_id=sid, minute_index=1
            )


class ExtraRules(BaseCase):
    def test_only_one_active_session_per_user(self):
        self.fund("1000")
        s1 = self.accepted_session()
        s2 = self.accepted_session()
        self.assertEqual(self.uc.post(f"/api/sessions/{s1}/start/").status_code, 200)
        r = self.uc.post(f"/api/sessions/{s2}/start/")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.data["code"], "active_session_exists")

    def test_db_constraint_blocks_two_in_progress(self):
        Session.objects.create(user=self.user, status="in_progress")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Session.objects.create(user=self.user, status="in_progress")

    def test_per_minute_cost_frozen_after_start(self):
        self.fund("1000")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        Profile.objects.filter(user=self.provider).update(per_minute_rate=Decimal("200"))
        self.tick(120)
        self.uc.post(f"/api/sessions/{sid}/bill/")
        s = Session.objects.get(pk=sid)
        self.assertEqual(s.per_minute_cost, Decimal("50.00"))
        self.assertEqual(self.balance(), Decimal("900.00"))  # 2 minutes x 50, not 200

    def test_billing_catches_up_after_long_gap(self):
        self.fund("1000")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        self.tick(180)  # nobody billed for 3 minutes
        self.uc.post(f"/api/sessions/{sid}/bill/")
        self.assertEqual(Session.objects.get(pk=sid).billed_minutes, 3)  # 150 total, spec example
        self.assertEqual(self.balance(), Decimal("850.00"))

    def test_provider_can_end_session(self):
        self.fund("500")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        self.tick(30)
        r = self.pc.post(f"/api/sessions/{sid}/end/")
        self.assertEqual(r.data["ended_by"], "provider")
        self.assertEqual(self.balance(), Decimal("450.00"))  # first minute rounded up

    def test_cancel_before_start(self):
        sid = self.uc.post("/api/sessions/").data["id"]
        r = self.uc.post(f"/api/sessions/{sid}/cancel/")
        self.assertEqual(r.data["status"], "cancelled")

    def test_management_command_bills_all(self):
        self.fund("500")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        self.tick(61)
        self.assertEqual(services.bill_all_active(), 1)
        self.assertEqual(Session.objects.get(pk=sid).billed_minutes, 2)

    def test_failed_recharge_does_not_credit_and_is_final(self):
        ref = self.uc.post("/api/wallet/recharge/", {"amount": "100"}).data["reference"]
        anon = APIClient()
        r = anon.post("/api/wallet/recharge/callback/", {"reference": ref, "status": "failed"}, **SECRET)
        self.assertEqual(r.data["status"], "failed")
        self.assertEqual(self.balance(), Decimal("0.00"))
        late = anon.post("/api/wallet/recharge/callback/", {"reference": ref, "status": "success"}, **SECRET)
        self.assertEqual(late.status_code, 400)
        self.assertEqual(self.balance(), Decimal("0.00"))

    def test_callback_requires_secret_and_known_reference(self):
        anon = APIClient()
        self.assertEqual(anon.post("/api/wallet/recharge/callback/", {"reference": "x", "status": "success"}).status_code, 403)
        self.assertEqual(
            anon.post("/api/wallet/recharge/callback/", {"reference": "nope", "status": "success"}, **SECRET).status_code, 404
        )

    def test_recharge_rejects_bad_amounts(self):
        for amt in ["0", "-5", "abc"]:
            self.assertEqual(self.uc.post("/api/wallet/recharge/", {"amount": amt}).status_code, 400)

    def test_roles_and_visibility(self):
        sid = self.uc.post("/api/sessions/").data["id"]
        self.assertEqual(self.pc.post("/api/sessions/").status_code, 403)  # provider can't create
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/accept/").status_code, 403)
        stranger = self.client_for(self.make_user("eve", "USER"))
        self.assertEqual(stranger.get(f"/api/sessions/{sid}/").status_code, 404)
        self.assertEqual(stranger.post(f"/api/sessions/{sid}/cancel/").status_code, 404)

    def test_wrong_provider_cannot_accept(self):
        other = self.make_user("dr_carol", "PROVIDER")
        sid = self.uc.post("/api/sessions/").data["id"]
        self.uc.post(f"/api/sessions/{sid}/assign/", {"provider_id": self.provider.id})
        self.assertEqual(self.client_for(other).post(f"/api/sessions/{sid}/accept/").status_code, 404)

    def test_register_login_and_wallet(self):
        c = APIClient()
        r = c.post("/api/auth/register/", {"username": "zed", "password": "secret12", "role": "USER"})
        self.assertEqual(r.status_code, 201)
        login = c.post("/api/auth/login/", {"username": "zed", "password": "secret12"})
        c.credentials(HTTP_AUTHORIZATION="Token " + login.data["token"])
        w = c.get("/api/wallet/")
        self.assertEqual(w.status_code, 200)
        self.assertEqual(Decimal(w.data["balance"]), Decimal("0"))
        self.assertEqual(APIClient().get("/api/wallet/").status_code, 401)

    def test_wallet_balance_constraint(self):
        w = Wallet.objects.get(user=self.user)
        w.balance = Decimal("-1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            w.save()


class AuditEdgeCases(BaseCase):
    def test_assign_validation(self):
        sid = self.uc.post("/api/sessions/").data["id"]
        # assigning a non-provider (a USER id) and an unknown id -> 400
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/assign/", {"provider_id": self.user.id}).status_code, 400)
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/assign/", {"provider_id": 99999}).status_code, 400)
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/assign/", {}).status_code, 400)
        # assign twice -> 400
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/assign/", {"provider_id": self.provider.id}).status_code, 200)
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/assign/", {"provider_id": self.provider.id}).status_code, 400)
        # someone else's session -> 404
        eve = self.client_for(self.make_user("eve", "USER"))
        self.assertEqual(eve.post(f"/api/sessions/{sid}/assign/", {"provider_id": self.provider.id}).status_code, 404)

    def test_role_restrictions_on_transitions(self):
        self.fund("500")
        sid = self.accepted_session()
        self.assertEqual(self.pc.post(f"/api/sessions/{sid}/start/").status_code, 403)  # provider can't start

    def test_cannot_cancel_in_progress(self):
        self.fund("500")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        self.assertEqual(self.uc.post(f"/api/sessions/{sid}/cancel/").status_code, 400)

    def test_callback_pending_status_rejected(self):
        ref = self.uc.post("/api/wallet/recharge/", {"amount": "100"}).data["reference"]
        r = APIClient().post("/api/wallet/recharge/callback/", {"reference": ref, "status": "pending"}, **SECRET)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.balance(), Decimal("0.00"))

    def test_end_immediately_charges_first_minute(self):
        self.fund("500")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        r = self.uc.post(f"/api/sessions/{sid}/end/")
        self.assertEqual(r.data["billed_minutes"], 1)
        self.assertEqual(r.data["talk_seconds"], 0)
        self.assertEqual(self.balance(), Decimal("450.00"))

    def test_boundaries_exactly_60_vs_61_seconds(self):
        self.fund("500")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        self.tick(60)
        self.uc.post(f"/api/sessions/{sid}/bill/")
        self.assertEqual(Session.objects.get(pk=sid).billed_minutes, 1)
        self.tick(1)
        self.uc.post(f"/api/sessions/{sid}/bill/")
        self.assertEqual(Session.objects.get(pk=sid).billed_minutes, 2)

    def test_balance_hits_exactly_zero_then_ends_next_minute(self):
        self.fund("250")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")  # 200
        self.tick(241)
        self.uc.post(f"/api/sessions/{sid}/bill/")  # minute 5 paid -> 0, still running
        self.assertEqual(self.balance(), Decimal("0.00"))
        self.assertEqual(Session.objects.get(pk=sid).status, "in_progress")
        self.tick(60)  # 301s: minute 6 unaffordable
        r = self.uc.post(f"/api/sessions/{sid}/bill/")
        self.assertEqual(r.data["ended_by_detail"], "system : Insufficient Balance")
        self.assertEqual(r.data["talk_seconds"], 300)
        self.assertEqual(self.balance(), Decimal("0.00"))

    def test_billing_completed_session_is_noop_and_provider_end_after_system_end(self):
        self.fund("250")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        self.tick(400)
        self.uc.post(f"/api/sessions/{sid}/bill/")  # system ends it
        before = self.balance()
        for _ in range(3):
            self.assertEqual(self.pc.post(f"/api/sessions/{sid}/bill/").status_code, 200)
        self.assertEqual(self.balance(), before)
        self.assertEqual(self.pc.post(f"/api/sessions/{sid}/end/").status_code, 400)

    def test_non_participant_cannot_bill(self):
        self.fund("500")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        eve = self.client_for(self.make_user("eve", "USER"))
        self.assertEqual(eve.post(f"/api/sessions/{sid}/bill/").status_code, 404)

    def test_management_command_runs(self):
        from io import StringIO
        from django.core.management import call_command
        self.fund("500")
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        self.tick(130)
        out = StringIO()
        call_command("bill_active_sessions", stdout=out)
        self.assertIn("Billed 1", out.getvalue())
        self.assertEqual(Session.objects.get(pk=sid).billed_minutes, 3)

    def test_ledger_always_reconciles_with_balance(self):
        self.fund("0")
        ref = self.uc.post("/api/wallet/recharge/", {"amount": "400"}).data["reference"]
        APIClient().post("/api/wallet/recharge/callback/", {"reference": ref, "status": "success"}, **SECRET)
        sid = self.accepted_session()
        self.uc.post(f"/api/sessions/{sid}/start/")
        self.tick(200)
        self.uc.post(f"/api/sessions/{sid}/end/")
        from django.db.models import Sum
        credits = WalletEntry.objects.filter(entry_type="credit").aggregate(s=Sum("amount"))["s"] or 0
        debits = WalletEntry.objects.filter(entry_type="debit").aggregate(s=Sum("amount"))["s"] or 0
        self.assertEqual(self.balance(), credits - debits)
