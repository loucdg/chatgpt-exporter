# chatgpt-forensic-exporter

Export, archive, and forensically preserve your entire ChatGPT history: conversations, projects, generated images, and formatted PDF transcripts, with SHA-256 integrity hashing and verification.

## Why This Exists

OpenAI's built-in export takes 24-48 hours, delivers a single JSON blob, and excludes images. The ChatGPT sidebar only shows recently active projects, hiding the rest. This toolkit uses ChatGPT's internal backend API to enumerate **every** conversation and project in your account, download full message histories, and produce forensically sound exports with per-file integrity hashes.

Built for:
- **Digital forensics practitioners** who need evidence-grade collection with chain-of-custody documentation
- **Legal and compliance teams** requiring defensible exports of AI-assisted work product
- **Anyone** who wants a complete, verifiable backup of their ChatGPT data

## Features

- **Full project discovery** via multi-phase API enumeration (sidebar pagination + conversation scan fallback)
- **Complete message extraction** from ChatGPT's tree-structured conversation format, including edit branches
- **Team/workspace support** with automatic account detection for ChatGPT Team and Enterprise plans
- **SHA-256 hashing** of every exported file for integrity verification
- **Post-export verification** script to validate all hashes against the manifest
- **Resume support**: re-run after interruption and only new conversations are downloaded
- **Rate limit handling**: automatic retry with exponential backoff on 429 errors
- **PDF conversion** of exported conversations for legal review
- **Per-file JSON exports** with metadata (timestamps, conversation IDs, project associations)
- **CSV rollups** for bulk analysis across all conversations
- **Verification summaries** documenting export scope, timing, and any gaps
- **Image library export** for all DALL-E generated images

## Scripts

| Script | Purpose |
|---|---|
| `chatgpt_export_projects_api.py` | Export all project conversations with project name, gizmo ID, and full message content |
| `chatgpt_export_conversations_api.py` | Export all non-project (root) conversations |
| `chatgpt_download_images.py` | Download all generated images from your ChatGPT image library |
| `chatgpt_json_to_pdf.py` | Convert exported JSON conversations to formatted PDFs for legal review |
| `verify.py` | Verify SHA-256 integrity of all exported files against the hash manifest |

## Prerequisites

- **Python 3.10+**
- **Playwright** for browser automation
- **ReportLab** for PDF generation (only needed for `chatgpt_json_to_pdf.py`)
- **Google Chrome** installed on your system

## Setup

```bash
git clone https://github.com/loucdg/chatgpt-forensic-exporter.git
cd chatgpt-forensic-exporter
pip install -r requirements.txt
playwright install chromium
```

## Usage

### Step 1: Launch Chrome with Remote Debugging

You must close **all** Chrome windows and background processes first. Chrome only accepts the `--remote-debugging-port` flag on the first process that claims the user profile. If a background instance is already running, the flag is silently ignored.

**Windows (PowerShell):**

```powershell
# Kill all Chrome processes
taskkill /F /IM chrome.exe /T
Start-Sleep -Seconds 5

# Launch with debug port
Start-Process -FilePath "C:\Program Files\Google\Chrome\Application\chrome.exe" -ArgumentList "--remote-debugging-port=9222"
```

If Chrome still won't listen on port 9222 (common when Chrome's "Continue running background apps" setting is on, or if another profile lock exists), use an isolated profile:

```powershell
Start-Process -FilePath "C:\Program Files\Google\Chrome\Application\chrome.exe" -ArgumentList "--remote-debugging-port=9222","--user-data-dir=C:\temp\chrome-debug"
```

**macOS (Terminal):**

```bash
# Kill all Chrome processes
pkill -f "Google Chrome"
sleep 3

# Launch with debug port
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port=9222
```

With isolated profile:

```bash
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-debug
```

**Linux (Terminal):**

```bash
# Kill all Chrome processes
pkill chrome
sleep 3

# Launch with debug port
google-chrome --remote-debugging-port=9222
```

With isolated profile:

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir=/tmp/chrome-debug
```

> **Note:** When using `--user-data-dir`, Chrome opens with a fresh profile. You will need to log into ChatGPT again. This is the most reliable approach if you're having trouble with the debug port.

### Step 2: Verify the Debug Port

Open a **separate** terminal (don't close Chrome):

**Windows (PowerShell):**
```powershell
Invoke-WebRequest -Uri "http://127.0.0.1:9222/json/version" -UseBasicParsing
```

**macOS / Linux:**
```bash
curl http://127.0.0.1:9222/json/version
```

You should get a JSON response with Chrome's version info. If you get "connection refused," see the Troubleshooting section below.

### Step 3: Log into ChatGPT

In the Chrome window that opened, navigate to [chatgpt.com](https://chatgpt.com) and log in. Ensure you can see the sidebar with your conversations.

### Step 4: Run the Export Scripts

```bash
# Export all project conversations (resumes from previous runs)
python chatgpt_export_projects_api.py

