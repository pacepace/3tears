"""Reading server-sent events, whatever HTTP client brings the lines."""

from __future__ import annotations

from collections.abc import AsyncIterator

__all__ = ["sse_events"]


async def sse_events(lines: AsyncIterator[str]) -> AsyncIterator[tuple[str, str]]:
    """server-sent events from a stream's lines.

    A comment is an event with no name and no data: it says that the connection is alive, which a reader that gives up on a silent
    one has to hear.

    :param lines: the response's lines
    :ptype lines: AsyncIterator[str]
    :return: ``(event, data)`` for each event
    :rtype: AsyncIterator[tuple[str, str]]
    """
    event, data = "message", list[str]()
    async for raw in lines:
        line = raw.rstrip("\r")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
        elif line.startswith(":"):
            yield "", ""
        elif line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
