"""
Data model for the flight tracker.

Every model here is shaped by what the scrapers in ``logger_updated_scrapers``
actually return, so ingesting a scrape is a field-for-field mapping:

    planefinder_airports_list.py      -> Airport
    planefinder_airport_details.py    -> Airport (+ raw payload on ScrapeRun)
    planefinder_airline_schedule.py   -> Airline, Flight
    planefinder_arrivals.py           -> AirportBoardEntry (kind=ARRIVAL)
    planefinder_departures.py         -> AirportBoardEntry (kind=DEPARTURE)
    planefinder_aircraft_live_data.py -> Aircraft, Flight, FlightSchedule, FlightPosition
    planefinder_live_flights.py       -> FlightPosition (+ Aircraft upsert)
    planefinder_flight_search.py      -> Aircraft (registration/adshex/type)
    planefinder_flight_path.py        -> Flight ("info"), FlightPathPoint ("route")
    radarbox_live_flights.py          -> FlightPosition (source=RADARBOX)
    radarbox_past_flights.py          -> FlightPosition (historical, is_playback=True)

Conventions
-----------
* Upstream ids are stored on the model that owns them (``Aircraft.adshex``,
  ``Flight.planefinder_fid``) and are what the ingest layer upserts on.
* Timestamps from upstream arrive as unix seconds or loose strings; they are
  normalised to aware ``DateTimeField``s at ingest. ``*_raw`` JSON fields keep
  the untouched payload so nothing is lost when upstream adds fields.
* Nothing here is required by the scrapers themselves — every upstream field is
  nullable, because PlaneFinder/RadarBox omit fields freely.
"""

from django.db import models
from django.utils import timezone


# ---------------------------------------------------------------------------
# Choices
# ---------------------------------------------------------------------------

class DataSource(models.TextChoices):
    PLANEFINDER = "planefinder", "PlaneFinder"
    PLANEFINDER_CDN = "planefinder_cdn", "PlaneFinder CDN"
    RADARBOX = "radarbox", "RadarBox"
    MANUAL = "manual", "Manual"


class BoardKind(models.TextChoices):
    ARRIVAL = "arrival", "Arrival"
    DEPARTURE = "departure", "Departure"


class FlightState(models.TextChoices):
    SCHEDULED = "scheduled", "Scheduled"
    EN_ROUTE = "en_route", "En route"
    LANDED = "landed", "Landed"
    DIVERTED = "diverted", "Diverted"
    CANCELLED = "cancelled", "Cancelled"
    UNKNOWN = "unknown", "Unknown"


class ScrapeStatus(models.TextChoices):
    RUNNING = "running", "Running"
    SUCCESS = "success", "Success"
    FAILED = "failed", "Failed"
    BLOCKED = "blocked", "Blocked (Cloudflare / auth)"


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------

class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------

class Airport(TimeStampedModel):
    """
    One airport.

    Bulk-loaded from ``planefinder_airports_list.scrape()`` and enriched by
    ``planefinder_airport_details.scrape(IATA)``. The ``aporg*`` / ``apdst*``
    fields in ``planefinder_flight_path`` map here too (ic=ICAO, ia=IATA,
    na=name, ci=city, la/lo=position, tzns/tznl=timezone).
    """

    iata = models.CharField(max_length=3, unique=True, db_index=True)
    icao = models.CharField(max_length=4, blank=True, db_index=True)
    name = models.CharField(max_length=255, blank=True)
    city = models.CharField(max_length=128, blank=True)
    country = models.CharField(max_length=128, blank=True)
    country_code = models.CharField(max_length=2, blank=True)

    latitude = models.FloatField(null=True, blank=True)
    longitude = models.FloatField(null=True, blank=True)
    elevation_ft = models.IntegerField(null=True, blank=True)

    timezone_name = models.CharField(max_length=64, blank=True, help_text="e.g. America/New_York")
    timezone_short = models.CharField(max_length=16, blank=True, help_text="e.g. EST")
    timezone_offset_seconds = models.IntegerField(null=True, blank=True)

    source = models.CharField(max_length=20, choices=DataSource.choices, default=DataSource.PLANEFINDER)
    details_raw = models.JSONField(null=True, blank=True, help_text="Raw airport_details payload")
    details_fetched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("iata",)
        indexes = [models.Index(fields=("latitude", "longitude"))]

    def __str__(self):
        return f"{self.iata} — {self.name}" if self.name else self.iata


