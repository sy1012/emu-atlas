# Design

Status: **settled** — rewritten after the RetroDECK/RetroArch research (`docs/research/retrodeck-save-placement.md`).
Supersedes the phase-1 draft, which framed atlas as a knowledge library; the research showed that framing reproduces
exactly the trap the README names. Nothing here is API-frozen; the _decisions_ are settled, signatures are not.

This document is the spec: what atlas is and why it decides as it does. The **map** — layer diagram, the handles and
their protocol, the answer types, and which tier a name lives in — is `docs/architecture.md`, maintained alongside the
surface.

## What atlas is

**A resolver, not a lookup.** Atlas answers questions about the running machine by reading the running machine — the
same files, in the same order, with the same fallbacks the emulator itself uses. It never answers a question from a
shipped table when the answer exists on the machine.

The boundary rule that decides every "table or live?" question:

> **What is on the running machine is read — always. What is written nowhere on the machine is world knowledge, and
> world knowledge is marked, versioned, and source-cited.**

Why: user configuration drifts daily (a settings toggle, an override file, a moved folder); emulator _behaviour_ drifts
over years. A shipped path table is stale on the first user click. A reading procedure is stale only when the emulator
changes its logic — and that is version-pinnable. The research produced the receipts: a stock RetroDECK ships a per-core
override that flips the save layout for PPSSPP; a real installation showed user drift that survived updates; Flycast
changes its save _root_ based on a core option. Every one of these is invisible to a lookup and trivial for a reader.

What legitimately lives _in_ atlas:

1. **Reading procedures** — where installations are found, which configs govern them, in what order they override each
   other, which fallbacks apply. Pinned to the emulator versions they were read from.
2. **Oddity rules** — per-emulator behaviour written nowhere on disk (Flycast roots its VMUs in `system_directory`;
   memory-card granularity semantics). Small, named, individually testable.
3. **Firmware identities** — the `md5`/`sha1`/`size` triple that says what a correct firmware file's bytes are. This is
   world knowledge by nature: no config on the machine lists it. Core scope, not optional. Which files a core _wants_ is
   **not** in this list: RetroArch ships that declaration in the `.info` file next to every core, so it is read off the
   machine like everything else. (Whether a platform needs an _installer step_ rather than file placement — e.g. RPCS3
   firmware — is bonus knowledge; nice to have, safe to omit.)

Everything else — paths, layouts, active settings, deviations from defaults, which files a save actually consists of —
is read or observed, never stored.

## The two entry points

```python
import atlas

installations = atlas.detect(home="/home/deck")
# -> every arrangement present on the machine, each as its own handle (one Installation
#    protocol: kind, kinds, root, health, savefile_location, the three catalogue questions,
#    plus the four firmware calls below).
#    Never a silently chosen winner: ambiguity is a truthful result.

inst = installations[0]              # e.g. a RetroDeck handle — live, re-reads its sources per query
                                     # choosing is optional: atlas.every_installation(home) asks them all
inst.health()                        # structured: a tuple of finding caveats with stable codes; ok = no findings
                                     # the findings from reads every route makes ride in each answer's
                                     # own caveats, unwrapped

inst.savefile_location(content_path="/.../roms/n64/Paper Mario (USA).z64",
                   core_so="mupen64plus_next_libretro.so")
# -> the primary route: the caller names the core. It is the only save route on the handles
#    with no frontend catalogue — the two bare RetroArch installs, and EmuDeck where no ES-DE is on its disk.

inst.savestate_location(content_path="/.../roms/n64/Paper Mario (USA).z64",
                    core_so="mupen64plus_next_libretro.so")
# -> the same question for savestates, off the same configs through the savestate
#    quartet of keys. Its own answer type — see "Placements" below.

answer = inst.emulators_for("n64")   # on EVERY handle: a CatalogueAnswer (entries, sources, caveats)
emu = answer.entries[0]              # launch entries in effective priority order, as configured right now
                                     # no entries? the caveat says which kind of none — see below
emu.savefile_location(content_path="/.../roms/n64/Paper Mario (USA).z64")   # the entry carries its own core

inst.rom_location("n64")             # on EVERY handle: a RomPlacement (dir, physical_dir, extensions,
                                     # sources, caveats) — where that system's ROMs live and which files
                                     # the frontend launches, both off the same <system> declaration.
                                     # no dir? the caveat says which kind of none, same as above.
inst.rom_locations()                 # on EVERY handle: a RomLocationsAnswer — rom_location for every
                                     # system systems() lists, in its order, in one question that reads
                                     # the catalogue once; systems()'s caveats ride once on the whole.
inst.extra_content_folders("switch", content_path="/.../roms/switch/Game/Game.nsp")
                                     # on EVERY handle: an ExtraContentAnswer — whether the entry's emulator
                                     # loads a game's updates and add-ons from files in folders (true / false
                                     # / null, never false out of ignorance), which folders, and whether the
                                     # content's own folder is one. Stated for a standalone Eden AppImage only.
inst.package_install_command("ps3", "/.../roms/ps3/Game")
                                     # on EVERY handle: a PackageInstallAnswer — the command that installs a
                                     # package (or a folder of them) into the entry's emulator, and what it
                                     # leaves: each package's destination and a game's boot file, which is
                                     # the one sign it installed. Stated for RPCS3 under RetroDECK only.

# -> SavefilePlacement (dir, root_kind, needs, file_set, granularity, caveats, fallback_dir, physical_dir),
#    or — on the entry route — Unresolved (a typed domain outcome, e.g. a standalone entry
#    before that block lands).
#    Granularity — per-game file / shared card, with the option that selects it — is part of the placement.
#    SavestatePlacement is the same shape without granularity, and the omission is the contract.
```

