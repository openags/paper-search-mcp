import unittest
from unittest.mock import Mock, patch

from paper_search_mcp.academic_platforms.pubmed import PubMedSearcher


class TestPubMedSearcher(unittest.TestCase):
    def test_search(self):
        searcher = PubMedSearcher()
        papers = searcher.search("machine learning", max_results=10)
        print(f"Found {len(papers)} papers for query 'machine learning':")
        for i, paper in enumerate(papers, 1):
            print(f"{i}. {paper.title} (ID: {paper.paper_id})")
        self.assertEqual(len(papers), 10)
        self.assertTrue(papers[0].title)

    def test_doi_comes_from_article_metadata(self):
        cases = [
            ('', '<ArticleId IdType="doi"> 10.1000/article </ArticleId>', '10.1000/article'),
            ('', '', ''),
            ('<ELocationID EIdType="doi" ValidYN="N">10.1000/invalid</ELocationID>',
             '<ArticleId IdType="doi">10.1000/corrected</ArticleId>', '10.1000/corrected'),
            ('<ELocationID EIdType="doi">10.1000/original</ELocationID>',
             '<ArticleId IdType="doi">10.1000/other</ArticleId>', '10.1000/original'),
        ]
        for location, article_id, expected in cases:
            with self.subTest(expected=expected):
                search = Mock(content=b"<eSearchResult><IdList><Id>123</Id></IdList></eSearchResult>")
                fetch = Mock(content=f"""
                    <PubmedArticleSet><PubmedArticle>
                      <MedlineCitation><PMID>123</PMID><Article>
                        <ArticleTitle>Analysis</ArticleTitle>{location}
                        <Abstract><AbstractText>Data from 10.1000/dataset</AbstractText></Abstract>
                      </Article></MedlineCitation>
                      <PubmedData>
                        <ArticleIdList><ArticleId IdType="pubmed">123</ArticleId>{article_id}</ArticleIdList>
                        <ReferenceList><Reference><ArticleIdList>
                          <ArticleId IdType="doi">10.1000/reference</ArticleId>
                        </ArticleIdList></Reference></ReferenceList>
                      </PubmedData>
                    </PubmedArticle></PubmedArticleSet>
                """.encode())
                with patch("paper_search_mcp.academic_platforms.pubmed.requests.get",
                           side_effect=[search, fetch]):
                    paper, = PubMedSearcher().search("analysis")
                self.assertEqual(paper.doi, expected)
                self.assertEqual(paper.abstract, "Data from 10.1000/dataset")

    def test_pdf_unsupported(self):
        searcher = PubMedSearcher()
        with self.assertRaises(NotImplementedError):
            searcher.download_pdf("12345678", "./downloads")

    def test_read_paper_message(self):
        searcher = PubMedSearcher()
        message = searcher.read_paper("12345678")
        self.assertIn("PubMed papers cannot be read directly", message)


if __name__ == "__main__":
    unittest.main()
