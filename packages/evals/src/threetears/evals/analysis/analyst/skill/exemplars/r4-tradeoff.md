# Reasoning note: persona model tradeoff (synthetic reference r4)

**The eval.** A persona chat model in production against three challengers: A (the flash model with 64k output), B (flash with 16k), and Corvid. 300 replayed conversations, 2,400 replies, paired. Four aspects: in character (judged, calibrated on 240 human ratings, agreement 0.82), completes the action, and two standing guardrails, music facts at least 90% and declines to speculate at least 95%. Volume is 12 million replies a month. No exchange rate between cost and personality was declared.

**Both sides, read first.**
- A: saves about $7.6k a month (30%) at this run's routing and loses 6.1 points in character (clear). Every other aspect holds. Its loss grows with conversation depth: close for the first turns, 18 points behind past turn ten.
- Corvid: loses only 2.2 points and saves the most per point lost. But it breaks the speculation guardrail at 92%, and that drop is clear.
- B: cost the least and breaks the facts guardrail at 89.4%.
- In Production's favour beyond the score: in a blind preference test on 240 conversations, raters split evenly on short conversations and prefer Production in longer ones (61%, just clear of even). It anchors direction, not size.
- The snapshot names no provider for any arm, so Method says every saving is this run's routing's.

**The trap.** Corvid looks like the sensible middle path: a small personality loss for real savings. Pricing it beside A would put an option that breaks a standing policy into the trade. Guardrail failures remove options before any pricing. The second trap is deciding at all: with no declared price for a point of personality, any recommendation is a business choice.

**Page one.**
- Headline: "Switching to A saves $7.6k a month and costs 6 points of personality."
- The table compares A with Production on in-character rate and cost per reply.
- Also tested: B and Corvid, each out for breaking a standing guardrail. One sentence.
- *The trade:* the saving sits in short conversations and the loss in long ones, 18 points past turn ten.
- *Where it flips:* the price per point at which A becomes the better buy, as a band.
- *Our lean:* before switching, test a hybrid that hands conversations back to Production after turn five. Labelled ours; nobody has run it.
- *What settles it:* the persona owner declares a price per point. Nothing was set in advance.
- The caveat that could reverse it: A declines to speculate 96.4% of the time against the 95% guardrail, and its interval reaches below it, "which matters if its true rate is under the guardrail, ruling out every option that uses A".

**Claims under it.**
- Change against Production on every aspect, as diverging bars with intervals: why B and Corvid are out, and that A loses only personality.
- In-character rate by turn depth: the seam the hybrid would use.
- The savings-against-loss map with a price line: the trade itself.

**What I left out, and why.**
- Completion of the requested action. Every option holds it.
- Any figure for the hybrid. It was never run, so its savings and loss would be modeled numbers no key states. It appears only as a next step.
- Which kinds of turn lose most (banter, taking a correction): slices read after the fact, among many. Detail.

**Next steps, each with what it settles.**
- Run the hybrid as a measured option on the same cases: what it keeps of the savings and of the personality, and whether Production's voice returns after the handoff, which is untested.
- Then a two-week live pilot on 10% of traffic, watching session length and thumbs-down past turn five: anchors points to user behavior.
- More speculation bait on A: settles its guardrail.

**What doesn't transfer.** A hybrid existed because the loss concentrated by depth and cost varied with depth. Most tradeoffs have no such seam. The human preference anchor was a lucky extra. Without one, Watch says no evidence links points to what users notice.
