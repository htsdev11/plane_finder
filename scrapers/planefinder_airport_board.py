#!/usr/bin/env python3
"""Retrieve both live boards with one authorized upstream fetch."""
from ._airport_board import scrape_both, browser_parser, setup_logging, write_output

scrape = scrape_both

if __name__ == '__main__':
    ap = browser_parser('PlaneFinder combined airport board')
    ap.add_argument('airport', nargs='?', default='JFK')
    args = ap.parse_args()
    setup_logging(args.verbose)
    write_output(scrape(args.airport, headless=args.headless), args.output)