```python
inst.firmware_for_core("mgba_libretro.so")           # does this emulator need firmware, and where does it go?
inst.firmware_for_system("gb")                       # which emulators run this system, and what does each want?
inst.firmware_inventory(verify=True)                 # every installed emulator, plus what nothing claims
inst.identify_firmware(md5="32fbbd84...")            # this content — where does it go, under what name?
# -> the first three: FirmwareAnswer (root, cores, unclaimed, hash_checked, sources, caveats).
#    identify_firmware answers off content, so it has its own shape:
#    FirmwareIdentification (identity, known_as, requirements, sources, caveats).
#    A firmware requirement belongs to an EMULATOR: the core decides the file
#    name and the absolute destination, the packaged identity decides whether
#    what lies there is the right thing. Two axes, never merged:
#      need     required | optional            — what the emulator asks for
#      checked  verified | mismatch | unchecked | unknown | not-comparable
#               | unrecognised | refused | unread — what the machine says
#    "unchecked" (we did not look), "unknown" (we looked and cannot tell),
#    "not-comparable" (we looked, the bytes differ, and that settles nothing —
#    the identity is an archive) and "unrecognised" (we read the bytes and the
#    emulator's own table has no row for them) are four different answers,
#    and "refused" (the emulator will not open the file at all) is the fifth —
#    the only one that by itself fails a present file without a content
#    check (a shape fails one through "found" instead), and
#    "unread" (the bytes were asked for and did not come back) is the sixth —
#    a statement about atlas's read, never about the emulator's.
#    A third axis is about the DECLARATION rather than the destination, so it
#    holds when nothing is there:
#      declared_kind  file | directory  — what the core OPENS the path at
#    Curated per (core, declared path) from the core's own source, because no
#    typed field in a .info holds it, its desc is a packager's prose, and
#    RetroArch's own check is one stat that answers alike for both; everything
#    uncurated is "file", the answer such a declaration got before the table
#    existed. A missing folder is a folder to create, a file where a folder
#    is listed reaches nothing, and a folder that is there is judged by what
#    it holds, the way the core reads it: its own size filter first, then the
#    packaged identities the row names — so `satisfied` is that verdict there.
#    A fourth axis joins none of them:
#      supplied_by  whose file is at the destination — the distribution's own
#                   copy, or nothing stated
#    Set exactly when the bytes there equal the bytes the distribution's own
#    preparation step copies in — some of those files, Dolphin's
#    codehandler.bin among them, no firmware library carries at all.
#    Having no declaration at all is a caveat on an EMPTY
#    answer, because empty is honest and "nothing missing" would be a lie —
#    and which empty it is has its own field:
#      declaration  read | unreadable | absent | unsupported | packaged
#    "absent" is a claim about the machine (no such core here), "unsupported"
#    one about atlas (the emulator is here, its rules are outside coverage) —
#    the same fact, and the same word, the placement route answers with.
#    "packaged" is atlas's own card for a standalone emulator, and its empty
#    list is the one that says nothing was established rather than that
#    nothing is needed.
#    A declaration is display knowledge, never a launch gate: at the RetroArch
#    pin (a79435a) the .info firmware list is evaluated only by display
#    surfaces — menu_displaylist.c:880 and ui_qt.cpp:1238, of which the
#    Qt-less binary RetroDECK ships reaches only the first — while
#    task_content.c/runloop.c reference none of it. So an answer says which
#    system's firmware a file is and where it goes, never that a launch will
#    check for it.
```

- **Installations are handles.** Every question is asked _of an installation_, never of a global "the system". A machine
  can carry RetroDECK, EmuDeck and a bare RetroArch side by side; each answers for itself. No cross-installation
  fall-through: a RetroDECK handle never borrows a coexisting install's config.
- **Choosing one is optional, not abolished.** `atlas.every_installation(home)` mirrors the protocol's question set
  across every detected installation and returns each answer labelled with the handle that produced it, in detection
  order — the same arrangement's answer, twice, where two arrangements run the same emulator. That is fan-out and
  nothing else: no merging, no deduplication, no preference, no resolver rule outside a handle. Returning every true
  answer is not guessing; picking a winner would be, and a one-installation machine yields a one-entry result the caller
  never chose. Nothing detected is an empty result, which is the same truthful empty `detect` answers with.
- **Detection labels markers, it does not partition.** EmuDeck _is_ a configured `org.libretro.RetroArch` — both
  descriptions of the same RetroArch are true at once, so marker checks are ordered (EmuDeck before "a bare RetroArch")
  and a handle may carry more than one description.
- **An identifier is the key; the name beside it is presentation.** `kind` and `supplied_by.distribution` are
  `retrodeck`, `emudeck`, `bare_retroarch_flatpak`, `bare_retroarch_native`, `eden_appimage`, and they stay what a
  consumer branches on. Each also serializes a `label` — the spelling the project uses for itself, `RetroDECK` where the
  identifier reads `retrodeck` — because the alternative on the consumer's side is title-casing a string it did not
  write, and that produces a name the project does not use. The spellings are packaged world knowledge, cited to the
  project's own text and versioned like every other table (`atlas/data/distribution_labels.json`); no machine states
  them as names. Nothing in atlas branches on one either, and an identifier the table does not cover raises rather than
  falling back to itself — a gap is a build mistake, not a default. The same split runs through the **emulators**: a
  catalogue entry and a firmware core both carry `emulator`, the identity its launch command spells (the core file's
  basename, or the name the command states), beside the `label` the frontend renders. A client joins two answers on the
  identity, because the label is where an arrangement puts whatever reads well — `Cemu (Native)` and `Cemu (Proton)` are
  one emulator — and because a standalone entry has no `core_so` to join on. The identity is never invented: it is the
  frontend's own word or `null`.
- **Detection reports health, structurally.** Detection triggers on marker _existence_; health separates marker read
  status, parse status, root state, and required-companion state into individual finding caveats with stable codes — a
  present-but-broken installation (unreadable marker, unmounted SD card, stale EmuDeck whose claimed RetroArch config is
  gone) is detected and states its findings, never invisible and never "ok". The config is the truth, never the
  existence of a folder — a stale secondary root must not win. One installation is found without its marker: a RetroDECK
  whose Flatpak is deployed and which has not been started, or left its first-run setup at the storage step, which
  deletes the marker it wrote, has none, so detection finds it by the deploy; its health is `not-set-up` alone, and
  every other answer refuses with that finding instead of naming what setup has not written yet.
