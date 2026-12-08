#!/usr/bin/env python3
"""
animate_and_upload_product_videos.py

Standalone pipeline that:
1. Checks Shopify Basic-plan video capacity (250 total VIDEO + MODEL_3D files).
   - If the 250 limit is reached, recycles oldest orphaned videos or videos
     belonging to out-of-stock / inactive products via `fileDelete`.
   - Supports `--check-slots-only` (fast, zero-Playwright pre-flight for CI)
     so GitHub Actions skips Playwright/FFmpeg installation when 0 slots are free.
2. Scores and ranks eligible active in-stock products using:
   - Google Search Console + Bing Webmaster 28d impressions (if configured)
   - Recent 60d Shopify paid order velocity
   - Stock depth (`totalInventory`)
   - Product freshness (`createdAt`)
   with per-category caps to keep the catalog balanced and strictly 1 video per product.
3. Animates each selected product's primary image (`images[0]`) for 3.0 seconds
   via https://igorcsis.github.io/nifty-vid/ (Wan 2.2) with NO text overlay and NO audio,
   normalizes with FFmpeg (`-t 3.0 -an -movflags +faststart`), and validates via ffprobe.
4. Builds descriptive <=125-char alt text and uploads via Shopify GraphQL 2025-01:
   `stagedUploadsCreate` -> GCS multipart POST -> `productUpdate` -> poll READY ->
   `productReorderMedia` (index 2 / 3rd slot when >=2 images exist so collection
   hover images at index 1 stay intact, otherwise index 1).
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from secrets_manager import get_secret, inject_to_env

inject_to_env()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("animate_product_videos")

API_VERSION = "2025-01"
MAX_VIDEO_SLOTS = 250
MAX_PRODUCT_MEDIA = 250
MAX_ALT_CHARS = 125
CLIP_DURATION_SECS = 3.0
NIFTY_VID_URL = "https://igorcsis.github.io/nifty-vid/"
MAX_NIFTY_RETRIES = 3
NIFTY_RETRY_BACKOFFS = [15, 30]
NIFTY_ATTEMPT_TIMEOUT_SECS = 180

SUPPLIER_PREFIX_PATTERNS = [
    r"\bBoho Clothing and Accessories\b[\s\-\:\—]*",
    r"\bBoho Clothing\b[\s\-\:\—]*",
    r"\bAili'?s Corner\b[\s\-\:\—]*",
    r"\bSUPREME FASHION\b[\s\-\:\—]*",
    r"\bCottonways\b[\s\-\:\—]*",
    r"\bShopbasicbae\b[\s\-\:\—]*",
    r"\bHelloday\.?us\b[\s\-\:\—]*",
    r"\bHello Day\b[\s\-\:\—]*",
    r"\bEllisonyoung(?:\.com)?\b[\s\-\:\—]*",
    r"\bLucky Feet Shoes\b[\s\-\:\—]*",
    r"\bSpun Bamboo\b[\s\-\:\—]*",
    r"\bCC\s*WHOLESALE\s*CLOTHING\b[\s\-\:\—]*",
    r"\bATHINA(?:\s+RETAIL)?\b[\s\-\:\—]*",
    r"\bTrendsi\b[\s\-\:\—]*",
]

PROMPT_APPAREL = (
    "Slow smooth camera push-in, gentle natural breeze in hair and fabric, "
    "subtle confident pose shift, studio boutique lighting, keep clothing details identical."
)
PROMPT_GRAPHIC = (
    "Slow smooth camera push-in, subtle studio lighting shimmer, "
    "keep clothing silhouette and printed graphic text completely crisp and identical."
)
PROMPT_ACCESSORY = (
    "Slow smooth studio camera push-in with subtle light sheen across texture, "
    "boutique product showcase, keep item shape and hardware details identical."
)

_session = requests.Session()


def _shopify_endpoint() -> Tuple[str, Dict[str, str]]:
    store = (get_secret("SHOPIFY_STORE") or "").replace("https://", "").replace("http://", "").strip("/")
    token = get_secret("SHOPIFY_ACCESS_TOKEN") or ""
    if not store or not token:
        raise RuntimeError("Missing SHOPIFY_STORE or SHOPIFY_ACCESS_TOKEN in secrets.")
    return (
        f"https://{store}/admin/api/{API_VERSION}/graphql.json",
        {"X-Shopify-Access-Token": token, "Content-Type": "application/json"},
    )


def run_graphql(query: str, variables: Optional[Dict[str, Any]] = None, max_retries: int = 5) -> Dict[str, Any]:
    """Execute Shopify Admin GraphQL query/mutation with 429 and cost throttling handling."""
    url, headers = _shopify_endpoint()
    payload: Dict[str, Any] = {"query": query}
    if variables:
        payload["variables"] = variables

    for attempt in range(max_retries):
        try:
            resp = _session.post(url, headers=headers, json=payload, timeout=30)
            if resp.status_code == 429:
                retry_after = float(resp.headers.get("Retry-After", 2.0))
                time.sleep(retry_after + 0.5)
                continue
            if resp.status_code >= 500:
                time.sleep(2.0 ** attempt)
                continue
            resp.raise_for_status()
            data = resp.json()
            throttle = data.get("extensions", {}).get("cost", {}).get("throttleStatus", {})
            if throttle.get("currentlyAvailable", 2000) < 200:
                time.sleep(1.0)
            if "errors" in data:
                logger.warning(f"GraphQL errors: {data['errors']}")
            return data
        except requests.RequestException as exc:
            if attempt < max_retries - 1:
                time.sleep(2.0 ** attempt)
            else:
                raise RuntimeError(f"GraphQL request failed after {max_retries} attempts: {exc}") from exc
    raise RuntimeError("GraphQL request exhausted retries")


# ── Store Media & Product Inventory Audit ─────────────────────────────────────

def fetch_all_hosted_media_files() -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Fetch all hosted VIDEO files and count MODEL_3D files against the 250 Basic-plan cap."""
    query_videos = """
    query($first: Int!, $after: String, $q: String) {
      files(first: $first, after: $after, query: $q) {
        pageInfo { hasNextPage endCursor }
        edges {
          node {
            id
            createdAt
            ... on Video {
              alt
              filename
              duration
              fileStatus
            }
          }
        }
      }
    }
    """
    videos: Dict[str, Dict[str, Any]] = {}
    cursor = None
    while True:
        res = run_graphql(query_videos, {"first": 250, "after": cursor, "q": "media_type:VIDEO"})
        conn = res.get("data", {}).get("files", {})
        for edge in conn.get("edges", []):
            node = edge["node"]
            videos[node["id"]] = node
        if conn.get("pageInfo", {}).get("hasNextPage"):
            cursor = conn["pageInfo"]["endCursor"]
        else:
            break

    model_count = 0
    cursor = None
    while True:
        res = run_graphql(query_videos, {"first": 250, "after": cursor, "q": "media_type:MODEL_3D"})
        conn = res.get("data", {}).get("files", {})
        model_count += len(conn.get("edges", []))
        if conn.get("pageInfo", {}).get("hasNextPage"):
            cursor = conn["pageInfo"]["endCursor"]
        else:
            break

    return videos, model_count


