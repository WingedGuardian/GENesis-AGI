- MCP reference ingestion can retry failed credential writes when the same file
  or URL is submitted with matching content and options. It preserves the
  document's previously stored units and reports unresolved work in quality flags.
  If the retry state itself could not be saved, the next matching request
  extracts the source again and removes only the credentials that attempt's own
  ingest wrote and the new extraction did not reproduce.
