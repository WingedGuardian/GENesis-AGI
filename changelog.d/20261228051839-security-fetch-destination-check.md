- **Web fetches refuse destinations on this machine or its private network.**
  The `web_fetch` tool, the dashboard's tool API, knowledge ingestion of a URL,
  corrective search and recon web monitoring now refuse, with "destination not
  allowed", any loopback, private, link-local, tailnet or other non-public
  address, however it is spelled (numeric forms such as `2130706433` or
  `0x7f.1`, IPv6 forms that carry an IPv4 address, `localhost` names), and any
  name that resolves to one. This holds for the URL asked for and for every
  redirect: the Scrapling and httpx backends connect only to addresses the
  check judged, hop by hop, and a name the check cannot resolve fails as an
  ordinary DNS failure. TinyFish and Firecrawl fetch from their own cloud
  networks; the URL asked for is checked first. The Ladder backend is removed:
  `backend="ladder"` is now an unknown backend. The browser backend (Crawl4AI)
  is not available in this version: `backend="crawl4ai"` returns an error, the
  automatic chain returns a challenge page as fetched, and the Crawl4AI provider
  reports itself unavailable. On an install that sends fetches through a proxy,
  each request's URL is judged and the proxy makes the connection.
