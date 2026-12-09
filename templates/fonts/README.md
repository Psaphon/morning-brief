# Fonts

`brief-serif-regular.woff2`, `brief-serif-semibold.woff2` and `brief-serif-italic.woff2`
are a Latin subset (Basic Latin, Latin-1, Latin Extended-A, general punctuation, euro,
arrows) of **Source Serif 4** 4.005 by Adobe, converted to WOFF2 with hinting removed.

Source Serif is licensed under the SIL Open Font License 1.1 (`OFL.txt`, unaltered) with
the Reserved Font Name "Source". A subset is a modified version, and the licence does not
let a modified version use a reserved name, so the subset is named **Brief Serif** (in
the files' name tables and in the page's CSS). The copyright, licence and trademark
entries of the original are kept.

Rebuild from the `source-serif-4.005_Desktop.zip` release with fontTools:
`pyftsubset` options `--flavor=woff2 --no-hinting --desubroutinize`, unicodes
`U+0000-017F,U+0131,U+0152-0153,U+02BB-02BC,U+02C6,U+02DA,U+02DC,U+0304,U+0308,U+0329,`
`U+2000-206F,U+20AC,U+2122,U+2190-2193,U+2212,U+2215,U+FEFF,U+FFFD`, then rename name IDs
1, 3, 4, 6, 16 and 17 to "Brief Serif".

The deploy script copies these files to `fonts/` beside the page, only when they changed.
