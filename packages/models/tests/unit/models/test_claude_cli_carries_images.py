"""An image in a subscription model's round reaches the CLI as an image, never as a sentence about one.

The CLI query used to be text alone, so an image block in any message was written into it as
``[image_url content omitted]``: the call succeeded and the model answered without the picture,
while the model's capabilities said it could see. These drive the model through ``ainvoke`` and
``astream`` and read what reached the CLI: a round holding images is ONE user message whose content
is the flattened query and then each image under the label the query names it by; a round without
one is still plain text; and an image the route cannot carry raises rather than being described.
"""

from __future__ import annotations

import asyncio
import base64
from typing import Any

import pytest

pytest.importorskip("langchain_claude_code")
pytest.importorskip("claude_agent_sdk")

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage  # noqa: E402

from threetears.models import format_image_block  # noqa: E402

from .claude_cli_recorder import CliInput, recording_cli, sent_to_cli, subscription_model  # noqa: E402

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_PNG_B64 = base64.b64encode(_PNG).decode()
_JPEG = b"\xff\xd8\xff\xe0" + b"\x01" * 16
_JPEG_B64 = base64.b64encode(_JPEG).decode()


def _png_source() -> dict[str, str]:
    """the Anthropic source the test PNG should reach the CLI as.

    :return: the base64 source
    :rtype: dict[str, str]
    """
    return {"type": "base64", "media_type": "image/png", "data": _PNG_B64}


def _asking(*blocks: dict[str, Any]) -> HumanMessage:
    """a person's message holding ``blocks`` after a question.

    :param blocks: content blocks
    :ptype blocks: dict[str, Any]
    :return: the message
    :rtype: HumanMessage
    """
    return HumanMessage(content=[{"type": "text", "text": "what is in this picture?"}, *blocks])


def _streamed_to_cli(messages: list[HumanMessage | AIMessage | SystemMessage]) -> CliInput:
    """stream one call and return what the CLI received.

    :param messages: the conversation
    :ptype messages: list[HumanMessage | AIMessage | SystemMessage]
    :return: the call as the CLI received it
    :rtype: CliInput
    """

    async def drain() -> None:
        async for _ in subscription_model().astream(messages):
            pass

    with recording_cli() as received:
        asyncio.run(drain())
    [call] = received
    return call


class TestAnImageReachesTheCli:
    def test_the_image_follows_the_query_under_the_label_the_query_names_it_by(self) -> None:
        call = sent_to_cli([_asking(format_image_block(_PNG, "image/png"))])

        assert call.content is not None, "a round holding an image was sent as text alone"
        query, label, image = call.content
        assert query == {"type": "text", "text": call.query}
        assert (
            "<prompt-current-message>\nwhat is in this picture?\n\n[image 1]\n</prompt-current-message>" in call.query
        )
        assert label == {"type": "text", "text": "[image 1]"}
        assert image == {"type": "image", "source": _png_source()}

    def test_no_sentence_about_a_picture_is_sent_in_its_place(self) -> None:
        call = sent_to_cli([_asking(format_image_block(_PNG, "image/png"))])

        assert "content omitted" not in call.query
        assert _PNG_B64 not in call.query, "the image's bytes were written into the text"

    def test_the_streaming_path_sends_the_image_too(self) -> None:
        call = _streamed_to_cli([_asking(format_image_block(_PNG, "image/png"))])

        assert call.content is not None
        assert call.content[-1] == {"type": "image", "source": _png_source()}

    def test_images_from_history_and_the_current_message_are_numbered_in_the_order_the_query_reads(self) -> None:
        call = sent_to_cli(
            [
                HumanMessage(
                    content=[{"type": "text", "text": "an earlier one"}, format_image_block(_JPEG, "image/jpeg")]
                ),
                AIMessage(content="a dog"),
                _asking(format_image_block(_PNG, "image/png")),
            ]
        )

        assert call.content is not None
        history = call.query.index("<prompt-history>")
        current = call.query.index("<prompt-current-message>")
        assert history < call.query.index("[image 1]") < current < call.query.index("[image 2]")
        assert call.content[1:] == [
            {"type": "text", "text": "[image 1]"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": _JPEG_B64}},
            {"type": "text", "text": "[image 2]"},
            {"type": "image", "source": _png_source()},
        ]

    def test_a_round_without_an_image_is_still_plain_text(self) -> None:
        call = sent_to_cli([HumanMessage(content="hello")])

        assert call.content is None
        assert call.query.endswith("<prompt-current-message>\nhello\n</prompt-current-message>")


@pytest.mark.parametrize(
    ("block", "source"),
    [
        pytest.param(
            {"type": "image_url", "image_url": f"data:image/png;base64,{_PNG_B64}"},
            _png_source(),
            id="image_url-bare-string",
        ),
        pytest.param(
            {"type": "image_url", "image_url": {"url": "https://example.test/cat.png"}},
            {"type": "url", "url": "https://example.test/cat.png"},
            id="image_url-https",
        ),
        pytest.param({"type": "image", "source": _png_source()}, _png_source(), id="anthropic-source"),
        pytest.param(
            {"type": "image", "base64": _PNG_B64, "mime_type": "image/png"}, _png_source(), id="standard-base64"
        ),
        pytest.param(
            {"type": "image", "source_type": "base64", "data": _PNG_B64, "mime_type": "image/png"},
            _png_source(),
            id="standard-source-type",
        ),
        pytest.param(
            {"type": "image", "url": "https://example.test/cat.png"},
            {"type": "url", "url": "https://example.test/cat.png"},
            id="standard-url",
        ),
        pytest.param(
            {"type": "image_url", "image_url": {"url": "HTTPS://example.test/cat.png"}},
            {"type": "url", "url": "HTTPS://example.test/cat.png"},
            id="scheme-in-capitals",
        ),
        pytest.param(
            {"type": "image_url", "image_url": {"url": f"DATA:IMAGE/PNG;BASE64,{_PNG_B64}"}},
            _png_source(),
            id="data-uri-in-capitals",
        ),
    ],
)
def test_each_image_shape_reaches_the_cli_as_an_anthropic_image(
    block: dict[str, object], source: dict[str, str]
) -> None:
    call = sent_to_cli([_asking(block)])

    assert call.content is not None
    assert call.content[-1] == {"type": "image", "source": source}


class TestAnImageTheRouteCannotCarryRaises:
    @pytest.mark.parametrize(
        "block",
        [
            pytest.param({"type": "image", "file_id": "file_123"}, id="image-by-file-id"),
            pytest.param({"type": "image_url", "image_url": {"url": "s3://bucket/cat.png"}}, id="image_url-s3"),
            pytest.param({"type": "image_url", "image_url": {"detail": "high"}}, id="image_url-without-url"),
        ],
    )
    def test_an_image_in_a_shape_not_read_raises(self, block: dict[str, object]) -> None:
        with pytest.raises(ValueError, match="image"):
            sent_to_cli([_asking(block)])

    def test_an_image_in_a_system_message_raises(self) -> None:
        system = SystemMessage(content=[{"type": "text", "text": "persona"}, format_image_block(_PNG, "image/png")])

        with pytest.raises(ValueError, match="system message"):
            sent_to_cli([system, HumanMessage(content="hi")])