def fetch_all_products() -> List[Dict[str, Any]]:
    """Fetch all products (any status) with media, price, inventory, and timestamps."""
    query = """
    query($first: Int!, $after: String) {
      products(first: $first, after: $after) {
        pageInfo { hasNextPage endCursor }
        edges {
          node {
            id
            handle
            title
            productType
            vendor
            tags
            status
            totalInventory
            createdAt
            priceRangeV2 {
              minVariantPrice { amount }
            }
            media(first: 50) {
              edges {
                node {
                  id
                  mediaContentType
                  ... on MediaImage {
                    image { url }
                  }
                }
              }
            }
          }
        }
      }
    }
    """
    products: List[Dict[str, Any]] = []
    cursor = None
    while True:
        res = run_graphql(query, {"first": 250, "after": cursor})
        conn = res.get("data", {}).get("products", {})
        for edge in conn.get("edges", []):
            node = edge["node"]
            media_nodes = [m["node"] for m in node.get("media", {}).get("edges", [])]
            images = [
                m["image"]["url"]
                for m in media_nodes
                if m.get("mediaContentType") == "IMAGE" and (m.get("image") or {}).get("url")
            ]
            video_ids = [
                m["id"]
                for m in media_nodes
                if m.get("mediaContentType") == "VIDEO"
            ]
            min_price = float((node.get("priceRangeV2") or {}).get("minVariantPrice", {}).get("amount", 0) or 0)
            products.append({
                "id": node["id"],
                "handle": node["handle"],
                "title": node["title"] or "",
                "product_type": node.get("productType") or "",
                "vendor": node.get("vendor") or "",
                "tags": node.get("tags") or [],
                "status": node.get("status") or "",
                "total_inventory": int(node.get("totalInventory") or 0),
                "created_at": node.get("createdAt") or "",
                "min_price": min_price,
                "media_count": len(media_nodes),
                "images": images,
                "video_ids": video_ids,
            })
        if conn.get("pageInfo", {}).get("hasNextPage"):
            cursor = conn["pageInfo"]["endCursor"]
        else:
            break
    return products


