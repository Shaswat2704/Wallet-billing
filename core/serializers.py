from decimal import Decimal

from django.contrib.auth import get_user_model
from rest_framework import serializers

from .models import Profile, RechargeTransaction, Role, Session, Wallet, WalletEntry

User = get_user_model()


class RegisterSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(write_only=True, min_length=6)
    role = serializers.ChoiceField(choices=Role.choices)
    per_minute_rate = serializers.DecimalField(
        max_digits=10, decimal_places=2, min_value=Decimal("0.01"), required=False
    )

    def validate_username(self, value):
        if User.objects.filter(username=value).exists():
            raise serializers.ValidationError("Username already taken.")
        return value


class RechargeCreateSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("1.00"))


class RechargeCallbackSerializer(serializers.Serializer):
    reference = serializers.CharField()
    status = serializers.ChoiceField(choices=["success", "failed"])


class RechargeSerializer(serializers.ModelSerializer):
    class Meta:
        model = RechargeTransaction
        fields = ["id", "reference", "amount", "status", "created_at", "completed_at"]


class WalletEntrySerializer(serializers.ModelSerializer):
    class Meta:
        model = WalletEntry
        fields = ["id", "entry_type", "amount", "balance_after", "session", "minute_index", "created_at"]


class WalletSerializer(serializers.ModelSerializer):
    recent_entries = serializers.SerializerMethodField()

    class Meta:
        model = Wallet
        fields = ["balance", "recent_entries"]

    def get_recent_entries(self, obj):
        return WalletEntrySerializer(obj.entries.all()[:20], many=True).data


class SessionCreateSerializer(serializers.Serializer):
    topic = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")


class AssignSerializer(serializers.Serializer):
    provider_id = serializers.IntegerField()


class SessionSerializer(serializers.ModelSerializer):
    ended_by_detail = serializers.SerializerMethodField()

    class Meta:
        model = Session
        fields = [
            "id", "user", "provider", "status", "topic", "per_minute_cost",
            "created_at", "assigned_at", "accepted_at", "started_at", "ended_at",
            "billed_minutes", "total_billed", "talk_seconds",
            "ended_by", "end_reason", "ended_by_detail",
        ]

    def get_ended_by_detail(self, obj):
        # e.g. "system : Insufficient Balance"
        if not obj.ended_by:
            return None
        return f"{obj.ended_by} : {obj.get_end_reason_display()}"
