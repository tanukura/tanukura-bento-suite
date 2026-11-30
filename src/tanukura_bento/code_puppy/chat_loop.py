"""The interactive loop that owns the screen for the Bento chat."""

from __future__ import annotations

import sys
from collections.abc import Callable

from tanukura_bento.code_puppy.chat_tui import ChatFrame
from tanukura_bento.utf8 import ensure_utf8_output
from tanukura_tui.engine import (
    FrameDiffer,
    bento_terminal_session,
    get_terminal_size,
    read_key,
)

__all__ = ["run_bento_chat"]

DEFAULT_POLL_SECONDS = 0.05


# public-api: https://tanukura.dev/bento/code-puppy#run_bento_chat
def run_bento_chat(
    frame: ChatFrame,
    *,
    on_submit: Callable[[str], None] | None = None,
    poll_seconds: float = DEFAULT_POLL_SECONDS,
) -> None:
    """Own the alternate screen until the user cancels, repainting `frame` as keys arrive.

    Submitted prompts go to `on_submit`; `ctrl+c` leaves the loop and restores the terminal.
    """
    differ = FrameDiffer()
    ensure_utf8_output()  # 狸 and the box glyphs are not in cp1252
    with bento_terminal_session(mouse=True):
        while True:
            columns, rows = get_terminal_size()
            differ.write_frame(sys.stdout, frame.render(columns, rows))
            key = read_key(timeout=poll_seconds)
            if not key:
                continue
            command = frame.handle_key(key)
            if command == "submit":
                text = frame.take_prompt().strip()
                if text and on_submit is not None:
                    on_submit(text)
            elif command == "dismiss":
                frame.prompt = ""
            elif command == "cancel":
                break
