"""All business logic lives here. Views stay thin.

Locking order (always the same, to avoid deadlocks): Session -> Wallet.
"""
import math
import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied

from .exceptions import ApiError, InsufficientBalance, InvalidTransition
from .models import Profile, RechargeTransaction, Role, Session, Wallet, WalletEntry

User = get_user_model()
S = Session.Status


def now():
    """Single clock for the whole app (tests patch this)."""
    return timezone.now()


# ---------------------------------------------------------------- wallet

def get_wallet(user):
    wallet, _ = Wallet.objects.get_or_create(user=user)
    return wallet


def create_recharge(user, amount):
    return RechargeTransaction.objects.create(user=user, amount=amount, reference=f"rch_{uuid.uuid4().hex}")


def complete_recharge(reference, new_status):
    """Mock gateway callback. Idempotent: the wallet is credited at most once per transaction.

    Returns (transaction, credited: bool).
    """
    if new_status not in (RechargeTransaction.Status.SUCCESS, RechargeTransaction.Status.FAILED):
        raise ApiError("status must be 'success' or 'failed'", "invalid_status")

    with transaction.atomic():
        try:
            txn = RechargeTransaction.objects.select_for_update().get(reference=reference)
        except RechargeTransaction.DoesNotExist:
            raise NotFound("Unknown recharge reference.")

        if txn.status == new_status:  # duplicate callback -> no-op
            return txn, False
        if txn.status != RechargeTransaction.Status.PENDING:
            raise ApiError(
                f"Transaction already finalised as '{txn.status}'; cannot change to '{new_status}'.",
                "conflicting_callback",
            )

        txn.status = new_status
        txn.completed_at = now()
        txn.save(update_fields=["status", "completed_at"])
        if new_status == RechargeTransaction.Status.FAILED:
            return txn, False

        get_wallet(txn.user)
        wallet = Wallet.objects.select_for_update().get(user=txn.user)
        wallet.balance += txn.amount
        wallet.save(update_fields=["balance", "updated_at"])
        WalletEntry.objects.create(
            wallet=wallet, entry_type=WalletEntry.Type.CREDIT, amount=txn.amount,
            balance_after=wallet.balance, recharge=txn,
        )
        return txn, True


# ---------------------------------------------------------------- helpers

def role_of(user):
    profile = getattr(user, "profile", None)
    return profile.role if profile else None


def require_role(user, role):
    if role_of(user) != role:
        raise PermissionDenied(f"Only {role} accounts can perform this action.")


def minutes_due(elapsed_seconds):
    """Prepaid per-minute billing, rounded up: minute k is owed as soon as it begins.

    0-60s -> 1 minute, 60.x-120s -> 2 minutes, ... The first minute is always owed at start.
    """
    return max(1, math.ceil(elapsed_seconds / 60))


def _locked_session(session_id, actor):
    try:
        session = Session.objects.select_for_update().get(pk=session_id)
    except Session.DoesNotExist:
        raise NotFound("Session not found.")
    if actor.id not in (session.user_id, session.provider_id):
        raise NotFound("Session not found.")  # don't leak existence to non-participants
    return session


def _require_status(session, expected, action, hint=""):
    if session.status != expected:
        raise InvalidTransition(
            f"Cannot {action}: session is '{session.status}', expected '{expected}'. {hint}".strip()
        )


# ---------------------------------------------------------------- state machine

def create_session(user, topic=""):
    require_role(user, Role.USER)
    return Session.objects.create(user=user, topic=topic)


def assign_session(actor, session_id, provider_id):
    require_role(actor, Role.USER)
    with transaction.atomic():
        session = _locked_session(session_id, actor)
        if session.user_id != actor.id:
            raise PermissionDenied("Only the session owner can assign a provider.")
        _require_status(session, S.UNASSIGNED, "assign")
        provider = User.objects.filter(pk=provider_id, profile__role=Role.PROVIDER).first()
        if provider is None:
            raise ApiError("Provider not found.", "provider_not_found")
        session.provider = provider
        session.status = S.ASSIGNED
        session.assigned_at = now()
        session.save()
        return session


def accept_session(actor, session_id):
    require_role(actor, Role.PROVIDER)
    with transaction.atomic():
        session = _locked_session(session_id, actor)
        if session.provider_id != actor.id:
            raise PermissionDenied("This session is not assigned to you.")
        _require_status(session, S.ASSIGNED, "accept")
        session.status = S.ACCEPTED
        session.accepted_at = now()
        session.save()
        return session


