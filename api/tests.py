"""
Tests for the flight tracker API.

Organised as: models and constraints, serializers, then one class per endpoint
group. ``FlightWriteTests`` carries two regression tests marked REGRESSION —
both were live bugs caught while wiring up the views, and both are the kind that
reappear the moment the nested-schedule code is touched.

Run with:
    python manage.py test api
    python manage.py test api.FlightWriteTests -v 2
"""

import sys
import types
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APITestCase

from scrapers._common import ScraperError

from . import ingest as ingest_mod
from .scraping import (
    ScraperSpec,
    classify_failure,
    count_records,
    resolve_spec,
    run_scraper,
    run_scrapers,
    storable_payload,
)

from .models import (
    Aircraft,
    Airline,
    Airport,
    AirportBoardEntry,
    BoardKind,
    DataSource,
    Flight,
    FlightPathPoint,
    FlightPosition,
    FlightSchedule,
    FlightState,
    ScrapeRun,
    ScrapeStatus,
)
from .serializers import (
    AirportBoardEntrySerializer,
    FlightListSerializer,
    FlightPositionGeoSerializer,
    FlightPositionSerializer,
    FlightSerializer,
    FlightWriteSerializer,
)


class FixtureMixin:
    """
    Reference data shaped the way the scrapers deliver it: three airports, one
    airline, one airframe, one en-route flight with a schedule, a short position
    history, a flown path, two board snapshots and three scrape runs.
    """

    @classmethod
    def setUpTestData(cls):
        cls.now = timezone.now()
        now = cls.now

        cls.cdg = Airport.objects.create(
            iata="CDG", icao="LFPG", name="Charles de Gaulle", city="Paris",
            country="France", latitude=49.0097, longitude=2.5479,
            timezone_name="Europe/Paris")
        cls.jfk = Airport.objects.create(
            iata="JFK", icao="KJFK", name="John F Kennedy Intl", city="New York",
            country="United States", latitude=40.6413, longitude=-73.7781)
        cls.ewr = Airport.objects.create(
            iata="EWR", icao="KEWR", name="Newark Liberty", city="Newark",
            country="United States", latitude=40.6895, longitude=-74.1745)

        cls.afr = Airline.objects.create(icao="AFR", iata="AF", name="Air France", country="France")
        cls.aircraft = Aircraft.objects.create(
            adshex="3949f9", registration="F-GSPN", manufacturer="Boeing", model="777-228ER",
            type_code="B772", operator=cls.afr, operator_name="Air France", engine_count=2)

        cls.flight = Flight.objects.create(
            planefinder_fid="987654", flight_number="AF35", callsign="AFR35T", route="CDG-JFK",
            airline=cls.afr, aircraft=cls.aircraft, departure_airport=cls.cdg,
            arrival_airport=cls.jfk, state=FlightState.EN_ROUTE, distance_km=5834.0,
            duration_minutes=485, codeshares=["DL8518"], passenger_classes=["Y", "C"], seats=312)
        cls.schedule = FlightSchedule.objects.create(
            flight=cls.flight,
            departure_scheduled=now,
            departure_best=now + timedelta(minutes=18),
            departure_terminal="2E", departure_gate="K31",
            arrival_scheduled=now + timedelta(hours=8),
            arrival_best=now + timedelta(hours=8, minutes=5))

        # Three samples for the tracked flight, newest first by recorded_at.
        cls.positions = [
            FlightPosition.objects.create(
                flight=cls.flight, aircraft=cls.aircraft, callsign="AFR35T", flight_number="AF35",
                registration="F-GSPN", adshex="3949f9", aircraft_type="B772", route="CDG-JFK",
                latitude=50.0 - i, longitude=-10.0 - i, altitude_ft=35000, heading=281.0,
                speed_kts=470.0, is_on_ground=False, recorded_at=now - timedelta(minutes=i * 2),
                fields_raw={"2": 50.0 - i})
            for i in range(3)
        ]
        # Another live aircraft, one stale sample, one playback sample.
        cls.other_live = FlightPosition.objects.create(
            callsign="BAW117", adshex="400a1b", latitude=51.0, longitude=-11.0,
            altitude_ft=37000, recorded_at=now - timedelta(minutes=1))
        # Old enough to fall outside the live window, young enough that a
        # widened window (capped at 180 minutes) can still reach it.
        cls.stale = FlightPosition.objects.create(
            callsign="OLD999", adshex="abcdef", latitude=51.0, longitude=-11.0,
            recorded_at=now - timedelta(hours=2))
        cls.playback = FlightPosition.objects.create(
            callsign="PAST01", adshex="feedaa", latitude=51.0, longitude=-11.0,
            recorded_at=now - timedelta(minutes=2), is_playback=True,
            source=DataSource.RADARBOX)

        cls.path_points = [
            FlightPathPoint.objects.create(
                flight=cls.flight, recorded_at=now - timedelta(minutes=30 - i * 5),
                latitude=49.0 + i, longitude=2.0 - i, altitude_ft=1000 * (i + 1))
            for i in range(4)
        ]

        cls.arrival_entry = AirportBoardEntry.objects.create(
            airport=cls.jfk, kind=BoardKind.ARRIVAL, flight=cls.flight, flight_number="AF35",
            callsign="AFR35T", airline_name="Air France", other_airport_iata="CDG",
            scheduled_time=now, estimated_time=now + timedelta(minutes=12),
            terminal="1", gate="4", status_text="En route", scraped_at=now)
        cls.departure_entry = AirportBoardEntry.objects.create(
            airport=cls.jfk, kind=BoardKind.DEPARTURE, flight_number="DL404",
            other_airport_iata="LAX", scheduled_time=now, scraped_at=now)
        # An older snapshot of the same board, which must not leak into "latest".
        cls.old_entry = AirportBoardEntry.objects.create(
            airport=cls.jfk, kind=BoardKind.ARRIVAL, flight_number="OLD111",
            scheduled_time=now - timedelta(days=1), scraped_at=now - timedelta(days=1))

        ScrapeRun.objects.create(
            scraper="planefinder_arrivals", source=DataSource.PLANEFINDER, target="JFK",
            status=ScrapeStatus.SUCCESS, http_status=200, record_count=120,
            started_at=now - timedelta(minutes=10), finished_at=now - timedelta(minutes=9))
        cls.blocked_run = ScrapeRun.objects.create(
            scraper="radarbox_live_flights", source=DataSource.RADARBOX, target="live",
            status=ScrapeStatus.BLOCKED, http_status=401, error="HTTP 401")
        cls.failed_run = ScrapeRun.objects.create(
            scraper="planefinder_arrivals", source=DataSource.PLANEFINDER, target="LHR",
            status=ScrapeStatus.FAILED, http_status=403, error="Cloudflare")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class ModelTests(FixtureMixin, APITestCase):

    def test_str_representations(self):
        self.assertEqual(str(self.jfk), "JFK — John F Kennedy Intl")
        self.assertEqual(str(self.afr), "Air France")
        self.assertEqual(str(self.aircraft), "F-GSPN")
        self.assertEqual(str(self.flight), "AF35 CDG-JFK")

    def test_airport_str_falls_back_to_iata(self):
        self.assertEqual(str(Airport.objects.create(iata="ZZZ")), "ZZZ")

    def test_aircraft_str_falls_back_to_adshex(self):
        self.assertEqual(str(Aircraft.objects.create(adshex="aaaaaa")), "aaaaaa")

    def test_schedule_delay_properties(self):
        self.assertEqual(self.schedule.departure_delay_minutes, 18)
        self.assertEqual(self.schedule.arrival_delay_minutes, 5)

    def test_schedule_delay_is_none_without_both_times(self):
        schedule = FlightSchedule.objects.create(flight=Flight.objects.create(callsign="X1"))
        self.assertIsNone(schedule.departure_delay_minutes)
        self.assertIsNone(schedule.arrival_delay_minutes)

    def test_scrape_run_duration(self):
        self.assertEqual(
            ScrapeRun.objects.get(target="JFK").duration_seconds, 60.0)
        self.assertIsNone(self.blocked_run.duration_seconds)

    def test_duplicate_position_sample_rejected(self):
        """Re-polling the same feed must not double-insert the same sample."""
        with self.assertRaises(IntegrityError), transaction.atomic():
            FlightPosition.objects.create(
                adshex="3949f9", recorded_at=self.positions[0].recorded_at,
                source=DataSource.PLANEFINDER, latitude=1.0, longitude=1.0)

    def test_same_sample_from_another_source_allowed(self):
        FlightPosition.objects.create(
            adshex="3949f9", recorded_at=self.positions[0].recorded_at,
            source=DataSource.RADARBOX, latitude=1.0, longitude=1.0)

    def test_positions_without_adshex_are_not_deduped(self):
        """The unique constraint is partial, so anonymous rows still land."""
        when = self.now - timedelta(minutes=30)
        for _ in range(2):
            FlightPosition.objects.create(latitude=1.0, longitude=1.0, recorded_at=when)
        self.assertEqual(FlightPosition.objects.filter(recorded_at=when).count(), 2)

    def test_duplicate_path_point_rejected(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            FlightPathPoint.objects.create(
                flight=self.flight, recorded_at=self.path_points[0].recorded_at,
                latitude=1.0, longitude=1.0)

    def test_duplicate_board_entry_rejected(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            AirportBoardEntry.objects.create(
                airport=self.jfk, kind=BoardKind.ARRIVAL, flight_number="AF35",
                scheduled_time=self.arrival_entry.scheduled_time)

    def test_deleting_flight_keeps_aircraft_but_drops_positions(self):
        flight_id = self.flight.pk
        self.flight.delete()
        self.assertTrue(Aircraft.objects.filter(pk=self.aircraft.pk).exists())
        self.assertFalse(FlightPosition.objects.filter(flight_id=flight_id).exists())
        self.assertFalse(FlightPathPoint.objects.filter(flight_id=flight_id).exists())

    def test_deleting_airport_keeps_flight(self):
        self.cdg.delete()
        self.flight.refresh_from_db()
        self.assertIsNone(self.flight.departure_airport_id)


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------

class SerializerTests(FixtureMixin, APITestCase):

    def test_code_normalisation_on_write(self):
        serializer = FlightPositionSerializer(data={
            "adshex": "3949F9", "latitude": 1.0, "longitude": 2.0,
            "recorded_at": (self.now + timedelta(minutes=5)).isoformat()})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["adshex"], "3949f9")

    def test_duplicate_sample_rejected_by_serializer(self):
        """The model's partial unique constraint is enforced at the API edge too."""
        serializer = FlightPositionSerializer(data={
            "adshex": "3949f9", "source": DataSource.PLANEFINDER,
            "latitude": 1.0, "longitude": 2.0,
            "recorded_at": self.positions[0].recorded_at.isoformat()})
        self.assertFalse(serializer.is_valid())

    def test_latitude_out_of_range_rejected(self):
        serializer = FlightPositionSerializer(data={
            "latitude": 95.0, "longitude": 0.0, "recorded_at": self.now.isoformat()})
        self.assertFalse(serializer.is_valid())
        self.assertIn("latitude", serializer.errors)

    def test_longitude_out_of_range_rejected(self):
        serializer = FlightPositionSerializer(data={
            "latitude": 0.0, "longitude": 200.0, "recorded_at": self.now.isoformat()})
        self.assertFalse(serializer.is_valid())
        self.assertIn("longitude", serializer.errors)

    def test_geojson_feature_shape(self):
        data = FlightPositionGeoSerializer(self.positions[0]).data
        self.assertEqual(data["type"], "Feature")
        self.assertEqual(data["geometry"]["type"], "Point")
        # GeoJSON is lon/lat, not lat/lon — easy to get backwards.
        self.assertEqual(data["geometry"]["coordinates"],
                         [self.positions[0].longitude, self.positions[0].latitude])
        self.assertEqual(data["properties"]["callsign"], "AFR35T")

    def test_raw_payload_excluded_by_default(self):
        self.assertNotIn("fields_raw", FlightPositionSerializer(self.positions[0]).data)

    def test_list_serializer_tolerates_missing_relations(self):
        bare = Flight.objects.create(callsign="BARE1")
        data = FlightListSerializer(bare).data
        self.assertEqual(data["airline_icao"], "")
        self.assertEqual(data["arrival_iata"], "")

    def test_detail_serializer_latest_position_is_newest(self):
        data = FlightSerializer(self.flight).data
        self.assertEqual(data["latest_position"]["id"], self.positions[0].pk)

    def test_detail_serializer_uses_prefetched_positions(self):
        """A view that prefetches to ``recent_positions`` must not re-query."""
        self.flight.recent_positions = [self.positions[2]]
        with self.assertNumQueries(0):
            data = FlightSerializer(self.flight).data
            self.assertEqual(data["latest_position"]["id"], self.positions[2].pk)

    def test_detail_serializer_without_positions(self):
        bare = Flight.objects.create(callsign="BARE2")
        self.assertIsNone(FlightSerializer(bare).data["latest_position"])

    def test_board_entry_delay_prefers_actual_over_estimated(self):
        self.arrival_entry.actual_time = self.arrival_entry.scheduled_time + timedelta(minutes=20)
        self.assertEqual(AirportBoardEntrySerializer(self.arrival_entry).data["delay_minutes"], 20)

    def test_board_entry_delay_none_without_scheduled_time(self):
        self.assertIsNone(
            AirportBoardEntrySerializer(self.departure_entry.__class__(
                airport=self.jfk, kind=BoardKind.ARRIVAL)).data["delay_minutes"])

    def test_write_serializer_resolves_relations_by_code(self):
        serializer = FlightWriteSerializer(data={
            "callsign": "AFR99", "airline": "AFR", "aircraft": "3949f9",
            "departure_airport": "CDG", "arrival_airport": "JFK"})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        flight = serializer.save()
        self.assertEqual(flight.airline, self.afr)
        self.assertEqual(flight.aircraft, self.aircraft)
        self.assertEqual(flight.arrival_airport, self.jfk)

    def test_write_serializer_rejects_unknown_code(self):
        serializer = FlightWriteSerializer(data={"callsign": "X", "arrival_airport": "ZZZ"})
        self.assertFalse(serializer.is_valid())
        self.assertIn("arrival_airport", serializer.errors)

    def test_write_serializer_requires_identity(self):
        serializer = FlightWriteSerializer(data={"route": "CDG-JFK"})
        self.assertFalse(serializer.is_valid())
        self.assertIn("non_field_errors", serializer.errors)


# ---------------------------------------------------------------------------
# Airports, airlines, aircraft
# ---------------------------------------------------------------------------

class AirportEndpointTests(FixtureMixin, APITestCase):

    def test_list(self):
        response = self.client.get(reverse("api:airport-list"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 3)

    def test_search(self):
        response = self.client.get(reverse("api:airport-list"), {"q": "kennedy"})
        self.assertEqual([r["iata"] for r in response.data["results"]], ["JFK"])

    def test_filter_by_country(self):
        response = self.client.get(reverse("api:airport-list"), {"country": "france"})
        self.assertEqual(response.data["count"], 1)

    def test_detail_by_iata_is_case_insensitive(self):
        response = self.client.get(reverse("api:airport-detail", args=["jfk"]))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["iata"], "JFK")

    def test_detail_includes_raw_payload(self):
        response = self.client.get(reverse("api:airport-detail", args=["JFK"]))
        self.assertIn("details_raw", response.data)

    def test_list_excludes_raw_payload(self):
        response = self.client.get(reverse("api:airport-list"))
        self.assertNotIn("details_raw", response.data["results"][0])

    def test_bounds_filter(self):
        response = self.client.get(reverse("api:airport-list"), {"bounds": "40,-75,41,-73"})
        self.assertEqual(sorted(r["iata"] for r in response.data["results"]), ["EWR", "JFK"])

    def test_malformed_bounds_is_400(self):
        for bad in ("bad", "1,2,3", "1,2,3,x", "41,-73,40,-75"):
            with self.subTest(bounds=bad):
                response = self.client.get(reverse("api:airport-list"), {"bounds": bad})
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_nearest_sorts_by_distance(self):
        response = self.client.get(reverse("api:airport-nearest"),
                                   {"lat": 40.7, "lon": -74.0, "radius_km": 100})
        self.assertEqual([r["iata"] for r in response.data], ["EWR", "JFK"])
        self.assertLess(response.data[0]["distance_km"], response.data[1]["distance_km"])

    def test_nearest_respects_radius(self):
        response = self.client.get(reverse("api:airport-nearest"),
                                   {"lat": 40.7, "lon": -74.0, "radius_km": 15})
        self.assertEqual([r["iata"] for r in response.data], ["EWR"])

    def test_nearest_requires_coordinates(self):
        response = self.client.get(reverse("api:airport-nearest"))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_nearest_rejects_non_numeric(self):
        response = self.client.get(reverse("api:airport-nearest"), {"lat": "north", "lon": 0})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class AirlineAircraftEndpointTests(FixtureMixin, APITestCase):

    def test_airline_detail_by_icao(self):
        response = self.client.get(reverse("api:airline-detail", args=["AFR"]))
        self.assertEqual(response.data["name"], "Air France")
        self.assertEqual(response.data["aircraft_count"], 1)

    def test_airline_fleet(self):
        response = self.client.get(reverse("api:airline-fleet", args=["AFR"]))
        self.assertEqual([r["registration"] for r in response.data["results"]], ["F-GSPN"])

    def test_aircraft_filter_by_registration_is_case_insensitive(self):
        response = self.client.get(reverse("api:aircraft-list"), {"registration": "f-gspn"})
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["operator"]["icao"], "AFR")

    def test_aircraft_filter_by_type_code(self):
        response = self.client.get(reverse("api:aircraft-list"), {"type_code": "B772"})
        self.assertEqual(response.data["count"], 1)

    def test_aircraft_filter_by_operator(self):
        response = self.client.get(reverse("api:aircraft-list"), {"operator": "AFR"})
        self.assertEqual(response.data["count"], 1)

    def test_aircraft_flights(self):
        response = self.client.get(reverse("api:aircraft-flights", args=[self.aircraft.pk]))
        self.assertEqual([r["callsign"] for r in response.data["results"]], ["AFR35T"])


