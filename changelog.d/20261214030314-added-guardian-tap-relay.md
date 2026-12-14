- Genesis's Telegram bot can now pass a tap on a Guardian approval question on to the
Guardian through the shared folder, instead of answering that it did not record it.
This applies once the Guardian sends its questions with the new per-question buttons.
If it cannot pass the tap on, it stops reading Telegram for 15 minutes so the Guardian
can read the next tap itself, and asks for the tap again. Each such pause is recorded
in `~/.genesis/telegram_pauses.jsonl` and as a `guardian.telegram_paused` event.
