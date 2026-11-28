import unittest
from unittest import mock

from paper_search_mcp.academic_platforms.pmc import PMCSearcher

EMPTY_ESEARCH = b"<eSearchResult><IdList></IdList></eSearchResult>"


class TestPMCSearchSort(unittest.TestCase):
    def _search_params(self, *args, **kwargs):
        searcher = PMCSearcher()
        response = mock.Mock(content=EMPTY_ESEARCH)
        with mock.patch.object(searcher.session, "get", return_value=response) as get:
            self.assertEqual(searcher.search(*args, **kwargs), [])
        return get.call_args.kwargs["params"]

    def test_defaults_to_relevance(self):
        params = self._search_params("protein structure prediction")
        self.assertEqual(params["db"], "pmc")
        self.assertEqual(params["sort"], "relevance")

    def test_sort_can_be_overridden(self):
        self.assertEqual(self._search_params("protein", sort="pub_date")["sort"], "pub_date")


if __name__ == "__main__":
    unittest.main()
