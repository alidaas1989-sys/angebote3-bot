#!/usr/bin/env python3
"""Read product data for ASINs from Amazon's official Creators API (marketplace Germany).

Credentials come only from the environment (GitHub Actions secrets):
AMAZON_ACCESS_KEY (credential ID), AMAZON_SECRET_KEY (secret), AMAZON_API_VERSION (e.g. v3.2).
Prints the raw response so the price fields can be checked; never prints credentials.
"""
import json
import os
import sys

import requests

TOKEN_URL = "https://api.amazon.co.uk/auth/o2/token"  # EU credentials (version 3.x)
ITEMS_URL = "https://creatorsapi.amazon/catalog/v1/getItems"
VARIATIONS_URL = "https://creatorsapi.amazon/catalog/v1/getVariations"
MARKETPLACE = "www.amazon.de"
PARTNER_TAG = os.environ.get("AMAZON_PARTNER_TAG", "alidaa-21")


def token() -> str:
    body = {
        "grant_type": "client_credentials",
        "client_id": os.environ["AMAZON_ACCESS_KEY"].strip(),
        "client_secret": os.environ["AMAZON_SECRET_KEY"].strip(),
        "scope": "creatorsapi::default",
    }
    r = requests.post(TOKEN_URL, json=body, timeout=30)
    if r.status_code != 200:
        sys.exit(f"token request failed: HTTP {r.status_code} {r.text[:200].replace(body['client_secret'], '[S]')}")
    return r.json()["access_token"]


def main() -> int:
    args = sys.argv[1:]
    variants = "--variants" in args  # also return lowest/highest price across all variants (sizes, colours)
    asins = [a.strip().upper() for a in " ".join(a for a in args if not a.startswith("--")).replace(",", " ").split() if a.strip()]
    if not asins:
        sys.exit("give at least one ASIN")
    headers = {
        "Authorization": f"Bearer {token()}",
        "Content-Type": "application/json",
        "x-marketplace": MARKETPLACE,
    }
    payload = {
        "itemIds": asins[:10],
        "itemIdType": "ASIN",
        "marketplace": MARKETPLACE,
        "partnerTag": PARTNER_TAG,
        "resources": [
            "itemInfo.title",
            "itemInfo.byLineInfo",
            "images.primary.large",
            "offersV2.listings.price",
            "offersV2.listings.dealDetails",
            "customerReviews.starRating",
        ],
    }
    if variants:
        # Lowest current price and highest "before" price across every variation (size/colour).
        for asin in asins[:10]:
            prices, befores, page, pages = [], [], 1, 1
            while page <= pages:
                vr = requests.post(
                    VARIATIONS_URL,
                    headers=headers,
                    json={
                        "asin": asin,
                        "marketplace": MARKETPLACE,
                        "partnerTag": PARTNER_TAG,
                        "variationPage": page,
                        "resources": ["offersV2.listings.price", "itemInfo.title"],
                    },
                    timeout=30,
                )
                if not vr.ok:
                    print(f"VARIANTS {asin} ERROR HTTP {vr.status_code} {vr.text[:200]}")
                    break
                res = vr.json().get("variationsResult", {})
                pages = res.get("variationSummary", {}).get("pageCount", 1)
                for it in res.get("items", []):
                    for lst in it.get("offersV2", {}).get("listings", []):
                        money = lst.get("price", {}).get("money", {})
                        if money.get("amount") is None:
                            continue
                        prices.append(float(money["amount"]))
                        basis = lst["price"].get("savingBasis", {}).get("money", {}).get("amount")
                        befores.append(float(basis) if basis is not None else float(money["amount"]))
                page += 1
            if prices:
                print(f"VARIANTS {asin} now={min(prices):.2f} before={max(befores):.2f} n={len(prices)}")
            else:
                print(f"VARIANTS {asin} NO_PRICES")
        return 0
    r = requests.post(ITEMS_URL, headers=headers, json=payload, timeout=30)
    print(f"HTTP {r.status_code}")
    try:
        print(json.dumps(r.json(), ensure_ascii=False, indent=1)[:400000])
    except ValueError:
        print(r.text[:2000])
    return 0 if r.ok else 1


if __name__ == "__main__":
    sys.exit(main())
