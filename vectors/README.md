# The conformance vectors — what they are and how to read them

These files are the normative artifact: a fixture machine goes in, the answers atlas must give come out. They are what a
**port** is checked against (a reimplementation in another language passes atlas's vectors or it is not a port), and
what a change to the resolver is measured by. The reference implementation runs them in `tests/test_machine_vectors.py`
and `tests/test_platform_table_vectors.py`; the shape rules below are enforced independently by
`scripts/validate_vectors.py`, which is stdlib-only so a port author can run it without importing atlas.

The whole idea in one line: **the expected block is the canonical serialization of a real answer, asserted with exact
equality.** Nothing here is a description of an answer — it is the answer. The one cut is the platform translation,
asserted in its projection: the serialization with its citations and pinned versions removed (see below).

## Layout

```
vectors/<family>/*.json
```

Two families: `machines`, a whole machine as plain data with the answers atlas must give on it, and `platform-table`,
pairs in and the platform table's translation out (see _The platform-table family_ below). Every file carries a header
and its vectors:

| key           | meaning                                                                                               |
| ------------- | ----------------------------------------------------------------------------------------------------- |
| `family`      | must match the directory (`machines`, `platform-table`)                                               |
| `schema`      | the generation of the family's grammar — **5** for `machines` (see below), **1** for `platform-table` |
| `spec`        | which document this file's guarantees come from                                                       |
| `description` | what this file covers                                                                                 |
| `vectors`     | the vectors themselves                                                                                |

A vector is `{name, rationale?, input, expected}`. `name` is unique within its file; `rationale` is prose for the reader
and part of no contract. Two uniqueness rules matter more than they look:

- **names are unique per file** — a duplicate would make a failure impossible to place;
- **canonical inputs are unique across the whole family** — the same machine asked the same question twice, with two
  expectations, means one of them is never the answer and nothing says which.

### Why the schema number

Schema 5 asks more of a port than 4 did: a machine answers a core probe with the way it came back (`Machine.read_core`),
a fixture states that per core (`cores`), and the `core-unqueryable` caveat carries it as `reason`. A port built to 4
answers one unknown for every failure and states no reason, so the corpus is not the same promise — the number says so
once, instead of leaving it to be discovered one failing vector at a time. Schema 4 was the previous such step: a
machine answered two archive reads — the member list of a zip or an LhA, and the WHDLoad slave inside one — and a
fixture modeled both (`archives`, `whdload_slaves`). Schema 3 was the one before: `glob` began reporting how much of the
walk it could read, and a fixture could state a directory that exists and cannot be listed.

## `input` — a machine as plain data

`home` and `files` are required; everything else is optional.

```json
{
  "home": "/home/deck",
  "files": {
    "/home/deck/.config/retroarch/retroarch.cfg": "savefile_directory = \"/saves\"\n",
    "/saves/chmod-000.srm": { "status": "unreadable", "size": 8192 },
    "/bios/gba_bios.bin": { "md5": "a860e8c0…", "size": 16384 }
  },
  "dirs": ["/saves/empty"],
  "symlinks": { "/saves/link": "/elsewhere" },
  "cores": { "/cores/mgba_libretro.so": { "library_name": "mGBA" } },
  "unlistable": ["/saves/mode-000"],
  "inaccessible": ["/mnt/unplugged-card"]
}
```

**`files`** — one entry per file, keyed by absolute path. Three spellings, and each state has exactly one:

- **a string** — readable text content.
- **`{"status": "unreadable" | "invalid-text"}`**, optionally with `"size"` — a file that exists and yields that read
  outcome. The `size` belongs with it because the two come from different reads on a real machine: a chmod-000 file
  `stat`s fine and only its bytes fail.
- **`{"md5": …, "sha1": …, "git-blob": …, "size": …}`** — a binary blob: it exists, reads as `invalid-text`, and answers
  those values for `file_digest` / `file_size` (`git-blob` is git's object id of the file, which pins EmuDeck's launcher
  scripts and the files they source or execute). Any subset of the four, plus a **scoped** md5 or sha1 digest under
  `"<algorithm>:<bytes>"` (`"md5:524288"`): the digest of the file's first N bytes, which an emulator that hashes a
  fixed-length prefix asks for and which is a different fact from the file's own digest. It is needed only where the
  file is longer than the scope — inside it the read yields the whole file, so the bare algorithm answers both, and a
  scope at least the stated `size` is refused as one fact written twice. The scope is decimal, at least 1, with no
  leading zero.

**`dirs`** — directories that exist with nothing in them. Parents of every path named anywhere are directories already;
this list is how an _empty_ one is stated. A configured save root must be a directory: list it here, or put a file in
it.

**`symlinks`** — link path → target (absolute, or relative to the link's directory). A target that is in no other list
is a **dead** link, which is a state the corpus deliberately covers.

**`cores`** — `.so` path → what probing it answers: `{"library_name": …}`, optionally `library_version`,
`valid_extensions`, the booleans `block_extract` and `need_fullpath`, and `options`
(`{key: {"default": str|null, "values": [str, …]}}`). The distinction between a core with no `options` key and one whose
`options` is `{}` is load-bearing: the first says nothing was captured, the second is evidence that the core registers
none.

A probe has more ways to come back empty than a file read has, and each is its own word, because the caller acts
differently on each: `"unloadable"` (the loader refused the `.so`), `"unusable"` (it ran to an end of its own and named
no core), `"crashed"` (it died by signal before naming one), `"timed-out"` (it was killed at the timeout before naming
one), `"no-interpreter"` (nothing here could run a probe, so no process started) and `"not-started"` (the spawn itself
failed). `null` is `"unloadable"` spelled the way it always was, and it still means exactly that.

Two things are declared by not declaring. A `.so` with no entry here is the loader's refusal too — a fixture's files are
text and blobs, never a loadable library, so what a real loader answers for those bytes is what an undeclared path
answers. And a path with nothing at it, or one under a directory whose `stat` fails, is a binary nothing could be loaded
from (`binary-inaccessible`), which is why that word is refused as a state string: one machine would have two spellings
a resolver cannot tell apart. A declaration outranks what the rest of the tree says about its path, the way an
AppImage's entries do.

**`appimages`** — AppImage path (absolute) → what a read inside it answers, modeled at the seam rather than as bytes: an
object of entries, each a relative entry path → its text or `{"status": "unreadable" | "invalid-text"}`, or one
whole-image state — `"unreadable"`, `"not-appimage"` (the file is not an AppImage with a squashfs inside) or
`"capability-missing"` (the runtime lacks the codec the image is compressed with, which is the process's failure, not
the file's). A fixture never carries the image itself, so a vector stays independent of the codec and of the
interpreter's version. Absence is declared by not declaring: a path with no entry here is a missing AppImage, and an
entry its image does not list answers `entry-missing`.

**`appimage_stamps`** — AppImage path → entry path → the build stamp a search of that entry's bytes yields, or
`"no-stamp"` (nothing matches) / `"ambiguous"` (more than one place does, and the read refuses to pick between them).
The search pattern is the caller's and is never applied to a fixture: the declaration states what applying it yields. A
stamp describes an entry's bytes, so its path must be an AppImage `appimages` declares with entries, not a whole-image
state, and its entry one that image declares and not one declared `unreadable`, whose bytes never come back to be
searched; an entry declared `invalid-text` is searched like any other, because a binary is what a stamp is read out of.
A declared entry with no stamp here answers **no stamp**, so a vector that forgot the key cannot pass a build off as
stamped.

**`ps2_bios_headers`** — the path of a file `files` declares → what the core's own ROMDIR read of it yields:
`{"romver": …, "serial": …}`, the two strings the walk reads — `romver` exactly 14 characters, `serial` at most 15, each
character one byte (latin-1), and no NUL in `serial`, which a C string read from fifteen bytes cannot hold — from which
the reference builds the same header fields its reader builds; or `"unreadable"` / `"not-a-bios"` (the file was read and
fails the core's own test, which is a finding about the bytes, not a read failure). It is modeled at the seam for the
reason `appimages` is: the real read walks a table inside a whole BIOS image, which no fixture should carry. The file
must not be one declared `unreadable` — its bytes are what cannot be read, so a real read answers `unreadable` before
any test. A declared file with no entry here answers **missing**, which the firmware folder route states as
`firmware-unreadable`, a read that did not happen, so a vector that forgot the key cannot pass a file off as no BIOS.

**`ps3_files`** — the path of a file `files` declares → what RPCS3's boot reads of its bytes:
`{"magic": …, "iso": …, "category": …, "savestate": …}`, where `magic` is the file's first four bytes, one character per
byte (latin-1) and fewer for a shorter file — `.SFB` for a valid `PS3_DISC.SFB`, `SCE\u0000` for a SELF, `\u007fELF` for
an ELF, `\u0000PSF` for a PARAM.SFO; `iso` is `null`, or where the file holds `CD001` behind the first volume
descriptor's type byte, `{"regions": …, "watermark": …, "blocks": …}` — the region count the first sector states (an
unsigned 32-bit number), the 3k3y mark, `"encrypted"`, `"decrypted"` or `null`, and what the licence and executable
blocks inside the image say: `"clear"`, `"encrypted"`, `"none"` where no block was read to judge, or `null` (and
omitted) where the reading does not reach them — an image declaring one region, one whose region count is outside 1 to
127, or one whose ISO 9660 tree it does not follow; and `category` is what RPCS3's PARAM.SFO loader keeps for
`CATEGORY`, which only a file opening with the PARAM.SFO magic can state and only as one of the loader's own categories
— omitted or `""` where it keeps none, which is what RPCS3 reads from a file it refuses as a PARAM.SFO; and `savestate`
is `true` where the file's first eight bytes are `RPCS3SAV`, the bytes RPCS3 resumes an uncompressed `.SAVESTAT` by, and
only beside the magic `RPCS`. `iso`, `category` and `savestate` may be omitted. It is modeled at the seam for the reason
`ps2_bios_headers` is: the image header sits 32 KiB into a file no fixture should carry. The file must not be one
declared `unreadable`, and a declared file with no entry here answers **unreadable**, so a vector that forgot the key
cannot prove a boot nobody modeled; a path with no file at it — nothing, a directory, a dead link — answers missing, as
it does for RPCS3.

**`dolphin_discs`** — the path of a GameCube or Wii disc image `files` declares → what Dolphin reads of it through its
container: `{"container": …, "platform": …, "game_id": …, "revision": …, "region_code": …, "title_id": …}`, every field
stated, where `container` is the format the image opened as — `"plain"` (ISO, GCM, NKit), `"ciso"`, `"gcz"`, `"wbfs"`,
`"wia"` or `"rvz"`; `platform` is `"gc"` or `"wii"`, by the disc magic; `game_id` is the six bytes at disc offset 0, one
character per byte (latin-1), unfiltered; `revision` is the byte at 7; `region_code` is a GameCube disc's big-endian
`u32` at 0x458, or `null` for a Wii disc or a container that does not expose it (WIA, RVZ); and `title_id` is a Wii
disc's game partition ticket's title id as sixteen lowercase hex digits, or `null` for a GameCube disc or a container
that does not expose the partition. Or the one state `"not-a-disc"`: a file no container reader takes, or whose header
carries neither disc magic. It is modeled at the seam for the reason `ps3_files` is: the facts sit inside a disc image,
or behind a container's compression, that no fixture should carry. The file must not be one declared `unreadable`, and a
declared file with no entry here answers **unreadable**, so a vector that forgot the key cannot prove a disc nobody
modeled; a path with no file at it answers missing.

**`switch_packages`** — the path of a Switch package `files` declares (an NSP or NSZ) → the file names its PFS0 header
lists, in entry order (`["<rights id>.tik", "<nca id>.nca", …]`), or the one state `"not-a-package"`: a file whose front
is no PFS0 header the reader takes. Modeled at the seam for the reason `dolphin_discs` is; the file must not be one
declared `unreadable`, a declared file with no entry here answers **unreadable**, and a path with no file at it answers
missing.

**`eden_profiles`** — the path of an Eden `profiles.dat` `files` declares → the users it lists, in the order Eden counts
them: at most eight UUIDs, each thirty-two lowercase hex digits spelled the way `UUID::RawString` spells it (the bytes
in order) and not all zero, since a zero record lists nobody. Or the one state `"short"`: a file shorter than the
structure Eden reads, which Eden treats as no file. The same rules as `switch_packages` for a declared file with no
entry, an `unreadable` one and a missing one.

**`psp_discs`** — the path of a PSP disc image `files` declares → what PPSSPP reads of it to name the game:
`{"container": "iso", "disc_id": …}`, where `disc_id` is the `DISC_ID` string the image's `PSP_GAME/PARAM.SFO` states,
spelled as the disc spells it (atlas normalises it, it is not normalised here). Or one of two states:
`"format-not-read"`, a container PPSSPP opens and atlas does not read (a CSO, a PBP, a CHD), and `"not-a-disc"`, a plain
image with no `CD001` volume, no `PSP_GAME/PARAM.SFO` or no `DISC_ID` in it. The same rules as `switch_packages` for a
declared file with no entry, an `unreadable` one and a missing one.

**`psp_param_sfos`** — the path of a `PARAM.SFO` `files` declares, in a PSP savedata folder → the keys it holds once
PPSSPP's reader has kept its entries (`["CATEGORY", "SAVEDATA_FILE_LIST", "SAVEDATA_PARAMS", …]`, each named once), or
the one state `"not-an-sfo"`: a file that reader does not keep, or one past atlas's bound. The same rules as
`switch_packages` for a declared file with no entry, an `unreadable` one and a missing one.

**`n3ds_roms`** — the path of a 3DS image `files` declares → what Azahar reads of it to key the title's saves:
`{"container": "ncsd" | "ncch", "program_id": …, "extdata_id": …, "extdata_basis": …}`, where `program_id` is the
program's NCCH header id and `extdata_id` the id its extended header grants, each sixteen lowercase hex digits, and
`extdata_basis` says how that id was taken — `"exheader-id"` (the storage info's `ext_save_data_id`) or
`"extended-access-first"` (the first non-zero id extended savedata access lists); both are `null` where the image names
no extdata. Or one of three states: `"format-not-read"` (no `NCSD` or `NCCH` magic at `0x100` — a CIA, a Z3DS image, or
no 3DS image), `"encrypted"` (an NCCH Azahar refuses to load) and `"not-a-rom"` (the magic, and a structure that runs
short). The same rules as `switch_packages` for a declared file with no entry, an `unreadable` one and a missing one.

**`ps3_titles`** — the path of a PS3 game file `files` declares → the title id it states:
`{"source": "param-sfo" | "pkg" | "iso", "title_id": …}`, where `title_id` is spelled as the file spells it — `TITLE_ID`
in a `PARAM.SFO` (`param-sfo`) or in an ISO image's `PS3_GAME/PARAM.SFO` (`iso`), or the nine bytes at offset 55 of a
PSN package's header, the title part of its content id (`pkg`). Or one of three states: `"format-not-read"` (none of the
three forms, or a PSP or PS Vita package), `"executable"` (a SELF or ELF, whose id is the `PARAM.SFO` RPCS3 loads beside
its folder, declared on its own) and `"no-title-id"` (a file of one of the forms that names no id). A `pkg` may add what
its metadata states, which decides where RPCS3 installs it: `"content_type"` (an unsigned 32-bit integer, `0` where the
package has no content-type packet) and, beside it, `"install_dir"` (the folder an install-directory packet names);
without them the metadata was not read. The same rules as `switch_packages` for a declared file with no entry, an
`unreadable` one and a missing one.

**`wua_archives`** — the path of a Wii U archive (`.wua`) `files` declares → the title folders at its top level, as Cemu
lists them to pick the title a launch runs: `{"title_folders": [...]}`, each a folder name Cemu reads as a title —
sixteen hex digits, `_v`, and a decimal version below 65536 with no leading zero (`0005000010101c00_v32`) — in the
archive's order; a folder Cemu does not read as a title is no fact and is left out. Or one of two states:
`"format-not-read"` (no ZArchive footer at the end — a disc image, a truncated archive, or no archive) and
`"not-an-archive"` (a footer whose structure Cemu's reader refuses). The same rules as `switch_packages` for a declared
file with no entry, an `unreadable` one and a missing one.

**`ps2_discs`** — the path of a PS2 disc image `files` declares → the boot line PCSX2 names it by:
`{"disc_type": "ps2" | "ps1", "boot": …}`, where `boot` is the value of the `SYSTEM.CNF` line as the disc writes it —
`BOOT2` for `ps2` (`cdrom0:\SLUS_201.52;1`), `BOOT` for `ps1` — which the resolver spells as a serial the way
`ExecutablePathToSerial` does. Or one of two states: `"format-not-read"` (a CHD, CSO, ZSO or gzipped image, which PCSX2
opens through a container reader) and `"not-a-disc"` (a flat image with no layout PCSX2 detects, no primary volume
descriptor, no `SYSTEM.CNF` or no boot line). A path whose suffix is not `.iso`, `.bin`, `.img` or `.mdf` answers
`format-not-read` whatever is declared, as the real read does. The same rules as `switch_packages` for a declared file
with no entry, an `unreadable` one and a missing one.

**`pcsx2_superblocks`** — the path of a PCSX2 folder card's `_pcsx2_superblock` `files` declares → `"formatted"` (a
whole 0x2000-byte superblock whose byte 0x16 is 0x6F, the test PCSX2 indexes the card behind) or `"unformatted"`. A
declared file with no entry reads as unreadable; no file there is missing.

**`disc_identities`** — the path of a PlayStation disc image `files` declares (a `.cue`, `.bin`, `.img`, `.iso`, `.chd`
or `.pbp`) → what reading its first data track yields:
`{"license": …, "system_cnf": …, "boot_found": …, "edc_valid": …}`, where `license` is the start of sector 4's user
data, at most 72 characters and padded with NUL to that length, `system_cnf` the text of `SYSTEM.CNF` or `null` where
the disc has none — the sector Beetle reads is that text, cut or NUL-padded to 2048 bytes — `boot_found` whether the
executable DuckStation's `BOOT` parse names exists on the disc, and `edc_valid` whether every sector Beetle's route
reads passes its checksum; every character is one byte (latin-1). Or one of the states `"missing"` (a file the image
names is not there — the image's own absence is an undeclared path), `"unreadable"` or `"not-a-disc"` (a cue sheet the
parser refuses, or one whose first track is audio). It is modeled at the seam for the reason `ps2_bios_headers` is: the
real read walks a disc image no fixture should carry. A path with any other suffix answers `format-not-read` from its
suffix alone, so it is never declared here, and the file must not be one declared `unreadable`. A declared image with no
entry answers **missing**, so a vector that forgot the key cannot prove a region nobody modeled. A `.m3u` is never
declared here either: each emulator reads its own playlist from `files` as text, and the entry it names is what this
read is asked about.

A `.chd` takes its own two shapes. Where its header was not read, a state alone: `"unreadable"`, `"not-a-disc"` (no CHD
header libchdr opens) or `"format-not-read"` (a CHD of a version before 5). Where it was,
`{"codecs": […], "requires_parent": …, "identity": …}`: `codecs` the tags of the header's non-empty codec slots in slot
order (at most four, each four one-byte characters, such as `"cdlz"`), which each emulator's own open compares with the
codecs its libchdr carries; `requires_parent` whether the header names a parent CHD; and `identity` either the four
facts above or the state a read past the header ended in — `"unreadable"`, `"not-a-disc"`, `"format-not-read"` (a hunk
in a codec atlas does not read, or a track 1 the emulators read apart), `"codec-unavailable"` (a codec atlas reads and
the running Python lacks) or `"parent-not-found"`, which only a header naming a parent can answer: the parent
DuckStation looks for among the files of the CHD's folder is not there. That is a fact about the parent rather than a
missing file, because no path names the parent, so a CHD is never `"missing"`. Whether an emulator opens the image at
all follows from the two header facts and that state, never from the identity: SwanStation and Beetle PSX open no CHD
that names a parent, found or not, and SwanStation none with a `cdzs` codec.

A `.pbp` takes two shapes of its own. `"unreadable"` alone, where its bytes did not come back for either reader; else
`{"duckstation_refuses": …, "encrypted": …, "identity": …}`: `duckstation_refuses` whether DuckStation's and
SwanStation's open refuses the file before its disc — over its `PARAM.SFO` or an encrypted image — `encrypted` whether
Beetle PSX finds an encrypted image, which it decrypts and atlas does not read, and `identity` the four facts as the
readers that reach the disc read it, or the state that read ended in — `"unreadable"`, `"not-a-disc"`,
`"format-not-read"` (no reader reaches the disc, or two read it apart) or `"codec-unavailable"` (the runtime lacks
`zlib`). A PBP is one file, so it is never `"missing"`. Which emulator opens it follows from the two facts, never from
the identity.

An **archive entry** is declared here too, under RetroArch's own spelling for content inside an archive:
`"<archive>#<entry>"`, the archive a path `archives` declares and the entry one its listing names. The value takes the
shapes the entry's own suffix takes, and answers the read of the entry where RetroArch writes it before the core opens
it — so a `.cue` entry is `"missing"` where the file it names is not beside where it was written.

**`archives`** — archive path → the member list a walk of it answers (`["Game.info", "Game/Game.slave"]`, relative and
`/`-separated), or `"unreadable"` / `"not-archive"`. The path must be a declared file whose name ends in `zip`, `apk`,
`lha` or `lzh`, because a listing here describes that file's bytes and those are the formats a machine opens; a declared
file with no entry answers **not an archive**, so a vector that forgot the key cannot pass a file off as one that lists.
The same listing answers both reads of an archive: PUAE's walk of a mounted container, and the listing of a zip
RetroArch extracts for a libretro core, in which the members are the entry names as the archive stores them and in its
order.

**`archive_texts`** — `"<archive>#<entry>"` → the text of that archive entry, for an entry read as text: an `.m3u`
RetroArch extracts for a libretro core. The entry must be one `archives` lists in that archive; a listed entry with no
text here answers **missing**.

A **directory** is a container too, and it is never declared here: a machine lists one as itself and its members follow
from the paths in `files`. That holds whatever the directory is called — a directory named `Game.zip` is a directory,
because the core asks what a path _is_ before it looks at the name, so declaring it under `archives` is a shape no
machine can answer.

**`whdload_slaves`** — the path of the container the core **mounts** → what the WHDLoad slave inside it states:
`{"slave": "Game/Game.slave", "version": 17, "name": "Alien Breed", "selected_by": "script"}`, where `name` is `null`
for a slave older than version 10 (which has no such field) and `selected_by` is `"script"` (the core's own boot-script
search named the member) or `"only-slave"` (the script named none and the container offers WHDLoad exactly one), or one
of the states `"no-slave"` / `"ambiguous"` / `"slave-unreadable"`. The key is the mount rather than the launch path, so
an archive and a directory stand under themselves while a `.slave` or an `.info` stands under the **drawer** beside it.
The container's own failures are not spelled here — they come from `archives`, or from `files` for a directory, so the
two reads can never describe different machines — and a stated `slave` must be a member that container lists. A listed
container with no entry here answers **no slave**.

Both fields of that entry are held to the reader: the reference suite selects a slave over the declared listing and
fails the vector where the member or the route it returns is not the one declared, so a fixture cannot state a route the
boot script would not have taken.

**`unlistable` vs `inaccessible`** — two ways to be unreadable, told apart by one question: does the `stat` succeed?

- `unlistable` — it does. The path _is_ a directory and its contents cannot be read. That is what a mode-000 directory
  answers about itself, and the only such state a resolver reaches after passing an "is it a directory?" check.
- `inaccessible` — it does not, so nothing about the path can be told. This is what the paths _below_ a mode-000
  directory answer, and what a mount point answers when the card behind it stops responding. **Declaring a directory
  declares its whole subtree.**

A path in both lists is a contradiction, not a mode-000 shorthand, and is refused.

### The question a vector asks

Each expectation is paired with the input key that asks it. Several may appear in one vector; each pair must be complete
— a query with no expectation asks nothing, an expectation with no query is checked by nobody.

| input key                | expected key                  | the question                                                     |
| ------------------------ | ----------------------------- | ---------------------------------------------------------------- |
| `savefile_query`         | `savefile_location`           | where does this savefile live                                    |
| `entry_savefile_query`   | `entry_savefile_location`     | the same placement, asked _through_ a catalogue entry            |
| `savestate_query`        | `savestate_location`          | where does this savestate live                                   |
| `entry_savestate_query`  | `entry_savestate_location`    | the same placement, asked _through_ a catalogue entry            |
| `screenshot_query`       | `screenshot_location`         | where does RetroArch write screenshots for this content          |
| `texture_query`          | `texture_pack_location`       | where does this emulator read texture packs                      |
| `entry_texture_query`    | `entry_texture_pack_location` | the same, asked _through_ a catalogue entry                      |
| `mod_query`              | `mod_location`                | where does this emulator read mods                               |
| `entry_mod_query`        | `entry_mod_location`          | the same, asked _through_ a catalogue entry                      |
| `soft_patch_query`       | `soft_patch_candidates`       | which patch files this content would be patched with             |
| `catalogue_query`        | `catalogue`                   | which emulators can launch this system                           |
| `systems_query`          | `systems`                     | which systems does the frontend declare                          |
| `platform_systems_query` | `systems_for_platform`        | which systems here a (source, key) pair names                    |
| `platform_pairs_query`   | `systems_for_platforms`       | which systems here several pairs name together                   |
| `platform_ids_query`     | `platform_ids`                | every source's keys for this system                              |
| `launchable_query`       | `launchable`                  | does this file launch as this system's content, and why not      |
| `rom_location_query`     | `rom_location`                | where do this system's ROMs live                                 |
| `rom_locations_query`    | `rom_locations`               | where do the ROMs of every listed system live                    |
| `launch_command_query`   | `launch_command`              | the command the frontend would run for this file                 |
| `save_portability_query` | `save_portability`            | whether one entry reads the save another entry wrote             |
| `roots_query`            | `roots`                       | where each root folder is, and what decided it                   |
| `firmware_query`         | `firmware`                    | `kind` is `core`, `system` or `inventory`                        |
| `identify_query`         | `identification`              | what is this content, by `md5` / `sha1` / `size`                 |
| `aggregate_query`        | `aggregate`                   | one question put to **every** detected installation              |
| `extra_content_query`    | `extra_content_folders`       | does this entry's emulator load updates and add-ons from folders |
| `package_install_query`  | `package_install_command`     | the command that installs this package, and what it leaves       |

Every `system` a query carries — in `catalogue_query`, `launchable_query`, `launch_command_query`,
`save_portability_query`, `rom_location_query`, `platform_ids_query`, `firmware_query`, the entry families and an
`emulators_for` aggregate — takes one of three forms (#784 D10, D49): a non-empty string, the installation's own name
for the system; one pair `[source, key]` or `[source, key, version]`; or a non-empty list of such pairs, asked together.
Every part of a pair is a non-empty string.

`soft_patch_query` is the one family whose `content_path` is required rather than optional: the content is that
question's subject — the patch files are named after it — so a vector asking it without one asks about no file at all.

`launch_command_query` carries `system` and an absolute `content_path`, as the question requires, and may name the
catalogue entry by its `label`; without one the frontend's own choice answers.

`extra_content_query` carries `system` and may name the catalogue entry by its `label`, as `launch_command_query` does,
and an absolute `content_path`: given one, the answer also says whether the content's own folder — the content itself,
where it is a folder — is one the emulator scans, and `content_folder_scanned` stays `null` without one.

`package_install_query` carries `system` and an absolute `content_path` — a package or a folder of them — and may name
the catalogue entry by its `label`; without one, the first entry whose emulator has a package installer atlas reads
answers.

`save_portability_query` carries `system` and the two entries it compares by their catalogue labels, `source` (the entry
that wrote the save) and `target` (the entry that would read it) — two different labels, because the library refuses one
entry named twice at the call. It may carry `content_path`, `cwd` and `appendconfig`, which are handed to both entries'
own save questions exactly as the entry families take them.

`rom_location_query` carries `system` and no path: content plays no part in where a system's ROMs live.

`rom_locations_query` asks every system the `systems` answer lists at once and, like `systems_query`, carries nothing
but an optional `installation`: each entry of its answer is the `rom_location` answer for that system, and the answer's
own `caveats` are the `systems` answer's.

`firmware_query` names its `kind`: `core` asks about the core `core_so` names, `system` about the system `system` names,
and `inventory` about every installed emulator's firmware and the files no emulator claims, naming neither. It may carry
`verify`, a boolean that is `false` when absent: with it the bytes of each file a packaged table covers are compared
with that table, and the answer's `hash_checked` says whether that comparison ran.

`firmware_query` may carry an absolute `content_path` with `kind` `core` or `system`: the game the launch is for, whose
disc decides the region of a group the console region selects. An `inventory` query takes none, because it asks about no
launch.

`launchable_query` carries `system` and `content_path`, both required — a verdict without a path has nothing to hand the
emulator, and one without a system has no entry to judge — and may name the entry to judge by its `label`, as
`launch_command_query` names its entry; without one the entry that would run is judged.

`savefile_query`, `savestate_query`, `screenshot_query`, `texture_query`, `mod_query` and `soft_patch_query` carry a
non-empty subset of `content_path` (the content the launch is for), `core_so` (the core's `.so` file name) and
`installation`. `savefile_query` may also carry the content's `system`, in any of the three forms above: it keys the
core's recorded file set, and the placement states what resolving it said. The four entry families —
`entry_savefile_query`, `entry_savestate_query`, `entry_texture_query` and `entry_mod_query` — ask the same placement of
a catalogue entry instead of a core: they carry the `system` whose catalogue holds the entry and may carry its `label`,
without which the first entry answers, plus `content_path` and `installation`; they take no `core_so`.

`catalogue_query` carries `system` and may carry `content_path`: given one, a per-game emulator choice the frontend
records for that file can decide which entry comes first.

`identify_query` states the content by at least one of `md5` and `sha1` (non-empty strings) and `size` (an integer); a
`size` alone names no identity and is answered with a caveat rather than refused.

`platform_systems_query` carries `vocabulary` and `value`: the vocabulary is a source of the platform table, or `folder`
for a bare folder name — any other string is a legal question, answered `unknown` with `platform-source-unknown`; the
value is that source's key as a string, and a numeric id is written as its decimal string, never as a JSON number.
`platform_pairs_query` asks the same question with several pairs and carries `pairs`, each `[source, key]` or
`[source, key, version]` as the platform-table family's input writes them; its answer has the shape of
`systems_for_platform`'s, and in both the asked pairs are `translation.pairs`. `platform_ids_query` asks the reverse
direction and carries `system` alone.

`cwd` — the working folder the launch will use, an absolute path — may ride only the questions whose answer can depend
on it: `savefile_query`, `entry_savefile_query`, `savestate_query`, `entry_savestate_query`, `save_portability_query`,
`firmware_query`, and an `aggregate_query` whose `question` is `savefile_location` or `savestate_location`. Another
family carrying one, or a value that is not absolute, is refused: the first would state an input no answer reflects, the
second is one the library refuses at the call.

`appendconfig` — the files the launch appends to RetroArch's configuration, spelled as RetroArch's own `--appendconfig`
value: one string, absolute paths joined by `|` — may ride the questions that take `cwd` but `firmware_query`:
`savefile_query`, `entry_savefile_query`, `savestate_query`, `entry_savestate_query`, `save_portability_query`, and an
`aggregate_query` whose `question` is `savefile_location` or `savestate_location`. Another family carrying one is
refused, and so is a value that names no path or a relative one.

Every single-question family may name `installation` (a handle kind) to choose which detected installation answers;
without it the first one does. `roots_query` must name it, as `retrodeck` or `emudeck`: no other arrangement answers
that question, so it is always asked of one by name. `aggregate_query` may not — asking the aggregate to choose is the
one thing it does not do — and names its `question` instead.

`aggregate_query` asks one of four questions and carries what that question takes, nothing else: `savefile_location` and
`savestate_location` may carry `content_path`, `core_so`, `cwd` and `appendconfig`; `texture_pack_location` may carry
`content_path` and `core_so`; and `emulators_for`, the catalogue question, must carry `system` and may carry
`content_path`. Each installation's answer has the shape that question's single answer has, so `emulators_for` answers
as `catalogue` does.

## `expected` — the answers, canonically serialized

`installations` is always present: what `detect()` must find, in detection order, each `{kind, kinds, root, health}`.
Every other key is the canonical serialization of that question's answer, from `atlas/contract.py`.

Two rules decide what belongs in a vector:

- **structured fields are contractual** — every one is asserted, including caveat `code` and `data`, granularity
  identity, `fallback_dir` / `physical_dir`, file sets and their completeness, and health findings; `file_set.complete`
  is **reserved**: it is `false` in every vector because no shipped rule card can yet establish which files a core
  writes at all for the active mode, and a port that answers `true` anywhere is answering something atlas does not
  claim; every entry of `file_set.groups` carries `size_fixed` — `true`, `false`, or `null` where the size was not
  established — and the validator refuses a group without it, because a port that leaves the key out has answered a
  question about the file's size by silence; every entry carries `unit` too — `null`, or the statement that the group's
  directory is the asked game's own save,
  `{"kind": "own-folder", "members": null, "archive_folder": …, "prefix": null, "archive_roots": null}`, or that the
  files `members` names in it are,
  `{"kind": "own-files", "members": […], "archive_folder": …, "prefix": null, "archive_roots": null}`, or that the
  folders in it whose names begin with `prefix` are, less those `members` leaves out,
  `{"kind": "own-folders-by-prefix", "members": […], "archive_folder": null, "prefix": …, "archive_roots": null}`, or
  that several directories are, each packed under an archive root name,
  `{"kind": "own-folders-by-archive-root", "members": null, "archive_folder": null, "prefix": null, "archive_roots": {"data": "/…", …}}`
  — the group's own `dir` among them; set only where a reading established it, never read off the granularity;
- **prose is not** — `sources`, caveat `message` and the `*provenance` fields are for humans and change freely, so they
  are not serialized and not asserted.

Health findings ride twice by design: in `installations[].health`, and in the `caveats` of the answers computed on that
installation — the marker, root, saves root, BIOS folder and companion config findings and a bare RetroArch's
`config-unreadable` on every answer (a stated no — `no_savestates` — aside: it names no path for them to qualify),
`catalogue-invalid` on the answers that read the catalogue, while `content-tree-unwired` and the ROM root findings stay
in `installations[].health` alone. They keep their own codes in both places — nothing wraps them.

Every answer about a system carries `resolution` — `catalogue`, `launchable`, `launch_command`, `save_portability`,
`rom_location` (and each `rom_locations` placement), `platform_ids`, and `firmware`, where it is `null` unless the
query's `kind` is `system`, and never `null` elsewhere. It is `{status, system, relation, candidates, translation}`:
`status` how the resolution ended — `resolved`, `unknown`, `ambiguous`, `unanimous` or `conflict`; `system` the
`{source, key}` the answer is about, set exactly where the status is `resolved`; `relation` the tier that named it
(`exactMatch`, `broadMatch` or `narrowMatch`), `null` exactly when `system` is; `candidates` the systems the asked pairs
named alike — one pair can name several — each `{system, status}` and each system once, two or more exactly where the
status is `ambiguous` (the candidates answer the question differently, or the question is `platform_ids`, which asks
none of them, and the answer is its empty form) or `unanimous` (every candidate gives the same answer, which the answer
is); `translation` the platform table's answer for the asked pairs that went through it, in the projection below, or
`null` where every pair was read live — and then a relation, where there is one, is `exactMatch` and there are no
candidates, since only the table names those, and a translation whose intersection is a `conflict` names no system.
Every status but `resolved` stands beside the caveat that states its reason in the answer's own caveats:
`system-unknown`, `system-ambiguous`, `system-unanimous` or `system-pairs-conflict`. An entry's `system` is `null`
exactly in an answer whose status is `unanimous`, which names no system, and a refusal an entry of such an answer states
for every candidate names them as `sources` and `keys` where it would name one system as `source` and `key` (#784 D69).
A `savefile_query` that names a `system` answers a placement, which carries no `resolution`: the caveats resolving it
stated lead the placement's own. Every other field that names a system is a `{source, key}` object, a firmware
requirement's `system` may instead be `_unknown`, and caveat data names a system flat as `source` and `key`, or several
as the parallel lists `sources` and `keys`.

The two platform answers carry a `translation`, and so does every `resolution`; both are asserted in the **projection**
the platform-table family uses: the serialized translation with every key's `citations` and the `source_versions` list
removed. Everything else stays — the table version, per pair its echo, status and every source's
`{source, status, keys}` in table order, each key `{key, relation}`, the intersection status and its sources, the
conflict pairs, the caveats. The citations are held by the loader, which refuses an uncited mapping; the pinned versions
by the reference suite.

Caveats are `{code, data}` with `data` a flat object of strings. The codes are a closed vocabulary; so are root kinds,
granularities, file-set states, holes (`needs`), emulator kinds, declaration states, system sources, path kinds and
firmware needs. `scripts/validate_vectors.py` carries all of them, and the reference suite checks that list against
atlas's own exports in both directions.

## The platform-table family

`vectors/platform-table/*.json` (family `platform-table`, schema **1**, counted apart from the machines' schema) pins
the packaged platform table itself, without a machine: a client that vendors the table runs these against its own
reading of it (#784 D27). A release that moved, added or dropped a mapping of a key these vectors ask shows up here as a
changed expectation; one of any other key is caught by the projection snapshot, `tests/data/platform_projection.json`,
which holds every single-key answer in this projection and fails the suite until it is renewed (#784 D33). A vector is
`{name, rationale?, input, expected}`:

- `input` is `{"pairs": [[source, key] | [source, key, version], …]}` — the pairs `atlas.translate` is asked with, every
  part a non-empty string;
- `expected` is the projection above: `table_version`, `pairs` (each echoing the asked `source`, `key` — surrounding
  whitespace stripped — and `version`, then `status` and, for a known pair, every source in table order with its status
  `keys` or `none` and its keys as `{key, relation}`), `intersection_status` (`agreed`, `conflict`, `unknown`),
  `intersection` (every source, exactly when agreed), `conflict` (the known pairs, exactly when there is one) and
  `caveats`.

## Running them

```bash
python scripts/validate_vectors.py     # shape: does every vector state a legal machine and a legal answer
python -m pytest tests/test_machine_vectors.py    # conformance: does the resolver answer exactly this
python -m pytest tests/test_platform_table_vectors.py    # the platform table, pairs in, projection out
```

The validator ships beside the corpus and runs on a bare Python — no atlas import, no dependencies, and it finds the
vectors relative to its own location, so it works the same from an unpacked sdist as from the repo. The conformance run
is the reference implementation's, and is where a port substitutes its own.

A port implements the machine seam (read a file, list a directory, stat a path, read a link, load a core, size and
digest a file), feeds each `input` to it, and compares its serialized answers to `expected`. Nothing else is needed —
that is the point of the family.

## When an expected block changes

Changing what an existing input maps to is a **breaking change** to this corpus: the PR title needs the `!` marker or
its body a `BREAKING CHANGE:` footer, because release-please turns that into the major bump. Adding vectors only grows
the contract. Editing a fixture's `input` counts as breaking too — the machine the old guarantee described is gone from
the corpus — and the checker keys on the **whole** `input` object, query keys included: editing only a vector's query is
the same retirement, because the guarantee was always the pair of machine and question, not the machine alone. The gate
that decides this (`scripts/check_vector_breaking_change.py`) lives in the repository rather than in this package: it
diffs the corpus against a git ref, which a release artifact does not carry.

Vectors for old generations of an emulator's behaviour are never deleted: when a new generation lands, it gets its own
fixture machine beside the existing one.
