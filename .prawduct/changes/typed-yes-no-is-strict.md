---
schema: 1
type: fix
scope: typed-yes-no-is-strict
date: 2027-01-02
title: A typed refusal or condition no longer approves
---
`read_yes_no` said yes to any reply with a yes-word and no no-word, so "don't run it", "not yes" and "yes, but only if the
tests pass" approved. A reply is now read only when every word is a yes-word or a no-word, or politeness beside one. Anything
else is unclear: nothing changes, and the person is asked again.

## Consumer note
A reply that says more than yes or no ("no, use the other file") is now unclear, where it was a no. Pass `value` when your
application has decided what the words mean.
