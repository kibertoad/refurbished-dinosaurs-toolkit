# ADR 0059: a record beside the cue sheet says what the drive found in the first track's pregap

Status: accepted. Requested in #602, for dividebysandwich/rust-dos#5779.

## Context

Some protections read the first track's pregap, LBA -150 to -1. `bincue-split` keeps redumper's
`(Track 0).bin`, which exists only when the drive read data there. Without the file, a reader cannot
tell sectors the drive read as empty from sectors it could not read and sectors nobody asked for.
Emulators need the difference: some versions of SafeDisc need those reads to succeed, and others
crash on empty sectors made up for reads that should fail.

redumper's `.state`, `.scram` and `.log` hold the answer, in files of hundreds of megabytes that no
emulator opens.

## Decision

1. The `bincue-split` copy holds `<name>.pregap.json`, a small versioned file of ranges, each `data`,
   `empty`, `damaged`, `failed` or `notRead`. [The first track's pregap record](../pregap-record.md)
   documents it. `(Track 0).bin` stays as redumper writes it.
2. `empty` takes a whole data sector with its own address. Zeros without one are `notRead`, since some
   drives return zeros there without an error.
3. The record carries track 1's length, so a reader can tell one that another image left behind.
4. `backfill-pregap-read` adds the record to older rips from redumper's files. It is a command of its
   own, so the statuses and exit codes of `backfill-pregap` keep their meaning.

## Alternatives

Always writing `(Track 0).bin`, with an EDC that does not match in the sectors the drive could not
read, would have needed no new format. It was rejected: many drives cannot reach the first sectors of
the pregap, so nearly every copy would hold made-up sectors, and a wrong EDC would call them damaged
when nobody read them. Audio sectors have no EDC to say it with.