def start_session(actor, session_id):
    require_role(actor, Role.USER)
    with transaction.atomic():
        session = _locked_session(session_id, actor)
        if session.user_id != actor.id:
            raise PermissionDenied("Only the session owner can start it.")
        _require_status(session, S.ACCEPTED, "start", "The provider must accept first.")

        if Session.objects.filter(user=actor, status=S.IN_PROGRESS).exists():
            raise InvalidTransition("You already have an active (in_progress) session.", "active_session_exists")

        wallet = Wallet.objects.select_for_update().get(pk=get_wallet(actor).pk)
        cost = session.provider.profile.per_minute_rate
        required = cost * settings.MIN_BALANCE_MINUTES
        if wallet.balance < required:
            raise InsufficientBalance(
                f"Insufficient balance: need at least {required} "
                f"({settings.MIN_BALANCE_MINUTES} x {cost}/min), have {wallet.balance}."
            )

        started = now()
        session.per_minute_cost = cost  # frozen from here on
        session.started_at = started
        session.status = S.IN_PROGRESS
        try:
            with transaction.atomic():
                session.save()
        except IntegrityError:
            raise InvalidTransition("You already have an active (in_progress) session.", "active_session_exists")
        _bill(session, wallet, started)  # first minute is owed immediately
        return session


def end_session(actor, session_id):
    """User or provider ends the session. Bills whatever is owed first."""
    with transaction.atomic():
        session = _locked_session(session_id, actor)
        _require_status(session, S.IN_PROGRESS, "end", "Only an in_progress session can be ended.")
        at = now()
        wallet = Wallet.objects.select_for_update().get(user=session.user)
        _bill(session, wallet, at)
        if session.status == S.IN_PROGRESS:  # not already ended by the system
            by = Session.EndedBy.USER if actor.id == session.user_id else Session.EndedBy.PROVIDER
            reason = (
                Session.EndReason.USER_ENDED if by == Session.EndedBy.USER else Session.EndReason.PROVIDER_ENDED
            )
            _finish(session, at, by, reason)
        return session


def cancel_session(actor, session_id):
    with transaction.atomic():
        session = _locked_session(session_id, actor)
        if session.status not in (S.UNASSIGNED, S.ASSIGNED, S.ACCEPTED):
            raise InvalidTransition(
                f"Cannot cancel: session is '{session.status}'. Use 'end' for in_progress sessions."
            )
        session.status = S.CANCELLED
        session.ended_at = now()
        session.ended_by = (
            Session.EndedBy.USER if actor.id == session.user_id else Session.EndedBy.PROVIDER
        )
        session.end_reason = Session.EndReason.CANCELLED
        session.save()
        return session


# ---------------------------------------------------------------- billing

def bill_session(actor, session_id):
    """Idempotent billing trigger (call as often as you like)."""
    with transaction.atomic():
        session = _locked_session(session_id, actor)
        return _bill_locked(session)


def _bill_locked(session):
    if session.status != S.IN_PROGRESS:
        return session
    wallet = Wallet.objects.select_for_update().get(user=session.user)
    _bill(session, wallet, now())
    return session


def bill_all_active():
    """For a cron / management command: bill every in-progress session."""
    count = 0
    for pk in Session.objects.filter(status=S.IN_PROGRESS).values_list("pk", flat=True):
        with transaction.atomic():
            session = Session.objects.select_for_update().get(pk=pk)
            _bill_locked(session)
        count += 1
    return count


def _bill(session, wallet, at):
    """Charge every minute that is due and not yet billed. Caller holds locks on session + wallet.

    - Minute k can only be charged once: session.billed_minutes is the cursor and
      (session, minute_index) is unique in the ledger.
    - If the wallet cannot pay for minute k, the session is ended by the system at the moment
      minute k would have begun, the wallet is left untouched and never goes negative.
    """
    elapsed = max(0.0, (at - session.started_at).total_seconds())
    due = minutes_due(elapsed)
    cost = session.per_minute_cost

    while session.billed_minutes < due:
        minute = session.billed_minutes + 1
        if wallet.balance < cost:
            ended_at = session.started_at + timedelta(seconds=(minute - 1) * 60)
            _finish(session, ended_at, Session.EndedBy.SYSTEM, Session.EndReason.INSUFFICIENT_BALANCE)
            return
        wallet.balance -= cost
        wallet.save(update_fields=["balance", "updated_at"])
        WalletEntry.objects.create(
            wallet=wallet, entry_type=WalletEntry.Type.DEBIT, amount=cost,
            balance_after=wallet.balance, session=session, minute_index=minute,
        )
        session.billed_minutes = minute
        session.total_billed += cost
    session.save()


def _finish(session, ended_at, ended_by, reason):
    session.status = S.COMPLETED
    session.ended_at = ended_at
    session.talk_seconds = max(0, int((ended_at - session.started_at).total_seconds()))
    session.ended_by = ended_by
    session.end_reason = reason
    session.save()
