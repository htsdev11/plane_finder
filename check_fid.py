
import asyncio
import json

from scrapers.planefinder_flight_search import scrape


async def main():

    search_terms = [
        "QR645",
        "QTR645",
        "A7-BHS",
        "06A2F6",
    ]

    results = {}

    for term in search_terms:

        print(f"\nSearching: {term}")
        print("=" * 60)

        try:
            result = await scrape(term)

            results[term] = result

            print(json.dumps(
                result,
                indent=4,
                ensure_ascii=False,
                default=str
            ))

        except Exception as e:
            print(f"Error: {e}")

            results[term] = {
                "error": str(e)
            }

        await asyncio.sleep(2)

    with open(
        "fid_search_results.json",
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            results,
            file,
            indent=4,
            ensure_ascii=False,
            default=str
        )

    print("\nResults saved to fid_search_results.json")


if __name__ == "__main__":
    asyncio.run(main())
