"""
DRF serializers for the flight tracker.

Two flavours per area:

* **Slim** serializers (``AirportSlimSerializer``, ``AircraftSlimSerializer``, …)
  are what get nested inside other payloads — codes and names only, so a list of
  flights does not drag a full airport record per row.
* **Full** serializers are what the detail endpoints return, and what the ingest
  layer validates scraper output against.

Related objects are written by their natural upstream key rather than by database
pk — airports by IATA, airlines by ICAO, aircraft by ADS-B hex — because that is
all the scrapers give you:

    FlightWriteSerializer(data={
        "callsign": "AFR35T",
        "departure_airport": "CDG",      # Airport.iata
        "arrival_airport": "JFK",
        "aircraft": "3949f9",            # Aircraft.adshex
        "airline": "AFR",                # Airline.icao
    })

Unknown codes are a validation error, not a silent null: use
``*_iata`` / ``*_icao`` / ``adshex`` passthrough fields in the ingest layer to
create the reference row first, then attach it.
"""

from rest_framework import serializers

from .models import (
    Aircraft,
    Airline,
    Airport,
    AirportBoardEntry,
    Flight,
    FlightPathPoint,
    FlightPosition,
    FlightSchedule,
    ScrapeRun,
)


# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------

class AirportSlimSerializer(serializers.ModelSerializer):
    class Meta:
        model = Airport
        fields = ("id", "iata", "icao", "name", "city", "country", "latitude", "longitude")


class AirportSerializer(serializers.ModelSerializer):
    class Meta:
        model = Airport
        fields = (
            "id", "iata", "icao", "name", "city", "country", "country_code",
            "latitude", "longitude", "elevation_ft",
            "timezone_name", "timezone_short", "timezone_offset_seconds",
            "source", "details_fetched_at", "created_at", "updated_at",
        )
        read_only_fields = ("created_at", "updated_at")

    def validate_iata(self, value):
        return value.strip().upper()

    def validate_icao(self, value):
        return value.strip().upper()


class AirportDetailSerializer(AirportSerializer):
    """Adds the untouched upstream payload — detail endpoint only."""

    class Meta(AirportSerializer.Meta):
        fields = AirportSerializer.Meta.fields + ("details_raw",)


class AirlineSlimSerializer(serializers.ModelSerializer):
    class Meta:
        model = Airline
        fields = ("id", "icao", "iata", "name")


class AirlineSerializer(serializers.ModelSerializer):
    aircraft_count = serializers.IntegerField(source="aircraft.count", read_only=True)

    class Meta:
        model = Airline
        fields = ("id", "icao", "iata", "name", "country", "source",
                  "aircraft_count", "created_at", "updated_at")
        read_only_fields = ("created_at", "updated_at")

    def validate_icao(self, value):
        return value.strip().upper()


class AircraftSlimSerializer(serializers.ModelSerializer):
    class Meta:
        model = Aircraft
        fields = ("id", "adshex", "registration", "type_code", "model")


class AircraftSerializer(serializers.ModelSerializer):
    operator = AirlineSlimSerializer(read_only=True)
    operator_icao = serializers.SlugRelatedField(
        source="operator", slug_field="icao", queryset=Airline.objects.all(),
        required=False, allow_null=True, write_only=True)

    class Meta:
        model = Aircraft
        fields = (
            "id", "adshex", "registration",
            "manufacturer", "model", "series", "type_name", "type_code",
            "construction_number", "line_number",
            "engine_count", "engine_type", "engine_description",
            "operator", "operator_icao", "operator_name",
            "registered_date", "first_flight_date", "delivered_date",
            "is_blocked", "source", "created_at", "updated_at",
        )
        read_only_fields = ("created_at", "updated_at")

    def validate_adshex(self, value):
        return value.strip().lower()

    def validate_registration(self, value):
        return value.strip().upper()


# ---------------------------------------------------------------------------
# Flights
# ---------------------------------------------------------------------------