- **A health finding is a caveat, and travels as one.** It serializes `{code, data}` like every other caveat — the path
  it is about, the read status behind it, the marker key that is wrong — and **every** answer computed on a broken
  installation (a stated no — `no_savestates` — aside: it names no path for them to qualify) carries the findings from
  the reads every route makes (the marker, the roots, the saves root, the BIOS folder, the companion config, a bare
  RetroArch's `config-unreadable`) themselves in its `caveats`, under their own codes: placement, catalogue, systems and
  all four firmware answers alike. A finding with a read of its own rides only where that read is made, by the one-read
  model: `catalogue-invalid` on the answers whose question reads the catalogue, `content-tree-unwired` and the ROM root
  findings on `health()` alone. The rule is blanket rather than causal on purpose — a true finding is never a false
  statement, while a map of which finding affects which answer has to be maintained and can rot into silence, and a
  client reading a catalogue answer would otherwise never learn the installation is broken. The `data` names what broke;
  judging relevance is the client's. No category code with the real condition nested in `data`: a distinct, stable code
  hidden behind a discriminator is a shape a client has to unpack before it can branch, and one the firmware route
  already retired. The health answer itself serializes as an object like every other answer — `ok` the summary field a
  client renders, `issues` the findings — while an installation's identity carries the findings as a plain field, where
  an empty list is the whole summary. `ok` is derived from the findings and stays derived: stating a summary is not
  storing a second copy of the fact.
- **The emulator handle means "as currently configured".** Granularity, roots, and modes are config readings with
  provenance, not static facts. Where an alternative mode exists (Flycast per-game VMUs), the handle names the config
  that selects it.
- **The catalogue can be absent.** RetroDECK always ships ES-DE; EmuDeck may use ES-DE, Pegasus, or Steam Rom Manager;
  bare RetroArch has no catalogue at all. Three different questions, three different sources: _choice_ (frontend launch
  entries, first = default), _capability_ (core `.info` `systemid` — which cores can run a platform), _fact_ (RetroArch
  playlists — which core actually launched a ROM). When no catalogue exists, the caller names the core; atlas does not
  invent a default.
- **Absent is not one answer, so the question is on the protocol.** Every handle answers `emulators_for` / `systems` /
  `rom_location`; the ES-DE-driven handles answer from a catalogue, and the others answer what the installed cores let
  them derive or say why they cannot, in a caveat either way, rather than leaving the caller to `isinstance`-narrow and
  guess. The reasons are distinct codes because they are distinct claims: a bare RetroArch ships none
  (`emulator-catalogue-unavailable`, a settled fact about the arrangement), an EmuDeck arrangement with no ES-DE on disk
  may have a catalogue whose location atlas has not established (`emulator-catalogue-unestablished`, a statement about
  atlas — never to be read as an absence), and a catalogue atlas could not read — missing, unreadable, or empty — says
  nothing at all (`emulator-catalogue-unreadable`). The third is the same code, and the same fact, the firmware route
  already states. The fourth claim is partial: EmuDeck's ES-DE embeds its bundled `es_systems.xml` inside the AppImage,
  so its handle answers from the on-disk layers — EmuDeck's own `custom_systems` overlay, the gamelists,
  `es_settings.xml` — and every such answer carries `emulator-catalogue-sealed`, a code that legitimately accompanies
  real entries: what the readable layers declare is stated, and the frontend may declare more. The fifth claim is no
  refusal at all: the custom `es_systems.xml` can declare itself the whole catalogue with a document-level
  `<loadExclusive/>` — ES-DE honors it only there and then never opens the bundled file — and every catalogue-derived
  answer of such a machine carries `emulator-catalogue-exclusive`: the enumeration is the custom layer alone, and it is
  complete, so its empty is a real "none" where sealed's empty is a failed look.
- **A directory read out of a config atlas could not read is not a directory.** `rom_location` resolves the frontend's
  own documented default where the ROM-directory setting is genuinely unset, because on this arrangement the home that
  default hangs off is read rather than assumed — and no Flatpak override can move it: flatpak force-pins the
  `XDG_*_HOME` variables to the per-app directories after applying every override (flatpak 1.16.6; see the env
  composition section of `docs/research/retrodeck-save-placement.md`), so an overrides file naming `XDG_CONFIG_HOME` is
  inert and the tree atlas reads is the tree in force. What an override can still move is the sandbox's `HOME`, whose
  one consequence among atlas's reads is the `~`-expansion base of `retroarch.cfg` values — followed when the effective
  value is a literal path, refused by the ordinary value-shape machinery when it is not. `rom_location` refuses where
  the settings file exists and cannot be read (`frontend-settings-unreadable`). A `portable.txt` beside EmuDeck's ES-DE
  does not move its tree either: its ES-DE is an AppImage, which never reads one beside the image (same research
  document, EmuDeck's ES-DE section). Missing and unreadable are the same empty mapping and opposite facts, which is
  exactly the collapse the seam's explicit outcomes exist to prevent.

## The machine seam

All machine access goes through one injected seam. It abstracts **the machine**, not "text files", and every operation
reports an **explicit outcome** — failure modes are never collapsed:

```python
class Machine(Protocol):
    def read_text(self, path: str) -> ReadResult: ...     # status ok | missing | unreadable | invalid-text, plus text
    def glob(self, pattern: str) -> GlobResult: ...       # matches + the directories it could not read
    def path_kind(self, path: str) -> PathKind: ...       # file | directory | missing | inaccessible
    def readlink(self, path: str) -> str | None: ...      # symlink target, or None if not a link
    def query_core(self, so_path: str) -> CoreInfo | None: ...  # retro_get_system_info, or None if unloadable
    def file_size(self, path: str) -> int | None: ...     # regular files only; None = cannot tell
    def file_digest(self, path: str, algorithm: str) -> str | None: ...  # md5 | sha1; None = cannot tell
```

- The outcomes exist because the emulators branch on them — RetroArch applies a configured directory only when
  `path_is_directory()` succeeds — and because health must distinguish _missing_ from _unreadable_ from _invalid_:
  collapsing them turns a present-but-broken installation into an absent or healthy one.
- `glob` is the one whose payload is _partial_ rather than absent, because a pattern can need several directories and a
  real filesystem reads some and not others. So it answers the matches it found **and** the places it could not look: an
  empty directory and a directory on a card that stopped answering are otherwise the same empty list, and a client told
  the second is the first will report a save as gone. Not every empty answer is a failure — a name that is not there, or
  a component that is not a directory, is a truthful negative. The production implementation walks this itself rather
  than calling the stdlib's `glob`, which returns silently on any `OSError` from `scandir` and so cannot tell the two
  apart at all.
- `readlink` exists because RetroDECK's whole standalone-emulator save architecture is symlinks (`dir_prep`): the
  emulator-side path and the real path are two truthful answers to different questions, and a dead link (`path_kind` →
  missing, link present) is a real state the resolver must be able to see.
- `query_core` exists because `library_name` — the value that names sort-by-core directories _and_ the override
  directory — lives only in the core binary. Loading the core and asking it is the same read RetroArch performs; it is a
  live read, not a table. The production implementation is process-isolated (a crashing core costs one answer, not the
  host process) and may cache per `.so` mtime/size — a memoized live read, never shipped data. `.info` files are **not**
  a substitute: `corename` is a display string in the text file beside the core and `library_name` is what the binary
  answers, two strings from two sources with nothing holding them together, so either may differ.
- `file_size` and `file_digest` exist because firmware identity is checked by content, not by name: a file present under
  the right name may still be the wrong dump. `file_size` is the free pre-filter that settles most mismatches before any
  bytes are hashed; `file_digest` is the paid answer, and the algorithm vocabulary is closed to `md5`/`sha1` so a port's
  conformance is provable.
- Beside those, the seam carries the reads that establish a game's identity from its content's bytes — a PlayStation
  disc's licence and `SYSTEM.CNF`, a Dolphin disc's header and ticket, a Switch package's PFS0 names, a PSP disc's
  `DISC_ID`, a PSP savedata folder's `PARAM.SFO` keys, a 3DS image's program and extdata ids, a PS3 game's title id from
  its `PARAM.SFO`, its PSN package's header or its image, a Wii U archive's top-level title folders from its ZArchive
  index, a PS2 disc's `BOOT2` line from its `SYSTEM.CNF` and whether a PCSX2 folder card's `_pcsx2_superblock` is
  formatted — each bounded, each with its own closed status, and each a modelled input in a fixture (`dolphin_discs`,
  `switch_packages`, `psp_discs`, `psp_param_sfos`, `n3ds_roms`, `ps3_titles`, `wua_archives`, `ps2_discs`,
  `pcsx2_superblocks`, …) rather than an image carried in a test: the facts sit inside files no fixture should hold.
- The seam reads the host, but the configs it reads were written from inside a sandbox: a Flatpak'd emulator spells its
  own paths `/app/...` and `/var/config/...` (the live RetroDECK cfg puts its override directory there). Every
  cfg-derived path is therefore translated to its host location before it becomes a read, per app id; a sandbox-only
  path with no host location is a `sandbox-path-untranslated` caveat, never a silently missing file. See
  `docs/research/retrodeck-save-placement.md` §6.
- Every operation resolves the path it is handed the way the kernel does — component by component from `/`, symlinks
  spliced in, `..` applied to where the walk _landed_ rather than to the spelling, and a component the walk steps
  through required to be a directory (so a trailing `/` on a regular file is `ENOTDIR`, reported as _missing_). Lexical
  normalization is not this: `normpath` eats the component in front of a `..` even when that component is a symlink, and
  the kernel does the opposite. The hop limit is the kernel's own: exactly 40 symlinks resolve, the 41st is `ELOOP`, and
  every resolver in atlas reads that one constant.
- Whether there is a core prober at all is a decision of its own, taken before any process starts. The prober is a child
  Python interpreter, and the interpreter is named three ways in order: one a host registered
  (`register_core_probe_interpreter`), else `sys.executable` where the running program is plainly an interpreter — no
  `sys.frozen`, no `sys._MEIPASS`, a file name starting with `python` — else none, and then nothing is launched and
  every core answers _unknown_. In a frozen host `sys.executable` is the application, whose bootloader would ignore the
  probe's arguments and start the host a second time; atlas never searches for an interpreter instead, because a
  `PATH`-resolved `python3` is an assumption about the machine. Both stages apply one shape rule — an absolute string
  the operating system can actually be handed — so neither can hand the spawn what the other would refuse, and
  `PYTHONEXECUTABLE` makes the derived case real rather than theoretical. The middle test's two error directions are not
  symmetrical: every way it is too narrow costs a probe, while the name check is what keeps the too-wide direction rare,
  since a host that embeds an interpreter, sets neither marker and is itself named `python…` passes it.
  `core_probe_interpreter()` states which of the three stages answered.
- In production the seam is the real filesystem plus a core prober where an interpreter was named. In tests and
  conformance vectors it is a **fixture machine**: files (including unreadable and invalid-text ones), explicit empty
  directories, symlinks, inaccessible paths, and core answers as plain data describing a whole machine. A file's read
  outcome and its identity are independent, because on a real machine they come from two different reads —
  `{"status": "unreadable", "size": N}` is the chmod-000 file, whose `stat` succeeds while its bytes do not. One code
  path, two data sources; parity tests run the same cases against the fixture and a real filesystem tree, so everything
  the resolver does is vector-testable — the failure states included.

## Placements

A placement answers "where does this emulator, configured as it is, keep this save?". Its shape follows five research
findings:

- **Directory and file set are different kinds of knowledge.** The directory follows from one central rule (RetroArch's
  own path math, verified in `runloop.c`) and is answerable for every core at once. The file set is per-core behaviour
  with no metadata source. So the placement's directory is always resolvable; its file set may honestly be _unknown_ —
  and for existing saves atlas can **observe** the set (literal, glob-escaped, with RetroArch's own bookkeeping files
  filtered on source citation). _Observed_ is a snapshot of matching files, never a completeness claim; `complete` is a
  separate assertion only a source-verified rule card can make.
- **What was found does not cost the answer what is known about it.** The found set outranks the declared one — that is
  the ground rule and it stays — but the declaration is still in scope, so an observed set carries the roles it states
  for the same names. Both halves matter: without the first, the same question answers with roles while the save
  directory is empty and without them once the game has run, which is how a consumer's "never sync a settings file" rule
  stopped protecting exactly when there was something to protect; without the second, a file the declaration does not
  name still looks like a file with no role, and the trap survives one step narrower. So every file a savefile
  observation found is in one of its groups: under the role the declaration states for its name, or — where the card
  states a directory's role and refuses its file names, as it does for ScummVM's slot files and WHDLoad's drawer — under
  that directory's role, and only a file no group of that directory covers says so in a word (`role: unknown`). Absence
  is never a value, and neither is a missing _name_ a missing kind — that is the same rule `granularity` and `checked`
  already obey. What such an answer's **groups** do not state is the card's other directories: they decompose the one
  directory that was read, so a card that also writes into a sibling subdirectory (`kronos/stv` beside `kronos/saturn`,
  seven of MAME 2010's eight) has parts no group of that answer carries. Each of those parts is stated as a caveat
  instead, and which one is decided by where it lies: a directory under the same root is `file-set-directories-unread`,
  one caveat per directory and only on an observation; a part under another root is `file-set-spans-roots`, in either
  state. A directory whose file names follow from nothing atlas reads keeps its `file-names-unestablished` beside
  whichever of those two names it, because "the names are not derivable" and "nothing read this directory" are different
  facts about the same place. So the full map of places in **one structure** is the guarantee of a declared answer a
  card decomposed — the standard rule decomposes its one directory into one group per file RetroArch writes, so that
  each carries its size claim — and never an observation's, where the walk is the groups plus the caveats.
- **Whether a file keeps its size is per group, and unknown is a value.** `size_fixed` is true where the save hardware
  or the format fixes the length, false where it follows the content — a folder save, and every file RetroArch writes
  while it compresses them — and null where nobody read it. The claim for a file RetroArch writes is world knowledge:
  the core's reported size, read per memory type at the revision `save_memory.json` pins, or on the card group the
  frontend writes; RetroArch writes exactly that many bytes. What can still change it on the machine is read live, the
  way the save directory is: `save_file_compression` through the same config chain.
- **A hole is not an unknown.** `needs` lists holes someone else fills: `content_dir` from the content at hand,
  `library_name` when the core could not be queried, and `save_id` where a core names the save after the content's own
  platform-native id (Flycast's per-game VMUs are the disc's product number, read from the ROM — identifying content is
  not locating a save). Every hole is filled from the **content**; a value the configs state is never one, because no
  caller could supply it — atlas resolves it the way the emulator does, or states the degradation that stopped it. A
  hole is not confined to the directory: a declared file set can be a template too, and then the file names carry the
  hole and `needs` names it. _Unknown_ means atlas cannot state the value and refuses to guess. These are distinct
  states and the type keeps them distinct — and an empty field is never one of them: where atlas deliberately does not
  state a value (`granularity` for a core whose file set depends on options it does not interpret), a caveat says so and
  names what it depends on, because nothing separates a blank field from nothing-to-report.
- **The root varies.** `savefile_directory`, the system directory (Flycast VMUs), or the ROM's own directory
  (`savefiles_in_content_dir`, or an unset save dir — RetroArch resolves that itself, it is not a hole). The system
  directory is resolved as the core receives it, which is not the same as reading the cfg key: with
  `systemfiles_in_content_dir` set, or the key cleared to nothing, the core is handed the content's own directory, and a
  key no config states is RetroArch's platform default (`system` under the config tree).
- **Filesystem state is part of the answer.** A sorted directory that does not exist yet is a _conditional_ result:
  RetroArch creates it on first save and silently reverts to the unsorted root when creation fails — the placement
  carries that root structurally (`fallback_dir`), and when a file blocks the creation the fallback _is_ the answer. A
  directory reached through symlinks reports the fully resolved backing path (`physical_dir`); a dead link is a stated
  caveat.

**Savestates are the same placement question and a different answer type.** RetroArch resolves both families in one
function, so atlas ports the chain once and parameterizes it by the four keys the family is spelled with
(`docs/research/retrodeck-save-placement.md` §18). What forks is the answer: `SavestatePlacement` is `SavefilePlacement`
without `granularity`. That field is a rule card's word about how a _core_ groups the data it writes, and no core writes
a savestate — the libretro API hands it no savestate directory and RetroArch serializes the file itself — so no card for
it can exist and the field's domain is empty rather than merely unestablished. Carrying it as a permanent `None` would
be the blank field this design refuses, and the usual escape does not apply: a caveat naming what the value depends on
has nothing to name. `root_kind` is closed around its own question for the same reason. In exchange, the savestate
answer can state something the savefile answer cannot: RetroArch names the files itself, so `<stem>.state`, the numbered
slots and the auto slot are known rather than per-core behaviour — the file set is still an observation, because which
slots were ever written is not on disk, but it is observed through a pattern that matches savestates and nothing else.
That set is also the one atlas never decomposes, in any state: `file_set.groups` is permanently empty on a savestate
answer, and the reason is the sentence above rather than an empty domain. The question has already said what its files
are — this content's states, under names the answer itself spells out — so a role beside them would repeat the question
rather than add to it. The observation also picks up the `.png` thumbnail RetroArch writes beside a state with
`savestate_thumbnail_enable` on, and any decomposition would have to part each thumbnail from its state. Whether a core
can be serialized at all _is_ per-core, and it is read live from the `.info` the core ships beside it (capability, never
a path) and stated as a caveat with both of the ways RetroArch lets that declaration be overridden.

Every answer carries provenance: which config file produced each governing value, which default applied, which override
won. Where a shipped reference config is readable on the machine (RetroDECK's Flatpak deployment; a distro's
`/etc/retroarch.cfg`), atlas can additionally report deviation from it — read live, not hardcoded. Where no reference
exists, the comparison is honestly omitted; the answer itself is unaffected.

## Answer guarantee

The guarantee is precise, not absolute: **atlas reads the configs the way the emulator reads them, as of the pinned
emulator versions its procedures were extracted from.** If RetroArch changes its resolution logic, atlas must follow —
that is the one drift a resolver cannot remove, only version-pin and cite. Provenance makes every answer checkable
rather than merely asserted.

Reading a config the way the emulator reads it and having watched a real machine of that arrangement do it are two
different levels of evidence, so the answer states which one it has: every answer from an arrangement no live
installation has confirmed carries `arrangement-unverified`, with the installation kind in its data. Today RetroDECK is
the verified one; EmuDeck and both bare-RetroArch arrangements are read from source-verified procedures alone. The
caveat is a claim about atlas's evidence, never about the machine — it does not say the reading was guessed, and it is
deliberately kept out of `health()`, where it would report a working installation as defective. The status is packaged,
versioned data (`atlas/data/arrangement_evidence.json`, the same boundary rule the rule cards follow), so verifying an
arrangement against a live installation retires its caveat by changing a record, never a resolver.

Evidence has a shelf life, and the record's pinned version is the tripwire that says so: an arrangement is verified
against one version of itself, the machine states the one it runs, and when the two differ every answer carries
`arrangement-version-drifted` until `docs/re-verification.md` has been walked. One comparison guards everything the pin
covers — parser grammar, path layout, shipped-build behaviour — the way `unverified-version` already guards a rule
card's per-core knowledge. Both sides must speak for it to fire: an arrangement whose machine states no version is not
compared, because a caveat from a comparison nobody made would be exactly the kind of unfounded claim the answer
guarantee forbids. Silence there means _no drift established_, and the usage guide says so to clients.

## The two tiers

The package has one consumer namespace and one tooling surface, and the split is deliberate rather than historical.

**Tier 1 — `import atlas`.** The two entry points, the aggregate over them, the handles they answer with, every answer
type, every vocabulary those answers speak (as types _and_ as constants, including the seam's `PathKind`/`ReadStatus`,
which answers carry), and one serializer per answer type. A client never needs a submodule; every name here is one it
can act on.

**Tier 2 — `from atlas.<module> import …`.** The machine seam (`atlas.machine`), the parsers (`atlas.retroarch_cfg`,
`atlas.esde`, `atlas.core_info`, `atlas.content_path`), the packaged-data loaders (`atlas.oddities`, `atlas.evidence`),
the read-result types, and the module-level resolver functions the handles wrap. Public, documented, and used by ports,
vectors and the test suite — but not consumer API.

Why the line falls there: a name in the top-level namespace reads as "the way to do this". `atlas.firmware_for_core` and
`installation.firmware_for_core` were both importable, took different arguments, and answered the same question — one of
them wrongly, for a consumer who picked by name. Tiering removes the choice rather than documenting it. The rule for
placing a new name: if a client acts on it, Tier 1; if it exists so a port or a test can reproduce the resolver, Tier 2.
`docs/architecture.md` draws the layers and says what to import from where.

## Consumption

| Consumer                           | Path                                                                                                                                            |
| ---------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| Python clients (Tender)            | import directly; vendor by copying — the release wheel unzips to the tree                                                                       |
| Non-Python clients (grout, argosy) | implement the resolver natively; prove conformance against the vectors — or run the `emu-atlas` CLI as a subprocess and parse the contract JSON |
| Consumers without any Python       | the release bundle: the CLI with its own pinned CPython, unpacked anywhere                                                                      |

`dependencies = []` is a contract, not an accident: zero-dependency pure Python is what makes vendoring a directory copy
— no compiled parts, no architecture question, no version conflicts inside a plugin bundle. And the copy is not bound to
its own name: a host's own parent package (`_vendor.atlas`) imports it whole and every question answers there.

## Vectors

The conformance vectors are the portable artifact: fixture machine in (files, dirs, symlinks, core answers — failure
states included), expected answers out. Vector files are schema-versioned; expectations are the canonical contract
serializations (`atlas/contract.py`) asserted with **exact equality** over every stable field — directories, root kinds,
holes, file sets with completeness, granularity identity, caveat codes _and_ data, health findings (codes and data alike
— a finding is a caveat). Structured fields are contractual; prose (sources, messages) is explicitly not. A port that
passes them demonstrably reads the machine the way the reference does. They are the contract for _resolver behaviour_ —
not a data set to re-ship — and each release publishes them as a versioned artifact.

## Vocabulary

**A question that names a system takes a bare name, one `(source, key[, version])` pair, or several pairs** (#784 D43,
D44, D49). Each installation has its own catalogue sources — ES-DE's names on every ES-DE frontend, RetroDECK's own
beside them on RetroDECK, the libretro database names its cores declare on a bare RetroArch — and a bare name is the
short form of a pair in the first of them. A pair in an own source is read live against the machine's catalogue, exactly
as spelled; a pair in any other source of the platform table below goes through the table into the own sources, exact
matches first, then the systems the pairs are a part of, then the systems they are wider than, and never a related one.
Several pairs are intersected the way the platform questions intersect them. Where that names one system the
installation holds, the question answers for it; where it names several, the question asks each as if it had been named
alone and answers the one answer they all give, naming no system (#784 D62–D65) — `platform_ids`, which answers about
the asked name's standing, asks none; where they answer differently, where it names none, or where the pairs conflict,
the question answers its empty or unknown form and a caveat says why, naming the candidates where there are several —
atlas picks none either way. An entry of such a shared answer asks its own placement questions of every candidate's
entry the same way: where they refuse alike it refuses with their reason — naming every candidate where the refusal
names the entry's system, as it stands where it names none — and where they differ with `system-ambiguous` (#784 D66,
D67, D69, D71). The first tier that names any system decides, held here or not; a later tier is never tried. A system
the installation does not hold, read live or reached through the table, is no system here (#784 D53) — a system atlas
names by a cited pair is held only where a core it is cited for is installed, and one an ES-DE catalogue declares
without an `<extension>` list or a `<command>` is not held, because ES-DE skips it wholesale (#784 D58); such a
declaration in the custom file shadows nothing, so a bundled declaration of the same name that ES-DE loads is the system
(#784 D59) — and the unknown form states as much about the catalogue as the resolved form would; the one exception is
`platform_ids`, the question about a name's standing itself, which keeps such a name as the system it spells with its
status `absent` or `disabled` — `absent` for a skipped one, which `systems()` and `rom_locations()` do not list either,
and no question that lists systems counts as declared (#784 D61). An answer about a system states the resolution beside
it, and the resolution states how it ended — resolved, unknown, ambiguous, unanimous or conflict — so a client branches
on that rather than on caveat codes. `savefile_location` takes a system only to key a core's recorded file set, so what
resolving it said leads its placement's caveats instead, and RetroDECK's `gamelist_selections`, whose answer has no
caveats, refuses a system that does not resolve to one. Every answer field that names a system is a `{source, key}`
pair. The source decides the route, so there is no fallback between them: a client whose vocabulary comes from another
source sends pairs, and one that read the installation's catalogue, or reuses a system an answer named, sends the name.
`atlas/data/system_ids.json` still lists the system names one catalogue declares (RetroDECK 0.10.9b), pinned by a test
that parses that build's file; #797 replaces it with the table.

_Settled (issue #784, cut #785):_ **one cited table maps the keys of every included source onto one another, and atlas
adds no vocabulary of its own.** Its unit is a _row_: one system at the finest distinction any source makes — the common
refinement of the sources' partitions, so ES-DE's `genesis`, `megadrive` and `megadrivejp` are three rows because ES-DE
keeps them apart, while RomM's `genesis` slug and Batocera's `megadrive` key each cover all three. A key maps to a set
of rows; two keys of one source for the same system (a renamed folder, a duplicate slug) are two keys on one row, and a
key no other source names is a row of its own, so "no key in any other source" is an answer. Rows are internal to the
loader: their working names appear in no answer, API, CLI output or vector.

A key covers each of its rows whole, unless a reviewed override says it covers only part of a row or overlaps it. The
relation of one source's key to the asked one follows from the row sets and those overrides together, and is stated in
the SKOS mapping names: `exactMatch` for the asked key itself and for a key covering the same systems whole,
`broadMatch` when the other key wholly covers the asked one and more (its vocabulary is coarser there), `narrowMatch`
when the asked key wholly covers the other (finer — several keys are a fact about that vocabulary, never uncertainty),
and `relatedMatch` otherwise: an overlap, as a romset has with a system, or two parts of one system. A row an override
declares a content subset of another (EmuDeck's `sneshd` of the SNES) is a part of that row in every answer. Each
relation is the inverse of the way back. A question takes `(source, key)` pairs; the answer gives, per pair and for the
intersection of all pairs, every source's keys with relation and citation, or `none`. The intersection carries how much
of each shared row the pairs cover together — whole only where every pair covers it whole — and its keys relate to that
composite by the same rule, so a whole key over a part the pairs mean is `broadMatch`. A pair the table does not hold is
`unknown`, stated with why: a key the source lacks, a key the table excludes on purpose with its recorded reason, or a
source the table does not include; keys compare exactly as their source spells them. Pairs that share no system are a
`conflict` naming them — atlas picks none. A bare folder name is the union of what every folder vocabulary means by it,
so a version stated with one is not applied, and the answer says so.

The sources are cited columns, each a pinned upstream with its licence and the owner's decision to ship it recorded in
`atlas/data/SOURCES.md`: ES-DE's system names and platform ids, RetroDECK's catalogue and EmuDeck's ROM folders, RomM's
slugs and folder aliases, the libretro database names the cores' `.info` files declare, Batocera, KNULLI and ROCKNIX,
and the IGDB, ScreenScraper and TheGamesDB ids. A server product's slugs are a source like any other — versioned and
cited, no longer an excluded namespace. Identifiers come only from projects that already republish them under MIT or
AGPL, never from the providers — the scraper ids from ES-DE's own scraper maps and RomM's ScreenScraper list (which adds
the ids ES-DE's map lacks, such as Doom and the CPS boards), the IGDB ids and slugs from RomM's IGDB platform list —
with their notices, and Wikidata (CC0) is a cross-check and a second citation, not the origin.
`scripts/generate_platform_table.py` derives every mechanical join from the pins and names its rule on each mapping; the
hand judgements sit in `atlas/data/platform_overrides.json`, each with a reason and anchored on a `(source, key)` pair,
and the loader applies them, citing a merge or a map by its anchors' own citations and whatever further evidence it
states. `scripts/check_platform_table.py` is the release check: every key placed or excluded with a reason, every row
classified by kind; the loader itself refuses an uncited mapping and a generated relation other than its key's row count
implies. Every single-key answer is recorded in a committed snapshot of its projection, so a regeneration that moves any
key's mapping fails until the snapshot is renewed in the same change.

Stability is promised for the sources' keys as they stand at the pinned versions and for the table version, nothing
else: every answer states the table version and, per source, the pinned version of each project its column is read from;
a pair's stated source version matches when it is one of them, and otherwise carries a caveat naming them. The table
version stays 1 until the first release that carries the table and counts every content change after it. The machine
half of the platform question — which of the named systems this installation declares — stays read live
(`systems_for_platform`, `systems_for_platforms`, `platform_ids`).

_Settled (item 20b, revised by #784 D20, D45, D46):_ the firmware route names systems the way the installation does. The
`systemname` map's values are pairs (map version 3, `atlas/firmware.py`, its re-pointed entries cited): an ES-DE name
wherever an ES-DE build names the system, and another source's key where none does — RomM's `ti-83`, libretro's
`BK-0010/BK-0011` and `Enterprise - 128`. An installation names a filed system by its own source where one key names it
there, and otherwise by that cited pair, whose emulators no catalogue can enumerate or deny, so they come from the
installed cores on every arrangement. On a bare RetroArch a core is named by its libretro database names, and one that
declares none by the pair `atlas/data/core_systems.json` cites for it, translated into libretro's key where the table
names exactly one; a tripwire holds those pairs against the deployed cores. No word is formed from a `systemname`: one
the map does not hold leaves the naming to the core (`system_source` `core`), and where nothing names one system the
file is filed under `_unknown`, a statement about the core. Two guards hold the map: every ES-DE value is an ES-DE name
and every other value a key its source holds in the table, and the recorded evidence joins (fullname,
catalogue-launches-core) are re-run against the deployed `es_systems.xml`.

## Settled decisions

- **Atlas is forward-only, and reverse lookup is a non-goal.** Every question runs content → placement. The inverse —
  "which ROM owns this save file?" — is not a missing feature, it is one atlas would have to guess at: it means reading
  a directory and attributing each name to a content item, and a core that names saves after anything but the ROM stem
  (a disc's product id, a shared memory card serving every game of a system) makes the attribution undecidable from the
  file alone. The recommended route inverts the forward answer instead: a client walks the library it already knows,
  asks each item where its save goes, and keeps `{placement → item}`. That index is exact for everything the client
  holds and silent about everything else, which is the honest shape of the answer. Atlas will not ship it, because the
  library it would need to walk is the client's, not the machine's.
- **File metadata on placements is the client's job.** A placement names files; it never carries their mtime, size or
  hash. Those are one stat — or, for a hash, a full read — per named file, on answers that mostly do not want them, and
  the seam prices the two separately for that reason (`file_size` stats, `file_digest` reads). Clients that want their
  reads to go through the same seam in tests use `Machine.file_size` / `Machine.file_digest` directly.
- **Summary fields are earned, not decorative.** A subject — a whole answer, or one entry of one — carries a summary
  only where the client's _first_ question is a fact that subject itself establishes. Three do: "is this installation
  ok?" (`Health.ok`), "is everything this core needs in place?" (`CoreFirmware.requirements_met`), and "is this one file
  usable?" (`FirmwareRequirement.satisfied`). The shape follows what can be established — a plain yes/no where the
  question is always answerable (health is ok exactly when there are no findings), yes/no/**unknown** where it is not
  (an unreadable declaration, an unverified digest: `None` says so rather than guessing green). Nothing gets a summary
  that merely restates the field which _is_ the answer: the placement's `dir`, the catalogue's entries and refusal
  codes, an identification's `identity`. A second spelling of the same fact has to be co-maintained through every
  grammar change, and the day the two disagree the client believes the summary.

  A summary judges by **combining** fields — `satisfied` is `found` and `checked` and `identity` and `need` read
  together — which is what earns it a place beside them. Three kinds of boolean are therefore _not_ summaries and are
  not governed by this rule:

  - **Run facts** — what this run did, not what the subject is: `hash_checked`, `CoreEnumeration.listed`,
    `Catalogue.read`, `FirmwareContext.cores_read`.
  - **Field qualifiers** — a claim about one field's contents: `FileSet.complete` says the list is closed, not that the
    placement is good.
  - **Field projections** — a lossy boolean spelling of _one_ richer field, kept beside it because it is the branch most
    clients take, with the richer field staying authoritative. `FirmwareRequirement.present` projects `found`: a
    directory at the destination is not a missing file, so `found` carries the path kind and `present` answers the
    common question. A projection collapses one field; a summary combines several, and that is the test for which a new
    boolean is.

  The categories are exhaustive by measurement, not by intent: every boolean and tri-state member of the exported answer
  types falls into one of the four.

- **Resolver, not knowledge base.** "Static lists are the trap" applies to atlas's own data as much as to wiki path
  lists. The plan to ship extracted `library_name` tables as package data is rejected for the same reason it was
  rejected for everyone else: it drifts. Live reads through the seam replace every table whose content exists on the
  machine.

- **Python reference + vectors; no native core.** The original reasoning ("the rules are small") did not survive the
  research — the rules are not small. The decision survives on the other leg, now stronger: atlas is the wrong shape for
  a C ABI (callback FFI across the seam, string ownership, variable-length results), and more rules across an FFI
  boundary make that worse, not better. Ports reimplement the resolver and prove themselves against the vectors; the
  known consumers confirm the model (Tender imports the Python package directly; grout/argosy would have had to build,
  bind, and callback into a C library on ARM/Android anyway). Revisit only on a concrete drop-in request.

- **No cross-installation fall-through.** Unchanged: a RetroDECK install with no own `retroarch.cfg` gets RetroDECK's
  defaults, never a coexisting install's cfg.

- **Never guess.** Distinct states for "caller fills this hole" and "atlas does not know". Degradation is always
  explicit: missing reference config → deviation check omitted; unloadable core → `library_name` unknown; absent
  catalogue → caller names the core. No answer is ever invented to keep a field non-empty. The converse binds equally: a
  value RetroArch itself resolves is never reported as unknown. An absent `system_directory` is the case that taught it
  — RetroArch seeds the platform default before reading a config, so both the card route and the firmware route resolve
  it and answer; only a key cleared to nothing refuses, because what a core is handed then depends on the run.

- **`.info` is never a path source.** `corename` ≠ `library_name` for 27% of the cores RetroDECK 0.10.9b installs that
  load and declare a `corename`; the bsnes variants would split one real save directory into three fictional ones.
  `.info` serves capability and firmware-declaration queries only — never a save path.

- **Firmware splits at the boundary rule; installer-step knowledge is bonus.** Which files a core wants _is_ on the
  machine (`.info` `firmwareN_path`), so it is read live and never shipped. What a correct file's bytes are is not on
  the machine, so the identity table belongs in atlas, versioned and cited. Whether firmware needs an installer run
  instead of file placement is useful but omittable.

## Settled since the rewrite

- **Seam signatures**: explicit operation outcomes (`ReadResult`, `PathKind`) — see "The machine seam".
- **Distinct probe-failure reporting.** `read_core` answers a status per way a core probe comes back, each decided by
  one thing the seam observed: a `.so` that will not `stat`, no interpreter to launch a probe under, a spawn the system
  refused, the loader's own refusal, a crash by signal, the timeout, and a run that ended by itself naming no core. A
  crash or a hang after the core named itself is an answer, because the probe prints that line before it takes the risk.
  `query_core` is unchanged — a resolver acts on the core's answer and every absence of one is the same unknown to it —
  and the distinction reaches a client as `core-unqueryable`'s enumerated `reason`, refused at construction outside the
  vocabulary. It is a seam status rather than a resolver's reading of process state on purpose: read in the resolver, a
  fixture machine would report the test host's interpreter while the fixture described another machine, and message
  prose is non-contractual, so no vector would ever catch it (#412).
- **Health representation**: a structured value on the handle (issue caveats with stable codes), mirrored into placement
  caveats.
- **Vector encoding**: schema-versioned files; whole machines including read-failure states; exact-equality contract
  serializations.
- **Consistency model**: handles are live; within one query every governing source is read exactly once and all
  decisions derive from that snapshot.
- **Firmware is emulator-centric.** A requirement is one `(core, declared file)` pair: the core decides the expected
  name and the absolute destination, the packaged identity decides whether what lies there is right. `need` (`required`
  / `optional`) and `checked` (`verified` / `mismatch` / `unchecked` / `unknown` / `not-comparable` / `unrecognised` /
  `refused` / `unread`) are independent axes, and neither `unchecked` vs `unknown` nor "core needs nothing" vs "core
  unknown" may collapse — the second pair is told apart by `installed` plus a caveat, never by list length. A file
  nobody declares is not a requirement at all; it is an `UnclaimedFile`, identified by **content**, and save data the
  rule cards claim never appears there. Hash checking is opt-in (`verify=`): policy and caching belong to the caller,
  not the library.
- **A packaged identity says what kind of thing it is, and that decides what a difference means.** 24 of the 388
  identities are archives — MAME romset sets, plus data packs and program jars released and versioned with the project
  that builds their core — whose whole-file hash pins one packaging of one version, so bytes that differ from it are the
  ordinary state of a correct file. Those entries carry `kind: archive` with the reason their bytes move, and a
  difference answers `not-comparable` with no verdict rather than `mismatch`; an exact hit still verifies, because a
  positive establishes what a negative cannot. The statement lives in the table with its own provenance and reviewed
  date — never in a run-time guess from the file extension, which is a container format and not a claim about a file's
  role.
- **A requirement says when the file at its destination is the distribution's own copy.** RetroDECK's RetroArch
  component prepare copies whole trees into the firmware root — Dolphin's `Sys`, blueMSX's machine ROMs, the PPSSPP
  assets — and a file that arrived that way is restored by that same prepare, and some of them (Dolphin's
  `codehandler.bin`) no firmware library carries at all, so a consumer's "delete this BIOS" action must not treat it as
  the user's. The world-knowledge half is the narrowest possible: `distribution_supplied.json` records only which trees
  and files that one component's script copies, read line by line with a `file:line` citation each, and every statement
  then rests on an equality read off the machine — the shipped file and the placed file are hashed. Unlike the wiring
  table beside it the version pin is provenance rather than a gate, because a table that has fallen behind a release
  under-reports and the equality behind a statement it does make was still measured; the one thing a stale entry can
  still get wrong is the repair it implies, if a release stops copying a tree it goes on shipping. Nothing is stated for
  a file that differs from the shipped one, for a destination no entry covers, or for a distribution atlas has read no
  copy step for. Which other components write into that root is ROADMAP section 6's open point.
- **A derived system assignment is stated, not hidden.** Only the per-file override table knows which machine a firmware
  dump belongs to, and it is `[D]`, deliberately incomplete, and not to be completed by hand — boot-ROM variants arrive
  with every core release. Everything else files a file by what its whole _core_ is called, which holds exactly while
  the core covers one system, and the `.info` says when it does not: `database` names every system the core serves. When
  a declaration falls back on a multi-system core, the answer carries `system-assignment-derived` naming the exact
  files; a core with no `systemname` at all is a different state with its own code. `database` is that signal, and it is
  also a name since #784 D46 and D50: a bare RetroArch names a core by it, and an ES-DE frontend translates it through
  the platform table where the `systemname` map holds none, so the second vocabulary is mapped by the table rather than
  by a hand-kept list of the same size.
- **An empty answer says which kind of empty it is.** `system-unknown` means nothing here covers that system — a name
  the installation's catalogue does not declare, or pairs that name none of its systems; pairs naming several that
  answer differently, or conflicting ones, say so with `system-ambiguous` and `system-pairs-conflict` instead. Where the
  subject _is_ covered, an empty requirement list has three further reasons and each carries its own code, because each
  is a different instruction: `no-firmware-declaration` — every declaration source was read and none names a file, so
  the absence is established; `no-firmware-requirement` — firmware is declared here and none of it became a requirement
  (refused, or outside the enumeration its own core performs), so the per-emulator entries say which file went where;
  and `firmware-declaration-unknown` — what is declared could not be established at all, because the enumeration did not
  happen or nothing in it could be read. One code for several of these would read as the mildest of them: "nothing
  needed" where the right instruction is "you asked in the wrong vocabulary", or worse, where the truth is that atlas
  never got to look. That last one is the rule behind the split: a claim about the machine requires that the enumeration
  was actually read, so a failed catalogue read, an unresolvable `.info` directory, or a core the catalogue names and
  the installation does not ship may never be turned into "nothing here declares that". The answer-level line exists for
  what the per-emulator entries cannot say: where every listed emulator was read and simply declares nothing, each entry
  already answers that with `declaration="read"` and an empty list — exactly as the per-core route does — and the answer
  adds nothing.
- **`requirements_met` is the number a client renders, so atlas states it.** It is `true` only when every required file
  is there _and_ nothing established contradicts it — a present file with the wrong bytes makes it `false`, and one
  whose identity could not be established makes it `null`. `satisfied` per requirement and `requirements_met` per core
  are both in the contract for one reason: a consumer deriving them from `need` and `present` gets the mismatch case
  wrong, which is exactly how a verified-broken BIOS reads as all-clear. It judges every declaration that states files —
  one read off the machine and atlas's own packaged card alike — and the three that state none (`unreadable`, `absent`,
  `unsupported`) answer `null` because they are named, never because an inequality left them there.
- **The requirement list is the emulator's statement; the verdict beside it is atlas's, and it reads world knowledge.**
  Every `need` is `firmware<N>_opt` inverted and stays whatever the core declared, but where something beside the row
  already states what the launch needs — a route's alternatives group, or the packaged table excusing the core on the
  system the question names — and then only to `optional`. But the format has no way to say "this machine does not start
  without one of these", so a core that knows its system needs a BIOS can only mark every image optional, and the
  faithful reading of that declaration reports nothing missing over a system that will not boot. The missing half is
  about the **system**, is written nowhere on the machine, and is therefore packaged, versioned and source-cited like
  every other piece of world knowledge (`atlas/data/system_firmware.json`). `system_firmware` states it per core — four
  values plus `null`, which means nothing is recorded about that system and never that nothing is needed — and
  `requirements_met` folds it in: a system that cannot run without an image, a core the table does not excuse, and no
  declared image in place is `false`. An exemption the table scopes to some of a core's systems holds only on a question
  naming one of them — PUAE starts the Amiga computers on its AROS kickstart and not a CD32 — so one core's verdict can
  follow the system asked about, and `firmware-core-substitute` names the substitute on every answer about such a core.
  The `system-firmware-world-knowledge` caveat marks the cores where the table stated something, carrying the system and
  the evidence level (`verified` or `derived`) and nothing else, because a derived field that starts crossing the
  read/world-knowledge line silently is the same defect one layer up. It stays off an `open` system, whose whole content
  is already the field value beside it.
- **A requirement list is a conjunction, and alternatives say so as data.** Where an emulator reads exactly one of
  several files per launch — DuckStation's per-region BIOS keys, switched on the console region the running disc sets —
  the entry is a `FirmwareAlternatives` group, its options full requirements each carrying the `regions` whose launch
  they serve, disjoint across the group. A reader selects the one file a launch needs from data alone; stating the files
  as sibling `required` requirements would claim a conjunction that is not there, and only prose would correct it. The
  group's `satisfied` is the three-valued lift over the unread selector: all options met, none, or mixed — and
  `requirements_met` folds it in through exactly that.
- **Every path outcome stays distinct.** A file, a missing file, a directory in the way (nothing can be placed there),
  and a path that could not be looked at are four answers, not two. `present` is therefore `true`/`false`/`null`, and
  the seam's own rule holds: a present-but-broken state is never reported as absent or healthy. Declared paths are
  bounded to the firmware root — `firmwareN_path` comes out of an editable config and drives every read that follows, so
  one that climbs out is refused and stated rather than followed. The bound is on the declared place: a file there that
  is a link leading out of the root is followed to its target, where the core reads it, and stated as such. The scan for
  unclaimed files is bounded to the same subtree and, by the seam's glob rule, does not see leading-dot names: dot-files
  in a firmware tree are tooling residue, and leaving them out is a decision, recorded here so it is not mistaken for a
  gap.

## Open questions

- The catalogue API when multiple frontends coexist on one EmuDeck install.
- Whether an archive's _contents_ can ever be compared member by member. The fifth `checked` value settled the
  whole-file question; going further needs a source that states which ROMs a correct set holds, and `System.dat` carries
  one md5 per name and no member list.
