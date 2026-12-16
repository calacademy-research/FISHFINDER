"""
Regression tests for the catalog parser in scrape_eschmeyer.py.

Run: uv run --with requests python -m unittest test_scraper_parsing -v

No network: each case is a catalog record as the ECoF Data API returns it, cut
down to the fields the parser reads. test_ecof_api.py covers the requests.

Five defects motivated the original tests, all found in September 2026 (the
fifth early October), when the parser read the catalog's HTML pages:

1. DECAPITATION. Type-locality prose was read as an entry header ("Unalaska
   Island, Bering Sea [North Pacific]" shipped the synonym "Bering sland").

2. TRINOMIAL BLINDNESS. A subspecies header never matched, so its status line
   was attributed to whatever entry preceded it.

3. HYPHEN TRUNCATION. The binomial-capturing patterns used a bare [a-z]+ for the
   epithet, so "x-punctatus" was captured as "x". That produced phantom names
   ("Hybopsis x", "Erimystax x", "Astroscopus y") and truncated current_name.

4. ASCII-ONLY AUTHORS. Headers by Lutken, Gunther or Lacepede never matched.

5. UNGATED HISTORICAL CHAIN. Every "Synonym of X" bullet in an entry was read as
   a former name of the page's species. A bullet is one author's placement, and
   an author who put the entry under a different species is disagreeing:
   "pullus, Pimelodus ... Synonym of Ictalurus melas -- (La Rivers 1994)" on the
   Ameiurus nebulosus page shipped Ictalurus melas -> Brown Bullhead. Fixing it
   removed 63 shipped edges and retargeted 13 (Coris julis -> Tautoga onitis was
   one). The rejected names are checked in the catalog by verify_chain_names.py.

Defects 1, 2 and 4 were failures to find an entry's header in page text. The API
returns each entry as a record with its epithet, genus and rank as fields, so
there is no header to find and those tests are gone with the pattern they
tested. TestRecordFields checks the same entries are read correctly from
records. Defects 3 and 5 are in rules that still run, on each record's status
lines, and their tests are kept.
"""

import unittest

from scrape_eschmeyer import (apply_chain_verdicts, entry_genus, is_trinomial, parse_records,
                              status_text)
from verify_chain_names import classify, own_entries


PHRASES = {"Valid": "Valid as", "Synonym": "Synonym of", "Uncertain": "Uncertain as"}


def record(epithet, described_in, status, current_name, history=None, rank_word=None):
    """A catalog record with the fields the parser reads. `rank_word` is the
    "var." or "forma" the catalog prints for a variety."""
    return {"epithet": epithet, "described_in": described_in,
            "infrasubspecific_rank": rank_word, "status": status,
            "current_name": current_name, "status_history": history,
            "current_status_text": (f"{PHRASES[status]} *{current_name}* (Author 1900)."
                                    if status else None)}


class TestRecordFields(unittest.TestCase):
    """The genus and the status lines the parser takes from a record."""

    def test_binomial(self):
        self.assertEqual(entry_genus(record("sladeni", "Argyropelecus", "Valid",
                                            "Argyropelecus sladeni")), "Argyropelecus")

    def test_trinomial(self):
        # Defect 2: "hawaiensis, Argyropelecus lynchus Schultz [L. P.] 1961".
        self.assertEqual(entry_genus(record("hawaiensis", "Argyropelecus lynchus", "Synonym",
                                            "Argyropelecus sladeni")),
                         "Argyropelecus")

    def test_subgenus_parenthetical(self):
        r = record("rhina", "Raja (Beringraja)", "Valid", "Caliraja rhina")
        self.assertEqual(entry_genus(r), "Raja")
        self.assertFalse(is_trinomial(r))

    def test_parent_species_makes_a_trinomial(self):
        self.assertTrue(is_trinomial(record("hawaiensis", "Argyropelecus lynchus", "Synonym",
                                            "Argyropelecus sladeni")))

    def test_status_text_drops_italic_marks_and_adds_current_status(self):
        r = record("pullus", "Pimelodus", "Synonym", "Ameiurus nebulosus",
                   "▌Synonym of *Ictalurus melas* (Rafinesque 1820) -- (La Rivers 1994:494 [ref. 23389]).")
        self.assertEqual(
            status_text(r),
            "▌Synonym of Ictalurus melas (Rafinesque 1820) -- (La Rivers 1994:494 [ref. 23389])."
            " Current status: Synonym of Ameiurus nebulosus (Author 1900).")

    def test_record_with_no_status_has_no_current_status_line(self):
        self.assertEqual(status_text(record("niger", "Stomias", None, None)), "")


