"""
REST endpoints for the flight tracker.

Every endpoint is a plain ``rest_framework.views.APIView`` — no ViewSets,
routers or generic views. Shared behaviour lives in three small base classes
that are themselves APIViews:

    PaginatedAPIView   -> ``paginate()``, so list responses keep the
                          success/pagination/results envelope
    BaseListView       -> GET (filtered, paginated) + POST
    BaseDetailView     -> GET / PUT / PATCH / DELETE for one object

Authentication is token-based (see ``config/settings.py``). Reads are open,
writes need ``Authorization: Token <key>``; get a key by POSTing username and
password to ``/api/auth/token/``.

Routes (see ``api/urls.py``):

    POST /api/auth/token/               obtain a token
    /api/airports/                      GET list, POST create
    /api/airports/JFK/                  GET / PUT / PATCH / DELETE by IATA
    /api/airports/JFK/arrivals/         latest arrivals board snapshot
    /api/airports/JFK/departures/       latest departures board snapshot
    /api/airports/nearest/?lat=&lon=    nearest airports to a point
    /api/airlines/ , /api/airlines/AFR/ , /api/airlines/AFR/fleet/
    /api/aircraft/ , /api/aircraft/{id}/ , /api/aircraft/{id}/flights/
    /api/flights/ , /api/flights/{id}/
    /api/flights/{id}/positions/        telemetry history
    /api/flights/{id}/path/             flown track points
    /api/flights/{id}/track/            track as a GeoJSON LineString
    /api/positions/ , /api/positions/{id}/
    /api/positions/live/?bounds=        newest position per aircraft, as GeoJSON
    /api/boards/ , /api/boards/{id}/
    /api/scrape-runs/ , /api/scrape-runs/{id}/ , /api/scrape-runs/latest/
    /api/status/                        row counts + scraper health

Filtering is hand-rolled in each view's ``get_queryset`` rather than pulled in
from django-filter, to keep the dependency list as it is. Every filter is
optional and an unparseable value is a 400, never a silent empty list.
"""

import math
from datetime import timedelta

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Count, Max, Prefetch, Q
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.exceptions import ValidationError
from .pagination import CustomPagination
from rest_framework.response import Response
from rest_framework.views import APIView
import asyncio
import logging
import aiohttp

from asgiref.sync import async_to_sync

from .serializers import (
    LiveFlightsRequestSerializer,
    LiveFlightDetailsRequestSerializer,
)

from scrapers.live_flights import scrape_live_flights
from scrapers.live_flight_details import scrape_flight_details
from .services.live_flights_ingest import save_live_flights


logger = logging.getLogger(__name__)

from .models import (
    Aircraft,
    Airline,
    Airport,
    AirportBoardEntry,
    BoardKind,
    Flight,
    FlightPathPoint,
    FlightPosition,
    FlightState,
    ScrapeRun,
    ScrapeStatus,
)
from .serializers import (
    AircraftSerializer,
    AircraftSlimSerializer,
    AirlineSerializer,
    AirportBoardEntrySerializer,
    AirportBoardSerializer,
    AirportDetailSerializer,
    AirportSerializer,
    FlightListSerializer,
    FlightPathPointSerializer,
    FlightPositionGeoSerializer,
    FlightPositionSerializer,
    FlightSerializer,
    FlightWriteSerializer,
    ScrapeRunDetailSerializer,
    ScrapeRunSerializer,
)

# How far back /positions/live/ will look for "current" traffic.
LIVE_WINDOW = timedelta(minutes=15)
LIVE_MAX_ROWS = 5000
LIVE_MAX_WINDOW_MINUTES = 180
EARTH_RADIUS_KM = 6371.0


# ---------------------------------------------------------------------------
# Query-param helpers
# ---------------------------------------------------------------------------

def _parse_bounds(value):
    """``"lat_min,lng_min,lat_max,lng_max"`` — the same order the scrapers take."""
    parts = [p.strip() for p in value.split(",")]
    if len(parts) != 4:
        raise ValidationError({"bounds": "expected 'lat_min,lng_min,lat_max,lng_max'"})
    try:
        lat_min, lng_min, lat_max, lng_max = (float(p) for p in parts)
    except ValueError:
        raise ValidationError({"bounds": "all four values must be numbers"})
    if lat_min > lat_max or lng_min > lng_max:
        raise ValidationError({"bounds": "min values must not exceed max values"})
    return lat_min, lng_min, lat_max, lng_max


