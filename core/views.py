from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services
from .models import Profile, Role, Session
from .serializers import (
    AssignSerializer, RechargeCallbackSerializer, RechargeCreateSerializer, RechargeSerializer,
    RegisterSerializer, SessionCreateSerializer, SessionSerializer, WalletSerializer,
)

User = get_user_model()


class RegisterView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        ser = RegisterSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data
        with transaction.atomic():
            user = User.objects.create_user(username=d["username"], password=d["password"])
            Profile.objects.create(
                user=user, role=d["role"], per_minute_rate=d.get("per_minute_rate", settings.DEFAULT_PER_MINUTE_RATE)
            )
            services.get_wallet(user)
            token, _ = Token.objects.get_or_create(user=user)
        return Response({"id": user.id, "username": user.username, "role": d["role"], "token": token.key}, 201)


class WalletView(APIView):
    def get(self, request):
        return Response(WalletSerializer(services.get_wallet(request.user)).data)


class RechargeView(APIView):
    def post(self, request):
        ser = RechargeCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        txn = services.create_recharge(request.user, ser.validated_data["amount"])
        return Response(RechargeSerializer(txn).data, status=status.HTTP_201_CREATED)


class RechargeCallbackView(APIView):
    """Mock payment-gateway webhook. Authenticated by a shared secret header, not a user token."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        if request.headers.get("X-Webhook-Secret") != settings.RECHARGE_WEBHOOK_SECRET:
            raise PermissionDenied("Invalid webhook secret.")
        ser = RechargeCallbackSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        txn, credited = services.complete_recharge(ser.validated_data["reference"], ser.validated_data["status"])
        return Response({**RechargeSerializer(txn).data, "credited_now": credited})


class SessionListCreateView(APIView):
    def get(self, request):
        qs = Session.objects.filter(Q(user=request.user) | Q(provider=request.user)).order_by("-id")
        return Response(SessionSerializer(qs, many=True).data)

    def post(self, request):
        ser = SessionCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        session = services.create_session(request.user, ser.validated_data["topic"])
        return Response(SessionSerializer(session).data, status=status.HTTP_201_CREATED)


class SessionDetailView(APIView):
    def get(self, request, pk):
        session = Session.objects.filter(Q(user=request.user) | Q(provider=request.user), pk=pk).first()
        if session is None:
            raise NotFound("Session not found.")
        return Response(SessionSerializer(session).data)


class SessionActionView(APIView):
    def run(self, request, pk):
        raise NotImplementedError

    def post(self, request, pk):
        return Response(SessionSerializer(self.run(request, pk)).data)


class AssignView(SessionActionView):
    def run(self, request, pk):
        ser = AssignSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        return services.assign_session(request.user, pk, ser.validated_data["provider_id"])


class AcceptView(SessionActionView):
    def run(self, request, pk):
        return services.accept_session(request.user, pk)


class StartView(SessionActionView):
    def run(self, request, pk):
        return services.start_session(request.user, pk)


class EndView(SessionActionView):
    def run(self, request, pk):
        return services.end_session(request.user, pk)


class CancelView(SessionActionView):
    def run(self, request, pk):
        return services.cancel_session(request.user, pk)


class BillView(SessionActionView):
    def run(self, request, pk):
        return services.bill_session(request.user, pk)
