- Check and scrub recall queries once per request before any external use.
  Hybrid, proactive and DRIFT recall use local keyword retrieval, and skip
  reranking and corrective grading and web search, when the check withholds
  the query. Recall eval events record only the checked text, and the
  relevance judge skips a withheld query.