# Export a specific project by number (shown after discovery)
python chatgpt_export_projects_api.py -p 3

# Export all non-project conversations
python chatgpt_export_conversations_api.py

# Limit to first 50 conversations
python chatgpt_export_conversations_api.py -n 50

# Download all generated images
python chatgpt_download_images.py

# Download only first 100 images
python chatgpt_download_images.py -n 100

# Force re-download everything (ignore previously exported files)
python chatgpt_export_projects_api.py --force
python chatgpt_export_conversations_api.py --force
python chatgpt_download_images.py --no-skip
```

### Step 5: Convert to PDF (Optional)

Convert exported JSON conversations to formatted PDFs suitable for legal review:

```bash
# Convert a single conversation
python chatgpt_json_to_pdf.py chatgpt_projects_export_api/00001_Conversation.json

# Convert a single conversation with custom output path
python chatgpt_json_to_pdf.py input.json output.pdf

# Batch convert all JSON files in a directory
python chatgpt_json_to_pdf.py chatgpt_projects_export_api/
python chatgpt_json_to_pdf.py chatgpt_conversations_export_api/
```

To customize the role labels shown in the PDF (e.g., replace "User" with a person's name), edit the `ROLE_LABELS` dictionary at the top of the script:

```python
ROLE_LABELS = {
    "user": "Jane Smith",       # change to the user's actual name
    "assistant": "ChatGPT",
}
```

### Step 6: Verify Integrity

After exporting, verify that all files match their recorded SHA-256 hashes:

```bash
# Auto-detect and verify all export directories in the current folder
python verify.py

# Verify a specific export directory
python verify.py chatgpt_projects_export_api

# Verbose mode: show per-file pass/fail
python verify.py --verbose
```

Example output:
```
========================================================================
CHATGPT FORENSIC EXPORTER - INTEGRITY VERIFICATION
========================================================================
Verification time: 2026-03-19 14:30:00
Working directory: C:\exports

[2026-03-19 14:30:00] Verifying: chatgpt_projects_export_api (manifest: projects_all_hashes.csv)
[2026-03-19 14:30:02]   Result: PASS | Verified: 247 | Failed: 0 | Missing: 0 | Untracked: 0

[2026-03-19 14:30:02] Verifying: chatgpt_conversations_export_api (manifest: chatgpt_conversation_hashes.csv)
[2026-03-19 14:30:05]   Result: PASS | Verified: 1040 | Failed: 0 | Missing: 0 | Untracked: 12

------------------------------------------------------------------------
SUMMARY
------------------------------------------------------------------------
  Total files verified:   1287
  Total hash mismatches:  0
  Total missing files:    0
  Total untracked files:  12

RESULT: ALL FILES VERIFIED SUCCESSFULLY
Note: 12 JSON file(s) on disk are not tracked in the hash manifest.
      These may be from a subsequent run. Use --verbose to list them.
========================================================================
```

Exit codes: `0` = all verified, `1` = failures detected, `2` = no export data found.

## Output Structure

### Project Export (`chatgpt_projects_export_api/`)

```
chatgpt_projects_export_api/
  00001_Conversation_Title.json     # Full conversation with messages
  00002_Another_Chat.json
  ...
  projects_all_messages.csv         # All messages across all projects (flat)
  projects_all_hashes.csv           # SHA-256 hash per exported JSON file
  project_summary.csv               # Per-project conversation and message counts
  export_verification_summary.txt   # Scope, timing, gaps, and verification report
  _debug_api_responses.json         # Raw API responses for troubleshooting
  _debug_accounts.json              # Workspace/account detection results
```

### Conversation Export (`chatgpt_conversations_export_api/`)

```
chatgpt_conversations_export_api/
  00001_Conversation_Title.json
  ...
  chatgpt_messages.csv
  chatgpt_conversation_hashes.csv
  export_verification_summary.txt
```

### Image Export (`chatgpt_images_export/`)

```
chatgpt_images_export/
  images/
    00001_20260315_143022_prompt_snippet.webp
    ...
  image_metadata.csv
  image_library_metadata.json
  image_export_summary.txt