def _parse_float(params, key):
    raw = params.get(key)
    if raw in (None, ""):
        return None
    try:
        return float(raw)
    except ValueError:
        raise ValidationError({key: "must be a number"})


def _parse_int(params, key, default=None, maximum=None):
    raw = params.get(key)
    if raw in (None, ""):
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValidationError({key: "must be an integer"})
    if maximum is not None:
        value = min(value, maximum)
    return value


def _parse_datetime(params, key):
    raw = params.get(key)
    if raw in (None, ""):
        return None
    parsed = parse_datetime(raw)
    if parsed is None:
        raise ValidationError({key: "must be an ISO 8601 datetime"})
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def _parse_bool(params, key):
    raw = params.get(key)
    if raw in (None, ""):
        return None
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes"):
        return True
    if lowered in ("0", "false", "no"):
        return False
    raise ValidationError({key: "must be true or false"})


def _parse_bounds_filter(params, queryset, lat_field="latitude", lon_field="longitude"):
    if (bounds := params.get("bounds")) is None:
        return queryset
    lat_min, lng_min, lat_max, lng_max = _parse_bounds(bounds)
    return queryset.filter(**{
        f"{lat_field}__gte": lat_min, f"{lat_field}__lte": lat_max,
        f"{lon_field}__gte": lng_min, f"{lon_field}__lte": lng_max,
    })


def _lookup(source, **kwargs):
    """
    ``get_object_or_404`` that also turns an unusable lookup value into a 404.

    Every detail route takes ``<str:value>``, so a non-numeric pk reaches the
    ORM and raises ValueError rather than simply matching nothing.
    """
    try:
        return get_object_or_404(source, **kwargs)
    except (ValueError, TypeError, DjangoValidationError):
        raise Http404


def _haversine_km(lat1, lon1, lat2, lon2):
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = phi2 - phi1
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# APIView base classes
# ---------------------------------------------------------------------------

def success_response(data=None, status_code=status.HTTP_200_OK):
    """Standard envelope for non-paginated successful responses."""
    return Response({"status": "success", "message": None, "data": data},
                    status=status_code)


class StandardAPIView(APIView):
    """Preserve DRF exception status codes and headers, standardize error bodies."""

    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        details = response.data
        message = details.get("detail", details) if isinstance(details, dict) else details
        if isinstance(self, PaginatedAPIView) and self.request.method == "GET":
            response.data = {"success": False, "message": message,
                             "pagination": None, "results": []}
        else:
            response.data = {"status": "error", "message": message, "data": None}
        return response


class PaginatedAPIView(StandardAPIView):
    """Use the shared paginator for list endpoints."""

    def get_paginator(self):
        return CustomPagination()

    def paginate(self, queryset, serializer_class, **serializer_kwargs):
        paginator = self.get_paginator()
        page = paginator.paginate_queryset(queryset, self.request, view=self)
        data = serializer_class(page, many=True, **serializer_kwargs).data
        return paginator.get_paginated_response(data)