def find_recyclable_videos(
    video_files: Dict[str, Dict[str, Any]],
    products: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Identify videos safe to delete when reclaiming Basic-plan 250-slot capacity:
    1) Orphaned VIDEO files not attached to any product.
    2) Oldest VIDEO files attached ONLY to out-of-stock (totalInventory <= 0) or non-ACTIVE products.
    Never returns videos attached to any active in-stock product.
    """
    attached_map: Dict[str, List[Dict[str, Any]]] = {}
    for prod in products:
        for vid in prod["video_ids"]:
            attached_map.setdefault(vid, []).append(prod)

    orphans: List[Dict[str, Any]] = []
    oos_videos: List[Dict[str, Any]] = []
    for vid, meta in video_files.items():
        owners = attached_map.get(vid, [])
        if not owners:
            orphans.append({"id": vid, "createdAt": meta.get("createdAt", ""), "reason": "orphan", "handles": []})
            continue
        has_live_owner = any(p["status"] == "ACTIVE" and p["total_inventory"] > 0 for p in owners)
        if not has_live_owner:
            oos_videos.append({
                "id": vid,
                "createdAt": meta.get("createdAt", ""),
                "reason": "oos_or_inactive",
                "handles": [p["handle"] for p in owners],
            })

    orphans.sort(key=lambda x: x["createdAt"])
    oos_videos.sort(key=lambda x: x["createdAt"])
    return orphans + oos_videos


def delete_shopify_files(file_ids: List[str]) -> int:
    """Permanently delete Shopify Video files via `fileDelete` to free 250-limit slots."""
    if not file_ids:
        return 0
    mutation = """
    mutation fileDelete($fileIds: [ID!]!) {
      fileDelete(fileIds: $fileIds) {
        deletedFileIds
        userErrors {
          field
          message
          code
        }
      }
    }
    """
    deleted = 0
    for i in range(0, len(file_ids), 25):
        batch = file_ids[i : i + 25]
        res = run_graphql(mutation, {"fileIds": batch})
        payload = res.get("data", {}).get("fileDelete", {})
        errs = payload.get("userErrors", [])
        if errs:
            logger.warning(f"fileDelete userErrors: {errs}")
        deleted_ids = payload.get("deletedFileIds") or []
        deleted += len(deleted_ids)
        logger.info(f"Deleted {len(deleted_ids)} Shopify video file(s): {deleted_ids}")
    return deleted


def sync_shop_video_metafield(limit: int = 64) -> int:
    """
    Refresh `shop.metafields.custom.video_products` (`list.product_reference`)
    with active in-stock products that have at least one VIDEO media item.
    Used by Liquid `meee-video-showcase` on homepage & size-chart pages without
    creating thin collections or public product tags.
    """
    products = fetch_all_products()
    live_vids = [
        p for p in products
        if p["status"] == "ACTIVE" and p["total_inventory"] > 0 and p["video_ids"]
    ]
    # Keep newest/deepest-stock video products first within Shopify's reference list limit
    live_vids.sort(key=lambda p: (p.get("created_at", ""), p.get("total_inventory", 0)), reverse=True)
    pids = [p["id"] for p in live_vids[:limit]]

    shop_res = run_graphql("{ shop { id } }")
    shop_id = (shop_res.get("data", {}).get("shop") or {}).get("id")
    if not shop_id:
        logger.warning("Could not resolve Shop GID for video_products metafield sync.")
        return 0

    mut = """
    mutation metafieldsSet($metafields: [MetafieldsSetInput!]!) {
      metafieldsSet(metafields: $metafields) {
        metafields { id }
        userErrors { field message code }
      }
    }
    """
    res = run_graphql(
        mut,
        {
            "metafields": [
                {
                    "ownerId": shop_id,
                    "namespace": "custom",
                    "key": "video_products",
                    "type": "list.product_reference",
                    "value": json.dumps(pids),
                }
            ]
        },
    )
    errs = (res.get("data", {}).get("metafieldsSet") or {}).get("userErrors") or []
    if errs:
        logger.warning(f"Failed syncing shop video_products metafield: {errs}")
        return 0
    logger.info(f"Synced shop.metafields.custom.video_products with {len(pids)} product(s).")
    return len(pids)


# ── Search Engine Indexing Submission (Bing & Google) ─────────────────────────

def _load_google_sa_key() -> Optional[Dict[str, Any]]:
    try:
        raw = get_secret("GOOGLE_SA_KEY_JSON")
        if raw:
            return json.loads(raw)
    except Exception:
        pass
    local = REPO_ROOT / "google_sa_key.json"
    if local.exists():
        try:
            return json.loads(local.read_text(encoding="utf-8"))
        except Exception:
            pass
    return None


def _get_google_oauth_token(sa_key: Dict[str, Any], scope: str) -> str:
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding

    oauth_endpoint = "https://oauth2.googleapis.com/token"
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {
        "iss": sa_key["client_email"],
        "scope": scope,
        "aud": oauth_endpoint,
        "exp": now + 3600,
        "iat": now,
    }

    def _b64url(data: Dict[str, Any]) -> str:
        raw_bytes = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("utf-8")

    signing_input = f"{_b64url(header)}.{_b64url(payload)}".encode("utf-8")
    private_key = serialization.load_pem_private_key(
        sa_key["private_key"].encode("utf-8"),
        password=None,
        backend=default_backend(),
    )
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    jwt = f"{signing_input.decode('utf-8')}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode('utf-8')}"

    resp = requests.post(
        oauth_endpoint,
        data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": jwt},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def _get_store_base_url() -> str:
    base = (get_secret("STORE_BASE_URL") or "").strip().rstrip("/")
    if not base:
        store = (get_secret("SHOPIFY_STORE") or "").replace("https://", "").replace("http://", "").strip("/")
        base = f"https://{store}" if store else "https://us.meeeshop.com"
    return base


def submit_urls_to_bing_and_google(urls: List[str], dry_run: bool = False) -> Dict[str, Any]:
    """
    Notify Bing (IndexNow + Bing Webmaster SubmitUrlbatch) and Google
    (Web Search Indexing API + Search Console Sitemap ping) about newly
    video-enriched product URLs. Non-fatal if any channel rejects or lacks quota.
    """
    unique_urls = list(dict.fromkeys([u.strip() for u in urls if u and u.strip()]))
    results: Dict[str, Any] = {
        "urls": unique_urls,
        "indexnow_ok": False,
        "bing_webmaster_ok": False,
        "google_indexing_ok": 0,
        "google_sitemap_ok": False,
    }
    if not unique_urls:
        return results

    store_url = _get_store_base_url()
    domain = urllib.parse.urlparse(store_url).netloc
    logger.info(f"\nSubmitting {len(unique_urls)} video-updated product URL(s) to Bing & Google...")
    for u in unique_urls:
        logger.info(f"  -> {u}")

    if dry_run:
        logger.info("[DRY-RUN] Skipping live IndexNow, Bing Webmaster, Google Indexing API, and GSC Sitemap calls.")
        return results

    # 1. IndexNow (Bing / Yandex)
    try:
        indexnow_key = (get_secret("INDEXNOW_KEY") or "c5def3bf8d13211be2bacf8d13211be2").strip()
        if indexnow_key and domain:
            resp = requests.post(
                "https://api.indexnow.org/indexnow",
                json={
                    "host": domain,
                    "key": indexnow_key,
                    "keyLocation": f"{store_url}/{indexnow_key}.txt",
                    "urlList": unique_urls,
                },
                headers={"Content-Type": "application/json; charset=utf-8"},
                timeout=15,
            )
            if resp.status_code in (200, 202):
                results["indexnow_ok"] = True
                logger.info(f"  ✓ IndexNow (Bing/Yandex): HTTP {resp.status_code} ({len(unique_urls)} URL(s))")
            else:
                logger.warning(f"  ! IndexNow status {resp.status_code}: {resp.text[:200]}")
    except Exception as exc:
        logger.warning(f"  ! IndexNow error: {exc}")

    # 2. Bing Webmaster URL Submission API (SubmitUrlbatch)
    try:
        bing_key = ""
        try:
            bing_key = (get_secret("BING_WEBMASTER_API_KEY") or "").strip()
        except Exception:
            bing_key = os.environ.get("BING_WEBMASTER_API_KEY", "").strip()
        if bing_key:
            resp = requests.post(
                f"https://ssl.bing.com/webmaster/api.svc/json/SubmitUrlbatch?apikey={bing_key}",
                json={"siteUrl": store_url, "urlList": unique_urls},
                headers={"Content-Type": "application/json; charset=utf-8"},
                timeout=15,
            )
            if resp.status_code == 200:
                results["bing_webmaster_ok"] = True
                logger.info(f"  ✓ Bing Webmaster SubmitUrlbatch: HTTP 200 ({len(unique_urls)} URL(s))")
            else:
                logger.warning(f"  ! Bing Webmaster SubmitUrlbatch status {resp.status_code}: {resp.text[:200]}")
        else:
            logger.info("  - BING_WEBMASTER_API_KEY not set; relying on IndexNow for Bing.")
    except Exception as exc:
        logger.warning(f"  ! Bing Webmaster API error: {exc}")

    # 3. Google Indexing API + Search Console Sitemap ping
    sa_key = _load_google_sa_key()
    if not sa_key:
        logger.warning("  ! GOOGLE_SA_KEY_JSON unavailable; skipping Google indexing & sitemap submission.")
        return results

    try:
        idx_token = _get_google_oauth_token(sa_key, "https://www.googleapis.com/auth/indexing")
        for u in unique_urls:
            resp = requests.post(
                "https://indexing.googleapis.com/v3/urlNotifications:publish",
                headers={"Authorization": f"Bearer {idx_token}", "Content-Type": "application/json"},
                json={"url": u, "type": "URL_UPDATED"},
                timeout=15,
            )
            if resp.status_code == 200:
                results["google_indexing_ok"] += 1
                logger.info(f"  ✓ Google Indexing API (URL_UPDATED): {u}")
            else:
                logger.warning(f"  ! Google Indexing API status {resp.status_code} for {u}: {resp.text[:180]}")
                if resp.status_code in (403, 429):
                    break
            time.sleep(0.15)
    except Exception as exc:
        logger.warning(f"  ! Google Indexing API error: {exc}")

    try:
        gsc_token = _get_google_oauth_token(sa_key, "https://www.googleapis.com/auth/webmasters")
        sites_resp = requests.get(
            "https://www.googleapis.com/webmasters/v3/sites",
            headers={"Authorization": f"Bearer {gsc_token}"},
            timeout=15,
        )
        sites_resp.raise_for_status()
        site_url = None
        for entry in sites_resp.json().get("siteEntry", []):
            candidate = entry.get("siteUrl", "")
            if domain.lower() in candidate.lower():
                site_url = candidate
                break
        if not site_url:
            site_url = f"{store_url}/"

        sitemap_url = f"{store_url}/sitemap.xml"
        gsc_endpoint = (
            "https://www.googleapis.com/webmasters/v3/sites/"
            f"{urllib.parse.quote_plus(site_url)}/sitemaps/{urllib.parse.quote_plus(sitemap_url)}"
        )
        sm_resp = requests.put(
            gsc_endpoint,
            headers={"Authorization": f"Bearer {gsc_token}", "Content-Type": "application/json"},
            timeout=15,
        )
        if sm_resp.status_code in (200, 204):
            results["google_sitemap_ok"] = True
            logger.info(f"  ✓ Google Search Console Sitemap submitted: {sitemap_url} ({site_url})")
        else:
            logger.warning(f"  ! GSC Sitemap submit status {sm_resp.status_code}: {sm_resp.text[:180]}")
    except Exception as exc:
        logger.warning(f"  ! Google Search Console Sitemap ping error: {exc}")

    return results


# ── Prioritization & Scoring (Top 250 Selection) ──────────────────────────────

def normalize_category(product_type: str, title: str) -> str:
    text = f"{product_type} {title}".lower()
    if any(k in text for k in ["handbag", "bag", "tote", "crossbody", "backpack", "purse", "wallet", "clutch"]):
        return "handbags"
    if any(k in text for k in ["dress", "romper", "jumpsuit", "gown"]):
        return "dresses"
    if any(k in text for k in ["jean", "denim", "pant", "trouser", "legging", "short", "jogger"]):
        return "bottoms"
    if any(k in text for k in ["skirt", "skort"]):
        return "skirts"
    if any(k in text for k in ["shoe", "boot", "heel", "sandal", "sneaker", "loafer", "wedge"]):
        return "shoes"
    if any(k in text for k in ["poncho", "jacket", "coat", "cardigan", "sweater", "hoodie", "sweatshirt", "blazer"]):
        return "outerwear_knits"
    if any(k in text for k in ["graphic tee"]):
        return "graphic_tees"
    if any(k in text for k in ["top", "blouse", "shirt", "tee", "camisole", "tank", "bodysuit"]):
        return "tops"
    return "other"


def fetch_search_impressions_by_handle() -> Dict[str, int]:
    """
    Safely pull 28d Google Search Console + Bing Webmaster page impressions per product handle.
    Falls back to {} without failing if keys/APIs are unavailable.
    """
    impressions: Dict[str, int] = {}
    try:
        import popular_pages_indexer as ppi

        sa_key = None
        try:
            raw_sa = get_secret("GOOGLE_SA_KEY_JSON")
            if raw_sa:
                sa_key = json.loads(raw_sa)
        except Exception:
            local_sa = REPO_ROOT / "google_sa_key.json"
            if local_sa.exists():
                sa_key = json.loads(local_sa.read_text(encoding="utf-8"))

        gsc_pages: List[Dict[str, Any]] = []
        if sa_key:
            gsc_pages, _, _ = ppi.fetch_gsc_analytics(sa_key, days=28, country="usa")

        bing_pages, _ = ppi.fetch_bing_analytics(days=28, limit=1000)

        for row in gsc_pages + bing_pages:
            url = row.get("url", "")
            m = re.search(r"/products/([^/?#]+)", url)
            if m:
                handle = urllib.parse.unquote(m.group(1)).lower()
                impressions[handle] = impressions.get(handle, 0) + int(row.get("impressions", 0) or 0)
        logger.info(f"Loaded search impression data for {len(impressions)} product handle(s).")
    except Exception as exc:
        logger.info(f"Search impressions lookup skipped/unavailable ({exc}); scoring with Shopify signals only.")
    return impressions


def fetch_recent_sales_by_handle(days: int = 60, max_pages: int = 6) -> Dict[str, int]:
    """Pull paid order units sold per product handle over the last `days` days."""
    sales: Dict[str, int] = {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = """
    query($first: Int!, $after: String, $q: String) {
      orders(first: $first, after: $after, query: $q) {
        pageInfo { hasNextPage endCursor }
        edges {
          node {
            lineItems(first: 50) {
              edges {
                node {
                  quantity
                  product { handle }
                }
              }
            }
          }
        }
      }
    }
    """
    try:
        cursor = None
        for _ in range(max_pages):
            res = run_graphql(query, {"first": 100, "after": cursor, "q": f"created_at:>='{cutoff}' AND financial_status:paid"})
            conn = res.get("data", {}).get("orders", {})
            for edge in conn.get("edges", []):
                for li in edge["node"].get("lineItems", {}).get("edges", []):
                    node = li["node"]
                    prod = node.get("product") or {}
                    handle = (prod.get("handle") or "").lower()
                    if handle:
                        sales[handle] = sales.get(handle, 0) + int(node.get("quantity") or 0)
            if conn.get("pageInfo", {}).get("hasNextPage"):
                cursor = conn["pageInfo"]["endCursor"]
            else:
                break
        logger.info(f"Loaded {days}d paid order velocity for {len(sales)} product handle(s).")
    except Exception as exc:
        logger.info(f"Order velocity lookup skipped ({exc}); continuing with remaining signals.")
    return sales


def select_candidates(
    products: List[Dict[str, Any]],
    count: int,
    handles_filter: Optional[List[str]] = None,
    min_inventory: int = 20,
    min_price: float = 30.0,
    max_per_category: int = 60,
    include_search_signals: bool = True,
) -> List[Dict[str, Any]]:
    """Filter eligible un-animated products and rank top `count` candidates."""
    if handles_filter:
        wanted = [h.strip().lower() for h in handles_filter if h.strip()]
        by_handle = {p["handle"].lower(): p for p in products}
        selected = []
        for h in wanted:
            p = by_handle.get(h)
            if not p:
                logger.warning(f"Requested handle '{h}' not found in Shopify.")
                continue
            if p["status"] != "ACTIVE" or p["total_inventory"] <= 0:
                logger.warning(f"Skipping '{h}': status={p['status']}, inventory={p['total_inventory']}")
                continue
            if p["video_ids"]:
                logger.info(f"Skipping '{h}': product already has a VIDEO media item.")
                continue
            if not p["images"] or p["media_count"] >= MAX_PRODUCT_MEDIA:
                logger.warning(f"Skipping '{h}': no image or media count >= {MAX_PRODUCT_MEDIA}.")
                continue
            selected.append(p)
        return selected[:count]

    existing_cat_counts = Counter(
        normalize_category(p["product_type"], p["title"])
        for p in products
        if p["status"] == "ACTIVE" and p["video_ids"]
    )

    def _eligible(inv_floor: int) -> List[Dict[str, Any]]:
        return [
            p
            for p in products
            if p["status"] == "ACTIVE"
            and p["total_inventory"] >= inv_floor
            and p["min_price"] >= min_price
            and not p["video_ids"]
            and bool(p["images"])
            and p["media_count"] < MAX_PRODUCT_MEDIA
        ]

    pool = _eligible(min_inventory)
    if len(pool) < count and min_inventory > 10:
        pool = _eligible(10)
    if not pool:
        return []

    impressions = fetch_search_impressions_by_handle() if include_search_signals else {}
    sales = fetch_recent_sales_by_handle(days=60) if include_search_signals else {}

    max_imp = max((impressions.get(p["handle"].lower(), 0) for p in pool), default=1) or 1
    max_sales = max((sales.get(p["handle"].lower(), 0) for p in pool), default=1) or 1
    now_ts = datetime.now(timezone.utc)

    scored: List[Tuple[float, str, Dict[str, Any]]] = []
    for p in pool:
        h_low = p["handle"].lower()
        search_norm = impressions.get(h_low, 0) / max_imp
        sales_norm = sales.get(h_low, 0) / max_sales
        stock_norm = min(p["total_inventory"], 200) / 200.0
        fresh_norm = 0.0
        try:
            created_dt = datetime.fromisoformat(p["created_at"].replace("Z", "+00:00"))
            age_days = max(0.0, (now_ts - created_dt).total_seconds() / 86400.0)
            fresh_norm = max(0.0, 1.0 - (age_days / 60.0))
        except Exception:
            pass
        score = (0.35 * search_norm) + (0.30 * sales_norm) + (0.20 * stock_norm) + (0.15 * fresh_norm)
        cat = normalize_category(p["product_type"], p["title"])
        scored.append((score, cat, p))

    scored.sort(key=lambda item: item[0], reverse=True)

    chosen: List[Dict[str, Any]] = []
    overflow: List[Dict[str, Any]] = []
    cat_counts = Counter(existing_cat_counts)

    for score, cat, prod in scored:
        prod["_priority_score"] = round(score, 4)
        prod["_category"] = cat
        if cat_counts[cat] < max_per_category:
            cat_counts[cat] += 1
            chosen.append(prod)
            if len(chosen) >= count:
                break
        else:
            overflow.append(prod)

    if len(chosen) < count and overflow:
        chosen.extend(overflow[: count - len(chosen)])

    return chosen[:count]


# ── Alt Text Builder (Required, <= 125 chars) ─────────────────────────────────

def clean_product_title(title: str) -> str:
    t = (title or "").strip()
    for pat in SUPPLIER_PREFIX_PATTERNS:
        t = re.sub(pat, "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"\[.*?\]", "", t)
    t = re.sub(r"\s+", " ", t).strip(" -:|")
    return t or title.strip()


def build_video_alt(product: Dict[str, Any]) -> str:
    """Build concise, descriptive <=125-char alt text for Shopify VIDEO media and Mav.farm."""
    clean_title = clean_product_title(product["title"])
    cat = normalize_category(product["product_type"], clean_title)
    cat_label_map = {
        "handbags": "Handbag",
        "dresses": "Dress",
        "bottoms": "Denim & Pants",
        "skirts": "Skirt",
        "shoes": "Footwear",
        "outerwear_knits": "Knitwear",
        "graphic_tees": "Graphic Tee",
        "tops": "Women's Top",
        "other": "Boutique Style",
    }
    label = cat_label_map.get(cat, "Women's Fashion")

    full_text = f"{clean_title} {' '.join(product.get('tags') or [])} {product.get('product_type', '')}".lower()
    descriptor = ""
    for kw, tag in [
        ("high waist", "High-Waisted"),
        ("high rise", "High-Rise"),
        ("plus size", "Plus Size"),
        ("curvy", "Curvy Fit"),
        ("oversized", "Relaxed Fit"),
        ("boho", "Boho Style"),
    ]:
        if kw in full_text:
            descriptor = tag
            break

    suffix = f"{descriptor} 3s product video showcase".strip() if descriptor else "3s product video showcase"
    candidate = f"{clean_title} - {suffix}"
    if label.lower() not in candidate.lower() and len(candidate) + len(label) + 3 <= MAX_ALT_CHARS:
        candidate = f"{candidate} ({label})"

    if len(candidate) > MAX_ALT_CHARS:
        max_title_len = MAX_ALT_CHARS - len(" - product video")
        trimmed_title = clean_title[:max_title_len].rsplit(" ", 1)[0] if " " in clean_title[:max_title_len] else clean_title[:max_title_len]
        candidate = f"{trimmed_title.strip()} - product video"

    return candidate[:MAX_ALT_CHARS].strip()


# ── Wan 2.2 Animation (nifty-vid) + 3-Second FFmpeg Normalization ─────────────

def pick_animation_prompt(product: Dict[str, Any]) -> str:
    cat = normalize_category(product.get("product_type", ""), product.get("title", ""))
    if cat == "graphic_tees":
        return PROMPT_GRAPHIC
    if cat in ("handbags", "shoes"):
        return PROMPT_ACCESSORY
    return PROMPT_APPAREL


def _probe_video(mp4_path: Path) -> Optional[Dict[str, Any]]:
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", str(mp4_path),
            ],
            stderr=subprocess.DEVNULL,
        )
        info = json.loads(out.decode("utf-8"))
        vstreams = [s for s in info.get("streams", []) if s.get("codec_type") == "video"]
        if not vstreams:
            return None
        vs = vstreams[0]
        duration = float(info.get("format", {}).get("duration") or vs.get("duration") or 0)
        return {
            "width": int(vs.get("width") or 0),
            "height": int(vs.get("height") or 0),
            "duration": duration,
            "size": mp4_path.stat().st_size,
        }
    except Exception:
        return None


def animate_3s_clip(img_url: str, product: Dict[str, Any], out_3s_mp4: Path, tmp_dir: Path) -> bool:
    """Download primary product image, animate via nifty-vid, trim/normalize to 3.0s MP4."""
    from playwright.sync_api import sync_playwright

    handle = product["handle"]
    src_img = tmp_dir / f"{handle}.jpg"
    raw_mp4 = tmp_dir / f"{handle}_raw.mp4"
    prompt = pick_animation_prompt(product)

    try:
        r = requests.get(img_url, timeout=30)
        r.raise_for_status()
        src_img.write_bytes(r.content)
    except Exception as exc:
        logger.warning(f"[{handle}] Failed to download product image: {exc}")
        return False

    for attempt in range(1, MAX_NIFTY_RETRIES + 1):
        logger.info(f"[{handle}] nifty-vid attempt {attempt}/{MAX_NIFTY_RETRIES}...")
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-setuid-sandbox"])
                context = browser.new_context(accept_downloads=True, viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.goto(NIFTY_VID_URL, wait_until="networkidle", timeout=45000)
                page.locator('input[type="file"]').set_input_files(str(src_img))
                time.sleep(1)
                page.locator("#prompt").fill(prompt)
                # Set native Duration slider to 3.0s when present (faster + matches 3s target)
                dur_slider = page.locator("input[data-duration]")
                if dur_slider.count() > 0:
                    dur_slider.evaluate(
                        """(el) => {
                            el.value = '3.0';
                            el.dispatchEvent(new Event('input', { bubbles: true }));
                            el.dispatchEvent(new Event('change', { bubbles: true }));
                        }"""
                    )
                time.sleep(0.5)
                page.locator('button:has-text("Generate video")').click()

                t_start = time.time()
                video_src = None
                last_status = ""
                while time.time() - t_start < NIFTY_ATTEMPT_TIMEOUT_SECS:
                    vids = page.locator("video[data-result-video], video")
                    for i in range(vids.count()):
                        src = vids.nth(i).get_attribute("src")
                        if not src and vids.nth(i).locator("source").count() > 0:
                            src = vids.nth(i).locator("source").first.get_attribute("src")
                        if src and (src.startswith("blob:") or src.startswith("http") or src.startswith("data:")):
                            video_src = src
                            break
                    if video_src:
                        break
                    status_el = page.locator("[data-status]")
                    if status_el.count() > 0:
                        st = status_el.first.inner_text().strip()
                        if st and st != last_status:
                            last_status = st
                            logger.info(f"[{handle}] nifty-vid status: {st}")
                        if st.lower().startswith("failed"):
                            browser.close()
                            raise RuntimeError(f"nifty-vid returned error: {st}")
                    time.sleep(3)

                if not video_src:
                    browser.close()
                    raise TimeoutError(f"Timed out after {NIFTY_ATTEMPT_TIMEOUT_SECS}s")

                if video_src.startswith("blob:") or video_src.startswith("data:"):
                    b64 = page.evaluate(
                        """async (url) => {
                            const res = await fetch(url);
                            const buf = await res.arrayBuffer();
                            let binary = '';
                            const bytes = new Uint8Array(buf);
                            const chunk = 0x8000;
                            for (let i = 0; i < bytes.length; i += chunk) {
                                binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
                            }
                            return btoa(binary);
                        }""",
                        video_src,
                    )
                    video_bytes = base64.b64decode(b64)
                else:
                    vr = requests.get(video_src, timeout=60)
                    vr.raise_for_status()
                    video_bytes = vr.content

                raw_mp4.write_bytes(video_bytes)
                browser.close()

            if not raw_mp4.exists() or raw_mp4.stat().st_size < 40_000:
                raise ValueError("Raw nifty-vid clip missing or too small")

            # Normalize to strictly 3.0s silent H.264 MP4 with faststart for Shopify & Mav.farm
            subprocess.run(
                [
                    "ffmpeg", "-y", "-i", str(raw_mp4),
                    "-t", f"{CLIP_DURATION_SECS:.1f}",
                    "-an", "-c:v", "libx264", "-profile:v", "high",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                    str(out_3s_mp4),
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            meta = _probe_video(out_3s_mp4)
            if not meta:
                raise ValueError("ffprobe failed on trimmed 3s MP4")
            if meta["width"] < 100 or meta["height"] < 100 or meta["width"] > 4096 or meta["height"] > 2160:
                raise ValueError(f"Invalid dimensions: {meta['width']}x{meta['height']}")
            if meta["duration"] < 0.25 or meta["size"] >= 1_000_000_000:
                raise ValueError(f"Out of Shopify bounds: {meta}")

            logger.info(
                f"[{handle}] 3s clip ready: {meta['width']}x{meta['height']}, "
                f"{meta['duration']:.2f}s, {meta['size'] / 1024:.0f} KB"
            )
            return True
        except Exception as exc:
            logger.warning(f"[{handle}] Attempt {attempt} failed: {exc}")
            if attempt < MAX_NIFTY_RETRIES:
                time.sleep(NIFTY_RETRY_BACKOFFS[attempt - 1])

    logger.error(f"[{handle}] All {MAX_NIFTY_RETRIES} animation attempts failed")
    return False


# ── Shopify Staged Upload -> productUpdate -> Poll -> Reorder (Index 2 / 3rd) ─

def upload_video_to_product(product: Dict[str, Any], mp4_path: Path, alt_text: str) -> Optional[str]:
    """Upload 3s MP4 to Shopify product media with alt text and position at index 2 (or 1 if single-image)."""
    file_size = mp4_path.stat().st_size
    filename = f"{product['handle']}-3s-video.mp4"

    # 1. stagedUploadsCreate
    staged_mut = """
    mutation stagedUploadsCreate($input: [StagedUploadInput!]!) {
      stagedUploadsCreate(input: $input) {
        stagedTargets {
          url
          resourceUrl
          parameters { name value }
        }
        userErrors { field message }
      }
    }
    """
    staged_res = run_graphql(
        staged_mut,
        {
            "input": [
                {
                    "resource": "VIDEO",
                    "filename": filename,
                    "mimeType": "video/mp4",
                    "httpMethod": "POST",
                    "fileSize": str(file_size),
                }
            ]
        },
    )
    staged_payload = staged_res.get("data", {}).get("stagedUploadsCreate", {})
    if staged_payload.get("userErrors"):
        raise RuntimeError(f"stagedUploadsCreate errors: {staged_payload['userErrors']}")
    targets = staged_payload.get("stagedTargets") or []
    if not targets:
        raise RuntimeError("stagedUploadsCreate returned no stagedTargets")

    target = targets[0]
    upload_url = target["url"]
    resource_url = target["resourceUrl"]
    form_fields = [(p["name"], p["value"]) for p in target.get("parameters", [])]

    # 2. Multipart POST to staged GCS target (preserve exact parameter order)
    with mp4_path.open("rb") as fh:
        files = form_fields + [("file", (filename, fh, "video/mp4"))]
        post_resp = requests.post(upload_url, files=files, timeout=120)
    if post_resp.status_code not in (200, 201, 204):
        raise RuntimeError(f"Staged GCS POST failed ({post_resp.status_code}): {post_resp.text[:300]}")

    # 3. Attach video via productUpdate (non-deprecated in 2025-01)
    existing_video_ids = set(product.get("video_ids") or [])
    update_mut = """
    mutation productUpdate($product: ProductUpdateInput!, $media: [CreateMediaInput!]) {
      productUpdate(product: $product, media: $media) {
        product {
          id
          media(first: 50) {
            nodes {
              id
              mediaContentType
              status
              alt
            }
          }
        }
        userErrors { field message }
      }
    }
    """
    upd_res = run_graphql(
        update_mut,
        {
            "product": {"id": product["id"]},
            "media": [
                {
                    "originalSource": resource_url,
                    "mediaContentType": "VIDEO",
                    "alt": alt_text,
                }
            ],
        },
    )
    upd_payload = upd_res.get("data", {}).get("productUpdate", {})
    if upd_payload.get("userErrors"):
        raise RuntimeError(f"productUpdate errors: {upd_payload['userErrors']}")

    media_nodes = (upd_payload.get("product") or {}).get("media", {}).get("nodes", [])
    new_videos = [m for m in media_nodes if m.get("mediaContentType") == "VIDEO" and m["id"] not in existing_video_ids]
    if not new_videos:
        raise RuntimeError("productUpdate succeeded but no new VIDEO media node found")
    video_gid = new_videos[-1]["id"]

    # 4. Poll until Shopify transcodes video to READY
    poll_query = """
    query($id: ID!) {
      node(id: $id) {
        ... on Video {
          id
          status
          alt
          mediaErrors { code details message }
        }
      }
    }
    """
    for _ in range(24):  # up to ~120s
        poll_res = run_graphql(poll_query, {"id": video_gid})
        vnode = poll_res.get("data", {}).get("node") or {}
        status = vnode.get("status")
        if status == "READY":
            break
        if status == "FAILED" or vnode.get("mediaErrors"):
            raise RuntimeError(f"Shopify video processing failed: {vnode.get('mediaErrors')}")
        time.sleep(5)

    # 5. Move video to index 2 (3rd gallery slot) when >=2 media items exist so
    # index 0 (hero) and index 1 (collection hover secondary image) remain intact;
    # fall back to index 1 if the product only had 1 media item.
    media_count = product.get("media_count", 0)
    if media_count >= 1:
        target_pos = "2" if media_count >= 2 else "1"
        reorder_mut = """
        mutation productReorderMedia($id: ID!, $moves: [MoveInput!]!) {
          productReorderMedia(id: $id, moves: $moves) {
            job { id }
            mediaUserErrors { field message code }
          }
        }
        """
        r_res = run_graphql(
            reorder_mut,
            {"id": product["id"], "moves": [{"id": video_gid, "newPosition": target_pos}]},
        )
        r_errs = r_res.get("data", {}).get("productReorderMedia", {}).get("mediaUserErrors", [])
        if r_errs:
            logger.warning(f"[{product['handle']}] Reorder to position {target_pos} warning: {r_errs}")

    return video_gid


# ── CI Output & CLI Orchestration ─────────────────────────────────────────────

def write_github_outputs(path_str: str, values: Dict[str, Any]) -> None:
    if not path_str:
        return
    with open(path_str, "a", encoding="utf-8") as f:
        for k, v in values.items():
            f.write(f"{k}={v}\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="Animate 3s Shopify product clips and upload with alt text.")
    ap.add_argument("--count", type=int, default=10, help="Max products to process per run (default: 10)")
    ap.add_argument("--handles", type=str, default="", help="Comma-separated product handles to target")
    ap.add_argument("--min-inventory", type=int, default=20, help="Minimum totalInventory for auto-selection")
    ap.add_argument("--min-price", type=float, default=30.0, help="Minimum product price for auto-selection")
    ap.add_argument("--max-per-category", type=int, default=60, help="Per-category cap out of 250 slots")
    ap.add_argument("--no-recycle", action="store_true", help="Do not delete OOS videos when at 250 limit")
    ap.add_argument("--sync-metafield", action="store_true", help="Sync shop.metafields.custom.video_products only")
    ap.add_argument("--skip-indexing", action="store_true", help="Skip Bing and Google indexing submissions after upload")
    ap.add_argument("--check-slots-only", action="store_true", help="Fast capacity + candidate check only (no Playwright/FFmpeg)")
    ap.add_argument("--dry-run", action="store_true", help="Simulate without mutating Shopify")
    ap.add_argument("--apply", action="store_true", help="Execute deletions and uploads on Shopify")
    ap.add_argument("--github-output", type=str, default="", help="Path to $GITHUB_OUTPUT file")
    args = ap.parse_args()

    is_apply = args.apply and not args.dry_run
    if args.sync_metafield:
        sync_shop_video_metafield()
        return 0
    handles_list = [h.strip() for h in args.handles.split(",") if h.strip()] if args.handles else None

    logger.info("Auditing Shopify video capacity and products...")
    video_files, model_count = fetch_all_hosted_media_files()
    products = fetch_all_products()

    used_slots = len(video_files) + model_count
    free_slots = max(0, MAX_VIDEO_SLOTS - used_slots)
    recyclable = [] if args.no_recycle else find_recyclable_videos(video_files, products)

    candidates = select_candidates(
        products=products,
        count=args.count,
        handles_filter=handles_list,
        min_inventory=args.min_inventory,
        min_price=args.min_price,
        max_per_category=args.max_per_category,
        include_search_signals=not args.check_slots_only,
    )

    possible_slots = free_slots + len(recyclable)
    runnable_count = min(len(candidates), possible_slots)
    should_run = runnable_count > 0

    logger.info(
        f"Capacity: {used_slots}/{MAX_VIDEO_SLOTS} used ({len(video_files)} videos, {model_count} 3D) | "
        f"free={free_slots} | recyclable_oos={len(recyclable)} | eligible_candidates={len(candidates)} | "
        f"runnable={runnable_count}"
    )

    if args.check_slots_only:
        write_github_outputs(
            args.github_output,
            {
                "used_slots": used_slots,
                "free_slots": free_slots,
                "recyclable_oos": len(recyclable),
                "eligible_candidates": len(candidates),
                "available_slots": runnable_count,
                "should_run": "true" if should_run else "false",
            },
        )
        if not should_run:
            logger.info("No available video slots (or no eligible products) — skipping animation job.")
        return 0

    if not should_run:
        logger.info("Nothing to process (0 available/recyclable slots or 0 eligible products).")
        return 0

    targets = candidates[:runnable_count]
    recyclable_queue = list(recyclable)
    remaining_free = free_slots
    uploaded = 0
    failed = 0
    store_url = _get_store_base_url()
    uploaded_urls: List[str] = []

    with tempfile.TemporaryDirectory(prefix="shopify_3s_vid_") as tmp_str:
        tmp_dir = Path(tmp_str)
        for idx, prod in enumerate(targets, 1):
            handle = prod["handle"]
            alt_text = build_video_alt(prod)
            logger.info(
                f"\n[{idx}/{len(targets)}] {prod['title']} ({handle}) | "
                f"inv={prod['total_inventory']} | score={prod.get('_priority_score', '-')}"
            )
            logger.info(f"  Alt ({len(alt_text)} chars): {alt_text}")

            if not is_apply:
                if remaining_free > 0:
                    remaining_free -= 1
                elif recyclable_queue:
                    rec = recyclable_queue.pop(0)
                    logger.info(f"  [DRY-RUN] Would recycle {rec['id']} ({rec['reason']}, handles={rec['handles']}) first.")
                logger.info(f"  [DRY-RUN] Would animate '{prod['images'][0]}' -> 3.0s MP4 and upload to {prod['id']}.")
                uploaded += 1
                uploaded_urls.append(f"{store_url}/products/{handle}")
                continue

            out_3s = tmp_dir / f"{handle}_3s.mp4"
            if not animate_3s_clip(prod["images"][0], prod, out_3s, tmp_dir):
                failed += 1
                continue

            # Just-in-time slot check: only delete an OOS/orphan video once replacement clip is ready
            if remaining_free > 0:
                remaining_free -= 1
            elif recyclable_queue:
                rec = recyclable_queue.pop(0)
                logger.info(f"  Recycling 1 slot via fileDelete: {rec['id']} ({rec['reason']}, handles={rec['handles']})")
                deleted = delete_shopify_files([rec["id"]])
                if deleted < 1:
                    logger.error(f"  ✗ Failed to recycle slot {rec['id']}; skipping upload for '{handle}'.")
                    failed += 1
                    continue
                time.sleep(2)
            else:
                logger.warning(f"  No free or recyclable slots left; stopping.")
                break

            try:
                vid_gid = upload_video_to_product(prod, out_3s, alt_text)
                logger.info(f"  ✓ Uploaded & positioned: {vid_gid}")
                uploaded += 1
                uploaded_urls.append(f"{store_url}/products/{handle}")
            except Exception as exc:
                logger.error(f"  ✗ Shopify upload failed for '{handle}': {exc}")
                failed += 1

    logger.info(f"\nSummary: succeeded={uploaded}, failed={failed}, mode={'APPLY' if is_apply else 'DRY-RUN'}")
    if is_apply and uploaded > 0:
        try:
            sync_shop_video_metafield()
        except Exception as exc:
            logger.warning(f"Non-fatal metafield sync warning: {exc}")
    if uploaded_urls and not args.skip_indexing:
        submit_urls_to_bing_and_google(uploaded_urls, dry_run=not is_apply)
    if args.github_output:
        write_github_outputs(
            args.github_output,
            {
                "uploaded_count": uploaded,
                "uploaded_urls": ",".join(uploaded_urls),
            },
        )
    if is_apply and uploaded == 0 and failed > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