```

### JSON File Format

Each conversation JSON file contains:

```json
{
  "conversation_id": "694c06b8-e784-8329-a41d-e602416c308c",
  "project_name": "Work Project",
  "gizmo_id": "g-p-69249f5814b481918cde961a71826d53",
  "title": "Dashboard Design",
  "create_time": 1710500000.0,
  "update_time": 1710600000.0,
  "scraped_at_utc": "2026-03-19T12:00:00+00:00",
  "message_count": 42,
  "messages": [
    {
      "index": 0,
      "role": "user",
      "text": "Help me design a leading indicators dashboard...",
      "message_id": "abc123",
      "create_time": 1710500000.0
    },
    {
      "index": 1,
      "role": "assistant",
      "text": "Here is a structured approach...",
      "message_id": "def456",
      "create_time": 1710500005.0
    }
  ]
}
```

## Forensic Considerations

### Chain of Custody

For forensic use, document the following alongside your export:

1. **Who** performed the collection (examiner name, credentials)
2. **When** the collection started and completed (timestamps in the verification summary)
3. **What** was collected (project summary CSV, conversation counts)
4. **How** the collection was performed (this tool, version, Chrome CDP method)
5. **Integrity** verification results (run `verify.py` and preserve the output)

### Integrity Verification

Every exported JSON file is hashed with SHA-256 immediately after creation. Hashes are recorded in the `*_hashes.csv` files alongside the source URL and timestamp.

The `verify.py` script recomputes hashes for all files on disk and compares them against the manifest. It also flags:
- **Missing files** that appear in the manifest but not on disk
- **Hash mismatches** where the file has been modified after export
- **Untracked files** that exist on disk but are not in the manifest (e.g., from a subsequent export run)

### What This Tool Does NOT Do

- It does not capture DOM screenshots or visual page renders
- It does not preserve ChatGPT's rendered formatting (code blocks, tables, LaTeX) in JSON; use the PDF converter for formatted output
- It does not capture deleted conversations (those are gone from OpenAI's servers)
- It does not capture temporary code interpreter sandbox files (ephemeral)
- It does not authenticate independently; it relies on your existing browser session
- Timestamps in `create_time` reflect when ChatGPT recorded the message, not when this tool collected it (collection time is in `scraped_at_utc`)

### Team/Enterprise Workspaces

The tool automatically detects ChatGPT Team and Enterprise workspace IDs via the `/backend-api/accounts/check` endpoint and includes the `ChatGPT-Account-Id` header in API requests. This is required to access team-scoped projects and conversations. Workspace detection results are saved to `_debug_accounts.json`.

## Troubleshooting

### "connect ECONNREFUSED 127.0.0.1:9222"

Chrome is not listening on the debug port. The most common causes:

1. **Background Chrome process grabbed the profile lock.** Kill all Chrome processes including background tasks, wait 5 seconds, then relaunch with `--remote-debugging-port=9222`.
2. **"Continue running background apps when Google Chrome is closed" is enabled.** Disable this in Chrome Settings > System.
3. **Profile lock contention.** Use `--user-data-dir=C:\temp\chrome-debug` (or `/tmp/chrome-debug` on Mac/Linux) to bypass the profile lock entirely.

### "Could not extract auth token"

You are not logged into ChatGPT in the Chrome window, or your session expired. Log in again and re-run the script.

### "API error 429: Too many requests"

The script handles this automatically with exponential backoff (5s, 10s, 20s, 40s, 80s). If you're hitting it frequently, increase `REQUEST_DELAY_SEC` at the top of the script. The default is 1.0 seconds between requests.

### Projects missing from discovery

The tool uses multi-phase discovery: sidebar pagination, multiple API endpoint probes, and a full conversation scan fallback. Check `_debug_api_responses.json` for raw API output. If projects are still missing, open an issue with the debug output (redact any sensitive data first).

### Resume after crash or interruption

All export scripts automatically detect previously downloaded conversations by scanning existing JSON files in the output directory. Simply re-run the same command and it will skip already-exported conversations and continue with the remaining ones. Use `--force` to override this behavior and re-download everything.

## License

MIT License. See [LICENSE](LICENSE).

## Disclaimer

This tool uses undocumented ChatGPT backend APIs. These endpoints are not officially supported by OpenAI and may change without notice. Use at your own risk. This tool is intended for exporting your own data and should be used in compliance with OpenAI's Terms of Service.
