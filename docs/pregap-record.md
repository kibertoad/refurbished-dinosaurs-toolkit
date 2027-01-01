# The first track's pregap record (`.pregap.json`)

Some copy protections read the sectors before sector 0, the first track's pregap at LBA -150 to -1,
so an emulator has to answer those reads. A cue sheet has no place for the sectors. A
`<name> (Track 0).bin` beside it holds them only when the drive read data there, and without that
file nothing says whether the sectors were empty, could not be read or were never asked for.
`<name>.pregap.json` says it.

`disc-archiver` writes the file into a `bincue-split` copy under the cue sheet's name: `My Game.cue`
has `My Game.pregap.json`. It holds no disc data. A Redump DAT does not list it.

## Format

UTF-8 JSON, version 1:

```json
{
  "format": "dinorefurb-first-track-pregap",
  "version": 1,
  "track1Sectors": 262144,
  "ranges": [
    {"first": -150, "last": -136, "read": "notRead"},
    {"first": -135, "last": -1, "read": "empty"}
  ]
}
```

| Key | Meaning |
|---|---|
| `format` | Always `dinorefurb-first-track-pregap`. |
| `version` | The format's version, an integer. |
| `track1Sectors` | The length of the image's track 1 in sectors, from its INDEX 01 to its end. In a split image whose track 1 starts at INDEX 01, this is the size of its file divided by 2,352. It ties the record to its image. |
| `ranges` | What reading each sector gave. `first` and `last` are LBAs, both included. The ranges are in LBA order and cover -150 to -1 without a gap. |

`read` is one of:

| `read` | The sectors were |
|---|---|
| `data` | read without an error, and hold data. On a data track the sector has its sync pattern, its own address and an EDC that fits, where its mode has one, and its user data is not all zero. On an audio track some sample is not zero. |
| `empty` | read without an error as whole data sectors: the sync pattern, the sector's own address, a mode, an EDC that fits where the mode has one, and user data that is all zero. |
| `damaged` | returned by the drive, but with errors it flagged, or as a data sector whose sync pattern, address, mode or EDC does not hold up. |
| `failed` | asked for, and not returned. |
| `notRead` | not known to have been read. This says nothing about the disc. |

`empty` never means raw bytes that are all zero. Some drives return zeros for these sectors without
an error, also on a disc that holds data there. Those sectors are `notRead`, and so is a sector partly
made of such zeros. A mode 2 sector has an EDC to check only when its two subheader copies are equal and
not zero. Another mode 2 sector that is not all zero counts as `data`. Audio sectors carry no
address or EDC, so silence cannot be told from such zeros, and an audio track has no `empty` sectors.

Most discs have some `notRead` sectors at the start, because many drives cannot read the first
sectors of the pregap and the dump starts where the drive can. A sector of which the dump asked for
only a part is `notRead` too.

## Reading it

- Look for the file under the cue sheet's name. Without it, nothing is known about the pregap.
- Ignore the file, and log that, when it is not valid JSON of this format, when its ranges do not cover
  LBA -150 to -1 in order, or when `track1Sectors` is not the length of the image's track 1. The
  last means it was left behind by another image.
- Ignore the file, and log that, when its `version` is not one you know. Every change that a
  version 1 reader would misread gets a new version.
- Treat a `read` value you do not know as `notRead`, and ignore keys you do not know.
- For `data` and `empty`, a read of the sector succeeds. The bytes of a `data` sector are in
  `<name> (Track 0).bin`, whose last sector is LBA -1. If that file is missing, the sector's
  contents are not known.
- For `damaged` and `failed`, a read of the sector fails. A `(Track 0).bin` can hold filler for them.
- For `notRead`, do what you would do without the file.

## Where the record comes from

The archiver works it out from the `.state`, `.scram` and `.log` files that redumper leaves in
`archival/`. `.state` has one byte per sample: 0 when no read returned the sample, 1 when the drive
flagged a C2 error, and 2 to 4 when it returned the sample without a reported error. The log gives the first LBA
the dump asked for, the drive's read offset and the disc's write offset. `failed` and `notRead` both
have state 0, and the first LBA tells them apart. When the dump was limited with `--lba-start` or
`--skip`, or was stopped, such sectors are all `notRead`.

No record is written when the log lacks those values, or when sector 0 of a data track is not where
they put it. Dumps by other programs have no record.