class FlightScheduleSerializer(serializers.ModelSerializer):
    departure_delay_minutes = serializers.IntegerField(read_only=True)
    arrival_delay_minutes = serializers.IntegerField(read_only=True)

    class Meta:
        model = FlightSchedule
        fields = (
            "id",
            "departure_scheduled", "departure_estimated", "departure_actual", "departure_best",
            "departure_terminal", "departure_gate", "departure_delay_status",
            "departure_delay_minutes",
            "arrival_scheduled", "arrival_estimated", "arrival_actual", "arrival_best",
            "arrival_terminal", "arrival_gate", "arrival_baggage_claim", "arrival_delay_status",
            "arrival_delay_minutes",
            "upstream_updated_at", "updated_at",
        )
        read_only_fields = ("updated_at",)


class FlightPositionSerializer(serializers.ModelSerializer):
    """One telemetry sample. ``fields_raw`` is opt-in, see FlightPositionRawSerializer."""

    class Meta:
        model = FlightPosition
        fields = (
            "id", "flight", "aircraft",
            "callsign", "flight_number", "registration", "adshex",
            "aircraft_type", "airline_icao", "route",
            "latitude", "longitude", "altitude_ft", "heading", "speed_kts",
            "vertical_rate_fpm", "squawk", "is_on_ground",
            "recorded_at", "is_playback", "source",
        )

    def validate_adshex(self, value):
        return value.strip().lower()

    def validate(self, attrs):
        lat, lon = attrs.get("latitude"), attrs.get("longitude")
        if lat is not None and not -90 <= lat <= 90:
            raise serializers.ValidationError({"latitude": "must be between -90 and 90"})
        if lon is not None and not -180 <= lon <= 180:
            raise serializers.ValidationError({"longitude": "must be between -180 and 180"})
        return attrs


class FlightPositionRawSerializer(FlightPositionSerializer):
    class Meta(FlightPositionSerializer.Meta):
        fields = FlightPositionSerializer.Meta.fields + ("fields_raw",)


class FlightPositionGeoSerializer(serializers.ModelSerializer):
    """
    GeoJSON Feature per aircraft — what a live map layer consumes directly.
    Use with ``many=True`` and wrap in ``{"type": "FeatureCollection", "features": …}``.
    """

    type = serializers.SerializerMethodField()
    geometry = serializers.SerializerMethodField()
    properties = serializers.SerializerMethodField()

    class Meta:
        model = FlightPosition
        fields = ("type", "geometry", "properties")

    def get_type(self, obj):
        return "Feature"

    def get_geometry(self, obj):
        return {"type": "Point", "coordinates": [obj.longitude, obj.latitude]}

    def get_properties(self, obj):
        return {
            "id": obj.pk,
            "flight_id": obj.flight_id,
            "callsign": obj.callsign,
            "flight_number": obj.flight_number,
            "registration": obj.registration,
            "adshex": obj.adshex,
            "aircraft_type": obj.aircraft_type,
            "route": obj.route,
            "altitude_ft": obj.altitude_ft,
            "heading": obj.heading,
            "speed_kts": obj.speed_kts,
            "is_on_ground": obj.is_on_ground,
            "recorded_at": obj.recorded_at.isoformat() if obj.recorded_at else None,
        }


class FlightPathPointSerializer(serializers.ModelSerializer):
    class Meta:
        model = FlightPathPoint
        fields = ("id", "offset_seconds", "recorded_at", "latitude", "longitude",
                  "altitude_ft", "speed_kts", "extra")


class FlightListSerializer(serializers.ModelSerializer):
    """List rows: codes only, no nested objects, cheap to page over."""

    airline_icao = serializers.CharField(source="airline.icao", read_only=True, default="")
    registration = serializers.CharField(source="aircraft.registration", read_only=True, default="")
    departure_iata = serializers.CharField(source="departure_airport.iata", read_only=True, default="")
    arrival_iata = serializers.CharField(source="arrival_airport.iata", read_only=True, default="")

    class Meta:
        model = Flight
        fields = (
            "id", "planefinder_fid", "flight_number", "callsign", "route",
            "airline_icao", "registration", "departure_iata", "arrival_iata",
            "state", "is_cancelled", "distance_km", "duration_minutes",
            "first_seen_at", "last_seen_at",
        )


