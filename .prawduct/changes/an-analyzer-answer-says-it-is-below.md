---
schema: 1
type: fix
scope: an-analyzer-answer-says-it-is-below
date: 2026-12-30
title: The media analyzer's statement says its answer is below, and never says "not kept"
---
In metallm production on 2026-12-30, a model called `media_analyze` with a question and got a full answer under the
line "Looked at <id> with <model> for this question; the answer is not kept as a description." The model took "not
kept" to mean there was no answer, and the agent told its person that the analyzer came back empty.

- A question's answer now opens: "Answered this question about <id> with <model>. The answer is below; it is not saved
  as a description."
- The describe ask ends ". The description is below."
- A document reading says "the answer is below, not saved as its description" in place of "not kept as its
  description", and "saved as its description, which is below" in place of "kept as its description".
- The `question` argument's description now says the answer comes back and is not saved as the item's description.
- A test holds each path's statement (image question, image description kept and not kept, document question,
  document description kept and of a later part) to its own words, and a test reads every string in the tool's source
  and fails on "not kept", so a new statement cannot bring the phrase back.

## Consumer note

The result's first line changed wording. A consumer that matched on "not kept" or "Looked at" in it matches on
"The answer is below" or "Answered this question" instead. The answer still follows the blank line.
