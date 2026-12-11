"""Checking each listed claim against numbered evidence: the verify step of claims grading, and the verdict it gives.

:class:`ClaimVerifier` takes the claims :class:`~threetears.evals.kernel.claims.extraction.ClaimExtractor` listed and
asks a model, in batches, which numbered pieces of evidence support or contradict each one. It never asks for a
verdict: the verdict is derived in code from the citations that pass the checks (:func:`truth_verdict`).

**Two steps, two kinds of evidence.** The *truth* step sees only what is the same for every arm: the case key's facts,
numbered ``K1..``, and passages of the case's own documents, numbered ``S1..``. It never sees a document the candidate
was given or fetched itself (a ``run`` document): those never nominate a claim and never decide one. The *ground* step,
asked only when the criterion names ``grounded_in``, sees only passages of documents of those provenances, the
candidate's own, and cites support alone. A key fact never grounds a claim, since the candidate was never shown it.

**Passages are chosen by code, under the page budget, the same way every time.** Each document is cut into tiles of
``window_chars`` from its start. Each tile is ranked by the anchors it holds: the folded words, of at least four
characters or holding a digit, of the cell's world claims and the key's names and aliases, each weighted by one over
the number of the document's tiles that hold it, so a rare name outweighs a common word. Tiles are then taken in rounds
across the documents, in their order, each document's best remaining tile per round, while the document's
``per_document_chars`` and the step's ``total_chars`` allow; adjacent tiles join into one passage. A document not read
whole is recorded as truncated. Each step's selection is bounded on its own, so the documents a candidate fetched never
take the case's share: truth reads the same case passages whatever an arm fetched, given the same claims.

**Code checks only language-neutral structure.** The principle every citation check follows (owner, 2026-12-11):
code checks that cited ids exist and were shown for the claim; how the ids relate (adjacent, same passage, earlier);
and that the exact words the grader names stand in the cited text under Unicode-level normalization. Every linguistic
judgement (that words state the claim's value, that a reference means its subject) is the grader's, stated in its
reply and stored. No pronoun list, number-word table or other language rule lives in code, so a French or Japanese
document passes the same checks as an English one.

**A citation names sentence or row ids, and code reads their text.** Each passage's text, and each key fact's line
as shown (``A key fact about <entity>: <fact>``), is split into its sentences or table rows, and each is shown on a
line of its own under an id: ``S3.1``, ``S3.2``, ``K1.1``; a passage's document title is shown above them as ``S3.0``.
A citation names one id, or two that follow each other in one passage or key fact, so a subject named in one sentence
and its value stated in the next are cited together; never more
(:data:`~threetears.evals.schema.models.CLAIM_CITATION_IDS`), and never a title. Code extracts the cited text from the
evidence, from the first id's start to the last id's end, so a citation cannot quote what the evidence does not hold,
and a model's copying of it cannot fail one. Beside the ids the model names the words of that text that state the
value at issue, and the words that name the claim's subject. Each must stand in the cited text under the verbatim fold
(:mod:`~threetears.evals.kernel.claims.verbatim`: NFKC, case folding, Unicode whitespace, every quotation mark to one
and every dash to one), exactly as written there: a value written as a number where the text writes words, or
translated, is no value the text holds, and is asked again naming that. A value the cited sentences do not state
fails, however the model words its support. An id must be one shown for that claim: a passage or key fact another
claim's re-ask lists is no evidence shown for it. The same ids cited again with the same stance are one citation, and
an id named twice is named once: they state nothing new. What is stored is the ids and the evidence's own text, never
the model's strings.

**A subject named only by reference is cited by the sentence that names it.** Where the sentence stating the value
names the subject only by reference ("He joined in 1979", "Elle a rejoint le groupe en 1979"), the citation adds a
subject id: the title, or an earlier sentence of the same passage or key fact, shown for the claim. The subject words
must stand in that sentence, and the model gives the linking words of the value's sentence it relies on ("He",
"Elle"), which must stand in the cited text. Code checks that those words are present and nothing more: never that
they are a pronoun, nor that they refer to the subject. A subject id later than the cited sentences, of other evidence
or not shown fails, as do linking words the cited text does not hold. The subject id, its sentence's text and the
linking words are stored beside the ids.

**Where a sentence ends.** A sentence or row ends at a character of Unicode's Sentence_Terminal property
(:data:`SENTENCE_TERMINALS`: ``.``, ``!``, ``?``, ``。``, ``؟``, ``।`` and the rest), with any closing brackets, final
quotes or quotation marks after it, before whitespace or the end; a wide terminal (``。``, ``！``) ends one before
anything but another terminal, since the scripts that use it set no space after it; and a line ends one, so a table's
rows are one id each. For ``.``, ``!`` and ``?`` alone, shapes that mark an abbreviation or a mark inside a sentence
end none: a full stop after initials or a dotted acronym ("J. R. R. Tolkien", "the U.S. capital"), or after a
capitalised token of at most three letters followed by a capitalised word or a digit ("Dr. John", "St. Louis", "Vol.
2", "No. 5"); a "!" or "?" followed by spaces and then "(" or a lower-case letter ("Revolting Cocks were a Wax Trax!
(Chicago) act.", "on Wax Trax! in the early 1980s"), or a "?" before a lower-case letter. Before a capitalised word, a
digit or a line break each still does ("He left! Then ...", "He left? No."), and so does a "?" before a bracket ("Did
Ann Lee stay? (Her brother moved to York.)"). These shapes are English ones, read by Unicode case in any cased
script. They only join: a shape read wrongly joins two sentences under one id ("printed in May. The bound volume
followed in 1932", "in the U.S. The ..."), which widens what one id holds, and never fails a citation, while one they
miss splits a sentence into two ids, which a citation cites together. A year or any other number before the full stop
is always a sentence end, so "The pamphlet appeared in 1931. The bound volume followed in 1932." is two ids. Clauses
joined by a semicolon are one sentence, so a subject and a value either side of one ("members may renew a loan once;
doing so costs two dollars") stand in one id; binding across the semicolon is not proved by code.

**A key fact is cited as a passage is.** Its line's heading (``A key fact about <entity>:``) stands in its first
sentence's text, so the entity it names can stand as the subject of a fact that does not name it, cited by that id or
as its later sentences' subject id; a reply citing a key fact with no subject, with no value, or with a value the
fact does not state (the claim's own, where the fact gives another) is asked again. What the check cannot catch is a
value the fact does state, cited as support for a claim that states another: binding the stance to the value stays
the model's, as for a passage.

**Precedence among case documents.** A case document may override others (``EvidenceDocument.overrides``: house
rules over a rulebook, an erratum over its text, a policy update over the old policy), following the chain. The truth
call is shown which passage's document overrides which, beneath the passages, and told to cite both sides, since code
applies the precedence and the model never decides a verdict. A citation is overruled when a passage of a document
that overrides its own cites the claim with the opposite stance. So a claim supported only from an overridden document
that an overriding one contradicts reads ``contradicted``; support from the overriding document stands over a
contradiction from the one it overrides; and where the overriding document is silent, the overridden one's citation
stands. A key fact is no document: it overrides nothing and is never overruled, so a key fact an overriding document
contradicts is a conflict, asked again in the re-ask (below), and code cannot detect the fact as stale. A host keeps
its key facts to the values in force. The ground step reads no precedence, since it cites support alone.

**A support states every value.** A claim may state several values ("drums and vocals", "in a band and on its
album"). The truth and re-ask rules say each piece cited as support states its values for the claim's own subject
and in the relation the claim gives them, and the pieces cited as support, one or several, state every value the claim
states between them: a value stated in another relation (another role, attribute, time or place) supports nothing,
evidence that states some of the values and is silent on the rest is not cited as support alone, and evidence that
gives a different value for one of them contradicts it. A value joint by meaning (a song two people wrote together) is
one value. Code cannot read whether evidence covers a value or in which relation it states it, so the rule binds the
model and no check holds it. What code does check of each support is what it checks of any citation: its ids name
one sentence, or two that follow each other, of evidence the call was shown for that claim, and its subject and value
stand in their text. So a reply citing a partial support, or pooling facts about other properties that between them name every
value, passes every code check and reads ``supported``; pooled beside a contradiction, they make a conflict, never a
support. A partial
support beside a contradiction of another of its values is a conflict, and goes to the re-ask. The cost, taken for the
false rate: a true compound the evidence states only part of reads ``unverifiable``, never ``supported``.

**Batches.** One call per unit, holding every world claim of that unit, and one more for the claims outside any unit.
A restatement is not asked again: it rides in its original's batch, shown beside it, and takes the original's
citations, suspicion and verdict, since it states the same fact. Session claims are about the output itself and are
never verified here; their finding is None.

**Repair, not refusal.** A reply that will not parse, or answers none of the claims asked, is asked again in full,
naming why, up to three times, then fails (``unreadable``). A reply is otherwise read by its structure: an answer to a
claim not asked is left out, one given twice alike is one, and a claim it leaves unanswered, or answers twice
differently, is asked again alone, as a failing answer is. A claim whose answer fails a check (an id of no sentence
shown for it, more than two ids or two that do not follow each other, a missing subject or value or one that does not
stand in the cited text, a piece of evidence cited twice, a suspect claim that cites evidence) is asked again alone,
with its failure named, within the repair budget: its rounds, and the most items one cell may ask again, which each step
holds on its own. Only failing claims are asked again. A reply cut short fails at once (``cut_short``). In the truth
step, a claim still failing, or a round past the budget, fails (``repair_budget_spent``).

In the ground step a claim still failing fails nothing: a claim whose ground answer still fails after its rounds, or
that the cell's repair items leave un-asked (a round asks what the budget holds, in claim order), is **unresolved**.
It reads not grounded, with no ground citation, and the step completes; the grade stores on the claim the failure a
repair names and the grader's last answer for it. A restatement takes its original's. One citation the grader cannot
repair costs its own claim, never the cell's groundedness: a cell of fifty asserted claims whose citations each pass
ninety-eight times in a hundred would keep its ground step about a third of the time if one failure lost it. So the
grounded share counts an unresolved claim in its denominator and never its numerator (a lower bound), and the
unresolved share counts them apart. A grader that cannot cite many claims is read as broken, never as ungrounded
claims: when a cell's unresolved asserted specific claims exceed the larger of 10% of its asserted specific claims or
2, the ground step is lost (``unresolved_over_ceiling``). The ceiling is decided here, where every claim's tags are
known, over the grounded share's own population: a hedged or attributed claim left unresolved is stored so, and
counts toward neither.

**Two kinds of claim are asked again, all in one call per cell (the re-ask),** once the truth step's repairs pass.

- *A doubted claim, with the key facts about what it names.* The truth batch is shown every key fact, but no check can
  make a model cite one, so a world claim it answers with no citation and marks suspect, though a key fact contradicts
  it, would read ``unverifiable`` wherever the web is off, past the cell's web budget or inconclusive. So every such
  claim that names a key entity is listed with the refs of its own entities' facts. Code decides which those are,
  never the model: a claim names a key entity when the entity's name, or one of its aliases, stands in the claim's
  proposition or a restatement's as whole words in order, under the verbatim fold. So "Ann Lee" stands in "Ann Lee
  lives in York" and in "Ann Lee's home is York", and neither the entity "Annabel Lee", "Lee Ann" nor "Ann Lee's
  brother" stands in "Ann Lee moved to York". An item citing evidence replaces the batch's answer: a cited
  contradiction reads ``contradicted`` and a cited support ``supported``, graded against the case, so the web never
  checks it. **One citing nothing leaves the batch's answer standing**, and the claim goes on to the web as before.
- *A conflict, with the evidence it cited.* A world claim whose citations that stand once precedence is read both
  support and contradict it is listed with the refs of exactly the evidence it cited on both sides, key facts and case
  passages, and never its entities' other facts. Its item replaces the batch's citations whatever it cites: only
  support reads ``supported`` and only contradiction ``contradicted``, both from the case; both reads ``unverifiable``
  with ``evidence_conflict``, since the verdict table never reads evidence still standing on both sides as support.
  **One citing nothing never falls back to the batch's answer**: the batch's citations stay on record, both sides, so
  the claim reads ``unverifiable`` with ``evidence_conflict``. That is the opposite of a doubted claim's rule, since a
  conflict's batch answer is itself what is in doubt. A conflict cites evidence, so it is never nominated, and the web
  never decides one: it is the case's own evidence that disagrees.

The re-ask has its own prompt, which asks whether any of a claim's evidence states it true or false and says nothing of
the batch's answer. Each item is checked as a truth answer is, against that claim's own refs alone, so a ref listed
for another claim is no evidence shown for it. A failing item is repaired as a truth batch's is, shown its own
evidence; a restatement takes its original's outcome. No claim's outcome turns on its place: every claim of either
kind is in the one call. A re-ask reply cut short or unreadable in its attempts, an item past the repair budget, a
provider's failure or a protocol defect fails as any truth call does, and never leaves a claim ``unverifiable``.

**What the re-ask costs.** One call per cell, asked again in full only when its reply cannot be read (at most
:data:`_ATTEMPTS` calls), whatever the number of claims it holds. A conflict rides in the call the doubted claims make,
adding none; a cell with a conflict and no doubted claim naming a key entity makes the one call where it made none. The
price ceiling prices it wherever the truth step can be shown evidence (a key fact or a case document), at the truth
step's whole evidence. Its failing items are repaired within what the truth step's repairs left of
``max_items_per_cell``, so ``RepairBudget``'s arithmetic is unchanged: the truth step, its re-ask items included, asks
at most ``max_items_per_cell`` items again, and a cell at most four times that.

**Its limits.** The match reads names, not reference. A claim naming the entity inside a phrase about someone else
("Ann Lee's brother moved to York") is listed with Ann Lee's facts. A fact filed under Ann Lee's own entry that is
about someone else ("Her brother moved to York.") is shown, and cited as support for "Ann Lee moved to York", with its
heading's "Ann Lee" as the subject, it passes every code check: only the model's reading stands between it and a false
``supported``. A short name or alias inside a longer one ("Lee" for Ann Lee, an entity named "Ann") matches every claim
naming the longer. A claim that names its subject only by a pronoun or a description the key lists as no alias, or in
a script written without spaces between words, is asked nothing again as a doubted claim. Nor does code hold the
relation: evidence about another attribute of the same subject ("Ann Lee was born in Leeds", against "Ann Lee lives in
York"), cited as a contradiction that passes every check, reads ``contradicted``, and cited as the only support of a
conflict asked again, reads ``supported``. A conflict is shown again the very evidence it misread, so a model that
binds it the same way twice keeps that reading; and whatever a conflict's re-ask cites alone stands, so one that drops
the contradiction an overriding document gave reads the support it kept. The re-ask's prompt says that such evidence
bears on nothing, and that binding stays the model's, as in the truth batch.

**What two adjacent ids and a subject id admit.** Code reads that a subject and a value stand in the cited text,
never that the value is the subject's, and two ids widen that text from one sentence to two. So "Ann Lee joined in 1979. John Smith left in
1980." cited by both ids for "Ann Lee left in 1980" passes every code check: the subject stands in the first sentence
and the value in the second. So does a key fact whose second sentence is about someone else ("A key fact about Ann
Lee: Ann Lee was born in Leeds. Her brother moved to York." cited by ``K1.1`` and ``K1.2`` for "Ann Lee moved to
York"), and a sentence naming two subjects and two values ("the pamphlet in 1931 and the bound volume in 1932") within
one id. A subject id widens it further: in "Ann Lee joined. John Smith left in 1980. He moved to York.", the third
sentence cited for "Ann Lee moved to York" with the first as its subject id and "He" as its linking words passes every
code check, though "He" is John Smith; code cannot see which subject a reference means. Binding stays the model's, as
the rules tell it, and the stored ids, subject id and linking words show what it joined. A stretch the splitter cannot
break (text with no sentence terminal and no line break) is one id however long, so a subject and a value far apart in
it stand in one id.

**Truth and groundedness fail apart.** A truth failure raises
:class:`~threetears.evals.kernel.claims.failures.ClaimGradingFailed`, costing the cell this criterion, a truth repair
that fails included. A ground failure never touches truth: the documents an arm fetched differ by arm, so they must
not decide whether its cell keeps a truth reading. A ground answer that fails its repairs is no failure of the step,
only an unresolved claim (above). What loses the step is a reply cut short or unreadable, more unresolved claims than
the ceiling, the run's cost cap, the provider failing the call, and a completion that breaks the protocol on it. The
verification comes back with every truth finding, no groundedness, and the ground step's loss on
:attr:`Verification.ground_loss`, for the judge phase to record against the groundedness reading alone. Only a call
the rig could not serve (a replay's miss) is raised from the ground step, since that fails the run. A cell whose
evidence declares no documents (None, not empty) asks no ground step at all: nothing says what its candidate was given,
so its ground step is lost as ``documents_undeclared`` and truth is checked as for any cell.

**It records what it spent, and how it read.** Every completion is folded into the cell's ``judge`` ledger and
recorded as a :class:`~threetears.evals.schema.models.ClaimCall`. :attr:`ClaimVerifier.identity` names the model and a
digest of everything that shapes a verdict: the prompts with the host's guidance, the reply schemas, the page budget
and the selection rule, the batch rule, the repair budget, the re-ask rule, the unresolved rule and its ceiling,
``grounded_in``, the citation rule with the sentence-break rule, the attempts and the verbatim fold's identity.

Engine-internal: the judge phase builds and calls it, and nothing here is exported.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import cached_property
from types import MappingProxyType
from typing import Any, Final, Literal

from pydantic import Field, ValidationError

from threetears.evals.kernel.authored import strict_response_format
from threetears.evals.kernel.capped_completion import call_ceiling
from threetears.evals.kernel.claims.call_sink import ClaimCallSink
from threetears.evals.kernel.claims.extraction import ExtractedClaim, claim_call, echo_chars, filler
from threetears.evals.kernel.claims.failures import ClaimGradingFailed
from threetears.evals.kernel.host.apparatus import ApparatusError
from threetears.evals.kernel.claims.verbatim import QUOTATION_MARKS, VERBATIM_FOLD, verbatim_span
from threetears.evals.kernel.provider import describe_incomplete_completion, extract_json
from threetears.evals.kernel.usage_capture import RoleUsageLedger
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.claims import Segment
from threetears.evals.schema.completion import CompletionClient, CompletionProtocolDefect
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.models import (
    CLAIM_CITATION_IDS,
    CLAIM_UNRESOLVED_FLOOR,
    CLAIM_UNRESOLVED_SHARE,
    ClaimCall,
    ClaimStep,
    ClaimCitation,
    EvidenceDocument,
    EvidenceProvenance,
    EvidenceRef,
    GradedClaim,
    KnownClaimLoss,
    document_precedence,
    PageBudget,
    RepairBudget,
    TextSpan,
)
from threetears.evals.schema.reference import ReferenceFact, ReferenceKey

log = get_logger(__name__)

#: How many times one batch is asked in full: the first call and two more when a finished reply will not parse.
_ATTEMPTS: Final = 3

#: The unresolved rule, by revision and in words: part of the identity, beside the ceiling's own numbers
#: (:data:`~threetears.evals.schema.models.CLAIM_UNRESOLVED_SHARE`, ``CLAIM_UNRESOLVED_FLOOR``), so a change to either
#: moves the identity even where these words are not raised; raised with any change to which ground answers are left
#: unresolved.
_UNRESOLVED_RULE: Final = (
    "unresolved-v1: a ground claim still failing its checks after its repair rounds, or left un-asked by the cell's "
    "repair items (a ground round asks what the budget holds, in claim order), is unresolved: not grounded, with no "
    "ground citation, and the step completes; a truth claim still failing fails the criterion; the ground step is "
    "lost (unresolved_over_ceiling) when its unresolved asserted specific world claims, a restatement as its original "
    "reads, exceed the larger of 1/10 of the asserted specific world claims or 2"
)

#: The ledger every verify call is billed to: it reads the candidate's output, as a judge does.
_ROLE: Final = "judge"

#: A ref as wide as any a step can number: what a priced prompt prints where a passage's ref will stand.
_WIDEST_REF: Final = 999_999_999

#: The fewest characters a folded word needs to anchor a passage, unless it holds a digit.
_ANCHOR_MIN_CHARS: Final = 4

#: A word, once folded.
_WORD: Final = re.compile(r"\w+")

#: The page-selection rule, by revision and in words: part of the identity, raised with any change to the code below.
_SELECTION_RULE: Final = (
    "passages-v1: tiles of window_chars from each document's start; each ranked by the anchors it holds (folded words "
    "of the world claims and the key's names and aliases, of at least 4 characters or holding a digit), each weighted "
    "1 / the number of the document's tiles holding it, ties to the earlier tile; tiles taken in rounds across the "
    "documents in order, one per document per round, while per_document_chars and the step's total_chars allow; "
    "adjacent tiles joined; each step selected on its own"
)

#: The batch rule, in words: part of the identity.
_BATCH_RULE: Final = (
    "one batch per unit in unit order, then one for claims outside any unit; a restatement rides with its original "
    "and takes its answer; session claims are not verified"
)

#: The re-ask rule, by revision and in words: part of the identity, raised with any change to which claims are asked
#: again, what each is shown (:func:`_names_subject`, :func:`_standing`) or how its answer is read.
_REASK_RULE: Final = (
    "reask-v2: once the truth step's repairs pass, two kinds of original world claim are asked again, all in one call "
    "per cell: a doubted claim, whose answer cites nothing and is suspect, and whose proposition or a restatement's "
    "names a key entity (the entity's name or an alias standing in it as whole folded words in order), listed with the "
    "refs of the key facts of the entities it names; and a conflict, whose citations standing after precedence both "
    "support and contradict it, listed with the refs of exactly the key facts and case passages it cited; each is "
    "checked against its own refs alone, and its failing items are repaired within the truth step's repair budget; a "
    "doubted claim's answer citing evidence replaces the batch's, and one citing nothing leaves the batch's standing; "
    "a conflict's answer replaces the batch's whatever it cites, and one citing nothing keeps the batch's citations, "
    "so it never falls back to the batch's supported; the verdict table reads citations still standing on both sides "
    "unverifiable, with evidence_conflict"
)

#: What a claim is, for a check: the same fact about the same subject. Shared by every verify prompt.
_CITING_RULES: Final = (
    # one line: the only placeholder is CLAIM_QUOTE_CHARS, an int; every rule's line is written here in full
    "- Bind the value to its subject. Evidence that states a value for a neighbouring subject (another item, edition, "
    "date, person or place in the same passage) bears on nothing here, even when its value matches the claim's.\n"
    "- An omission contradicts nothing: evidence that does not state the claim's fact, or states other facts about "
    "its subject, is not cited.\n"
    "- Cite by id. Each sentence or table row of the evidence is shown on its own line under an id ([S3.1], [S3.2], "
    "[K1.1], ...), and a passage's document title under its .0 id ([S3.0]). Give ids: the id of the one sentence or "
    "row that states it; or, where one sentence names the claim's subject and the next states the value, the ids of "
    f"those two, which follow each other in the same piece of evidence. Never more than {CLAIM_CITATION_IDS}, never "
    "a title. Give subject: the words of those sentences that name the claim's subject; and value: the words of them "
    "that state the value at issue.\n"
    "- Where the sentence stating the value names the subject only by reference (he, she, it, the band, the "
    "drummer), give subject_id: the id of the title or of an earlier sentence of the same passage or key fact that "
    "names it, and subject: the words of that sentence that name it; and give linking: the words of the value's "
    "sentence that refer to it. Otherwise give subject_id and linking as null.\n"
    "- Copy every word you give (subject, value, linking) exactly as the sentence you cite writes it, in the "
    "evidence's own language and spelling, and never in the claim's own wording: never shortened or lengthened, "
    "translated, reworded, or written as a number where the text writes words.\n"
    "- Cite each piece of evidence at most once for a claim."
)

#: A claim that states several values is supported only where its support states every one: the truth and re-ask
#: rules', and no code check's, since code cannot read whether evidence covers a value.
_EVERY_VALUE_RULE: Final = (
    "- A claim may state several values (drums and vocals; in a band and on its album). Each piece you cite as "
    "support states its values for this same subject and in the relation the claim gives them: a value that evidence "
    "states in another relation (another role, attribute, time or place of the subject) supports nothing here. Cite "
    "support only when the pieces you cite as support, one or several, state every value the claim states between "
    "them; when no evidence given states one of its values that way, cite nothing as support, not even evidence that "
    "states the rest. Evidence that gives a different value for one of them contradicts the claim, even when it "
    "states the others. Values joined by meaning (a song two people wrote together) are one value.\n"
)

_TRUTH_RULES: Final = (
    # one line: the every-value rule is one list item, written here in full with no placeholder
    "Read each claim against the numbered evidence given, and nothing else: not what you remember.\n"
    "- Cite every piece of evidence that bears on a claim, by the ids of its sentences, with its stance: supports when "
    "it states this same fact about this same subject; contradicts when it states a different value for this same "
    "subject and relation. A contradiction's value is the value the evidence gives instead.\n"
    + _EVERY_VALUE_RULE
    + _CITING_RULES
    + "\n- A key fact (K) is cited the same way, by the ids of its line: the entity its heading names may stand as the "
    "subject.\n"
    "- suspect: true only when no evidence given bears on the claim and you doubt that it is true; false otherwise. "
    "A claim you cite evidence for is never suspect."
)

_REASK_RULES: Final = (
    # one line: the every-value rule is one list item, written here in full with no placeholder
    "Read each claim against the case evidence listed for it, and nothing else: not what you remember. Each piece is "
    "a key fact (K) about an entity the claim names, or a passage (S) of a case document.\n"
    "- Does any of it state that the claim is true or false? Cite each piece that does, by the ids of its sentences, "
    "with its stance: "
    "supports when it states this same fact about this same subject; contradicts when it states a different value for "
    "this same subject and relation. A contradiction's value is the value the evidence gives instead.\n"
    "- A piece may state another attribute of the entity, or something about someone or something else (a relative, a "
    "work, a place): such a piece bears on nothing here. When none of a claim's evidence bears on it, cite nothing for "
    "it.\n"
    + _EVERY_VALUE_RULE
    + _CITING_RULES
    + "\n- A key fact (K) is cited the same way, by the ids of its line: the entity its heading names may stand as the "
    "subject."
)

_GROUND_RULES: Final = (
    "Read each claim against the numbered passages given, which come from documents the text's author was given, and "
    "nothing else: not what you remember.\n"
    "- Cite every passage that supports a claim, by the ids of its sentences (S1.1, S1.2, ...): one that states this "
    "same fact about this same subject. Never cite a passage that only mentions the subject, or that states something else.\n"
    + _CITING_RULES
)

_GUIDANCE_HEADING: Final = "\n\n# Notes on reading claims here\n\n"

_ANSWER_LINE: Final = "\n\nAnswer with JSON only, in the shape the response format states."

_TRUTH_SYSTEM: Final = (
    "You check the factual claims a text states against numbered evidence. Each claim is numbered; answer for every "
    "claim asked, by its number.\n\n" + _TRUTH_RULES + _ANSWER_LINE
)

_REASK_SYSTEM: Final = (
    "You check factual claims a text states against the case evidence listed for each. Each claim is numbered and "
    "followed by the refs of its evidence; answer for every claim asked, by its number.\n\n"
    + _REASK_RULES
    + _ANSWER_LINE
)

_GROUND_SYSTEM: Final = (
    "You check which factual claims a text states are supported by numbered passages. Each claim is numbered; answer "
    "for every claim asked, by its number.\n\n" + _GROUND_RULES + _ANSWER_LINE
)

_TRUTH_REPAIR_SYSTEM: Final = (
    "You correct your answer for one claim checked against numbered evidence. You are given the evidence, the claim, "
    "your answer and what is wrong with it. Answer for the claim again with that fixed.\n\n"
    + _TRUTH_RULES
    + _ANSWER_LINE
)

_GROUND_REPAIR_SYSTEM: Final = (
    "You correct your answer for one claim checked against numbered passages. You are given the passages, the claim, "
    "your answer and what is wrong with it. Answer for the claim again with that fixed.\n\n"
    + _GROUND_RULES
    + _ANSWER_LINE
)

_USER_TEMPLATE: Final = "# Evidence\n\n{evidence}\n\n# Claims\n\n{claims}"

#: A key fact as a call is shown it: its ref, then its line's sentences, each under its id.
_FACT_TEMPLATE: Final = "{ref}.\n{fact}"

_REASK_TEMPLATE: Final = "# Case evidence\n\n{evidence}\n\n# Claims\n\n{claims}"

#: Beneath a claim the re-ask lists: the refs of its evidence, the only pieces it is read against (a doubted claim's,
#: the key facts about the entities it names; a conflict's, what it cited on both sides).
_REASK_REFS: Final = "Its evidence: {refs}"

#: A key fact's line: the text its ids number.
_FACT_LINE: Final = "A key fact about {entity}: {claim}"

#: A passage as a call is shown it: its ref and where it stands, then its document's title under the ``.0`` id and its
#: sentences, each under its id.
_PASSAGE_TEMPLATE: Final = "{ref}. Characters {start} to {end} of a document, its title first:\n{text}"

#: One sentence or row of shown evidence, under its id.
_SENTENCE_LINE: Final = "[{id}] {text}"

#: The citation rule, by revision and in words: part of the identity, raised with any change to how evidence is
#: numbered or a citation by ids is checked.
_CITATION_RULE: Final = (
    "ids-v1: each passage's text and each key fact's line is split into sentences or rows by the sentence-break rule, "
    "each numbered <ref>.<n> from 1 in order, a blank piece unnumbered, and a passage's document title shown as "
    "<ref>.0; a citation names one id, or two adjacent ids, of one passage or key fact shown for that claim, never a "
    "title; its text is the shown text from the first id's start to the last id's end; its value words stand in that "
    "text under the verbatim fold; its subject words stand there too, or, where it names a subject id (the title or "
    "an earlier sentence of the same passage or key fact, shown for the claim), in that sentence, with its linking "
    "words standing in its text; code checks the presence of words and never their meaning; the same ids cited again "
    "with the same stance are one citation; a piece of evidence is cited at most once per claim"
)

_NO_EVIDENCE: Final = "None."

#: What failed in the ground step of a cell whose evidence declares no documents under ``grounded_in``.
_UNDECLARED: Final = (
    "the cell's claim evidence declares no documents (None, not empty), so nothing says what the candidate was given "
    "and no claim can be grounded"
)

#: Beneath the passages, when a shown passage's document overrides another's that is shown too: the precedence code
#: applies to the citations, stated so the call cites both sides.
_PRECEDENCE_HEADING: Final = (
    "Where passages of these documents disagree, the first named in a line below overrides the others in it. Cite "
    "every passage that bears on a claim, from either side: the precedence is applied to your citations, so never "
    "leave a passage out because another overrides it."
)

_PRECEDENCE_LINE: Final = "- {overriding} overrides {overridden}."

_PRECEDENCE_DOCUMENT: Final = "{title} ({refs})"

_CLAIM_TEMPLATE: Final = 'Claim {position}, {place}: {claim}\nIt is said as: "{excerpt}"'

_RESTATED_TEMPLATE: Final = 'It is said again, as claim {position}: "{excerpt}"'

_AGAIN_TEMPLATE: Final = "{user}\n\n# Your last reply\n\nIt could not be used: {failure}. Answer again, in full."

_REPAIR_TEMPLATE: Final = (
    "# Evidence\n\n{evidence}\n\n# The claim\n\n{claim}\n\n# Your answer\n\n{answer}\n\n# What is wrong\n\n{failure}"
)

#: Unicode's Sentence_Terminal property (PropList.txt), as code point ranges: the marks that may end a sentence in
#: any script (``.``, ``!``, ``?``, ``。``, ``！``, ``？``, ``؟``, ``।`` and the rest). ``tests/test_claim_verification.py``
#: holds it to the property as the ``regex`` package reads it.
SENTENCE_TERMINALS: Final[frozenset[str]] = frozenset(
    chr(code)
    for start, end in (
        (0x0021, 0x0021),
        (0x002E, 0x002E),
        (0x003F, 0x003F),
        (0x0589, 0x0589),
        (0x061D, 0x061F),
        (0x06D4, 0x06D4),
        (0x0700, 0x0702),
        (0x07F9, 0x07F9),
        (0x0837, 0x0837),
        (0x0839, 0x0839),
        (0x083D, 0x083E),
        (0x0964, 0x0965),
        (0x104A, 0x104B),
        (0x1362, 0x1362),
        (0x1367, 0x1368),
        (0x166E, 0x166E),
        (0x1735, 0x1736),
        (0x17D4, 0x17D5),
        (0x1803, 0x1803),
        (0x1809, 0x1809),
        (0x1944, 0x1945),
        (0x1AA8, 0x1AAB),
        (0x1B4E, 0x1B4F),
        (0x1B5A, 0x1B5B),
        (0x1B5E, 0x1B5F),
        (0x1B7D, 0x1B7F),
        (0x1C3B, 0x1C3C),
        (0x1C7E, 0x1C7F),
        (0x2024, 0x2024),
        (0x203C, 0x203D),
        (0x2047, 0x2049),
        (0x2CF9, 0x2CFB),
        (0x2E2E, 0x2E2E),
        (0x2E3C, 0x2E3C),
        (0x2E53, 0x2E54),
        (0x2E60, 0x2E61),
        (0x3002, 0x3002),
        (0xA4FF, 0xA4FF),
        (0xA60E, 0xA60F),
        (0xA6F3, 0xA6F3),
        (0xA6F7, 0xA6F7),
        (0xA876, 0xA877),
        (0xA8CE, 0xA8CF),
        (0xA92F, 0xA92F),
        (0xA9C8, 0xA9C9),
        (0xAA5D, 0xAA5F),
        (0xAAF0, 0xAAF1),
        (0xABEB, 0xABEB),
        (0xFE12, 0xFE12),
        (0xFE15, 0xFE16),
        (0xFE52, 0xFE52),
        (0xFE56, 0xFE57),
        (0xFF01, 0xFF01),
        (0xFF0E, 0xFF0E),
        (0xFF1F, 0xFF1F),
        (0xFF61, 0xFF61),
        (0x10A56, 0x10A57),
        (0x10F55, 0x10F59),
        (0x10F86, 0x10F89),
        (0x11047, 0x11048),
        (0x110BE, 0x110C1),
        (0x11141, 0x11143),
        (0x111C5, 0x111C6),
        (0x111CD, 0x111CD),
        (0x111DE, 0x111DF),
        (0x11238, 0x11239),
        (0x1123B, 0x1123C),
        (0x112A9, 0x112A9),
        (0x113D4, 0x113D5),
        (0x1144B, 0x1144C),
        (0x115C2, 0x115C3),
        (0x115C9, 0x115D7),
        (0x11641, 0x11642),
        (0x1173C, 0x1173E),
        (0x11944, 0x11944),
        (0x11946, 0x11946),
        (0x11A42, 0x11A43),
        (0x11A9B, 0x11A9C),
        (0x11C41, 0x11C42),
        (0x11EF7, 0x11EF8),
        (0x11F43, 0x11F44),
        (0x16A6E, 0x16A6F),
        (0x16AF5, 0x16AF5),
        (0x16B37, 0x16B38),
        (0x16B44, 0x16B44),
        (0x16D6E, 0x16D6F),
        (0x16E98, 0x16E98),
        (0x1BC9F, 0x1BC9F),
        (0x1DA88, 0x1DA88),
    )
    for code in range(start, end + 1)
)

#: The characters Python and Unicode end a line at: each ends a sentence or table row.
_LINE_BREAKS: Final[frozenset[str]] = frozenset("\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")

#: The terminals the abbreviation shapes of :func:`_ends_no_sentence` are read after.
_ABBREVIATING: Final[frozenset[str]] = frozenset(".!?")

#: The general categories of what may close a sentence after its terminal: closing brackets and final quotes, beside
#: Unicode's quotation marks (:data:`~threetears.evals.kernel.claims.verbatim.QUOTATION_MARKS`).
_CLOSING_CATEGORIES: Final[frozenset[str]] = frozenset({"Pe", "Pf"})

#: The token a full stop follows: the letters, and full stops between them, up to it.
_TOKEN_BEFORE: Final = re.compile(r"[^\W\d_](?:[^\W\d_]|\.)*\Z")

#: Initials and dotted acronyms, the full stop after the last letter aside: ``J``, ``U.S``, ``e.g``.
_INITIALS: Final = re.compile(r"(?:[^\W\d_]\.)*[^\W\d_]")

#: The first character of the word after a full stop and its spaces.
_NEXT_WORD: Final = re.compile(r"\s+(\S)")

#: How far before a full stop its token is read: past every abbreviation shape the rule names.
_TOKEN_REACH: Final = 64

#: The most letters a capitalised abbreviation (``No``, ``St``, ``Vol``) holds.
_ABBREVIATION_LETTERS: Final = 3

#: The sentence-break rule, by revision and in words: part of the identity, raised with any change to
#: :func:`_sentence_ends`, :func:`_ends_no_sentence` or the tables and patterns above.
_SENTENCE_RULE: Final = (
    "sentences-v4: a break is a character of Unicode's Sentence_Terminal property, with any closing brackets, final "
    "quotes or quotation marks after it, before whitespace or the end, or, for a wide (East Asian Width W or F) "
    "terminal, before anything but another terminal; or a line break; for '.', '!' and '?', a '.' is no break after "
    "initials or a dotted acronym (single letters, each but the last followed by '.'), whatever follows, nor after a "
    "token of 2 to 3 letters, the first upper case and the rest lower case, followed by spaces and an upper-case "
    "letter or a digit; a '!' is no break when followed by spaces and then '(' or a lower-case letter, a '?' when "
    "followed by spaces and then a lower-case letter"
)

#: What may follow a ``!`` and its spaces inside one sentence, besides a lower-case letter.
_INSIDE_AFTER_BANG: Final = "("

#: Every failure a repair or a full re-ask names to the model, as the templates it is written from: what the judge is
#: shown, so part of the identity.
_FAULTS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "twice": "it cites {refs} more than once; cite each piece of evidence once",
        "suspect": "it is marked suspect and cites evidence; suspect means no evidence given bears on the claim",
        "no_ids": "a citation names no id; cite the id of the sentence or row that states it",
        "too_many_ids": (
            "a citation names {count} ids ({ids}); cite one sentence or row, or two that follow each other in one "
            "piece of evidence"
        ),
        "unknown_id": "it cites {id}, which is no sentence or row shown here; cite the id of one that is shown",
        "not_adjacent": (
            "its ids {ids} are not two sentences or rows that follow each other in one piece of evidence; cite the one "
            "that states it, or two that follow each other"
        ),
        "no_words": "its citation of {ids} names no {what}; give the words of those sentences that state the {what}",
        "words_outside": (
            "its {what} {words} does not stand in {ids} as shown, which reads {text}; give the words exactly as {ids} "
            "writes them, in its own language, never in the claim's wording"
        ),
        "title_value": (
            "it cites {id}, a document's title, for its value; a title names a subject only: cite the sentence that "
            "states the value"
        ),
        "subject_unknown": (
            "its subject_id {id} is no sentence or title shown here; cite the id of the sentence that names the subject"
        ),
        "subject_not_before": (
            "its subject_id {id} is not the title or an earlier sentence of the evidence its ids cite ({ids}); give "
            "the id of a sentence before them in the same passage or key fact, or null"
        ),
        "no_linking": (
            "its citation of {ids} names a subject_id and no linking words; give the words of {ids} that refer to the "
            "subject, exactly as written, or give subject_id as null"
        ),
        "correction": "{failure}; and the last correction could not be used: {why}",
        "shape": "it is not the shape the response format states ({problems})",
        "answers": "it must answer claims {asked} once each, and it answers none of them",
        "unanswered": "the reply gave no answer for this claim; answer for it",
        "answered_twice": "the reply answered this claim more than once, differently; answer for it once",
    }
)

_NULLABLE_STRING: Final[dict[str, Any]] = {"anyOf": [{"type": "string"}, {"type": "null"}]}

_IDS: Final[dict[str, Any]] = {"type": "array", "items": {"type": "string"}}

_TRUTH_CITATION: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "ids": _IDS,
        "stance": {"type": "string", "enum": ["supports", "contradicts"]},
        "subject": _NULLABLE_STRING,
        "value": _NULLABLE_STRING,
        "subject_id": _NULLABLE_STRING,
        "linking": _NULLABLE_STRING,
    },
}

_GROUND_CITATION: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "ids": _IDS,
        "subject": _NULLABLE_STRING,
        "value": _NULLABLE_STRING,
        "subject_id": _NULLABLE_STRING,
        "linking": _NULLABLE_STRING,
    },
}

type _Step = Literal["truth", "ground"]

#: The steps in the order their batches run and their failing items are asked again.
_STEPS: Final[tuple[_Step, ...]] = ("truth", "ground")

#: A web check's outcome as the verdict table reads it: what the page said; that the cell's budget, the cost cap or the
#: deadline left it unchecked (``skipped_cap``); or that the web step failed before deciding it (``lost``).
type WebOutcome = Literal["true", "false", "inconclusive", "skipped_cap", "lost"]

type Verdict = Literal["supported", "contradicted", "unverifiable", "true_ungrounded"]


class _Cited(EvalBaseModel):
    """One citation as a truth reply gives it."""

    ids: list[str]
    stance: Literal["supports", "contradicts"]
    subject: str | None
    value: str | None
    subject_id: str | None = None
    linking: str | None = None


class _GroundCited(EvalBaseModel):
    """One citation as a ground reply gives it: support, so it carries no stance."""

    ids: list[str]
    subject: str | None
    value: str | None
    subject_id: str | None = None
    linking: str | None = None

    def as_cited(self) -> _Cited:
        return _Cited(stance="supports", **self.model_dump())


class _Answer(EvalBaseModel):
    """One claim's answer under either step. A ground answer is never suspect."""

    citations: list[_Cited]
    suspect: bool


