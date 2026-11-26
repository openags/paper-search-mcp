import unittest
from unittest import mock

import requests

from paper_search_mcp.academic_platforms.zenodo import ZenodoSearcher, build_zenodo_query


def check_api_accessible() -> bool:
    """Check whether Zenodo API is reachable."""
    try:
        response = requests.get(
            "https://zenodo.org/api/records",
            params={"q": "machine learning", "size": 1},
            timeout=10,
        )
        return response.status_code == 200
    except Exception:
        return False


class TestZenodoSearcher(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api_accessible = check_api_accessible()
        if not cls.api_accessible:
            print("\nWarning: Zenodo API is not accessible, network tests will be skipped")

    def setUp(self):
        self.searcher = ZenodoSearcher()

    def test_search_basic(self):
        if not self.api_accessible:
            self.skipTest("Zenodo API is not accessible")

        papers = self.searcher.search("machine learning", max_results=3)
        self.assertIsInstance(papers, list)
        self.assertTrue(len(papers) >= 0)

        if papers:
            first = papers[0]
            self.assertTrue(first.title)
            self.assertEqual(first.source, "zenodo")

    def test_extract_record_id(self):
        self.assertEqual(self.searcher._extract_record_id("10.5281/zenodo.1234567"), "1234567")
        self.assertEqual(self.searcher._extract_record_id("1234567"), "1234567")
        self.assertEqual(self.searcher._extract_record_id("not-a-zenodo-id"), "")

    def test_parse_record_minimal(self):
        hit = {
            "id": 12345,
            "doi": "10.5281/zenodo.12345",
            "metadata": {
                "title": "Zenodo Parser Test",
                "creators": [{"name": "Alice Example"}, {"name": "Bob Example"}],
                "description": "<p>Test abstract</p>",
                "publication_date": "2024-01-15",
            },
            "files": [
                {
                    "key": "paper.pdf",
                    "links": {"self": "https://zenodo.org/records/12345/files/paper.pdf"},
                }
            ],
            "links": {"html": "https://zenodo.org/record/12345"},
        }

        paper = self.searcher._parse_record(hit)
        self.assertIsNotNone(paper)
        if paper:
            self.assertEqual(paper.source, "zenodo")
            self.assertEqual(paper.title, "Zenodo Parser Test")
            self.assertEqual(paper.doi, "10.5281/zenodo.12345")
            self.assertTrue(paper.pdf_url.endswith("paper.pdf"))

    def test_parse_record_invalid(self):
        paper = self.searcher._parse_record({"metadata": {}})
        self.assertIsNone(paper)


if __name__ == "__main__":
    unittest.main()


class TestZenodoQueryBuilding(unittest.TestCase):
    def test_plain_text_requires_every_word(self):
        self.assertEqual(
            build_zenodo_query("capability URLs context cost"),
            "+capability +URLs +context +cost",
        )

    def test_title_punctuation_is_escaped(self):
        self.assertEqual(
            build_zenodo_query("Return by Reference: Bounding Tool-Output Cost"),
            "+Return +by +Reference +Bounding +Tool\\-Output +Cost",
        )
        self.assertEqual(build_zenodo_query("C++ templates"), "+C\\+\\+ +templates")

    def test_trailing_question_mark_and_lone_dash_are_text(self):
        self.assertEqual(build_zenodo_query("Is Attention All You Need?"),
                         "+Is +Attention +All +You +Need")
        self.assertEqual(build_zenodo_query("Ebola - a review"), "+Ebola +a +review")

    def test_bare_doi_uses_doi_field(self):
        for doi in ("10.5281/zenodo.24477585", "https://doi.org/10.5281/zenodo.24477585",
                    "doi:10.5281/zenodo.24477585"):
            self.assertEqual(build_zenodo_query(doi), 'doi:"10.5281/zenodo.24477585"')

    def test_search_syntax_is_passed_through(self):
        for query in ('title:"Return by Reference"', "creators.name:Lemenkov*",
                      "deep AND learning", "+must -not", "machin*", "colour~",
                      '"exact phrase"', "publication_date:[2020 TO 2021]"):
            self.assertEqual(build_zenodo_query(query), query)

    def test_blank_query(self):
        self.assertEqual(build_zenodo_query("   "), "")


class TestZenodoSearchParams(unittest.TestCase):
    def _params(self, *args, **kwargs):
        searcher = ZenodoSearcher()
        response = mock.Mock()
        response.json.return_value = {"hits": {"hits": []}}
        with mock.patch.object(searcher.session, "get", return_value=response) as get:
            searcher.search(*args, **kwargs)
        return get.call_args.kwargs["params"]

    def test_defaults_to_relevance_ranking(self):
        params = self._params("machine learning")
        self.assertEqual(params["sort"], "bestmatch")
        self.assertEqual(params["q"], "+machine +learning")

    def test_sort_can_be_overridden(self):
        self.assertEqual(self._params("machine learning", sort="mostrecent")["sort"],
                         "mostrecent")

    def test_year_filter_wraps_translated_query(self):
        self.assertEqual(
            self._params("frozen soils", year=2021)["q"],
            "(+frozen +soils) AND publication_date:[2021-01-01 TO 2021-12-31]",
        )
