#!/usr/bin/env python3
"""
Download ALL generated images from your ChatGPT image library.

Uses the undocumented /backend-api/my/recent/image_gen endpoint to enumerate
every image in your library, then downloads them all. Independent of the
conversation export scripts.

Workflow:
1. Close all Chrome windows:
     taskkill /F /IM chrome.exe /T
2. Relaunch Chrome with remote debugging:
     "C:/Program Files/Google/Chrome/Application/chrome.exe" --remote-debugging-port=9222
3. Log into ChatGPT in that Chrome window.
4. Run this script:
     python chatgpt_download_images.py
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
from pathlib import Path

from playwright.sync_api import sync_playwright, Page

OUTPUT_DIR = "chatgpt_images_export"
REQUEST_DELAY_SEC = 0.3
DOWNLOAD_DELAY_SEC = 0.15
BATCH_SIZE = 500        # images per API page request
MAX_DOWNLOAD_RETRIES = 3


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}")


def ensure_output_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def sanitize_filename(s: str) -> str:
    s = re.sub(r'[\x00-\x1f\x7f]+', ' ', s)
    bad = '<>:"/\\|?*'
    for ch in bad:
        s = s.replace(ch, "_")
    return s.strip()[:150]


def extract_auth_token(page: Page) -> str:
    """Extract the ChatGPT access token from the browser session."""
    log("Extracting auth token from browser session...")

    try:
        token = page.evaluate("""
            async () => {
                try {
                    const resp = await fetch('/api/auth/session', {
                        credentials: 'include'
                    });
                    const data = await resp.json();
                    return data.accessToken || '';
                } catch(e) {
                    return '';
                }
            }
        """)
        if token:
            log("Got access token from /api/auth/session.")
            return token
    except Exception as e:
        log(f"  Session endpoint failed: {e}")

    try:
        token = page.evaluate("""
            () => {
                try {
                    if (window.__NEXT_DATA__ &&
                        window.__NEXT_DATA__.props &&
                        window.__NEXT_DATA__.props.pageProps &&
                        window.__NEXT_DATA__.props.pageProps.accessToken) {
                        return window.__NEXT_DATA__.props.pageProps.accessToken;
                    }
                } catch(e) {}
                return '';
            }
        """)
        if token:
            log("Got access token from __NEXT_DATA__.")
            return token
    except Exception:
        pass

    raise RuntimeError(
        "Could not extract auth token. Make sure you are logged into ChatGPT."
    )


def extract_device_id(page: Page) -> str:
    """Try to extract the oai-device-id."""
    try:
        device_id = page.evaluate("""
            () => {
                try {
                    const id = localStorage.getItem('oai-did');
                    if (id) return id;
                } catch(e) {}
                try {
                    const cookies = document.cookie.split(';');
                    for (const c of cookies) {
                        const [name, val] = c.trim().split('=');
                        if (name === 'oai-did') return val;
                    }
                } catch(e) {}
                return '';
            }
        """)
        return device_id or ""
    except Exception:
        return ""


def api_get(page: Page, url: str, token: str, device_id: str = "") -> Any:
    """Make a GET request using the browser's fetch()."""
    headers_obj = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    if device_id:
        headers_obj["oai-device-id"] = device_id

    result = page.evaluate(f"""
        async () => {{
            try {{
                const resp = await fetch("{url}", {{
                    method: "GET",
                    credentials: "include",
                    headers: {json.dumps(headers_obj)}
                }});
                if (!resp.ok) {{
                    return {{
                        "__error": true,
                        "status": resp.status,
                        "statusText": resp.statusText,
                        "body": await resp.text()
                    }};
                }}
                return await resp.json();
            }} catch(e) {{
                return {{"__error": true, "message": e.toString()}};
            }}
        }}
    """)

    if isinstance(result, dict) and result.get("__error"):
        status = result.get("status", "?")
        msg = result.get("statusText", result.get("message", "Unknown error"))
        body = result.get("body", "")[:200]
        raise RuntimeError(f"API error {status}: {msg} | {body}")

    time.sleep(REQUEST_DELAY_SEC)
    return result