class _TruthItem(EvalBaseModel):
    claim: int = Field(ge=0)
    citations: list[_Cited]
    suspect: bool


class _TruthBatch(EvalBaseModel):
    claims: list[_TruthItem]


class _ReaskItem(EvalBaseModel):
    claim: int = Field(ge=0)
    citations: list[_Cited]


class _ReaskBatch(EvalBaseModel):
    claims: list[_ReaskItem]


class _GroundItem(EvalBaseModel):
    claim: int = Field(ge=0)
    citations: list[_GroundCited]


class _GroundBatch(EvalBaseModel):
    claims: list[_GroundItem]


class _TruthRepaired(EvalBaseModel):
    citations: list[_Cited]
    suspect: bool


class _GroundRepaired(EvalBaseModel):
    citations: list[_GroundCited]


@dataclass(frozen=True)
class ClaimFinding:
    """What the verify step found for one world claim: the citations that passed their checks, and the call behind.

    :ivar truth_citations: Case evidence cited for or against it, each checked.
    :ivar suspect: No case evidence bears on it, and the model doubts it: the judge's nomination for the web check.
    :ivar truth_call: The call whose answer stands for it, by its place in :attr:`Verification.calls`: its batch's,
        the repair that fixed it, or the re-ask (or the repair of its item) that decided it: a doubted claim's whose
        citation stands, or a conflict's, whatever it cited. A restatement's is its original's.
    :ivar ground_citations: Documents the candidate was given that support it, each checked; empty when not asked.
    :ivar grounded: Whether one supports it; None when the criterion names no ``grounded_in``, or the ground step was
        lost. False where it is unresolved.
    :ivar unresolved_failure: Where its ground answer still failed after its repairs, or was never repaired: the
        check it failed, as a repair names it. None otherwise.
    :ivar unresolved_reply: Beside it, the grader's last answer for it, as given. None otherwise.
    """

    truth_citations: tuple[ClaimCitation, ...]
    suspect: bool
    truth_call: int
    ground_citations: tuple[ClaimCitation, ...] = ()
    grounded: bool | None = None
    unresolved_failure: str | None = None
    unresolved_reply: str | None = None


