# ADR 0057: fixes that Ghidra has not released are applied to a copy of a release

Status: accepted. Adds the `ghidra-patch` command to the engine.

## Context

Ghidra 12.2 reads `CS:` operands of real-mode programs from the wrong segment. The fix,
[ghidra#9703](https://github.com/NationalSecurityAgency/ghidra/pull/9703), is not merged. Until now
each restoration of a DOS game applied it by hand.

A fork of Ghidra would need its own builds and downloads, and a merge for every Ghidra release, to
carry a change to two language files and one class. Another analyser would have to replace the
Ghidra scripts and the inventory export that the restorations use.

## Decision

1. The engine carries the fix as a diff, and `ghidra-patch` applies it to a copy of an unchanged
   release. The toolkit ships no Ghidra binaries or source files. The diff quotes lines of Ghidra,
   which is under the Apache License 2.0.
2. A patch belongs to one release. The command checks the hash of each file it changes and applies
   each hunk only at the line it names. A new Ghidra release gets a new patch, or none once it has
   the fix.
3. The copy is compiled with the release's own SLEIGH compiler and the JDK that Ghidra needs. The
   class goes in `Ghidra/patch`, which Ghidra provides for this.
4. The command checks the copy on a synthetic program that the stock release gets wrong. The program
   has a read that depends on the languages and one that depends on the class, so a copy that has only
   one of the two fails. A copy that fails the check is deleted.
5. The printed label names the patch, and an inventory's snapshot identifier starts with it.

## Consequences

- Restorations that use the command get the same analyser from the same release.
- A change that needs more of Ghidra rebuilt than languages and classes in `Ghidra/patch` does not
  fit. Classes of Ghidra's Utility module cannot be replaced there. Such a change, or many patches
  at once, is the reason to reconsider a fork.