def download_image_via_browser(
    page: Page, url: str, save_path: str, token: str, device_id: str = ""
) -> bool:
    """
    Download an image using the browser's fetch() and save to disk.
    Returns True on success.
    """
    headers_obj = {
        "Authorization": f"Bearer {token}",
    }
    if device_id:
        headers_obj["oai-device-id"] = device_id

    for attempt in range(1, MAX_DOWNLOAD_RETRIES + 1):
        try:
            # Use browser fetch to get image as base64
            result = page.evaluate(f"""
                async () => {{
                    try {{
                        const resp = await fetch("{url}", {{
                            credentials: "include",
                            headers: {json.dumps(headers_obj)}
                        }});
                        if (!resp.ok) {{
                            return {{
                                "__error": true,
                                "status": resp.status,
                                "statusText": resp.statusText
                            }};
                        }}
                        const contentType = resp.headers.get('content-type') || '';
                        const blob = await resp.blob();
                        return await new Promise((resolve, reject) => {{
                            const reader = new FileReader();
                            reader.onload = () => resolve({{
                                data: reader.result,
                                contentType: contentType
                            }});
                            reader.onerror = () => reject('FileReader error');
                            reader.readAsDataURL(blob);
                        }});
                    }} catch(e) {{
                        return {{"__error": true, "message": e.toString()}};
                    }}
                }}
            """)

            if isinstance(result, dict) and result.get("__error"):
                if attempt < MAX_DOWNLOAD_RETRIES:
                    time.sleep(1.0 * attempt)
                    continue
                return False

            # Parse the data URL and write to file
            data_url = result.get("data", "")
            if not data_url or "," not in data_url:
                if attempt < MAX_DOWNLOAD_RETRIES:
                    time.sleep(1.0 * attempt)
                    continue
                return False

            import base64
            b64_data = data_url.split(",", 1)[1]
            image_bytes = base64.b64decode(b64_data)

            with open(save_path, "wb") as f:
                f.write(image_bytes)

            return True

        except Exception as e:
            if attempt < MAX_DOWNLOAD_RETRIES:
                time.sleep(1.0 * attempt)
                continue
            log(f"    Download failed after {MAX_DOWNLOAD_RETRIES} attempts: {e}")
            return False

    return False


def fetch_image_library(
    page: Page, token: str, device_id: str, max_images: int = 0
) -> List[Dict[str, Any]]:
    """
    Fetch all image metadata from the ChatGPT image library.
    Uses /backend-api/my/recent/image_gen with pagination.
    """
    log("Fetching image library metadata...")

    all_items: List[Dict[str, Any]] = []
    cursor = None

    while True:
        # Build URL with limit and optional cursor
        limit = min(BATCH_SIZE, max_images - len(all_items)) if max_images > 0 else BATCH_SIZE
        url = f"https://chatgpt.com/backend-api/my/recent/image_gen?limit={limit}"
        if cursor:
            url += f"&after={cursor}"

        log(f"  Fetching batch: {len(all_items)} images so far...")

        try:
            data = api_get(page, url, token, device_id)
        except Exception as e:
            log(f"  ERROR fetching image list: {e}")
            break

        # Extract items from response
        items = []
        if isinstance(data, dict):
            items = data.get("items", data.get("results", []))
            # Also check if data itself is a list
        elif isinstance(data, list):
            items = data

        if not items:
            log("  No more images found.")
            break

        all_items.extend(items)

        # Check if we've hit our limit
        if max_images > 0 and len(all_items) >= max_images:
            all_items = all_items[:max_images]
            break

        # Check for pagination cursor
        next_cursor = None
        if isinstance(data, dict):
            next_cursor = data.get("cursor", data.get("after", None))

        # If no explicit cursor, try to derive from last item
        if not next_cursor and items:
            last_item = items[-1]
            if isinstance(last_item, dict):
                next_cursor = last_item.get("id", last_item.get("cursor"))

        if not next_cursor:
            log("  No pagination cursor; all images fetched.")
            break

        cursor = next_cursor

    log(f"Total images in library: {len(all_items)}")
    return all_items