class Airline(TimeStampedModel):
    """
    Operator. ICAO is the natural key because that is what PlaneFinder uses
    (``alic``, ``operatorICAO``, ``airline_icao``); IATA is often missing.
    """

    icao = models.CharField(max_length=4, unique=True, db_index=True)
    iata = models.CharField(max_length=3, blank=True, db_index=True)
    name = models.CharField(max_length=255, blank=True)
    country = models.CharField(max_length=128, blank=True)

    source = models.CharField(max_length=20, choices=DataSource.choices, default=DataSource.PLANEFINDER)

    class Meta:
        ordering = ("icao",)

    def __str__(self):
        return self.name or self.icao


class Aircraft(TimeStampedModel):
    """
    A physical airframe, keyed on its ADS-B hex (``adshex`` / ``ms``).

    Fields mirror ``planefinder_aircraft_live_data.parse()["aircraft"]``;
    ``planefinder_flight_search`` fills registration / adshex / type_code / model.
    """

    adshex = models.CharField(max_length=6, unique=True, db_index=True, help_text="ADS-B hex, lowercase")
    registration = models.CharField(max_length=16, blank=True, db_index=True)

    manufacturer = models.CharField(max_length=128, blank=True)
    model = models.CharField(max_length=128, blank=True)
    series = models.CharField(max_length=64, blank=True)
    type_name = models.CharField(max_length=128, blank=True, help_text="aircraft.type")
    type_code = models.CharField(max_length=8, blank=True, db_index=True, help_text="ICAO type, e.g. B77W")

    construction_number = models.CharField(max_length=64, blank=True)
    line_number = models.CharField(max_length=64, blank=True)

    engine_count = models.PositiveSmallIntegerField(null=True, blank=True)
    engine_type = models.CharField(max_length=64, blank=True)
    engine_description = models.CharField(max_length=255, blank=True)

    operator = models.ForeignKey(
        Airline, null=True, blank=True, on_delete=models.SET_NULL, related_name="aircraft")
    operator_name = models.CharField(max_length=255, blank=True, help_text="As reported, even if operator is unresolved")

    registered_date = models.DateField(null=True, blank=True)
    first_flight_date = models.DateField(null=True, blank=True)
    delivered_date = models.DateField(null=True, blank=True)

    is_blocked = models.BooleanField(default=False, help_text="PlaneFinder 'bl' / hideBlockedInfo")
    source = models.CharField(max_length=20, choices=DataSource.choices, default=DataSource.PLANEFINDER)

    class Meta:
        ordering = ("registration", "adshex")
        verbose_name_plural = "aircraft"

    def __str__(self):
        return self.registration or self.adshex


# ---------------------------------------------------------------------------
# Flights
# ---------------------------------------------------------------------------

