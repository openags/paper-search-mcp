import unittest
from unittest import mock
from urllib.parse import unquote

import requests

from paper_search_mcp.academic_platforms.doaj import DOAJSearcher, escape_plain_query


def check_api_accessible() -> bool:
    """Check whether DOAJ API is reachable."""
    try:
        response = requests.get(
            "https://doaj.org/api/search/articles/machine%20learning",
            params={"pageSize": 1},
            timeout=10,
        )
        return response.status_code == 200
    except Exception:
        return False


class TestDOAJSearcher(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api_accessible = check_api_accessible()
        if not cls.api_accessible:
            print("\nWarning: DOAJ API is not accessible, network tests will be skipped")

    def setUp(self):
        self.searcher = DOAJSearcher()

    def test_search_basic(self):
        if not self.api_accessible:
            self.skipTest("DOAJ API is not accessible")

        papers = self.searcher.search("machine learning", max_results=3)
        self.assertIsInstance(papers, list)
        self.assertTrue(len(papers) >= 0)

        if papers:
            first = papers[0]
            self.assertTrue(first.title)
            self.assertEqual(first.source, "doaj")

    def test_build_lucene_query(self):
        query = self.searcher._build_lucene_query(
            "transformer",
            {
                "year": "2020-2024",
                "journal": "1234-5678",
                "language": "en",
                "subject": "computer science",
            },
        )

        self.assertEqual(
            query,
            '((transformer)) AND (bibjson.year:[2020 TO 2024]) AND (issn:"1234-5678")'
            ' AND (bibjson.journal.language:"en")'
            ' AND (bibjson.subject.term:"computer science")',
        )

    def test_build_lucene_query_journal_publisher_country(self):
        query = self.searcher._build_lucene_query(
            "",
            {"year": 2015, "journal": "IEEE Access", "publisher": 'Say "Hi"',
             "country": "BR"},
        )
        self.assertEqual(
            query,
            '(bibjson.year:"2015") AND (bibjson.journal.title:"IEEE Access")'
            ' AND (bibjson.journal.publisher:"Say \\"Hi\\"")'
            ' AND (bibjson.journal.country:"BR")',
        )

    def test_build_lucene_query_without_terms_matches_all(self):
        self.assertEqual(self.searcher._build_lucene_query("", {}), "*:*")

    def test_escape_plain_query(self):
        self.assertEqual(
            escape_plain_query("Telehealth for Healthcare: Evidence Map"),
            "Telehealth for Healthcare Evidence Map",
        )
        self.assertEqual(escape_plain_query("Deep-Eddies : Detection?"),
                         "Deep\\-Eddies Detection")
        self.assertEqual(escape_plain_query("Title:Subtitle"), "Title:Subtitle")
        for query in ('bibjson.title:"exact"', "deep AND learning", '"a phrase"',
                      "+must -not", "learn*"):
            self.assertEqual(escape_plain_query(query), query)

    def test_search_sends_escaped_query_and_filters_in_path(self):
        response = mock.Mock()
        response.json.return_value = {"total": 0, "results": []}
        with mock.patch.object(self.searcher.session, "get", return_value=response) as get:
            self.searcher.search("Healthcare: Evidence", max_results=5, year=2015)
        url = get.call_args.args[0]
        self.assertEqual(
            unquote(url.rsplit("/", 1)[1]),
            '((Healthcare Evidence)) AND (bibjson.year:"2015")',
        )
        self.assertNotIn("query", get.call_args.kwargs["params"])

    def test_parse_doaj_item_minimal(self):
        item = {
            "id": "abc123",
            "bibjson": {
                "title": "DOAJ Parser Test",
                "author": [{"name": "Alice"}],
                "identifier": [{"type": "doi", "id": "10.1000/doaj-test"}],
                "year": "2023",
                "link": [{"type": "fulltext", "url": "https://example.org/test.pdf"}],
            },
        }

        paper = self.searcher._parse_doaj_item(item)
        self.assertIsNotNone(paper)
        if paper:
            self.assertEqual(paper.source, "doaj")
            self.assertEqual(paper.title, "DOAJ Parser Test")
            self.assertEqual(paper.doi, "10.1000/doaj-test")

    def test_parse_doaj_item_invalid(self):
        paper = self.searcher._parse_doaj_item({"bibjson": {}})
        self.assertIsNone(paper)


if __name__ == "__main__":
    unittest.main()
