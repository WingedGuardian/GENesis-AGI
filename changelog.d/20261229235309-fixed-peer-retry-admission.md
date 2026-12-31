- **Retrying a peer message during admission no longer gets a spurious refusal.**
  A retry that raced its own message's admission could be refused as rate
  limited or as a busy conversation. It now gets the original receipt. An
  admission also counts once against capacity while it is being committed.
