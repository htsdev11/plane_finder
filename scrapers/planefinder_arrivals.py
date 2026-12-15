#!/usr/bin/env python3
"""PlaneFinder arrivals; authorized live access or explicit offline replay."""
try:
    from ._airport_board import parse_board, scrape_board, cli
except ImportError:
    from _airport_board import parse_board, scrape_board, cli


def parse(data, airport_iata):
    return parse_board(data, airport_iata, 'arrivals')


def scrape(airport_iata, browser=None, headless=True):
    return scrape_board(airport_iata, 'arrivals', browser, headless)


if __name__ == '__main__':
    cli('arrivals')
