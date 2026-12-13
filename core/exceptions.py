from rest_framework.exceptions import APIException


class ApiError(APIException):
    """HTTP 400 with a machine-readable code and a human-readable message."""

    status_code = 400
    default_code = "bad_request"

    def __init__(self, message, code=None):
        super().__init__(detail={"error": message, "code": code or self.default_code})


class InvalidTransition(ApiError):
    default_code = "invalid_transition"


class InsufficientBalance(ApiError):
    default_code = "insufficient_balance"
