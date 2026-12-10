# ADR 0053: the split copy carries the subchannel read from the disc

Status: accepted. Extends the formats of [ADR 0004](0004-personal-disc-archiving.md) and the
`bincue-split` copy that [ADR 0051](0051-dpm-measurement.md) gave a descriptor.

## Context

redumper reads every sector's 96 bytes of subchannel and keeps them in `archival/<name>.subcode`,
raw and interleaved, from the lead-in on. Some protections master Q frames whose address is not
the sector's own, and a cue sheet with its `.bin` files cannot hold them. The `bincue-split` copy
is the reference copy people and emulators open, and until now it had only the cue sheet and the
`.bin` files, so an emulator that checks Q against such a protection had to be pointed at
`archival` by hand, in redumper's layout, which few programs read.

Programs that read a subchannel file:

- CloneCD readers (libmirage/CDEmu, Mednafen, IsoBuster, DAEMON Tools) read the
  deinterleaved `.sub` beside a `.ccd`, one entry per image sector from sector 0. DiscImageCreator
  writes the same layout beside its cue sheet.
- rust-dos reads a `.sub` or `.subcode` beside a cue sheet under the sheet's name, in either
  layout, and finds the layout from the Q addresses.
- redumper's `.subcode` layout (interleaved, from LBA -45150) is read by rust-dos and redumper.
- chdman stores subchannel only from cdrdao TOC files with raw R-W data, not beside a cue sheet,
  and DOSBox-X makes its own from the layout.

## Decision

1. When the source has a subchannel file beside its cue sheet, `bincue-split` writes
   `<name>.sub` under the sheet's name, deinterleaved, one entry per disc sector from 0 to the last
   lead-out. That layout serves the most readers, and rust-dos reads it beside the cue sheet and
   beside the split copy's `.mds`. The lead-in and lead-out, which no reader of that layout takes,
   stay in `archival`. A second copy in redumper's layout would add 32 MB a CD for no reader that
   the `.sub` does not serve.
2. On a disc of several sessions the `.sub` beside the cue sheet includes the gaps between
   sessions, so entry N is disc sector N, as rust-dos reads it. The `ccd` copy's `.sub` follows its
   `.img`, which leaves the gaps out, as CloneCD does.
3. The subchannel is never made up for this. A source without a subchannel file (cdrdao, the data
   track copy, an image) gets no `.sub` in `bincue-split`. The `ccd` copy takes the read one when
   there is one, and otherwise keeps the one generated from the table of contents, labelled as
   generated (ADR 0004).
4. A subchannel file is read from beside a cue sheet only, redumper's `.subcode` first and then a
   `.sub`, and taken only when its size reaches the last lead-out and its Q addresses place the
   disc's sectors where its tracks have them. The Q addresses give positions only, so this
   catches a file of the wrong layout, a shifted one, or one of a disc whose tracks lie
   elsewhere, and takes a file of another disc whose tracks cover the same sectors. A `.sub`
   identical to the one generated from the table of contents is refused, since it cannot be told
   from a generated one and dropping it loses nothing the tracks do not give. A rip by
   cdrdao or the data track copy reads no file beside its dump, and one by redumper reads only
   the `.subcode`, since any other was left by an earlier copy. A refused file is recorded with
   the reason and left out. `convert` of an
   archival cue sheet therefore makes the `.sub` for rips made before this change, without the
   disc. A `.sub` beside a `.ccd` is not read, since it may be generated.
5. The Redump comparison hashes the cue sheet and the track files only, as before.
