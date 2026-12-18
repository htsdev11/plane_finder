"""DRF POST compatibility endpoints for database-derived flight boards."""
from rest_framework import serializers, status
from rest_framework.exceptions import ParseError, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .services.airport_board_service import (
    AmbiguousAirport, AirportNotFound, DEFAULT_MAX_VALUE,
    DEFAULT_WINDOW_MINUTES, MAX_VALUE, MAX_WINDOW_MINUTES, get_airport_board,
)


class AirportScheduleRequestSerializer(serializers.Serializer):
    airport_code = serializers.RegexField(
        regex=r"^[A-Za-z]{3,4}$", max_length=4,
        error_messages={"invalid": "Use a 3-letter IATA or 4-letter ICAO airport code."},
    )
    max_value = serializers.IntegerField(
        default=DEFAULT_MAX_VALUE, allow_null=True, min_value=1, max_value=MAX_VALUE,
    )
    window_minutes = serializers.IntegerField(
        default=DEFAULT_WINDOW_MINUTES, min_value=1, max_value=MAX_WINDOW_MINUTES,
    )

    def validate_airport_code(self, value):
        return value.upper()


def error_response(message, status_code):
    return Response(
        {"status": "error", "message": message, "data": None},
        status=status_code,
    )


class AirportScheduleView(APIView):
    # Use the project's configured DRF authentication (token authentication
    # in the existing flight tracker); require an authenticated user.
    permission_classes = [IsAuthenticated]
    kind = None

    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        detail = response.data
        if isinstance(exc, ParseError):
            message = "Invalid JSON request body."
        elif isinstance(exc, ValidationError):
            if isinstance(detail, dict):
                message = "; ".join(
                    f"{field}: {', '.join(map(str, errors)) if isinstance(errors, list) else errors}"
                    for field, errors in detail.items()
                )
            else:
                message = str(detail)
        else:
            message = str(detail.get("detail", "Request failed.") if isinstance(detail, dict) else detail)
        response.data = {"status": "error", "message": message, "data": None}
        return response

    def post(self, request, *args, **kwargs):
        serializer = AirportScheduleRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            data = get_airport_board(
                serializer.validated_data["airport_code"],
                self.kind,
                max_value=serializer.validated_data["max_value"] or DEFAULT_MAX_VALUE,
                window_minutes=serializer.validated_data["window_minutes"],
            )
        except AirportNotFound as exc:
            return error_response(str(exc), status.HTTP_404_NOT_FOUND)
        except AmbiguousAirport as exc:
            return error_response(str(exc), status.HTTP_400_BAD_REQUEST)
        return Response({"status": "success", "message": None, "data": data})


class AirportArrivalSchedule(AirportScheduleView):
    kind = "arrival"


class AirportDepartureSchedule(AirportScheduleView):
    kind = "departure"
