"""
Tests of the catalog access through the ECoF Data API (ecof_api.py and the
scripts built on it). They make real requests, about 15 per run, so they need a
key and are skipped without one:

    ECOF_API_KEY=ecof_... uv run --with requests python -m unittest test_ecof_api -v

Set ECOF_API_URL to run them against a test instance. The catalog is revised
daily; each case below is a long-settled placement, chosen so that a failure
means the access code broke and not that a fish was renamed.
"""

import os
import unittest
from unittest import mock

import ecof_api
import scrape_eschmeyer as esch
import verify_chain_names
from meta_analysis import verify_extralimital

HAVE_KEY = bool(os.environ.get("ECOF_API_KEY"))


class TestRefusals(unittest.TestCase):
    """A missing or rejected key stops with a message that says what to do."""

    def test_missing_key(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("ECOF_API_KEY", None)
            with self.assertRaises(ecof_api.ApiError) as cm:
                ecof_api.Client()
        self.assertIn("ECOF_API_KEY is not set", str(cm.exception))
        self.assertIn(ecof_api.API_URL, str(cm.exception))

    @unittest.skipUnless(HAVE_KEY, "ECOF_API_KEY not set")
    def test_unknown_key_is_a_401_with_the_signup_address(self):
        with mock.patch.dict(os.environ, {"ECOF_API_KEY": "ecof_not-a-key"}):
            client = ecof_api.Client()
        with self.assertRaises(ecof_api.ApiError) as cm:
            client.species(genus="Salmo", species="trutta")
        self.assertIn("HTTP 401", str(cm.exception))
        self.assertIn("Unknown API key", str(cm.exception))
        self.assertIn(f"Get a key at {ecof_api.API_URL}/", str(cm.exception))


@unittest.skipUnless(HAVE_KEY, "ECOF_API_KEY not set")
class TestCatalogAccess(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.client = ecof_api.Client()

    def test_species_page(self):
        # Strict synonyms, a subspecies entry, an older combination from the
        # status history, and a placement the chain gate must refuse.
        records = esch.fetch_pages(self.client, ["Ameiurus nebulosus"])["Ameiurus nebulosus"]
        r = esch.parse_records(records, "Ameiurus", "nebulosus")
        self.assertEqual(r["current_name"], "Ameiurus nebulosus")
        for name in ("Pimelodus pullus", "Pimelodus nebulosus", "Ictalurus nebulosus"):
            self.assertIn(name, r["synonyms"])
        self.assertIn("Ictalurus pannonicus", r["from_trinomial"])
        self.assertIn("Ictalurus melas", r["chain_rejected"])
        self.assertNotIn("Ictalurus melas", r["synonyms"])

    def test_other_genus_placements(self):
        # "terraenovae, Squalus" was also "Valid as Scoliodon terraenovae".
        records = esch.fetch_pages(self.client, ["Rhizoprionodon terraenovae"])["Rhizoprionodon terraenovae"]
        r = esch.parse_records(records, "Rhizoprionodon", "terraenovae")
        self.assertTrue(r["valid"])
        self.assertIn("Squalus terraenovae", r["synonyms"])
        self.assertIn("Scoliodon terraenovae", r["synonyms"])

    def test_genus_transfer_fallback(self):
        # The catalog has no Alburnops bairdi; it is Notropis bairdi there, and
        # the status history records the Alburnops placement.
        page = esch.fetch_pages(self.client, ["Alburnops bairdi"])["Alburnops bairdi"]
        entry, records, retry_genus = esch.query_species(
            self.client, "Alburnops", "bairdi", "(Hubbs & Ortenburger, 1929)", "Leuciscidae", page)
        self.assertEqual(retry_genus, "Notropis")
        self.assertIn("Notropis bairdi", entry["synonyms"])
        self.assertTrue(records)

    def test_unknown_name_is_an_empty_entry(self):
        page = esch.fetch_pages(self.client, ["Zzyzx nonexistens"])["Zzyzx nonexistens"]
        entry, records, retry_genus = esch.query_species(
            self.client, "Zzyzx", "nonexistens", "Smith, 1900", "Leuciscidae", page)
        self.assertEqual(records, [])
        self.assertEqual((entry["current_name"], entry["synonyms"]), ("", []))

    def test_chain_name_verdicts(self):
        # Ictalurus melas, refused on the Ameiurus nebulosus page, is the
        # catalog's Ameiurus melas, described as Silurus melas: the name query
        # finds nothing and the phrase search finds the entry. Antennarius
        # striatus is valid elsewhere, but the 6th and 7th edition lists used it
        # for what is now A. scaber.
        valid = {"Ameiurus melas", "Ameiurus nebulosus", "Antennarius scaber"}
        page = esch.fetch_pages(self.client, ["Ictalurus melas"])["Ictalurus melas"]
        self.assertEqual(verify_chain_names.own_entries(page, "Ictalurus melas"), [])
        found = esch.fetch_records(self.client, q="Ictalurus melas", phrase="true")
        r = verify_chain_names.classify(
            "Ictalurus melas", ["Ameiurus nebulosus"], [page, found], [], valid, {})
        self.assertEqual((r["verdict"], r["target"]), ("retarget", "Ameiurus melas"))
        page = esch.fetch_pages(self.client, ["Antennarius striatus"])["Antennarius striatus"]
        r = verify_chain_names.classify(
            "Antennarius striatus", ["Antennarius scaber"], [page], [], valid, {})
        self.assertEqual((r["verdict"], r["target"]), ("prior_edition", "Antennarius scaber"))
        self.assertEqual(r["afs_editions"], ["6th", "7th"])

    def test_phrase_search_finds_a_name_spelled_unlike_its_entry(self):
        # "saltatrix, Perca" is now Kyphosus sectatrix and was once "Valid as
        # Kyphosus sectator": neither of its own epithets is "sectator".
        found = esch.fetch_records(self.client, q="Kyphosus sectator", phrase="true")
        r = verify_chain_names.classify("Kyphosus sectator", ["Kyphosus bigibbus"], [[], found],
                                        [], {"Kyphosus sectatrix"}, {})
        self.assertEqual((r["verdict"], r["target"]), ("retarget", "Kyphosus sectatrix"))

    def test_many_species_are_one_request(self):
        before = self.client.requests
        pages = esch.fetch_pages(self.client, ["Ameiurus nebulosus", "Salmo trutta"])
        self.assertEqual(self.client.requests - before, 1)
        for records in pages.values():
            self.assertTrue(all(r["status_history"] for r in records))

    def test_record_described_under_the_name_but_now_another_is_read_too(self):
        # Pimelodus pullus is nobody's current name; its own record must still
        # arrive with its status history.
        records = esch.fetch_pages(self.client, ["Pimelodus pullus"])["Pimelodus pullus"]
        self.assertEqual([r["current_name"] for r in records], ["Ameiurus nebulosus"])
        self.assertIn("Ictalurus melas", records[0]["status_history"])

    def test_extralimital_statuses_in_one_request(self):
        before = self.client.requests
        statuses = verify_extralimital.name_statuses(
            self.client, ["Coris julis", "Pimelodus pullus", "Zzyzx nonexistens"])
        self.assertEqual(self.client.requests - before, 1)
        self.assertEqual(statuses["Coris julis"][0], ["Coris julis"])            # valid as
        self.assertEqual(statuses["Pimelodus pullus"][1], ["Ameiurus nebulosus"])  # synonym of
        self.assertEqual(statuses["Zzyzx nonexistens"], ([], [], []))


if __name__ == "__main__":
    unittest.main()
