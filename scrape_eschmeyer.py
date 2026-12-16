#!/usr/bin/env python3
"""
scrape_eschmeyer.py — Enrich fish_names.json with synonym data from
Eschmeyer's Catalog of Fishes, read through the ECoF Data API.
https://collections.calacademy.org/ecof/data/

The API needs a key: see ecof_api.py. Set ECOF_API_KEY before any run that
queries the catalog. --rebuild-only and --reparse make no requests and need none.

For each valid species in fish_names.json, queries the catalog and collects:
  - synonyms (older names that map to the current accepted name)
  - any cases where the AFS 8th ed. name differs from Eschmeyer's accepted name

Results are cached two ways, and the distinction matters:
  - eschmeyer_cache.json  — PARSED results, one entry per species
  - eschmeyer_records/    — the catalog RECORDS the parser ran on
Only the second lets a parser fix be replayed offline (--reparse). The first
alone does not: it already contains whatever the old parser produced.

Interrupted runs resume cleanly from either. Species are queried 200 to a
request, so a cold run over all ~5,200 species is about 160 requests and takes
under a minute. It returns about 12,700 records, which is more than Researcher
access allows in 30 days (10,000); a full run needs Project access. When a
limit is reached the run stops with the API's message, and the next run resumes
from the cache. With a warm cache only the new binomials are fetched.

Re-applies the 2025 Addenda overlay (addenda_overlay.apply_synonyms) after
rebuilding the map — without it a scrape silently reverts the addenda's
demotions, retargeting and curated pairs.

Names the historical-chain gate rejects are checked one by one in the catalog
by verify_chain_names.py, which writes chain_verdicts.json; the map build here
applies those verdicts. After a scrape or --reparse that changes what the gate
rejects, run verify_chain_names.py and then --rebuild-only.

Usage:
    uv run --with requests python scrape_eschmeyer.py --merge
        --merge          keep the existing synonym map, fold in only what is
                         missing (production path: surgical diff, loses nothing)
        (no flag)        rebuild the whole map from cache (verification path;
                         must converge on the same map as --merge)
        --rebuild-only   rebuild without querying
        --reparse        re-run the parser over eschmeyer_records/ with no
                         network, then rebuild. Use after any parser change.
        --dry-run        query and rebuild, but do NOT write fish_names.json;
                         dump the proposed map to synonyms_dryrun.json instead.
        --accessed=DATE  record YYYY-MM-DD as the date the catalog was queried
                         (metadata.synonym_accessed, shown in the site citation).
"""

import datetime
import gzip
import json
import re
import sys
from pathlib import Path

import addenda_overlay

try:
    import ecof_api
except ImportError:
    print("ERROR: missing dependencies.")
    print("Run: uv run --with requests python scrape_eschmeyer.py")
    sys.exit(1)

DATA_PATH  = Path(__file__).parent / "fishfinder" / "data" / "fish_names.json"
CACHE_PATH = Path(__file__).parent / "eschmeyer_cache.json"
EXTRALIMITAL_PATH = Path(__file__).parent / "extralimital_valids.json"
# Catalog verdicts on the names the historical-chain gate rejects, written by
# verify_chain_names.py. Committed, so a rebuild needs no network to apply them.
CHAIN_VERDICTS_PATH = Path(__file__).parent / "chain_verdicts.json"
# Verdicts that put a name back in the map. "remove" and "review" add nothing.
CHAIN_VERDICTS_APPLIED = {"restore", "retarget", "prior_edition"}
# The catalog records behind each species' cache entry, one gzipped JSON file per
# species. eschmeyer_cache.json holds only PARSED results, so without these a
# parser bug costs a full re-fetch to correct. With them, a parser change replays
# offline via --reparse.
RECORD_CACHE_DIR = Path(__file__).parent / "eschmeyer_records"


# What is kept of each record: the fields the parsers read (family is for
# verify_classification.py), and the author and year so a stored file can be
# read by a person.
RECORD_FIELDS = ("id", "epithet", "described_in", "infrasubspecific_rank", "author", "year",
                 "status", "current_name", "family", "status_history", "current_status_text")