class FlightSerializer(serializers.ModelSerializer):
    """Detail payload: nested reference data, schedule, and the latest position."""

    airline = AirlineSlimSerializer(read_only=True)
    aircraft = AircraftSlimSerializer(read_only=True)
    departure_airport = AirportSlimSerializer(read_only=True)
    arrival_airport = AirportSlimSerializer(read_only=True)
    diversion_airport = AirportSlimSerializer(read_only=True)
    schedule = FlightScheduleSerializer(read_only=True)
    latest_position = serializers.SerializerMethodField()

    class Meta:
        model = Flight
        fields = (
            "id", "planefinder_fid", "radarbox_id",
            "flight_number", "callsign", "route",
            "airline", "aircraft",
            "departure_airport", "arrival_airport", "diversion_airport",
            "service_type", "days_of_operation", "codeshares", "passenger_classes", "seats",
            "state", "is_cancelled", "distance_km", "duration_minutes",
            "schedule", "latest_position",
            "first_seen_at", "last_seen_at", "source", "created_at", "updated_at",
        )
        read_only_fields = ("created_at", "updated_at")

    def get_latest_position(self, obj):
        """
        Prefetch-aware: a view that does
        ``Prefetch("positions", queryset=…, to_attr="recent_positions")``
        is read from that list instead of issuing a query per flight.
        """
        cached = getattr(obj, "recent_positions", None)
        position = cached[0] if cached else obj.positions.first()
        return FlightPositionSerializer(position).data if position else None


class FlightWriteSerializer(serializers.ModelSerializer):
    """
    What the ingest layer posts. Relations are written by upstream code, and a
    nested ``schedule`` is created or updated along with the flight.
    """

    airline = serializers.SlugRelatedField(
        slug_field="icao", queryset=Airline.objects.all(), required=False, allow_null=True)
    aircraft = serializers.SlugRelatedField(
        slug_field="adshex", queryset=Aircraft.objects.all(), required=False, allow_null=True)
    departure_airport = serializers.SlugRelatedField(
        slug_field="iata", queryset=Airport.objects.all(), required=False, allow_null=True)
    arrival_airport = serializers.SlugRelatedField(
        slug_field="iata", queryset=Airport.objects.all(), required=False, allow_null=True)
    diversion_airport = serializers.SlugRelatedField(
        slug_field="iata", queryset=Airport.objects.all(), required=False, allow_null=True)
    schedule = FlightScheduleSerializer(required=False)

    class Meta:
        model = Flight
        fields = (
            "id", "planefinder_fid", "radarbox_id",
            "flight_number", "callsign", "route",
            "airline", "aircraft",
            "departure_airport", "arrival_airport", "diversion_airport",
            "service_type", "days_of_operation", "codeshares", "passenger_classes", "seats",
            "state", "is_cancelled", "distance_km", "duration_minutes",
            "first_seen_at", "last_seen_at", "source", "info_raw", "schedule",
        )

    IDENTITY_FIELDS = ("planefinder_fid", "radarbox_id", "flight_number", "callsign")

    def validate(self, attrs):
        # On a partial update the identity already lives on the row, so only
        # require it when nothing in the payload or on the instance carries one.
        identified = any(attrs.get(f) for f in self.IDENTITY_FIELDS)
        if not identified and self.instance is not None:
            identified = any(getattr(self.instance, f) for f in self.IDENTITY_FIELDS)
        if not identified:
            raise serializers.ValidationError(
                f"one of {', '.join(self.IDENTITY_FIELDS)} is required")
        return attrs

    def create(self, validated_data):
        schedule_data = validated_data.pop("schedule", None)
        flight = super().create(validated_data)
        if schedule_data:
            flight.schedule = FlightSchedule.objects.create(flight=flight, **schedule_data)
        return flight

    def update(self, instance, validated_data):
        schedule_data = validated_data.pop("schedule", None)
        flight = super().update(instance, validated_data)
        if schedule_data:
            schedule, _ = FlightSchedule.objects.update_or_create(
                flight=flight, defaults=schedule_data)
            # Refresh the cached reverse relation, or the response renders the
            # schedule as it was before this update.
            flight.schedule = schedule
        return flight