class TestHyphenatedEpithets(unittest.TestCase):
    """Defect 3: hyphenated epithets must survive intact, not truncate at the hyphen."""

    def test_synonym_chain_keeps_hyphen(self):
        records = [record("x-punctata", "Hybopsis", "Synonym", "Erimystax x-punctatus")]
        r = parse_records(records, "Erimystax", "x-punctatus")
        self.assertIn("Hybopsis x-punctata", r["synonyms"])
        self.assertNotIn("Hybopsis x", r["synonyms"])
        self.assertNotIn("Erimystax x", r["synonyms"])

    def test_current_name_keeps_hyphen(self):
        records = [record("x-punctata", "Hybopsis", "Valid", "Erimystax x-punctatus")]
        r = parse_records(records, "Erimystax", "x-punctatus")
        self.assertEqual(r["current_name"], "Erimystax x-punctatus")

    def test_plain_epithet_unaffected(self):
        records = [record("ectenes", "Careproctus", "Valid", "Careproctus ectenes")]
        r = parse_records(records, "Careproctus", "ectenes")
        self.assertEqual(r["current_name"], "Careproctus ectenes")


class TestTrinomialRecovery(unittest.TestCase):
    """Defect 2, end to end: a subspecies entry must yield its Genus+epithet name."""

    def test_subspecies_entry_yields_synonym(self):
        records = [record("hawaiensis", "Argyropelecus lynchus", "Synonym",
                          "Argyropelecus sladeni")]
        r = parse_records(records, "Argyropelecus", "sladeni")
        self.assertIn("Argyropelecus hawaiensis", r["synonyms"])
        self.assertIn("Argyropelecus hawaiensis", r["from_trinomial"])

    def test_variety_entry_yields_no_name_but_its_status_lines_are_read(self):
        # "Salmo lacustris var. rhenana" must not become "Salmo rhenana". The
        # older combination its status history cites is still collected.
        records = [record("rhenana", "Salmo lacustris", "Synonym", "Salmo trutta",
                          "▌Synonym of *Trutta trutta* (Linnaeus 1758) -- (x).", rank_word="var.")]
        r = parse_records(records, "Salmo", "trutta")
        self.assertEqual(r["synonyms"], ["Trutta trutta"])
        self.assertEqual(r["from_trinomial"], [])


# Reconstructed from the Ameiurus nebulosus page. "felis" sits 2 edits from
# "melas", which is why page epithets are allowed 1 edit and not 2.
NEBULOSUS_PAGE = [
    record("felis", "Pimelodus", "Synonym", "Ameiurus nebulosus",
           "▌Synonym of *Ictalurus nebulosus* (Lesueur 1819) -- (La Rivers 1994)."),
    record("pullus", "Pimelodus", "Synonym", "Ameiurus nebulosus",
           "▌Synonym of *Ictalurus nebulosus* (Lesueur 1819) -- (Smith 1986).  "
           "▌Synonym of *Ictalurus melas* (Rafinesque 1820) -- (La Rivers 1994).  "
           "▌Synonym of *Ameiurus nebulosus* (Lesueur 1819) -- (Ferraris 2007)."),
]


class TestChainGate(unittest.TestCase):
    """Defect 5: a 'Synonym of X' bullet names the target only if the page ties X to it."""

    def test_disputed_placement_is_rejected(self):
        r = parse_records(NEBULOSUS_PAGE, "Ameiurus", "nebulosus")
        self.assertNotIn("Ictalurus melas", r["synonyms"])
        self.assertIn("Ictalurus melas", r["chain_rejected"])

    def test_older_combination_of_target_is_kept(self):
        r = parse_records(NEBULOSUS_PAGE, "Ameiurus", "nebulosus")
        self.assertIn("Ictalurus nebulosus", r["synonyms"])
        self.assertIn("Pimelodus pullus", r["synonyms"])

    def test_misspelling_of_target_is_kept(self):
        records = [record("omul", "Salmo", "Synonym", "Coregonus autumnalis",
                          "▌Synonym of *Coregonus autumanlis* (Pallas 1776) -- (x).")]
        r = parse_records(records, "Coregonus", "autumnalis")
        self.assertIn("Coregonus autumanlis", r["synonyms"])

    def test_name_the_page_lumps_into_target_is_kept(self):
        # Mobula japanica is "Valid as" for an entry the page places under the
        # target, so a bullet naming it is a former name of the target.
        records = [
            record("japanica", "Cephaloptera", "Synonym", "Mobula mobular",
                   "▌Valid as *Mobula japanica* (Müller & Henle 1841) -- (a)."),
            record("rancureli", "Mobula", "Synonym", "Mobula mobular",
                   "▌Synonym of *Mobula japanica* (Müller & Henle 1841) -- (b)."),
        ]
        r = parse_records(records, "Mobula", "mobular")
        self.assertIn("Mobula japanica", r["synonyms"])
        self.assertEqual(r["chain_rejected"], [])


