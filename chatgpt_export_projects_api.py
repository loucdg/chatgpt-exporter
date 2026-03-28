#!/usr/bin/env python3
"""
Export ALL ChatGPT project conversations using the backend API.

Instead of scrolling and scraping the DOM (which misses projects not visible
in the sidebar), this script attaches to a running Chrome instance, extracts
the auth token from the browser session, and calls ChatGPT's internal API
directly. This guarantees every project and every conversation is captured.

Workflow:
1. Close all Chrome windows and kill background processes:
     taskkill /F /IM chrome.exe /T
2. Relaunch Chrome with remote debugging:
     "C:/Program Files/Google/Chrome/Application/chrome.exe" --remote-debugging-port=9222
3. Log into ChatGPT in that Chrome window.
4. Run this script:
     python chatgpt_export_projects_api.py
"""

import argparse
import csv
import hashlib
import json
import os
import sys
import time
import re
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import urljoin

from playwright.sync_api import sync_playwright, Page

OUTPUT_DIR = "chatgpt_projects_export_api"
BASE_URL = "https://chatgpt.com"
API_BASE = "https://chatgpt.com/backend-api"
REQUEST_DELAY_SEC = 1.0    # delay between API calls to avoid rate limits
CONV_PAGE_LIMIT = 50       # conversations per page when listing
MAX_RETRIES = 5            # retries on 429/5xx errors
RETRY_BASE_DELAY = 5.0     # base seconds to wait on 429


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
    Returns a dict of conversation_id -> json_filename for all files
    that contain a valid conversation_id.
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
                # Only read enough to get conversation_id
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
    """
    Extract the ChatGPT access token from the browser session.
    Tries multiple strategies: __Secure-next-auth.session-token cookie,
    localStorage, and the session endpoint.
    """
    log("Extracting auth token from browser session...")

    # Strategy 1: Fetch from the session endpoint (most reliable)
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

    # Strategy 2: Try fetching the access token from __next_f data
    try:
        token = page.evaluate("""
            () => {
                try {
                    // Check for token in window.__NEXT_DATA__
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
        "Could not extract auth token. Make sure you are logged into ChatGPT "
        "in the Chrome window."
    )


def extract_device_id(page: Page) -> str:
    """Try to extract the oai-device-id used by ChatGPT."""
    try:
        device_id = page.evaluate("""
            () => {
                try {
                    // Check localStorage
                    const id = localStorage.getItem('oai-did');
                    if (id) return id;
                } catch(e) {}

                // Check cookies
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


def detect_workspace_ids(page: Page, token: str, device_id: str) -> List[Dict[str, Any]]:
    """
    Detect workspace/account IDs. Team and Enterprise accounts have
    separate account IDs that must be passed via ChatGPT-Account-Id header
    to access team projects.
    """
    log("Detecting workspace/account IDs...")
    workspaces = []

    try:
        result = page.evaluate(f"""
            async () => {{
                try {{
                    const resp = await fetch(
                        "https://chatgpt.com/backend-api/accounts/check/v4-2023-04-27",
                        {{
                            method: "GET",
                            credentials: "include",
                            headers: {{
                                "Authorization": "Bearer {token}",
                                "Content-Type": "application/json"
                            }}
                        }}
                    );
                    if (resp.ok) return await resp.json();
                    return {{"__error": true, "status": resp.status}};
                }} catch(e) {{
                    return {{"__error": true, "message": e.toString()}};
                }}
            }}
        """)

        if isinstance(result, dict) and not result.get("__error"):
            # Save raw response for debugging
            debug_path = os.path.join(OUTPUT_DIR, "_debug_accounts.json")
            with open(debug_path, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2, default=str)
            log(f"  Saved accounts debug to {debug_path}")

            accounts = result.get("accounts", {})
            if isinstance(accounts, dict):
                for acct_id, acct_data in accounts.items():
                    # Skip the 'default' alias; it duplicates a real ID
                    if acct_id == "default":
                        continue
                    if isinstance(acct_data, dict):
                        acct_info = acct_data.get("account", {})
                        name = acct_info.get("name", acct_id)
                    else:
                        name = acct_id
                    workspaces.append({
                        "id": acct_id,
                        "name": name,
                    })

            # Also try account_ordering
            ordering = result.get("account_ordering", [])
            seen_ids = {ws["id"] for ws in workspaces}
            if isinstance(ordering, list):
                for acct_id in ordering:
                    if isinstance(acct_id, str) and acct_id not in seen_ids:
                        workspaces.append({"id": acct_id, "name": acct_id})

    except Exception as e:
        log(f"  Workspace detection error: {e}")

    if workspaces:
        log(f"Found {len(workspaces)} workspace(s):")
        for ws in workspaces:
            log(f"  - {ws['name']} ({ws['id']})")
    else:
        log("No explicit workspaces found (personal account only).")

    return workspaces


def api_get(
    page: Page, endpoint: str, token: str,
    device_id: str = "", account_id: str = "",
) -> Any:
    """
    Make a GET request to the ChatGPT backend API using the browser's
    fetch() so cookies and session context are included automatically.
    Retries on 429 (rate limit) and 5xx errors with exponential backoff.
    Returns parsed JSON response.
    """
    url = f"{API_BASE}/{endpoint.lstrip('/')}"

    headers_obj = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    if device_id:
        headers_obj["oai-device-id"] = device_id
    if account_id:
        headers_obj["ChatGPT-Account-Id"] = account_id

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

            # Retry on 429 (rate limit) or 5xx (server error)
            if isinstance(status, int) and (status == 429 or status >= 500):
                delay = RETRY_BASE_DELAY * (2 ** (attempt - 1))
                log(f"    Rate limited ({status}) on {endpoint}. "
                    f"Waiting {delay:.0f}s (attempt {attempt}/{MAX_RETRIES})...")
                time.sleep(delay)
                continue

            raise RuntimeError(f"API error {status} on {endpoint}: {msg} | {body}")

        # Success
        time.sleep(REQUEST_DELAY_SEC)
        return result

    # All retries exhausted
    raise RuntimeError(
        f"API call to {endpoint} failed after {MAX_RETRIES} retries (rate limited)"
    )


def fetch_all_projects(
    page: Page, token: str, device_id: str,
    workspace_ids: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """
    Fetch ALL projects using multiple discovery strategies:
      1. Probe several known/likely API endpoints for project listings
      2. Paginate the sidebar endpoint with cursor
      3. Scan all conversations for project gizmo_ids (g-p- prefix)
    Dumps raw API responses to a debug file for troubleshooting.
    Returns a list of dicts with 'id' and 'name' keys.
    """
    projects_map: Dict[str, Dict[str, Any]] = {}
    debug_log: List[Dict[str, Any]] = []

    def add_project(gizmo_id: str, name: str, source: str, raw: Any = None):
        if not gizmo_id:
            return
        if gizmo_id not in projects_map:
            projects_map[gizmo_id] = {
                "id": gizmo_id,
                "name": name or f"Project ({gizmo_id[:20]}...)",
                "raw": raw or {},
                "source": source,
            }

    def extract_projects_from_response(data: Any, source: str):
        """Parse projects from various response formats.
        Handles double-nested gizmo structure:
          items[i].gizmo.gizmo.id  (sidebar with conversations_per_gizmo=0)
          items[i].gizmo.id        (sidebar default)
          cuts[i].list.items[i].resource.gizmo.id  (gizmos/mine)
        """
        if not isinstance(data, dict):
            return

        def dig_gizmo(obj: dict) -> None:
            """Recursively find gizmo objects with an 'id' field."""
            gizmo_id = obj.get("id", "")
            display = obj.get("display", {})
            name = display.get("name", "") if isinstance(display, dict) else ""
            if not name:
                name = obj.get("name", obj.get("title", ""))

            if gizmo_id and isinstance(gizmo_id, str):
                add_project(gizmo_id, name, source, obj)

            # Check for nested gizmo object (double nesting)
            inner = obj.get("gizmo")
            if isinstance(inner, dict) and inner.get("id"):
                dig_gizmo(inner)

        # Strategy 1: items/gizmos/results arrays
        for key in ("items", "gizmos", "results", "data"):
            items_list = data.get(key, [])
            if not isinstance(items_list, list):
                continue
            for item in items_list:
                if not isinstance(item, dict):
                    continue
                # Direct item might be a gizmo
                dig_gizmo(item)
                # Or nested under 'gizmo' key
                gizmo_obj = item.get("gizmo")
                if isinstance(gizmo_obj, dict):
                    dig_gizmo(gizmo_obj)
                # Or nested under 'resource.gizmo' (gizmos/mine endpoint)
                resource = item.get("resource", {})
                if isinstance(resource, dict):
                    rg = resource.get("gizmo")
                    if isinstance(rg, dict):
                        dig_gizmo(rg)

        # Strategy 2: cuts[].list.items[].resource.gizmo (gizmos/mine)
        cuts = data.get("cuts", [])
        if isinstance(cuts, list):
            for cut in cuts:
                if not isinstance(cut, dict):
                    continue
                cut_list = cut.get("list", {})
                if isinstance(cut_list, dict):
                    cut_items = cut_list.get("items", [])
                    if isinstance(cut_items, list):
                        for ci in cut_items:
                            if not isinstance(ci, dict):
                                continue
                            resource = ci.get("resource", ci)
                            if isinstance(resource, dict):
                                rg = resource.get("gizmo", resource)
                                if isinstance(rg, dict):
                                    dig_gizmo(rg)

    # ---------------------------------------------------------------
    # Phase 1: Try multiple API endpoints, for each workspace
    # ---------------------------------------------------------------
    log("Phase 1: Probing API endpoints for project listings...")

    # Build list of account IDs to try: empty string (default) + each workspace
    account_ids_to_try = [""]
    if workspace_ids:
        for wid in workspace_ids:
            if wid not in account_ids_to_try:
                account_ids_to_try.append(wid)

    endpoints_to_try = [
        ("gizmos/snorlax/sidebar?conversations_per_gizmo=0", "sidebar"),
        ("gizmos/snorlax/sidebar", "sidebar_default"),
        ("gizmos?type=myprojects", "gizmos_myprojects"),
        ("gizmos/mine", "gizmos_mine"),
        ("gizmos/discovery/projects", "discovery_projects"),
        ("gizmos", "gizmos_root"),
    ]

    for acct_id in account_ids_to_try:
        acct_label = f" (account: {acct_id[:16]}...)" if acct_id else " (default)"
        log(f"  Trying endpoints{acct_label}...")

        for endpoint, source_label in endpoints_to_try:
            before = len(projects_map)
            try:
                data = api_get(page, endpoint, token, device_id, acct_id)
                debug_log.append({
                    "endpoint": endpoint,
                    "account_id": acct_id or "(default)",
                    "source": source_label,
                    "status": "ok",
                    "response_keys": list(data.keys()) if isinstance(data, dict) else str(type(data)),
                    "response_preview": json.dumps(data, default=str)[:2000],
                })
                extract_projects_from_response(data, source_label)
                after = len(projects_map)
                if after > before:
                    log(f"    {endpoint}: +{after - before} new ({after} total)")
            except Exception as e:
                debug_log.append({
                    "endpoint": endpoint,
                    "account_id": acct_id or "(default)",
                    "source": source_label,
                    "status": "error",
                    "error": str(e),
                })

        # Paginate the sidebar for this account
        cursor = None
        try:
            data = api_get(
                page, "gizmos/snorlax/sidebar?conversations_per_gizmo=0",
                token, device_id, acct_id,
            )
            cursor = data.get("cursor") if isinstance(data, dict) else None
            extract_projects_from_response(data, "sidebar_page")
        except Exception:
            pass

        page_num = 1
        while cursor:
            page_num += 1
            endpoint = f"gizmos/snorlax/sidebar?conversations_per_gizmo=0&cursor={cursor}"
            before = len(projects_map)
            try:
                data = api_get(page, endpoint, token, device_id, acct_id)
                extract_projects_from_response(data, f"sidebar_page_{page_num}")
                after = len(projects_map)
                if after > before:
                    log(f"    Sidebar page {page_num}: +{after - before} ({after} total)")
                cursor = data.get("cursor") if isinstance(data, dict) else None
                if after == before:
                    break
            except Exception:
                break

    log(f"Phase 1 complete: {len(projects_map)} gizmos from API endpoints.")

    # ---------------------------------------------------------------
    # Phase 2: Scan all conversations for project gizmo_ids
    # ---------------------------------------------------------------
    log("Phase 2: Scanning conversations for project IDs...")
    offset = 0
    scan_limit = 100
    discovered_ids: set = set()

    while True:
        endpoint = f"conversations?offset={offset}&limit={scan_limit}"
        try:
            data = api_get(page, endpoint, token, device_id)
        except Exception as e:
            log(f"  Conversation scan error at offset {offset}: {e}")
            break

        items = data.get("items", []) if isinstance(data, dict) else []
        if not items:
            break

        for conv in items:
            gid = conv.get("gizmo_id") or conv.get("conversation_template_id") or ""
            if gid and gid not in projects_map:
                discovered_ids.add(gid)

        offset += len(items)
        total = data.get("total", 0) if isinstance(data, dict) else 0
        log(f"  Scanned {offset} conversations "
            f"(~{total} total), {len(discovered_ids)} new IDs found")

        if len(items) < scan_limit:
            break

    # Fetch metadata for newly discovered IDs
    if discovered_ids:
        log(f"Phase 2: Fetching metadata for {len(discovered_ids)} new gizmo IDs...")
        for gid in sorted(discovered_ids):
            try:
                gizmo_data = api_get(page, f"gizmos/{gid}", token, device_id)
                gizmo = gizmo_data.get("gizmo", gizmo_data)
                display = gizmo.get("display", {})
                name = display.get("name", "") if isinstance(display, dict) else ""
                if not name:
                    name = gizmo.get("name", gizmo.get("title", ""))
                add_project(gid, name, "conversation_scan", gizmo)
                log(f"    Resolved: {gid} = '{projects_map[gid]['name']}'")
            except Exception as e:
                add_project(gid, "", "conversation_scan")
                log(f"    Could not fetch metadata for {gid}: {e}")

    # ---------------------------------------------------------------
    # Save debug dump
    # ---------------------------------------------------------------
    debug_path = os.path.join(OUTPUT_DIR, "_debug_api_responses.json")
    with open(debug_path, "w", encoding="utf-8") as f:
        json.dump(debug_log, f, ensure_ascii=False, indent=2, default=str)
    log(f"Saved API debug dump to {debug_path}")

    # ---------------------------------------------------------------
    # Separate projects (g-p-) from custom GPTs (g- without -p-)
    # ---------------------------------------------------------------
    all_gizmos = list(projects_map.values())
    projects_only = [p for p in all_gizmos if p["id"].startswith("g-p-")]
    gpts_only = [p for p in all_gizmos if not p["id"].startswith("g-p-")]

    log(f"Total gizmos found: {len(all_gizmos)}")
    log(f"  Projects (g-p-): {len(projects_only)}")
    log(f"  Custom GPTs:     {len(gpts_only)}")

    if gpts_only:
        log("Custom GPTs found (not exported by default):")
        for g in sorted(gpts_only, key=lambda x: x["name"].lower()):
            log(f"    {g['name']} ({g['id']})")

    if not projects_only:
        log("WARNING: No projects with g-p- prefix found.")
        log("This may mean your projects use a different ID format.")
        log("Falling back to all gizmos. Check _debug_api_responses.json "
            "for raw API output.")
        projects_only = all_gizmos

    # Sort by name
    projects_only.sort(key=lambda p: p.get("name", "").lower())
    return projects_only


def fetch_project_conversations(
    page: Page, token: str, device_id: str, gizmo_id: str
) -> List[Dict[str, Any]]:
    """
    Fetch all conversation metadata for a specific project using
    cursor-based pagination.
    Returns list of conversation metadata dicts.
    """
    conversations = []
    cursor = "0"

    while True:
        endpoint = f"gizmos/{gizmo_id}/conversations?cursor={cursor}"
        data = api_get(page, endpoint, token, device_id)

        items = data.get("items", [])
        conversations.extend(items)

        # Check for next page
        next_cursor = data.get("cursor")
        if not next_cursor or not items:
            break
        cursor = str(next_cursor)

        log(f"    Paginating project conversations: {len(conversations)} so far...")

    return conversations


def fetch_conversation_detail(
    page: Page, token: str, device_id: str, conversation_id: str
) -> Dict[str, Any]:
    """
    Fetch the full conversation detail including the message tree.
    """
    endpoint = f"conversation/{conversation_id}"
    return api_get(page, endpoint, token, device_id)


def extract_messages_from_conversation(
    conv_data: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """
    Extract an ordered list of messages from ChatGPT's conversation tree
    structure. The API returns a 'mapping' dict of node_id -> node, and
    a 'current_node' pointer. We walk the tree from root to current_node.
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
        # Fallback: find node with no parent
        for node_id, node in mapping.items():
            if not node.get("parent"):
                root_id = node_id
                break

    if not root_id:
        return []

    # Walk the active branch using current_node back-trace
    current_node = conv_data.get("current_node", "")
    if current_node and current_node in mapping:
        # Build the active path by walking backwards from current_node
        active_path = []
        node_id = current_node
        while node_id and node_id in mapping:
            active_path.append(node_id)
            node_id = mapping[node_id].get("parent")
        active_path.reverse()
    else:
        # Fallback: DFS following first child at each level
        active_path = []
        node_id = root_id
        while node_id:
            active_path.append(node_id)
            children = children_map.get(node_id, [])
            if children:
                node_id = children[0]
            else:
                node_id = None

    # Extract messages from the active path
    messages = []
    msg_idx = 0
    for node_id in active_path:
        node = mapping.get(node_id, {})
        message = node.get("message")
        if not message:
            continue

        author = message.get("author", {})
        role = author.get("role", "unknown")

        # Skip system messages and tool results unless they have visible content
        if role in ("system",):
            continue

        content = message.get("content", {})
        content_type = content.get("content_type", "")
        parts = content.get("parts", [])

        text_parts = []
        for part in parts:
            if isinstance(part, str):
                text_parts.append(part)
            elif isinstance(part, dict):
                # Could be an image, code block, etc.
                if "text" in part:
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
    project_summary: List[Dict[str, Any]],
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
        "CHATGPT PROJECT EXPORT VERIFICATION SUMMARY (API MODE)",
        "=" * 72,
        f"Export started:  {start_time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Export finished: {end_time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Duration:        {duration}",
        "",
        f"Total projects:       {len(project_summary)}",
        f"Total conversations:  {total_conversations}",
        f"Total messages:       {total_messages}",
        f"Empty conversations:  {len(empty_conversations)}",
        f"Failed conversations: {len(failed_conversations)}",
        "",
        "-" * 72,
        "PER-PROJECT BREAKDOWN",
        "-" * 72,
    ]

    for ps in project_summary:
        lines.append(
            f"  [{ps['project_number']:3d}] {ps['project_name']:<50s}  "
            f"convs: {ps['conversation_count']:4d}  "
            f"msgs: {ps['message_count']:6d}"
        )
        lines.append(f"        Gizmo ID: {ps['gizmo_id']}")
        lines.append("")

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


def write_project_summary_csv(
    output_dir: str,
    project_summary: List[Dict[str, Any]],
) -> str:
    csv_path = os.path.join(output_dir, "project_summary.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=[
            "project_number",
            "project_name",
            "gizmo_id",
            "conversation_count",
            "message_count",
        ])
        writer.writeheader()
        writer.writerows(project_summary)
    return csv_path


def main(project_selection: Optional[int] = None, force: bool = False) -> None:
    start_time = datetime.now()
    log("Starting API-based project export...")
    ensure_output_dir(OUTPUT_DIR)

    messages_csv = os.path.join(OUTPUT_DIR, "projects_all_messages.csv")
    hashes_csv = os.path.join(OUTPUT_DIR, "projects_all_hashes.csv")

    all_rows: List[Dict[str, Any]] = []
    hash_rows: List[Dict[str, Any]] = []
    project_summary: List[Dict[str, Any]] = []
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

        # Find a ChatGPT tab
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

        # Extract auth credentials
        token = extract_auth_token(page)
        device_id = extract_device_id(page)
        log(f"Device ID: {device_id[:16]}..." if device_id else "No device ID found (proceeding without it).")

        # Detect workspaces (team/enterprise accounts)
        workspaces = detect_workspace_ids(page, token, device_id)
        workspace_ids = [ws["id"] for ws in workspaces]

        # Fetch all projects
        projects = fetch_all_projects(page, token, device_id, workspace_ids)
        if not projects:
            log("No projects found. Verify you have projects in ChatGPT.")
            input("Press ENTER to exit...")
            return

        # Display discovered projects
        print("\n" + "=" * 60)
        print(f"DISCOVERED PROJECTS ({len(projects)} total)")
        print("=" * 60)
        for idx, proj in enumerate(projects, 1):
            src = proj.get("source", "")
            tag = f" [{src}]" if "conversation_scan" in src else ""
            print(f"  {idx:3d}. {proj['name']}{tag}")
            print(f"       ID: {proj['id']}")
        print()
        print(f"  0 = Export ALL {len(projects)} projects")
        print("=" * 60)
        print()
        print("NOTE: Check _debug_api_responses.json if projects are missing.")

        # Project selection
        if project_selection is not None:
            choice = project_selection
            log(f"Project selection provided via CLI: {choice}")
        else:
            selection = input(
                "Enter project number to export (or 0 for all): "
            ).strip()
            try:
                choice = int(selection)
            except ValueError:
                choice = 0

        if choice < 0 or choice > len(projects):
            log(f"Invalid selection '{choice}'. Defaulting to all projects.")
            choice = 0

        if choice == 0:
            selected_projects = projects
            log(f"Exporting ALL {len(selected_projects)} projects...")
        else:
            selected_projects = [projects[choice - 1]]
            log(f"Exporting project {choice}: {selected_projects[0]['name']}")

        project_counter = 0
        conversation_counter = 0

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

        for proj in selected_projects:
            project_counter += 1
            gizmo_id = proj["id"]
            project_name = proj["name"]

            log(f"Processing project {project_counter}/{len(selected_projects)}: "
                f"'{project_name}' ({gizmo_id})")

            # Fetch all conversations for this project
            try:
                conv_list = fetch_project_conversations(
                    page, token, device_id, gizmo_id
                )
            except Exception as e:
                log(f"  ERROR fetching conversation list: {e}")
                conv_list = []

            log(f"  Found {len(conv_list)} conversations in project.")

            project_msg_count = 0

            for i, conv_meta in enumerate(conv_list, start=1):
                conversation_counter += 1
                total_conversations += 1

                conv_id = conv_meta.get("id", conv_meta.get("conversation_id", ""))
                conv_title = conv_meta.get("title", f"Untitled_{conv_id[:8]}")

                # Skip if already downloaded
                if conv_id in already_downloaded:
                    skipped_count += 1
                    if i <= 3 or i == len(conv_list):
                        log(f"  [{i}/{len(conv_list)}] Skipping '{conv_title}' (already downloaded)")
                    elif i == 4:
                        log(f"  ... skipping remaining already-downloaded conversations ...")
                    continue

                log(f"  [{i}/{len(conv_list)}] Fetching '{conv_title}' ({conv_id})")

                # Fetch full conversation detail
                try:
                    conv_data = fetch_conversation_detail(
                        page, token, device_id, conv_id
                    )
                except Exception as e:
                    log(f"    ERROR: {e}")
                    failed_conversations.append((conv_id, str(e)))
                    continue

                # Extract messages from the tree
                messages = extract_messages_from_conversation(conv_data)

                if not messages:
                    empty_conversations.append(conv_id)

                project_msg_count += len(messages)
                total_messages += len(messages)

                # Build output record
                chat = {
                    "url": f"{BASE_URL}/g/{gizmo_id}/c/{conv_id}",
                    "conversation_id": conv_id,
                    "project_name": project_name,
                    "gizmo_id": gizmo_id,
                    "title": conv_title,
                    "create_time": conv_meta.get("create_time"),
                    "update_time": conv_meta.get("update_time"),
                    "scraped_at_utc": iso_now_utc(),
                    "message_count": len(messages),
                    "messages": messages,
                }

                safe_title = sanitize_filename(conv_title)
                json_file = f"{conversation_counter:05d}_{safe_title}.json"
                json_path = os.path.join(OUTPUT_DIR, json_file)

                with open(json_path, "w", encoding="utf-8") as jf:
                    json.dump(chat, jf, ensure_ascii=False, indent=2)

                file_hash = sha256_of_file(json_path)

                hash_rows.append({
                    "json_file": json_file,
                    "project_name": project_name,
                    "gizmo_id": gizmo_id,
                    "conversation_id": conv_id,
                    "sha256": file_hash,
                    "message_count": len(messages),
                    "scraped_at_utc": chat["scraped_at_utc"],
                })

                for msg in messages:
                    all_rows.append({
                        "project_name": project_name,
                        "gizmo_id": gizmo_id,
                        "conversation_id": conv_id,
                        "chat_file": json_file,
                        "chat_title": conv_title,
                        "scraped_at_utc": chat["scraped_at_utc"],
                        "message_index": msg["index"],
                        "role": msg["role"],
                        "text": msg["text"],
                    })

                log(f"    Saved: {len(messages)} messages.")

            project_summary.append({
                "project_number": project_counter,
                "project_name": project_name,
                "gizmo_id": gizmo_id,
                "conversation_count": len(conv_list),
                "message_count": project_msg_count,
            })

            log(f"  Project '{project_name}' complete: "
                f"{len(conv_list)} conversations, {project_msg_count} messages.")

        if skipped_count:
            log(f"Skipped {skipped_count} previously downloaded conversations.")

        log("Closing browser connection.")
        browser.close()

    # Write messages CSV
    if all_rows:
        with open(messages_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=[
                "project_name",
                "gizmo_id",
                "conversation_id",
                "chat_file",
                "chat_title",
                "scraped_at_utc",
                "message_index",
                "role",
                "text",
            ])
            writer.writeheader()
            writer.writerows(all_rows)
        log(f"Saved messages CSV: {messages_csv}")
    else:
        log("No messages extracted. Messages CSV will be empty.")

    # Write hashes CSV
    if hash_rows:
        with open(hashes_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=[
                "json_file",
                "project_name",
                "gizmo_id",
                "conversation_id",
                "sha256",
                "message_count",
                "scraped_at_utc",
            ])
            writer.writeheader()
            writer.writerows(hash_rows)
        log(f"Saved hashes CSV: {hashes_csv}")
    else:
        log("No JSON files hashed. Hash CSV will be empty.")

    # Write project summary CSV
    summary_csv_path = write_project_summary_csv(OUTPUT_DIR, project_summary)
    log(f"Saved project summary CSV: {summary_csv_path}")

    # Write verification summary
    end_time = datetime.now()
    summary_path = write_verification_summary(
        OUTPUT_DIR,
        project_summary,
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
        description="Export ChatGPT project conversations via backend API."
    )
    parser.add_argument(
        "-p", "--project",
        type=int,
        default=None,
        help="Project number to export (shown after discovery). "
             "0 = all projects. Omit for interactive prompt.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-download all conversations even if already exported.",
    )
    args = parser.parse_args()

    try:
        main(project_selection=args.project, force=args.force)
    except Exception as e:
        log(f"FATAL ERROR: {e}")
        import traceback
        traceback.print_exc()
        input("Press ENTER to exit...")
        sys.exit(1)