def get_image_download_url(item: Dict[str, Any]) -> Optional[str]:
    """
    Extract the best download URL from an image metadata item.
    The response structure can vary; try multiple known fields.
    """
    # Direct URL fields
    for key in ("url", "download_url", "image_url", "asset_url"):
        val = item.get(key)
        if val and isinstance(val, str) and val.startswith("http"):
            return val

    # Nested under 'result' or 'image'
    for container_key in ("result", "image", "data"):
        container = item.get(container_key, {})
        if isinstance(container, dict):
            for key in ("url", "download_url", "image_url"):
                val = container.get(key)
                if val and isinstance(val, str) and val.startswith("http"):
                    return val

    # Check asset_pointer pattern (file-service://file-{id})
    asset = item.get("asset_pointer", "")
    if asset.startswith("file-service://"):
        file_id = asset.replace("file-service://", "")
        return f"https://chatgpt.com/backend-api/files/{file_id}/download"

    return None


def get_image_prompt(item: Dict[str, Any]) -> str:
    """Extract the generation prompt from image metadata."""
    for key in ("prompt", "title", "caption", "description"):
        val = item.get(key)
        if val and isinstance(val, str):
            return val.strip()

    # Nested under 'metadata'
    meta = item.get("metadata", {})
    if isinstance(meta, dict):
        for key in ("prompt", "title", "dalle_prompt"):
            val = meta.get(key)
            if val and isinstance(val, str):
                return val.strip()

    return ""


def get_image_extension(item: Dict[str, Any], url: str) -> str:
    """Determine file extension from metadata or URL."""
    # Check content_type
    ct = item.get("content_type", "") or item.get("mime_type", "")
    if "webp" in ct:
        return ".webp"
    if "png" in ct:
        return ".png"
    if "jpeg" in ct or "jpg" in ct:
        return ".jpg"

    # Check URL
    url_lower = url.lower()
    for ext in (".webp", ".png", ".jpg", ".jpeg", ".gif"):
        if ext in url_lower:
            return ext

    # Default: ChatGPT switched to webp in 2024
    return ".webp"


def get_image_timestamp(item: Dict[str, Any]) -> Optional[str]:
    """Extract timestamp from image metadata."""
    for key in ("create_time", "created", "created_at", "timestamp"):
        val = item.get(key)
        if val:
            if isinstance(val, (int, float)):
                try:
                    dt = datetime.fromtimestamp(val, tz=timezone.utc)
                    return dt.strftime("%Y%m%d_%H%M%S")
                except Exception:
                    pass
            elif isinstance(val, str):
                return val[:19].replace(":", "").replace("-", "").replace("T", "_")
    return None


def write_summary(
    output_dir: str,
    total_found: int,
    downloaded: int,
    skipped: int,
    failed: List[str],
    start_time: datetime,
    end_time: datetime,
) -> str:
    summary_path = os.path.join(output_dir, "image_export_summary.txt")
    duration = end_time - start_time

    lines = [
        "=" * 72,
        "CHATGPT IMAGE LIBRARY EXPORT SUMMARY",
        "=" * 72,
        f"Export started:  {start_time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Export finished: {end_time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Duration:        {duration}",
        "",
        f"Images found in library:  {total_found}",
        f"Successfully downloaded:  {downloaded}",
        f"Skipped (already exist):  {skipped}",
        f"Failed downloads:         {len(failed)}",
        "",
    ]

    if failed:
        lines.append("-" * 72)
        lines.append("FAILED DOWNLOADS")
        lines.append("-" * 72)
        for entry in failed:
            lines.append(f"  {entry}")
        lines.append("")

    lines.append("=" * 72)
    lines.append("END OF SUMMARY")
    lines.append("=" * 72)

    report = "\n".join(lines)
    with open(summary_path, "w", encoding="utf-8") as f:
        f.write(report)

    print("\n" + report)
    return summary_path


