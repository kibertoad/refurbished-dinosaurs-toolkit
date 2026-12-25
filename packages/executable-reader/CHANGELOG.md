# @scientific-method/executable-reader

## 4.4.0

### Minor Changes

- 499549b: `unpack` recognizes an LZEXE 0.91 file whose `LZ91` signature was overwritten, by the code of its
  stub. It reports the same packer and writes the same bytes as for the file with its signature.

## 4.3.0

### Minor Changes

- 37914f2: `run` gives the engine 600 seconds for `scan-index`, whose first build decodes every declared offset, and keeps 120 seconds for every other command. A run past the limit now fails with a message naming the limit and the command. The limits are exported as `ENGINE_TIMEOUT_SECONDS` and `SCAN_INDEX_TIMEOUT_SECONDS`.

## 4.2.0

### Minor Changes

- db713a0: `imports` reads NE (16-bit Windows) executables with `sourceKind: "ne"`, as STATUS-44 of the documentation standard describes. It lists the import at every site an import's relocation record covers, walking the chain of each record whose additive flag is clear to `FFFF`, with segment, offset, source type, record, module and ordinal or name, and lists internal references and operating-system fixups apart. Iterated segments are expanded first. A chain that reaches `chainCap` sites without `FFFF` is listed as cut short, and a site outside the segment's data, a site that overlaps one already reached and a link onto another record's offset are listed as errors with the sites past them unknown. `expectedCounts` rejects the report when a segment's record or site count differs, `exporters` (hash-checked copies of the exporting modules) and `outsideTables` put names to ordinals with the table each came from, and a positive control site that maps to any other import rejects the report. The library exports `neImportReport` from `@scientific-method/executable-reader/ne-imports`. Other commands refuse `ne`, and the message `prepare` gives for an unsupported `sourceKind` now names it.

## 4.1.0

### Minor Changes

- 03171b2: `bodies` now lays out a file whose resident FBOV descriptor spans overlap, where it used to fail the
  whole report. Bytes that two or more resident spans hold are a new `overlapping-spans` layout run
  whose `descriptors` lists every descriptor holding them, so no such byte is given to one segment.
  An entry or body part in such a run carries the same `descriptors`, and `regions` totals those bytes
  per set of descriptors. A body part in resident spans is inside its entry's region when every
  descriptor whose span holds the entry also holds the part. An entry in an overlap run counts in the
  new `counts.entriesInOverlappingSpans` and not in `entriesOutsideCode`. The `descriptors` rows and
  the rest of the layout are reported as for any other file.

## 4.0.0

### Major Changes

- 2ec163f: `unpack` and the `unpack` export now decode PKLITE 1.20 to 2.01 executables, Professional builds included, besides 1.00 to 1.15. The reader matches the 1.50 intro, the ADD descramblers of 1.20 and later and the XOR descramblers of 1.50, the 2.01 and 1.20 small-model copiers, and the 1.20 small-model decompressors, and decodes streams with the 1.20 code tables, whose two-byte copies reach 511 bytes back, with their literal-0 code, and with the key some 1.20 stubs XOR each offset's low byte with. Behind an ADD descrambler the extra-compression relocation table gives its offsets high byte first. A stub part that matches nothing listed is still refused, naming the part and its offset; the betas, stubs patched by other tools and PKLITE COM files are not decoded.

  Breaking: `packed.pklite.scrambled` is replaced by `packed.pklite.descrambler`, which is `xor`, `add` or null; read `descrambler !== null` where `scrambled` was read. `packed.pklite` also gives `codeTables` (`1.00` or `1.20`, the exported `PkliteCodeTables` type), `offsetKey` and `pspSignature`, the `PK` or `pk` signature a stub writes into the program's PSP, which the unpacked program may check. Files an earlier release unpacked give the same bytes and `unpacked.xxh3` as before. The migration guide has the entry.

## 3.0.0

### Major Changes

