# ADR 0058: recordings of one program keep their own generated code

Status: accepted. Lets the lift checker combine several recordings of one program.

## Context

One input script seldom reaches all of a program. A route that talks to people and a route that
fights need a recording each, and the lift checker kept one recording per inventory file, so a new
one deleted the last one's cases.

Spice86 generates C# only for the code that a run executed. Two recordings that take different
branches of a function therefore give two different methods for it.

## Decision

1. A config can have a `recording` name. Each name has its own cases, generated code and reports, and
   `record` and `check` handle one recording at a time.
2. `inventory` takes the config of each recording and combines their reports. The configs a
   restoration keeps say which recordings count. Reports of other recordings are named and left out.
3. A case that the harness could not run, or that disagrees, counts from every recording. A function is `verified`
   only when the code of one recording was checked on every branch outcome, since branches that two
   recordings reached were checked in two different methods.
4. All combined recordings must come from the same generator, checker and harness.

## Consequences

- The combined report shows the branches that no recording reached, which is where the next one helps.
- A function whose branches need two recordings stays `lifted`, also once the comparison has no gaps.
  Spice86 can load the control flow of an earlier run at the start of the next, and would then generate
  one method for both. The result would depend on the order of the recordings, and the earlier cases
  would have to be checked again. That is a later decision, when `verified` is within reach.
