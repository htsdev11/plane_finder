# """On-demand flight path request. Requires an independently verified upstream fid."""
# import asyncio
# import time
#
# import aiohttp
# import blackboxprotobuf
#
# from .live_flights import BASE_URL, HEADERS, decode_bytes, save_debug
#
#
# def decode_flight_details(raw: bytes, fid: int, hours: int, debug_dir=None):
#     message, schema = blackboxprotobuf.decode_message(raw)
#     if debug_dir is not None:
#         save_debug(raw, message, schema, debug_dir)
#     # Bounds and flightpath are different protobuf messages. No flightpath
#     # sample/schema has been supplied; do not apply the bounds field mapping.
#     return {
#         'fid': str(fid),
#         'hours': hours,
#         'decoded': decode_bytes(message),
#         'type_definition': decode_bytes(schema),
#     }
#
#
# async def scrape_flight_details(fid: int, hours: int = 12, *, debug_dir=None):
#     if isinstance(fid, bool) or not isinstance(fid, int) or fid <= 0:
#         raise ValueError('A valid positive upstream flight ID is required')
#     if isinstance(hours, bool) or not isinstance(hours, int) or not 1 <= hours <= 24:
#         raise ValueError('Hours must be an integer between 1 and 24')
#     now = int(time.time())
#     start_ts = now - hours * 3600
#     url = f'{BASE_URL}/api/v4/aircraft/live/flightpath/{now}/{start_ts}/{fid}'
#     async with aiohttp.ClientSession(headers=HEADERS, timeout=aiohttp.ClientTimeout(total=30)) as session:
#         async with session.get(url) as response:
#             if response.status != 200:
#                 raise RuntimeError(f'Upstream returned HTTP {response.status}')
#             raw = await response.read()
#     if not raw:
#         raise RuntimeError('Empty response from PlaneFinder')
#     return await asyncio.to_thread(decode_flight_details, raw, fid, hours, debug_dir)


"""Shared flightpath transport. Only use independently verified provider FIDs."""
import asyncio
import re
import time
from pathlib import Path
import aiohttp

BASE_URL = 'https://data-live-cloud.planefinder.net'
HEADERS = {'Accept': '*/*'}
EMPTY = {'1': 1, '2': {'1': 0}}

def decode_bytes(obj):
    if isinstance(obj, bytes):
        try:
            return obj.decode('utf-8')
        except UnicodeDecodeError:
            return {'bytes_hex': obj.hex()}
    if isinstance(obj, dict):
        return {str(k): decode_bytes(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [decode_bytes(v) for v in obj]
    return obj

def validate(fid, hours):
    if isinstance(fid, bool) or not isinstance(fid, (str, int)) or not re.fullmatch(r'[1-9][0-9]*', str(fid)):
        raise ValueError('An independently verified positive numeric provider FID is required')
    if type(hours) is not int or not 1 <= hours <= 24:
        raise ValueError('Hours must be an integer from 1 to 24')
    return str(fid)

def decode_raw(raw):
    import blackboxprotobuf
    if not raw:
        raise ValueError('Empty protobuf response')
    message, schema = blackboxprotobuf.decode_message(raw)
    if not isinstance(message, dict) or not message:
        raise ValueError('Invalid decoded protobuf')
    return decode_bytes(message), decode_bytes(schema)

async def fetch_details(fid, hours=12, session=None):
    fid = validate(fid, hours)
    now = int(time.time())
    url = f'{BASE_URL}/api/v4/aircraft/live/flightpath/{now}/{now-hours*3600}/{fid}'
    timeout = aiohttp.ClientTimeout(total=20, connect=5, sock_read=15)
    own = session is None
    session = session or aiohttp.ClientSession()
    try:
        async with session.get(url, headers=HEADERS, timeout=timeout, allow_redirects=False) as response:
            if response.status != 200:
                raise RuntimeError(f'PlaneFinder upstream returned HTTP {response.status}')
            raw = await response.read()
    finally:
        if own:
            await session.close()
    decoded, schema = await asyncio.to_thread(decode_raw, raw)
    return {'fid': fid, 'hours': hours, 'decoded': decoded, 'type_definition': schema,
            'coverage': 'unverified_protobuf', 'request_start': now-hours*3600,
            'request_end': now, 'found': False if decoded == EMPTY else None}

async def scrape_flight_details(fid, hours=12):
    return await fetch_details(fid, hours)

def main():
    import argparse
    import json
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('fid', nargs='?')
    ap.add_argument('--hours', type=int, default=12)
    ap.add_argument('--input-file', help='Explicit offline raw protobuf file')
    ap.add_argument('--output', '-o')
    args = ap.parse_args()
    try:
        if args.input_file:
            decoded, schema = decode_raw(Path(args.input_file).read_bytes())
            result = {'historical': True, 'coverage': 'unverified_protobuf', 'decoded': decoded, 'type_definition': schema}
        else:
            result = asyncio.run(scrape_flight_details(args.fid, args.hours))
        output = json.dumps(result, indent=2, allow_nan=False)
        if args.output:
            Path(args.output).write_text(output, encoding='utf-8')
        else:
            print(output)
    except Exception as exc:
        ap.exit(1, f'[ERROR] {exc}\n')

if __name__ == '__main__':
    main()