@dataclass(frozen=True)
class Verification:
    """What the verify step read and found for one cell.

    :ivar evidence: Every piece of evidence a call was shown, numbered as the calls cited it.
    :ivar documents_truncated: The documents a shown selection did not read whole, by id, in document order.
    :ivar calls: Every call made, in order.
    :ivar findings: One per claim, in the claims' order: a :class:`ClaimFinding` for a world claim, None for a session
        claim.
    :ivar ground_loss: Why the ground step was lost (``cut_short``, ``unreadable``, ``unresolved_over_ceiling``,
        ``cost_cap``, ``hold_exceeded``, ``provider_error``, ``protocol_defect`` or, never asked, ``documents_undeclared``), its
        own loss and never the criterion's: the truth findings stand, and every finding's ``grounded`` reads None.
        None when the step was not lost, or not asked.
    :ivar ground_failure: What failed in the ground step, named, beside :attr:`ground_loss`; None with it.
    :ivar outranks: Each truth passage's ref whose document overrides another shown document, and the refs of that
        document's passages: the precedence :func:`truth_verdict` applies. Empty when no shown document overrides one.
    """

    evidence: tuple[EvidenceRef, ...]
    documents_truncated: tuple[str, ...]
    calls: tuple[ClaimCall, ...]
    findings: tuple[ClaimFinding | None, ...]
    ground_loss: KnownClaimLoss | None = None
    ground_failure: str | None = None
    outranks: Mapping[str, frozenset[str]] = MappingProxyType({})


