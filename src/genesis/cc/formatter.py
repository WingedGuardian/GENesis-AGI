"""ResponseFormatter — formats CC output for different channels."""

from __future__ import annotations

import re

from genesis.cc.types import ChannelType

_TELEGRAM_MAX = 4096
_WHATSAPP_MAX = 4096


class ResponseFormatter:
    def format(self, text: str, *, channel: ChannelType) -> list[str]:
        if channel in (ChannelType.TERMINAL, ChannelType.WEB, ChannelType.AGENT):
            return [text]
        max_len = _TELEGRAM_MAX if channel == ChannelType.TELEGRAM else _WHATSAPP_MAX
        return self._split_preserving_code(text, max_len)

    def format_question(self, content: dict, *, channel: ChannelType) -> list[str]:
        text = content.get("text", "")
        options = content.get("options", [])
        if options:
            text += "\n\n" + "\n".join(
                f"{i + 1}. {opt}" for i, opt in enumerate(options)
            )
        context = content.get("context")
        if context:
            text = f"[{context}]\n\n{text}"
        return self.format(text, channel=channel)

    def _split_preserving_code(self, text: str, max_len: int) -> list[str]:
        """Split text into chunks ≤ max_len, avoiding breaks inside code blocks.

        If a chunk boundary falls inside an open code block, backtrack to
        before the code block started and split there. If the code block
        itself exceeds max_len, force-split it (with balanced fences).
        Raises ValueError if max_len is too small to make progress that way.
        """
        if len(text) <= max_len:
            return [text]
        if max_len < 1:
            raise ValueError(f"max_len must be positive, got {max_len}")

        chunks: list[str] = []
        remaining = text

        while remaining:
            if len(remaining) <= max_len:
                chunks.append(remaining)
                break

            fences = [m.start() for m in re.finditer("```", remaining[: max_len + 2])]

            # Prefer splitting at a newline near the limit, else at the limit,
            # as long as the cut is outside a code block
            newlines = (
                i + 1
                for i in range(max_len - 1, max(0, max_len - 200) - 1, -1)
                if remaining[i] == "\n"
            )
            split_at = next(
                (cut for cut in (*newlines, max_len) if _outside_fences(fences, cut)),
                None,
            )

            if split_at is None:
                # The limit falls in a code block: split before the block if we can
                opener = [pos for pos in fences if pos < max_len][-1]
                newline_before = remaining.rfind("\n", 0, opener)
                if newline_before > max_len // 4 and _outside_fences(fences, newline_before + 1):
                    split_at = newline_before + 1
                else:
                    # Code block is too large; force-split and add a closing fence
                    end = max_len - 4  # leave room for the closing fence
                    end = next((pos for pos in fences if pos < end < pos + 3), end)
                    in_block = not _outside_fences(fences, end)
                    # a cut inside a block re-adds the opening fence line (4 chars), so it must take more than 4
                    if end <= (4 if in_block else 0):
                        raise ValueError(f"max_len={max_len} is too small to split a code block")
                    if in_block:
                        chunks.append(remaining[:end] + "\n```")
                        remaining = "```\n" + remaining[end:]
                        continue
                    split_at = end

            chunks.append(remaining[:split_at])
            remaining = remaining[split_at:]

        return chunks


def _outside_fences(fences: list[int], cut: int) -> bool:
    """Whether cutting at ``cut`` leaves no code block open and no fence halved."""
    before = [pos for pos in fences if pos < cut]
    return len(before) % 2 == 0 and (not before or before[-1] + 3 <= cut)
