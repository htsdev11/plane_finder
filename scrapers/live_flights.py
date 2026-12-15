#
# import aiohttp
# import asyncio
# import blackboxprotobuf
# import struct
# import time
# import json
# import argparse
#
#
# BASE_URL = "https://data-live-cloud.planefinder.net"
#
# HEADERS = {
#     "origin": "https://planefinder.net",
#     "referer": "https://planefinder.net/",
#     "user-agent": (
#         "Mozilla/5.0 (X11; Linux x86_64) "
#         "AppleWebKit/537.36 (KHTML, like Gecko) "
#         "Chrome/144.0.0.0 Safari/537.36"
#     ),
#     "accept": "*/*",
#     "accept-language": "en-US,en;q=0.9",
# }
#
#
# def _to_int(val):
#     if val is None or val == "":
#         return None
#
#     try:
#         return int(val)
#     except (ValueError, TypeError, OverflowError):
#         return None
#
#
# def parse_double(val):
#     if isinstance(val, int) and val > 4000000000000000000:
#         try:
#             return struct.unpack("d", struct.pack("Q", val))[0]
#         except (ValueError, OverflowError, struct.error):
#             pass
#
#     return val
#
#
# def decode_bytes(obj):
#     if isinstance(obj, bytes):
#         return obj.decode("utf-8", errors="ignore")
#
#     if isinstance(obj, dict):
#         return {
#             str(k): decode_bytes(v)
#             for k, v in obj.items()
#         }
#
#     if isinstance(obj, list):
#         return [decode_bytes(i) for i in obj]
#
#     return obj
#
#
# def decode_protobuf(raw: bytes):
#
#     message, _ = blackboxprotobuf.decode_message(raw)
#
#     aircraft_entries = []
#
#     if isinstance(message, dict):
#
#         section = message.get(b"2") or message.get("2", {})
#
#         if isinstance(section, dict):
#
#             raw_entries = (
#                 section.get(b"1")
#                 or section.get("1", [])
#             )
#
#             if not isinstance(raw_entries, list):
#                 raw_entries = [raw_entries]
#
#             aircraft_entries = [
#                 decode_bytes(entry)
#                 for entry in raw_entries
#             ]
#
#     flights = {}
#
#     for index, entry in enumerate(aircraft_entries):
#
#         if not isinstance(entry, dict):
#             continue
#
#         def get_val(key):
#             val = entry.get(str(key))
#
#             if val is None:
#                 val = entry.get(key)
#
#             if val is None:
#                 val = entry.get(str(key).encode())
#
#             return val
#
#         def get_bool(key):
#             val = get_val(key)
#
#             if isinstance(val, str):
#                 return val.lower() in ("true", "1", "yes")
#
#             return bool(val)
#
#         # Use available flight identifier fields.
#         # Replace with the actual wrapper/map key if identified.
#         flight_id = (
#             get_val(15)
#             or get_val(1)
#             or str(index)
#         )
#
#         row = [
#             get_val(1),
#             parse_double(get_val(2)),
#             parse_double(get_val(3)),
#             _to_int(get_val(4)),
#             _to_int(get_val(5)),
#             get_val(6),
#             _to_int(get_val(7)),
#             _to_int(get_val(8)),
#             get_val(9),
#             get_val(10),
#             get_val(11),
#             get_val(12),
#             get_val(13),
#             _to_int(get_val(14)),
#             get_val(15),
#             get_val(16),
#             get_bool(17),
#             get_val(18),
#             get_val(19),
#             get_val(20),
#             _to_int(get_val(21)),
#             get_val(22),
#             get_val(23),
#             get_val(24),
#             get_val(25),
#             parse_double(get_val(26)),
#             get_val(27),
#             get_val(28),
#             get_val(29),
#             get_val(30),
#             get_val(31),
#             get_val(32),
#             get_val(33),
#             get_val(34),
#             get_val(35),
#             _to_int(get_val(36)),
#             _to_int(get_val(37)),
#             get_val(38),
#         ]
#
#         flights[str(flight_id)] = row
#
#     return flights
#
#
#
# def format_flights_response(flights: dict) -> dict:
#
#     field_names = [
#         "adshex",          # 0
#         "latitude",        # 1
#         "longitude",       # 2
#         "field_3",         # 3
#         "field_4",         # 4
#         "altitude_ft",     # 5
#         "heading",         # 6
#         "speed_kts",       # 7
#         "timestamp",       # 8
#         "field_9",         # 9
#         "field_10",        # 10
#         "route",           # 11
#         "registration",    # 12
#         "field_13",        # 13
#         "airline_icao",    # 14
#         "field_15",        # 15
#         "field_16",        # 16
#         "field_17",        # 17
#         "field_18",        # 18
#         "field_19",        # 19
#         "field_20",        # 20
#         "field_21",        # 21
#         "field_22",        # 22
#         "field_23",        # 23
#         "field_24",        # 24
#         "field_25",        # 25
#         "field_26",        # 26
#         "field_27",        # 27
#         "field_28",        # 28
#         "field_29",        # 29
#         "field_30",        # 30
#         "field_31",        # 31
#         "field_32",        # 32
#         "field_33",        # 33
#         "field_34",        # 34
#         "field_35",        # 35
#         "field_36",        # 36
#         "field_37",        # 37
#     ]
#
#     flight_list = []
#
#     for tracking_key, row in flights.items():
#
#         if not isinstance(row, list):
#             continue
#
#         flight = {
#             "tracking_key": tracking_key,
#             **dict(zip(field_names, row))
#         }
#
#         route = flight.get("route")
#
#         flight["departure_iata"] = None
#         flight["arrival_iata"] = None
#
#         if isinstance(route, str) and "-" in route:
#             departure, arrival = route.split("-", 1)
#
#             flight["departure_iata"] = departure
#             flight["arrival_iata"] = arrival
#
#         # Remove null values.
#         flight = {
#             key: value
#             for key, value in flight.items()
#             if value is not None
#         }
#
#         flight_list.append(flight)
#
#     return {
#         "total": len(flight_list),
#         "visible": len(flight_list),
#         "ignore": 0,
#         "flights": flight_list
#     }
#
#
#
# async def scrape_live_flights(bounds: str):
#
#     if not bounds:
#         raise ValueError("Geographic bounds are required")
#
#     timestamp = int(time.time())
#
#     url = (
#         f"{BASE_URL}/api/v4/aircraft/live/"
#         f"bounds/{bounds}/{timestamp}"
#     )
#
#     timeout = aiohttp.ClientTimeout(total=30)
#
#     async with aiohttp.ClientSession(
#         headers=HEADERS,
#         timeout=timeout
#     ) as session:
#
#         async with session.get(url) as response:
#
#             if response.status != 200:
#                 raise RuntimeError(
#                     f"Upstream returned HTTP {response.status}"
#                 )
#
#             raw_bytes = await response.read()
#
#     if not raw_bytes:
#         raise RuntimeError("Empty response from PlaneFinder")
#
#     flights = await asyncio.to_thread(
#         decode_protobuf,
#         raw_bytes
#     )
#
#     return format_flights_response(flights)
#
#
# async def main():
#
#     parser = argparse.ArgumentParser()
#
#     parser.add_argument(
#         "--bounds",
#         required=True,
#         help="PlaneFinder geographic bounds"
#     )
#
#     parser.add_argument(
#         "-o",
#         "--output",
#         default="live_flights.json"
#     )
#
#     args = parser.parse_args()
#
#     print("Fetching live aircraft...")
#
#     flights = await scrape_live_flights(args.bounds)
#
#     with open(args.output, "w", encoding="utf-8") as file:
#         json.dump(flights, file, indent=4, ensure_ascii=False)
#
#     print(f"Successfully saved {args.output}")
#     print(json.dumps(flights[-3:], indent=4))
#
#
# if __name__ == "__main__":
#     asyncio.run(main())

