# ADR 0055: a better subchannel from rereads and from several dumps

Status: accepted. Extends [ADR 0053](0053-subchannel-beside-the-split-copy.md), whose copies carry
the subchannel read from the disc.

## Context

A drive misreads the Q channel of some sectors in every dump: their Q frames fail their CRC. Two
dumps of one pressed disc, made in the same drive with redumper b775, gave byte-identical `.scram`,
`.bin` and pregap files, while their `.subcode` files differed: each had a few dozen sectors whose Q
passed where the other's failed, and both failed in the same sectors otherwise, with the same
bytes, as a mark pressed on the disc reads. The copies took the subchannel of one dump only.

redumper's `refine` command with `--refine-subchannel` reads again every sector whose stored Q
fails its CRC, and every sector whose data is incomplete, up to `--retries` times, and keeps the
first entry it reads whose Q passes. It checks the CRC only, and has no mode that reads the
subchannel alone. Its disc command runs refine only when `--retries` is above 0, which would also
reread every data error, past the limit the archiver sets for those
([Data errors](../../packages/disc-archiver/README.md#data-errors)). Its split places the tracks'
indexes from the Q frames.

## Decision

1. `rip --refine-subchannel N` runs redumper's `refine --refine-subchannel --retries=N` after the
   disc command, then `split --overwrite`, so the cue sheet follows the corrected Q frames. It is
   skipped while data errors remain, since refine would read those sectors again too. The
   manifest records the run in `source.subchannelRefine`.
2. `convert --subchannel-from` merges the subchannel files of dumps made before, without the disc
   and without changing any dump. The `--input` dump is the base, and a sector keeps its entry
   unless its Q fails. A failing sector takes another dump's entry whose Q passes and gives the
   sector's own address. A Q that passes and gives another address, or none, is taken only when a
   second dump holds the same Q: a protection may master such frames, and one dump alone does not
   confirm one.
3. Two dumps whose Q frames both pass and differ in a sector refuse the merge. No rule says which
   one the disc holds, and picking one would hide that the dumps disagree.
4. The dumps must hold the same disc read alike: equal catalog number and tracks, and equal bytes
   in every track's sectors. Q frames only place sectors, so a subchannel file of another disc
   with the same track layout passes the checks of ADR 0053; equal sectors do not. Equal sectors
   cannot tell two pressings with the same data apart, but their Q frames then differ only where
   a protection mastered them, and point 3 refuses that. A disc whose sectors read differently
   each time cannot be merged; that is the price of a check that holds.
5. `source.subchannel` records a merge with `status` `merged`: the dumps, how many sectors came
   from each, the Q counts of each dump and of the merge, the sectors left failing because no
   second dump confirmed a frame, and the sectors that fail with the same bytes in every dump.