- 3091168: `readMz` now keeps all four words of each FBOV descriptor: `Descriptor` gains `maxOffset` (word 2)
  and `minOffset` (word 6). The new `descriptorExtents(image)` gives the load-image span each
  descriptor's words declare, from `segment * 16 + minOffset` up to `segment * 16 + maxOffset`, with
  its status (`bytes`, `empty`, `inverted` or `outside-load-image`) and the span's loaded
  `segment:ip`. It refuses nothing, and the reader gives the flags no meaning beyond the overlay bit.

  `bodies` reads the load image of a file with an FBOV envelope through those spans. Each resident
  descriptor's span is `resident` with that descriptor, where `descriptor` used to be null, and
  load-image bytes no span holds are `zero-padding` or `undeclared` runs, where they used to be
  `resident`. A body part in another descriptor's span is outside its entry's region. A resident
  span that runs past the load image keeps its part in the load image, and two resident spans that
  overlap fail the report. The report gains
  `descriptors`, every descriptor's words, span and loaded address, which a config can take its code
  regions from, and `functions` may be left out or empty to get the layout and descriptors alone.
  Files without an envelope get the same layout as before.

## 2.10.1

### Patch Changes

- ebc4fba: A config file with a leading UTF-8 byte order mark, as Windows PowerShell 5.1 writes with `-Encoding utf8`, now reads the same as one without. A config starting with a UTF-16 or UTF-32 byte order mark, one starting with more than one UTF-8 byte order mark, or one whose bytes are not UTF-8, fails with an error naming the cause, where before these failed as a JSON syntax error and bytes that are not UTF-8 were replaced with U+FFFD. Non-ASCII text in a config, such as a source path in a folder with an accented name, now reaches the engine intact on Windows, once `scientific-method-engine` is the release from the same change, which reads the reader's pipe as UTF-8.

## 2.10.0

### Minor Changes

- b79e569: The `imports` report ends the import directory at the first descriptor whose Name or FirstThunk is zero, where the NT loader, Wine and ReactOS end it. A file whose last descriptor is followed by one with a stray time stamp or lookup table RVA, which some linkers and packers write, used to fail with `Import descriptor N has no DLL name or address table` and is now reported. The new `directoryEnd` field gives the descriptor the directory ended at and its nonzero fields. When any field is nonzero, `pastEnd` lists each later descriptor that is not all zero, up to an all-zero one, with its DLL name and nonzero fields, since a loader reading past the end would use them, and says where that read stopped. A descriptor in the zeros the loader fills past a section's raw data reads as zero. `exclusions` names the Windows 9x loader's directory end, which the report does not check.

## 2.9.0

### Minor Changes

- 47ccb42: `unpack` and the `unpack` export now decode PKLITE 1.00 to 1.15 executables, standard and extra compression, small and large model, and report them as `packer: "PKLITE"`. PKLITE keeps its facts in the stub's code, so the reader matches each part of the stub (intro, optional XOR descrambler, copier, decompressor, literal sequence, length table) against known byte sequences and reads the facts from their operands; a part that matches nothing listed is refused, naming the part and its offset. `packed.pklite` gives the version word at 0x1C as found, the intro, whether the stub was scrambled, extra compression, the large model and the footer offset. The unpacked file follows layout rule 1, with SS, SP, CS and IP from the footer. An uncompressed area in the stream is refused.

## 2.8.0

### Minor Changes

- a7d4555: `unpack` and the `unpack` export now decode EXEPACK executables, with 16-, 18- and 20-byte EXEPACK headers, and report them as `packer: "EXEPACK"`. The stream is decoded backwards and in place as the stub does, and `packed.leftInPlace` counts the bytes at the start of the load module that no command wrote. The relocation table is found after the "Packed file is corrupt" message that ends the stub and must end where the EXEPACK block ends; a stub with another message is refused. The unpacked file follows layout rule 1, with IP, CS, SP and SS from the EXEPACK header.

## 2.7.0

### Minor Changes

- 5ecde50: Add the `bodies` command and the `body-layout` module. Given function entries and body ranges as
  file offsets in an `mz` source, the report says where each body byte lies by the file's MZ and FBOV
  tables (load image, descriptor table, overlay stub, overlay code, fixup table, zero padding or
  undeclared bytes), places each entry on its own, keeps every fragment, and can compare a body with
  a candidate body found another way. It requires `formatControls` and decodes no instruction.
  A run of bytes no table declares is marked `trailing` when it lies past the FBOV payload, or past
  the load image of a file without an envelope.

  `readMz` now gives the FBOV envelope's header, payload end and descriptor table as
  `MzImage.envelope`. It refuses an FBOV whose overlay stubs overlap each other or the descriptor
  table, so every command that reads an `mz` source fails on such a file where it used to read the
  same bytes as two tables.

## 2.6.0

### Minor Changes