# ---------------------------------------------------------------------------
# Airport boards
# ---------------------------------------------------------------------------

class AirportBoardEntrySerializer(serializers.ModelSerializer):
    airport = serializers.SlugRelatedField(slug_field="iata", queryset=Airport.objects.all())
    delay_minutes = serializers.SerializerMethodField()

    class Meta:
        model = AirportBoardEntry
        fields = (
            "id", "airport", "kind", "flight",
            "flight_number", "callsign", "airline_name", "other_airport_iata",
            "scheduled_time", "estimated_time", "actual_time", "delay_minutes",
            "terminal", "gate", "status_text",
            "aircraft_type", "registration", "scraped_at",
        )

    def get_delay_minutes(self, obj):
        best = obj.actual_time or obj.estimated_time
        if best and obj.scheduled_time:
            return round((best - obj.scheduled_time).total_seconds() / 60)
        return None


class AirportBoardSerializer(serializers.Serializer):
    """
    Mirrors what ``planefinder_arrivals`` / ``planefinder_departures`` return,
    so a board endpoint answers in the same shape the scraper produced:
    ``{"airport_iata": "JFK", "kind": "arrival", "total": 120, "entries": [...]}``.
    """

    airport_iata = serializers.CharField()
    kind = serializers.CharField()
    total = serializers.IntegerField()
    scraped_at = serializers.DateTimeField(required=False, allow_null=True)
    entries = AirportBoardEntrySerializer(many=True)


# ---------------------------------------------------------------------------
# Scrape bookkeeping
# ---------------------------------------------------------------------------

class ScrapeRunSerializer(serializers.ModelSerializer):
    duration_seconds = serializers.FloatField(read_only=True)

    class Meta:
        model = ScrapeRun
        fields = ("id", "scraper", "source", "target", "status", "http_status",
                  "record_count", "started_at", "finished_at", "duration_seconds", "error")


class ScrapeRunDetailSerializer(ScrapeRunSerializer):
    class Meta(ScrapeRunSerializer.Meta):
        fields = ScrapeRunSerializer.Meta.fields + ("payload",)



# ---------------------------------------------------------------------------
# Live Scraper Serializers
# ---------------------------------------------------------------------------

import math


class LiveFlightsRequestSerializer(serializers.Serializer):

    bounds = serializers.CharField(
        required=True,
        allow_blank=False,
        max_length=255
    )

    def validate_bounds(self, value):

        parts = value.split(",")

        if len(parts) != 4:
            raise serializers.ValidationError(
                "Expected lat_min,lng_min,lat_max,lng_max"
            )

        try:
            lat_min, lng_min, lat_max, lng_max = map(
                float, parts
            )
        except ValueError:
            raise serializers.ValidationError(
                "All coordinates must be numbers"
            )

        if not all(map(math.isfinite, [
            lat_min, lng_min, lat_max, lng_max
        ])):
            raise serializers.ValidationError(
                "Coordinates must be finite"
            )

        if not -90 <= lat_min <= lat_max <= 90:
            raise serializers.ValidationError(
                "Invalid latitude bounds"
            )

        if not -180 <= lng_min <= lng_max <= 180:
            raise serializers.ValidationError(
                "Invalid longitude bounds"
            )

        return ",".join(part.strip() for part in parts)


class LiveFlightDetailsRequestSerializer(serializers.Serializer):

    fid = serializers.IntegerField(
        required=True,
        min_value=1
    )

    hours = serializers.IntegerField(
        default=12,
        min_value=1,
        max_value=24
    )
