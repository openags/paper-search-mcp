import unittest
from unittest import mock
import requests

from paper_search_mcp.academic_platforms.hal import HALSearcher, escape_plain_query


def check_api_accessible() -> bool:
    """Check whether HAL API is reachable."""
    try:
        response = requests.get(
            "https://api.archives-ouvertes.fr/search/",
            params={"q": "machine learning", "rows": 1, "wt": "json"},
            timeout=10,
        )
        return response.status_code == 200
    except Exception:
        return False


class TestHALSearcher(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api_accessible = check_api_accessible()
        if not cls.api_accessible:
            print("\nWarning: HAL API is not accessible, network tests will be skipped")

    def setUp(self):
        self.searcher = HALSearcher()

    def test_search_basic(self):
        if not self.api_accessible:
            self.skipTest("HAL API is not accessible")

        papers = self.searcher.search("machine learning", max_results=3)
        self.assertIsInstance(papers, list)
        self.assertTrue(len(papers) >= 0)

        if papers:
            first = papers[0]
            self.assertTrue(first.title)
            self.assertEqual(first.source, "hal")

    def test_normalise_id(self):
        self.assertEqual(self.searcher._normalise_id("hal:hal-01234567"), "hal-01234567")
        self.assertEqual(self.searcher._normalise_id("hal-01234567"), "hal-01234567")

    def test_parse_doc_minimal(self):
        doc = {
            "halId_s": "hal-01234567",
            "title_s": ["HAL Parser Test"],
            "authFullName_s": ["Alice Example", "Bob Example"],
            "abstract_s": ["This is a test abstract"],
            "doiId_s": "10.1000/hal-test",
            "publicationDateY_i": 2023,
            "fileMain_s": "https://hal.science/hal-01234567/document",
            "uri_s": "https://hal.science/hal-01234567",
        }

        paper = self.searcher._parse_doc(doc)
        self.assertIsNotNone(paper)
        if paper:
            self.assertEqual(paper.source, "hal")
            self.assertEqual(paper.paper_id, "hal:hal-01234567")
            self.assertEqual(paper.title, "HAL Parser Test")
            self.assertEqual(paper.doi, "10.1000/hal-test")

    def test_parse_doc_invalid(self):
        paper = self.searcher._parse_doc({})
        self.assertIsNone(paper)


if __name__ == "__main__":
    unittest.main()


class TestHALQueryEscaping(unittest.TestCase):
    def test_title_punctuation_is_escaped(self):
        self.assertEqual(
            escape_plain_query("Scikit-learn: Machine Learning in Python"),
            "Scikit\\-learn Machine Learning in Python",
        )
        self.assertEqual(
            escape_plain_query("Deep-Eddies : Deep Learning for Eddy Detection"),
            "Deep\\-Eddies Deep Learning for Eddy Detection",
        )

    def test_search_syntax_is_passed_through(self):
        for query in ('title_t:"Scikit-learn"', "Title:Subtitle", "deep AND learning",
                      '"a phrase"', "+must -not", "learn*", "year_i:[2020 TO 2021]"):
            self.assertEqual(escape_plain_query(query), query)

    def test_search_sends_escaped_query(self):
        searcher = HALSearcher()
        response = mock.Mock()
        response.json.return_value = {"response": {"docs": []}}
        with mock.patch.object(searcher.session, "get", return_value=response) as get:
            searcher.search("Scikit-learn: Machine Learning", max_results=3, year=2011)
        params = get.call_args.kwargs["params"]
        self.assertEqual(params["q"], "Scikit\\-learn Machine Learning")
        self.assertEqual(params["fq"], "publicationDateY_i:2011")
        self.assertEqual(params["sort"], "score desc")