class Flight(TimeStampedModel):
    """
    One operated flight leg.

    Built from ``planefinder_airline_schedule`` (flight list),
    ``planefinder_aircraft_live_data`` (flight + status) and
    ``planefinder_flight_path`` ("info": cs, acr, aporgia, apdstia, duration,
    distance, deps/depe/depa, arre/schearre).
    """

    planefinder_fid = models.CharField(
        max_length=32, blank=True, null=True, unique=True, db_index=True,
        help_text="PlaneFinder flight id (fid) — the id flight_path/flight_search take")
    radarbox_id = models.CharField(max_length=32, blank=True, null=True, db_index=True)

    flight_number = models.CharField(max_length=16, blank=True, db_index=True, help_text="e.g. AF35")
    callsign = models.CharField(max_length=16, blank=True, db_index=True, help_text="e.g. AFR35T")

    airline = models.ForeignKey(
        Airline, null=True, blank=True, on_delete=models.SET_NULL, related_name="flights")
    aircraft = models.ForeignKey(
        Aircraft, null=True, blank=True, on_delete=models.SET_NULL, related_name="flights")

    departure_airport = models.ForeignKey(
        Airport, null=True, blank=True, on_delete=models.SET_NULL, related_name="departing_flights")
    arrival_airport = models.ForeignKey(
        Airport, null=True, blank=True, on_delete=models.SET_NULL, related_name="arriving_flights")
    diversion_airport = models.ForeignKey(
        Airport, null=True, blank=True, on_delete=models.SET_NULL, related_name="diverted_flights")

    route = models.CharField(max_length=32, blank=True, help_text="e.g. 'CDG-JFK'")
    service_type = models.CharField(max_length=32, blank=True)
    days_of_operation = models.CharField(max_length=16, blank=True, help_text="e.g. '1234567'")
    codeshares = models.JSONField(default=list, blank=True)
    passenger_classes = models.JSONField(default=list, blank=True)
    seats = models.PositiveIntegerField(null=True, blank=True)

    state = models.CharField(
        max_length=16, choices=FlightState.choices, default=FlightState.UNKNOWN, db_index=True)
    is_cancelled = models.BooleanField(default=False)

    distance_km = models.FloatField(null=True, blank=True)
    duration_minutes = models.IntegerField(null=True, blank=True)

    first_seen_at = models.DateTimeField(default=timezone.now, db_index=True)
    last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True)

    source = models.CharField(max_length=20, choices=DataSource.choices, default=DataSource.PLANEFINDER)
    info_raw = models.JSONField(null=True, blank=True, help_text="Raw flight_path 'info' / search-api item")

    class Meta:
        ordering = ("-first_seen_at",)
        indexes = [
            models.Index(fields=("flight_number", "first_seen_at")),
            models.Index(fields=("departure_airport", "arrival_airport")),
        ]

    def __str__(self):
        label = self.flight_number or self.callsign or self.planefinder_fid or f"flight {self.pk}"
        return f"{label} {self.route}".strip()


class FlightSchedule(TimeStampedModel):
    """
    Scheduled / estimated / actual times for a flight — the ``status`` block of
    ``planefinder_aircraft_live_data`` (``departureTime*``, ``arrivalTime*``,
    terminals, gates, baggage claim, delay status codes).
    """

    flight = models.OneToOneField(Flight, on_delete=models.CASCADE, related_name="schedule")

    departure_scheduled = models.DateTimeField(null=True, blank=True)
    departure_estimated = models.DateTimeField(null=True, blank=True)
    departure_actual = models.DateTimeField(null=True, blank=True)
    departure_best = models.DateTimeField(null=True, blank=True, db_index=True)
    departure_terminal = models.CharField(max_length=16, blank=True)
    departure_gate = models.CharField(max_length=16, blank=True)
    departure_delay_status = models.CharField(max_length=16, blank=True)

    arrival_scheduled = models.DateTimeField(null=True, blank=True)
    arrival_estimated = models.DateTimeField(null=True, blank=True)
    arrival_actual = models.DateTimeField(null=True, blank=True)
    arrival_best = models.DateTimeField(null=True, blank=True, db_index=True)
    arrival_terminal = models.CharField(max_length=16, blank=True)
    arrival_gate = models.CharField(max_length=16, blank=True)
    arrival_baggage_claim = models.CharField(max_length=16, blank=True)
    arrival_delay_status = models.CharField(max_length=16, blank=True)

    upstream_updated_at = models.DateTimeField(null=True, blank=True, help_text="status.lastUpdateTime")

    def __str__(self):
        return f"schedule for {self.flight}"

    @property
    def departure_delay_minutes(self):
        if self.departure_best and self.departure_scheduled:
            return round((self.departure_best - self.departure_scheduled).total_seconds() / 60)
        return None

    @property
    def arrival_delay_minutes(self):
        if self.arrival_best and self.arrival_scheduled:
            return round((self.arrival_best - self.arrival_scheduled).total_seconds() / 60)
        return None


# ---------------------------------------------------------------------------
# Live / historical positions
# ---------------------------------------------------------------------------

