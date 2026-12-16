#!/usr/bin/env python3
"""
rescrape_transfers.py — Re-query genus-transfer species that returned empty
results because Eschmeyer files them under the original description genus.

Strategy: query the family for the epithet and take the matching entries; if
there are none, search the family's text for the name as a phrase.
The catalog is read through the ECoF Data API (see ecof_api.py; set ECOF_API_KEY).

This script rewrites data["synonyms"] wholesale, so it re-applies the 2025
Addenda overlay afterwards (addenda_overlay.apply_synonyms). Any future script
that writes that key must do the same or it will silently revert the addenda.

Usage:
    uv run --with requests python rescrape_transfers.py
"""

import json
import re
import sys
from pathlib import Path

import addenda_overlay
import ecof_api
from scrape_eschmeyer import entry_genus, fetch_records, parse_records, status_text

DATA_PATH  = Path(__file__).parent / "fishfinder" / "data" / "fish_names.json"
CACHE_PATH = Path(__file__).parent / "eschmeyer_cache.json"
EXTRALIMITAL_PATH = Path(__file__).parent / "extralimital_valids.json"


def parse_for_genus_transfer(records: list[dict], target_genus: str, target_epithet: str) -> set[str]:
    """
    Read a family's records for entries that reference the target genus (AFS
    name). Collects the original genus as a synonym.
    """
    # Entries described under our epithet in another genus.
    original_genera = {entry_genus(r) for r in records
                       if r["epithet"] == target_epithet and entry_genus(r) != target_genus}

    if not original_genera:
        # Otherwise any entry some author treated as "Valid as <target_genus>
        # <epithet>", whatever its own spelling ("nevisense, Etheostoma", once
        # "Valid as Percina nevisensis").
        valid_as = re.compile(
            r'Valid as ' + re.escape(target_genus) + r' ' + re.escape(target_epithet))
        original_genera = {entry_genus(r) for r in records
                           if valid_as.search(status_text(r)) and entry_genus(r) != target_genus}

    return original_genera


def main():
    with open(DATA_PATH, encoding="utf-8") as f:
        data = json.load(f)
    with open(CACHE_PATH, encoding="utf-8") as f:
        cache = json.load(f)

    # Find genus-transfer species with empty results
    transfers = [
        (k, v) for k, v in data["valid_names"].items()
        if v.get("author", "").startswith("(")
    ]
    empty = [
        k for k, v in transfers
        if k in cache
        and not cache[k].get("synonyms")
        and not cache[k].get("current_name")
    ]

    print(f"Found {len(empty)} genus-transfer species with empty cache results.\n")
    if not empty:
        print("Nothing to do.")
        return

    client = ecof_api.Client()
    updated = 0

    for i, binomial in enumerate(empty, 1):
        genus, epithet = binomial.split(" ", 1)
        family = data["valid_names"][binomial].get("family", "")
        print(f"[{i}/{len(empty)}] {binomial} (family={family}) ...", end=" ", flush=True)

        if not family:
            print("no family — skip")
            continue

        # The family's records with our epithet, and those whose text has the
        # AFS name as a phrase.
        records = (fetch_records(client, family=family, species=epithet)
                   + fetch_records(client, family=family, q=binomial, phrase="true"))
        original_genera = parse_for_genus_transfer(records, genus, epithet)

        if original_genera:
            # Re-query with the original genus to get full synonym data
            orig_genus = sorted(original_genera)[0]
            print(f"\n  retrying as {orig_genus} {epithet} ...", end=" ", flush=True)
            entry = parse_records(
                fetch_records(client, genus=orig_genus, species=epithet), genus, epithet)
            # Also add the original genus placement as a synonym
            old_binomial = f"{orig_genus} {epithet}"
            if old_binomial not in entry["synonyms"] and old_binomial != binomial:
                entry["synonyms"].append(old_binomial)
            cache[binomial] = entry
            print(f"OK ({len(entry['synonyms'])} synonyms: {entry['synonyms'][:3]})")
            updated += 1
        else:
            print("no original genus found")

    # Save cache
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)
    print(f"\nCache saved. Updated {updated} entries.")

    # Rebuild synonyms in fish_names.json. Exclude valid extralimital species
    # (Reviewer 1, round 2) so they are never mislabeled as synonyms — mirrors
    # the guard in scrape_eschmeyer.py. See extralimital_valids.json.
    extralimital_valids = set()
    if EXTRALIMITAL_PATH.exists():
        with open(EXTRALIMITAL_PATH, encoding="utf-8") as f:
            extralimital_valids = set(json.load(f).keys())

    # The cache is keyed by the name that was queried, so after an addendum demotes
    # a name its cache entry survives pointing at a name that is no longer valid.
    # Retarget rather than skip — the synonyms those entries carry are legitimate
    # and exist nowhere else. Mirrors the same block in scrape_eschmeyer.py.
    overlay = addenda_overlay.load_overlay()
    demotions = ({r["from"]: r["to"] for r in overlay["renames"]}
                 if overlay is not None else {})

    synonyms = {}
    for binomial, entry in cache.items():
        binomial = demotions.get(binomial, binomial)
        if binomial not in data["valid_names"]:
            continue  # withdrawn from the List, or otherwise stale
        if entry.get("valid") is None:
            continue
        for old_name in entry.get("synonyms", []):
            if old_name not in data["valid_names"] and old_name not in extralimital_valids:
                synonyms[old_name] = binomial

    data["synonyms"] = synonyms
    data["metadata"]["synonym_count"] = len(synonyms)

    # Re-assert the addenda overlay: this rebuild would otherwise revert the
    # demotions, retargeting and curated pairs. Same obligation as the
    # extralimital filter above — every writer of data["synonyms"] must do it.
    if overlay is not None:
        stats = addenda_overlay.apply_synonyms(data, overlay)
        addenda_overlay.stamp_metadata(data, overlay, stats)
        synonyms = data["synonyms"]
        print(f"Addenda overlay re-applied: {stats['demoted']} demoted, "
              f"{stats['retargeted']} retargeted, {stats['curated']} curated.")
        errs = addenda_overlay.check_invariants(data, overlay)
        if errs:
            print("\nINVARIANT FAILURES — nothing written:", file=sys.stderr)
            for e in errs:
                print(f"  - {e}", file=sys.stderr)
            sys.exit(1)

    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"fish_names.json updated with {len(synonyms)} synonyms.")


if __name__ == "__main__":
    try:
        main()
    except ecof_api.ApiError as e:
        print(f"\nERROR: {e}\nNothing written.", file=sys.stderr)
        sys.exit(1)