"""On-demand PlaneFinder live feed. Call await scrape_live_flights(bounds)."""
import asyncio
import json
import math
import struct
import time
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import aiohttp
import blackboxprotobuf

BASE_URL = 'https://data-live-cloud.planefinder.net'
HEADERS = {
    "origin": "https://planefinder.net",
    "referer": "https://planefinder.net/",
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/144.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
}
FIELD_NAMES = {1:'adshex', 2:'latitude', 3:'longitude', 4:'callsign', 5:'flight_number', 6:'altitude_ft', 7:'heading', 8:'speed_kts', 9:'timestamp', 10:'field_10', 11:'squawk', 12:'route', 13:'registration', 14:'aircraft_type', 15:'airline_icao', 16:'field_16', 17:'field_17'}


# Explicit types prevent text fields from being inferred as nested messages.
LIVE_FLIGHTS_PROTOBUF_SCHEMA = {'1': {'type': 'int', 'name': ''},
 '2': {'type': 'message',
       'message_typedef': {'1': {'type': 'message',
                                 'message_typedef': {'1': {'type': 'bytes', 'name': ''},
                                                     '2': {'type': 'fixed64', 'name': ''},
                                                     '3': {'type': 'fixed64', 'name': ''},
                                                     '4': {'type': 'bytes', 'name': ''},
                                                     '5': {'type': 'bytes', 'name': ''},
                                                     '6': {'type': 'int', 'name': ''},
                                                     '7': {'type': 'int', 'name': ''},
                                                     '8': {'type': 'int', 'name': ''},
                                                     '9': {'type': 'int', 'name': ''},
                                                     '10': {'type': 'int', 'name': ''},
                                                     '11': {'type': 'bytes', 'name': ''},
                                                     '12': {'type': 'bytes', 'name': ''},
                                                     '13': {'type': 'bytes', 'name': ''},
                                                     '14': {'type': 'bytes', 'name': ''},
                                                     '15': {'type': 'bytes', 'name': ''},
                                                     '16': {'type': 'bytes', 'name': ''},
                                                     '17': {'type': 'int', 'name': ''}},
                                 'name': ''}},
       'name': ''}}