class BaseListView(PaginatedAPIView):
    """GET a filtered, paginated list; POST a new object."""

    serializer_class = None
    write_serializer_class = None

    def get_queryset(self):
        raise NotImplementedError

    def get_serializer_class(self, writing=False):
        if writing and self.write_serializer_class is not None:
            return self.write_serializer_class
        return self.serializer_class

    def get(self, request, *args, **kwargs):
        return self.paginate(self.get_queryset(), self.get_serializer_class())

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer_class(writing=True)(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return success_response(serializer.data, status_code=status.HTTP_201_CREATED)


class BaseDetailView(StandardAPIView):
    """GET / PUT / PATCH / DELETE one object, looked up by ``lookup_field``."""

    model = None
    queryset = None
    serializer_class = None
    write_serializer_class = None
    lookup_field = "pk"
    uppercase_lookup = False

    def get_queryset(self):
        return self.queryset if self.queryset is not None else self.model.objects.all()

    def get_serializer_class(self, writing=False):
        if writing and self.write_serializer_class is not None:
            return self.write_serializer_class
        return self.serializer_class

    def get_object(self, value):
        if self.uppercase_lookup and isinstance(value, str):
            value = value.upper()
        return _lookup(self.get_queryset(), **{self.lookup_field: value})

    def get(self, request, value, *args, **kwargs):
        instance = self.get_object(value)
        return success_response(self.get_serializer_class()(instance).data)

    def _write(self, request, value, partial):
        instance = self.get_object(value)
        serializer = self.get_serializer_class(writing=True)(
            instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return success_response(serializer.data)

    def put(self, request, value, *args, **kwargs):
        return self._write(request, value, partial=False)

    def patch(self, request, value, *args, **kwargs):
        return self._write(request, value, partial=True)

    def delete(self, request, value, *args, **kwargs):
        self.get_object(value).delete()
        return success_response()


# ---------------------------------------------------------------------------
# Airports
# ---------------------------------------------------------------------------

class AirportListView(BaseListView):
    """``?q=`` ``?country=`` ``?country_code=`` ``?bounds=``"""

    serializer_class = AirportSerializer

    def get_queryset(self):
        qs = Airport.objects.all()
        params = self.request.query_params

        if q := params.get("q"):
            qs = qs.filter(
                Q(iata__icontains=q) | Q(icao__icontains=q) | Q(name__icontains=q)
                | Q(city__icontains=q) | Q(country__icontains=q))
        if country := params.get("country"):
            qs = qs.filter(country__iexact=country)
        if country_code := params.get("country_code"):
            qs = qs.filter(country_code__iexact=country_code)
        return _parse_bounds_filter(params, qs)


class AirportDetailView(BaseDetailView):
    model = Airport
    serializer_class = AirportDetailSerializer
    write_serializer_class = AirportSerializer
    lookup_field = "iata"
    uppercase_lookup = True


class AirportNearestView(StandardAPIView):
    """
    ``?lat=&lon=&radius_km=250&limit=10`` — nearest airports to a point.

    A bounding box does the work in the database, then haversine sorts the
    survivors in Python. No PostGIS needed, which is what the scrapers'
    nearest-airport lookups were doing with ``airports.json`` anyway.
    """

    def get(self, request):
        lat = _parse_float(request.query_params, "lat")
        lon = _parse_float(request.query_params, "lon")
        if lat is None or lon is None:
            raise ValidationError({"lat": "lat and lon are both required"})
        radius_km = _parse_float(request.query_params, "radius_km") or 250.0
        limit = _parse_int(request.query_params, "limit", default=10, maximum=100)

        lat_delta = radius_km / 111.0
        lon_delta = radius_km / max(111.0 * math.cos(math.radians(lat)), 1e-6)
        candidates = Airport.objects.filter(
            latitude__isnull=False, longitude__isnull=False,
            latitude__gte=lat - lat_delta, latitude__lte=lat + lat_delta,
            longitude__gte=lon - lon_delta, longitude__lte=lon + lon_delta,
        )

        scored = []
        for airport in candidates:
            distance = _haversine_km(lat, lon, airport.latitude, airport.longitude)
            if distance <= radius_km:
                scored.append((distance, airport))
        scored.sort(key=lambda pair: pair[0])

        return success_response([
            {**AirportSerializer(airport).data, "distance_km": round(distance, 1)}
            for distance, airport in scored[:limit]
        ])


class AirportBoardView(StandardAPIView):
    """
    Base for the arrivals and departures boards.

    A board is a snapshot, so this answers with the most recent ``scraped_at``
    unless ``?scraped_at=`` pins an older one — otherwise yesterday's rows would
    be mixed into today's board.
    """

    kind = None

    def get(self, request, value):
        airport = _lookup(Airport, iata=value.upper())
        entries = airport.board_entries.filter(kind=self.kind)

        if (scraped_at := _parse_datetime(request.query_params, "scraped_at")) is None:
            scraped_at = entries.aggregate(latest=Max("scraped_at"))["latest"]
        if scraped_at is not None:
            entries = entries.filter(scraped_at=scraped_at)
        entries = entries.order_by("scheduled_time")

        return success_response(AirportBoardSerializer({
            "airport_iata": airport.iata,
            "kind": self.kind,
            "total": entries.count(),
            "scraped_at": scraped_at,
            "entries": entries,
        }).data)


class AirportArrivalsView(AirportBoardView):
    kind = BoardKind.ARRIVAL


class AirportDeparturesView(AirportBoardView):
    kind = BoardKind.DEPARTURE


# ---------------------------------------------------------------------------
# Airlines
# ---------------------------------------------------------------------------

class AirlineListView(BaseListView):
    """``?q=`` ``?country=``"""

    serializer_class = AirlineSerializer

    def get_queryset(self):
        qs = Airline.objects.all()
        params = self.request.query_params
        if q := params.get("q"):
            qs = qs.filter(Q(icao__icontains=q) | Q(iata__icontains=q) | Q(name__icontains=q))
        if country := params.get("country"):
            qs = qs.filter(country__iexact=country)
        return qs


class AirlineDetailView(BaseDetailView):
    model = Airline
    serializer_class = AirlineSerializer
    lookup_field = "icao"
    uppercase_lookup = True


class AirlineFleetView(PaginatedAPIView):
    def get(self, request, value):
        airline = _lookup(Airline, icao=value.upper())
        return self.paginate(airline.aircraft.all(), AircraftSlimSerializer)


# ---------------------------------------------------------------------------
# Aircraft
# ---------------------------------------------------------------------------

class AircraftListView(BaseListView):
    """``?adshex=`` ``?registration=`` ``?type_code=`` ``?operator=`` ``?blocked=`` ``?q=``"""

    serializer_class = AircraftSerializer

    def get_queryset(self):
        qs = Aircraft.objects.select_related("operator")
        params = self.request.query_params

        if adshex := params.get("adshex"):
            qs = qs.filter(adshex__iexact=adshex)
        if registration := params.get("registration"):
            qs = qs.filter(registration__iexact=registration)
        if type_code := params.get("type_code"):
            qs = qs.filter(type_code__iexact=type_code)
        if operator := params.get("operator"):
            qs = qs.filter(Q(operator__icao__iexact=operator) | Q(operator_name__icontains=operator))
        if (blocked := _parse_bool(params, "blocked")) is not None:
            qs = qs.filter(is_blocked=blocked)
        if q := params.get("q"):
            qs = qs.filter(
                Q(adshex__icontains=q) | Q(registration__icontains=q)
                | Q(model__icontains=q) | Q(type_code__icontains=q))
        return qs


class AircraftDetailView(BaseDetailView):
    queryset = Aircraft.objects.select_related("operator")
    serializer_class = AircraftSerializer


class AircraftFlightsView(PaginatedAPIView):
    def get(self, request, value):
        aircraft = _lookup(Aircraft, pk=value)
        return self.paginate(aircraft.flights.all(), FlightListSerializer)


# ---------------------------------------------------------------------------
# Flights
# ---------------------------------------------------------------------------

def _filter_flights(params, qs):
    if fid := params.get("fid"):
        qs = qs.filter(planefinder_fid=fid)
    if flight_number := params.get("flight_number"):
        qs = qs.filter(flight_number__iexact=flight_number)
    if callsign := params.get("callsign"):
        qs = qs.filter(callsign__iexact=callsign)
    if route := params.get("route"):
        qs = qs.filter(route__iexact=route)
    if state := params.get("state"):
        if state not in FlightState.values:
            raise ValidationError({"state": f"must be one of {', '.join(FlightState.values)}"})
        qs = qs.filter(state=state)
    if airline := params.get("airline"):
        qs = qs.filter(airline__icao__iexact=airline)
    if registration := params.get("registration"):
        qs = qs.filter(aircraft__registration__iexact=registration)
    if departure := params.get("departure"):
        qs = qs.filter(departure_airport__iata__iexact=departure)
    if arrival := params.get("arrival"):
        qs = qs.filter(arrival_airport__iata__iexact=arrival)
    if airport := params.get("airport"):
        qs = qs.filter(Q(departure_airport__iata__iexact=airport)
                       | Q(arrival_airport__iata__iexact=airport))
    if (cancelled := _parse_bool(params, "cancelled")) is not None:
        qs = qs.filter(is_cancelled=cancelled)
    if _parse_bool(params, "active"):
        qs = qs.filter(state=FlightState.EN_ROUTE)
    if since := _parse_datetime(params, "since"):
        qs = qs.filter(first_seen_at__gte=since)
    if until := _parse_datetime(params, "until"):
        qs = qs.filter(first_seen_at__lte=until)
    if q := params.get("q"):
        qs = qs.filter(Q(flight_number__icontains=q) | Q(callsign__icontains=q)
                       | Q(route__icontains=q) | Q(planefinder_fid__icontains=q))
    return qs


class FlightListView(BaseListView):
    """
    List is flat and cheap; writes go through ``FlightWriteSerializer``, which
    resolves relations by upstream code (IATA / ICAO / adshex).
    """

    serializer_class = FlightListSerializer
    write_serializer_class = FlightWriteSerializer

    def get_queryset(self):
        qs = Flight.objects.select_related(
            "airline", "aircraft", "departure_airport", "arrival_airport")
        return _filter_flights(self.request.query_params, qs)


class FlightDetailView(BaseDetailView):
    serializer_class = FlightSerializer
    write_serializer_class = FlightWriteSerializer

    def get_queryset(self):
        # The prefetch feeds FlightSerializer.get_latest_position without a
        # per-row query.
        return Flight.objects.select_related(
            "airline", "aircraft", "departure_airport", "arrival_airport",
            "diversion_airport", "schedule",
        ).prefetch_related(Prefetch(
            "positions",
            queryset=FlightPosition.objects.order_by("-recorded_at"),
            to_attr="recent_positions"))


class FlightPositionsView(PaginatedAPIView):
    """Telemetry history for one flight, newest first. ``?since=``"""

    def get(self, request, value):
        flight = _lookup(Flight, pk=value)
        qs = flight.positions.all()
        if since := _parse_datetime(request.query_params, "since"):
            qs = qs.filter(recorded_at__gte=since)
        return self.paginate(qs, FlightPositionSerializer)


class FlightPathView(PaginatedAPIView):
    """The flown track as points (``planefinder_flight_path`` route data)."""

    def get(self, request, value):
        flight = _lookup(Flight, pk=value)
        return self.paginate(flight.path_points.all(), FlightPathPointSerializer)


class FlightTrackView(StandardAPIView):
    """
    The flown track as a GeoJSON LineString, ready for a map layer.

    Prefers ``path_points`` (fetched in one shot, evenly spaced) and falls back
    to stored live positions when no path has been scraped yet.
    """

    def get(self, request, value):
        flight = _lookup(Flight, pk=value)
        points = list(flight.path_points.values_list(
            "longitude", "latitude", "altitude_ft", "recorded_at"))
        geometry_source = "path_points"
        if not points:
            points = list(flight.positions.order_by("recorded_at").values_list(
                "longitude", "latitude", "altitude_ft", "recorded_at"))
            geometry_source = "positions"

        return success_response({
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": [[lon, lat] for lon, lat, _alt, _ts in points],
            },
            "properties": {
                "flight_id": flight.pk,
                "flight_number": flight.flight_number,
                "callsign": flight.callsign,
                "route": flight.route,
                "source": geometry_source,
                "point_count": len(points),
                "altitudes_ft": [alt for _lon, _lat, alt, _ts in points],
                "timestamps": [ts.isoformat() for _lon, _lat, _alt, ts in points],
            },
        })


# ---------------------------------------------------------------------------
# Positions
# ---------------------------------------------------------------------------

def _filter_positions(params, qs):
    qs = _parse_bounds_filter(params, qs)

    if adshex := params.get("adshex"):
        qs = qs.filter(adshex__iexact=adshex)
    if callsign := params.get("callsign"):
        qs = qs.filter(callsign__iexact=callsign)
    if registration := params.get("registration"):
        qs = qs.filter(registration__iexact=registration)
    if flight_id := _parse_int(params, "flight"):
        qs = qs.filter(flight_id=flight_id)
    if source := params.get("source"):
        qs = qs.filter(source=source)
    if (playback := _parse_bool(params, "playback")) is not None:
        qs = qs.filter(is_playback=playback)
    if (on_ground := _parse_bool(params, "on_ground")) is not None:
        qs = qs.filter(is_on_ground=on_ground)
    if since := _parse_datetime(params, "since"):
        qs = qs.filter(recorded_at__gte=since)
    if until := _parse_datetime(params, "until"):
        qs = qs.filter(recorded_at__lte=until)
    if (min_alt := _parse_int(params, "min_altitude_ft")) is not None:
        qs = qs.filter(altitude_ft__gte=min_alt)
    if (max_alt := _parse_int(params, "max_altitude_ft")) is not None:
        qs = qs.filter(altitude_ft__lte=max_alt)
    return qs


class FlightPositionListView(BaseListView):
    """
    The telemetry firehose. Always filter it — ``?bounds=`` for a map viewport,
    ``?adshex=`` for one airframe, ``?since=`` for a time window.
    """

    serializer_class = FlightPositionSerializer

    def get_queryset(self):
        return _filter_positions(self.request.query_params, FlightPosition.objects.all())


class FlightPositionDetailView(BaseDetailView):
    model = FlightPosition
    serializer_class = FlightPositionSerializer


class FlightPositionLiveView(StandardAPIView):
    """
    Newest position per aircraft inside ``?bounds=``, as a GeoJSON
    FeatureCollection — one request per map refresh.

    Deduplication happens in Python rather than with ``DISTINCT ON`` so this
    works on sqlite as well as Postgres; the time window and row cap keep that
    honest. On Postgres only, this can become
    ``.order_by("adshex", "-recorded_at").distinct("adshex")``.
    """

    def get(self, request):
        window_minutes = _parse_int(
            request.query_params, "window_minutes",
            default=int(LIVE_WINDOW.total_seconds() // 60), maximum=LIVE_MAX_WINDOW_MINUTES)
        since = timezone.now() - timedelta(minutes=window_minutes)

        qs = _filter_positions(request.query_params, FlightPosition.objects.all())
        qs = qs.filter(recorded_at__gte=since, is_playback=False).order_by("-recorded_at")

        newest = {}
        for position in qs[:LIVE_MAX_ROWS]:
            key = position.adshex or position.callsign or f"pk:{position.pk}"
            if key not in newest:
                newest[key] = position

        features = FlightPositionGeoSerializer(list(newest.values()), many=True).data
        return success_response({
            "type": "FeatureCollection",
            "window_minutes": window_minutes,
            "total": len(features),
            "features": features,
        })


# ---------------------------------------------------------------------------
# Boards
# ---------------------------------------------------------------------------

class AirportBoardEntryListView(BaseListView):
    """Raw board rows. ``/api/airports/{iata}/arrivals/`` is the friendlier view."""

    serializer_class = AirportBoardEntrySerializer

    def get_queryset(self):
        qs = AirportBoardEntry.objects.select_related("airport")
        params = self.request.query_params

        if airport := params.get("airport"):
            qs = qs.filter(airport__iata__iexact=airport)
        if kind := params.get("kind"):
            if kind not in BoardKind.values:
                raise ValidationError({"kind": f"must be one of {', '.join(BoardKind.values)}"})
            qs = qs.filter(kind=kind)
        if flight_number := params.get("flight_number"):
            qs = qs.filter(flight_number__iexact=flight_number)
        if other := params.get("other_airport"):
            qs = qs.filter(other_airport_iata__iexact=other)
        if since := _parse_datetime(params, "since"):
            qs = qs.filter(scheduled_time__gte=since)
        if until := _parse_datetime(params, "until"):
            qs = qs.filter(scheduled_time__lte=until)
        return qs


class AirportBoardEntryDetailView(BaseDetailView):
    queryset = AirportBoardEntry.objects.select_related("airport")
    serializer_class = AirportBoardEntrySerializer


# ---------------------------------------------------------------------------
# Scrape runs and status
# ---------------------------------------------------------------------------

class ScrapeRunListView(BaseListView):
    """``?scraper=`` ``?status=`` ``?source=`` ``?target=`` ``?since=``"""

    serializer_class = ScrapeRunSerializer

    def get_queryset(self):
        qs = ScrapeRun.objects.all()
        params = self.request.query_params

        if scraper := params.get("scraper"):
            qs = qs.filter(scraper=scraper)
        if run_status := params.get("status"):
            if run_status not in ScrapeStatus.values:
                raise ValidationError({"status": f"must be one of {', '.join(ScrapeStatus.values)}"})
            qs = qs.filter(status=run_status)
        if source := params.get("source"):
            qs = qs.filter(source=source)
        if target := params.get("target"):
            qs = qs.filter(target__iexact=target)
        if since := _parse_datetime(params, "since"):
            qs = qs.filter(started_at__gte=since)
        return qs


class ScrapeRunDetailView(BaseDetailView):
    model = ScrapeRun
    serializer_class = ScrapeRunDetailSerializer
    write_serializer_class = ScrapeRunSerializer


class ScrapeRunLatestView(StandardAPIView):
    """The most recent run of each scraper — a one-glance health board."""

    def get(self, request):
        latest_ids = (ScrapeRun.objects.values("scraper")
                      .annotate(latest_id=Max("id"))
                      .values_list("latest_id", flat=True))
        runs = ScrapeRun.objects.filter(id__in=list(latest_ids)).order_by("scraper")
        return success_response(ScrapeRunSerializer(runs, many=True).data)


class StatusView(StandardAPIView):
    """Row counts and scraper health, for a dashboard header or an uptime check."""

    def get(self, request):
        now = timezone.now()
        day_ago = now - timedelta(days=1)

        failing = list(
            ScrapeRun.objects.filter(started_at__gte=day_ago)
            .exclude(status=ScrapeStatus.SUCCESS)
            .values("scraper", "status")
            .annotate(count=Count("id"))
            .order_by("-count")
        )

        return success_response({
            "time": now,
            "counts": {
                "airports": Airport.objects.count(),
                "airlines": Airline.objects.count(),
                "aircraft": Aircraft.objects.count(),
                "flights": Flight.objects.count(),
                "flights_en_route": Flight.objects.filter(state=FlightState.EN_ROUTE).count(),
                "positions": FlightPosition.objects.count(),
                "path_points": FlightPathPoint.objects.count(),
                "board_entries": AirportBoardEntry.objects.count(),
            },
            "positions_last_15m": FlightPosition.objects.filter(
                recorded_at__gte=now - LIVE_WINDOW, is_playback=False).count(),
            "last_position_at": FlightPosition.objects.aggregate(
                latest=Max("recorded_at"))["latest"],
            "scrapers_failing_24h": failing,
        }, status_code=status.HTTP_200_OK)



# ---------------------------------------------------------------------------
# On-demand Live Scrapers
# ---------------------------------------------------------------------------


class BaseLiveScraperView(StandardAPIView):
    """
    Shared execution and error handling for live scrapers.
    """

    def execute_scraper(self, scraper, **kwargs):

        try:
            result = async_to_sync(scraper)(**kwargs)

            return Response(
                {
                    "status": "success",
                    "message": None,
                    "data": result,
                },
                status=status.HTTP_200_OK
            )

        except asyncio.TimeoutError:

            return Response(
                {
                    "status": "error",
                    "message": "Upstream request timed out",
                    "data": None,
                },
                status=status.HTTP_504_GATEWAY_TIMEOUT
            )

        except (aiohttp.ClientError, RuntimeError):

            logger.exception("PlaneFinder upstream error")

            return Response(
                {
                    "status": "error",
                    "message": "PlaneFinder request failed",
                    "data": None,
                },
                status=status.HTTP_502_BAD_GATEWAY
            )

        except Exception:

            logger.exception("Live scraper failed")

            return Response(
                {
                    "status": "error",
                    "message": "Internal scraping error",
                    "data": None,
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )




class LiveFlightsScraperView(BaseLiveScraperView):

    def post(self, request):

        serializer = LiveFlightsRequestSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        response = self.execute_scraper(
            scrape_live_flights,
            bounds=serializer.validated_data["bounds"]
        )

        if response.status_code != status.HTTP_200_OK:
            return response

        try:

            database_stats = save_live_flights(
                response.data["data"]
            )

            response.data["database"] = database_stats

            if database_stats["failed"] > 0:

                response.data["database_status"] = (
                    "partial_success"
                    if database_stats["processed"] > 0
                    else "failed"
                )

            else:
                response.data["database_status"] = "success"

        except Exception:

            logger.exception(
                "Failed to save live flights"
            )

            # Preserve successfully scraped live data even
            # when database ingestion encounters an error.
            response.data["database_status"] = "failed"

            response.data["database"] = {
                "message": "Database ingestion failed"
            }

        return response



class LiveFlightDetailsScraperView(BaseLiveScraperView):

    def post(self, request):

        serializer = LiveFlightDetailsRequestSerializer(
            data=request.data
        )

        serializer.is_valid(raise_exception=True)

        response = self.execute_scraper(
            scrape_flight_details,
            **serializer.validated_data
        )

        if response.status_code == 200:

            data = response.data.get("data")

            if isinstance(data, dict) and data.get("found") is False:

                return Response(
                    {
                        "status": "error",
                        "message": "Flight details not found",
                        "data": None
                    },
                    status=status.HTTP_404_NOT_FOUND
                )

        return response