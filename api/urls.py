"""
URL routing for the flight tracker API.

Explicit ``path()`` entries, no router — every view is a plain APIView. The
route names match the old router-generated ones (``airport-list``,
``airport-detail``, …) so ``reverse()`` calls keep working.

``<str:value>`` is the single lookup kwarg every detail view takes, so one base
class can serve IATA codes, ICAO codes and primary keys alike.
"""

from django.urls import path
from rest_framework.authtoken.views import obtain_auth_token

from .views import (
    AircraftDetailView,
    AircraftFlightsView,
    AircraftListView,
    AirlineDetailView,
    AirlineFleetView,
    AirlineListView,
    AirportArrivalsView,
    AirportBoardEntryDetailView,
    AirportBoardEntryListView,
    AirportDeparturesView,
    AirportDetailView,
    AirportListView,
    AirportNearestView,
    FlightDetailView,
    FlightListView,
    FlightPathView,
    FlightPositionDetailView,
    FlightPositionListView,
    FlightPositionLiveView,
    FlightPositionsView,
    FlightTrackView,
    ScrapeRunDetailView,
    ScrapeRunLatestView,
    ScrapeRunListView,
    StatusView,
    LiveFlightsScraperView,
    LiveFlightDetailsScraperView,
)
from .airport_board_views import (
    AirportArrivalSchedule,
    AirportDepartureSchedule,
)

app_name = "api"

urlpatterns = [
    # Authentication — POST username + password, get a token back.
    path("auth/token/", obtain_auth_token, name="obtain-token"),

    path("status/", StatusView.as_view(), name="status"),

    # Airports. Fixed segments come before <str:value> so "nearest" is not
    # mistaken for an IATA code.
    path("airports/", AirportListView.as_view(), name="airport-list"),
    path("airports/nearest/", AirportNearestView.as_view(), name="airport-nearest"),
    path("airports/<str:value>/", AirportDetailView.as_view(), name="airport-detail"),
    path("airports/<str:value>/arrivals/", AirportArrivalsView.as_view(), name="airport-arrivals"),
    path("airports/<str:value>/departures/", AirportDeparturesView.as_view(),
         name="airport-departures"),

    # Airlines
    path("airlines/", AirlineListView.as_view(), name="airline-list"),
    path("airlines/<str:value>/", AirlineDetailView.as_view(), name="airline-detail"),
    path("airlines/<str:value>/fleet/", AirlineFleetView.as_view(), name="airline-fleet"),

    # Aircraft
    path("aircraft/", AircraftListView.as_view(), name="aircraft-list"),
    path("aircraft/<str:value>/", AircraftDetailView.as_view(), name="aircraft-detail"),
    path("aircraft/<str:value>/flights/", AircraftFlightsView.as_view(), name="aircraft-flights"),

    # Flights
    path("flights/", FlightListView.as_view(), name="flight-list"),
    path("flights/<str:value>/", FlightDetailView.as_view(), name="flight-detail"),
    path("flights/<str:value>/positions/", FlightPositionsView.as_view(), name="flight-positions"),
    path("flights/<str:value>/path/", FlightPathView.as_view(), name="flight-path"),
    path("flights/<str:value>/track/", FlightTrackView.as_view(), name="flight-track"),

    # Positions
    path("positions/", FlightPositionListView.as_view(), name="position-list"),
    path("positions/live/", FlightPositionLiveView.as_view(), name="position-live"),
    path("positions/<str:value>/", FlightPositionDetailView.as_view(), name="position-detail"),

    # Airport boards
    path("boards/", AirportBoardEntryListView.as_view(), name="board-list"),
    path("boards/<str:value>/", AirportBoardEntryDetailView.as_view(), name="board-detail"),

    # Scrape bookkeeping
    path("scrape-runs/", ScrapeRunListView.as_view(), name="scraperun-list"),
    path("scrape-runs/latest/", ScrapeRunLatestView.as_view(), name="scraperun-latest"),
    path("scrape-runs/<str:value>/", ScrapeRunDetailView.as_view(), name="scraperun-detail"),

    path("live-flights/",LiveFlightsScraperView.as_view(),name="live-flights"),
    path("live-flight-details/",LiveFlightDetailsScraperView.as_view(),name="live-flight-details"),


    path(
    "airport-arrival-schedule/",
    AirportArrivalSchedule.as_view(),
    name="airport-arrival-schedule",
),

    path(
    "departure_schedule/",
    AirportDepartureSchedule.as_view(),
    name="airport-departure-schedule",
),
]