# ---------------------------------------------------------------------------
# Flights
# ---------------------------------------------------------------------------

class FlightEndpointTests(FixtureMixin, APITestCase):

    def test_list_is_flat(self):
        response = self.client.get(reverse("api:flight-list"))
        row = response.data["results"][0]
        self.assertEqual(row["departure_iata"], "CDG")
        self.assertEqual(row["arrival_iata"], "JFK")
        self.assertNotIn("schedule", row)

    def test_detail_nests_everything(self):
        response = self.client.get(reverse("api:flight-detail", args=[self.flight.pk]))
        self.assertEqual(response.data["departure_airport"]["iata"], "CDG")
        self.assertEqual(response.data["aircraft"]["registration"], "F-GSPN")
        self.assertEqual(response.data["schedule"]["departure_gate"], "K31")
        self.assertEqual(response.data["schedule"]["departure_delay_minutes"], 18)
        self.assertEqual(response.data["latest_position"]["altitude_ft"], 35000)

    def test_filter_active(self):
        Flight.objects.create(callsign="DONE1", state=FlightState.LANDED)
        response = self.client.get(reverse("api:flight-list"), {"active": "true"})
        self.assertEqual(response.data["count"], 1)

    def test_filter_by_airport_matches_either_end(self):
        for code in ("CDG", "JFK"):
            with self.subTest(airport=code):
                response = self.client.get(reverse("api:flight-list"), {"airport": code})
                self.assertEqual(response.data["count"], 1)

    def test_filter_by_callsign_is_case_insensitive(self):
        response = self.client.get(reverse("api:flight-list"), {"callsign": "afr35t"})
        self.assertEqual(response.data["count"], 1)

    def test_filter_by_fid(self):
        response = self.client.get(reverse("api:flight-list"), {"fid": "987654"})
        self.assertEqual(response.data["count"], 1)

    def test_invalid_state_is_400(self):
        response = self.client.get(reverse("api:flight-list"), {"state": "bogus"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_invalid_since_is_400(self):
        response = self.client.get(reverse("api:flight-list"), {"since": "nonsense"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_positions_action(self):
        response = self.client.get(reverse("api:flight-positions", args=[self.flight.pk]))
        self.assertEqual(response.data["count"], 3)

    def test_positions_action_since_filter(self):
        response = self.client.get(reverse("api:flight-positions", args=[self.flight.pk]),
                                   {"since": (self.now - timedelta(minutes=3)).isoformat()})
        self.assertEqual(response.data["count"], 2)

    def test_path_action(self):
        response = self.client.get(reverse("api:flight-path", args=[self.flight.pk]))
        self.assertEqual(response.data["count"], 4)

    def test_track_uses_path_points(self):
        response = self.client.get(reverse("api:flight-track", args=[self.flight.pk]))
        self.assertEqual(response.data["geometry"]["type"], "LineString")
        self.assertEqual(response.data["properties"]["source"], "path_points")
        self.assertEqual(response.data["properties"]["point_count"], 4)
        first = response.data["geometry"]["coordinates"][0]
        self.assertEqual(first, [self.path_points[0].longitude, self.path_points[0].latitude])

    def test_track_falls_back_to_positions(self):
        FlightPathPoint.objects.filter(flight=self.flight).delete()
        response = self.client.get(reverse("api:flight-track", args=[self.flight.pk]))
        self.assertEqual(response.data["properties"]["source"], "positions")
        self.assertEqual(response.data["properties"]["point_count"], 3)

    def test_track_of_untracked_flight_is_empty(self):
        bare = Flight.objects.create(callsign="BARE3")
        response = self.client.get(reverse("api:flight-track", args=[bare.pk]))
        self.assertEqual(response.data["geometry"]["coordinates"], [])
        self.assertEqual(response.data["properties"]["point_count"], 0)

    def test_detail_query_count_is_bounded(self):
        """select_related + the positions prefetch keep detail at a few queries."""
        with self.assertNumQueries(2):
            self.client.get(reverse("api:flight-detail", args=[self.flight.pk]))


class FlightWriteTests(FixtureMixin, APITestCase):
    """Writes are token-authenticated; reads stay open."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.user = User.objects.create_user("ingest", password="ingest-pw")
        cls.token = Token.objects.create(user=cls.user)

    def authenticate(self):
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.token.key}")

    def _payload(self, **overrides):
        payload = {
            "callsign": "AFR99", "flight_number": "AF99", "route": "CDG-EWR",
            "airline": "AFR", "aircraft": "3949f9",
            "departure_airport": "CDG", "arrival_airport": "EWR",
            "schedule": {"departure_scheduled": self.now.isoformat(), "departure_gate": "B12"},
        }
        payload.update(overrides)
        return payload

    def test_anonymous_write_is_unauthorized(self):
        """TokenAuthentication sends a WWW-Authenticate header, so this is a 401."""
        response = self.client.post(reverse("api:flight-list"), self._payload(), format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_anonymous_read_is_allowed(self):
        self.assertEqual(self.client.get(reverse("api:flight-list")).status_code,
                         status.HTTP_200_OK)

    def test_bad_token_is_rejected(self):
        self.client.credentials(HTTP_AUTHORIZATION="Token not-a-real-key")
        response = self.client.post(reverse("api:flight-list"), self._payload(), format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_create_with_nested_schedule(self):
        self.authenticate()
        response = self.client.post(reverse("api:flight-list"), self._payload(), format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        flight = Flight.objects.get(pk=response.data["id"])
        self.assertEqual(flight.airline, self.afr)
        self.assertEqual(flight.arrival_airport, self.ewr)
        self.assertEqual(flight.schedule.departure_gate, "B12")
        self.assertEqual(response.data["schedule"]["departure_gate"], "B12")

    def test_create_without_identity_is_400(self):
        self.authenticate()
        response = self.client.post(reverse("api:flight-list"), {"route": "X-Y"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_create_with_unknown_airport_is_400(self):
        self.authenticate()
        response = self.client.post(reverse("api:flight-list"),
                                    self._payload(arrival_airport="ZZZ"), format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_patch_without_identity_fields_succeeds(self):
        """
        REGRESSION: ``validate()`` used to demand an identity field on every
        write, which made every PATCH a 400 even though the row already had one.
        """
        self.authenticate()
        response = self.client.patch(reverse("api:flight-detail", args=[self.flight.pk]),
                                     {"state": FlightState.LANDED}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.flight.refresh_from_db()
        self.assertEqual(self.flight.state, FlightState.LANDED)

    def test_patch_response_reflects_updated_schedule(self):
        """
        REGRESSION: a nested schedule update returned the *pre-update* gate,
        because the cached reverse relation was never refreshed. The response
        and the database must agree.
        """
        self.authenticate()
        response = self.client.patch(reverse("api:flight-detail", args=[self.flight.pk]),
                                     {"schedule": {"departure_gate": "K40"}}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["schedule"]["departure_gate"], "K40")
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.departure_gate, "K40")

    def test_nested_schedule_update_does_not_duplicate_or_wipe(self):
        self.authenticate()
        self.client.patch(reverse("api:flight-detail", args=[self.flight.pk]),
                          {"schedule": {"departure_gate": "K40"}}, format="json")
        self.assertEqual(FlightSchedule.objects.filter(flight=self.flight).count(), 1)
        self.schedule.refresh_from_db()
        # Fields not in the payload survive the partial update.
        self.assertEqual(self.schedule.departure_terminal, "2E")

    def test_patch_creates_schedule_when_missing(self):
        self.authenticate()
        flight = Flight.objects.create(callsign="NOSCHED")
        response = self.client.patch(reverse("api:flight-detail", args=[flight.pk]),
                                     {"schedule": {"departure_gate": "C1"}}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(FlightSchedule.objects.get(flight=flight).departure_gate, "C1")


# ---------------------------------------------------------------------------
# Positions
# ---------------------------------------------------------------------------

class PositionEndpointTests(FixtureMixin, APITestCase):

    def test_bounds_filter(self):
        response = self.client.get(reverse("api:position-list"), {"bounds": "45,-20,55,-5"})
        self.assertEqual(response.data["count"], 6)

    def test_bounds_filter_excludes_outside(self):
        response = self.client.get(reverse("api:position-list"), {"bounds": "0,0,10,10"})
        self.assertEqual(response.data["count"], 0)

    def test_adshex_filter_is_case_insensitive(self):
        response = self.client.get(reverse("api:position-list"), {"adshex": "3949F9"})
        self.assertEqual(response.data["count"], 3)

    def test_altitude_filters(self):
        response = self.client.get(reverse("api:position-list"), {"min_altitude_ft": 36000})
        self.assertEqual(response.data["count"], 1)
        response = self.client.get(reverse("api:position-list"), {"max_altitude_ft": 36000})
        self.assertEqual(response.data["count"], 3)

    def test_playback_filter(self):
        response = self.client.get(reverse("api:position-list"), {"playback": "true"})
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["results"][0]["callsign"], "PAST01")

    def test_invalid_boolean_is_400(self):
        response = self.client.get(reverse("api:position-list"), {"playback": "maybe"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_since_filter(self):
        response = self.client.get(reverse("api:position-list"),
                                   {"since": (self.now - timedelta(minutes=5)).isoformat()})
        self.assertEqual(response.data["count"], 5)

    def test_list_is_newest_first(self):
        response = self.client.get(reverse("api:position-list"), {"adshex": "3949f9"})
        self.assertEqual(response.data["results"][0]["id"], self.positions[0].pk)

    def test_live_returns_one_feature_per_aircraft(self):
        response = self.client.get(reverse("api:position-live"), {"bounds": "40,-20,60,-5"})
        self.assertEqual(response.data["type"], "FeatureCollection")
        self.assertEqual(response.data["total"], 2)
        self.assertEqual(sorted(f["properties"]["callsign"] for f in response.data["features"]),
                         ["AFR35T", "BAW117"])

    def test_live_picks_the_newest_sample(self):
        response = self.client.get(reverse("api:position-live"), {"bounds": "40,-20,60,-5"})
        feature = next(f for f in response.data["features"]
                       if f["properties"]["callsign"] == "AFR35T")
        self.assertEqual(feature["properties"]["id"], self.positions[0].pk)

    def test_live_excludes_playback_and_stale(self):
        response = self.client.get(reverse("api:position-live"), {"bounds": "40,-20,60,-5"})
        callsigns = {f["properties"]["callsign"] for f in response.data["features"]}
        self.assertNotIn("PAST01", callsigns)
        self.assertNotIn("OLD999", callsigns)

    def test_live_window_can_be_widened(self):
        response = self.client.get(reverse("api:position-live"),
                                   {"bounds": "40,-20,60,-5", "window_minutes": 170})
        callsigns = {f["properties"]["callsign"] for f in response.data["features"]}
        self.assertIn("OLD999", callsigns)

    def test_live_window_is_capped(self):
        response = self.client.get(reverse("api:position-live"), {"window_minutes": 9999})
        self.assertEqual(response.data["window_minutes"], 180)


# ---------------------------------------------------------------------------
# Boards
# ---------------------------------------------------------------------------

class BoardEndpointTests(FixtureMixin, APITestCase):

    def test_arrivals_returns_scraper_envelope(self):
        response = self.client.get(reverse("api:airport-arrivals", args=["JFK"]))
        self.assertEqual(response.data["airport_iata"], "JFK")
        self.assertEqual(response.data["kind"], BoardKind.ARRIVAL)
        self.assertEqual(response.data["total"], 1)
        self.assertEqual(response.data["entries"][0]["flight_number"], "AF35")

    def test_arrivals_uses_latest_snapshot_only(self):
        """The day-old snapshot must not be mixed into the current board."""
        response = self.client.get(reverse("api:airport-arrivals", args=["JFK"]))
        numbers = [e["flight_number"] for e in response.data["entries"]]
        self.assertNotIn("OLD111", numbers)

    def test_arrivals_can_pin_an_older_snapshot(self):
        response = self.client.get(reverse("api:airport-arrivals", args=["JFK"]),
                                   {"scraped_at": self.old_entry.scraped_at.isoformat()})
        self.assertEqual([e["flight_number"] for e in response.data["entries"]], ["OLD111"])

    def test_departures_are_separate(self):
        response = self.client.get(reverse("api:airport-departures", args=["JFK"]))
        self.assertEqual([e["flight_number"] for e in response.data["entries"]], ["DL404"])

    def test_board_entry_includes_delay(self):
        response = self.client.get(reverse("api:airport-arrivals", args=["JFK"]))
        self.assertEqual(response.data["entries"][0]["delay_minutes"], 12)

    def test_empty_board(self):
        response = self.client.get(reverse("api:airport-arrivals", args=["CDG"]))
        self.assertEqual(response.data["total"], 0)
        self.assertEqual(response.data["entries"], [])

    def test_raw_board_list_filters(self):
        response = self.client.get(reverse("api:board-list"),
                                   {"airport": "JFK", "kind": "arrival"})
        self.assertEqual(response.data["count"], 2)  # both snapshots

    def test_invalid_kind_is_400(self):
        response = self.client.get(reverse("api:board-list"), {"kind": "sideways"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


# ---------------------------------------------------------------------------
# Scrape runs and status
# ---------------------------------------------------------------------------

class ScrapeRunEndpointTests(FixtureMixin, APITestCase):

    def test_filter_by_status(self):
        response = self.client.get(reverse("api:scraperun-list"), {"status": "blocked"})
        self.assertEqual([r["scraper"] for r in response.data["results"]],
                         ["radarbox_live_flights"])

    def test_invalid_status_is_400(self):
        response = self.client.get(reverse("api:scraperun-list"), {"status": "angry"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_list_excludes_payload(self):
        response = self.client.get(reverse("api:scraperun-list"))
        self.assertNotIn("payload", response.data["results"][0])

    def test_detail_includes_payload(self):
        response = self.client.get(reverse("api:scraperun-detail", args=[self.blocked_run.pk]))
        self.assertIn("payload", response.data)

    def test_latest_is_one_row_per_scraper(self):
        response = self.client.get(reverse("api:scraperun-latest"))
        self.assertEqual([(r["scraper"], r["status"]) for r in response.data],
                         [("planefinder_arrivals", "failed"),
                          ("radarbox_live_flights", "blocked")])

    def test_duration_seconds_is_exposed(self):
        response = self.client.get(reverse("api:scraperun-list"), {"target": "JFK"})
        self.assertEqual(response.data["results"][0]["duration_seconds"], 60.0)


class LookupTests(FixtureMixin, APITestCase):
    """
    Every detail route takes ``<str:value>``, so a non-numeric pk must come back
    as a 404 rather than a 500 from the ORM.
    """

    def test_non_numeric_pk_is_404(self):
        for name in ("aircraft-detail", "flight-detail", "position-detail",
                     "board-detail", "scraperun-detail"):
            with self.subTest(route=name):
                response = self.client.get(reverse(f"api:{name}", args=["not-a-pk"]))
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_non_numeric_pk_on_sub_routes_is_404(self):
        for name in ("flight-positions", "flight-path", "flight-track", "aircraft-flights"):
            with self.subTest(route=name):
                response = self.client.get(reverse(f"api:{name}", args=["not-a-pk"]))
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_unknown_code_is_404(self):
        for name, value in (("airport-detail", "ZZZ"), ("airline-detail", "ZZZZ"),
                            ("airport-arrivals", "ZZZ"), ("airline-fleet", "ZZZZ")):
            with self.subTest(route=name):
                response = self.client.get(reverse(f"api:{name}", args=[value]))
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_missing_numeric_pk_is_404(self):
        response = self.client.get(reverse("api:flight-detail", args=[999999]))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_fixed_segments_win_over_lookup_values(self):
        """'nearest', 'live' and 'latest' must not be read as codes or pks."""
        self.assertEqual(
            self.client.get(reverse("api:airport-nearest"), {"lat": 40.7, "lon": -74.0})
            .status_code, status.HTTP_200_OK)
        self.assertEqual(self.client.get(reverse("api:position-live")).status_code,
                         status.HTTP_200_OK)
        self.assertEqual(self.client.get(reverse("api:scraperun-latest")).status_code,
                         status.HTTP_200_OK)


class TokenAuthTests(APITestCase):
    """The /api/auth/token/ endpoint clients use to get a key."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("pilot", password="good-password")

    def test_obtain_token_with_valid_credentials(self):
        response = self.client.post(reverse("api:obtain-token"),
                                    {"username": "pilot", "password": "good-password"},
                                    format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["token"], Token.objects.get(user=self.user).key)

    def test_obtain_token_with_bad_password(self):
        response = self.client.post(reverse("api:obtain-token"),
                                    {"username": "pilot", "password": "wrong"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Token.objects.filter(user=self.user).exists())

    def test_token_is_reused_across_requests(self):
        first = self.client.post(reverse("api:obtain-token"),
                                 {"username": "pilot", "password": "good-password"},
                                 format="json").data["token"]
        second = self.client.post(reverse("api:obtain-token"),
                                  {"username": "pilot", "password": "good-password"},
                                  format="json").data["token"]
        self.assertEqual(first, second)

    def test_token_authorizes_a_write(self):
        token = Token.objects.create(user=self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
        response = self.client.post(reverse("api:airport-list"),
                                    {"iata": "lhr", "name": "Heathrow"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        # The serializer upper-cases codes on the way in.
        self.assertTrue(Airport.objects.filter(iata="LHR").exists())

    def test_session_login_does_not_authorize_writes(self):
        """Token auth is the only authentication class configured."""
        self.client.force_login(self.user)
        response = self.client.post(reverse("api:airport-list"),
                                    {"iata": "LGW"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class StatusEndpointTests(FixtureMixin, APITestCase):

    def test_counts(self):
        response = self.client.get(reverse("api:status"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        counts = response.data["counts"]
        self.assertEqual(counts["airports"], 3)
        self.assertEqual(counts["flights"], 1)
        self.assertEqual(counts["flights_en_route"], 1)
        self.assertEqual(counts["positions"], 6)
        self.assertEqual(counts["path_points"], 4)

    def test_live_position_count_excludes_playback_and_stale(self):
        response = self.client.get(reverse("api:status"))
        self.assertEqual(response.data["positions_last_15m"], 4)

    def test_failing_scrapers_are_reported(self):
        response = self.client.get(reverse("api:status"))
        reported = {(row["scraper"], row["status"]) for row in response.data["scrapers_failing_24h"]}
        self.assertEqual(reported, {("planefinder_arrivals", "failed"),
                                    ("radarbox_live_flights", "blocked")})

    def test_last_position_time(self):
        response = self.client.get(reverse("api:status"))
        self.assertEqual(response.data["last_position_at"], self.positions[0].recorded_at)


# ---------------------------------------------------------------------------
# Scrape runner
# ---------------------------------------------------------------------------

def stub_scraper(name="stub", scrape=None, is_async=False, needs_browser=False,
                 source=DataSource.PLANEFINDER):
    """
    Register a throwaway scraper module and return a spec pointing at it.

    The real scrapers reach the network and some need Chrome, so the runner is
    tested against stubs; ``run_scraper`` accepts a spec directly, which keeps
    the registry out of it.
    """
    module_name = f"scrapers._stub_{name}"
    module = types.ModuleType(module_name)
    module.scrape = scrape
    sys.modules[module_name] = module
    return ScraperSpec(name=name, module=module_name, source=source,
                       is_async=is_async, needs_browser=needs_browser)


class CountRecordsTests(SimpleTestCase):
    """Each scraper reports its own total differently; one function covers them."""

    def test_uses_scraper_totals(self):
        self.assertEqual(count_records({"total_arrivals": 120, "arrivals": [1, 2]}), 120)
        self.assertEqual(count_records({"total_departures": 7}), 7)
        self.assertEqual(count_records({"total_flights": 42}), 42)
        self.assertEqual(count_records({"total": 2600, "aircraft": []}), 2600)

    def test_falls_back_to_collection_length(self):
        self.assertEqual(count_records({"arrivals": [1, 2, 3]}), 3)
        self.assertEqual(count_records({"payload": [1] * 5005}), 5005)
        self.assertEqual(count_records([1, 2, 3, 4]), 4)

    def test_counts_flight_path_route_points(self):
        data = {"info": {"cs": "AFR35T"}, "route": {"pos": {"1": [], "2": [], "3": []}}}
        self.assertEqual(count_records(data), 3)

    def test_unknown_shapes_count_as_none(self):
        for value in ({"bl": True, "acr": "F-GSPN"}, "a string", 7, None):
            with self.subTest(value=value):
                self.assertIsNone(count_records(value))

    def test_booleans_are_not_counts(self):
        """{"success": true, "payload": [...]} must count the payload, not True."""
        self.assertEqual(count_records({"success": True, "payload": [1, 2]}), 2)


class StorablePayloadTests(SimpleTestCase):

    def test_small_payload_is_kept(self):
        self.assertEqual(storable_payload({"a": 1}), {"a": 1})

    def test_datetimes_are_stringified(self):
        now = timezone.now()
        self.assertEqual(storable_payload({"t": now}), {"t": str(now)})

    def test_large_payload_becomes_a_summary(self):
        payload = {"total": 3, "aircraft": [{"callsign": "X" * 100} for _ in range(100)]}
        stored = storable_payload(payload, max_bytes=512)
        self.assertTrue(stored["_truncated"])
        self.assertEqual(stored["_records"], 3)
        self.assertGreater(stored["_bytes"], 512)
        self.assertEqual(stored["_keys"], ["aircraft", "total"])

    def test_zero_cap_stores_nothing(self):
        self.assertIsNone(storable_payload({"a": 1}, max_bytes=0))

    def test_exotic_values_are_stringified_rather_than_dropped(self):
        """default=str means an odd object costs us its repr, not the payload."""
        stored = storable_payload({"sock": object()})
        self.assertIn("object object at", stored["sock"])

    def test_circular_payload_is_described(self):
        payload = {"a": 1}
        payload["self"] = payload
        stored = storable_payload(payload)
        self.assertIn("_unserialisable", stored)
        self.assertIn("Circular reference", stored["_unserialisable"])


class ClassifyFailureTests(SimpleTestCase):
    """Blocked and broken must not be conflated — the fixes differ."""

    def test_http_403_is_blocked(self):
        self.assertEqual(classify_failure(ScraperError("upstream returned HTTP 403")),
                         (ScrapeStatus.BLOCKED, 403))

    def test_http_401_is_blocked(self):
        self.assertEqual(classify_failure(ScraperError("upstream returned HTTP 401")),
                         (ScrapeStatus.BLOCKED, 401))

    def test_http_429_is_blocked(self):
        self.assertEqual(classify_failure(ScraperError("HTTP 429 slow down"))[0],
                         ScrapeStatus.BLOCKED)

    def test_server_error_is_a_failure(self):
        self.assertEqual(classify_failure(ScraperError("upstream returned HTTP 503")),
                         (ScrapeStatus.FAILED, 503))

    def test_cloudflare_wording_without_a_code_is_blocked(self):
        for message in ("Cloudflare still blocking", "Just a moment...", "access denied"):
            with self.subTest(message=message):
                self.assertEqual(classify_failure(ScraperError(message)),
                                 (ScrapeStatus.BLOCKED, None))

    def test_other_errors_are_failures(self):
        self.assertEqual(classify_failure(ValueError("empty response")),
                         (ScrapeStatus.FAILED, None))


class ResolveSpecTests(SimpleTestCase):

    def test_short_name(self):
        self.assertEqual(resolve_spec("arrivals").module, "scrapers.planefinder_arrivals")

    def test_module_name(self):
        self.assertEqual(resolve_spec("planefinder_arrivals").name, "arrivals")

    def test_spec_passes_through(self):
        spec = resolve_spec("arrivals")
        self.assertIs(resolve_spec(spec), spec)

    def test_unknown_name_lists_the_known_ones(self):
        with self.assertRaises(KeyError) as ctx:
            resolve_spec("nope")
        self.assertIn("arrivals", str(ctx.exception))

    def test_every_registered_module_exists(self):
        from .scraping import SCRAPERS
        for name, spec in SCRAPERS.items():
            with self.subTest(scraper=name):
                self.assertTrue(spec.load().scrape, f"{name} has no scrape()")


class RunnerLogMuteMixin:
    """The runner logs every outcome; that is noise in test output."""

    def setUp(self):
        super().setUp()
        patcher = patch("api.scraping.logger")
        patcher.start()
        self.addCleanup(patcher.stop)


class RunScraperTests(RunnerLogMuteMixin, TestCase):

    def test_success_is_recorded(self):
        spec = stub_scraper("ok", scrape=lambda code: {"total_arrivals": 120,
                                                       "arrivals": [{"a": 1}]})
        outcome = run_scraper(spec, "JFK")

        self.assertTrue(outcome.ok)
        self.assertTrue(outcome)  # __bool__
        run = outcome.run
        self.assertEqual(run.status, ScrapeStatus.SUCCESS)
        self.assertEqual(run.http_status, 200)
        self.assertEqual(run.record_count, 120)
        self.assertEqual(run.target, "JFK")
        self.assertEqual(run.scraper, "_stub_ok")
        self.assertEqual(run.source, DataSource.PLANEFINDER)
        self.assertIsNotNone(run.finished_at)
        self.assertIsNotNone(run.duration_seconds)
        self.assertEqual(run.payload["total_arrivals"], 120)
        self.assertEqual(outcome.data["total_arrivals"], 120)

    def test_row_is_running_while_the_scrape_is_in_flight(self):
        """The row exists before the work starts, so a hung scrape is visible."""
        seen = {}

        def scrape():
            seen["status"] = ScrapeRun.objects.get().status
            return {"total": 1}

        run_scraper(stub_scraper("inflight", scrape=scrape))
        self.assertEqual(seen["status"], ScrapeStatus.RUNNING)

    def test_async_scraper_is_awaited(self):
        async def scrape(bounds):
            return {"total": 2600, "aircraft": []}

        outcome = run_scraper(stub_scraper("async", scrape=scrape, is_async=True),
                              "40.0,-75.0,41.5,-72.5")
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.run.record_count, 2600)
        self.assertEqual(outcome.run.target, "40.0,-75.0,41.5,-72.5")

    def test_blocked_scrape_is_recorded_and_not_raised(self):
        def scrape(code):
            raise ScraperError("upstream returned HTTP 403")

        outcome = run_scraper(stub_scraper("blocked", scrape=scrape), "JFK")

        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.run.status, ScrapeStatus.BLOCKED)
        self.assertEqual(outcome.run.http_status, 403)
        self.assertIn("403", outcome.run.error)
        self.assertIsNone(outcome.run.record_count)
        self.assertIsNotNone(outcome.run.finished_at)
        self.assertIsInstance(outcome.error, ScraperError)

    def test_unexpected_exception_is_recorded_as_failed(self):
        def scrape():
            raise ZeroDivisionError("boom")

        outcome = run_scraper(stub_scraper("boom", scrape=scrape))
        self.assertEqual(outcome.run.status, ScrapeStatus.FAILED)
        self.assertIsNone(outcome.run.http_status)
        self.assertIn("ZeroDivisionError", outcome.run.error)

    def test_bad_arguments_are_recorded_too(self):
        """A TypeError from the wrong arity still leaves a row behind."""
        outcome = run_scraper(stub_scraper("arity", scrape=lambda code: None), "JFK", "extra")
        self.assertEqual(outcome.run.status, ScrapeStatus.FAILED)
        self.assertIn("TypeError", outcome.run.error)

    def test_raise_errors_still_records_first(self):
        def scrape():
            raise ScraperError("upstream returned HTTP 403")

        with self.assertRaises(ScraperError):
            run_scraper(stub_scraper("raising", scrape=scrape), raise_errors=True)

        run = ScrapeRun.objects.get()
        self.assertEqual(run.status, ScrapeStatus.BLOCKED)
        self.assertEqual(run.http_status, 403)

    def test_target_includes_kwargs_but_not_the_browser(self):
        sentinel = object()

        def scrape(code, airport_code=None, browser=None):
            return {"total_flights": 1}

        outcome = run_scraper(stub_scraper("target", scrape=scrape), "UAE",
                              airport_code="DXB", browser=sentinel)
        self.assertEqual(outcome.run.target, "UAE airport_code=DXB")

    def test_payload_cap_is_honoured(self):
        big = {"total": 1, "aircraft": [{"c": "X" * 200} for _ in range(50)]}
        outcome = run_scraper(stub_scraper("big", scrape=lambda: big), max_payload_bytes=256)
        self.assertTrue(outcome.run.payload["_truncated"])
        # The count still comes from the data, not the stored summary.
        self.assertEqual(outcome.run.record_count, 1)

    def test_payload_can_be_skipped(self):
        outcome = run_scraper(stub_scraper("nopayload", scrape=lambda: {"total": 1}),
                              max_payload_bytes=0)
        self.assertIsNone(outcome.run.payload)
        self.assertEqual(outcome.run.record_count, 1)

    def test_run_scrapers_records_one_row_each(self):
        calls = []

        def scrape(code, browser=None):
            calls.append((code, browser))
            return {"total": 1}

        spec = stub_scraper("many", scrape=scrape)
        browser = object()
        outcomes = run_scrapers([(spec, "JFK"), (spec, "LHR")], browser=browser)

        self.assertEqual(len(outcomes), 2)
        self.assertEqual(ScrapeRun.objects.count(), 2)
        self.assertEqual([t for t, _ in calls], ["JFK", "LHR"])
        # One shared browser, so Cloudflare is cleared once.
        self.assertEqual({b for _, b in calls}, {browser})

    def test_failures_do_not_stop_the_batch(self):
        def ok(code):
            return {"total": 1}

        def bad(code):
            raise ScraperError("upstream returned HTTP 401")

        outcomes = run_scrapers([(stub_scraper("good", scrape=ok), "JFK"),
                                 (stub_scraper("bad", scrape=bad), "LHR"),
                                 (stub_scraper("good2", scrape=ok), "CDG")])
        self.assertEqual([o.ok for o in outcomes], [True, False, True])
        self.assertEqual(ScrapeRun.objects.count(), 3)
        self.assertEqual(ScrapeRun.objects.filter(status=ScrapeStatus.BLOCKED).count(), 1)

    def test_runs_show_up_on_the_api(self):
        """A recorded run is immediately visible on /api/scrape-runs/latest/."""
        run_scraper(stub_scraper("api", scrape=lambda: {"total": 3}))
        response = self.client.get(reverse("api:scraperun-latest"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([r["scraper"] for r in response.data], ["_stub_api"])
        self.assertEqual(response.data[0]["record_count"], 3)


class ScrapeCommandTests(RunnerLogMuteMixin, TestCase):

    def _call(self, *args, **options):
        out, err = StringIO(), StringIO()
        call_command("scrape", *args, stdout=out, stderr=err, **options)
        return out.getvalue(), err.getvalue()

    def test_list(self):
        out, _ = self._call("--list")
        self.assertIn("arrivals", out)
        self.assertIn("[chrome]", out)
        self.assertIn("<airport_iata>", out)

    def test_requires_a_scraper_name(self):
        with self.assertRaises(CommandError):
            self._call()

    def test_unknown_scraper_is_an_error(self):
        with self.assertRaises(CommandError):
            self._call("nope")

    def test_malformed_kwarg_is_an_error(self):
        with self.assertRaises(CommandError):
            self._call("arrivals", "JFK", kwarg=["oops"])

    def test_successful_run_is_reported_and_recorded(self):
        spec = stub_scraper("cmd", scrape=lambda code: {"total_arrivals": 9})
        with patch.dict("api.scraping.SCRAPERS", {"cmd": spec}):
            out, _ = self._call("cmd", "JFK")

        self.assertIn("9 records", out)
        run = ScrapeRun.objects.get()
        self.assertEqual((run.status, run.target, run.record_count),
                         (ScrapeStatus.SUCCESS, "JFK", 9))

    def test_failure_exits_nonzero_but_still_records(self):
        def scrape(code):
            raise ScraperError("upstream returned HTTP 403")

        spec = stub_scraper("cmdfail", scrape=scrape)
        with patch.dict("api.scraping.SCRAPERS", {"cmdfail": spec}):
            with self.assertRaises(CommandError):
                self._call("cmdfail", "JFK")

        run = ScrapeRun.objects.get()
        self.assertEqual(run.status, ScrapeStatus.BLOCKED)
        self.assertEqual(run.http_status, 403)

    def test_several_scrapers_in_one_call(self):
        spec_a = stub_scraper("cmda", scrape=lambda code: {"total": 1})
        spec_b = stub_scraper("cmdb", scrape=lambda code: {"total": 2})
        with patch.dict("api.scraping.SCRAPERS", {"cmda": spec_a, "cmdb": spec_b}):
            self._call("cmda", "JFK", "cmdb", "LHR")

        self.assertEqual(
            sorted(ScrapeRun.objects.values_list("scraper", "target")),
            [("_stub_cmda", "JFK"), ("_stub_cmdb", "LHR")])

    def test_no_payload_option(self):
        spec = stub_scraper("cmdnp", scrape=lambda: {"total": 1})
        with patch.dict("api.scraping.SCRAPERS", {"cmdnp": spec}):
            self._call("cmdnp", no_payload=True)
        self.assertIsNone(ScrapeRun.objects.get().payload)

    def test_kwargs_reach_the_scraper(self):
        seen = {}

        def scrape(code, airport_code=None):
            seen["airport_code"] = airport_code
            return {"total": 1}

        spec = stub_scraper("cmdkw", scrape=scrape)
        with patch.dict("api.scraping.SCRAPERS", {"cmdkw": spec}):
            self._call("cmdkw", "UAE", kwarg=["airport_code=DXB"])
        self.assertEqual(seen["airport_code"], "DXB")


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------

class ValueHelperTests(SimpleTestCase):

    def test_unix_seconds(self):
        self.assertEqual(ingest_mod.to_datetime(1795449893).year, 2026)

    def test_unix_milliseconds(self):
        seconds = ingest_mod.to_datetime(1795449893)
        self.assertEqual(ingest_mod.to_datetime(1795449893000), seconds)

    def test_iso_strings(self):
        parsed = ingest_mod.to_datetime("2026-11-23T10:00:00Z")
        self.assertEqual((parsed.year, parsed.hour), (2026, 10))

    def test_empty_values(self):
        for value in (None, "", 0, "nonsense"):
            with self.subTest(value=value):
                self.assertIsNone(ingest_mod.to_datetime(value))

    def test_first_skips_empties(self):
        row = {"a": "", "b": None, "c": [], "d": "found"}
        self.assertEqual(ingest_mod.first(row, "a", "b", "c", "d"), "found")
        self.assertIsNone(ingest_mod.first(row, "missing"))


class IngestAirportsListTests(TestCase):
    """Positional arrays, verified against JFK/LHR/DEN."""

    PAYLOAD = {"success": True, "payload": [
        ["John F Kennedy Intl", "New York", "United States", "JFK", "KJFK",
         40.6398, -73.7789, 1, 1, 13, 9, "America/New_York", "US"],
        ["Denver Intl", "Denver", "United States", "DEN", "KDEN",
         39.8617, -104.673, 1, 1, 5431, 5366, "America/Denver", "US"],
    ]}

    def test_fields_land_in_the_right_columns(self):
        result = ingest_mod.ingest_airports_list(self.PAYLOAD)
        self.assertEqual(result.counts["airports_created"], 2)

        jfk = Airport.objects.get(iata="JFK")
        self.assertEqual(jfk.name, "John F Kennedy Intl")
        self.assertEqual(jfk.city, "New York")
        self.assertEqual(jfk.icao, "KJFK")
        self.assertEqual(jfk.country_code, "US")
        self.assertEqual(jfk.elevation_ft, 13)          # index 9, not 10
        self.assertEqual(jfk.timezone_name, "America/New_York")
        self.assertAlmostEqual(jfk.latitude, 40.6398)
        self.assertEqual(Airport.objects.get(iata="DEN").elevation_ft, 5431)

    def test_rerun_updates_instead_of_duplicating(self):
        ingest_mod.ingest_airports_list(self.PAYLOAD)
        result = ingest_mod.ingest_airports_list(self.PAYLOAD)
        self.assertEqual(Airport.objects.count(), 2)
        self.assertEqual(result.counts["airports_updated"], 2)

    def test_malformed_rows_are_skipped(self):
        result = ingest_mod.ingest_airports_list({"payload": [
            ["short", "row"], None, "not a row",
            ["Ok", "Town", "Land", "OKA", "OOKA", 1.0, 2.0, 1, 1, 10, 10, "UTC", "XX"],
        ]})
        self.assertEqual(result.skipped, 3)
        self.assertEqual(Airport.objects.count(), 1)

    def test_duplicate_iata_in_one_payload(self):
        rows = self.PAYLOAD["payload"] + [self.PAYLOAD["payload"][0]]
        result = ingest_mod.ingest_airports_list({"payload": rows})
        self.assertEqual(Airport.objects.count(), 2)
        self.assertEqual(result.skipped, 1)


class IngestLiveFlightsTests(TestCase):

    def payload(self, timestamp=1795449893, adshex="AE26BE"):
        return {"total": 1, "aircraft": [{
            "latitude": 40.0437, "longitude": -74.3373, "callsign": "C6607",
            "flight_number": None, "altitude_ft": 400, "heading": 233,
            "speed_kts": 57, "timestamp": timestamp, "squawk": "4437",
            "route": None, "registration": "6607", "aircraft_type": "AS65",
            "airline_icao": "_CG",
            "fields": {"1": adshex, "2": 40.0437, "3": -74.3373, "9": timestamp},
        }]}

    def test_adshex_comes_from_protobuf_field_1(self):
        """The scraper leaves field 1 unnamed, but it is the dedupe key."""
        ingest_mod.ingest_live_flights(self.payload())
        position = FlightPosition.objects.get()
        self.assertEqual(position.adshex, "ae26be")
        self.assertEqual(position.callsign, "C6607")
        self.assertEqual(position.altitude_ft, 400)
        self.assertEqual(position.source, DataSource.PLANEFINDER)
        self.assertEqual(position.recorded_at, ingest_mod.to_datetime(1795449893))
        self.assertEqual(position.fields_raw["1"], "AE26BE")

    def test_aircraft_row_is_created(self):
        ingest_mod.ingest_live_flights(self.payload())
        aircraft = Aircraft.objects.get()
        self.assertEqual((aircraft.adshex, aircraft.registration, aircraft.type_code),
                         ("ae26be", "6607", "AS65"))

    def test_same_sweep_twice_stores_one_sample(self):
        ingest_mod.ingest_live_flights(self.payload())
        result = ingest_mod.ingest_live_flights(self.payload())
        self.assertEqual(FlightPosition.objects.count(), 1)
        self.assertEqual(result.counts["positions_duplicate"], 1)
        self.assertNotIn("positions", result.counts)

    def test_later_sweep_adds_a_new_sample(self):
        ingest_mod.ingest_live_flights(self.payload())
        result = ingest_mod.ingest_live_flights(self.payload(timestamp=1795449953))
        self.assertEqual(FlightPosition.objects.count(), 2)
        self.assertEqual(result.counts["positions"], 1)

    def test_rows_without_coordinates_are_skipped(self):
        payload = self.payload()
        payload["aircraft"].append({"callsign": "NOPOS", "fields": {"1": "ABCDEF"}})
        result = ingest_mod.ingest_live_flights(payload)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(FlightPosition.objects.count(), 1)


class IngestFlightPathTests(TestCase):
    """
    Upstream keys points by seconds-since-path-start, not by timestamp, and the
    newest offset grows with elapsed time. Verified against three live fetches.
    """

    def payload(self, offsets=(2, 60, 120), fid="A39C73"):
        return {
            "info": {"fid": fid, "cs": "", "acr": ""},
            "route": {"pos": {str(o): [40.0 + o / 1000, -73.0 - o / 1000, 30000 + o, 450, "36"]
                              for o in offsets}},
        }

    def test_points_are_stored_with_their_offsets(self):
        result = ingest_mod.ingest_flight_path(self.payload())
        self.assertEqual(result.counts["path_points"], 3)
        flight = Flight.objects.get()
        self.assertEqual(flight.planefinder_fid, "A39C73")
        self.assertEqual(
            list(flight.path_points.values_list("offset_seconds", flat=True)), [2, 60, 120])

    def test_timestamps_follow_the_offsets(self):
        ingest_mod.ingest_flight_path(self.payload())
        points = list(FlightPathPoint.objects.order_by("offset_seconds"))
        self.assertEqual((points[1].recorded_at - points[0].recorded_at).total_seconds(), 58)
        self.assertEqual((points[2].recorded_at - points[1].recorded_at).total_seconds(), 60)

    def test_refetch_does_not_duplicate_the_track(self):
        """
        REGRESSION: anchoring every ingest to "now" shifted all timestamps by
        the seconds elapsed, so a refetch re-inserted the whole path.
        """
        ingest_mod.ingest_flight_path(self.payload())
        before = list(FlightPathPoint.objects.values_list("recorded_at", flat=True))

        result = ingest_mod.ingest_flight_path(self.payload())
        self.assertEqual(FlightPathPoint.objects.count(), 3)
        self.assertEqual(result.counts["path_points_duplicate"], 3)
        self.assertEqual(list(FlightPathPoint.objects.values_list("recorded_at", flat=True)),
                         before)

    def test_refetch_appends_only_the_new_points(self):
        ingest_mod.ingest_flight_path(self.payload())
        result = ingest_mod.ingest_flight_path(self.payload(offsets=(2, 60, 120, 180, 240)))
        self.assertEqual(FlightPathPoint.objects.count(), 5)
        self.assertEqual(result.counts["path_points"], 2)

    def test_new_points_keep_the_original_anchor(self):
        ingest_mod.ingest_flight_path(self.payload())
        first = FlightPathPoint.objects.order_by("offset_seconds").first()
        ingest_mod.ingest_flight_path(self.payload(offsets=(2, 300)))
        latest = FlightPathPoint.objects.order_by("offset_seconds").last()
        self.assertEqual((latest.recorded_at - first.recorded_at).total_seconds(), 298)

    def test_explicit_anchor_is_honoured(self):
        end = timezone.now() - timedelta(hours=5)
        ingest_mod.ingest_flight_path(self.payload(), path_ends_at=end)
        self.assertEqual(FlightPathPoint.objects.order_by("offset_seconds").last().recorded_at,
                         end)

    def test_target_is_used_when_info_has_no_fid(self):
        payload = self.payload()
        payload["info"] = {}
        ingest_mod.ingest_flight_path(payload, target="ABC123")
        self.assertEqual(Flight.objects.get().planefinder_fid, "ABC123")

    def test_empty_route_stores_nothing(self):
        result = ingest_mod.ingest_flight_path({"info": {"fid": "X"}, "route": {"pos": {}}})
        self.assertEqual(Flight.objects.count(), 0)
        self.assertIn("no route points", result.note)


class IngestOtherPayloadTests(TestCase):

    def test_flight_search_stores_the_airframe(self):
        ingest_mod.ingest_flight_search({
            "bl": False, "acr": "F-GSPN", "ms": "3949F9", "act": "B772", "acd": "777-228ER"})
        aircraft = Aircraft.objects.get()
        self.assertEqual((aircraft.adshex, aircraft.registration, aircraft.type_code),
                         ("3949f9", "F-GSPN", "B772"))

    def test_flight_search_without_adshex(self):
        result = ingest_mod.ingest_flight_search({"bl": True, "acr": ""})
        self.assertEqual(Aircraft.objects.count(), 0)
        self.assertIn("no adshex", result.note)

    def test_aircraft_live_data_builds_the_whole_graph(self):
        ingest_mod.ingest_aircraft_live_data({
            "flight": {"flight_number": "AF35", "callsign": "AFR35T", "route": "CDG-JFK",
                       "departure_airport": "CDG", "arrival_airport": "JFK",
                       "diversion_airport": None, "codeshares": ["DL8518"], "seats": 312,
                       "cancelled": False},
            "aircraft": {"adshex": "3949F9", "registration": "F-GSPN", "manufacturer": "Boeing",
                         "model": "777-228ER", "type_code": "B772", "operator": "Air France",
                         "operator_icao": "AFR", "engine_count": 2},
            "telemetry": {"lat": 51.2, "lon": -20.4, "altitude": 35000, "speed": 470,
                          "heading": 281, "squawk": "2000", "is_on_ground": False,
                          "pos_update_time": 1795449893},
            "schedule": {"departure_time_scheduled": 1795440000,
                         "departure_time_best": 1795441080, "departure_gate": "K31",
                         "arrival_time_scheduled": 1795468800},
        })

        flight = Flight.objects.get()
        self.assertEqual(flight.flight_number, "AF35")
        self.assertEqual(flight.airline.icao, "AFR")
        self.assertEqual(flight.aircraft.registration, "F-GSPN")
        self.assertEqual(flight.departure_airport.iata, "CDG")
        self.assertEqual(flight.arrival_airport.iata, "JFK")
        self.assertEqual(flight.state, FlightState.EN_ROUTE)
        self.assertEqual(flight.seats, 312)
        self.assertEqual(flight.schedule.departure_gate, "K31")
        self.assertEqual(flight.schedule.departure_delay_minutes, 18)
        self.assertEqual(FlightPosition.objects.get().altitude_ft, 35000)

    def test_aircraft_live_data_is_idempotent(self):
        payload = {
            "flight": {"flight_number": "AF35", "callsign": "AFR35T",
                       "departure_airport": "CDG", "arrival_airport": "JFK"},
            "aircraft": {"adshex": "3949F9", "registration": "F-GSPN"},
            "telemetry": {"lat": 51.2, "lon": -20.4, "pos_update_time": 1795449893},
            "schedule": {},
        }
        ingest_mod.ingest_aircraft_live_data(payload)
        ingest_mod.ingest_aircraft_live_data(payload)
        self.assertEqual(Flight.objects.count(), 1)
        self.assertEqual(FlightPosition.objects.count(), 1)
        self.assertEqual(Aircraft.objects.count(), 1)

    def test_board_rows_are_stored_with_their_raw_payload(self):
        """Shape is unverified upstream, so the row itself must be kept."""
        result = ingest_mod.ingest_arrivals({"airport_iata": "JFK", "arrivals": [
            {"flightNumber": "AF35", "origin": "CDG", "scheduledTime": 1795449893,
             "estimatedTime": 1795450613, "gate": "4", "status": "En route"}]})
        entry = AirportBoardEntry.objects.get()
        self.assertEqual(result.counts["board_created"], 1)
        self.assertEqual(entry.kind, BoardKind.ARRIVAL)
        self.assertEqual(entry.flight_number, "AF35")
        self.assertEqual(entry.other_airport_iata, "CDG")
        self.assertEqual(entry.gate, "4")
        self.assertEqual(entry.payload["status"], "En route")
        self.assertEqual(Airport.objects.get().iata, "JFK")

    def test_board_handles_alternative_spellings(self):
        ingest_mod.ingest_departures({"airport_iata": "JFK", "departures": [
            {"fn": "DL404", "destination": {"iata": "LAX"}, "std": 1795449893}]})
        entry = AirportBoardEntry.objects.get()
        self.assertEqual((entry.flight_number, entry.other_airport_iata, entry.kind),
                         ("DL404", "LAX", BoardKind.DEPARTURE))

    def test_board_rerun_updates_in_place(self):
        payload = {"airport_iata": "JFK", "arrivals": [
            {"flightNumber": "AF35", "scheduledTime": 1795449893, "gate": "4"}]}
        ingest_mod.ingest_arrivals(payload)
        payload["arrivals"][0]["gate"] = "7"
        result = ingest_mod.ingest_arrivals(payload)
        self.assertEqual(AirportBoardEntry.objects.count(), 1)
        self.assertEqual(AirportBoardEntry.objects.get().gate, "7")
        self.assertEqual(result.counts["board_updated"], 1)

    def test_airport_details_keeps_the_raw_payload(self):
        ingest_mod.ingest_airport_details({
            "airport_iata": "JFK", "airport": {"name": "John F Kennedy Intl", "lat": 40.64},
            "details": [{"type": "airport"}]})
        airport = Airport.objects.get()
        self.assertEqual(airport.name, "John F Kennedy Intl")
        self.assertIsNotNone(airport.details_fetched_at)
        self.assertEqual(airport.details_raw, [{"type": "airport"}])

    def test_airline_schedule_stores_flights(self):
        result = ingest_mod.ingest_airline_schedule({"airport_iata": "DXB", "flights": [
            {"fid": "111", "callsign": "UAE1", "route": "DXB-LHR",
             "origin": "DXB", "destination": "LHR"},
            {"fid": "222", "callsign": "UAE2"},
            {"nothing": "useful"},
        ]})
        self.assertEqual(result.counts["flights_created"], 2)
        self.assertEqual(result.skipped, 1)
        self.assertEqual(Flight.objects.get(planefinder_fid="111").departure_airport.iata, "DXB")


class IngestDispatchTests(TestCase):

    def test_dispatch_by_module_name(self):
        result = ingest_mod.ingest("planefinder_flight_search",
                                   {"ms": "3949F9", "acr": "F-GSPN", "act": "", "acd": ""})
        self.assertEqual(result.counts["aircraft"], 1)

    def test_unmapped_scraper_is_not_an_error(self):
        result = ingest_mod.ingest("radarbox_live_flights", {"anything": 1})
        self.assertEqual(result.total, 0)
        self.assertIn("no ingest mapping", result.note)

    def test_no_data(self):
        self.assertIn("no data", ingest_mod.ingest("planefinder_airports_list", None).note)


class ScrapeStoresDataTests(RunnerLogMuteMixin, TestCase):
    """run_scraper stores the payload, not just the run row."""

    PAYLOAD = {"success": True, "payload": [
        ["Heathrow", "London", "United Kingdom", "LHR", "EGLL",
         51.471, -0.461477, 1, 1, 83, 83, "Europe/London", "GB"]]}

    def spec(self):
        return stub_scraper("store", scrape=lambda: self.PAYLOAD)

    def test_store_is_on_by_default(self):
        spec = self.spec()
        # The dispatcher keys on the module name, so point it at a real mapper.
        with patch.dict("api.ingest.INGESTORS",
                        {"_stub_store": ingest_mod.ingest_airports_list}):
            outcome = run_scraper(spec)
        self.assertEqual(Airport.objects.get().iata, "LHR")
        self.assertEqual(outcome.stored.counts["airports_created"], 1)

    def test_store_can_be_disabled(self):
        with patch.dict("api.ingest.INGESTORS",
                        {"_stub_store2": ingest_mod.ingest_airports_list}):
            outcome = run_scraper(stub_scraper("store2", scrape=lambda: self.PAYLOAD),
                                  store=False)
        self.assertEqual(Airport.objects.count(), 0)
        self.assertIsNone(outcome.stored)
        self.assertEqual(ScrapeRun.objects.get().status, ScrapeStatus.SUCCESS)

    def test_ingest_failure_does_not_fail_the_scrape(self):
        def exploding(data, **kwargs):
            raise ValueError("bad mapping")

        with patch.dict("api.ingest.INGESTORS", {"_stub_store3": exploding}):
            with patch("api.scraping.logger"):
                outcome = run_scraper(stub_scraper("store3", scrape=lambda: self.PAYLOAD))

        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.run.status, ScrapeStatus.SUCCESS)
        self.assertIn("ingest failed", outcome.stored.note)

    def test_failed_scrape_stores_nothing(self):
        def scrape():
            raise ScraperError("upstream returned HTTP 403")

        outcome = run_scraper(stub_scraper("store4", scrape=scrape))
        self.assertIsNone(outcome.stored)
        self.assertEqual(Airport.objects.count(), 0)


class IngestAirlineTests(TestCase):
    """
    live_flights carries an operator ICAO but no airline name, and reports an
    unknown operator as '_XX'. Airlines were empty because this was discarded.
    """

    def payload(self, *codes):
        return {"total": len(codes), "aircraft": [
            {"latitude": 40.0 + i, "longitude": -74.0 - i, "callsign": f"CS{i}",
             "registration": f"N{i}", "aircraft_type": "B738", "airline_icao": code,
             "timestamp": 1795449893 + i, "fields": {"1": f"abcd{i:02x}"}}
            for i, code in enumerate(codes)]}

    def test_airlines_are_created_from_operator_codes(self):
        result = ingest_mod.ingest_live_flights(self.payload("DAL", "UAL", "JBU"))
        self.assertEqual(result.counts["airlines_created"], 3)
        self.assertEqual(sorted(Airline.objects.values_list("icao", flat=True)),
                         ["DAL", "JBU", "UAL"])

    def test_aircraft_are_linked_to_their_operator(self):
        ingest_mod.ingest_live_flights(self.payload("DAL"))
        self.assertEqual(Aircraft.objects.get().operator.icao, "DAL")

    def test_names_stay_empty_because_the_sweep_has_none(self):
        ingest_mod.ingest_live_flights(self.payload("DAL"))
        self.assertEqual(Airline.objects.get().name, "")

    def test_unknown_operator_markers_are_rejected(self):
        result = ingest_mod.ingest_live_flights(self.payload("_UA", "_CG", "DAL"))
        self.assertEqual(sorted(Airline.objects.values_list("icao", flat=True)), ["DAL"])
        self.assertEqual(result.counts["airlines_created"], 1)

    def test_existing_airlines_are_counted_as_updated(self):
        Airline.objects.create(icao="DAL", name="Delta Air Lines")
        result = ingest_mod.ingest_live_flights(self.payload("DAL"))
        self.assertEqual(result.counts["airlines_updated"], 1)
        self.assertEqual(Airline.objects.count(), 1)

    def test_a_known_name_is_not_overwritten_by_a_sweep(self):
        Airline.objects.create(icao="DAL", name="Delta Air Lines")
        ingest_mod.ingest_live_flights(self.payload("DAL"))
        self.assertEqual(Airline.objects.get().name, "Delta Air Lines")

    def test_is_real_icao(self):
        for good in ("DAL", "UAL", "AF", "ABCD"):
            self.assertTrue(ingest_mod.is_real_icao(good), good)
        for bad in ("_UA", "_CG", "", "A", "ABCDE", None, "A-B"):
            self.assertFalse(ingest_mod.is_real_icao(bad), repr(bad))
