- **The host Guardian's recovery approval no longer expires.** When Genesis is
  down, the Guardian's Approve/Deny questions now survive across its checks
  instead of living inside one 65-minute run: an answer given hours later is
  still acted on if Genesis is still down, the question is withdrawn (its
  message edited to say so) when Genesis recovers, is paused, the Guardian
  stands down or the host reboots, and an unanswered question is re-sent every
  4 hours (a tap on the older message is answered as stale). A tap acts at most
  once, and before Gate 2's action runs the Guardian checks the proposal again:
  if the facts changed it asks again with the new proposal. Deny now holds for
  that outage: you are not asked again until Genesis comes back or another
  health signal fails (pausing and unpausing Genesis does not end it). When
  your install lists its Telegram users (TELEGRAM_ALLOWED_USERS), only those
  users' taps and replies count; the
  "Cannot confirm main bot is down" warning no longer fires for these two
  questions. While a recovery question is open, a storage-pool provisioning
  proposal waits until it is answered or closed, so you get one question at a
  time.
