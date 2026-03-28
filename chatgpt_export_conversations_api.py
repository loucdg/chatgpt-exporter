#!/usr/bin/env python3
"""
Export ALL non-project ChatGPT conversations using the backend API.

Companion to chatgpt_export_projects_api.py. This script exports root-level
conversations that are NOT in any project.

Workflow:
1. Close all Chrome windows and kill background processes:
     taskkill /F /IM chrome.exe /T
2. Relaunch Chrome with remote debugging:
     "C:/Program Files/Google/Chrome/Application/chrome.exe" --remote-debugging-port=9222
3. Log into ChatGPT in that Chrome window.
4. Run this script:
     python chatgpt_export_conversations_api.py
"""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, Tuple

from playwright.sync_api import sync_playwright, Page

OUTPUT_DIR = "chatgpt_conversations_export_api"
API_BASE = "https://chatgpt.com/backend-api"
REQUEST_DELAY_SEC = 1.0
CONV_PAGE_LIMIT = 100
MAX_RETRIES = 5
RETRY_BASE_DELAY = 5.0


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}")


def ensure_output_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def sha256_of_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_existing_downloads(output_dir: str) -> Dict[str, str]:
    """
    Scan the output directory for previously downloaded JSON files.
    Returns a dict of conversation_id -> json_filename.
    """
    existing = {}
    if not os.path.isdir(output_dir):
        return existing

    for filename in os.listdir(output_dir):
        if not filename.endswith(".json") or filename.startswith("_debug"):
            continue
        filepath = os.path.join(output_dir, filename)
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                data = json.load(f)
            conv_id = data.get("conversation_id", "")
            if conv_id:
                existing[conv_id] = filename
        except Exception:
            continue

    return existing


def sanitize_filename(s: str) -> str:
    # Strip newlines, carriage returns, tabs, and other control characters
    s = re.sub(r'[\x00-\x1f\x7f]+', ' ', s)
    bad = '<>:"/\\|?*'
    for ch in bad:
        s = s.replace(ch, "_")
    return s.strip()[:150]


def iso_now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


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
    """Try to extract the oai-device-id used by ChatGPT."""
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


def api_get(page: Page, endpoint: str, token: str, device_id: str = "") -> Any:
    """
    Make a GET request to the ChatGPT backend API using the browser's fetch().
    Retries on 429 (rate limit) and 5xx errors with exponential backoff.
    """
    url = f"{API_BASE}/{endpoint.lstrip('/')}"

    headers_obj = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    if device_id:
        headers_obj["oai-device-id"] = device_id

    for attempt in range(1, MAX_RETRIES + 1):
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
            status = result.get("status", 0)
            msg = result.get("statusText", result.get("message", "Unknown error"))
            body = result.get("body", "")[:200]

            if isinstance(status, int) and (status == 429 or status >= 500):
                delay = RETRY_BASE_DELAY * (2 ** (attempt - 1))
                log(f"    Rate limited ({status}) on {endpoint}. "
                    f"Waiting {delay:.0f}s (attempt {attempt}/{MAX_RETRIES})...")
                time.sleep(delay)
                continue

            raise RuntimeError(f"API error {status} on {endpoint}: {msg} | {body}")

        time.sleep(REQUEST_DELAY_SEC)
        return result

    raise RuntimeError(
        f"API call to {endpoint} failed after {MAX_RETRIES} retries (rate limited)"
    )


def fetch_all_root_conversations(
    page: Page, token: str, device_id: str,
    max_conversations: int = 0,
) -> List[Dict[str, Any]]:
    """
    Fetch all root (non-project) conversation metadata using offset-based
    pagination. Filters out conversations that belong to a project.
    """
    log("Fetching root conversation list from /backend-api/conversations...")

    conversations = []
    offset = 0

    while True:
        endpoint = f"conversations?offset={offset}&limit={CONV_PAGE_LIMIT}"
        data = api_get(page, endpoint, token, device_id)

        items = data.get("items", [])
        if not items:
            break

        for item in items:
            # Skip conversations that belong to a project/gizmo
            gizmo_id = item.get("gizmo_id") or item.get("conversation_template_id")
            if gizmo_id:
                continue
            conversations.append(item)

        offset += len(items)

        total_available = data.get("total", 0)
        log(f"  Fetched {len(conversations)} root conversations "
            f"(scanned {offset} of ~{total_available} total)...")

        if max_conversations > 0 and len(conversations) >= max_conversations:
            conversations = conversations[:max_conversations]
            break

        # If we got fewer items than the limit, we've reached the end
        if len(items) < CONV_PAGE_LIMIT:
            break

    log(f"Total root conversations found: {len(conversations)}")
    return conversations


