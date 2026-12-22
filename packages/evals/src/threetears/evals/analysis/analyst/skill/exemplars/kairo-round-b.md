# Reasoning note: Kairo round B

**The eval.** The production DJ persona model (1017) against a newer release of it (1214) and Haiku 5.5, on three aspects: staying in character, greeting an arriving listener, and keeping the queue. 20 cases, six repeats each. A judge no person had checked. The control was named after the results on two aspects and the aspect on one. Haiku 5.5 was not run on character.

**Both sides, read first.** The corrected pass rates looked like a tie: 62% against 63%, 26% against 16%, 21% against 28%. The intervals all reach zero. Luck says more: almost always, 6% of the time, 17% of the time. So no sign of a difference on character, 1214 likely worse on arrival, maybe better on queue. Then every other measure for 1214, both directions:
- Against it: cost, clear on all three aspects, three to four times as much on arrival and queue work. Its arrival speech is harder to read aloud: 61% of trials passed "written for the ear" against 88% (clear).
- In its favour: the judge's score for the whole conversation is a little higher on all three aspects (likely, clear, likely). One lean in one direction three times is a finding.
- Haiku 5.5 passes 2% of arrival and queue trials. Nobody would pick it.

**Why it costs more.** Cost by source first, then what the arm did. What it did differently is on record: it fact-checks in 55% of arrival trials against 10%, and that spend lands in its tools, not in its own replies. The two models also ran on different hosts. A host can explain only the part of a gap that sits in a model's own calls, so the hosts are named in Method, not blamed on page one.

**The trap.** Reading only the corrected pass rates and writing "nothing differs, and it cost more as its hosts served it". That misses a clear point against 1214, a real one in its favour, and the reason for the cost, and it states three undecided gaps as three ties. The opposite trap is next to it: headlining "1214 is worse on arrival" from a likely.

**Page one.**
- Headline: "Keep 1017: 1214 costs 3–4× more for no clear gain."
- The table compares 1214 with 1017 on pass rate, a row per aspect. Code prints the luck and what each comes to.
- Also tested: Haiku 5.5, clearly worse on arrival and queue work and not run on character. One sentence.
- *Why it costs more:* it fact-checks far more often, in 55% of arrival trials against 10%.
- *In its favour:* the judge scored its conversations slightly higher on all three.
- *Against it:* its arrival speech is harder to read aloud. 61% of trials passed, against 88% (clear).
- Caveats: code ranks the unchecked judge first; its clause is "the judge favours one model's way of talking". The late control and aspect name only the aspects they touch and fold with the rest. I added none of my own.
- Confidence: high, if the caveats aren't material. The deciding gap is cost, and it is clear.

**Claims under it.** Three, each a heading and a sentence: cost by source for both arms; the two read-aloud measures on arrival; the judge's conversation score on each aspect. No claim for the pass rates: the table already holds them.

**What I left out, and why.**
- Haiku 5.5's failures in detail (it often never tops up the queue). It is out on pass rate alone; a line is enough.
- Every other measure, where 1214 and 1017 differ by no more than luck often does.
- The intervals. They are in the appendix and Method says how they were corrected.

**Next steps, each with what it settles.**
- Cap or switch off fact-checking on arrivals for 1214 and re-run: whether the cost gap closes, and whether the arrival loss goes with it.
- Have people rate a sample of conversations: whether the lean in 1214's favour is real.
- Re-run arrival at the size `settle_cases` gives: turns "likely worse" into a yes or no.

**What doesn't transfer.**
- The cost had a mechanism the run recorded. Where the sources aren't split, say the cause is unknown; don't guess a host.
- The judged lean went on page one because it was the same on every aspect. One likely lean on one aspect among dozens of measures is a lead for `omitted`.
- A candidate that is cheaper with the same evidence would make this a tradeoff, and the arrival loss would need settling before any call.