def decode_bytes(obj):
    if isinstance(obj, (bytes, bytearray)):
        try:
            return obj.decode('utf-8')
        except UnicodeDecodeError:
            return {'bytes_hex': obj.hex()}
    if isinstance(obj, dict):
        return {(k.decode('utf-8', errors='replace') if isinstance(k, bytes) else str(k)): decode_bytes(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [decode_bytes(v) for v in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


def parse_double(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, int):
            value = struct.unpack('<d', struct.pack('<Q', value & 0xffffffffffffffff))[0]
        else:
            value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError, OverflowError, struct.error):
        return None


def save_debug(raw, message, schema, debug_dir):
    folder = Path(debug_dir) / uuid4().hex
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'raw_protobuf.bin').write_bytes(raw)
    for name, value in [('raw_protobuf.json', message), ('protobuf_schema.json', schema)]:
        (folder / name).write_text(json.dumps(decode_bytes(value), indent=2, ensure_ascii=False, allow_nan=False), encoding='utf-8')


def format_flights_response(message):
    decoded = decode_bytes(message)
    section = decoded.get('2') if isinstance(decoded, dict) else None
    if not isinstance(section, dict):
        raise ValueError('Aircraft section not found in protobuf response')
    entries = section.get('1', [])
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        raise ValueError('Unexpected aircraft records')
    flights = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        lat, lon = parse_double(entry.get('2')), parse_double(entry.get('3'))
        if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            continue
        flight = {FIELD_NAMES.get(int(k), f'protobuf_{k}') if k.isdigit() else f'protobuf_{k}': v for k,v in entry.items()}
        hex_code = flight.get('adshex')
        hex_code = hex_code.upper().strip() if isinstance(hex_code, str) else None
        flight.update(fid=None, tracking_key=hex_code or f'unknown_{index}', adshex=hex_code, latitude=lat, longitude=lon)
        # The captured bounds feed has no verified flight ID. Never substitute an airline code or hex.
        ts = flight.get('timestamp')
        if isinstance(ts, int):
            try:
                flight['recorded_at'] = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
            except (ValueError, OverflowError, OSError):
                pass
        route = flight.get('route')
        if isinstance(route, str) and '-' in route:
            flight['departure_iata'], flight['arrival_iata'] = route.split('-', 1)
        flights.append(flight)
    return {'total': len(entries), 'visible': len(flights), 'ignore': len(entries)-len(flights), 'flights': flights}


def decode_protobuf(raw: bytes, debug_dir=None):
    message, schema = blackboxprotobuf.decode_message(raw, deepcopy(LIVE_FLIGHTS_PROTOBUF_SCHEMA))
    if debug_dir is not None:
        save_debug(raw, message, schema, debug_dir)
    return format_flights_response(message)



async def scrape_live_flights(
    bounds: str,
    *,
    debug_dir=None
):

    if not isinstance(bounds, str) or not bounds.strip():
        raise ValueError("Geographic bounds are required")

    bounds = bounds.strip()

    timestamp = int(time.time())

    url = (
        f"{BASE_URL}/api/v4/aircraft/live/"
        f"bounds/{bounds}/{timestamp}"
    )

    timeout = aiohttp.ClientTimeout(total=30)

    async with aiohttp.ClientSession(
        timeout=timeout
    ) as session:

        async with session.get(
            url,
            headers=HEADERS
        ) as response:

            print("Request URL:", url)
            print("Response Status:", response.status)

            if response.status == 403:
                raise RuntimeError(
                    "PlaneFinder denied access (HTTP 403)"
                )

            if response.status == 429:
                retry_after = response.headers.get(
                    "Retry-After", "5"
                )

                raise RuntimeError(
                    f"PlaneFinder rate limit reached. "
                    f"Retry-After: {retry_after}"
                )

            if response.status != 200:

                body = await response.content.read(1000)

                print(
                    "Upstream Error:",
                    body.decode("utf-8", errors="replace")
                )

                raise RuntimeError(
                    f"Upstream returned HTTP {response.status}"
                )

            raw_bytes = await response.read()

    if not raw_bytes:
        raise RuntimeError(
            "Empty response from PlaneFinder"
        )

    return await asyncio.to_thread(
        decode_protobuf,
        raw_bytes,
        debug_dir
    )