def fetch_conversation_detail(
    page: Page, token: str, device_id: str, conversation_id: str
) -> Dict[str, Any]:
    """Fetch the full conversation detail including the message tree."""
    endpoint = f"conversation/{conversation_id}"
    return api_get(page, endpoint, token, device_id)


def extract_messages_from_conversation(
    conv_data: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """
    Extract an ordered list of messages from ChatGPT's conversation tree.
    """
    mapping = conv_data.get("mapping", {})
    if not mapping:
        return []

    # Build parent -> children index
    children_map: Dict[str, List[str]] = {}
    root_id = None

    for node_id, node in mapping.items():
        parent = node.get("parent")
        if parent is None:
            root_id = node_id
        if parent:
            children_map.setdefault(parent, []).append(node_id)

    if not root_id:
        for node_id, node in mapping.items():
            if not node.get("parent"):
                root_id = node_id
                break

    if not root_id:
        return []

    # Walk the active branch using current_node back-trace
    current_node = conv_data.get("current_node", "")
    if current_node and current_node in mapping:
        active_path = []
        node_id = current_node
        while node_id and node_id in mapping:
            active_path.append(node_id)
            node_id = mapping[node_id].get("parent")
        active_path.reverse()
    else:
        active_path = []
        node_id = root_id
        while node_id:
            active_path.append(node_id)
            children = children_map.get(node_id, [])
            node_id = children[0] if children else None

    messages = []
    msg_idx = 0
    for node_id in active_path:
        node = mapping.get(node_id, {})
        message = node.get("message")
        if not message:
            continue

        author = message.get("author", {})
        role = author.get("role", "unknown")

        if role in ("system",):
            continue

        content = message.get("content", {})
        parts = content.get("parts", [])

        text_parts = []
        for part in parts:
            if isinstance(part, str):
                text_parts.append(part)
            elif isinstance(part, dict) and "text" in part:
                text_parts.append(part["text"])

        text = "\n".join(text_parts).strip()

        if not text and role == "tool":
            continue

        messages.append({
            "index": msg_idx,
            "role": role,
            "text": text,
            "message_id": message.get("id", ""),
            "create_time": message.get("create_time"),
        })
        msg_idx += 1

    return messages


def write_verification_summary(
    output_dir: str,
    total_conversations: int,
    total_messages: int,
    empty_conversations: List[str],
    failed_conversations: List[Tuple[str, str]],
    start_time: datetime,
    end_time: datetime,
) -> str:
    summary_path = os.path.join(output_dir, "export_verification_summary.txt")
    duration = end_time - start_time

    lines = [
        "=" * 72,
        "CHATGPT CONVERSATION EXPORT VERIFICATION SUMMARY (API MODE)",
        "=" * 72,
        f"Export started:  {start_time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Export finished: {end_time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Duration:        {duration}",
        "",
        f"Total conversations:  {total_conversations}",
        f"Total messages:       {total_messages}",
        f"Empty conversations:  {len(empty_conversations)}",
        f"Failed conversations: {len(failed_conversations)}",
        "",
    ]

    if empty_conversations:
        lines.append("-" * 72)
        lines.append("CONVERSATIONS WITH 0 MESSAGES (potential issues)")
        lines.append("-" * 72)
        for cid in empty_conversations:
            lines.append(f"  {cid}")
        lines.append("")

    if failed_conversations:
        lines.append("-" * 72)
        lines.append("FAILED CONVERSATIONS (API errors)")
        lines.append("-" * 72)
        for cid, err in failed_conversations:
            lines.append(f"  {cid}: {err}")
        lines.append("")

    lines.append("=" * 72)
    lines.append("END OF SUMMARY")
    lines.append("=" * 72)

    report = "\n".join(lines)

    with open(summary_path, "w", encoding="utf-8") as f:
        f.write(report)

    print("\n" + report)
    return summary_path


def main(max_conversations: int = 0, force: bool = False) -> None:
    start_time = datetime.now()
    log("Starting API-based conversation export (non-project chats)...")
    ensure_output_dir(OUTPUT_DIR)

    csv_path = os.path.join(OUTPUT_DIR, "chatgpt_messages.csv")
    hash_path = os.path.join(OUTPUT_DIR, "chatgpt_conversation_hashes.csv")

    all_rows: List[Dict[str, Any]] = []
    hash_rows: List[Dict[str, Any]] = []
    empty_conversations: List[str] = []
    failed_conversations: List[Tuple[str, str]] = []

    total_conversations = 0
    total_messages = 0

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
        log(f"Device ID: {device_id[:16]}..." if device_id else "No device ID (proceeding without it).")

        # Fetch all root conversations
        conv_list = fetch_all_root_conversations(
            page, token, device_id, max_conversations
        )
        if not conv_list:
            log("No root conversations found.")
            input("Press ENTER to exit...")
            return

        log(f"Found {len(conv_list)} root conversations. Starting extraction...")

        # Scan for previously downloaded conversations
        if force:
            already_downloaded = {}
            log("Force mode: re-downloading all conversations.")
        else:
            already_downloaded = scan_existing_downloads(OUTPUT_DIR)
            if already_downloaded:
                log(f"Found {len(already_downloaded)} previously downloaded "
                    f"conversations. These will be skipped. Use --force to re-download.")
        skipped_count = 0

        for i, conv_meta in enumerate(conv_list, start=1):
            total_conversations += 1

            conv_id = conv_meta.get("id", conv_meta.get("conversation_id", ""))
            conv_title = conv_meta.get("title", f"Untitled_{conv_id[:8]}")

            # Skip if already downloaded
            if conv_id in already_downloaded:
                skipped_count += 1
                if i <= 3 or i == len(conv_list):
                    log(f"[{i}/{len(conv_list)}] Skipping '{conv_title}' (already downloaded)")
                elif i == 4:
                    log(f"... skipping remaining already-downloaded conversations ...")
                continue

            log(f"[{i}/{len(conv_list)}] Fetching '{conv_title}' ({conv_id})")

            try:
                conv_data = fetch_conversation_detail(
                    page, token, device_id, conv_id
                )
            except Exception as e:
                log(f"  ERROR: {e}")
                failed_conversations.append((conv_id, str(e)))
                continue

            messages = extract_messages_from_conversation(conv_data)

            if not messages:
                empty_conversations.append(conv_id)

            total_messages += len(messages)

            chat = {
                "url": f"https://chatgpt.com/c/{conv_id}",
                "conversation_id": conv_id,
                "title": conv_title,
                "create_time": conv_meta.get("create_time"),
                "update_time": conv_meta.get("update_time"),
                "scraped_at_utc": iso_now_utc(),
                "message_count": len(messages),
                "messages": messages,
            }

            safe_title = sanitize_filename(conv_title)
            filename = f"{i:05d}_{safe_title}.json"
            json_path = os.path.join(OUTPUT_DIR, filename)

            with open(json_path, "w", encoding="utf-8") as jf:
                json.dump(chat, jf, ensure_ascii=False, indent=2)

            file_hash = sha256_of_file(json_path)
            hash_rows.append({
                "json_file": filename,
                "conversation_id": conv_id,
                "sha256": file_hash,
                "message_count": len(messages),
                "scraped_at_utc": chat["scraped_at_utc"],
            })

            for msg in messages:
                all_rows.append({
                    "conversation_file": filename,
                    "conversation_id": conv_id,
                    "conversation_title": conv_title,
                    "scraped_at_utc": chat["scraped_at_utc"],
                    "message_index": msg["index"],
                    "role": msg["role"],
                    "text": msg["text"],
                })

            log(f"  Saved: {len(messages)} messages.")

        if skipped_count:
            log(f"Skipped {skipped_count} previously downloaded conversations.")

        log("Closing browser connection.")
        browser.close()

    # Write messages CSV
    if all_rows:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=[
                "conversation_file",
                "conversation_id",
                "conversation_title",
                "scraped_at_utc",
                "message_index",
                "role",
                "text",
            ])
            writer.writeheader()
            writer.writerows(all_rows)
        log(f"Saved messages CSV: {csv_path}")
    else:
        log("No messages extracted.")

    # Write hashes CSV
    if hash_rows:
        with open(hash_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=[
                "json_file",
                "conversation_id",
                "sha256",
                "message_count",
                "scraped_at_utc",
            ])
            writer.writeheader()
            writer.writerows(hash_rows)
        log(f"Saved hashes CSV: {hash_path}")
    else:
        log("No hashes to write.")

    # Write verification summary
    end_time = datetime.now()
    summary_path = write_verification_summary(
        OUTPUT_DIR,
        total_conversations,
        total_messages,
        empty_conversations,
        failed_conversations,
        start_time,
        end_time,
    )
    log(f"Saved verification summary: {summary_path}")

    log("All done.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Export non-project ChatGPT conversations via backend API."
    )
    parser.add_argument(
        "-n", "--max",
        type=int,
        default=0,
        help="Max conversations to export. 0 = all (default).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download all conversations even if already exported.",
    )
    args = parser.parse_args()

    try:
        main(max_conversations=args.max, force=args.force)
    except Exception as e:
        log(f"FATAL ERROR: {e}")
        import traceback
        traceback.print_exc()
        input("Press ENTER to exit...")
        sys.exit(1)
