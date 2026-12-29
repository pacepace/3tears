---
schema: 1
type: fix
scope: claude-cli-carries-images
date: 2026-12-28
title: An image in a subscription model's round reaches the model as an image
---
The Claude subscription (CLI) route flattened every round into one text query, so an image block in any message was
written into it as `[image_url content omitted]`: the call succeeded and the model answered without the picture,
while `get_capabilities` said the model could see. A round holding images is now sent as one user message whose
content is the flattened query, then each image under the label the query names it by (`[image N]`, where the
message carried it). LangChain's image shapes become Anthropic image blocks: `image_url` with a base64 data URI or an
http(s) URL (what `format_image_block` builds), and `image` with an Anthropic `source`, `base64` + `mime_type`,
`source_type: "base64"` + `data`, or `url`. An image in any other shape, or in a leading system message (the CLI
takes the system prompt as text), raises `ValueError` instead of reaching the model as a sentence about a picture.
Either scheme may be in any case. The prompt can be read more than once, so a retry handed the same one sends the
same message. A schema rejection the CLI reads back, which an error carries with no image after it, names an image
it held as `[an image, not attached]`. A round without an image is sent as plain text, as before.

A live test (`test_claude_cli_images_live.py`, in `scripts/test-live-claude-cli.sh`) sends pictures through the real
CLI and requires the model to read back the word and colour drawn in each.

## Consumer note
A consumer that sent images to a subscription model got an answer that never saw them; it now gets one that does,
or a `ValueError` for an image the route cannot carry. One that relied on the placeholder text has nothing left to
read.
