# """
# Shared helpers for the standalone scrapers.
#
# Nothing here depends on Django or Redis — every scraper in this folder can be
# run on its own from the command line or imported into any Python project.
# """
#
# import argparse
# import json
# import logging
# import struct
# import sys
# from pathlib import Path
#
# logger = logging.getLogger(__name__)
#
# # Same browser fingerprint the API uses for its direct HTTP calls.
# CHROME_UA = (
#     "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
#     "(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36"
# )
# MAC_CHROME_UA = (
#     "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
#     "(KHTML, like Gecko) Chrome/117.0.0.0 Safari/537.36"
# )
#
# PLANEFINDER_HEADERS = {
#     "accept": "*/*",
#     "accept-language": "en-US,en;q=0.9",
#     "origin": "https://planefinder.net",
#     "referer": "https://planefinder.net/",
#     "user-agent": CHROME_UA,
# }
#
# RADARBOX_HEADERS = {
#     "origin": "https://www.radarbox.com",
#     "user-agent": MAC_CHROME_UA,
# }
#
# DEFAULT_TIMEOUT = 30
#
#
# class ScraperError(Exception):
#     """Raised when an upstream source returns an unusable response."""
#
#
# # ---------------------------------------------------------------------------
# # Value helpers (protobuf payloads come back as raw bytes / packed doubles)
# # ---------------------------------------------------------------------------
#
# def decode_bytes(obj):
#     """Recursively turn bytes into str inside dicts/lists."""
#     if isinstance(obj, (bytes, bytearray)):
#         return obj.decode("utf-8", errors="ignore")
#     if isinstance(obj, dict):
#         return {str(k): decode_bytes(v) for k, v in obj.items()}
#     if isinstance(obj, list):
#         return [decode_bytes(i) for i in obj]
#     return obj
#
#
# def parse_double(val):
#     """blackboxprotobuf returns fixed64 doubles as big ints — unpack them."""
#     if isinstance(val, int) and val > 4_000_000_000_000_000_000:
#         try:
#             return struct.unpack("d", struct.pack("Q", val))[0]
#         except Exception:
#             pass
#     return val
#
#
# def to_int(val):
#     try:
#         return int(val) if val is not None else None
#     except (TypeError, ValueError):
#         return None
#
#
# # ---------------------------------------------------------------------------
# # CLI helpers
# # ---------------------------------------------------------------------------
#
# def setup_logging(verbose: bool = False) -> logging.Logger:
#     logging.basicConfig(
#         level=logging.DEBUG if verbose else logging.INFO,
#         format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
#         datefmt="%H:%M:%S",
#         stream=sys.stderr,
#     )
#     return logger
#
#
# def base_parser(description: str) -> argparse.ArgumentParser:
#     p = argparse.ArgumentParser(description=description)
#     p.add_argument("-o", "--output", help="Write JSON result to this file (default: stdout)")
#     p.add_argument("-v", "--verbose", action="store_true", help="Debug logging")
#     return p
#
#
# def browser_parser(description: str) -> argparse.ArgumentParser:
#     p = base_parser(description)
#     p.add_argument("--headless", action="store_true",
#                    help="Run Chrome headless (Cloudflare passes less often headless)")
#     return p
#
#
# def write_output(data, path: str | None = None) -> None:
#     text = json.dumps(data, indent=2, ensure_ascii=False, default=str)
#     if path:
#         Path(path).write_text(text, encoding="utf-8")
#         logger.info("Saved result to %s", path)
#     else:
#         print(text)



"""
Shared helpers for the standalone scrapers.

Nothing here depends on Django or Redis.
"""

import argparse
import json
import logging
import struct
import sys
import os

from pathlib import Path


logger = logging.getLogger(__name__)


CHROME_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36"
)

MAC_CHROME_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/117.0.0.0 Safari/537.36"
)


PLANEFINDER_HEADERS = {
    "accept": "*/*",
    "accept-language": "en-US,en;q=0.9",
    "origin": "https://planefinder.net",
    "referer": "https://planefinder.net/",
    "user-agent": CHROME_UA,
}


RADARBOX_HEADERS = {
    "origin": "https://www.radarbox.com",
    "user-agent": MAC_CHROME_UA,
}


DEFAULT_TIMEOUT = 30


# Headless by default.
DEFAULT_HEADLESS = os.getenv(
    "SCRAPER_HEADLESS", "true"
).strip().lower() not in ("false", "0", "no", "off")


class ScraperError(Exception):
    """Raised when an upstream source returns an unusable response."""


# ---------------------------------------------------------
# Value Helpers
# ---------------------------------------------------------

def decode_bytes(obj):

    if isinstance(obj, (bytes, bytearray)):
        return obj.decode("utf-8", errors="ignore")

    if isinstance(obj, dict):
        return {
            str(k): decode_bytes(v)
            for k, v in obj.items()
        }

    if isinstance(obj, list):
        return [decode_bytes(i) for i in obj]

    return obj


def parse_double(val):

    if isinstance(val, int) and val > 4_000_000_000_000_000_000:

        try:
            return struct.unpack(
                "d",
                struct.pack("Q", val)
            )[0]

        except Exception:
            pass

    return val


def to_int(val):

    try:
        return int(val) if val is not None else None

    except (TypeError, ValueError, OverflowError):
        return None


# ---------------------------------------------------------
# Logging
# ---------------------------------------------------------

def setup_logging(verbose: bool = False) -> logging.Logger:

    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format=(
            "%(asctime)s [%(levelname)s] "
            "%(name)s: %(message)s"
        ),
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )

    return logger


# ---------------------------------------------------------
# CLI Helpers
# ---------------------------------------------------------

def base_parser(description: str) -> argparse.ArgumentParser:

    p = argparse.ArgumentParser(
        description=description
    )

    p.add_argument(
        "-o",
        "--output",
        help="Write JSON result to file (default: stdout)"
    )

    p.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Debug logging"
    )

    return p


def browser_parser(description: str) -> argparse.ArgumentParser:

    p = base_parser(description)

    p.add_argument(
        "--headless",
        action=argparse.BooleanOptionalAction,
        default=DEFAULT_HEADLESS,
        help="Run Chrome in headless mode (default: enabled)"
    )

    return p


# ---------------------------------------------------------
# Output
# ---------------------------------------------------------

def write_output(data, path: str | None = None) -> None:

    text = json.dumps(
        data,
        indent=2,
        ensure_ascii=False,
        default=str
    )

    if path:

        output_path = Path(path)

        output_path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        output_path.write_text(
            text,
            encoding="utf-8"
        )

        logger.info(
            "Saved result to %s",
            output_path
        )

    else:
        print(text)
