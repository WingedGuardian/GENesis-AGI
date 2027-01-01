- **A campaign no longer stalls for good when its session expires.** An expired
  session is recorded as a failed run with its reason, and the campaign runs
  again on its next tick. Campaigns that were already stuck this way recover by
  themselves. If a campaign has been skipping ticks for more than a day while it
  waits on the same session, that now shows in the log, on the skipped run and
  in job health.