# ── Fetch ─────────────────────────────────────────────────────────────────────

def _kept(record: dict) -> dict:
    return {k: record[k] for k in RECORD_FIELDS}


def fetch_pages(client: ecof_api.Client, binomials: list[str]) -> dict[str, list[dict]]:
    """
    {binomial: its catalog records}, for many names in one request per 200.

    A name's records are what the catalog's own species search shows for it: the
    records it is the current name of, and the records described under it. The
    name check returns the first group in full. Of the second it returns a
    summary, so a record described under the name that now bears another
    (a homonym, or a List name the catalog treats as a synonym) is read by id.
    """
    pages = {}
    for binomial, row in client.match_names(binomials, records=True).items():
        records = row["records"]
        have = {r["id"] for r in records}
        records += [client.species_record(m["id"]) for m in row["matches"] if m["id"] not in have]
        pages[binomial] = [_kept(r) for r in records]
    return pages


def fetch_records(client: ecof_api.Client, **query) -> list[dict]:
    """
    The catalog's records for one list query, in full. family + species returns
    the family's records with that epithet. q with phrase="true" returns the
    records whose text, as the catalog site searches it, has those words together.
    """
    return [_kept(r) for r in client.species(**query)]


# ── Parse ─────────────────────────────────────────────────────────────────────

def _records_path(binomial: str) -> Path:
    return RECORD_CACHE_DIR / (binomial.replace(" ", "_") + ".json.gz")