- 01678f5: Add the `unpack` command and the `unpack` export. `unpack` decodes an LZEXE 0.90 or 0.91 executable, without running its decompressor, and writes the unpacked MZ file by layout rule 1: the fixed header, the relocation table at 0x1C in the packed table's order with each offset normalized to 0..15, zeros to a multiple of 16 bytes, then the load module. It prints the `size`, `xxh3`, `format` and `tool` a build's `unpacked` item gives. Every read is bounded: the stream must end with its end mark before the decompressor's CS:0, copies before the start of the output, relocations outside the unpacked load module and a relocation listed twice fail, the packed file and the unpacked load module are capped at 1 MiB each, and each failure names the file offset. A later change to the layout rule is a major release.

  The MZ parser no longer reads the word at 0x3C as the offset of an NE, LE, LX or PE header when the relocation table covers 0x3C..0x3F. An MZ file with nine or more relocations at 0x1C, such as an unpacked file, was refused when its ninth entry happened to point at one of those signatures.

## 2.5.0

### Minor Changes

- 61af0be: Adds the `inventory-check` command, which runs in the engine and lists the resolved direct call targets a function inventory does not list as starts. `prepare` resolves a config's `inventory` path against the config file's directory, as it does `source`, and `ReportConfig` gains the `inventory` field. It needs a `scientific-method-engine` release that has the command.

## 2.4.0

### Minor Changes

- fe7130a: A PE section whose PointerToRawData is 0 now has no file bytes, whatever its SizeOfRawData says, in place of failing as overlapping the headers. `imports` and `table` read nothing from it, assume no loader fill (a `table` target in it is `uninitialized`), and list it in `rawIgnored` (`mapping.rawIgnored` in `table`). A nonzero PointerToRawData below SizeOfHeaders still fails. The new `IgnoredRawData` type describes a row.

## 2.3.1

### Patch Changes

- 3ba1ebf: List the engine's new `reach` command among the commands the reader runs.

## 2.3.0

### Minor Changes

- 0c09eec: Add the `table` command and the `table-contents` export. It reads the entries of one pointer table from the bytes of an `mz` or `pe32` source, gives each entry's raw pointer, relocation, mapped address and file range, and reads each string to a named terminator under a byte limit, continuing into the zeros the loader fills past a PE section's raw data. A null pointer (by a value and the test the query names), an empty string, a read with no terminator, a target in memory the build does not initialize and a target with no address (including a word a declared MZ relocation shows to be a segment) are separate results, and the last three are errors. An analyzer listing is compared with the bytes entry by entry, and a positive control at an entry other than the first rejects the report when it misses.

## 2.2.0

### Minor Changes

- 6004d04: Add the `imports` command and the `pe-imports` export (`importReport`). It reads a PE32 or PE32+ file's import directory and lists, for each import address table slot by address, the DLL and the name and hint or the ordinal that the import lookup table (or, for a descriptor without one, the stored import address table) puts there. A slot holding a bound address with no lookup table behind it gets no import. The query names at least one positive control slot, and a control that maps to anything else rejects the report. `sourceKind: "pe32+"` is new and is read only by `imports`.

## 2.1.0

### Minor Changes

- 66ddb92: `MAX_REPORT_MIB` is exported: the most engine output, in MiB, that `run` reads before it fails (32).

## 2.0.0

### Major Changes

- Speak prepared protocol 3, which adds `callModels[].preservesMemory` (explicit byte scopes a modeled
  service is assumed to leave unchanged). The reader now needs a scientific-method-engine release that
  speaks protocol 3, and a protocol 2 engine refuses it. Upgrade both packages together; see the
  migration guide.

## 1.0.0

### Major Changes

- ec208db: Prepared-config protocol 2: a query names its source by `xxh3`, the source's XXH3-128 hash as 32
  lower-case hex digits, as the documentation standard hashes every file. A config that still names
  `sha256` is refused. The reader refuses an engine that speaks protocol 1. `sourceXxh3(bytes)`
  computes the hash.

## 0.2.0

### Minor Changes

- eab782d: Verify delivery of ordered effect-path summaries through the prepared engine bridge.

## 0.1.0

### Minor Changes

- baedab9: First release: the source-reading half of the bounded evidence reporters, extracted from
  `tools/evidence` of the toolkit. Provides the `scientific-method` command, the
  `legacy-image` and `pointer-inventory` modules, and drives the `scientific-method-engine` Python
  package through the prepared-config protocol version 1.
