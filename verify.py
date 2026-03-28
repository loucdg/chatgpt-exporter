#!/usr/bin/env python3
"""
verify.py

Forensic integrity verification for chatgpt-forensic-exporter outputs.

Recomputes SHA-256 hashes for all exported JSON files and compares them
against the recorded hashes in the CSV manifest. Reports any mismatches,
missing files, or unexpected files not present in the manifest.

Usage:
    python verify.py                              # auto-detect all export dirs
    python verify.py chatgpt_projects_export_api  # verify a specific directory
    python verify.py --verbose                    # show per-file pass/fail

Exit codes:
    0 = all files verified successfully
    1 = one or more verification failures
    2 = no export directories or hash files found
"""

import argparse
import csv
import hashlib
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple


# Known hash CSV filenames and their corresponding export directories
KNOWN_EXPORTS = [
    {
        "dir": "chatgpt_projects_export_api",
        "hash_csv": "projects_all_hashes.csv",
        "file_col": "json_file",
        "hash_col": "sha256",
    },
    {
        "dir": "chatgpt_conversations_export_api",
        "hash_csv": "chatgpt_conversation_hashes.csv",
        "file_col": "json_file",
        "hash_col": "sha256",
    },
]


def sha256_of_file(path: str) -> str:
    """Compute SHA-256 hash of a file."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}")


def verify_directory(
    export_dir: str,
    hash_csv: str,
    file_col: str,
    hash_col: str,
    verbose: bool = False,
) -> Tuple[int, int, int, int, List[str]]:
    """
    Verify all files in an export directory against the hash CSV.

    Returns: (passed, failed, missing, untracked, list of failure messages)
    """
    csv_path = os.path.join(export_dir, hash_csv)
    if not os.path.isfile(csv_path):
        return (0, 0, 0, 0, [f"Hash CSV not found: {csv_path}"])

    # Load expected hashes from CSV
    expected: Dict[str, str] = {}
    with open(csv_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            filename = row.get(file_col, "")
            file_hash = row.get(hash_col, "")
            if filename and file_hash:
                expected[filename] = file_hash.lower()

    if not expected:
        return (0, 0, 0, 0, [f"No entries found in {csv_path}"])

    passed = 0
    failed = 0
    missing = 0
    failures: List[str] = []

    # Verify each file in the manifest
    for filename, expected_hash in sorted(expected.items()):
        filepath = os.path.join(export_dir, filename)

        if not os.path.isfile(filepath):
            missing += 1
            failures.append(f"MISSING: {filename}")
            if verbose:
                log(f"  MISSING  {filename}")
            continue

        actual_hash = sha256_of_file(filepath)

        if actual_hash == expected_hash:
            passed += 1
            if verbose:
                log(f"  PASS     {filename}")
        else:
            failed += 1
            failures.append(
                f"MISMATCH: {filename}\n"
                f"  Expected: {expected_hash}\n"
                f"  Actual:   {actual_hash}"
            )
            if verbose:
                log(f"  FAIL     {filename}")
                log(f"           Expected: {expected_hash}")
                log(f"           Actual:   {actual_hash}")

    # Check for untracked JSON files (present on disk but not in manifest)
    untracked = 0
    tracked_files = set(expected.keys())
    skip_prefixes = ("_debug",)

    for filename in sorted(os.listdir(export_dir)):
        if not filename.endswith(".json"):
            continue
        if any(filename.startswith(p) for p in skip_prefixes):
            continue
        if filename not in tracked_files:
            untracked += 1
            if verbose:
                log(f"  UNTRACKED  {filename}")

    return (passed, failed, missing, untracked, failures)


def find_export_directories(base_path: str = ".") -> List[Dict]:
    """Find all known export directories relative to base_path."""
    found = []
    for export in KNOWN_EXPORTS:
        dir_path = os.path.join(base_path, export["dir"])
        csv_path = os.path.join(dir_path, export["hash_csv"])
        if os.path.isdir(dir_path) and os.path.isfile(csv_path):
            found.append({**export, "dir": dir_path})

    # Also check if base_path itself contains a hash CSV
    if os.path.isdir(base_path):
        for export in KNOWN_EXPORTS:
            csv_path = os.path.join(base_path, export["hash_csv"])
            if os.path.isfile(csv_path):
                entry = {**export, "dir": base_path}
                if entry not in found:
                    found.append(entry)

    return found


def main():
    parser = argparse.ArgumentParser(
        description="Verify integrity of chatgpt-forensic-exporter outputs."
    )
    parser.add_argument(
        "directory",
        nargs="?",
        default=".",
        help="Export directory to verify. Default: auto-detect in current directory.",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Show per-file pass/fail results.",
    )
    args = parser.parse_args()

    # Find directories to verify
    if os.path.isdir(args.directory):
        exports = find_export_directories(args.directory)
    else:
        print(f"Directory not found: {args.directory}")
        sys.exit(2)

    if not exports:
        # Check if the given directory itself has hash CSVs
        for export in KNOWN_EXPORTS:
            csv_path = os.path.join(args.directory, export["hash_csv"])
            if os.path.isfile(csv_path):
                exports.append({**export, "dir": args.directory})

    if not exports:
        print(f"No export directories or hash CSV files found in: {args.directory}")
        print(f"Expected directories: {', '.join(e['dir'] for e in KNOWN_EXPORTS)}")
        sys.exit(2)

    # Run verification
    print()
    print("=" * 72)
    print("CHATGPT FORENSIC EXPORTER - INTEGRITY VERIFICATION")
    print("=" * 72)
    print(f"Verification time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Working directory: {os.path.abspath(args.directory)}")
    print()

    total_passed = 0
    total_failed = 0
    total_missing = 0
    total_untracked = 0
    all_failures: List[str] = []
    any_errors = False

    for export in exports:
        dir_path = export["dir"]
        hash_csv = export["hash_csv"]
        log(f"Verifying: {dir_path} (manifest: {hash_csv})")

        passed, failed, missing, untracked, failures = verify_directory(
            dir_path,
            hash_csv,
            export["file_col"],
            export["hash_col"],
            verbose=args.verbose,
        )

        total_passed += passed
        total_failed += failed
        total_missing += missing
        total_untracked += untracked
        all_failures.extend(failures)

        if failed or missing:
            any_errors = True

        status = "PASS" if (failed == 0 and missing == 0) else "FAIL"
        log(f"  Result: {status} | "
            f"Verified: {passed} | Failed: {failed} | "
            f"Missing: {missing} | Untracked: {untracked}")
        print()

    # Summary
    print("-" * 72)
    print("SUMMARY")
    print("-" * 72)
    print(f"  Total files verified:   {total_passed}")
    print(f"  Total hash mismatches:  {total_failed}")
    print(f"  Total missing files:    {total_missing}")
    print(f"  Total untracked files:  {total_untracked}")
    print()

    if all_failures:
        print("-" * 72)
        print("FAILURES")
        print("-" * 72)
        for f in all_failures:
            print(f"  {f}")
        print()

    if any_errors:
        print("RESULT: VERIFICATION FAILED")
        print("One or more files failed integrity checks.")
        print("=" * 72)
        sys.exit(1)
    else:
        print("RESULT: ALL FILES VERIFIED SUCCESSFULLY")
        if total_untracked:
            print(f"Note: {total_untracked} JSON file(s) on disk are not "
                  f"tracked in the hash manifest. These may be from a "
                  f"subsequent run. Use --verbose to list them.")
        print("=" * 72)
        sys.exit(0)


if __name__ == "__main__":
    main()