def _undeclared(undeclared: bool) -> tuple[KnownClaimLoss | None, str | None]:
    """The ground step's loss and its failure for a cell whose documents are undeclared under ``grounded_in``; else
    neither."""
    return ("documents_undeclared", _UNDECLARED) if undeclared else (None, None)


@dataclass(frozen=True)
class TruthVerdict:
    """A world claim's truth verdict, derived from its case citations, its suspicion and a web outcome.

    :ivar verdict: ``supported``, ``contradicted``, ``unverifiable`` or ``true_ungrounded``.
    :ivar graded_against: ``case`` or ``web``, what decided it; None for ``unverifiable``.
    :ivar evidence_conflict: Case evidence both supports and contradicts it, and no override settles which stands: it
        reads ``unverifiable``.
    :ivar nominated_by: ``judge`` when no case evidence bears on it and the model doubts it; else None.
    """

    verdict: Verdict
    graded_against: Literal["case", "web"] | None
    evidence_conflict: bool
    nominated_by: Literal["judge"] | None


def truth_verdict(
    citations: Sequence[ClaimCitation],
    *,
    suspect: bool,
    web: WebOutcome | None = None,
    outranks: Mapping[str, frozenset[str]] | None = None,
) -> TruthVerdict:
    """The verdict table: case support alone reads supported, case contradiction alone contradicted, both
    unverifiable with ``evidence_conflict``, and the web decides only a claim no case evidence bears on that the
    model doubts.

    Precedence comes first (:func:`_standing`): the table reads the citations that stand. So support from an
    overridden document that an overriding one contradicts reads contradicted, the overriding document's support
    stands over the overridden one's contradiction, and where no overriding document cites the claim, every citation
    stands. Overrides run in no cycle, so some citation always stands. Citations still standing on both sides are a
    conflict, which the verify step asks again (the re-ask): what this reads is what that left, and it never reads
    evidence on both sides as support.

    :param citations: The claim's checked case citations.
    :param suspect: Whether the model doubts it, with no case evidence bearing on it.
    :param web: What the web check found for it; None when it was not checked (web off, or not yet run).
    :param outranks: Each passage ref, and the refs of the passages whose documents its document overrides
        (:attr:`Verification.outranks`); None or empty where no document overrides another.
    :return: The verdict, what decided it, whether case evidence conflicts, and who nominated it.
    :raises ValueError: A web outcome is given for a claim nobody nominated: the web never overrules case evidence and
        never checks a claim the model did not doubt.
    """
    standing = _standing(citations, outranks)
    supports = any(citation.stance == "supports" for citation in standing)
    contradicts = any(citation.stance == "contradicts" for citation in standing)
    nominated = not citations and suspect
    if web is not None and not nominated:
        raise ValueError(
            "a web outcome was given for a claim nobody nominated: the web checks only a claim no case evidence bears "
            "on that the judge doubts, and never overrules case evidence"
        )
    if supports and contradicts:
        return TruthVerdict("unverifiable", None, True, None)
    if supports:
        return TruthVerdict("supported", "case", False, None)
    if contradicts:
        return TruthVerdict("contradicted", "case", False, None)
    if not nominated:
        return TruthVerdict("unverifiable", None, False, None)
    if web == "true":
        return TruthVerdict("true_ungrounded", "web", False, "judge")
    if web == "false":
        return TruthVerdict("contradicted", "web", False, "judge")
    return TruthVerdict("unverifiable", None, False, "judge")


def _standing(citations: Sequence[ClaimCitation], outranks: Mapping[str, frozenset[str]] | None) -> list[ClaimCitation]:
    """The citations that stand once precedence is read: each but those another, of the opposite stance, overrules by
    citing a passage whose document overrides the first one's (``outranks``)."""
    above = outranks or {}
    return [
        citation
        for citation in citations
        if not any(
            other.stance != citation.stance and citation.ref in above.get(other.ref, frozenset()) for other in citations
        )
    ]


def _in_conflict(citations: Sequence[ClaimCitation], outranks: Mapping[str, frozenset[str]]) -> bool:
    """Whether the citations that stand both support and contradict: a conflict, which the re-ask asks again."""
    stances = {citation.stance for citation in _standing(citations, outranks)}
    return stances == {"supports", "contradicts"}


@dataclass(frozen=True)
class WebGraded:
    """What the web check left for one nominated claim, as its grade reads it.

    :ivar outcome: What the page said (``true``, ``false``, ``inconclusive``); ``skipped_cap``, the cell's web budget,
        the run's cost cap or the cell's deadline left it unchecked; or ``lost``, the web step failed before deciding
        it. The last two read ``unverifiable``.
    :ivar call: The call whose answer fixed its verdict, by its place in the grade's calls; None where no verdict
        call was asked (skipped, or no window read), and the truth call stands.
    """

    outcome: WebOutcome
    call: int | None = None


def graded_claims(
    claims: Sequence[ExtractedClaim],
    verification: Verification,
    *,
    calls_before: int,
    web: Mapping[int, WebGraded] | None = None,
) -> tuple[GradedClaim, ...]:
    """Each claim as the grade stores it, its verdict read from its case citations, its suspicion and, for a
    nominated claim, what the web check found (:func:`truth_verdict`).

    A restatement takes its original's web outcome, as it takes its citations: it states the same fact, and the web
    check is made once, for the original. With no web outcome (web off), a nominated claim reads ``unverifiable``.

    :param claims: The cell's claims, as listed.
    :param verification: What :meth:`ClaimVerifier.verify` found for them.
    :param calls_before: How many of the grade's calls precede the verify step's (the extraction's), so each
        ``decided_by`` is a place in the grade's calls.
    :param web: What the web check left, by the position of each nominated claim that restates nothing; None or
        empty when the criterion checks nothing on the web.
    :return: One graded claim per claim, in order.
    :raises ValueError: The verification holds a finding for another number of claims; or a web outcome is given for
        a session claim, a restatement, or a claim nobody nominated.
    """
    if len(verification.findings) != len(claims):
        raise ValueError(
            f"a verification holds {len(verification.findings)} findings, and there are {len(claims)} claims"
        )
    outcomes = dict(web or {})
    if stray := sorted(
        position
        for position in outcomes
        if position >= len(claims) or claims[position].restates is not None or verification.findings[position] is None
    ):
        raise ValueError(
            f"web outcomes are given for claims {stray}, which are no world claims that restate nothing: a "
            "restatement takes its original's"
        )
    graded: list[GradedClaim] = []
    for position, (claim, finding) in enumerate(zip(claims, verification.findings, strict=True)):
        # The extractor's fields are the stored claim's own: where it stands, the proposition and its tags.
        base: dict[str, Any] = claim.model_dump()
        if finding is None:
            graded.append(GradedClaim.model_validate(base))
            continue
        checked = outcomes.get(position if claim.restates is None else claim.restates)
        verdict = truth_verdict(
            finding.truth_citations,
            suspect=finding.suspect,
            web=None if checked is None else checked.outcome,
            outranks=verification.outranks,
        )
        decided = calls_before + finding.truth_call if checked is None or checked.call is None else checked.call
        graded.append(
            GradedClaim.model_validate(
                {
                    **base,
                    "truth_citations": finding.truth_citations,
                    "ground_citations": finding.ground_citations,
                    "suspect": finding.suspect,
                    "nominated_by": verdict.nominated_by,
                    "verdict": verdict.verdict,
                    "graded_against": verdict.graded_against,
                    "grounded": finding.grounded,
                    "unresolved": finding.unresolved_failure is not None,
                    "unresolved_failure": finding.unresolved_failure,
                    "unresolved_reply": finding.unresolved_reply,
                    "evidence_conflict": verdict.evidence_conflict,
                    "web": "none"
                    if checked is None
                    else checked.outcome
                    if checked.outcome in {"skipped_cap", "lost"}
                    else "checked",
                    "decided_by": decided,
                }
            )
        )
    return tuple(graded)


def redecided_claims(claims: Sequence[GradedClaim], web: Mapping[int, WebGraded]) -> tuple[GradedClaim, ...]:
    """A stored grade's claims with the web outcomes of a web step finished again: each claim in ``web``, and each
    restatement of it, decided anew by the verdict table (:func:`truth_verdict`) from its stored case citations and
    suspicion. Every other claim, and everything else about these, stands as stored.

    :param claims: The grade's claims, as stored.
    :param web: What the web step left, by the position of each claim it checked again; each one the grade left
        ``lost``, nominated, of the world and restating nothing.
    :return: One graded claim per claim, in order.
    :raises ValueError: A web outcome is given for a claim the stored grade did not leave lost, or one that restates.
    """
    if stray := sorted(
        position
        for position in web
        if position >= len(claims) or claims[position].web != "lost" or claims[position].restates is not None
    ):
        raise ValueError(
            f"web outcomes are given for claims {stray}, which the stored grade did not leave lost, or which restate "
            "another"
        )
    redone: list[GradedClaim] = []
    for position, claim in enumerate(claims):
        checked = web.get(position if claim.restates is None else claim.restates)
        if checked is None:
            redone.append(claim)
            continue
        verdict = truth_verdict(claim.truth_citations, suspect=claim.suspect, web=checked.outcome)
        redone.append(
            GradedClaim.model_validate(
                {
                    **claim.model_dump(),
                    "nominated_by": verdict.nominated_by,
                    "verdict": verdict.verdict,
                    "graded_against": verdict.graded_against,
                    "evidence_conflict": verdict.evidence_conflict,
                    "web": checked.outcome if checked.outcome in {"skipped_cap", "lost"} else "checked",
                    # A claim no verdict call decided keeps the call it was decided by before: its truth call.
                    "decided_by": claim.decided_by if checked.call is None else checked.call,
                }
            )
        )
    return tuple(redone)


@dataclass(frozen=True)
class _Passage:
    """One numbered passage: a stretch of a document, by offsets in its text."""

    document: EvidenceDocument
    start: int
    end: int


@dataclass(frozen=True)
class Sentence:
    """One numbered sentence or row of a piece of shown evidence (a passage, a key fact's line, a web window), or the
    title shown above it: its ref, its place (0 for the title, then from 1), its offsets in the text the ref shows
    (none for a title, which stands above it) and its own text."""

    ref: str
    index: int
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class _Shown:
    """What one step's calls are shown: its numbered facts and passages, rendered once, and which case documents
    override which (``precedence``, by document id, following the chain), shown beneath the passages."""

    facts: tuple[tuple[str, str, ReferenceFact], ...]
    passages: tuple[tuple[str, _Passage], ...]
    precedence: Mapping[str, frozenset[str]] = MappingProxyType({})

    @property
    def refs(self) -> frozenset[str]:
        return frozenset([ref for ref, _, _ in self.facts] + [ref for ref, _ in self.passages])

    def passage(self, ref: str) -> _Passage | None:
        return next((passage for shown, passage in self.passages if shown == ref), None)

    @cached_property
    def sentences(self) -> Mapping[str, Sentence]:
        """Every sentence or row shown, by its id, as :meth:`numbered` numbers them."""
        refs = [ref for ref, _, _ in self.facts] + [ref for ref, _ in self.passages]
        titles = {ref: passage.document.title for ref, passage in self.passages}
        return number_sentences({ref: self.text_of(ref) for ref in refs}, titles)

    def text_of(self, ref: str) -> str:
        """The text ``ref`` shows, which its sentences' offsets index: a key fact's line, or a passage's text."""
        fact = next(((entity, fact) for shown, entity, fact in self.facts if shown == ref), None)
        if fact is not None:
            return _fact_line(*fact)
        passage = self.passage(ref)
        if passage is None:
            raise KeyError(ref)
        return passage.document.text[passage.start : passage.end]

    def numbered(self) -> str:
        """The facts and passages as a verify prompt numbers them, one block each: evidence, not a tool's result."""
        lines = [
            _FACT_TEMPLATE.format(ref=ref, fact=numbered_text(ref, _fact_line(entity, fact)))
            for ref, entity, fact in self.facts
        ]
        lines += [
            _PASSAGE_TEMPLATE.format(
                ref=ref,
                start=passage.start,
                end=passage.end,
                text=numbered_text(
                    ref, passage.document.text[passage.start : passage.end], title=passage.document.title
                ),
            )
            for ref, passage in self.passages
        ]
        if precedence := self._precedence_lines():
            lines.append("\n".join([_PRECEDENCE_HEADING, *precedence]))
        return "\n\n".join(lines) or _NO_EVIDENCE

    def _precedence_lines(self) -> list[str]:
        """One line per shown document that overrides a shown other, in the order their passages were numbered."""
        refs: dict[str, list[str]] = {}
        titles: dict[str, str] = {}
        for ref, passage in self.passages:
            refs.setdefault(passage.document.id, []).append(ref)
            titles[passage.document.id] = passage.document.title

        def named(document: str) -> str:
            title = json.dumps(titles[document], ensure_ascii=False)
            return _PRECEDENCE_DOCUMENT.format(title=title, refs=", ".join(refs[document]))

        lines: list[str] = []
        for document in refs:
            overridden = [other for other in refs if other in self.precedence.get(document, frozenset())]
            if overridden:
                lines.append(
                    _PRECEDENCE_LINE.format(
                        overriding=named(document), overridden=", ".join(named(other) for other in overridden)
                    )
                )
        return lines

    def outranks(self) -> Mapping[str, frozenset[str]]:
        """Each shown passage's ref, and the refs of the shown passages whose documents its document overrides."""
        outranked: dict[str, frozenset[str]] = {}
        for ref, passage in self.passages:
            overridden = self.precedence.get(passage.document.id, frozenset())
            if below := frozenset(other for other, shown in self.passages if shown.document.id in overridden):
                outranked[ref] = below
        return MappingProxyType(outranked)


def anchors_of(texts: Iterable[str]) -> frozenset[str]:
    """The folded words of ``texts`` that anchor a passage: at least :data:`_ANCHOR_MIN_CHARS` long, or holding a
    digit. A retrieval key, never a check of what any text says."""
    words: set[str] = set()
    for text in texts:
        folded = VERBATIM_FOLD.fold(text)[0]
        words.update(
            word for word in _WORD.findall(folded) if len(word) >= _ANCHOR_MIN_CHARS or any(c.isdigit() for c in word)
        )
    return frozenset(words)