VALID = {"Antennarius scaber", "Tautoga onitis", "Ameiurus melas", "Ameiurus nebulosus",
         "Careproctus pycnosoma", "Careproctus gilberti"}


class TestChainVerification(unittest.TestCase):
    """verify_chain_names.classify on a rejected name's own catalog page."""

    def test_prior_edition_name_is_kept(self):
        page = [record("striatus", "Lophius", "Valid", "Antennarius striatus",
                       "▌Valid as *Antennarius striatus* (Shaw 1794) -- (Nelson et al. 2004:93 "
                       "[ref. 27807], Page et al. 2013:97 [ref. 32708]).")]
        r = classify("Antennarius striatus", ["Antennarius scaber"], [page], [], VALID, {})
        self.assertEqual((r["verdict"], r["target"]), ("prior_edition", "Antennarius scaber"))
        self.assertEqual(r["afs_editions"], ["6th", "7th"])

    def test_valid_extralimital_species_is_removed(self):
        page = [record("julis", "Labrus", "Valid", "Coris julis")]
        r = classify("Coris julis", ["Tautoga onitis"], [page], [], VALID, {})
        self.assertEqual(r["verdict"], "remove")

    def test_name_of_another_listed_species_is_retargeted(self):
        page = [record("melas", "Silurus", "Valid", "Ameiurus melas",
                       "▌Valid as *Ictalurus melas* (Rafinesque 1820) -- (a).")]
        r = classify("Ictalurus melas", ["Ameiurus nebulosus"], [page], [], VALID, {})
        self.assertEqual((r["verdict"], r["target"]), ("retarget", "Ameiurus melas"))

    def test_catalog_name_translated_to_list_name(self):
        # The catalog's Allinectes pycnosoma is the List's Careproctus pycnosoma.
        page = [record("pycnosoma", "Careproctus", "Valid", "Allinectes pycnosoma",
                       "▌Valid as *Allocareproctus pycnosoma* (Gilbert 1896) -- (a).")]
        r = classify("Allocareproctus pycnosoma", ["Careproctus gilberti"], [page], [], VALID,
                     {"Allinectes pycnosoma": "Careproctus pycnosoma"})
        self.assertEqual((r["verdict"], r["target"]), ("retarget", "Careproctus pycnosoma"))

    def test_no_fuzzy_entry_match(self):
        # caurinus is 2 edits from marinus; matching it resolved Sebastes marinus
        # to the Copper Rockfish in an early version.
        page = [record("caurinus", "Sebastes", "Valid", "Sebastes caurinus")]
        self.assertEqual(own_entries(page, "Sebastes marinus"), [])
        r = classify("Sebastes marinus", ["Sebastes norvegicus"], [page], [], VALID, {})
        self.assertEqual(r["verdict"], "review")


    def test_variety_entry_is_the_names_own_entry(self):
        # "pilchardus, Clupea harengus var." is Sardina pilchardus's own entry.
        page = [record("pilchardus", "Clupea harengus", "Valid", "Sardina pilchardus",
                       rank_word="var.")]
        r = classify("Sardina pilchardus", ["Sardinops sagax"], [page], [], VALID, {})
        self.assertEqual((r["verdict"], r["catalog_status"]),
                         ("remove", "Valid as Sardina pilchardus"))


class TestApplyChainVerdicts(unittest.TestCase):

    def test_applies_only_verdicts_with_a_valid_target(self):
        syn = {}
        n = apply_chain_verdicts(syn, {
            "Antennarius striatus": {"verdict": "prior_edition", "target": "Antennarius scaber"},
            "Coris julis": {"verdict": "remove", "target": None},
            "Foo bar": {"verdict": "restore", "target": "Not listed"},
        }, VALID, set())
        self.assertEqual(syn, {"Antennarius striatus": "Antennarius scaber"})
        self.assertEqual(n, 1)

    def test_never_maps_a_valid_or_extralimital_name(self):
        syn = {}
        apply_chain_verdicts(syn, {
            "Ameiurus melas": {"verdict": "restore", "target": "Ameiurus nebulosus"},
            "Misgurnus fossilis": {"verdict": "restore", "target": "Tautoga onitis"},
        }, VALID, {"Misgurnus fossilis"})
        self.assertEqual(syn, {})


if __name__ == "__main__":
    unittest.main()
