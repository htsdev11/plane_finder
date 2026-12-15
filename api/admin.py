from django.contrib import admin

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


@admin.register(Airport)
class AirportAdmin(admin.ModelAdmin):
    list_display = ("iata", "icao", "name", "city", "country", "latitude", "longitude")
    search_fields = ("iata", "icao", "name", "city", "country")
    list_filter = ("country", "source")


@admin.register(Airline)
class AirlineAdmin(admin.ModelAdmin):
    list_display = ("icao", "iata", "name", "country")
    search_fields = ("icao", "iata", "name")
    list_filter = ("country", "source")


@admin.register(Aircraft)
class AircraftAdmin(admin.ModelAdmin):
    list_display = ("registration", "adshex", "type_code", "model", "operator_name", "is_blocked")
    search_fields = ("registration", "adshex", "type_code", "model", "operator_name")
    list_filter = ("is_blocked", "source", "manufacturer")
    raw_id_fields = ("operator",)


class FlightScheduleInline(admin.StackedInline):
    model = FlightSchedule
    extra = 0


@admin.register(Flight)
class FlightAdmin(admin.ModelAdmin):
    list_display = ("flight_number", "callsign", "route", "state", "aircraft", "first_seen_at", "last_seen_at")
    search_fields = ("flight_number", "callsign", "planefinder_fid", "radarbox_id", "route")
    list_filter = ("state", "is_cancelled", "source")
    date_hierarchy = "first_seen_at"
    raw_id_fields = ("airline", "aircraft", "departure_airport", "arrival_airport", "diversion_airport")
    inlines = (FlightScheduleInline,)


@admin.register(FlightPosition)
class FlightPositionAdmin(admin.ModelAdmin):
    list_display = ("callsign", "adshex", "registration", "latitude", "longitude",
                    "altitude_ft", "speed_kts", "recorded_at", "source")
    search_fields = ("callsign", "adshex", "registration", "flight_number")
    list_filter = ("source", "is_playback", "is_on_ground")
    date_hierarchy = "recorded_at"
    raw_id_fields = ("flight", "aircraft")


@admin.register(FlightPathPoint)
class FlightPathPointAdmin(admin.ModelAdmin):
    list_display = ("flight", "recorded_at", "latitude", "longitude", "altitude_ft", "speed_kts")
    raw_id_fields = ("flight",)
    date_hierarchy = "recorded_at"


@admin.register(AirportBoardEntry)
class AirportBoardEntryAdmin(admin.ModelAdmin):
    list_display = ("airport", "kind", "flight_number", "other_airport_iata",
                    "scheduled_time", "status_text", "scraped_at")
    search_fields = ("flight_number", "callsign", "airline_name", "other_airport_iata")
    list_filter = ("kind", "airport")
    date_hierarchy = "scraped_at"
    raw_id_fields = ("airport", "flight")


@admin.register(ScrapeRun)
class ScrapeRunAdmin(admin.ModelAdmin):
    list_display = ("scraper", "target", "status", "http_status", "record_count",
                    "started_at", "duration_seconds")
    search_fields = ("scraper", "target", "error")
    list_filter = ("status", "source", "scraper")
    date_hierarchy = "started_at"