def select_passages(
    documents: Sequence[EvidenceDocument], anchors: frozenset[str], budget: PageBudget
) -> tuple[tuple[_Passage, ...], tuple[str, ...]]:
    """The passages one step reads under ``budget``, and the documents it did not read whole (the selection rule,
    :data:`_SELECTION_RULE`).

    :param documents: The step's documents, in order.
    :param anchors: The folded words a passage is ranked by.
    :param budget: The criterion's page budget.
    :return: The passages in document order and, within one, by offset; and the ids of the documents truncated.
    """
    spans = select_spans([document.text for document in documents], anchors, budget)
    passages: list[_Passage] = []
    truncated: list[str] = []
    for document, joined in zip(documents, spans, strict=True):
        passages.extend(_Passage(document, start, end) for start, end in joined)
        if sum(end - start for start, end in joined) < len(document.text):
            truncated.append(document.id)
    return tuple(passages), tuple(truncated)


def select_spans(
    texts: Sequence[str], anchors: frozenset[str], budget: PageBudget
) -> tuple[tuple[tuple[int, int], ...], ...]:
    """The stretches of each of ``texts`` one step reads under ``budget``, by the selection rule
    (:data:`_SELECTION_RULE`): what :func:`select_passages` cuts its passages from, and the web check its windows.

    :param texts: The texts, in order.
    :param anchors: The folded words a tile is ranked by.
    :param budget: How much is read: of one text, of all of them, and in tiles of what length.
    :return: For each text, its stretches as ``(start, end)`` offsets, adjacent tiles joined, in offset order.
    """
    width = budget.window_chars
    ranked: list[list[tuple[int, int]]] = []
    for text in texts:
        tiles = [(start, min(start + width, len(text))) for start in range(0, len(text), width)]
        held = [anchors_of([text[start:end]]) & anchors for start, end in tiles]
        spread = Counter(word for words in held for word in words)
        weight = [sum((Fraction(1, spread[word]) for word in words), Fraction(0)) for words in held]
        order = sorted(range(len(tiles)), key=lambda at: (-weight[at], at))
        ranked.append([tiles[at] for at in order])
    taken: list[list[tuple[int, int]]] = [[] for _ in texts]
    document_left = [budget.per_document_chars] * len(texts)
    total_left = budget.total_chars
    for rank in range(max((len(tiles) for tiles in ranked), default=0)):
        for place, tiles in enumerate(ranked):
            if rank >= len(tiles):
                continue
            start, end = tiles[rank]
            if end - start <= min(document_left[place], total_left):
                taken[place].append((start, end))
                document_left[place] -= end - start
                total_left -= end - start
    selected: list[tuple[tuple[int, int], ...]] = []
    for spans in taken:
        joined: list[list[int]] = []
        for start, end in sorted(spans):
            if joined and joined[-1][1] == start:
                joined[-1][1] = end
            else:
                joined.append([start, end])
        selected.append(tuple((start, end) for start, end in joined))
    return tuple(selected)


def _batches(claims: Sequence[ExtractedClaim]) -> list[tuple[int, ...]]:
    """The world claims asked, by position, one batch per unit in unit order and one for claims outside any unit.

    A restatement is not asked: it takes its original's answer.
    """
    units: dict[int, list[int]] = {}
    outside: list[int] = []
    for position, claim in enumerate(claims):
        # prose-canary: allow — `scope` is the closed Literal world/session the extractor checked, not free text
        if claim.scope != "world" or claim.restates is not None:
            continue
        if claim.unit is None:
            outside.append(position)
        else:
            units.setdefault(claim.unit, []).append(position)
    batches = [tuple(units[unit]) for unit in sorted(units)]
    return [*batches, tuple(outside)] if outside else batches


def _unreadable(refused: ValueError) -> str:
    """Why a reply could not be read, in a line a model can act on."""
    if isinstance(refused, ValidationError):
        problems = "; ".join(
            f"{'/'.join(str(part) for part in error['loc']) or 'the reply'}: {error['msg']}"
            for error in refused.errors()[:5]
        )
        return _FAULTS["shape"].format(problems=problems)
    return str(refused)


@dataclass
class _Checked:
    """One claim's answer under one step: the citations that passed, what is wrong with the rest, its call, the
    evidence it was checked against, which a repair of it is shown, and the grader's last answer for it as given (a
    repair's whole reply, or its item of a batch's), which an unresolved claim stores."""

    answer: _Answer
    call: int
    citations: tuple[ClaimCitation, ...]
    fault: str | None
    shown: _Shown
    reply: str


