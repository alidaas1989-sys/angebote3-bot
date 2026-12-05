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
    asins = [a.strip().upper() for a in " ".join(sys.argv[1:]).replace(",", " ").split() if a.strip()]
    if not asins:
        sys.exit("give at least one ASIN")
    headers = {
        "Authorization": f"Bearer {token()}",
        "Content-Type": "application/json",
        "x-marketplace": MARKETPLACE,
    }
    version = os.environ.get("AMAZON_API_VERSION", "").strip()
    if version:
        headers["Authorization"] += f", Version {version.lstrip('v')}"  # sent only if the API asks for it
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
        ],
    }
    r = requests.post(ITEMS_URL, headers=headers, json=payload, timeout=30)
    print(f"HTTP {r.status_code}")
    try:
        print(json.dumps(r.json(), ensure_ascii=False, indent=1)[:12000])
    except ValueError:
        print(r.text[:2000])
    return 0 if r.ok else 1


if __name__ == "__main__":
    sys.exit(main())