def main(max_images: int = 0, skip_existing: bool = True) -> None:
    start_time = datetime.now()
    log("Starting ChatGPT image library download...")
    ensure_output_dir(OUTPUT_DIR)

    # Create subdirectory for images
    images_dir = os.path.join(OUTPUT_DIR, "images")
    ensure_output_dir(images_dir)

    downloaded_count = 0
    skipped_count = 0
    failed_list: List[str] = []
    metadata_records: List[Dict[str, Any]] = []

    with sync_playwright() as p:
        log("Connecting to Chrome via CDP at http://127.0.0.1:9222")
        browser = p.chromium.connect_over_cdp("http://127.0.0.1:9222")

        if not browser.contexts:
            raise RuntimeError(
                "No browser contexts found. "
                "Chrome must run with --remote-debugging-port=9222."
            )

        context = browser.contexts[0]
        if not context.pages:
            raise RuntimeError(
                "No tabs found. Open ChatGPT before running this."
            )

        # Find ChatGPT tab
        page = None
        for pg in context.pages:
            try:
                if "chatgpt.com" in pg.url or "chat.openai.com" in pg.url:
                    page = pg
                    break
            except Exception:
                continue
        if not page:
            page = context.pages[0]

        log("Ensure you are logged into ChatGPT in the Chrome window.")
        input("When ready, press ENTER to start...")

        token = extract_auth_token(page)
        device_id = extract_device_id(page)

        # Fetch all image metadata
        items = fetch_image_library(page, token, device_id, max_images)
        if not items:
            log("No images found in library.")
            input("Press ENTER to exit...")
            return

        log(f"Found {len(items)} images. Starting downloads...")

        # Save raw metadata for debugging / reference
        meta_path = os.path.join(OUTPUT_DIR, "image_library_metadata.json")
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2, default=str)
        log(f"Saved raw metadata to {meta_path}")

        for i, item in enumerate(items, start=1):
            img_url = get_image_download_url(item)
            if not img_url:
                log(f"  [{i}/{len(items)}] No download URL found, skipping.")
                failed_list.append(f"Item {i}: no download URL in metadata")
                continue

            prompt = get_image_prompt(item)
            ts = get_image_timestamp(item)
            ext = get_image_extension(item, img_url)

            # Build filename: index_timestamp_prompt.ext
            parts = [f"{i:05d}"]
            if ts:
                parts.append(ts)
            if prompt:
                safe_prompt = sanitize_filename(prompt)[:80]
                parts.append(safe_prompt)

            filename = "_".join(parts) + ext
            save_path = os.path.join(images_dir, filename)

            # Skip if already downloaded
            if skip_existing and os.path.exists(save_path):
                skipped_count += 1
                if i % 50 == 0 or i == len(items):
                    log(f"  [{i}/{len(items)}] Skipping (already exists)")
                continue

            # Download
            success = download_image_via_browser(
                page, img_url, save_path, token, device_id
            )

            if success:
                downloaded_count += 1
                file_size = os.path.getsize(save_path)
                if i % 25 == 0 or i <= 5 or i == len(items):
                    log(f"  [{i}/{len(items)}] Downloaded: {filename} "
                        f"({file_size:,} bytes)")
            else:
                failed_list.append(f"Item {i}: {img_url[:100]}")
                log(f"  [{i}/{len(items)}] FAILED: {img_url[:80]}")

            # Record metadata for CSV
            metadata_records.append({
                "index": i,
                "filename": filename if success else "FAILED",
                "prompt": prompt,
                "timestamp": ts or "",
                "url": img_url,
                "downloaded": success,
            })

            time.sleep(DOWNLOAD_DELAY_SEC)

        log("Closing browser connection.")
        browser.close()

    # Write metadata CSV
    if metadata_records:
        import csv
        csv_path = os.path.join(OUTPUT_DIR, "image_metadata.csv")
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=[
                "index", "filename", "prompt", "timestamp", "url", "downloaded",
            ])
            writer.writeheader()
            writer.writerows(metadata_records)
        log(f"Saved image metadata CSV: {csv_path}")

    # Write summary
    end_time = datetime.now()
    summary_path = write_summary(
        OUTPUT_DIR,
        len(items),
        downloaded_count,
        skipped_count,
        failed_list,
        start_time,
        end_time,
    )
    log(f"Saved summary: {summary_path}")
    log(f"Images saved to: {os.path.abspath(images_dir)}")
    log("All done.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Download all generated images from your ChatGPT library."
    )
    parser.add_argument(
        "-n", "--max",
        type=int,
        default=0,
        help="Max images to download. 0 = all (default).",
    )
    parser.add_argument(
        "--no-skip",
        action="store_true",
        help="Re-download images even if they already exist locally.",
    )
    args = parser.parse_args()

    try:
        main(max_images=args.max, skip_existing=not args.no_skip)
    except Exception as e:
        log(f"FATAL ERROR: {e}")
        import traceback
        traceback.print_exc()
        input("Press ENTER to exit...")
        sys.exit(1)