class FlightPosition(TimeStampedModel):
    """
    One telemetry sample — the append-only time series behind the live map.

    Written by ``planefinder_live_flights`` (bounding-box sweeps),
    ``planefinder_aircraft_live_data`` ("telemetry"), ``radarbox_live_flights``
    and ``radarbox_past_flights`` (``is_playback=True``).

    Flight/aircraft links are nullable on purpose: a bounds sweep often has only
    a callsign and a hex, so rows land first and are stitched up later.
    """

    flight = models.ForeignKey(
        Flight, null=True, blank=True, on_delete=models.CASCADE, related_name="positions")
    aircraft = models.ForeignKey(
        Aircraft, null=True, blank=True, on_delete=models.SET_NULL, related_name="positions")

    callsign = models.CharField(max_length=16, blank=True, db_index=True)
    flight_number = models.CharField(max_length=16, blank=True)
    registration = models.CharField(max_length=16, blank=True)
    adshex = models.CharField(max_length=6, blank=True, db_index=True)
    aircraft_type = models.CharField(max_length=16, blank=True)
    airline_icao = models.CharField(max_length=4, blank=True)
    route = models.CharField(max_length=32, blank=True)

    latitude = models.FloatField()
    longitude = models.FloatField()
    altitude_ft = models.IntegerField(null=True, blank=True)
    heading = models.FloatField(null=True, blank=True)
    speed_kts = models.FloatField(null=True, blank=True)
    vertical_rate_fpm = models.IntegerField(null=True, blank=True)
    squawk = models.CharField(max_length=8, blank=True)
    is_on_ground = models.BooleanField(null=True, blank=True)

    recorded_at = models.DateTimeField(db_index=True, help_text="Upstream timestamp, not ingest time")
    is_playback = models.BooleanField(default=False, help_text="From radarbox /past rather than a live feed")

    source = models.CharField(max_length=20, choices=DataSource.choices, default=DataSource.PLANEFINDER)
    fields_raw = models.JSONField(null=True, blank=True, help_text="Decoded protobuf 'fields' / raw JSON row")

    class Meta:
        ordering = ("-recorded_at",)
        indexes = [
            models.Index(fields=("adshex", "-recorded_at")),
            models.Index(fields=("flight", "-recorded_at")),
            models.Index(fields=("latitude", "longitude", "-recorded_at")),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("adshex", "recorded_at", "source"),
                condition=models.Q(adshex__gt=""),
                name="uniq_position_per_aircraft_sample",
            ),
        ]

    def __str__(self):
        who = self.callsign or self.registration or self.adshex or "unknown"
        return f"{who} @ {self.latitude:.3f},{self.longitude:.3f} ({self.recorded_at:%Y-%m-%d %H:%M})"


class FlightPathPoint(models.Model):
    """
    A point of a flown track — ``planefinder_flight_path.parse_route()["pos"]``,
    which is ``{unix_ts: [lat, lon, altitude, speed, extra]}``.

    Kept apart from FlightPosition: this is the replayable path of one known
    flight, fetched in one shot and keyed by flight + timestamp, while
    FlightPosition is the live firehose.
    """

    flight = models.ForeignKey(Flight, on_delete=models.CASCADE, related_name="path_points")

    # Upstream keys each point by seconds since the start of the path, not by a
    # timestamp. That offset is stable across refetches while the absolute time
    # has to be reconstructed, so it — not recorded_at — is what identifies a
    # point and keeps a re-scrape from duplicating the whole track.
    offset_seconds = models.PositiveIntegerField(null=True, blank=True)
    recorded_at = models.DateTimeField()

    latitude = models.FloatField()
    longitude = models.FloatField()
    altitude_ft = models.IntegerField(null=True, blank=True)
    speed_kts = models.FloatField(null=True, blank=True)
    extra = models.CharField(max_length=32, blank=True, help_text="5th element of the upstream tuple")

    class Meta:
        ordering = ("flight", "recorded_at")
        constraints = [
            models.UniqueConstraint(fields=("flight", "recorded_at"), name="uniq_path_point"),
            models.UniqueConstraint(
                fields=("flight", "offset_seconds"),
                condition=models.Q(offset_seconds__isnull=False),
                name="uniq_path_point_offset"),
        ]

    def __str__(self):
        return f"{self.flight_id} @ {self.recorded_at:%H:%M:%S}"


