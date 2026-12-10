# ADR 0054: the disc archiver times reads where Q gives other sectors' addresses

Status: accepted. Extends decision 2 of [ADR 0004](0004-personal-disc-archiving.md) with a second
exception besides [ADR 0051](0051-dpm-measurement.md)'s, and uses the subchannel file that
[ADR 0053](0053-subchannel-beside-the-split-copy.md) reads beside a cue sheet. Requested for
dividebysandwich/rust-dos#3764.

## Context

Some protections master runs of Q subchannel frames that copy the addresses of sectors
elsewhere on the disc, while the sectors' headers keep their own. Battle Isle: The Andosia War's
track 4, for example, repeats the Q of 1,079 and 2,158 sectors earlier for 1,346 sectors, and the
protection reads single sectors there in descending pairs and times each read. A drive seeks by
Q and confirms a data sector by its header, so it hunts when it finds Q addresses it does not
expect: on the pressed disc those reads are slow, and on a copy whose Q was generated from the
table of contents they are quick. The data the reads return is the same either way.

redumper keeps the Q of every sector in its `.subcode`, so an emulator can see where Q and the
sectors disagree. How long a real drive hunts there, whether it gives up with an error and how
that compares with a read where Q is in place cannot come from the dump: it has to be timed on a
real drive with the disc. Nothing else in the archive records it, and asking the owner to time
it by hand later means inserting the disc again.

## Decision

1. After a dump whose subchannel was read from the disc, the archiver scans its Q frames
   (`qseek.scan`). A zone is a stretch of one track where at least 16 Q frames with a good CRC
   give the address of a sector more than 10 away, none more than 16 sectors from the next. Fewer
   are a few marks. A drive that returns its subchannel out of step with its data leaves
   thousands of Qs of sectors at most 10 away (`OUT_OF_STEP_SECTORS`, as redumper's SecuROM list
   is counted), whatever the pressing holds, so those make no zone. The zone records the commonest differences between the Q address and the sector.
2. When the disc has a zone in a data track, `rip` times reads there with no option needed
   (`--qseek never` turns it off). It is one more exception to ADR 0004 decision 2: single-sector
   READ(10) commands with Force Unit Access, their data discarded, through the SCSI pass-through
   ADR 0051 added. Nothing is written to the disc, the speed is left as the drive sets it, and
   nothing in the copy comes from these reads.
3. The reads (`qseek.measure`): runs of the pattern the protection of #3764 reads (from a sector
   `E`, the sectors `E`, `E-2`, `E-4`, `E-6`, then `E-6` to `E-12`, then `E-5` to `E-11`, each
   descending by two), from six sectors spread over the zone, and single reads of the zone's
   first, middle and last readable sectors, each after a read of the first data track's first
   sector so the drive comes from far away. The same reads run in a control window of the zone's
   size (a shorter one when none is clear), in a data track, at least 1,000 sectors from the zone
   and from every other zone, where no Q gives another sector's address and at least three
   quarters of the sectors have their Q in place and are readable in the dump: the drive's time
   for the same pattern with Q in place. The pattern runs three times, the zone and the control
   taking turns to go first. Each read is timed alone, from sending the command to its
   completion, as the protection times it. The run starts and the single reads are chosen among
   the sectors the dump holds as readable data sectors, since sectors without a valid sync or
   user data of the track's mode fail in a drive; a read that fails is still timed and keeps
   its sense code. A few unrecorded reads come first, so the drive's spin-up is not timed.
4. At most the 8 largest zones are timed, of those where more than 12 sectors follow the
   track's INDEX 01, so a run fits. A measurement stops after 20 minutes and keeps what it
   timed. After 50 reads in a row fail it reads the first data sector. When that works, the
   drive still reads the disc and fails only there, so the rest of that window's reads are left
   out in every repeat and the others, such as the zone's control, go on; when it fails too,
   the measurement stops. Either way its `status` is `stopped`, since planned reads are missing. Zones in audio tracks, which READ(10) does not read, are
   listed untimed.
5. Storage: every read (its sector, the Q address the dump holds for it, its time and any error)
   and the record go into `archival/<name>.qseek.json` beside the dump, and the record into the
   manifest's `source.qSeek`. The copies do not carry it: no image format has a place for read
   times, and the file sits with the `.subcode` whose zones it times.
6. `disc-archiver qseek` times a disc dumped before, in any drive, after the same-disc check of
   `disc-archiver dpm` (ADR 0051 decision 7). `--at` adds runs from given sectors of a timed
   zone, such as the ones a protection is seen to read, and refuses a sector no run of a timed
   zone can start at. A measurement stopped early does not replace one that was not.

## Consequences

- An owner who rips a disc with such a zone gets its read times without knowing the protection
  needs them, and without inserting the disc again later.
- An emulator can model a drive's hunting from the times of the zone against its control. The
  times are one drive's; a second drive's come from running `disc-archiver qseek` there.
- A rip of such a disc takes some minutes longer: about 160 reads a zone and repeat, each up to
  a turn and the hunting, and longer where reads fail.
- The measurement has been tested against a simulated drive only. Whether a real drive's hunting
  shows as this design expects is unknown until the owner runs it.
- Linux and macOS get no Q timing until a drive layer exists there, as for DPM.
