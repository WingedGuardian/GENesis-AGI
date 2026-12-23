- **A peer request's session record now shows what actually ran.** The session row
  for a request from another agent records the Claude Code session id and its
  transcript location as soon as the session starts, and, when it ends, the model
  that actually ran (not the one requested) and its token counts, including its
  helper agents' tokens. A request cut off at its deadline keeps these instead of
  losing them, takes its token counts from its transcript and its helpers' and
  workflow workers' transcripts (marked as a lower bound), as does a run whose
  result reported no valid token pair, and its metadata marks the cost as
  unknown instead of recording zero;
  the cost column itself still reads 0.0 for such a row (#5964).
