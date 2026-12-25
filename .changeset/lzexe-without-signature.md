---
"@scientific-method/executable-reader": minor
---

`unpack` recognizes an LZEXE 0.91 file whose `LZ91` signature was overwritten, by the code of its
stub. It reports the same packer and writes the same bytes as for the file with its signature.
