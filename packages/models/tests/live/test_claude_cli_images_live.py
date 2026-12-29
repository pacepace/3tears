"""An image reaches the model through the real Claude CLI on a subscription, and the model reads it.

The unit tests prove what 3tears hands the Agent SDK: one user message whose content is the query,
then each image under the label the query names it by. Only a real CLI shows that it passes those
image blocks on to the model rather than dropping them, and only a real model shows it looked. So
each picture here holds a word and a coloured shape drawn for the call, which no text in the
request names, and the model must answer with both.

Opt-in and run like the rest of the live batch (``test_claude_cli_structured_output_live.py``):
``THREETEARS_LIVE_CLAUDE_CLI=1`` with ``CLAUDE_CODE_OAUTH_TOKEN``, through
``./scripts/test-live-claude-cli.sh``, which the release workflow runs on the tagged commit.
"""

from __future__ import annotations

import io
import os

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from threetears.models import DEFAULT_CHAT_MODEL, format_image_block

_ENABLED = os.environ.get("THREETEARS_LIVE_CLAUDE_CLI") == "1"
_TOKEN = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
_MODEL = os.environ.get("THREETEARS_LIVE_CLAUDE_CLI_MODEL", DEFAULT_CHAT_MODEL)

pytestmark = [
    pytest.mark.live,
    pytest.mark.secrets,
    pytest.mark.skipif(
        not _ENABLED,
        reason="live Claude CLI calls on a subscription -- set THREETEARS_LIVE_CLAUDE_CLI=1 and "
        "CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`) to run",
    ),
]

_SYSTEM = SystemMessage(content="You describe images exactly. You answer in the form asked and add nothing.")
_ASK = "What word is written in this picture, and what colour is the circle? Answer as WORD COLOUR, nothing else."


def _picture(word: str, colour: str) -> bytes:
    """a PNG holding ``word`` in black and a filled circle in ``colour``, on white.

    :param word: the word to write
    :ptype word: str
    :param colour: the circle's colour, a name Pillow knows
    :ptype colour: str
    :return: the PNG's bytes
    :rtype: bytes
    """
    try:
        from PIL import Image, ImageDraw, ImageFont  # noqa: PLC0415
    except ImportError as exc:
        pytest.fail(f"THREETEARS_LIVE_CLAUDE_CLI=1 but Pillow, which draws the test picture, is not installed: {exc}")

    picture = Image.new("RGB", (640, 320), "white")
    draw = ImageDraw.Draw(picture)
    draw.ellipse((40, 80, 200, 240), fill=colour)
    draw.text((240, 110), word, fill="black", font=ImageFont.load_default(size=96))
    out = io.BytesIO()
    picture.save(out, format="PNG")
    return out.getvalue()


def _asking(word: str, colour: str, question: str = _ASK) -> HumanMessage:
    """a person's message: the question, then the picture.

    :param word: the word the picture holds
    :ptype word: str
    :param colour: the circle's colour
    :ptype colour: str
    :param question: what is asked of it
    :ptype question: str
    :return: the message
    :rtype: HumanMessage
    """
    return HumanMessage(
        content=[{"type": "text", "text": question}, format_image_block(_picture(word, colour), "image/png")]
    )


def _require_the_route() -> None:
    """fail, never skip, when the run was opted in without what the route needs."""
    if not _TOKEN:
        pytest.fail("THREETEARS_LIVE_CLAUDE_CLI=1 but CLAUDE_CODE_OAUTH_TOKEN is not set")
    try:
        import claude_agent_sdk  # noqa: F401, PLC0415
        import langchain_claude_code  # noqa: F401, PLC0415
    except ImportError as exc:
        pytest.fail(f"THREETEARS_LIVE_CLAUDE_CLI=1 but the claude-cli extra is not installed: {exc}")


async def test_the_model_reads_a_picture_sent_through_the_cli_invoked_and_streamed() -> None:
    _require_the_route()
    from threetears.models.factory import create_chat_model  # noqa: PLC0415

    model = create_chat_model(_MODEL, api_key=_TOKEN, provider="anthropic", tools=[])
    invoked = str((await model.ainvoke([_SYSTEM, _asking("ZEBRA", "red")])).content)
    merged: AIMessage | None = None
    async for chunk in model.astream([_SYSTEM, _asking("MANGO", "blue")]):
        merged = chunk if merged is None else merged + chunk  # type: ignore[assignment]
    streamed = str(merged.content if merged is not None else "")

    assert "ZEBRA" in invoked.upper() and "RED" in invoked.upper(), f"invoked: {invoked!r}"
    assert "MANGO" in streamed.upper() and "BLUE" in streamed.upper(), f"streamed: {streamed!r}"


async def test_the_model_tells_an_earlier_picture_from_the_current_one() -> None:
    """two pictures in one round, one in history and one in the current message: the labels keep them apart."""
    _require_the_route()
    from threetears.models.factory import create_chat_model  # noqa: PLC0415

    model = create_chat_model(_MODEL, api_key=_TOKEN, provider="anthropic", tools=[])
    answer = str(
        (
            await model.ainvoke(
                [
                    _SYSTEM,
                    _asking("ZEBRA", "red", "Here is a first picture. Reply OK."),
                    AIMessage(content="OK"),
                    _asking("MANGO", "blue", "Now this one. " + _ASK + " Answer for THIS picture only."),
                ]
            )
        ).content
    )

    assert "MANGO" in answer.upper() and "BLUE" in answer.upper(), f"answer: {answer!r}"
    assert "ZEBRA" not in answer.upper(), f"answered for the earlier picture: {answer!r}"
