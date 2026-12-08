#!/usr/bin/env python3
"""
deploy_dawn_size_chart_sections.py — Upload standard Dawn collection-list and featured-collection
templates to the live theme and assign all 37 size chart pages to their matching template.
"""

import json
import time
import re
import os
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from pathlib import Path

env_path = Path(r"c:\Users\USER\Downloads\Shopify_Claude\Shopify_Claude\repos\meeeshop-seo\meeeshop-seo\.env")
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ[k.strip()] = v.strip().strip('"')

import sys
sys.path.insert(0, r'c:\Users\USER\Downloads\Shopify_Claude\Shopify_Claude\repos\meeeshop-seo\meeeshop-seo\scripts')
from secrets_manager import get_all_secrets
secrets = get_all_secrets()
shop = secrets.get("SHOPIFY_STORE")
token = secrets.get("SHOPIFY_ACCESS_TOKEN")
live_id = secrets.get("LIVE_THEME_ID")

session = requests.Session()
retries = Retry(total=5, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
session.mount("https://", HTTPAdapter(max_retries=retries))
session.headers.update({"X-Shopify-Access-Token": token, "Content-Type": "application/json"})

def generate_template_json(category_type, featured_col, col_list, featured_title="Trending In-Stock Styles"):
    kw_map = {
        "denim": "jean,denim,pant,short,legging,jogger",
        "dress": "dress,romper,jumpsuit,skirt",
        "active": "legging,jogger,active,short",
        "tops": "top,blouse,shirt,poncho,cardigan",
    }
    cat_kw = kw_map.get(category_type, "top,blouse,shirt,poncho,cardigan")
    # Generate collection-list blocks
    blocks = {}
    block_order = []
    for idx, col_handle in enumerate(col_list, 1):
        bid = f"collection_{idx}"
        blocks[bid] = {
            "type": "featured_collection",
            "settings": {
                "collection": col_handle
            }
        }
        block_order.append(bid)

    template_data = {
        "sections": {
            "main": {
                "type": "main-page",
                "settings": {
                    "padding_top": 28,
                    "padding_bottom": 28
                }
            },
            "meee_video_showcase": {
                "type": "meee-video-showcase",
                "settings": {
                    "heading": "See Trending Styles in Motion",
                    "subheading": "Watch 3-second fit previews — tap any video to shop.",
                    "heading_size": "h2",
                    "max_videos": 4,
                    "columns_desktop": 4,
                    "category_keywords": cat_kw,
                    "color_scheme": "scheme-1",
                    "padding_top": 24,
                    "padding_bottom": 28
                }
            },
            "collection_list": {
                "type": "collection-list",
                "blocks": blocks,
                "block_order": block_order,
                "settings": {
                    "title": "Explore Our In-Stock Collections",
                    "heading_size": "h2",
                    "image_ratio": "portrait",
                    "columns_desktop": len(col_list),
                    "color_scheme": "background-1",
                    "show_view_all": True,
                    "columns_mobile": "2",
                    "swipe_on_mobile": True,
                    "padding_top": 28,
                    "padding_bottom": 28
                }
            },
            "featured_collection": {
                "type": "featured-collection",
                "settings": {
                    "collection": featured_col,
                    "products_to_show": 8,
                    "title": featured_title,
                    "heading_size": "h2",
                    "description": "True-to-size fit with everyday free US shipping & 7-day returns.",
                    "show_description": True,
                    "description_style": "body",
                    "columns_desktop": 4,
                    "enable_desktop_slider": True,
                    "full_width": False,
                    "show_view_all": True,
                    "view_all_style": "solid",
                    "color_scheme": "background-1",
                    "image_ratio": "adapt",
                    "image_shape": "default",
                    "show_secondary_image": True,
                    "show_vendor": False,
                    "show_rating": False,
                    "quick_add": "none",
                    "columns_mobile": "2",
                    "swipe_on_mobile": True,
                    "padding_top": 28,
                    "padding_bottom": 36
                }
            }
        },
        "order": [
            "main",
            "meee_video_showcase",
            "collection_list",
            "featured_collection"
        ]
    }
    return json.dumps(template_data, indent=2)

# Configurations for standard categories
CATEGORY_TEMPLATES = {
    "size-chart-tops": {
        "featured_col": "womens-tops",
        "col_list": ["womens-tops", "womens-pants-leggings", "womens-curvy-plus-size-clothing", "womens-outerwear"],
        "title": "Trending In-Stock Tops & Everyday Styles"
    },
    "size-chart-dresses": {
        "featured_col": "womens-dresses",
        "col_list": ["womens-dresses", "womens-casual-dresses", "midi-dresses", "womens-tops"],
        "title": "Trending In-Stock Dresses & Outfits"
    },
    "size-chart-denim": {
        "featured_col": "womens-jeans",
        "col_list": ["womens-jeans", "wide-leg-jeans", "womens-shorts", "womens-new-denim"],
        "title": "Trending In-Stock Jeans & Denim"
    },
    "size-chart-active": {
        "featured_col": "womens-activewear",
        "col_list": ["womens-activewear", "womens-pants-leggings", "womens-tops", "womens-best-selling-collection"],
        "title": "Trending In-Stock Activewear & Leggings"
    }
}

# Brand templates in live theme to update
BRAND_TEMPLATES = {
    "zenana-brand-size-chart": {
        "featured_col": "womens-tops",
        "col_list": ["womens-tops", "womens-pants-leggings", "womens-curvy-plus-size-clothing", "womens-outerwear"],
        "title": "Shop True-to-Size Tops, Layers & Leggings"
    },
    "mustard-seed-size-chart": {
        "featured_col": "womens-dresses",
        "col_list": ["womens-dresses", "womens-casual-dresses", "womens-tops", "womens-curvy-plus-size-clothing"],
        "title": "Shop Trending Dresses & Boho Styles"
    },
    "bibi-clothing-size-chart": {
        "featured_col": "womens-dresses",
        "col_list": ["womens-dresses", "womens-casual-dresses", "womens-tops", "womens-curvy-plus-size-clothing"],
        "title": "Shop BiBi Inspired Dresses & Tops"
    },
    "orange-farm-clothing-size": {
        "featured_col": "orange-farm-womens-clothing",
        "col_list": ["orange-farm-womens-clothing", "womens-tops", "womens-pants-leggings", "womens-curvy-plus-size-clothing"],
        "title": "Shop Orange Farm Clothing Collection"
    },
    "kancan-brand-size-chart": {
        "featured_col": "womens-jeans",
        "col_list": ["womens-jeans", "wide-leg-jeans", "womens-shorts", "womens-new-denim"],
        "title": "Shop True-to-Size Stretch Jeans & Denim"
    },
    "vervet-size-chart": {
        "featured_col": "womens-jeans",
        "col_list": ["womens-jeans", "wide-leg-jeans", "womens-shorts", "womens-tops"],
        "title": "Shop Vervet & Flying Monkey Jeans"
    },
    "flying-monkey-size-chart": {
        "featured_col": "womens-jeans",
        "col_list": ["womens-jeans", "wide-leg-jeans", "womens-shorts", "womens-tops"],
        "title": "Shop Flying Monkey & Denim Jeans"
    },
    "acting-pro-size-chart": {
        "featured_col": "womens-tops",
        "col_list": ["womens-tops", "womens-pants-leggings", "womens-curvy-plus-size-clothing", "womens-best-selling-collection"],
        "title": "Shop Tops & Everyday Essentials"
    },
    "emory-park-size-chart": {
        "featured_col": "womens-dresses",
        "col_list": ["womens-dresses", "womens-casual-dresses", "womens-tops", "womens-best-selling-collection"],
        "title": "Shop Emory Park Inspired Dresses & Styles"
    },
    "heyson-brand-size-chart": {
        "featured_col": "womens-tops",
        "col_list": ["womens-tops", "womens-pants-leggings", "womens-curvy-plus-size-clothing", "womens-outerwear"],
        "title": "Shop Heyson Inspired Tops & Layers"
    },
    "hyfve-brand-size-chart": {
        "featured_col": "womens-dresses",
        "col_list": ["womens-dresses", "womens-casual-dresses", "womens-tops", "womens-best-selling-collection"],
        "title": "Shop HYFVE Inspired Dresses & Tops"
    },
    "le-lis-brand-size-chart": {
        "featured_col": "womens-dresses",
        "col_list": ["womens-dresses", "womens-casual-dresses", "womens-tops", "womens-best-selling-collection"],
        "title": "Shop Le Lis Inspired Fashion"
    },
    "lilou-brand-size-chart": {
        "featured_col": "womens-tops",
        "col_list": ["womens-tops", "womens-dresses", "womens-pants-leggings", "womens-best-selling-collection"],
        "title": "Shop Lilou Inspired Styles"
    },
    "one-only-collective-size": {
        "featured_col": "womens-dresses",
        "col_list": ["womens-dresses", "womens-tops", "womens-pants-leggings", "womens-best-selling-collection"],
        "title": "Shop One & Only Collective Styles"
    },
    "vibrant-miu-size-chart": {
        "featured_col": "womens-jeans",
        "col_list": ["womens-jeans", "wide-leg-jeans", "womens-shorts", "womens-tops"],
        "title": "Shop Vibrant M.i.U Jeans & Denim"
    }
}

print("=== 1. UPLOADING DAWN TEMPLATES TO LIVE THEME ===", flush=True)

all_templates_to_upload = {**CATEGORY_TEMPLATES, **BRAND_TEMPLATES}
for tpl_suffix, cfg in all_templates_to_upload.items():
    tpl_key = f"templates/page.{tpl_suffix}.json"
    tpl_content = generate_template_json(
        tpl_suffix,
        cfg["featured_col"],
        cfg["col_list"],
        cfg["title"]
    )
    
    upload_payload = {
        "asset": {
            "key": tpl_key,
            "value": tpl_content
        }
    }
    asset_url = f"https://{shop}/admin/api/2024-10/themes/{live_id}/assets.json"
    resp = session.put(asset_url, json=upload_payload, timeout=20)
    if resp.status_code == 200:
        print(f"SUCCESS: Uploaded template: {tpl_key} (collection-list: {len(cfg['col_list'])} cols, featured: {cfg['featured_col']})", flush=True)
    else:
        print(f"FAILED to upload {tpl_key}: {resp.status_code} - {resp.text}", flush=True)
    time.sleep(0.3)

print("\n=== 2. ASSIGNING TEMPLATES AND CLEANING BODY HTML ACROSS 37 PAGES ===", flush=True)

# Function to determine best template suffix for a page handle
def get_target_suffix(handle, current_suffix):
    # If brand template exists in BRAND_TEMPLATES, use it
    if current_suffix in BRAND_TEMPLATES:
        return current_suffix
    
    h = handle.lower()
    if any(k in h for k in ["denim", "jean", "kancan", "vervet", "flying-monkey", "vibrant", "artemis"]):
        return "size-chart-denim"
    elif any(k in h for k in ["dress", "melrose", "mustard", "bibi", "gilli", "blue-b", "very-j", "davi", "emory", "hyfve", "jade", "la-miel", "le-lis", "lumiere", "lotus", "one-and-only"]):
        return "size-chart-dresses"
    elif any(k in h for k in ["active", "mono-b", "otos"]):
        return "size-chart-active"
    else:
        return "size-chart-tops"

def clean_page_body_for_dawn_sections(html):
    # Strip static product cards showcase so it doesn't duplicate native Dawn featured-collection section
    html = re.sub(r'<div\s+class=["\']meee-featured-showcase["\'][\s\S]*?<\/div>\s*<\/div>', '', html, flags=re.IGNORECASE)
    # Remove ShopifyBuy scripts & collection component divs
    html = re.sub(r'<script\b[^>]*>(?:(?!<\/script>)[\s\S])*ShopifyBuy[\s\S]*?<\/script>', '', html, flags=re.IGNORECASE)
    html = re.sub(r'<div\s+id=["\']collection-component-[^"\']+["\']>\s*<\/div>', '', html, flags=re.IGNORECASE)
    return html.strip()

pages_resp = session.get(f"https://{shop}/admin/api/2024-10/pages.json?limit=250&fields=id,handle,title,template_suffix", timeout=30).json()
pages = pages_resp.get("pages", [])
size_pages = [p for p in pages if any(t in p.get("handle", "") for t in ["size", "sizing", "chart"])]

success_cnt = 0
for idx, p in enumerate(size_pages, 1):
    pid = p["id"]
    handle = p.get("handle", "")
    title = p.get("title", "")
    current_suffix = p.get("template_suffix", "")
    
    target_suffix = get_target_suffix(handle, current_suffix)
    
    # Fetch page body, clean it, and update template_suffix
    p_data = session.get(f"https://{shop}/admin/api/2024-10/pages/{pid}.json", timeout=20).json().get("page", {})
    body = p_data.get("body_html", "")
    clean_body = clean_page_body_for_dawn_sections(body)
    
    update_payload = {
        "page": {
            "id": pid,
            "template_suffix": target_suffix,
            "body_html": clean_body
        }
    }
    
    put_resp = session.put(f"https://{shop}/admin/api/2024-10/pages/{pid}.json", json=update_payload, timeout=20)
    if put_resp.status_code == 200:
        success_cnt += 1
        print(f"[{idx}/{len(size_pages)}] SUCCESS: '{title}' -> Template: '{target_suffix}'", flush=True)
    else:
        print(f"[{idx}/{len(size_pages)}] ERROR: '{title}' - {put_resp.status_code}", flush=True)
    
    time.sleep(0.4)

print(f"\nALL COMPLETED: Successfully updated {success_cnt}/{len(size_pages)} size chart pages with native Dawn sections.", flush=True)