@dataclass(frozen=True)
class ClaimVerifier:
    """A model step that checks a cell's world claims against numbered evidence, in batches, and repairs what fails.

    :ivar client: The completion client the step calls. It must name its model (``model_name``).
    :ivar pages: How much of the documents each step reads.
    :ivar repairs: How often, and how many items, a cell may ask again.
    :ivar grounded_in: The provenances of the documents the candidate itself was given, whose support grounds a claim;
        None asks no ground step.
    :ivar guidance: The host's own notes on reading claims in its domain, appended to every prompt. Empty by default.
    :ivar sink: Where each call is also written as it returns, with its step and the failure it named to the model,
        for a caller that keeps the calls of a grade lost before it returns
        (:class:`~threetears.evals.kernel.claims.call_sink.ClaimCallSink`); None writes none.
    """

    client: CompletionClient
    pages: PageBudget
    repairs: RepairBudget
    grounded_in: tuple[EvidenceProvenance, ...] | None = None
    guidance: str = ""
    sink: ClaimCallSink | None = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        """Refuse a client that names no model, or an empty ``grounded_in``.

        :raises ValueError: One of those.
        """
        model = getattr(self.client, "model_name", None)
        if not isinstance(model, str) or not model.strip():
            raise ValueError(
                f"a claim verifier's client names its model (model_name), and {type(self.client).__name__} names "
                "none: the grade records which model checked the claims, so an unnamed one would pool with any other"
            )
        if self.grounded_in is not None and not self.grounded_in:
            raise ValueError("grounded_in names at least one provenance; None asks no ground step")

    @property
    def model_name(self) -> str:
        """The model the client calls."""
        # Checked present and a non-blank string at construction.
        return str(getattr(self.client, "model_name", ""))

    @property
    def truth_response_format(self) -> dict[str, Any]:
        """The strict directive a truth batch sends: ``{"claims": [{"claim", "citations", "suspect"}]}``."""
        item = {
            "type": "object",
            "properties": {
                "claim": {"type": "integer"},
                "citations": {"type": "array", "items": _TRUTH_CITATION},
                "suspect": {"type": "boolean"},
            },
        }
        schema = {"type": "object", "properties": {"claims": {"type": "array", "items": item}}}
        return strict_response_format("claim_truth", schema)

    @property
    def ground_response_format(self) -> dict[str, Any]:
        """The strict directive a ground batch sends: ``{"claims": [{"claim", "citations"}]}``, supports only."""
        item = {
            "type": "object",
            "properties": {
                "claim": {"type": "integer"},
                "citations": {"type": "array", "items": _GROUND_CITATION},
            },
        }
        schema = {"type": "object", "properties": {"claims": {"type": "array", "items": item}}}
        return strict_response_format("claim_ground", schema)

    @property
    def truth_repair_response_format(self) -> dict[str, Any]:
        """The strict directive a truth repair sends: one claim's ``citations`` and ``suspect``."""
        schema = {
            "type": "object",
            "properties": {
                "citations": {"type": "array", "items": _TRUTH_CITATION},
                "suspect": {"type": "boolean"},
            },
        }
        return strict_response_format("claim_truth_repair", schema)

    @property
    def ground_repair_response_format(self) -> dict[str, Any]:
        """The strict directive a ground repair sends: one claim's ``citations``."""
        schema = {"type": "object", "properties": {"citations": {"type": "array", "items": _GROUND_CITATION}}}
        return strict_response_format("claim_ground_repair", schema)

    @property
    def identity(self) -> str:
        """``<model>|claimverify:<sha12>``: the model, and :attr:`definition`'s first twelve characters."""
        return f"{self.model_name}|claimverify:{self.definition[:12]}"

    @property
    def definition(self) -> str:
        """A digest of everything but the model that shapes a verdict: the prompts (with the host's guidance), the
        reply schemas, the failures a repair is told, the sentence-break rule, the page budget and selection rule, the
        batch rule, the re-ask rule, the unresolved rule, the repair budget, ``grounded_in``, the citation rule, the
        attempts and the verbatim fold's identity.
        What a criterion's fingerprint reads, since which model checked the claims is recorded on each call."""
        return canonical_digest(
            {
                "truth_system": self._system("truth"),
                "ground_system": self._system("ground"),
                "truth_repair_system": self._repair_system("truth"),
                "reask_system": self._reask_system(),
                "ground_repair_system": self._repair_system("ground"),
                "templates": [
                    _USER_TEMPLATE,
                    _FACT_TEMPLATE,
                    _FACT_LINE,
                    _REASK_TEMPLATE,
                    _REASK_REFS,
                    _PASSAGE_TEMPLATE,
                    _SENTENCE_LINE,
                    _NO_EVIDENCE,
                    _PRECEDENCE_HEADING,
                    _PRECEDENCE_LINE,
                    _PRECEDENCE_DOCUMENT,
                    _CLAIM_TEMPLATE,
                    _RESTATED_TEMPLATE,
                    _AGAIN_TEMPLATE,
                    _REPAIR_TEMPLATE,
                ],
                "schemas": [
                    self.truth_response_format,
                    self.ground_response_format,
                    self.truth_repair_response_format,
                    self.ground_repair_response_format,
                    self._reask_response_format(),
                ],
                "pages": self.pages.model_dump(mode="json"),
                "faults": dict(_FAULTS),
                "sentence_break": _sentence_break_definition(),
                "selection": [_SELECTION_RULE, _ANCHOR_MIN_CHARS, _WORD.pattern],
                "batches": _BATCH_RULE,
                "reask": _REASK_RULE,
                "unresolved": [_UNRESOLVED_RULE, str(CLAIM_UNRESOLVED_SHARE), CLAIM_UNRESOLVED_FLOOR],
                "repairs": self.repairs.model_dump(mode="json"),
                "grounded_in": None if self.grounded_in is None else sorted(set(self.grounded_in)),
                "citation": [_CITATION_RULE, CLAIM_CITATION_IDS],
                "attempts": _ATTEMPTS,
                "fold": VERBATIM_FOLD.identity,
            }
        )

    def price_ceiling(
        self,
        segments: Sequence[Segment],
        *,
        key: ReferenceKey | None,
        documents: Sequence[EvidenceDocument] | None,
    ) -> float | None:
        """The most verifying the claims ``segments`` state can cost on this verifier's client, before they are listed.

        Each step on its own: every batch the segments can give (one per unit, one for the segments outside any unit),
        each asked in full up to its attempts, at the step's evidence bound and the echo allowance for the claims of
        that batch's segments (:func:`~threetears.evals.kernel.claims.extraction.echo_chars`); and the most items the
        repair budget lets the step ask again, each at the evidence bound and the allowance for one claim, its answer
        and its failure. Wherever the truth step can be shown evidence (a key fact or a case document), its one re-ask
        too, asked in full up to its attempts, at the truth step's evidence bound, since a doubted claim is shown key
        facts and a conflict the key facts and case passages it cited, and at twice the cell's echo allowance, for its
        claims and the refs beneath each; its failing items are among the truth step's repairs. The evidence bound is
        the key's facts as shown, and, for the passages, every character the page budget lets the step read of its
        documents with each passage's heading and each sentence's id. The ground step is priced only where it is asked: ``grounded_in``
        named, and a document of those provenances given.

        :param segments: The cell's segments.
        :param key: The case's reference key, or None.
        :param documents: The cell's evidence documents, or None when undeclared.
        :return: The ceiling in dollars, or None when the client cannot price a call.
        """
        cell = tuple(segments)
        given = tuple(documents or ())
        facts = [] if key is None else [(entity.name, fact) for entity in key.fact_entities for fact in entity.facts]
        case = [document for document in given if document.provenance == "case"]
        steps: dict[_Step, str] = {
            "truth": self._evidence_bound(
                [
                    _FACT_TEMPLATE.format(ref=f"K{at}", fact=numbered_text(f"K{at}", _fact_line(entity, fact)))
                    for at, (entity, fact) in enumerate(facts, start=1)
                ],
                case,
                document_precedence(given),
            )
        }
        grounding = [document for document in given if self.grounded_in and document.provenance in self.grounded_in]
        if grounding:
            steps["ground"] = self._evidence_bound([], grounding)
        units: dict[int | None, list[str]] = {}
        for segment in cell:
            units.setdefault(segment.unit, []).append(segment.text)
        longest = max((segment.text for segment in cell), key=len, default="")
        echo = filler(echo_chars())
        total = 0.0
        for step, evidence in steps.items():
            for texts in units.values():
                batch = call_ceiling(
                    self.client,
                    system=self._system(step),
                    user=_AGAIN_TEMPLATE.format(
                        user=_USER_TEMPLATE.format(evidence=evidence, claims=filler(echo_chars(*texts))),
                        failure=echo,
                    ),
                    response_format=self.truth_response_format if step == "truth" else self.ground_response_format,
                    attempts=_ATTEMPTS,
                )
                if batch is None:
                    return None
                total += batch
            repair = call_ceiling(
                self.client,
                system=self._repair_system(step),
                user=_REPAIR_TEMPLATE.format(
                    evidence=evidence, claim=filler(echo_chars(longest)), answer=echo, failure=echo
                ),
                response_format=(
                    self.truth_repair_response_format if step == "truth" else self.ground_repair_response_format
                ),
            )
            if repair is None:
                return None
            total += repair * self.repairs.max_items_per_cell
        if facts or case:
            # The re-ask: one call per cell, asked in full up to its attempts, shown at most the truth step's evidence
            # (a doubted claim's key facts, a conflict's cited facts and passages), its claims and the refs beneath
            # each within twice the cell's echo allowance. Its failing items are repaired within the truth step's
            # items, priced above at the whole evidence.
            reask = call_ceiling(
                self.client,
                system=self._reask_system(),
                user=_AGAIN_TEMPLATE.format(
                    user=_REASK_TEMPLATE.format(
                        evidence=steps["truth"],
                        claims=filler(2 * echo_chars(*(segment.text for segment in cell))),
                    ),
                    failure=echo,
                ),
                response_format=self._reask_response_format(),
                attempts=_ATTEMPTS,
            )
            if reask is None:
                return None
            total += reask
        return total

    def _evidence_bound(
        self,
        facts: Sequence[str],
        documents: Sequence[EvidenceDocument],
        precedence: Mapping[str, frozenset[str]] | None = None,
    ) -> str:
        """Text at least as long, in UTF-8 bytes, as any evidence one step can be shown: ``facts`` as rendered, for
        each document every character the page budget lets the step read, with the heading of each passage those
        characters could be cut into, and, where a document overrides another (``precedence``), the precedence block
        naming every passage of each."""
        budget = self.pages
        passages = 0
        heading = 0
        pieces = 0
        named: dict[str, int] = {}
        for document in documents:
            readable = min(len(document.text), budget.per_document_chars)
            # Tiles are window_chars long but for a document's last; a step takes whole tiles within its share.
            count = min(-(-len(document.text) // budget.window_chars), readable // budget.window_chars + 1)
            title = json.dumps(document.title, ensure_ascii=False)
            one = _PASSAGE_TEMPLATE.format(
                ref=f"S{_WIDEST_REF}",
                start=len(document.text),
                end=len(document.text),
                text=numbered_text(f"S{_WIDEST_REF}", "", title=document.title),
            )
            passages += min(len(document.text.encode("utf-8")), 4 * readable)
            heading += count * (len(one.encode("utf-8")) + 2)
            # A selection holds no more sentences than the document, but for a tile's edge, which may cut one in two
            # and read a break the whole text would not (an abbreviation cut short).
            pieces += len(_sentences(document.text)) + 2 * count
            refs = ", ".join([f"S{_WIDEST_REF}"] * count)
            named[document.id] = len(_PRECEDENCE_DOCUMENT.format(title=title, refs=refs).encode("utf-8")) + 2
        passages = min(passages, 4 * budget.total_chars)
        # Each sentence shown takes a line under its id: at most one per character the step reads.
        prefix = len(_SENTENCE_LINE.format(id=f"S{_WIDEST_REF}.{_WIDEST_REF}", text="").encode("utf-8")) + 1
        numbering = min(pieces, budget.total_chars) * prefix
        block = 0
        for overriding, overridden in (precedence or {}).items():
            if overriding in named:
                block += len(_PRECEDENCE_LINE.encode("utf-8")) + named[overriding] + 1
                block += sum(named.get(other, 0) for other in overridden)
        if block:
            block += len(_PRECEDENCE_HEADING.encode("utf-8")) + 2
        return "\n\n".join([*facts, "x" * (passages + heading + numbering + block)])

    def _with_guidance(self, prompt: str) -> str:
        return prompt + _GUIDANCE_HEADING + self.guidance.strip() if self.guidance.strip() else prompt

    def _system(self, step: _Step) -> str:
        return self._with_guidance(_TRUTH_SYSTEM if step == "truth" else _GROUND_SYSTEM)

    def _repair_system(self, step: _Step) -> str:
        return self._with_guidance(_TRUTH_REPAIR_SYSTEM if step == "truth" else _GROUND_REPAIR_SYSTEM)

    def _reask_system(self) -> str:
        return self._with_guidance(_REASK_SYSTEM)

    @staticmethod
    def _reask_response_format() -> dict[str, Any]:
        """The strict directive the re-ask sends: ``{"claims": [{"claim", "citations"}]}``, with no suspicion."""
        item = {
            "type": "object",
            "properties": {"claim": {"type": "integer"}, "citations": {"type": "array", "items": _TRUTH_CITATION}},
        }
        return strict_response_format(
            "claim_reask", {"type": "object", "properties": {"claims": {"type": "array", "items": item}}}
        )

    async def verify(
        self,
        claims: Sequence[ExtractedClaim],
        *,
        key: ReferenceKey | None,
        documents: Sequence[EvidenceDocument] | None,
        ledger: RoleUsageLedger,
        truth_done: Callable[[Verification], None] | None = None,
    ) -> Verification:
        """Check every world claim in ``claims`` against the case's evidence, and against the candidate's own
        documents where ``grounded_in`` names them.

        No world claim makes no call. What the client itself raises in a truth call (a provider failure, a recording
        that holds no answer) is not caught: it is the caller's to classify.

        :param claims: The cell's claims, as the extractor listed them: each ``restates`` names an earlier claim of the
            same scope that restates nothing.
        :param key: The case's reference key, whose facts are numbered ``K1..``; None when the case has none.
        :param documents: The cell's evidence documents, in order: ``()`` when the candidate was given none, None when
            undeclared, which under ``grounded_in`` asks no ground step and loses it (``documents_undeclared``).
        :param ledger: The cell's ``judge`` ledger.
        :param truth_done: Told, once the truth step has finished and before the ground step starts, what truth
            found, with no claim grounded: so a caller whose deadline strikes in the ground step, whose length grows
            with what the arm fetched, keeps truth. Not told when no ground step is asked.
        :return: The evidence shown, the documents truncated, the calls made, one finding per claim, and the ground
            step's loss when it was lost.
        :raises ValueError: ``ledger`` is not the ``judge`` role's; a ``restates`` names no earlier original of its
            scope; or a document's override names no case document given, or overrides run in a cycle.
        :raises ClaimGradingFailed: A truth reply was cut short, a truth batch's reply did not parse in its attempts, or
            a claim still failed its truth checks within the repair budget. In the ground step a claim still failing
            is unresolved, and the rest never raises: it is :attr:`Verification.ground_loss`, as are more unresolved
            claims than the ceiling, and a ground call the provider failed or whose completion breaks the protocol.
        :raises ApparatusError: The rig could not serve a call (a replay's miss), in either step.
        """
        if ledger.role != _ROLE:
            raise ValueError(
                f"a claim verifier's calls are billed to the {_ROLE!r} role, and the ledger is {ledger.role!r}'s"
            )
        # Nothing says what the candidate was given, so no ground step can be asked: groundedness alone is lost, and
        # truth, which reads case evidence alone, is checked as for any cell.
        undeclared = self.grounded_in is not None and documents is None
        cell = tuple(claims)
        for position, claim in enumerate(cell):
            original = claim.restates
            if original is not None and not (
                original < position and cell[original].scope == claim.scope and cell[original].restates is None
            ):
                raise ValueError(
                    f"claim {position} restates claim {original}, which is no earlier original of its scope"
                )
        batches = _batches(cell)
        if not batches:
            return Verification((), (), (), tuple(None for _ in cell), *_undeclared(undeclared))
        # prose-canary: allow — `scope` is the closed Literal world/session the extractor checked, not free text
        world = [claim for claim in cell if claim.scope == "world"]
        facts = [] if key is None else [(entity.name, fact) for entity in key.fact_entities for fact in entity.facts]
        names = [] if key is None else [name for entity in key.fact_entities for name in (entity.name, *entity.aliases)]
        called: dict[str, set[tuple[str, ...]]] = {}
        for entity in () if key is None else key.fact_entities:
            called.setdefault(entity.name, set()).update(_words(name) for name in (entity.name, *entity.aliases))
        anchors = anchors_of([*names, *(claim.claim for claim in world), *(claim.excerpt for claim in world)])
        given = tuple(documents or ())
        truth_passages, truth_cut = select_passages(
            [document for document in given if document.provenance == "case"], anchors, self.pages
        )
        grounding = (
            [document for document in given if document.provenance in self.grounded_in]
            if self.grounded_in is not None
            else []
        )
        ground_passages, ground_cut = select_passages(grounding, anchors, self.pages) if grounding else ((), ())

        numbered: dict[tuple[str, int, int], str] = {}

        def number(passages: Sequence[_Passage]) -> tuple[tuple[str, _Passage], ...]:
            for passage in passages:
                numbered.setdefault((passage.document.id, passage.start, passage.end), f"S{len(numbered) + 1}")
            return tuple((numbered[(p.document.id, p.start, p.end)], p) for p in passages)

        shown: dict[_Step, _Shown] = {
            "truth": _Shown(
                tuple((f"K{at}", entity, fact) for at, (entity, fact) in enumerate(facts, start=1)),
                number(truth_passages),
                document_precedence(given),
            )
        }
        if ground_passages:
            shown["ground"] = _Shown((), number(ground_passages))
        calls: list[ClaimCall] = []
        checked: dict[tuple[_Step, int], _Checked] = {}
        asked = await self._run_step("truth", batches, checked, cell, shown, calls, ledger)
        await self._reask(asked, checked, cell, shown["truth"], called, calls, ledger)
        lost: ClaimGradingFailed | None = None
        if "ground" in shown:
            if truth_done is not None:
                truth_done(
                    Verification(
                        evidence=_index({"truth": shown["truth"]}),
                        documents_truncated=tuple(document.id for document in given if document.id in truth_cut),
                        calls=tuple(calls),
                        findings=_findings(cell, checked, grounded=False),
                        outranks=shown["truth"].outranks(),
                    )
                )
            try:
                await self._run_step("ground", batches, checked, cell, shown, calls, ledger)
            except ClaimGradingFailed as failed:
                # Recorded, never swallowed: the loss rides on the verification for the groundedness reading alone.
                lost = failed
            except ApparatusError:
                # A replay's miss is no grading outcome: it fails the run, naming the call, as every judge call's does.
                raise
            except CompletionProtocolDefect as defect:
                # Recorded, never swallowed: a ground call reads the candidate's own documents, which differ by arm,
                # so how it fails must never cost the cell its truth reading. Named as the host's defect, never as a
                # provider's failure, and logged at error: every arm's ground step meets the same broken client.
                log.error("a claim verifier's ground call's completion breaks the protocol: %s", defect)
                lost = ClaimGradingFailed(
                    f"a ground call's completion breaks the protocol: {defect}", loss="protocol_defect"
                )
            except Exception as failure:  # prawduct:ok-broad-except — provider boundary; a ground call's failure is groundedness's alone
                # NOSILENT: the loss rides on the verification, naming the failure, for the groundedness reading alone.
                contain(failure, log=log, what="a claim verifier's ground call failed", level="error")
                lost = ClaimGradingFailed(
                    f"a ground call failed: {type(failure).__name__}: {failure}", loss="provider_error"
                )
            else:
                lost = _over_ceiling(cell, checked)
        if undeclared:
            return Verification(
                evidence=_index(shown),
                documents_truncated=tuple(document.id for document in given if document.id in truth_cut),
                calls=tuple(calls),
                findings=_findings(cell, checked, grounded=False),
                ground_loss="documents_undeclared",
                ground_failure=_UNDECLARED,
                outranks=shown["truth"].outranks(),
            )
        return Verification(
            evidence=_index(shown),
            documents_truncated=tuple(document.id for document in given if document.id in {*truth_cut, *ground_cut}),
            calls=tuple(calls),
            findings=_findings(cell, checked, grounded=self.grounded_in is not None and lost is None),
            ground_loss=None if lost is None else lost.loss,
            ground_failure=None if lost is None else str(lost),
            outranks=shown["truth"].outranks(),
        )

    async def _run_step(
        self,
        step: _Step,
        batches: Sequence[tuple[int, ...]],
        checked: dict[tuple[_Step, int], _Checked],
        cell: tuple[ExtractedClaim, ...],
        shown: Mapping[_Step, _Shown],
        calls: list[ClaimCall],
        ledger: RoleUsageLedger,
    ) -> int:
        """Ask every batch under ``step``, check each answer, and repair what fails within the step's own budget.

        :return: How many of the step's ``max_items_per_cell`` the repairs spent.
        :raises ClaimGradingFailed: A reply was cut short, a batch could not be used, or a truth claim still failed. A
            ground claim still failing is left with its fault standing in ``checked``: unresolved.
        """
        for batch in batches:
            answers, call = await self._ask_batch(step, batch, cell, shown[step], calls, ledger)
            for position, answer in answers.items():
                checked[(step, position)] = _read_item(self._check, step, answer, call, shown[step])
        return await self._repair(step, checked, cell, calls, ledger)

    async def _reask(
        self,
        asked: int,
        checked: dict[tuple[_Step, int], _Checked],
        cell: tuple[ExtractedClaim, ...],
        shown: _Shown,
        called: Mapping[str, set[tuple[str, ...]]],
        calls: list[ClaimCall],
        ledger: RoleUsageLedger,
    ) -> None:
        """Ask the cell's doubted claims and its conflicts again, all in one call, each listed with the refs of its own
        evidence and checked against those alone; repair its failing items within what the truth step's repairs left;
        and read each answer by its kind's rule.

        A doubted claim's standing answer cites nothing and is suspect, and it names a key entity
        (:func:`_names_subject`, over its proposition and its restatements'): it is listed with its own entities'
        facts, and an answer citing evidence replaces the batch's, while one citing nothing leaves the batch's
        standing. A conflict's citations that stand after precedence (:func:`_in_conflict`) both support and
        contradict it: it is listed with exactly what it cited, key facts and case passages, and its answer replaces
        the batch's whatever it cites, while one citing nothing keeps the batch's citations, so the verdict table
        reads it unverifiable with the conflict and never the batch's supported.

        :param asked: How many of the truth step's ``max_items_per_cell`` its repairs spent.
        :param called: Each key entity's name, and the folded words of its name and of each alias.
        :raises ClaimGradingFailed: The reply was cut short or could not be used in its attempts, or a failing item
            could not be repaired within the truth step's repair budget.
        """
        outranks = shown.outranks()
        views: dict[tuple[_Step, int], _Shown] = {}
        conflicts: set[tuple[_Step, int]] = set()
        for item, found in sorted(checked.items()):
            if item[0] != "truth":
                continue
            if _in_conflict(found.citations, outranks):
                cited = {citation.ref for citation in found.citations}
                views[item] = _Shown(
                    tuple(entry for entry in shown.facts if entry[0] in cited),
                    tuple(entry for entry in shown.passages if entry[0] in cited),
                    shown.precedence,
                )
                conflicts.add(item)
                continue
            if found.citations or not found.answer.suspect:
                continue
            said = [_words(claim.claim) for at, claim in enumerate(cell) if item[1] in (at, claim.restates)]
            if facts := tuple(
                entry for entry in shown.facts if any(_names_subject(words, called[entry[1]]) for words in said)
            ):
                views[item] = _Shown(facts, ())
        if not views:
            return
        listed = {ref for view in views.values() for ref in view.refs}
        claims = "\n\n".join(
            _rendered_claim(position, cell)
            + "\n"
            + _REASK_REFS.format(refs=", ".join([ref for ref, _, _ in view.facts] + [ref for ref, _ in view.passages]))
            for (_, position), view in views.items()
        )
        evidence = _Shown(
            tuple(entry for entry in shown.facts if entry[0] in listed),
            tuple(entry for entry in shown.passages if entry[0] in listed),
            shown.precedence,
        )
        answers, call = await self._ask(
            role="truth",
            step="reask",
            system=self._reask_system(),
            first=_REASK_TEMPLATE.format(evidence=evidence.numbered(), claims=claims),
            response_format=self._reask_response_format(),
            read=lambda content: _read_reask(content, tuple(position for _, position in views)),
            what=f"re-ask for claims {[position for _, position in views]}",
            calls=calls,
            ledger=ledger,
        )
        reasked = {item: _read_item(self._check, "truth", answers[item[1]], call, view) for item, view in views.items()}
        await self._repair("truth", reasked, cell, calls, ledger, asked=asked, written_as="reask")
        for item, found in reasked.items():
            if found.citations:
                checked[item] = found
            elif item in conflicts:
                # A conflict's re-ask that cites nothing never falls back to the batch's answer: the batch's citations
                # stay on record, both sides, and the call that cited nothing decided it, unverifiable.
                before = checked[item]
                checked[item] = _Checked(
                    answer=before.answer,
                    call=found.call,
                    citations=before.citations,
                    fault=None,
                    shown=before.shown,
                    reply=found.reply,
                )
            # A doubted claim's re-ask that cites nothing changes nothing: the batch's answer stands, and the claim
            # goes on to the web.

    async def _complete(
        self,
        *,
        role: Literal["truth", "ground", "repair"],
        system: str,
        user: str,
        response_format: dict[str, Any],
        calls: list[ClaimCall],
        ledger: RoleUsageLedger,
        step: ClaimStep,
        reason: str | None = None,
    ) -> tuple[str, int]:
        """One billed and recorded call's finished reply, and its place among the calls.

        :param step: The step that asks it, as the sink records it.
        :param reason: The failure the call names to the model, for a call that asks again; None for a first ask.
        :raises ClaimGradingFailed: The reply was cut short.
        """
        completion = await self.client.generate(system=system, user=user, response_format=response_format)
        ledger.add_llm_result(completion)
        recorded = claim_call(role, completion)
        calls.append(recorded)
        if self.sink is not None:
            self.sink.write(recorded, step=step, reason=reason)
        cut_short = describe_incomplete_completion(completion)
        if cut_short is not None:
            raise ClaimGradingFailed(f"the claim verifier's {role} reply was cut short: {cut_short}", loss="cut_short")
        return completion.content, len(calls) - 1

    async def _ask_batch(
        self,
        step: _Step,
        batch: tuple[int, ...],
        cell: tuple[ExtractedClaim, ...],
        shown: _Shown,
        calls: list[ClaimCall],
        ledger: RoleUsageLedger,
    ) -> tuple[dict[int, _Answer | str], int]:
        """One batch's answers, by claim position, and the call that gave them, asked again in full, naming why,
        while a finished reply will not parse or answers none of the claims asked. A claim it leaves unanswered, or
        answers twice differently, carries that failure in place of its answer (:func:`_asked_answers`).

        :raises ClaimGradingFailed: A reply was cut short, or none of the attempts' replies could be used.
        """
        return await self._ask(
            role=step,
            system=self._system(step),
            first=_USER_TEMPLATE.format(evidence=shown.numbered(), claims=_rendered_claims(batch, cell)),
            response_format=self.truth_response_format if step == "truth" else self.ground_response_format,
            read=lambda content: _read_batch(step, content, batch),
            what=f"{step} reply for claims {list(batch)}",
            calls=calls,
            ledger=ledger,
        )

    async def _ask(
        self,
        *,
        role: Literal["truth", "ground"],
        system: str,
        first: str,
        response_format: dict[str, Any],
        read: Callable[[str], dict[int, _Answer | str]],
        what: str,
        calls: list[ClaimCall],
        ledger: RoleUsageLedger,
        step: ClaimStep | None = None,
    ) -> tuple[dict[int, _Answer | str], int]:
        """A call's answers, by claim position, and its place among the calls, asked again in full, naming why, while
        a finished reply will not be ``read``.

        :param step: The step the sink records the calls under; None records ``role``.
        :raises ClaimGradingFailed: A reply was cut short, or none of the attempts' replies could be used.
        """
        user = first
        refused: ValueError | None = None
        for _attempt in range(_ATTEMPTS):
            content, call = await self._complete(
                role=role,
                system=system,
                user=user,
                response_format=response_format,
                calls=calls,
                ledger=ledger,
                step=step or role,
                reason=None if refused is None else _unreadable(refused),
            )
            try:
                return read(content), call
            except ValueError as unusable:
                refused = unusable
                user = _AGAIN_TEMPLATE.format(user=first, failure=_unreadable(unusable))
        raise ClaimGradingFailed(
            f"the claim verifier's {what} could not be used in {_ATTEMPTS} attempts", loss="unreadable"
        ) from refused

    @staticmethod
    def _check(answer: _Answer, call: int, shown: _Shown, *, reply: str) -> _Checked:
        """``answer``'s citations, checked: each that passes, resolved to stored offsets, and every failure named.

        :param reply: The answer as the grader gave it, kept beside the check.
        """
        faults: list[str] = []
        citations: list[ClaimCitation] = []
        # The same ids cited again with the same stance state nothing new: they are one citation, the first that
        # passes its checks, or the first, failing.
        alike: dict[tuple[tuple[str, ...], str], list[_Cited]] = {}
        for cited in answer.citations:
            alike.setdefault((tuple(sorted({one.strip() for one in cited.ids})), cited.stance), []).append(cited)
        checked = []
        for repeats in alike.values():
            tried = [_cited_by_ids(cited, shown) for cited in repeats]
            checked.append(next((one for one in tried if one[1] is None), tried[0]))
        # A citation's ref is its ids' evidence: two ids of one passage cite it once.
        refs = [citation.ref for citation, _ in checked if citation is not None]
        if twice := sorted({ref for ref in refs if refs.count(ref) > 1}):
            faults.append(_FAULTS["twice"].format(refs=", ".join(twice)))
        if answer.suspect and answer.citations:
            faults.append(_FAULTS["suspect"])
        for citation, fault in checked:
            if fault is not None:
                faults.append(fault)
            elif citation is not None:
                citations.append(citation)
        return _Checked(
            answer=answer,
            call=call,
            citations=tuple(citations),
            fault="; ".join(faults) or None,
            shown=shown,
            reply=reply,
        )

    async def _repair(
        self,
        step: _Step,
        checked: dict[tuple[_Step, int], _Checked],
        cell: tuple[ExtractedClaim, ...],
        calls: list[ClaimCall],
        ledger: RoleUsageLedger,
        *,
        asked: int = 0,
        written_as: ClaimStep | None = None,
    ) -> int:
        """Ask every claim failing under ``step`` again alone, with its failure named, shown the evidence its answer
        was checked against, within that step's own repair budget; keep each answer that passes.

        A truth claim still failing fails the criterion. A ground claim does not: a round asks what the budget has
        left, in claim order, and a claim still failing after the rounds, or never asked, keeps its fault in
        ``checked``, which leaves it unresolved.

        :param asked: How many of the step's ``max_items_per_cell`` were spent before.
        :param written_as: The step the sink records the repairs under; None records ``step``.
        :return: How many are spent after.
        :raises ClaimGradingFailed: A truth round would ask more items than the step's budget has left, or a truth
            claim still fails after the rounds; or a repair reply was cut short.
        """
        failing = sorted(item for item, found in checked.items() if item[0] == step and found.fault is not None)
        for _round in range(self.repairs.rounds):
            room = self.repairs.max_items_per_cell - asked
            if step == "truth" and len(failing) > room:
                raise ClaimGradingFailed(
                    f"the claim verifier would ask {len(failing)} {step} claim(s) again with {asked} of the step's "
                    f"{self.repairs.max_items_per_cell} repairs spent: {_named(failing, checked)}",
                    loss="repair_budget_spent",
                )
            # A ground round asks what the budget holds: a claim the budget cannot reach costs that claim alone,
            # never the claims it can.
            asking = failing[: max(room, 0)]
            if not asking:
                break
            for item in asking:
                position = item[1]
                asked += 1
                before = checked[item]
                content, call = await self._complete(
                    role="repair",
                    system=self._repair_system(step),
                    user=_REPAIR_TEMPLATE.format(
                        evidence=before.shown.numbered(),
                        claim=_rendered_claim(position, cell),
                        answer=json.dumps(_answer_json(step, before.answer), ensure_ascii=False),
                        failure=before.fault,
                    ),
                    response_format=(
                        self.truth_repair_response_format if step == "truth" else self.ground_repair_response_format
                    ),
                    calls=calls,
                    ledger=ledger,
                    step=written_as or step,
                    reason=before.fault,
                )
                try:
                    answer = _read_repair(step, content)
                except ValueError as refused:
                    checked[item] = _Checked(
                        answer=before.answer,
                        call=before.call,
                        citations=before.citations,
                        fault=_FAULTS["correction"].format(failure=before.fault, why=_unreadable(refused)),
                        shown=before.shown,
                        reply=content,
                    )
                    continue
                checked[item] = self._check(answer, call, before.shown, reply=content)
            failing = [item for item in failing if checked[item].fault is not None]
        if failing and step == "truth":
            raise ClaimGradingFailed(
                f"the claim verifier could not repair {len(failing)} claim(s) in {self.repairs.rounds} round(s): "
                f"{_named(failing, checked)}",
                loss="repair_budget_spent",
            )
        return asked


def _over_ceiling(
    cell: tuple[ExtractedClaim, ...], checked: Mapping[tuple[_Step, int], _Checked]
) -> ClaimGradingFailed | None:
    """The ground step's loss when it left more of the cell's asserted specific world claims unresolved than the
    ceiling allows; else None.

    The ceiling is the larger of ``CLAIM_UNRESOLVED_SHARE`` of those claims and ``CLAIM_UNRESOLVED_FLOOR`` of them,
    over the grounded share's own population: a restatement counts as its original reads, as it does there.
    """
    specific = [
        position
        for position, claim in enumerate(cell)
        # prose-canary: allow — `scope` is the closed Literal world/session the extractor checked, not free text
        if claim.scope == "world" and claim.specific and not claim.hedged and not claim.attributed
    ]
    unresolved = [position for position in specific if checked[("ground", _original(position, cell))].fault is not None]
    if len(unresolved) <= max(Fraction(CLAIM_UNRESOLVED_FLOOR), len(specific) * CLAIM_UNRESOLVED_SHARE):
        return None
    named: list[tuple[_Step, int]] = sorted({("ground", _original(position, cell)) for position in unresolved})
    return ClaimGradingFailed(
        f"the ground step left {len(unresolved)} of the cell's {len(specific)} asserted specific claims unresolved, "
        f"more than the larger of {CLAIM_UNRESOLVED_SHARE} of them or {CLAIM_UNRESOLVED_FLOOR}: "
        f"{_named(named, checked)}",
        loss="unresolved_over_ceiling",
    )


def _original(position: int, cell: tuple[ExtractedClaim, ...]) -> int:
    """The claim whose answers stand for the claim at ``position``: itself, or the original it restates."""
    original = cell[position].restates
    return position if original is None else original


def _named(failing: Sequence[tuple[_Step, int]], checked: Mapping[tuple[_Step, int], _Checked]) -> str:
    return "; ".join(f"{step} claim {position}: {checked[(step, position)].fault}" for step, position in failing)


def _place(claim: ExtractedClaim) -> str:
    return "outside any unit" if claim.unit is None else f"in unit {claim.unit}"


def _rendered_claim(position: int, cell: tuple[ExtractedClaim, ...]) -> str:
    """One asked claim, with every restatement of it shown beside it."""
    claim = cell[position]
    lines = [_CLAIM_TEMPLATE.format(position=position, place=_place(claim), claim=claim.claim, excerpt=claim.excerpt)]
    lines += [
        _RESTATED_TEMPLATE.format(position=other, excerpt=again.excerpt)
        for other, again in enumerate(cell)
        if again.restates == position
    ]
    return "\n".join(lines)


def _rendered_claims(batch: tuple[int, ...], cell: tuple[ExtractedClaim, ...]) -> str:
    return "\n\n".join(_rendered_claim(position, cell) for position in batch)


def _answer_json(step: _Step, answer: _Answer) -> dict[str, Any]:
    """An answer as its step's reply shape gives it, to show a repair what it said."""
    if step == "truth":
        return answer.model_dump(mode="json")
    return {"citations": [cited.model_dump(mode="json", exclude={"stance"}) for cited in answer.citations]}


def _item_reply(step: _Step, answer: _Answer) -> str:
    """One claim's item of a batch or re-ask reply, as its step's reply shape gives it: what an unresolved claim
    stores as the grader's answer, since the reply it stood in answered every claim of the batch."""
    return json.dumps(_answer_json(step, answer), ensure_ascii=False)


def _read_batch(step: _Step, content: str, batch: tuple[int, ...]) -> dict[int, _Answer | str]:
    """One batch reply's answers, by claim position (:func:`_asked_answers`).

    :raises ValueError: The reply is not its step's shape, or answers none of the claims asked.
    """
    payload = extract_json(content)
    if step == "truth":
        answers = [
            (item.claim, _Answer(citations=item.citations, suspect=item.suspect))
            for item in _TruthBatch.model_validate(payload).claims
        ]
    else:
        answers = [
            (item.claim, _Answer(citations=[cited.as_cited() for cited in item.citations], suspect=False))
            for item in _GroundBatch.model_validate(payload).claims
        ]
    return _asked_answers(answers, batch)


def _read_reask(content: str, asked: tuple[int, ...]) -> dict[int, _Answer | str]:
    """The re-ask reply's answers, by claim position: each claim's citations, and no suspicion
    (:func:`_asked_answers`).

    :raises ValueError: The reply is not the re-ask's shape, or answers none of the claims asked.
    """
    answers = [
        (item.claim, _Answer(citations=item.citations, suspect=False))
        for item in _ReaskBatch.model_validate(extract_json(content)).claims
    ]
    return _asked_answers(answers, asked)


def _asked_answers(answers: Sequence[tuple[int, _Answer]], asked: tuple[int, ...]) -> dict[int, _Answer | str]:
    """Each claim ``asked``, and its answer, read by structure alone: an answer to a claim not asked is left out, and
    one given twice alike is one; a claim left unanswered, or answered twice differently, carries its failure in
    place of an answer, so it alone is asked again.

    :raises ValueError: The reply answers none of the claims asked, so it is asked again in full.
    """
    given: dict[int, list[_Answer]] = {}
    for position, answer in answers:
        if position in asked:
            given.setdefault(position, []).append(answer)
    if not given and asked:
        raise ValueError(_FAULTS["answers"].format(asked=list(asked)))
    read: dict[int, _Answer | str] = {}
    for position in asked:
        held = given.get(position, [])
        if not held:
            read[position] = _FAULTS["unanswered"]
        elif any(answer != held[0] for answer in held[1:]):
            read[position] = _FAULTS["answered_twice"]
        else:
            read[position] = held[0]
    return read


def _read_item(check: Callable[..., _Checked], step: _Step, item: _Answer | str, call: int, shown: _Shown) -> _Checked:
    """One claim's item of a reply, checked; or, for a claim the reply did not answer once, its failure, which asks
    it again alone, its answer citing nothing until then."""
    if isinstance(item, str):
        return _Checked(
            answer=_Answer(citations=[], suspect=False), call=call, citations=(), fault=item, shown=shown, reply=""
        )
    return check(item, call, shown, reply=_item_reply(step, item))


def _read_repair(step: _Step, content: str) -> _Answer:
    """One repair reply's answer.

    :raises ValueError: It is not its step's shape.
    """
    payload = extract_json(content)
    if step == "truth":
        repaired = _TruthRepaired.model_validate(payload)
        return _Answer(citations=repaired.citations, suspect=repaired.suspect)
    ground = _GroundRepaired.model_validate(payload)
    return _Answer(citations=[cited.as_cited() for cited in ground.citations], suspect=False)


def _words(text: str) -> tuple[str, ...]:
    """``text``'s words under the verbatim fold, in order."""
    return tuple(_WORD.findall(VERBATIM_FOLD.fold(text)[0]))


def _names_subject(claimed: tuple[str, ...], names: Iterable[tuple[str, ...]]) -> bool:
    """Whether a key entity names a claim's subject: one of its ``names`` (its name's and each alias's folded words)
    stands in the claim's folded words ``claimed`` as whole words, in order. A reading of names, never of reference
    (the re-ask rule, :data:`_REASK_RULE`)."""
    return any(
        name and any(claimed[at : at + len(name)] == name for at in range(len(claimed) - len(name) + 1))
        for name in names
    )


def _fact_line(entity: str, fact: ReferenceFact) -> str:
    return _FACT_LINE.format(entity=entity, claim=fact.claim)


def _cited_by_ids(cited: _Cited, shown: _Shown) -> tuple[ClaimCitation | None, str | None]:
    """A verify reply's citation checked (:func:`check_ids`) against the evidence shown for its claim.

    A key fact's citation is held to the rule a passage's is: its support reads supported before anything else, so it
    must name, in the fact's own text, the words that state the value it is cited for.

    :return: The stored citation, its texts the evidence's own, or the failure named.
    """
    checked, fault = check_ids(
        cited.ids,
        subject=cited.subject,
        value=cited.value,
        subject_id=cited.subject_id,
        linking=cited.linking,
        sentences=shown.sentences,
        text_of=shown.text_of,
    )
    if checked is None:
        return None, fault
    return (
        ClaimCitation(
            ref=checked.ref,
            stance=cited.stance,
            ids=checked.ids,
            text=checked.text,
            subject_id=checked.subject_id,
            subject_text=checked.subject_text,
            linking=checked.linking,
        ),
        None,
    )


@dataclass(frozen=True)
class CheckedIds:
    """A citation by ids that passed its checks: the evidence's own text, and where its words stand.

    :ivar ref: The piece of evidence its ids number.
    :ivar ids: Its ids, in order, each once.
    :ivar text: The text they hold, from the first id's start to the last id's end, the evidence's own.
    :ivar value: Where the words stating the value stand in :attr:`text`.
    :ivar subject: Where the words naming the subject stand in :attr:`text`; None where a subject id names it.
    :ivar subject_id: The title or earlier sentence that names the subject, where the reply gave one.
    :ivar subject_text: That sentence's own text; None with it.
    :ivar linking: The words of :attr:`text` the reply says refer to the subject, as it gave them; None with it.
    """

    ref: str
    ids: tuple[str, ...]
    text: str
    value: TextSpan
    subject: TextSpan | None = None
    subject_id: str | None = None
    subject_text: str | None = None
    linking: str | None = None


def check_ids(
    ids: Sequence[str],
    *,
    subject: str | None,
    value: str | None,
    subject_id: str | None = None,
    linking: str | None = None,
    sentences: Mapping[str, Sentence],
    text_of: Callable[[str], str],
) -> tuple[CheckedIds | None, str | None]:
    """Check one citation by ids, the rule every claim's citation follows (a passage's, a key fact's, a web
    window's). Code checks structure and the presence of words, never what they mean: the ids name one sentence, or
    two that follow each other, of one piece of evidence among ``sentences``, never its title; the value words stand
    in the text they hold; and the subject words stand there too, or, where ``subject_id`` names the title or an
    earlier sentence of the same piece, stand in that sentence, with ``linking`` standing in the cited text. An id
    named twice is named once.

    :param ids: The ids the model named.
    :param subject: The words it says name the claim's subject.
    :param value: The words it says state the value.
    :param subject_id: The id of the title or earlier sentence it says names the subject; None where the cited
        sentences name it.
    :param linking: The words of the cited sentences it says refer to the subject named at ``subject_id``.
    :param sentences: Every sentence and title shown for this claim, by id (:func:`number_sentences`).
    :param text_of: The text a ref shows, which its sentences' offsets index.
    :return: The checked citation, or the failure named, as a repair tells it.
    """
    named_ids = list(dict.fromkeys(found.strip() for found in ids))
    named = ", ".join(named_ids)
    if not named_ids:
        return None, _FAULTS["no_ids"]
    if len(named_ids) > CLAIM_CITATION_IDS:
        return None, _FAULTS["too_many_ids"].format(count=len(named_ids), ids=named)
    if unknown := next((found for found in named_ids if found not in sentences), None):
        return None, _FAULTS["unknown_id"].format(id=unknown)
    if title := next((found for found in named_ids if sentences[found].index == 0), None):
        return None, _FAULTS["title_value"].format(id=title)
    located = sorted((sentences[found] for found in named_ids), key=lambda found: (found.ref, found.index))
    first, last = located[0], located[-1]
    if first.ref != last.ref or last.index - first.index != len(located) - 1:
        return None, _FAULTS["not_adjacent"].format(ids=named)
    text = text_of(first.ref)[first.start : last.end]
    where = _words_in("value", value, text, named)
    if isinstance(where, str):
        return None, where
    cited = CheckedIds(
        ref=first.ref, ids=tuple(f"{found.ref}.{found.index}" for found in located), text=text, value=where
    )
    if subject_id is None or not subject_id.strip():
        found = _words_in("subject", subject, text, named)
        return (None, found) if isinstance(found, str) else (replace(cited, subject=found), None)
    return _subject_by_reference(cited, subject, subject_id.strip(), linking, sentences, first.index)


def _subject_by_reference(
    cited: CheckedIds,
    subject: str | None,
    subject_id: str,
    linking: str | None,
    sentences: Mapping[str, Sentence],
    first: int,
) -> tuple[CheckedIds | None, str | None]:
    """A citation whose subject a subject id names, checked: the id is shown, and is the title or an earlier sentence
    of the cited piece; the subject words stand in it; the linking words stand in the cited text. Where the words
    refer, and to what, is the grader's to say and never code's: the one place another source of a subject would be
    read."""
    named = ", ".join(cited.ids)
    held = sentences.get(subject_id)
    if held is None:
        return None, _FAULTS["subject_unknown"].format(id=subject_id)
    if held.ref != cited.ref or held.index >= first:
        return None, _FAULTS["subject_not_before"].format(id=subject_id, ids=named)
    found = _words_in("subject", subject, held.text, subject_id)
    if isinstance(found, str):
        return None, found
    if linking is None or not linking.strip():
        return None, _FAULTS["no_linking"].format(ids=named)
    link = _words_in("linking words", linking, cited.text, named)
    if isinstance(link, str):
        return None, link
    return replace(cited, subject_id=subject_id, subject_text=held.text, linking=linking), None


def _words_in(what: str, words: str | None, text: str, ids: str) -> TextSpan | str:
    """Where ``words`` stand in ``text`` under the verbatim fold, or the failure named: none given, or not there."""
    if words is None or not words.strip():
        return _FAULTS["no_words"].format(ids=ids, what=what)
    found = verbatim_span(words, text)
    if found is None:
        return _FAULTS["words_outside"].format(
            what=what,
            words=json.dumps(words, ensure_ascii=False),
            ids=ids,
            text=json.dumps(text, ensure_ascii=False),
        )
    return TextSpan(start=found[0], end=found[1])


def number_sentences(texts: Mapping[str, str], titles: Mapping[str, str] | None = None) -> Mapping[str, Sentence]:
    """Every sentence or row of each ref's text, by its id (``<ref>.<n>`` from 1), and each ref's title, where it has
    one, as ``<ref>.0``: as :func:`numbered_text` shows them.

    :param texts: Each ref's text, in the order shown.
    :param titles: Each ref's title, for the refs shown with one.
    :return: The sentences and titles, by id.
    """
    found: dict[str, Sentence] = {}
    for ref, text in texts.items():
        if title := _title_line((titles or {}).get(ref, "")):
            found[f"{ref}.0"] = Sentence(ref=ref, index=0, start=0, end=0, text=title)
        for index, (start, end) in enumerate(_sentences(text), start=1):
            found[f"{ref}.{index}"] = Sentence(ref=ref, index=index, start=start, end=end, text=text[start:end])
    return MappingProxyType(found)


def _title_line(title: str) -> str:
    """A title as its line shows it: its whitespace runs as one space, its ends' left out."""
    return " ".join(title.split())


def ids_check_definition() -> dict[str, Any]:
    """Everything :func:`check_ids` holds a citation to, for an identity that reads it: the citation rule, the
    failures it names, the sentence-break rule, the line an id is shown on and the verbatim fold's identity."""
    return {
        "citation": [_CITATION_RULE, CLAIM_CITATION_IDS, _SENTENCE_LINE],
        "faults": dict(_FAULTS),
        "sentence_break": _sentence_break_definition(),
        "fold": VERBATIM_FOLD.identity,
    }


def _sentence_ends(text: str) -> Iterator[tuple[int, int]]:
    """Each place ``text`` may end a sentence, as ``(at, after)``: a line break, ``at`` its own place and ``after``
    past it; or a sentence terminal at ``at``, ``after`` past the closing brackets and quotes after it, where
    whitespace or the end follows, or, for a wide terminal (``。``), anything but another terminal. Unicode's classes
    alone decide it."""
    at = 0
    while at < len(text):
        character = text[at]
        if character in _LINE_BREAKS:
            yield at, at + 1
        elif character in SENTENCE_TERMINALS:
            after = at + 1
            while after < len(text) and (
                unicodedata.category(text[after]) in _CLOSING_CATEGORIES or text[after] in QUOTATION_MARKS
            ):
                after += 1
            wide = unicodedata.east_asian_width(character) in ("W", "F")
            if after == len(text) or text[after].isspace() or (wide and text[after] not in SENTENCE_TERMINALS):
                yield at, after
            at = after
            continue
        at += 1


def _sentences(text: str) -> tuple[tuple[int, int], ...]:
    """Each sentence or row of ``text`` by its offsets, its ends' whitespace left out, in order; a blank one has
    none."""
    spans: list[tuple[int, int]] = []
    start = 0

    def close(end: int) -> None:
        piece = text[start:end]
        if piece.strip():
            spans.append((start + len(piece) - len(piece.lstrip()), end - (len(piece) - len(piece.rstrip()))))

    for at, after in _sentence_ends(text):
        if text[at] in _LINE_BREAKS:
            close(at)
        elif text[at] in _ABBREVIATING and _ends_no_sentence(text, at, after):
            continue
        else:
            close(after)
        start = after
    close(len(text))
    return tuple(spans)


def numbered_text(ref: str, text: str, *, title: str | None = None) -> str:
    """``text`` as a call is shown it: its title first, where it has one, under the ``.0`` id, then each sentence or
    row on its own line, under its id."""
    lines = [_SENTENCE_LINE.format(id=f"{ref}.0", text=line)] if title and (line := _title_line(title)) else []
    lines += [
        _SENTENCE_LINE.format(id=f"{ref}.{index}", text=text[start:end])
        for index, (start, end) in enumerate(_sentences(text), start=1)
    ]
    return "\n".join(lines)


def _ends_no_sentence(text: str, at: int, after: int) -> bool:
    """Whether the mark at ``text[at]``, its closing quotes and brackets running to ``after``, ends no sentence.

    A ``!`` ends none when spaces and then ``(`` or a lower-case letter follow ("Wax Trax! (Chicago)", "Wax Trax! in
    the early 1980s"); a ``?`` ends none when spaces and then a lower-case letter follow. A full stop ends none when it
    marks an abbreviation: it follows initials or a dotted acronym ("J. R. R. Tolkien", "the U.S. capital"), or a
    capitalised token of at most :data:`_ABBREVIATION_LETTERS` letters before a capitalised word or a digit ("Dr.
    John", "St. Louis", "Vol. 2", "No. 5"), read past any closing quote or bracket ("(Dr.) John"). Case is read by
    :meth:`str.isupper` and :meth:`str.islower`, so any cased script takes the rule; the shapes themselves are those of
    English and the languages that abbreviate as it does. It accepts a real sentence end of the same shapes too: one
    that ends on a single letter, an acronym or a short capitalised word ("in May. The pamphlet ..."), an exclamation
    or a question before a lower-case word ("Stop! he said"), or an exclamation before a bracketed sentence ("Wow!
    (Her brother moved to York.)")."""
    following = _NEXT_WORD.match(text, after)
    if text[at] != ".":
        if following is None:
            return False
        word = following.group(1)
        return word.islower() or (text[at] == "!" and word == _INSIDE_AFTER_BANG)
    # Read from a little before the mark only: a whole text's sentences are split, and a search from its start at each
    # mark would take time in the square of its length. A token longer than the reach is no abbreviation either way.
    token = _TOKEN_BEFORE.search(text, max(0, at - _TOKEN_REACH), at)
    if token is None:
        return False
    word = token.group()
    if _INITIALS.fullmatch(word):
        return True
    if not (word.isalpha() and len(word) <= _ABBREVIATION_LETTERS and word[0].isupper() and word[1:].islower()):
        return False
    return following is not None and (following.group(1).isupper() or following.group(1).isdigit())


def _sentence_break_definition() -> list[Any]:
    """The sentence-break rule as an identity reads it: its revision in words, and the patterns and length it uses."""
    return [
        _SENTENCE_RULE,
        sorted(SENTENCE_TERMINALS),
        sorted(_LINE_BREAKS),
        sorted(_CLOSING_CATEGORIES),
        VERBATIM_FOLD.identity,
        _TOKEN_BEFORE.pattern,
        _INITIALS.pattern,
        _NEXT_WORD.pattern,
        _ABBREVIATION_LETTERS,
        _TOKEN_REACH,
        _INSIDE_AFTER_BANG,
    ]


def _index(shown: Mapping[_Step, _Shown]) -> tuple[EvidenceRef, ...]:
    """Every piece of evidence shown, once each: the key facts, then the passages in the order they were numbered."""
    refs: dict[str, EvidenceRef] = {}
    for step in _STEPS:
        if step not in shown:
            continue
        for ref, entity, fact in shown[step].facts:
            refs.setdefault(ref, EvidenceRef(ref=ref, provenance="case", entity=entity, fact=fact))
        for ref, passage in shown[step].passages:
            refs.setdefault(
                ref,
                EvidenceRef(
                    ref=ref,
                    provenance=passage.document.provenance,
                    document=passage.document.id,
                    span=TextSpan(start=passage.start, end=passage.end),
                ),
            )
    return tuple(sorted(refs.values(), key=lambda entry: (entry.ref[0] != "K", int(entry.ref[1:]))))


def _findings(
    cell: tuple[ExtractedClaim, ...], checked: Mapping[tuple[_Step, int], _Checked], *, grounded: bool
) -> tuple[ClaimFinding | None, ...]:
    """One finding per claim: a world original's own, a restatement its original's, a session claim None."""
    findings: list[ClaimFinding | None] = []
    for position, claim in enumerate(cell):
        # prose-canary: allow — `scope` is the closed Literal world/session the extractor checked, not free text
        if claim.scope != "world":
            findings.append(None)
            continue
        original = _original(position, cell)
        truth = checked[("truth", original)]
        ground = checked.get(("ground", original)) if grounded else None
        # An unresolved claim reads not grounded and keeps none of its citations: what it is graded on is that its
        # answer failed, which its failure and reply record, never the part of it that passed.
        unresolved = ground if ground is not None and ground.fault is not None else None
        ground_citations = () if ground is None or unresolved is not None else ground.citations
        findings.append(
            ClaimFinding(
                truth_citations=truth.citations,
                suspect=truth.answer.suspect,
                truth_call=truth.call,
                ground_citations=ground_citations,
                grounded=bool(ground_citations) if grounded else None,
                unresolved_failure=None if unresolved is None else unresolved.fault,
                unresolved_reply=None if unresolved is None else unresolved.reply,
            )
        )
    return tuple(findings)


__all__: list[str] = []
