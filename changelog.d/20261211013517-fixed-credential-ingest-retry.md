- MCP reference ingestion can retry failed credential writes when the same file
  or URL is submitted with matching content and options. It preserves the
  document's previously stored units and reports unresolved work in quality flags.
  The retry state is saved before any credential is written. If it cannot be
  saved, no credential is written and the next matching request extracts the
  source again; a retry never deletes a stored credential. A file whose
  revision cannot be verified reports a failed credential write without
  retrying it. A distillation that
  failed and yielded nothing leaves the source retryable instead of cached.