# ---------------------------------------------------------------------------
# Airport boards
# ---------------------------------------------------------------------------

class AirportBoardEntry(TimeStampedModel):
    """
    One row of an airport arrivals/departures board, from
    ``planefinder_arrivals`` / ``planefinder_departures``
    (``payload.arrivals`` / ``payload.departures``).

    The board is a snapshot, so the upstream row is kept in ``payload`` and the
    columns the UI sorts and filters on are denormalised out of it.
    """

    airport = models.ForeignKey(Airport, on_delete=models.CASCADE, related_name="board_entries")
    kind = models.CharField(max_length=10, choices=BoardKind.choices, db_index=True)

    flight = models.ForeignKey(
        Flight, null=True, blank=True, on_delete=models.SET_NULL, related_name="board_entries")

    flight_number = models.CharField(max_length=16, blank=True, db_index=True)
    callsign = models.CharField(max_length=16, blank=True)
    airline_name = models.CharField(max_length=255, blank=True)
    other_airport_iata = models.CharField(
        max_length=3, blank=True, help_text="Origin for arrivals, destination for departures")

    scheduled_time = models.DateTimeField(null=True, blank=True, db_index=True)
    estimated_time = models.DateTimeField(null=True, blank=True)
    actual_time = models.DateTimeField(null=True, blank=True)
    terminal = models.CharField(max_length=16, blank=True)
    gate = models.CharField(max_length=16, blank=True)
    status_text = models.CharField(max_length=64, blank=True)

    aircraft_type = models.CharField(max_length=16, blank=True)
    registration = models.CharField(max_length=16, blank=True)

    scraped_at = models.DateTimeField(default=timezone.now, db_index=True)
    payload = models.JSONField(null=True, blank=True, help_text="Untouched upstream board row")

    class Meta:
        ordering = ("-scraped_at", "scheduled_time")
        verbose_name_plural = "airport board entries"
        indexes = [
            models.Index(fields=("airport", "kind", "-scraped_at")),
            models.Index(fields=("airport", "kind", "scheduled_time")),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=("airport", "kind", "flight_number", "scheduled_time"),
                name="uniq_board_entry",
            ),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} {self.flight_number} @ {self.airport_id}"


# ---------------------------------------------------------------------------
# Scrape bookkeeping
# ---------------------------------------------------------------------------

class ScrapeRun(models.Model):
    """
    One invocation of one scraper.

    Worth storing because these sources fail in specific, recurring ways —
    Cloudflare 403s on the browser scrapers, HTTP 401 on RadarBox — and the
    only way to tell "no flights" from "we were blocked" is this table.
    """

    scraper = models.CharField(max_length=64, db_index=True, help_text="Module name, e.g. planefinder_arrivals")
    source = models.CharField(max_length=20, choices=DataSource.choices)
    target = models.CharField(max_length=255, blank=True, help_text="IATA code, bounds, fid — whatever it was called with")

    status = models.CharField(max_length=10, choices=ScrapeStatus.choices, default=ScrapeStatus.RUNNING, db_index=True)
    http_status = models.PositiveSmallIntegerField(null=True, blank=True)
    record_count = models.IntegerField(null=True, blank=True)

    started_at = models.DateTimeField(default=timezone.now, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    error = models.TextField(blank=True, help_text="ScraperError message / traceback")
    payload = models.JSONField(null=True, blank=True, help_text="Raw result, for replay and debugging")

    class Meta:
        ordering = ("-started_at",)
        indexes = [models.Index(fields=("scraper", "-started_at"))]

    def __str__(self):
        return f"{self.scraper}({self.target}) {self.status}"

    @property
    def duration_seconds(self):
        if self.finished_at:
            return (self.finished_at - self.started_at).total_seconds()
        return None
