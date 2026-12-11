"""
Exclude products tagged with 'exclude-shop-app' (< $120) from the Shop App sales channel.

This script:
1. Queries all active Shopify products tagged with 'exclude-shop-app'.
2. Looks up the Shop App publication ID via GraphQL (requires `read_publications`).
3. Unpublishes only products currently published on the Shop App channel via
   `publishableUnpublish` (requires `write_publications`).
4. Writes a clear status + action-required summary to GITHUB_STEP_SUMMARY.
"""

import os
import sys
import time
import requests
from typing import Optional, Dict, List
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
_log = logging.getLogger(__name__)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
try:
    from secrets_manager import inject_to_env, get_secret
    inject_to_env()
    _log.info("[secrets] inject_to_env() succeeded")
except Exception as _e:
    _log.critical("[secrets] inject_to_env() FAILED: %s", _e, exc_info=True)
    sys.exit(1)

try:
    SHOPIFY_STORE = get_secret("SHOPIFY_STORE")
    SHOPIFY_ACCESS_TOKEN = get_secret("SHOPIFY_ACCESS_TOKEN")
except Exception as _e:
    _log.critical("[secrets] Failed to load Shopify credentials: %s", _e, exc_info=True)
    sys.exit(1)

API_VERSION = "2024-10"


def _shopify_graphql(query: str, variables: Optional[Dict] = None) -> Dict:
    url = f"https://{SHOPIFY_STORE}/admin/api/{API_VERSION}/graphql.json"
    headers = {
        "X-Shopify-Access-Token": SHOPIFY_ACCESS_TOKEN,
        "Content-Type": "application/json",
    }
    payload = {"query": query, **({"variables": variables} if variables else {})}
    for attempt in range(3):
        r = requests.post(url, headers=headers, json=payload, timeout=30)
        if r.status_code == 429:
            time.sleep(int(float(r.headers.get("Retry-After", 3))))
            continue
        return r.json()
    return {}


def get_shop_publication_id() -> Optional[str]:
    """Retrieve the publication ID for the Shop App sales channel (requires read_publications)."""
    query = """
    {
      publications(first: 20) {
        edges {
          node {
            id
            name
          }
        }
      }
    }
    """
    res = _shopify_graphql(query)
    if res.get("errors"):
        _log.warning("GraphQL publications query error: %s", res["errors"][0].get("message"))
        return None
    data = res.get("data") if isinstance(res, dict) else {}
    if not data:
        return None
    edges = (data.get("publications") or {}).get("edges", [])
    for edge in edges:
        node = edge.get("node", {})
        name = (node.get("name") or "").lower()
        if name == "shop" or "shop" in name:
            _log.info("Found Shop App publication: %s (%s)", node.get("name"), node.get("id"))
            return node.get("id")
    return None


def get_tagged_products(tag: str = "exclude-shop-app", shop_pub_id: Optional[str] = None) -> List[Dict]:
    """Fetch all active products tagged with exclude-shop-app (and whether they are published on Shop)."""
    if shop_pub_id:
        query = """
        query ($cursor: String, $query: String!, $pubId: ID!) {
          products(first: 100, after: $cursor, query: $query) {
            pageInfo { hasNextPage endCursor }
            edges {
              node {
                id
                title
                publishedOnPublication(publicationId: $pubId)
              }
            }
          }
        }
        """
    else:
        query = """
        query ($cursor: String, $query: String!) {
          products(first: 100, after: $cursor, query: $query) {
            pageInfo { hasNextPage endCursor }
            edges {
              node {
                id
                title
              }
            }
          }
        }
        """
    products = []
    cursor = None
    query_str = f"status:active AND tag:{tag}"
    while True:
        vars_ = {"cursor": cursor, "query": query_str}
        if shop_pub_id:
            vars_["pubId"] = shop_pub_id
        res = _shopify_graphql(query, vars_)
        data = (res.get("data") or {}).get("products", {})
        for edge in data.get("edges", []):
            products.append(edge.get("node", {}))
        if not data.get("pageInfo", {}).get("hasNextPage"):
            break
        cursor = data.get("pageInfo", {}).get("endCursor")
    return products


def unpublish_product_from_channel(product_id: str, publication_id: str) -> bool:
    """Unpublish product from a specific publication channel (requires write_publications)."""
    mutation = """
    mutation unpublishProduct($id: ID!, $input: [PublicationInput!]!) {
      publishableUnpublish(id: $id, input: $input) {
        userErrors { field message }
      }
    }
    """
    res = _shopify_graphql(mutation, {
        "id": product_id,
        "input": [{"publicationId": publication_id}]
    })
    if res.get("errors"):
        _log.error("GraphQL error unpublishing %s: %s", product_id, res["errors"][0].get("message"))
        return False
    errors = (res.get("data") or {}).get("publishableUnpublish", {}).get("userErrors", [])
    if errors:
        _log.error("Error unpublishing %s: %s", product_id, errors)
        return False
    return True


def run_exclusion():
    print(f"[Exclude Shop App] Scanning products tagged 'exclude-shop-app' on {SHOPIFY_STORE}...")
    shop_pub_id = get_shop_publication_id()
    products = get_tagged_products("exclude-shop-app", shop_pub_id=shop_pub_id)
    print(f"[Exclude Shop App] Found {len(products)} active products tagged 'exclude-shop-app'.")

    unpublish_success = 0
    already_unpublished = 0
    unpublish_failed = 0
    api_supported = bool(shop_pub_id)

    if api_supported:
        to_unpublish = [p for p in products if p.get("publishedOnPublication", True)]
        already_unpublished = len(products) - len(to_unpublish)
        print(f"[Exclude Shop App] {len(to_unpublish)} still published on Shop App ({already_unpublished} already excluded).")
        for p in to_unpublish:
            if unpublish_product_from_channel(p["id"], shop_pub_id):
                unpublish_success += 1
            else:
                unpublish_failed += 1
            time.sleep(0.25)
        print(f"[Exclude Shop App] Unpublished {unpublish_success}/{len(to_unpublish)} products from Shop App.")
    else:
        print("[Exclude Shop App] WARNING: Custom app token is missing 'read_publications' / 'write_publications' scopes.")
        print("[Exclude Shop App] Enable those 2 scopes in Shopify Admin -> Develop apps -> Admin API configuration to auto-unpublish.")
        print(f"[Exclude Shop App] Until then, filter Products by tag 'exclude-shop-app' ({len(products)} items) and bulk-exclude from Shop.")

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        try:
            with open(summary_file, "a", encoding="utf-8") as f:
                f.write("\n### Shop App Sales Channel Exclusion Status\n\n")
                f.write("| Metric | Count |\n|---|---|\n")
                f.write(f"| Products Tagged `exclude-shop-app` (< $120) | **{len(products)}** |\n")
                if api_supported:
                    f.write(f"| Newly Unpublished from Shop App | **{unpublish_success}** |\n")
                    f.write(f"| Already Excluded from Shop App | **{already_unpublished}** |\n")
                    if unpublish_failed:
                        f.write(f"| Unpublish Errors | **{unpublish_failed}** |\n")
                else:
                    f.write("| API Auto-Unpublish | **Blocked — Enable `read_publications` + `write_publications` scopes in Shopify Admin** |\n")
        except Exception as e:
            _log.warning("Could not write GITHUB_STEP_SUMMARY: %s", e)

    return {
        "total_tagged": len(products),
        "api_unpublish_supported": api_supported,
        "unpublished_count": unpublish_success,
        "already_unpublished": already_unpublished,
    }


if __name__ == "__main__":
    run_exclusion()