def save_records(binomial: str, genus: str, epithet: str, records: list[dict],
                 retry_genus: str | None = None) -> None:
    """
    Persist the records that produced this species' cache entry.

    `retry_genus` records the genus-transfer fallback, so --reparse can reproduce
    the extra synonym query_species() appends outside parse_records().
    """
    RECORD_CACHE_DIR.mkdir(exist_ok=True)
    payload = {"binomial": binomial, "genus": genus, "epithet": epithet,
               "retry_genus": retry_genus, "records": records}
    with gzip.open(_records_path(binomial), "wt", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def load_records(binomial: str) -> dict | None:
    """Return the stored payload for one species, or None if not cached."""
    p = _records_path(binomial)
    if not p.exists():
        return None
    with gzip.open(p, "rt", encoding="utf-8") as f:
        return json.load(f)


def entry_genus(record: dict) -> str:
    """
    The genus a record was described in. `described_in` also carries a subgenus
    ("Raja (Beringraja)") or, for a subspecies or variety, the parent species
    ("Argyropelecus lynchus"); the genus is the first word of all three.
    """
    return record["described_in"].split()[0]


def status_text(record: dict) -> str:
    """
    One record's status lines as a single string, in the catalog's wording:

        ▌Synonym of Ictalurus melas (Rafinesque 1820) -- (La Rivers 1994:494
        [ref. 23389]). ▌Synonym of Ameiurus nebulosus (Lesueur 1819) -- (Ferraris
        2007:205 [ref. 29155]). Current status: Synonym of Ameiurus nebulosus

    Each ▌ bullet of status_history is one author's placement. The closing line
    is the record's current_status_text. The API marks italics with asterisks,
    which are dropped.
    """
    text = record["status_history"] or ""
    if record["current_status_text"]:
        text += f" Current status: {record['current_status_text']}"
    return text.replace("*", "")


def is_trinomial(record: dict) -> bool:
    """True for a subspecies or variety: described_in names a parent species
    after the genus ("Argyropelecus lynchus"), not only a subgenus."""
    return len(re.sub(r'\([^)]*\)', '', record["described_in"]).split()) > 1


def _edit_distance(a: str, b: str) -> int:
    """Levenshtein distance; the same bound engine.js uses for misspellings."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def parse_records(records: list[dict], target_genus: str, target_species: str) -> dict:
    """
    Parse the catalog records for one genus+species query.

    Returns a dict:
        valid          – True if Eschmeyer considers this the accepted name
        current_name   – accepted binomial (may differ from AFS name)
        synonyms       – list of older binomials that map to this species
        chain_rejected – names the historical-chain gate refused (see below);
                         verify_chain_names.py checks each one in the catalog
    """
    # `from_trinomial` lists the subset of `synonyms` that came from a SUBSPECIES
    # record, where "Genus species subspecies" is flattened to "Genus subspecies".
    # That flattening can manufacture a binomial belonging to a different fish:
    # "auratus, Cyprinus tinca" (a variety of tench) flattens to "Cyprinus auratus",
    # which is Linnaeus's goldfish. The map build uses this to let a real binomial
    # always outrank a flattened subspecies.
    result = {"valid": False, "current_name": "", "synonyms": [], "from_trinomial": [],
              "chain_rejected": []}

    # Epithet fragment. The trailing (?:-[a-z]+)* is required for hyphenated
    # epithets: a bare [a-z]+ truncates "x-punctatus" to "x", which produced
    # phantom names like "Hybopsis x" and "Astroscopus y".
    EPITHET = r'[a-z]+(?:-[a-z]+)*'

    # One (epithet, genus, rank, status lines) per record, and the status lines
    # of the whole query for the rules that read across entries. Rank is
    # "variety" when the catalog prints a rank word (var., forma, natio),
    # "subspecies" for any other trinomial, else "species".
    #
    # A variety ("Salmo lacustris var. rhenana") contributes no name of its own:
    # flattened to "Salmo rhenana" it is a binomial nobody published. Its status
    # lines are still read for the historical chain. That is what parsing the
    # catalog's pages did, where a "var." header was never recognized.
    entries = [(r["epithet"], entry_genus(r),
                "variety" if r["infrasubspecific_rank"] else
                "subspecies" if is_trinomial(r) else "species",
                status_text(r)) for r in records]
    text = " ".join(e[3] for e in entries)

    # "Current status: Valid as Genus species"
    m = re.search(r'Current status[:\s]+Valid as\s+([A-Z][a-z]+\s+' + EPITHET + r')', text)
    if m:
        result["valid"] = True
        result["current_name"] = m.group(1)

    # "Current status: Synonym of Genus species"
    m = re.search(r'Current status[:\s]+Synonym of\s+([A-Z][a-z]+\s+' + EPITHET + r')', text)
    if m:
        result["valid"] = False
        result["current_name"] = m.group(1)

    # Collect synonyms: entries that say "Synonym of <target>" in their status line.
    # Each entry block starts with "genus, species Author Year" then has a status line.
    target_binomial = f"{target_genus} {target_species}"

    # Find synonyms by searching each record's status lines for the status
    # string. The name a record contributes is "OriginalGenus epithet", from its
    # own fields.

    SYNONYM_OF_RE = re.compile(r'Synonym of ([A-Z][a-z]+ ' + EPITHET + r')')

    def status_matches(phrase):
        """Each '<phrase> <target>' in a record's status lines, with the record's
        epithet, genus, rank and status lines."""
        for epithet, genus, rank, entry in entries:
            for m in re.finditer(phrase + ' ' + re.escape(target_binomial), entry):
                yield epithet, genus, rank, entry, m

    # What this page itself says belongs to the target, used to gate the
    # historical chain below: the epithet of each entry whose status reads
    # "Synonym of" or "Valid as" the target, and every name some author used as
    # valid for one of those entries. A trinomial's parent species is
    # deliberately left out; the page says nothing about where the parent belongs.
    page_epithets = {
        epithet for epithet, _, rank, entry in entries
        if rank != "variety"
        and re.search(r'(?:Synonym of|Valid as) ' + re.escape(target_binomial), entry)}
    page_valid_as = set(re.findall(r'Valid as ([A-Z][a-z]+ ' + EPITHET + r')', text))

    def names_target(binomial):
        """True if a cited binomial is the target, or a nominal species the page
        places under it, under another combination or spelling."""
        epithet = binomial.split(" ", 1)[1]
        return (_edit_distance(epithet, target_species) <= 2
                or binomial in page_valid_as
                or any(_edit_distance(epithet, e) <= 1 for e in page_epithets))

    # 1. Strict synonyms: "Synonym of <target>"
    for epithet, genus, rank, entry, status_m in status_matches('Synonym of'):
        old_binomial = f"{genus} {epithet}"
        if rank != "variety" and old_binomial != target_binomial \
                and old_binomial not in result["synonyms"]:
            result["synonyms"].append(old_binomial)
            if rank == "subspecies":
                result["from_trinomial"].append(old_binomial)

        # Also capture historical names cited within this same entry's text span.
        # e.g. an entry may say "•Synonym of Phoxinus erythrogaster ... •Synonym of
        # Chrosomus erythrogaster" — the earlier name is also a synonym of the target.
        #
        # Only when names_target() accepts the cited name. Each bullet is one
        # author's placement, and an author who put this entry under a DIFFERENT
        # species is disagreeing, not naming the target. "pullus, Pimelodus" on
        # the Ameiurus nebulosus page carries "•Synonym of Ictalurus melas --
        # (La Rivers 1994)", and the ungated chain shipped Ictalurus melas ->
        # Brown Bullhead. It is the Black Bullhead. Others like it included
        # Coris julis -> Tautoga onitis. The gate keeps misspellings (Coregonus
        # autumanlis) and names the page itself lumps into the target (Mobula
        # japanica, "Valid as" for the page's "japanica, Cephaloptera" entry).
        # Page epithets get 1 edit, not 2: "felis, Pimelodus" is on that same
        # page, and felis -> melas is 2.
        #
        # The gate cannot tell a disagreement from a name an earlier Names of
        # Fishes edition applied to this fish (Antennarius striatus, 7th ed., for
        # what is now A. scaber). Rejected names are kept in chain_rejected, and
        # verify_chain_names.py looks each one up in the catalog.
        entry_text = entry[:status_m.end()]
        for other_m in SYNONYM_OF_RE.finditer(entry_text):
            other_binomial = other_m.group(1)
            if other_binomial == target_binomial or other_binomial in result["synonyms"]:
                continue
            if names_target(other_binomial):
                result["synonyms"].append(other_binomial)
            elif other_binomial not in result["chain_rejected"]:
                result["chain_rejected"].append(other_binomial)

    # 2. Reclassifications: "Valid as <target>" where genus differs
    #    e.g. querying Nothonotus juliae → entry "juliae, Etheostoma ... Valid as Nothonotus juliae"
    for epithet, old_genus, rank, entry, status_m in status_matches('Valid as'):
        old_binomial = f"{old_genus} {epithet}"
        if rank != "variety" and old_genus != target_genus and old_binomial != target_binomial \
                and old_binomial not in result["synonyms"]:
            result["synonyms"].append(old_binomial)
            if rank == "subspecies":
                result["from_trinomial"].append(old_binomial)

        # Also capture other genus placements cited within this entry's text span.
        # e.g. querying Rhizoprionodon terraenovae → entry "terraenovae, Squalus"
        # contains both "Valid as Scoliodon terraenovae" and "Valid as Rhizoprionodon
        # terraenovae" — the Scoliodon placement is also an old synonym.
        entry_text = entry[:status_m.end()]
        valid_as_re = re.compile(
            r'Valid as ([A-Z][a-z]+) ' + re.escape(target_species)
        )
        for other_m in valid_as_re.finditer(entry_text):
            other_genus    = other_m.group(1)
            other_binomial = f"{other_genus} {target_species}"
            if (other_genus != target_genus
                    and other_binomial != target_binomial
                    and other_binomial not in result["synonyms"]):
                result["synonyms"].append(other_binomial)

    # A name refused in one entry may be accepted from another on the same page.
    result["chain_rejected"] = [n for n in result["chain_rejected"]
                                if n not in result["synonyms"]]
    return result


# ── Genus-transfer fallback ───────────────────────────────────────────────────

def _find_original_genus(
    family: str, epithet: str, afs_genus: str, client: ecof_api.Client
) -> str | None:
    """
    When a species query returns nothing (genus transfer), query by family+epithet
    and look for "Valid as <afs_genus> <epithet>" to find the original genus.
    Returns the original genus name, or None if not found.
    """
    if not family:
        return None
    target_pattern = re.compile(
        r'Valid as ' + re.escape(afs_genus) + r' ' + re.escape(epithet)
    )
    for record in fetch_records(client, family=family, species=epithet):
        orig_genus = entry_genus(record)
        if (record["epithet"].lower() == epithet.lower() and orig_genus != afs_genus
                and target_pattern.search(status_text(record))):
            return orig_genus

    return None


def query_species(client: ecof_api.Client, genus: str, epithet: str, author: str,
                  family: str, records: list[dict]) -> tuple[dict, list[dict], str | None]:
    """
    Parse one List species from `records`, its entry in fetch_pages(). Returns its
    parsed entry, the records it was parsed from, and the genus the transfer
    fallback retried under (or None).
    """
    entry = parse_records(records, genus, epithet)
    retry_genus = None

    # If no results and species was a genus transfer (parenthesized author),
    # try querying by family + epithet to find the original genus, then retry.
    if not entry["synonyms"] and not entry["current_name"] and author.startswith("("):
        orig_genus = _find_original_genus(family, epithet, genus, client)
        if orig_genus:
            print(f"(retry as {orig_genus}) ", end="", flush=True)
            old_binomial = f"{orig_genus} {epithet}"
            records = fetch_pages(client, [old_binomial])[old_binomial]
            entry = parse_records(records, genus, epithet)
            retry_genus = orig_genus
            if old_binomial not in entry["synonyms"] and old_binomial != f"{genus} {epithet}":
                entry["synonyms"].append(old_binomial)

    return entry, records, retry_genus


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    # Status lines contain "→" and scraped names contain accented characters; the
    # default Windows console codec (cp1252) cannot encode either and would abort
    # a multi-hour scrape mid-run.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

    if not DATA_PATH.exists():
        print(f"ERROR: {DATA_PATH} not found. Run parse_pdf.py first.")
        sys.exit(1)

    with open(DATA_PATH, encoding="utf-8") as f:
        data = json.load(f)

    species_list = list(data["valid_names"].keys())

    # Eschmeyer is keyed by ITS OWN spelling. For a species the addenda renamed,
    # that is the PRE-addenda name: querying "Galeocerdo cuvieri" returns an empty
    # page because the catalog says "Galeocerdo cuvier". A warm cache used to hide
    # this — it still held entries under the old keys, which the map build below
    # retargets via `demotions`. A cold scrape has no such entries, so those
    # species silently lose every synonym (6 of the 22 renames, 16 edges).
    # Fetch the pre-addenda names too and let the existing retargeting fold them in.
    _renames = addenda_overlay.load_overlay()
    pre_addenda_names = [r["from"] for r in _renames["renames"]
                         if r["from"] not in data["valid_names"]] if _renames else []
    post_addenda = ({r["from"]: r["to"] for r in _renames["renames"]}
                    if _renames else {})
    scrape_list = species_list + pre_addenda_names
    print(f"Loaded {len(species_list)} species from fish_names.json")

    # Valid extralimital species that must never be recorded as synonyms
    # (Reviewer 1, round 2 — e.g. Misgurnus fossilis). See extralimital_valids.json.
    extralimital_valids: set[str] = set()
    if EXTRALIMITAL_PATH.exists():
        with open(EXTRALIMITAL_PATH, encoding="utf-8") as f:
            extralimital_valids = set(json.load(f).keys())
        print(f"Loaded {len(extralimital_valids)} extralimital valids to exclude from synonyms")

    rebuild_only = "--rebuild-only" in sys.argv
    # --merge keeps the existing synonym map and folds in only the entries for
    # names missing from it (i.e. species the addenda just added). This is the
    # production path: it gives a surgical diff on a 2 MB generated file and
    # cannot drop a synonym it never touched. The full rebuild stays available
    # as the verification path — the two must converge.
    merge = "--merge" in sys.argv
    # --reparse: rebuild the parsed cache from stored records, no network.
    reparse = "--reparse" in sys.argv
    # --dry-run: do everything except overwrite fish_names.json; dump the proposed
    # synonym map so it can be diffed first.
    dry_run = "--dry-run" in sys.argv
    # --accessed=YYYY-MM-DD backfills the date the catalog was actually queried,
    # for a rebuild that runs offline after the fetch happened on an earlier day.
    accessed_override = next(
        (a.split("=", 1)[1] for a in sys.argv if a.startswith("--accessed=")), None)

    # Load or initialise cache
    if CACHE_PATH.exists():
        with open(CACHE_PATH, encoding="utf-8") as f:
            cache = json.load(f)
        print(f"Resuming — {len(cache)} species already cached")
    else:
        cache = {}

    # --reparse re-runs the parser over the stored records with no network, then
    # rebuilds. This is the path for a parser fix: it replays in seconds instead of
    # a full re-fetch. Requires a record cache built by an earlier run.
    if reparse:
        if not RECORD_CACHE_DIR.exists():
            print(f"ERROR: --reparse needs {RECORD_CACHE_DIR.name}/, which does not exist.")
            print("It is populated by a normal run. Nothing to replay.")
            sys.exit(1)
        n_reparsed = n_missing = 0
        for binomial in scrape_list:
            payload = load_records(binomial)
            if payload is None:
                n_missing += 1
                continue
            entry = parse_records(payload["records"], payload["genus"], payload["epithet"])
            if payload.get("retry_genus"):
                old_binomial = f"{payload['retry_genus']} {payload['epithet']}"
                if old_binomial not in entry["synonyms"] and old_binomial != binomial:
                    entry["synonyms"].append(old_binomial)
            cache[binomial] = entry
            n_reparsed += 1
        print(f"--reparse: re-parsed {n_reparsed} species from stored records"
              + (f"; {n_missing} had no stored records (left as-is)" if n_missing else ""))
        _save_cache(cache)

    remaining = [s for s in scrape_list if s not in cache]
    if rebuild_only or reparse:
        print("skipping queries; rebuilding synonym map from cache")
        remaining = []
    print(f"{len(remaining)} species left to query\n")

    # Any API error (no key, a limit reached, the service down) ends the run. The
    # cache is saved first, so the next run resumes where this one stopped.
    try:
        client = ecof_api.Client() if remaining else None
        for start in range(0, len(remaining), ecof_api.RECORDS_BATCH):
            batch = remaining[start:start + ecof_api.RECORDS_BATCH]
            pages = fetch_pages(client, batch)
            for i, binomial in enumerate(batch, start + 1):
                genus, epithet = binomial.split(" ", 1)
                print(f"[{i}/{len(remaining)}] {binomial} ...", end=" ", flush=True)

                # For a pre-addenda name there is no valid_names record of its
                # own, so fall back to its post-addenda counterpart's
                # author/family — otherwise the genus-transfer fallback never
                # fires and the species keeps zero synonyms.
                meta = data["valid_names"].get(binomial)
                if meta is None:
                    meta = data["valid_names"].get(post_addenda.get(binomial, ""), {})
                entry, records, used_retry_genus = query_species(
                    client, genus, epithet, meta.get("author", ""), meta.get("family", ""),
                    pages[binomial])

                # Store the records that produced this entry, so --reparse is faithful.
                save_records(binomial, genus, epithet, records, used_retry_genus)
                cache[binomial] = entry
                status = "valid" if entry["valid"] else f"→ {entry['current_name'] or '?'}"
                print(f"{status}  ({len(entry['synonyms'])} synonyms)")

            _save_cache(cache)
            print(f"  [cache saved — {len(cache)} entries total]")
    except ecof_api.ApiError as e:
        _save_cache(cache)
        print(f"\nERROR: {e}", file=sys.stderr)
        print(f"{len(cache)} species are cached; run again to resume.", file=sys.stderr)
        sys.exit(1)

    if client:
        print(f"\n{client.requests} API requests, {client.records} records received.")
    _save_cache(cache)
    print(f"\nAll queries done. Building synonym map ...")

    # Build synonym map: old_binomial → current AFS valid name
    # --merge starts from what is already shipped and only adds what is missing.
    synonyms: dict[str, str] = dict(data.get("synonyms", {})) if merge else {}
    mismatches: list[tuple[str, str]] = []

    # The cache is keyed by the name that was queried, so after the addenda demotes
    # a name (e.g. Beringraja rhina -> Caliraja rhina) its cache entry survives and
    # still points at a name that is no longer valid. Retarget those entries rather
    # than dropping them — the synonyms they carry (7 for Galeocerdo cuvier alone)
    # are legitimate and exist nowhere else.
    _overlay = addenda_overlay.load_overlay()
    demotions = ({r["from"]: r["to"] for r in _overlay["renames"]}
                 if _overlay is not None else {})

    # Two passes. A name flattened from a subspecies header ("Cyprinus tinca
    # auratus" -> "Cyprinus auratus") can collide with a real binomial belonging to
    # a different fish (Linnaeus's goldfish). Since first writer wins below, every
    # binomial-derived claim is laid down before any trinomial-derived one, so a
    # real name always outranks a flattened subspecies. 10 names collide this way.
    # Collect (target, name, is_flattened) once, then lay the claims down in two
    # passes so ordering is explicit rather than a side effect of cache order.
    claims: list[tuple[str, str, bool]] = []
    for binomial, entry in cache.items():
        binomial = demotions.get(binomial, binomial)
        if binomial not in data["valid_names"]:
            continue  # withdrawn from the List, or otherwise stale
        if entry.get("valid") is None:
            continue  # failed request; skip

        flattened = set(entry.get("from_trinomial", []))
        for old_name in entry.get("synonyms", []):
            # Drop epithets under 3 characters. These are source-side data errors
            # in the catalog ("um, Balistes Montrouzier [X.] 1857" — the epithet is
            # literally "um"), and engine.js's classifyName rejects anything shorter
            # than 3 anyway, so nothing usable is lost.
            parts = old_name.split()
            if len(parts) != 2 or len(parts[1]) < 3:
                continue
            claims.append((binomial, old_name, old_name in flattened))

        # Track names AFS considers valid that Eschmeyer considers outdated
        current = entry.get("current_name", "")
        if not entry.get("valid") and current and current != binomial:
            mismatches.append((binomial, current))

    for flattened_pass in (False, True):
        for binomial, old_name, is_flattened in claims:
            if is_flattened != flattened_pass:
                continue
            # Only add as synonym if it's not already a valid AFS name, and not a
            # valid extralimital species (Reviewer 1, round 2). Without the second
            # guard a valid non-North-American species (e.g. Misgurnus fossilis) is
            # mislabeled as an "outdated synonym" of an AFS congener.
            if old_name not in data["valid_names"] and old_name not in extralimital_valids:
                # In merge mode never clobber an existing edge — it may have been
                # retargeted by the addenda overlay and the cache still holds the
                # pre-addenda target.
                if merge and old_name in synonyms:
                    continue
                # A flattened subspecies never displaces a real binomial. Within a
                # pass the original last-writer-wins order is preserved, so this
                # change affects only binomial-vs-trinomial ties.
                if flattened_pass and old_name in synonyms:
                    continue
                synonyms[old_name] = binomial

    # Last, the catalog's verdicts on names the chain gate rejected. These were
    # each looked up on their own catalog page (and some decided by hand), so
    # they outrank the scraped claims above; an override is reported, since it
    # can mean a verdict has gone stale against a newer scrape.
    if CHAIN_VERDICTS_PATH.exists():
        with open(CHAIN_VERDICTS_PATH, encoding="utf-8") as f:
            verdicts = json.load(f)
        n_applied = apply_chain_verdicts(synonyms, verdicts, data["valid_names"],
                                         extralimital_valids)
        print(f"  Chain verdicts applied: {n_applied} of {len(verdicts)}")

    # Write enriched fish_names.json
    data["synonyms"] = synonyms
    data["metadata"]["synonym_source"] = "Eschmeyer's Catalog of Fishes"
    data["metadata"]["synonym_count"]  = len(synonyms)
    data["metadata"]["extralimital_excluded"] = sorted(extralimital_valids)
    data["metadata"]["synonym_generated"] = datetime.date.today().isoformat()

    # The date the catalog was actually queried over the network. This is what the
    # site's Eschmeyer citation renders, so it must NOT move on an offline rebuild
    # (--reparse / --rebuild-only do no fetching). synonym_generated does move, and
    # citing it would overstate when the data was last checked against the source.
    if accessed_override:
        data["metadata"]["synonym_accessed"] = accessed_override
    elif remaining:
        data["metadata"]["synonym_accessed"] = datetime.date.today().isoformat()
    elif "synonym_accessed" not in data["metadata"]:
        data["metadata"]["synonym_accessed"] = data["metadata"]["synonym_generated"]

    # Re-assert the addenda synonym layer. Rebuilding the map above would otherwise
    # revert the demotions, retargeting and curated pairs. Any script that writes
    # data["synonyms"] must do this — same reasoning as the extralimital filter.
    if _overlay is not None:
        stats = addenda_overlay.apply_synonyms(data, _overlay)
        addenda_overlay.stamp_metadata(data, _overlay, stats)
        synonyms = data["synonyms"]
        print(f"  Addenda overlay re-applied: {stats['demoted']} demoted, "
              f"{stats['retargeted']} retargeted, {stats['curated']} curated, "
              f"{stats['dangling_dropped']} dangling dropped")
        errs = addenda_overlay.check_invariants(data, _overlay)
        if errs:
            print("\nINVARIANT FAILURES — nothing written:", file=sys.stderr)
            for e in errs:
                print(f"  - {e}", file=sys.stderr)
            sys.exit(1)

    if dry_run:
        # Caches are still written (the scrape's work is never thrown away); only
        # fish_names.json is left alone, so the new map can be diffed against the
        # shipped one before anything is overwritten.
        out = Path(__file__).parent / "synonyms_dryrun.json"
        with open(out, "w", encoding="utf-8") as f:
            json.dump(data["synonyms"], f, ensure_ascii=False, indent=2, sort_keys=True)
        print(f"\n--dry-run: fish_names.json NOT written.")
        print(f"  Proposed map ({len(synonyms)} synonyms) written to {out.name} for diffing.")
        print(f"  Name mismatches : {len(mismatches)}  (AFS valid != Eschmeyer valid)")
        return

    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"\nfish_names.json updated.")
    print(f"  Synonyms added  : {len(synonyms)}")
    print(f"  Name mismatches : {len(mismatches)}  (AFS valid != Eschmeyer valid)")

    if mismatches:
        print("\n  First 10 mismatches:")
        for afs, esch in mismatches[:10]:
            print(f"    AFS: {afs:<35s}  Eschmeyer: {esch}")
        if len(mismatches) > 10:
            print(f"    ... and {len(mismatches) - 10} more (see eschmeyer_cache.json)")


def apply_chain_verdicts(synonyms: dict, verdicts: dict, valid_names: dict,
                         extralimital_valids: set) -> int:
    """Add each verdict that names a target to the synonym map; returns the count."""
    n = 0
    for name, v in verdicts.items():
        target = v.get("target")
        if v.get("verdict") not in CHAIN_VERDICTS_APPLIED or not target:
            continue
        if target not in valid_names:
            print(f"  WARNING: chain verdict {name} -> {target}: target is not a valid name; skipped")
            continue
        if name in valid_names or name in extralimital_valids:
            continue
        if synonyms.get(name, target) != target:
            print(f"  NOTE: chain verdict overrides {name} -> {synonyms[name]} with {target}")
        synonyms[name] = target
        n += 1
    return n


def _save_cache(cache: dict) -> None:
    with open(CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
