# How to use atlas

A practical guide for plugin and tool developers. It shows the standard query pattern, every question atlas answers
today, and how to chain queries into the flows a save-sync client actually runs. The spec behind it is `DESIGN.md`; this
document only shows usage.

## Getting it

Atlas is pure Python with zero runtime dependencies (`dependencies = []` in `pyproject.toml` is a contract, not an
accident) — vendoring is a directory copy:

```bash
pip install --target py_modules/ /path/to/emu-atlas   # vendoring into your own tree, from a checkout
# or, for development:
pip install -e .
```

```python
import atlas
```

Everything a client needs is in that namespace: the entry points, the handles, the answer types, the vocabularies and
the serializers. The machine seam, the parsers and the packaged-data loaders are port and tooling surface and live in
their own modules (`from atlas.machine import FixtureMachine`) — `docs/architecture.md` has the map.

### Vendoring under a parent package

A host that keeps foreign code inside its own package does not need `pip` at all — the copy is the install. Take the
`atlas/` directory out of the release wheel (a wheel is a zip of the installed tree: unzip it, copy `atlas/`) or out of
the repository at the release tag, place it under a parent package of your own, and import it there:

```
py_modules/
    _vendor/
        __init__.py     # empty — an ordinary package is all it takes
        atlas/          # the copy, unmodified
```

```python
from _vendor import atlas
installations = atlas.detect(home=home)
```

Every question answers under the new name, and the parent's name and depth are yours to choose (`myplugin._vendor.atlas`
works the same way): no module imports the package by its own name, and no packaged-data read anchors on the literal
`atlas` — the imports are relative, the data reads anchor on the package's own location. That is a tested property, not
a convention — `tests/test_relocation.py` holds both halves, sweeping the shipped source for the self-naming shapes and
importing a copy under a parent package in an interpreter that provably cannot see an installed `atlas`.

The copy also runs on the host's interpreter, and a frozen runtime is not a whole interpreter: a PyInstaller bundle
ships the stdlib modules its build analysis reached, so availability there is a per-module question rather than a
per-version one. Decky Loader's bundle, where the first consumer's backend ran, carried `pyexpat` but not the
`xml.etree` wrapper around it, and atlas, which imported that wrapper, failed there at import time (issue #339). Since
v0.5.1 the XML reads go through `atlas/_xml.py`: the same expat ElementTree itself parses with, in ElementTree's shape.
Zero runtime dependencies is one half of "a directory copy runs where the consumer runs"; keeping atlas's own stdlib
surface small is the other.

### Proving the copy against a release

A directory copy carries no dist-info to ask, so the package states its own version:

```python
atlas.__version__     # equal to pyproject.toml's version at the release tag, e.g. '0.4.0'
```

The attribute cannot drift from the tag: release-please rewrites the `atlas/__init__.py` line at release time (the
`extra-files` entry in `release-please-config.json`), `tests/test_version.py` fails whenever that line and
`pyproject.toml` disagree, and CI's package job installs the built wheel into a clean venv and compares the recorded
distribution version against `pyproject.toml`.

File-level integrity comes from the release's `SHA256SUMS` manifest: beside the attached artifacts it lists every file
inside the wheel by the path it has in the wheel archive (`atlas/contract.py`, `emu_atlas-X.Y.Z.dist-info/METADATA`). A
partial copy — `atlas/` alone, no dist-info — verifies file by file, run from the directory that contains `atlas/`:

```bash
sha256sum -c --ignore-missing SHA256SUMS
```

`--ignore-missing` skips the manifest entries you did not copy; every file you do hold must match its digest, and one
edited byte fails the check. So it proves the files you hold are the tag's — not that you hold all of them: a file
missing from the copy is skipped, not flagged.

### The zstd codec under a host's own packaging

Three reads an answer makes are capability-gated, all into one image: EmuDeck deploys ES-DE as an AppImage, the
frontend's bundled `es_systems.xml` and `es_find_rules.xml` are sealed inside it, and atlas opens the image itself
wherever the runtime has the image's zstd codec —
[the catalogue section](#which-emulator-would-launch-this-the-catalogue) and
[the launch answer](#does-it-start-and-with-what--availability-launcher-core_path) say what changes when it does. The
third is the build the image's `usr/bin/es-de` states, which gates EmuDeck's
[`launch_command`](#what-would-the-frontend-run--launch_command): a command is taken apart only for the ES-DE build
atlas's reading is pinned to. Without the codec that build is not read, and a startable entry's command is refused with
`frontend-build-sealed` — the capability is the runtime's, never the machine's — while `frontend-build-unpinned` stays
for a build that was read and is not pinned, or one the binary does not state. The launch tripwire reads the same build.
Those reads are the codec's only consumers: the resolver asks for AppImage contents of EmuDeck's ES-DE alone
(`atlas/installations.py`), gzip images decompress everywhere through the stdlib, and a consumer asking only RetroDECK —
whose ES-DE lives in its Flatpak as plain files — never reaches the codec at all. On Python ≥ 3.14 the stdlib's
`compression.zstd` answers the probe on its own, and a host that registers nothing needs nothing below.

On 3.12 and 3.13 the codec has to come from the host, and a host that vendors the backport under its own parent package
imports it as `_vendor.backports.zstd` — neither name the probe tries. As shipped, `backports.zstd` 1.7.0 does not
import under another parent at all: its `__init__.py` and `_zstdfile.py` import their own package by its absolute name
(`import backports.zstd._zstd as _zstd`, `from backports.zstd import _streams`), so a literal copy under `_vendor` fails
with `ModuleNotFoundError: No module named 'backports'`. The host makes those self-imports relative first
(`from . import _zstd as _zstd`, `from . import _streams`).

How far that edit reaches, measured against the 1.7.0 wheels for CPython 3.12 and 3.13, each under its own interpreter
(the two carry the same Python files): importing the package for `decompress` runs five absolute self-imports, three in
`__init__.py` and two in `_zstdfile.py`, and each one is needed — leaving any one absolute fails the import. Each wheel
holds 31 such lines in 13 files; the other 26 run only when their feature is used (the lazy `register_shutil` import in
`__init__.py` and `_shutil` itself, the CFFI fallback in `_zstd.py` and `_cffi/`, `tarfile`, `zipfile`), and a host that
makes all 31 relative has the whole package. Those numbers are 1.7.0's, so a later wheel is counted again before it is
vendored — atlas ships no copy of the backport, and nothing in its own tests notices when they move.

Then the host hands the module over, before the first atlas call:

```python
import importlib
import atlas

atlas.register_zstd_provider(importlib.import_module("_vendor.backports.zstd"))
```

Every zstd AppImage read in the process then goes through that object, ahead of both names the probe tries. It is
duck-typed on `decompress(bytes) -> bytes`, so atlas imports nothing and gains no dependency, and anything else, `None`
apart, is refused with `TypeError` at the registration, where the caller can still see what it handed over. There is one
slot: the last registration wins, and `atlas.register_zstd_provider(None)` clears it. `atlas.zstd_provider()` says which
provider zstd images go through here and by which route — or `None` where no provider resolves at all. Otherwise the
result is an `atlas.ZstdProvider`: `name` is the registered object's own name, or the name the probe imported it under,
and `registered` says which of the two it was.

The case this seam was built for is the first consumer's runtime at the time: its backend ran under Decky Loader 3.2.6,
a PyInstaller bundle embedding CPython 3.11 that ran a plugin backend as a re-exec'd child of that same binary — a
frozen host on an interpreter without `compression.zstd`, where the codec could come only from the host's own packaging.
That consumer measured the runtime side on its own bundle and published what it found
([danielcopper/romm-tender#1660](https://github.com/danielcopper/romm-tender/issues/1660#issuecomment-5481535804)) —
that consumer's measurement on that consumer's runtime, not a result verified here.

atlas itself neither ships nor imports the backport: the probe is discovery, not a dependency.

### The core probe under a frozen host

One read needs a second process. `library_name` — the value that names sort-by-core save directories and the override
directory — lives only in the core binary, so atlas loads the core and asks it, in a child process, because cores crash.
That child is a Python interpreter running `atlas._core_probe`, and atlas starts one only where it can name an
interpreter to start.

A **frozen** host is one whose program embeds the interpreter instead of being one. PyInstaller, cx_Freeze and py2exe
all build such a program, in one of two shapes: a single self-extracting binary, or a directory holding a launcher
beside the runtime it needs — the one-directory shape is PyInstaller's default, the only mode cx_Freeze has, and what
py2exe produces unless told otherwise. The shape does not matter here; what matters is that in both of them
`sys.executable` is that program and not an interpreter, so its bootloader ignores the arguments that name the probe and
the core and starts the program a second time. That is the shape of a plugin host whose loader is frozen while its
vendored copy of atlas sits on disk beside it as plain files, and where such a host runs as a long-lived service, the
second launch is a second copy of the whole service — started, in the worst case, by a question as innocent as where a
save file lives.

So atlas checks before it launches, and it never searches. The interpreter is decided in three stages:

1. the absolute path a host registered;
2. otherwise `sys.executable`, but only where the running program is plainly a Python interpreter — no `sys.frozen`, no
   `sys._MEIPASS`, a `sys.executable` that passes the same shape rule a registered path does (`PYTHONEXECUTABLE` can
   make it a bare name or a relative path), and a file name starting with `python`;
3. otherwise none, and then **no process is started at all**: `query_core` answers _unknown_ for every core, and the
   answers that would have used it say so. A placement carries `core-unqueryable` and may keep a `<library_name>` hole.
   The packaged knowledge about a core's saves is lost with it, because which build is installed was never established,
   and that loss is stated as `core-generation-unestablished`: a core whose recorded deviation from the standard layout
   atlas carries does not get that deviation applied, and a core whose recorded save files atlas carries does not get
   those either, so the answer names no files. A host deciding whether to register is deciding exactly this.

A frozen host hands over a real interpreter before the first atlas call:

```python
import atlas

atlas.register_core_probe_interpreter("/usr/bin/python3")
```

The child runs this copy's own probe: its file by path and isolated (`-I`), so nothing else of atlas is imported, or,
where the copy has no files on disk, the module by name with this copy's location ahead of `PYTHONPATH`. A foreign
interpreter is therefore not a poorer answer — it loads the same core and returns the same name, version and options.
The path must be absolute, and it must be one the operating system can actually be handed. Absolute, because the spawn
resolves a bare name through `PATH` and a relative one against the process's working directory — two lookups, both
guesses about the machine atlas does not make anywhere. Handed to the operating system, because a path it cannot take
makes the spawn raise a `ValueError` where an unusable path raises `OSError`, and only the second degrades to _unknown_;
the first would escape the question. Two spellings are known to do that, failing at different layers: a lone surrogate
cannot be encoded at all, and a NUL byte encodes cleanly and is rejected by the spawn itself. A surrogate-escaped byte
such as `\udcff` is neither — that is how Python spells a filesystem byte that is not valid text, a real machine can
hand such a name back, and it is accepted and degrades like any other path that does not run. The same rule applies to
the derived stage, so neither stage can put into the spawn what the other would refuse. Anything else, `None` apart, is
refused with `TypeError` at the registration, where the caller can still see what it handed over. Whether the file
exists is deliberately not checked — that is the machine's business at probe time, and a path that does not run yields
the same _unknown_ every other probe failure yields. There is one slot: the last registration wins, and
`atlas.register_core_probe_interpreter(None)` clears it.

`atlas.core_probe_interpreter()` says which interpreter a probe would run under and by which route — or `None` where
none would, which is the diagnosis when every core comes back unqueryable. Otherwise the result is an
`atlas.CoreProbeInterpreter`: `path` is the registered path or the derived one, and `registered` says which of the two
it was.

The second stage narrows honestly rather than cleverly. A PyPy build, or any interpreter whose file is named something
else, fails the test and loses probing until it registers its own path. That is the trade taken on purpose, and the two
directions it can be wrong in are not symmetrical: every way the test is too narrow costs a probe and nothing else,
while the name check is what keeps the too-wide direction rare — a host that embeds an interpreter, sets neither marker
and is itself named `python…` would pass the test and be launched. If that is your host, register a path.

## The standard query pattern

Every query follows the same five steps:

```python
installations = atlas.detect(home="/home/deck")   # 1. find what is installed
inst = installations[0]                           # 2. choose a handle — or ask all of them (see below)
health = inst.health()                            # 3. check health before trusting answers
answer = inst.savefile_location(core_so="mgba_libretro.so", content_path=rom_path)   # 4. ask the handle
for caveat in answer.caveats:                     # 5. read the caveats — always
    handle_or_log(caveat.code, caveat.data)
```

Step 2 is the caller's, and it is optional: atlas never picks a winner, but it will ask every installation for you and
label each answer with the handle it came from — see
[Choosing is optional](#choosing-is-optional--ask-every-installation).

Rules that hold for every answer:

- **Answers are frozen value objects.** Fields are data, not behavior; serialize any answer to plain JSON with the
  matching function in `atlas.contract`.
- **Caveats are the degradation channel.** Every stated limitation arrives as a `Caveat` with a stable `code` (part of
  the API contract — branch on it), machine-readable `data`, and a human `message` (not contractual — log it, never
  parse it). An answer without caveats is as good as atlas can make it; an answer with caveats is still an answer, just
  with stated limits.
- **A hole is not an unknown.** `needs` lists holes _you_ fill: `content_dir` from the content at hand, `library_name`
  when the core could not be queried, and `save_id` when the core names the save after the content's own id, or picks a
  game's files by it (Dolphin's GCI folder). Two more appear only on a content-less question about a core whose card
  keys a directory on the content — `rom_stem` (prboom names its save directory after the content's stem) and
  `content_dir_name` (the vitaquake2 family names it after the content's directory); name the content and the resolver
  fills both itself. One hole no content can fill is `cwd`: a `working_directory`-rooted answer (DeSmuME 2015 writes
  relative to wherever RetroArch was started) is the `<cwd>` template, and only the launcher knows that directory — so
  the launcher hands it in. `cwd=` takes the folder the launch will use, as an absolute host path (atlas translates
  nothing into a sandbox), on `savefile_location` and `savestate_location` — asked of a handle, of a catalogue entry or
  of `EveryInstallation` — and on `firmware_for_core`, `firmware_for_system` and `firmware_inventory`;
  `identify_firmware` takes none. The answer is then an ordinary one: the template filled, `cwd` gone from `needs`,
  `save-dir-launch-dependent` and `firmware-path-launch-dependent` no longer stated, and the place read like any other —
  a dead link or a missing `.sav` says what it says at an absolute path. That covers DeSmuME 2015's saves; a relative
  `savefile_directory` or `savestate_directory` in any layer — the global cfg, an appended file, an override — which
  RetroArch opens from its own working directory, because it expands only a leading `~` or `:`
  (`file_path.c:1066-1101`): with `cwd=` the folder is joined to it and tested and read as the absolute folder it then
  is — on RetroDECK the `cwd` is read inside the sandbox, where the process starts in it only if the sandbox shows that
  directory and otherwise in the sandbox's home, which `cwd-hidden-in-sandbox` states, while a `cwd` the sandbox model
  cannot tell is read as the host's beside `save-directory-visibility-unestablished` — and without it the root is
  `<cwd>/<value>` beside `save-dir-launch-dependent` (`key` and the relative `path`), its directory test left to the
  launch — a `~` value no `HOME` expanded is one of them; the hole and the rider ride only an answer built on that save
  root, so a card that keeps the save in the system or the content directory answers without either; a texture or mod
  tree that hangs off such a save root keeps the `cwd` hole as well, which you fill yourself, since those questions take
  no `cwd=`; xemu's relative hard-disk image (its saves and its snapshots), EEPROM, boot ROM and flash ROM; melonDS's
  relative save and state paths; MAME's states where the command states no `%STARTDIR%` (one it states outranks yours),
  a relative `-inipath` searched below the folder included; the MAME core handed its own paths
  (`mame_mame_paths_enable`), whose relative save trees become `save-root-redirected` below the folder; and Dolphin's
  GBA cartridge save beside a relative cartridge path. On RetroDECK, DeSmuME 2015's root and the MAME core's trees read
  the `cwd` inside the sandbox the way a relative save folder does: below the sandbox's home where the sandbox does not
  show the `cwd`, beside `cwd-hidden-in-sandbox`, and below a `cwd` the sandbox model cannot tell read as the host's,
  beside `save-directory-visibility-unestablished`. One answer that depends on the folder does not take it yet: PUAE
  asks whether an archive member's bare name is a directory, which resolves against RetroArch's working directory, and
  atlas assumes no directory of that name is there; #597 covers it. A value that is not an absolute path, the empty
  string included, raises `ValueError` at the call; a question whose answer does not depend on the folder ignores it and
  answers byte for byte as without it, so a launcher may pass it on every such question. And `region` is the hole a
  region-keyed standalone answer keeps: which of Dolphin's per-region GameCube trees a game saves into is the disc's own
  region field, which atlas does not read out of content — a caller with metadata (a library server knows its games'
  regions) fills it and narrows the `<region>` template to one tree, while the groups list every tree either way. Every
  hole is filled from the content or the launch — a value the configs state is never one, because you could not supply
  it either; atlas resolves those itself or states a caveat. Holes are not confined to the directory: a declared file
  set can be a template too. An unknown is something atlas refuses to state — it never guesses to keep a field
  non-empty. And a declared **emptiness** is a third thing, distinct from both: a placement with
  `file_set.state == "declared"` and no files says no separate save file exists. When the `save-inside-content` caveat
  rides beside it (quasi88 writing straight into the loaded disk image, hatari writing a floppy back into its own file
  at eject), the loaded content file itself takes the writes — atlas will not hand you the ROM under a second name, so
  what to make of a content file that doubles as the save (back it up, copy it, leave it) is your decision, made on
  `atlas.CAVEAT_SAVE_INSIDE_CONTENT`. Its harder sibling is `atlas.CAVEAT_SAVE_WRITES_DISCARDED` (hatari with write
  protection on): the same declared emptiness, and this time it is the whole truth — nothing anywhere keeps the
  progress, and the granularity block beside it says which switch would change that. Branch on `atlas.HOLE_CONTENT_DIR`
  / `HOLE_LIBRARY_NAME` / `HOLE_SAVE_ID` / `HOLE_ROM_STEM` / `HOLE_CONTENT_DIR_NAME` / `HOLE_CWD` rather than the
  strings, the way you would on any other closed set here: every one ships per-value names beside its tuple
  (`atlas.ROOT_SAVEFILE_DIRECTORY` … in `atlas.ROOT_KINDS`, `atlas.GRANULARITY_SHARED_CARD` … in `atlas.GRANULARITIES`).
- **Handles are live, and worth keeping.** Every query re-reads its sources — that is what makes asking twice a drift
  check. The core probe is the one read that can be remembered instead, and only two things are: a core that answered,
  and whatever a probe that had to be killed at the timeout came back with. Both are kept per machine object under the
  `.so`'s path, mtime and size. Every reading from a probe that ended on its own is asked again, and so is a core no
  interpreter could be launched for — on purpose, because the reason can be gone by the next question: where a placement
  carried `core-unqueryable` for want of a host library, the core answers with its `library_name` once that library is
  installed, on the same machine and without a new one. The key is metadata rather than content, so a rebuild moves the
  mtime and is read again, while a replacement that preserves mtime and size (`cp -p`, a timestamp-normalising deploy)
  keeps the key. What is left to you is lifetime. That memory lives on the machine behind the handles, and both entry
  points build a fresh machine whenever they are handed none — `atlas.detect`, and `atlas.every_installation`, which
  calls `detect` for you — so re-detecting, or re-aggregating, for every question pays every probe again, including the
  fifteen seconds atlas waits out a core that hangs. Keep the installations one `detect` returned and they share its
  machine; or construct your own (`from atlas.machine import RealMachine`) and pass it as `machine=` to either entry
  point.
- **Pass `home` explicitly.** The caller knows which user it serves. A backend running as root must pass the target
  user's home; `os.path.expanduser("~")` is only correct when the process runs as that user.
- **Arguments follow one rule: the question's subject may be positional, everything else is keyword-only.** The subject
  is what the question is _about_ — the system in `emulators_for("n64")` and `firmware_for_system("gba")`, the core in
  `firmware_for_core("mgba_libretro.so")`. Modifiers never are: `verify=`, `content_path=`, `core_so=`, `cwd=` on
  `savefile_location`, and the digests on `identify_firmware` all read as noise at a call site without their names.
  Passing a subject by keyword keeps working — the rule permits positional, it does not demand it.

## Finding installations

```python
installations = atlas.detect(home="/home/deck")
for inst in installations:
    print(inst.kind, inst.kinds, inst.root())
# retrodeck ('retrodeck',) /run/media/deck/Emulation/retrodeck
# emudeck ('emudeck', 'bare_retroarch_flatpak') /home/deck/Emulation
```

A machine can carry several arrangements at once; each answers only for itself (no cross-installation fall-through).
`kinds` can carry more than one description — EmuDeck _is_ a configured RetroArch Flatpak, so its handle claims both. An
empty list means nothing was detected.

### A standalone Eden AppImage — `eden_appimage`

Eden, the Switch emulator, is often run as the one AppImage the user downloaded, with no frontend around it. atlas
detects it as its own arrangement, `eden_appimage` (`atlas.EdenAppImage`, last in probe order):

```python
installations = atlas.detect(home, eden_appimage="/home/deck/Applications/Eden.AppImage")  # named
installations = atlas.detect(home)  # searched: ~/Applications, ~/AppImages, ~/Emulation/tools, ~/.local/bin
```

A named AppImage wins and is the installation whether or not it is there — a named file that is missing is a handle
whose health says `marker-missing`, and a relative name raises `ValueError`. Unnamed, a file named `eden*.appimage`
(case-insensitive) in one of those folders is found; several found are never picked between: the health states
`appimage-ambiguous` with the `appimages`, the entry is `unestablished` for that reason, and the launch refuses — name
the one that runs. `every_installation` takes the same keyword.

There is no catalogue to read, so the handle answers `switch` with one entry of its own: `kind` `standalone`, `label`
`Eden (AppImage)`, `emulator` `EDEN` (ES-DE's own name for the emulator, so it joins a frontend's Eden entry),
`startable` with the AppImage as its launcher. Its `launch_command` is the AppImage with `-f -g <content>`
(`program.variant` `appimage`), no environment, an empty `distribution_environment`, and the AppImage's own folder as
the working folder: a `user` directory there is Eden's whole data tree (portable mode), and atlas resolves the trees
from that same folder, otherwise from `~/.local/share/eden` and `~/.config/eden`. `launchable` takes the extensions
Eden's loader names (`.nsp`, `.xci`, `.nca`, `.nro`, `.nso`, `.kip`) with `entry-format-content-unread` — Eden decides
by the file's bytes — and answers `unknown` for the rest.

The entry's save is one game's own folder, `<save root>/user/save/0000000000000000/<user>/<application id>`, stated as
`unit.kind == "own-folder"` with the application id as `archive_folder`. The save root is the NAND, or the
`[Data%20Storage]` `save_directory` of `qt-config.ini` where it is set and a directory; `nand_directory` moves the NAND.
The user is the one `profiles.dat` lists at the `[System] current_user` index (the first where that index holds none);
the application id comes from the content — a `[01…]` tag in its name, else the tickets its NSP or NSZ header lists,
else the tags of the other files in its folder (a RomM multi-file game) — and an update's or add-on's id is taken back
to its application. Either one not established is a hole: `profile_id` beside `active-profile-unestablished` (Eden
creates a fresh user where `profiles.dat` is missing, short or empty, so no existing folder is its; the caveat lists the
user folders found), and `save_id` beside `file-names-unestablished`, spelled `path-segment`, sixteen uppercase hex
digits. Two AppImages that put the trees in different places refuse the save with `appimage-ambiguous`. Firmware and
keys are not read: the entry's firmware declaration is `unsupported`.

#### Updates and add-ons lying in folders — `extra_content_folders`

Eden loads a game's updates and add-on content (DLC) from Switch packages lying in folders, with no install step. Ask
which folders, and whether the content's own folder is one of them:

```python
answer = handle.extra_content_folders("switch", content_path="/home/deck/roms/switch/Zelda/Zelda.nsp")
answer.loads_from_folders  # True for the Eden entry; None (never False) where atlas has not established it
for folder in answer.folders:  # in the order Eden's settings list them
    folder.path, folder.subfolders_scanned, folder.registered_before_launch, folder.extensions
answer.content_folder_scanned  # True / False, or None without content_path or where it cannot tell
```

Two lists of `qt-config.ini`'s `[Paths]` feed it, read the way Eden reads them (portable `user/config` beside the
AppImage, else `~/.config/eden`):

- `external_content_dirs` — scanned when Eden starts, every subfolder included, so what lies there is registered before
  the game boots: `subfolders_scanned` and `registered_before_launch` are both `true`.
- the game folders, `gamedirs` — scanned only while `[Data%20Storage]` `ext_content_from_game_dirs` is on (its default),
  a folder's subfolders only where its `deep_scan` is set. Eden's game list scans them on a worker thread it does not
  wait for before booting the game it was handed, so `registered_before_launch` is `null` and the answer carries
  `extra-content-scanned-beside-launch` with those `folders`. The `SDMC`, `UserNAND` and `SysNAND` rows are installed
  content, not folders, and are left out.

What a device showed, against that reading (a Steam Deck, an Eden AppImage, a game started with `-g` from Steam): a
game's DLC lying in the game's own folder, below a game folder with `deep_scan` set, was applied — the scan beside the
launch registered it in time. The same folder listed in `external_content_dirs`, while the game folder's `deep_scan` was
off, did not get the DLC applied. The fields above still state what the source shows; a consumer advising a user names
the deep-scanned game folder.

Both scans read `.nsp` and `.xci` packages only (`extensions`); an `.nsz` or `.xcz` there is not read. A relative folder
is below the AppImage's folder, the launch's working directory. The content's own folder is the folder the content lies
in, or the content itself where it is a folder (RomM's layout for a game kept with its update and add-ons); it is
scanned where it is a listed folder, or below one whose subfolders are scanned — compared as spelled, both normalised.
Where it is not, `content_folder_scanned` is `false` and the answer carries `content-outside-extra-content-folders` with
that `folder`. Several AppImages that put the settings in different places answer no folders and a `null` verdict beside
`appimage-ambiguous`; a relative folder they leave unplaced is left out, and the verdict is `null` where no other folder
covers the content.

Every other entry, of every other arrangement, answers `loads_from_folders` `null` with `extra-content-folders-unstated`
(`installation`, and the `entry`'s label where one was chosen) — a statement about atlas, not a "no". A `label` chooses
the entry as `launch_command` chooses it, and the CLI asks it as
`emu-atlas extra-content-folders --system switch [--content <absolute path>] [--label <label>]`.

### The name to show a person — `label`

`kind` is an identifier and reads like one. When you put it in front of a user, ask atlas for the name the project
writes for itself instead of title-casing the identifier — which would produce `Retrodeck` for a project that spells
itself `RetroDECK`:

```python
atlas.distribution_label(inst.kind)   # 'RetroDECK'
atlas.distribution_label("emudeck")   # 'EmuDeck'
```

The serialized form carries it beside the identifier, so a client reading contract JSON never has to ask separately:

```python
atlas.installation_contract(inst)
# {'kind': 'retrodeck', 'label': 'RetroDECK', 'kinds': ['retrodeck'], 'root': ..., 'health': []}
```

**A distribution's `label` is presentation and never a key.** Branch on `kind`, match on `kind`, store `kind` — this
label is for rendering only, and it may be re-spelled the day a project re-spells itself. (`label` elsewhere in the
contract is a different field with a different job: a catalogue entry's `label` and a firmware core's are the names
those things carry on this machine, and a caveat's `data["label"]` names the emulator the caveat is about.) The two bare
RetroArch kinds show where the words come from and where they stop: `RetroArch` is the program's own spelling, while the
qualifier in `RetroArch (Flatpak)` and `RetroArch (native)` is atlas's, because one program in two packagings has one
name and you still need to tell the two installations apart. Every spelling is packaged with the source it was read from
(`atlas/data/distribution_labels.json`); `atlas.load_distribution_labels()` hands you the whole table, citations
included. An identifier the table does not cover raises rather than falling back — a gap is a build mistake, and
returning the identifier would put the string this field exists to replace into your UI without a sound.

A detected installation can be broken. Health is structural, never a boolean:

```python
health = inst.health()
if not health.ok:
    for issue in health.issues:
        print(issue.code, dict(issue.data))
# e.g. root-missing {'path': '/run/media/deck/Emulation/retrodeck'}  → the SD card is not mounted
```

A finding is a `Caveat` like any other — stable `code`, machine-readable `data`, human `message` — so the same branching
works on it. What each finding carries:

| code                       | `data`                                         | what it says                                                                                                      |
| -------------------------- | ---------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `marker-missing`           | `path`                                         | the config marker this arrangement is detected by is not there                                                    |
| `not-set-up`               | `path`, `app_id`                               | RetroDECK is installed and its marker is not there — start it once                                                |
| `marker-unreadable`        | `path`, `status`                               | it exists and its bytes could not be read (`status` is the read)                                                  |
| `marker-invalid`           | `path`[, `key`]                                | it parsed to something unusable; `key` names the offending entry                                                  |
| `root-missing`             | `path`                                         | the installation's own root is not an existing directory                                                          |
| `saves-root-missing`       | `path`                                         | its saves root is not an existing directory                                                                       |
| `bios-root-missing`        | `path`                                         | its BIOS folder is not an existing directory                                                                      |
| `roms-root-missing`        | `path`                                         | the ROM root its frontend launches from is not an existing directory                                              |
| `roms-root-not-absolute`   | `value`                                        | ES-DE's `ROMDirectory` is not an absolute path, so there is no ROM root to check                                  |
| `config-unreadable`        | `path`, `status`                               | a bare RetroArch's or RetroDECK's `retroarch.cfg`, or the ES-DE settings that set the ROM root, could not be read |
| `emulator-config-missing`  | `config`                                       | RetroDECK's own `retroarch.cfg` is not there, so RetroArch's defaults name its directories                        |
| `companion-config-missing` | `path`, `status`                               | EmuDeck's claimed `org.libretro.RetroArch` config is gone or broken                                               |
| `catalogue-invalid`        | `path`, `problem`                              | an `es_systems.xml` ES-DE refuses its **whole** catalogue load on                                                 |
| `content-tree-unwired`     | `family`, `hub`, `path`, `problem`[, `target`] | a texture/mods hub tree exists that no emulator-side link reaches                                                 |

`catalogue-invalid` is the hardest of them (issue #100): a systems file that does not parse (`problem: "parse-error"`)
or carries no document-level `<systemList>` (`"missing-systemlist"`) aborts ES-DE's whole load — the frontend runs with
**no systems at all**, so the catalogue answers state exactly that (an empty enumeration with this finding beside it)
instead of enumerating layers the running frontend does not have. It fires only where atlas _read_ the file: a file
atlas cannot read may parse fine for the frontend, and stays the unknown it always was. It rides the `health()` question
and every answer whose question reads the catalogue — an answer that never opens the catalogue cannot state its parse
state, by the one-read consistency model.

`content-tree-unwired` is the upgraded-without-reset state (issue #104). RetroDECK files texture packs and mods in two
hub directories and reaches them from each emulator by replacing the emulator-side directory with a symlink — a pair its
preparation creates together, and an in-place upgrade re-creates only in version-gated patches. An installation upgraded
without a reset can therefore carry a hub tree whose emulator-side path is a plain directory of the emulator's own:
content filed in the hub then never reaches it, silently. The finding names the pair (`family` is `texture_packs` or
`mods`, `hub` the tree, `path` the emulator side) and how it is broken (`problem`: `"missing"`, `"not-a-link"`, or
`"diverted"` with `target` naming where the link actually settles). Three gates keep it honest: it fires only when the
marker names exactly a RetroDECK version the packaged wiring table was read at, and then only against that version's own
pairs (any other version made promises atlas never read), only for a hub tree that exists (nothing can be filed in one
that is not there), and the wired test is deliberately weak — a link settling _anywhere_ in the family's hub counts as
wired, because older RetroDECK versions linked coarser hub layouts and those links still route. Unlike
`catalogue-invalid` it rides the `health()` question alone: no other answer's question reads the wiring state.

The two folders a download lands in besides the saves root are checked the same way, on RetroDECK and EmuDeck (issue
#599): `bios-root-missing` names the BIOS folder (RetroDECK's `bios_path`, EmuDeck's `biosPath`, or the default under
the root), and `roms-root-missing` the ROM root — what `roms_dir()` answers, ES-DE's `ROMDirectory` or the frontend's
own default where the settings set none. "Missing" is the saves root's test: not an existing directory, so a card that
is not mounted shows here instead of the installation reporting itself healthy. Each folder is checked on its own —
`root-missing` suppresses neither — and a `not-set-up` RetroDECK states neither, since setup has not created them yet.
Where the ROM root cannot be determined, health says why instead: ES-DE settings that exist and cannot be read are
`config-unreadable` (`status` is the read, or `"unparseable"` for text that is not a settings file), a `ROMDirectory`
that is not absolute even after the frontend's `~` expansion is `roms-root-not-absolute` (`value` as the file spells
it). An EmuDeck without ES-DE has no frontend ROM root, so it states no ROM finding; its BIOS folder is still checked.
The BIOS check is a stat on a marker value, like the saves root, and rides every answer; the ROM checks read ES-DE's
settings, so by the one-read model they ride the `health()` question alone. The bare RetroArch installations state
neither: they have no frontend ROM root, and their firmware root answers `firmware-root-missing` on every firmware
answer.

`not-set-up` is the one finding that is an installation's whole answer (issue #579). RetroDECK writes `retrodeck.json`
at the start of its first launch, before its first-run setup, and that setup deletes it again when it is left at the
storage step (`other_functions.sh:674-678`). So a RetroDECK Flatpak that is deployed — in the user installation or the
system one — with no marker has not been started for this home, or left its first-run setup at the storage step.
`detect()` finds it by that deploy rather than reporting no RetroDECK, so you can tell the person to start it once. Its
health is this finding alone (`path` is the marker it expected, `app_id` the Flatpak), and every other question refuses
with it: the catalogue answers are empty, `rom_location` names no directory and `roms_dir()` is `None`, the placements
answer an `Unresolved` with the same code, and the firmware answers have no root. Each of those is decided by what
RetroDECK's setup writes, so none is stated before setup has run. The paths it still gives are `root()`, `saves_root()`
and `bios_dir()`: `<home>/retrodeck` and the `saves` and `bios` folders under it, the root setup chooses for internal
storage — which setup may put elsewhere. `marker-missing` stays what it was: a marker gone from an installation that was
detected by it. A setup quit at the storage step leaves no marker and answers `not-set-up`; a setup left after that step
keeps its marker and answers as a set-up RetroDECK does (#590).

The findings also travel **in the answers themselves**, each where its own read is made. The ones from reads every route
makes anyway — the marker, the root, the saves root, the BIOS folder, EmuDeck's companion config and a bare RetroArch's
`retroarch.cfg` — ride every answer computed on a broken installation but a stated no — the savestate question's
`no_savestates` answer, see
[A card can state the emulator has no savestates](#a-card-can-state-the-emulator-has-no-savestates--and-that-is-an-answer)
— which names no path for them to qualify: a placement, a catalogue answer, a systems listing, any of the four firmware
answers carries them in its own `caveats`, ahead of what the query itself could not resolve, under these same codes with
this same data. `catalogue-invalid` rides the answers whose question reads the catalogue; `content-tree-unwired` and the
ROM root findings ride the `health()` question alone. Nothing wraps them — branch on `marker-invalid`, not on a category
code with the condition buried in `data`.

They ride there whether or not they bear on what you asked: a finding is a true statement about the installation, and
atlas does not decide for you which of them matter to the question at hand. So an answer can be perfectly usable and
still carry findings — a broken marker degrades an installation without emptying its catalogue.

```python
atlas.health_contract(inst.health())
# {'ok': False,
#  'issues': [{'code': 'root-missing', 'data': {'path': '/run/media/deck/Emulation/retrodeck'}}]}
```

`ok` is the summary field, the same role `requirements_met` plays on a firmware answer. Inside `installation_contract()`
health is a _field_ rather than an answer, so it carries the `issues` list alone — empty means ok there.

### Where each root folder came from — `roots()`

`root()`, `roms_dir()`, `bios_dir()` and `saves_root()` answer a path whether or not anything on the machine named it:
an unset key falls back on the arrangement's usual layout, and health stays empty (issue #612). Before you write into a
folder or remove from one, ask `roots()` on the RetroDECK or EmuDeck handle — it answers the same four paths and says
for each where it came from:

```python
atlas.roots_contract(inst.roots())
# {'roots': [
#    {'root': 'installation', 'path': '/run/media/deck/Emulation/retrodeck', 'provenance': 'read',
#     'setting': {'file': '.../retrodeck/retrodeck.json', 'key': 'paths.rd_home_path'}, 'caveats': []},
#    {'root': 'roms', 'path': '/run/media/deck/Emulation/retrodeck/roms', 'provenance': 'read',
#     'setting': {'file': '.../ES-DE/settings/es_settings.xml', 'key': 'ROMDirectory'}, 'caveats': []},
#    {'root': 'bios', ...},
#    {'root': 'saves', 'path': '/run/media/deck/Emulation/retrodeck/saves', 'provenance': 'assumed',
#     'setting': {'file': '.../retrodeck/retrodeck.json', 'key': 'paths.saves_path'}, 'caveats': []}],
#  'caveats': []}
```

The four entries always come in that order — `installation`, `roms`, `bios`, `saves` (`INSTALLATION_ROOTS`) — and
`provenance` is one of three words (`ROOT_PROVENANCES`):

- `read` — the setting that decides the root held the value: RetroDECK's `retrodeck.json` `paths`, EmuDeck's
  `settings.sh`, ES-DE's `ROMDirectory`. EmuDeck's installation root is the parent of `romsPath`, so it is `romsPath`'s.
- `frontend-default` — ES-DE's `ROMDirectory` is unset, or its settings file does not exist, and the frontend's own
  default `<its home>/ROMs` applies. That is the folder the frontend really launches from; nobody chose it.
- `assumed` — nothing named the path, and atlas fell back on the arrangement's layout: an unset key, a marker without a
  `paths` section, a marker or `settings.sh` atlas cannot read, an invalid `paths` value, a RetroDECK not set up. A
  RetroDECK sub-root falls back under the home it resolved, so an unset `saves_path` is `assumed` beside a `read`
  `rd_home_path`.

`setting` names the setting that decides the root, as `file` and `key`, whether or not it held a value — on an `assumed`
saves root it is the key that would move it, and on a RetroDECK not set up it is the `retrodeck.json` setup will write.
It is `null` only where no setting decides the root: the ROM root of an EmuDeck without ES-DE.

A root atlas cannot state stays in the list with `path` and `provenance` `null` and the reason in its own `caveats`,
under the code `health()` states for that state: `not-set-up`, `config-unreadable` for ES-DE settings that cannot be
read, and `roms-root-not-absolute`. An EmuDeck without ES-DE has no health finding for its ROM root, so its entry states
`emulator-catalogue-unestablished`, the code `rom_location()` states. The answer's own `caveats` are the installation's
findings, as on every answer — `marker-invalid` there, with `key` naming a `paths` value, is why every marker root is
`assumed`, and with `key: "version"` it leaves them `read`. The findings about the ROM root alone, `roms-root-missing`
among them, stay on `health()`. On EmuDeck the answer also carries the cross-check `rom_location()` carries:
`frontend-marker-mismatch` where `settings.sh` records ES-DE differently from what is on disk.

`roots()` is not on the `Installation` protocol and the aggregate does not ask it: a bare RetroArch's only root is the
folder its cfg lives in. On the command line it is `emu-atlas roots --installation retrodeck` (or `emudeck`); any other
kind is a usage error.

## Choosing is optional — ask every installation

On a machine with two arrangements, "where does this save live?" has two true answers. `every_installation` puts one
question to all of them and hands back every answer, labelled with the handle that produced it, in detection order:

```python
everywhere = atlas.every_installation(home="/home/deck")     # detect(), then ask — same arguments, same probe order
for answered in everywhere.savefile_location(content_path=rom_path, core_so=core):
    if isinstance(answered.answer, atlas.Unresolved):
        print(answered.installation.kind, "refused:", answered.answer.code)
    else:
        print(answered.installation.kind, answered.answer.dir)
# retrodeck /run/media/deck/Emulation/retrodeck/saves/n64     — RetroDECK's shipped cfg sorts by content
# emudeck   /home/deck/Emulation/saves/retroarch/saves        — EmuDeck's is flat: two arrangements, two layouts
```

The refusal branch is not decoration here: whether an arrangement has the core you named is exactly the kind of thing
that differs between two installations on one machine, so this is the route where one answer and one refusal side by
side is the normal case.

Every question a handle answers, the aggregate asks all of them: `health()`, `savefile_location()`, `systems()`,
`emulators_for()`, `rom_location()`, `rom_locations()`, `firmware_for_core()`, `firmware_for_system()`,
`firmware_inventory()`, `identify_firmware()` — same arguments, same answers. Each returns a tuple of labelled answers:

- `answered.installation` is the handle itself, not a copy of its identity: read `kind`, `kinds`, `root()` and
  `health()` off it, or ask it the next question (its `emulators_for`, then that entry's own `savefile_location`).
- `answered.answer` is exactly what the handle route returns for that question — the same `SavefilePlacement`,
  `SavestatePlacement`, `CatalogueAnswer`, `RomPlacement` or `FirmwareAnswer`, unchanged, with its own caveats. For the
  two save families it is also whatever refusal that handle would have given you directly: an `Unresolved`, for a core
  that arrangement does not have. Branch on the type before reading `dir`.

The aggregate resolves nothing itself. It merges nothing, drops no duplicates, and prefers nothing beyond detection
order: a machine that runs PPSSPP under two arrangements gives you PPSSPP twice, once with each arrangement's wiring,
and the label is which is which. Handing you both is not guessing — picking one would be.

Detection order is `detect`'s probe order, highest priority first (`atlas/detect.py:50-63`) — the order `detect()`
returns handles in and `every_installation` asks them in:

1. RetroDECK
2. EmuDeck
3. the bare RetroArch Flatpak — only where EmuDeck is absent: EmuDeck _is_ a configured `org.libretro.RetroArch`, so its
   handle claims that Flatpak and carries both descriptions in `kinds` instead of a second handle appearing
4. a bare native RetroArch — probed independently, so it appears beside EmuDeck rather than being claimed by it

A consumer with its own priority does not reorder the list: it reads `answered.installation.kind` and picks. **The order
is part of the contract.** Changing it, or inserting a new arrangement kind anywhere but at the end, is a breaking
change and is released as one.

An empty result is `atlas.detect`'s empty result: nothing is installed. That is its only meaning, because detection
triggers on marker existence — a present-but-broken installation is still detected, still answers, and still carries its
health issues.

Already holding handles? Wrap them rather than detecting twice — `atlas.EveryInstallation(installations)`. Serializing
works the same way the answers do, label plus the question's own serializer:

```python
atlas.installation_answers_contract(everywhere.savefile_location(content_path=rom_path), atlas.savefile_placement_contract)
# [{'installation': {'kind': 'retrodeck', 'label': 'RetroDECK', 'kinds': [...], 'root': ..., 'health': []},
#   'answer': {'dir': '/run/media/deck/Emulation/retrodeck/saves/n64', ...}}, ...]
```

The handle route underneath is unchanged: a consumer that has already chosen an installation — one that asks RetroDECK
directly, say — keeps using it.

## What atlas has actually seen — `arrangement-unverified`

Every answer from an arrangement atlas has never observed on a live installation carries one caveat,
`arrangement-unverified`, with the installation kind in `data["kind"]`. Today that is every bare RetroArch (the Flatpak
and a native install); RetroDECK was verified against a running 0.10.9b installation, EmuDeck against a running
installation at backend commit `863ab69` (ES-DE 3.4.1), and their answers say nothing.

```python
for c in answer.caveats:
    if c.code == "arrangement-unverified":
        mark_as_derived(c.data["kind"])      # 'bare_retroarch_flatpak' | 'bare_retroarch_native'
```

What it means: **no machine running this arrangement has confirmed the wiring end to end.** What it does _not_ mean:

- **Not** that atlas guessed. The config chain is read the same way for every arrangement, source-verified against
  pinned upstream RetroArch — the caveat is about the missing observation, not about the reading.
- **Not** that the installation is broken. That question is `health()`, which deliberately stays free of this: an
  evidence note is not a machine defect, and an installation with no health issues is still `ok` here.
- **Not** a reason to refuse the answer. It is the same answer, with its evidence level attached — treat it the way you
  treat any derived fact.

It rides on every answer that carries caveats: `savefile_location()`, `systems()`, `emulators_for()`, the three firmware
calls, `identify_firmware()`, and the entry route's `EmulatorEntry.savefile_location()` — through the aggregate too,
since that delegates. The status is packaged data (`atlas/data/arrangement_evidence.json`), so the day a live
installation of an arrangement confirms the wiring end to end, that arrangement's `verified` record stops being `null`
and the caveat stops appearing; no client change is needed either way.

## When the machine moved on — `arrangement-version-drifted`

An arrangement is verified against _one version of itself_. The record pins that version, the machine states the one it
runs, and when the two differ every answer carries `arrangement-version-drifted`:

```python
for c in answer.caveats:
    if c.code == "arrangement-version-drifted":
        show_pending_reverification(c.data["verified"], c.data["observed"])   # '0.10.9b', '0.11.0b'
```

What it means: **atlas's knowledge of this arrangement was confirmed against another version, and nobody has confirmed
it against the one running here.** What it does _not_ mean: that the answer is wrong. The configs are read the way
upstream reads them on either version; what is pending is the re-verification (`docs/re-verification.md`), not a
correction. It is not a health finding either — the installation is fine, atlas's record of it is what aged — and it
rides on the same answers as `arrangement-unverified`, once each.

The absence of this caveat is worth reading precisely: it means **no drift was established**, which is not quite "no
drift". The comparison runs only when both sides state a version, so an arrangement whose marker names none stays silent
rather than claiming a comparison nobody made. (Where a missing live version does decide something — a rule card pinned
to one — `unverified-version` says so at that point.) Nothing above applies to an arrangement that was never verified at
all: with no pin there is nothing to drift from, and `arrangement-unverified` is already the more general statement.

What "the version the machine states" is depends on the arrangement: RetroDECK states one in its `retrodeck.json`;
EmuDeck states none there, so its statement is the backend checkout's git HEAD, read as the two plain files under
`~/.config/EmuDeck/backend/.git` (the `HEAD` symref, then the loose ref — no git invocation). A machine where that read
stops — a missing or unreadable file, a ref packed away — states no version and stays silent, per the paragraph above.
The deployed ES-DE's version is part of the verification record's provenance, not of the runtime comparison: on disk it
only exists in `~/ES-DE/logs/es_log.txt` after a first launch, and a fresh installation has none.

## Naming a system: a name or a pair

Every question that names a system — `emulators_for`, `rom_location`, `launchable`, `launch_command`,
`save_portability`, `firmware_for_system`, `platform_ids`, `savefile_location`'s `system=`, and RetroDECK's
`gamelist_selections` — takes it in one of three forms:

```python
inst.emulators_for("gba")                                         # a bare name: this installation's own word
inst.emulators_for(("romm", "gba"))                               # one (source, key) pair
inst.emulators_for(("libretro", "Nintendo - Game Boy Advance", "1.0"))  # a pair with a version, applied as below
inst.emulators_for([("romm", "gba"), ("igdb", "24")])             # several pairs, asked together
```

**The source decides the route.** Each installation reads its catalogue in its own sources: ES-DE's names on every ES-DE
frontend (`esde`), RetroDECK's own beside them on RetroDECK (`esde`, `retrodeck` — its `primehack`, say), and the
libretro database names its cores' `.info` files declare on a bare RetroArch (`libretro` — `"Atari - 2600"`, not
`atari2600`). A bare name is the short form of a pair in the first of them. A pair in one of them is read live against
the machine's catalogue, exactly as spelled, so `("esde", "primehack")` on RetroDECK reaches the catalogue's own
primehack; it never meets the table, so a version stated with it is not applied and the answer says so in
`platform-version-unapplied` with the pair's `source`, `key` and `version` — the example's libretro pair on a bare
RetroArch, whose own source is libretro. A pair in any other source of the platform table goes through the table: the
systems of this installation it names exactly, or failing that the ones it is a part of, or failing that the ones it is
wider than — never a related one. The first of those tiers that names any system decides, held here or not: on RetroDECK
`("emudeck", "primehacks")` names RetroDECK's own `primehack` exactly and ES-DE's `wii` as the system it is a part of,
so a catalogue that does not declare primehack answers it unknown rather than falling through to wii. There is no
fallback between the routes. What that means for a client: one whose vocabulary comes from somewhere else — a scraper, a
server, a ROM folder layout — sends pairs, always; one that read this installation's catalogue, or reuses a system an
answer named, sends the name.

A few systems no catalogue source of an ES-DE frontend names still have firmware or cores filed under them, so atlas
names them there by a cited pair of another source: RomM's `ti-83` for the TI-83, libretro's `BK-0010/BK-0011` and
`Enterprise - 128` for the BK and the Enterprise. On a bare RetroArch a core that declares no database name is filed
under the pair `atlas/data/core_systems.json` cites for it, translated into libretro's key where the table names exactly
one. Ask with that pair and the emulators come from the installed cores, on every arrangement. The installation holds
such a system only where a core it is cited for is installed — on a bare RetroArch the core whose packaged pair or map
target it is, on RetroDECK and EmuDeck the core whose `systemname` maps to it (numero for the TI-83, bk for the BK,
ep128emu for the Enterprise); where none is, the pair names no system here, as any system the installation does not
hold.

**An answer about a system says how it resolved it**, in `resolution` — the answers of `emulators_for`, `rom_location`,
`launchable`, `launch_command`, `save_portability`, `firmware_for_system` and `platform_ids`:

```python
answer = inst.emulators_for(("emudeck", "sneshd"))
answer.resolution.status       # 'resolved' — or 'unknown', 'ambiguous', 'unanimous', 'conflict' where no single system was named
answer.resolution.system       # ('esde', 'snes') — the system the answer is about, as this installation names it
answer.resolution.relation     # 'broadMatch' — sneshd is a part of the SNES; 'exactMatch' for a name read live
answer.resolution.candidates   # () — filled only where the pairs named several systems, alike or not
answer.resolution.translation  # the table's answer for the pairs that went through it; None for a name read live
```

Where the pairs name one system the installation holds, the question answers for it and `resolution.status` is
`resolved`. Where they name none, disagree, or name several that answer differently, the question answers its own empty
or unknown form, `resolution.system` is `None`, and the status says which, each beside the caveat that states the
reason: `unknown` with `system-unknown` once per asked pair, or per system the table reached, that names nothing here
(data: `source`, `key`), `ambiguous` with `system-ambiguous` when several systems the installation holds answer and
either their answers differ or the question is `platform_ids`, which asks about the name's standing and asks none of
them — atlas picks none, and `candidates` lists each with its status here — and `conflict` with `system-pairs-conflict`
when the pairs name different systems. Branch on the status, not on the caveat codes: `resolved` means the installation
holds the system, on every route.

**Several systems that answer alike answer together.** Where the pairs name several systems the installation holds, each
is asked as if it had been named alone, and where every one of them gives the same answer to the question asked, that
shared answer is the answer: `resolution.status` is `unanimous`, `system-unanimous` stands where `system-ambiguous`
would (data: the parallel `sources` and `keys` of the candidates), `resolution.system` is `None` and `candidates` still
lists them all — atlas picks none, it found nothing to pick between. Read a `unanimous` answer as you read a `resolved`
one, except that it names no system: an entry's `system` is `None` (`null`), and a caveat that names a candidate's own
system is stated once per candidate, in the order `candidates` lists them. Keep sending the same pairs — the answer is
about them, not about one of the systems, and a later question with the same pairs is answered by the same rule.

"The same" is the serialized answer with `resolution` aside, caveats included, each candidate's own pair set aside where
its answer states it: an entry's `system`, and the `source` and `key` of a caveat's or a refusal's data where every
candidate's statement at that place names that candidate's own system (#784 D70). A statement that names one sibling in
every candidate's answer — a firmware verdict recorded for the system the core files its firmware under — is compared as
it stands and stated once. Everything else must match, and so must the command each entry launches, which the catalogue
answer does not serialize. Order counts where an answer promises one: `emulators_for` lists its entries in launch
priority, so the same entries in another order are a different answer and stay `ambiguous`; `launch_command` compares
the entry that would run (or the one `label` names), its `declared_index` included, and its command, so siblings that
share their first entry share a command even where their lists differ; `launchable` compares that entry and the rest of
its answer — the accepted tokens, the alternatives, the installers; `firmware_for_system` promises no order of its
cores, compares them as a set and lists the shared answer's by core file name, an emulator without one after them by its
`emulator`. A firmware requirement a standalone firmware card files under the asked system is compared as it stands, so
candidates that differ only there stay `ambiguous`; a card applies only to the systems it lists and every packaged card
lists one, so no two siblings carry such a requirement. Two siblings with folders of their own are `ambiguous` on
`rom_location`; on a bare RetroArch, which has no catalogue to read, every candidate answers the ROM folder question
alike. Prose no serializer writes — such as a caveat's or a refusal's `message`, an answer's `sources`, a `provenance`,
a save redirect's `citation` — never decides whether the candidates agree; where they differ the shared answer states
each distinct value once, in candidate order, and where they are equal that value (#784 D67 c).

An entry of a shared answer answers its own questions — `savefile_location`, `savestate_location`,
`texture_pack_location`, `mod_location` — by the same rule: each candidate's entry at its place is asked, and where they
all give the same answer (a stated absence of savestates included) that is the answer. Where they all refuse for the
same reason, the entry refuses with that reason — as it stands where it names no system (#784 D71) — and a refusal whose
data names the entry's system — `standalone-unsupported`, `standalone-variant-unestablished`, `core-file-foreign` —
names every candidate instead, as the parallel `sources` and `keys` in candidate order in place of `source` and `key`
(#784 D69). Where they answer differently the entry refuses with the `Unresolved` code `system-ambiguous`, the word the
caveat uses, its `data` naming the candidates as `sources` and `keys`. A difference is never an exception and never one
candidate's answer. `save_portability` asks no shared entry: each candidate's answer weighs that candidate's own
entries, and the answers are compared like any other.

The rule is the same on every installation and for every question that answers about a system — `emulators_for`,
`launch_command`, `launchable`, `firmware_for_system`, `rom_location`, `savefile_location` asked with a system, and
`save_portability`; `platform_ids` asks about a name's standing and keeps answering several systems `ambiguous`.

`platform_ids` keeps a name the installation does not hold, an own name or a system the table reached, as the system it
spells, with `status` `absent` or `disabled` — `absent` for one the catalogue declares in a form ES-DE skips — a
`resolved` resolution and `system-unknown` beside it, because telling "disabled here" from "an unknown name" is what it
is for; its candidates carry `disabled` and `absent` as well, where every other question's are `declared`. Every other
question answers a name the installation does not hold, read live or reached through the table, as naming no system
here: the status is `unknown` with `system-unknown` beside it, the emulator and ROM-folder questions included, and
RetroDECK's `gamelist_selections` refuses it (below). An own pair it does not hold, asked beside others, is an unknown
pair and decides nothing. The installation does not hold a system on RetroDECK and EmuDeck where the catalogue, read in
full, does not declare it, or declares it without an `<extension>` list or a `<command>`, which ES-DE skips wholesale
and which the questions that list systems do not count as declared either — a `<command>` with no text is still one, so
a system whose commands are all blank is held, and its catalogue and launch answers say why nothing starts with
`launch-resolution-unsupported` (while EmuDeck's bundled layer is sealed the undeclared system, or a declaration of the
skipped one that ES-DE loads, may sit there, and the sealed statement is the whole claim; where a layer does not parse,
the catalogue in force is empty but nothing that layer meant to declare was read, so `catalogue-invalid` is the whole
claim, and an empty firmware answer states `firmware-declaration-unknown`, a look that failed), and on a bare RetroArch
where no installed core names it — by a libretro database name its `.info` declares, or by the pair atlas packages for a
core that declares none. A system named by a cited pair is held where a core it is cited for is installed, on every
arrangement. A declaration ES-DE skips shadows nothing: where the custom `es_systems.xml` declares a system without an
`<extension>` list or a `<command>` and the bundled file declares it in full, the bundled declaration is the system and
every answer is the bundled one's — ES-DE reads the custom file first and keeps a later declaration out only for a
system it loaded; under `<loadExclusive/>` the bundled file is not read, so the skipped custom declaration stays the
system and it is not held. An unknown name is never answered as a system the catalogue lists nothing for. A pair the
table cannot place rides along with its own caveat (`platform-unmapped`, `platform-excluded`, `platform-source-unknown`)
and does not decide anything; a stated version the table does not hold is `platform-source-version-differs` in the
translation.

Two questions take a system without answering about it. `savefile_location` uses it to key the core's recorded file set:
its placement carries no `resolution`, so the same caveats lead the placement's own, and so does
`platform-source-version-differs`, which every other answer states only in its translation (#784 D56). Records are filed
under ES-DE's system names. A system in ES-DE's or RetroDECK's source keys one by its own key as it stands, and so does
an asked pair in one of those sources — `("esde", "gb")` asked on a bare RetroArch keys gb. Any other system keys the
ES-DE names the table reaches from it, and where those are several — libretro's Game Boy is gb and sgb — the record keys
it where the entries it holds for them state the same files. A name it holds no entry for is no disagreement: the files
are the held names' files, and `save-record-partial` names the others as `sources` and `keys` (Gambatte holds gb, not
sgb). Where two held entries state different files, the file set is unknown and `save-record-ambiguous` names them.
`save_portability` consults its save-format records by the same rule, and says the same things with the entry's `side`.
A system that was asked and keys no record answers the file set unknown, and `save-record-unrecorded` names the core and
the system as asked, as `source` and `key` or, where several pairs were asked, the parallel `sources` and `keys` — a key
the record does not list (gbh, a system added by hand), a name that reaches no ES-DE name (a bare RetroArch's DICE), a
cited pair or RetroDECK's own name. Pairs that name several systems key the record once per candidate, and where the
placements all agree the placement is that one, the resolution's statements, `system-unanimous` among them, leading its
caveats; where every candidate refuses alike, that refusal, which carries no resolution statement; otherwise no record
is keyed and the resolution's own caveat states why, not this one. The files every system of a record agrees on answer
only a question that names no system. RetroDECK's `gamelist_selections` answers about a whole gamelist and has no
caveats to state them in, so an argument that names no single system, or a name the catalogue does not declare, raises
`ValueError`, as a malformed one does; what else a resolved system carries — a version not applied, a pair the table
does not hold — its answer does not carry.

Every answer field that names a system is a `{source, key}` pair — `entries[].system`, `systems()`, a firmware
requirement's `system` (or `_unknown`, where nothing names the system of the core that declared it) — and caveat data
names one flat, as `source` and `key`, or several as the parallel lists `sources` and `keys`. On the command line a
subcommand takes the bare name as `SYSTEM` (or `--system`) and pairs as `--pair SOURCE:KEY[@VERSION]`, repeated for
several; giving both is a usage error. `save-portability`'s `--source` and `--target` are the two catalogue labels, not
a pair's source.

`atlas.known_systems()` and `atlas.from_esde_system()` list the system names one catalogue declares (RetroDECK
0.10.9b's: ES-DE's plus its own primehack and portmaster), not every system a question can take; #797 replaces them with
the platform table.

## Arriving from a public platform id

A question takes a pair of any source the platform table holds, as above. If your catalogue speaks another vocabulary —
RomM's slugs or folder names, a distribution's folders (Batocera, KNULLI, ROCKNIX, EmuDeck, RetroDECK), ES-DE's platform
ids, libretro's database names, IGDB ids and slugs, ScreenScraper or TheGamesDB ids — atlas translates it from one
packaged table that maps the keys of every source onto one another. The pure lookup takes `(source, key)` pairs and
needs no machine:

```python
answer = atlas.translate([("romm", "genesis")])
# per source, that source's keys for the systems the pair names, each with its relation:
#   esde     genesis, megadrive, megadrivejp  — narrowMatch: ES-DE is finer here, RomM's slug covers all three
#   batocera megadrive, megadrive-msu         — narrowMatch
#   romm     genesis                          — exactMatch
# a source with no key for those systems states 'none'
answer.table_version, answer.source_versions   # the table's version; per source, each project it is read from at its pinned version
```

Several keys in one source are a fact about that source being finer, never uncertainty: the answer states the set, and
your rules (or your user) decide. Each key carries its citations — the pinned file and line (or folder), a Wikidata
statement that agrees, or the evidence a reviewed hand judgement adds — each line named once. A folder that holds a
content subset of a system, such as EmuDeck's `sneshd` for the SNES, answers as a part of it: the SNES keys are
`broadMatch` from it, and it is `narrowMatch` from them.

Ask with more than one pair and the answer adds their **intersection**:
`[("romm", "genesis"), ("folder",
"megadrivejp")]` narrows RomM's slug, which covers three ES-DE systems, to the
Japanese Mega Drive alone. A bare folder name — the source `"folder"` — means the union of what every folder vocabulary
means by it, and only another pair narrows it. The intersection says how much of each shared system the pairs cover
together: where one pair means only a part of it, a key covering the whole system is `broadMatch` there — an asked key
too, once another pair narrows it — and the key whose part it is stays `exactMatch`. Pairs that meet on a system only
through different parts or overlaps of it — two part keys, two overlap keys, a part and an overlap, a part key and a
content subset, or two content subsets of one system, such as
`[("libretro", "Nintendo - Wii (Digital)"), ("retrodeck", "primehack")]` or libretro's `MAME` and `MAME 2000` — still
share it, but the table cannot know whether those share content: their keys are `relatedMatch`, and
`platform-parts-unestablished` names the pairs that meet through a part or an overlap, as two lists of one length,
`sources` and `keys`. Pairs that share no system are a `conflict` naming them (`[("esde", "sgb"), ("esde", "gbc")]`),
and atlas picks neither.

A pair the table does not hold is `unknown`, and one caveat says why: `platform-unmapped` for a key its source does not
have, `platform-excluded` for a key the table places on no system on purpose (with the recorded `reason`), and
`platform-source-unknown` for a source the table does not carry, which names the asked `key` too and lists the table's
`sources`. Keys compare exactly as their source spells them, case included: `("igdb", "SNES")` is unknown while
`("igdb", "snes")` is known. A pair may carry the version of its source, `("romm", "genesis", "5.3.0")`. A column read
from several projects is pinned once per project — `screenscraper` at ES-DE `v3.5.0` and at RomM `5.4.1` — and a stated
version matches when it is one of them. Where it matches none, the answer is the pinned meaning plus the
`platform-source-version-differs` caveat, whose `pins` maps each project of that column to its version. A version on a
bare folder pair names no single source, so it is not applied and `platform-version-unapplied` says so — ask the folder
vocabulary by name (`romm-folder`, `batocera`, …) to have it applied. Keys are strings — a numeric id passes as its
decimal string — and a non-string raises `ValueError` rather than being coerced.

The table's sources, their pins, licences and the decision to ship each are in `atlas/data/SOURCES.md`. The
ScreenScraper and TheGamesDB ids come from ES-DE's own scraper maps (RomM's ScreenScraper table adds the boards and
games ES-DE maps to a family tag, `cps1` or `doom`), and the IGDB column holds both keys of each record in RomM's IGDB
list on the same rows: the **numeric** platform id — the stable one; IGDB re-spells slugs under an unchanged id, so
prefer `str(igdb_id)` — and the slug as recorded at the pin.

The handle question qualifies a pair by this installation:

```python
answer = inst.systems_for_platform("romm", "dc")
# answer.translation   ← the table's answer for ("romm", "dc"), as atlas.translate gives it
# answer.matches   == (PlatformSystemMatch(system=('esde', 'dreamcast'), status='declared',
#                                          platforms=('dreamcast',), tags_source='catalogue'),)
```

A system matches when the translation names it in a catalogue column this installation deploys — ES-DE's system names,
and RetroDECK's own on a RetroDECK (EmuDeck's catalogue declares ES-DE's names only; its ROM folders are a folder
vocabulary), and on a bare RetroArch libretro's column together with the cited pairs atlas packages for its cores — and
a declared system also matches through its live `<platform>` tag when that tag is an exact ES-DE platform key of the
translation — the table does not know the name of a system the user added by hand, but it knows the tag that system
carries. Each match's `status` says what your next step is, and the three never collapse:

- **`declared`** — this installation's catalogue lists it in a form the frontend loads: place content now. A system the
  catalogue declares without an `<extension>` list or a `<command>` is one ES-DE skips: on a catalogue read in full it
  is `absent`, and `systems()` and `rom_locations()` do not list it either; while EmuDeck's bundled layer is sealed it
  is answered as one the readable layers do not declare, so it is listed where the installed cores derive it.
- **`disabled`** — the catalogue's text carries it only inside an XML comment (RetroDECK 0.10.9b shipped 31 systems that
  way): present and deliberately off — the user would have to enable it.
- **`absent`** — the vocabulary knows the system and this installation does not have it: don't place content here. On a
  bare RetroArch the vocabulary is libretro's column of the table, and an absent system is a key no installed core
  declares.

`tags_source` says where the tags came from: `catalogue` is a live read; `vocabulary` is the stated build's snapshot
column (what backs an `absent` system, a sealed catalogue's derived systems, and every system of a bare RetroArch, whose
libretro names carry no tags of their own). A pair the table does not hold answers no matches and the translation's own
caveat, `platform-unmapped`, `platform-excluded` or `platform-source-unknown` — placing content under the raw key would
name a folder no catalogue declares, which is exactly the quiet failure this question exists to prevent.

Several pairs go to `inst.systems_for_platforms([("romm", "genesis"), ("folder", "megadrivejp")])`: the same answer, its
matches the systems the intersection names, and nothing at all for a conflict. Both forms give one answer shape: the
asked pairs are `translation.pairs`, in the order asked, and every unknown pair's own caveat is lifted onto the answer,
as is `platform-parts-unestablished`.

The reverse direction reads the system's own tags and gives the table's answer for the system's name in the first
catalogue column this installation deploys that holds it; for a declared system the table knows by no name (one added by
hand), it gives the answer for its live tags that each name one system, and where neither reaches the table the answer
is `unknown` with `platform-unmapped`:

```python
answer = inst.platform_ids("sfc")
# answer.platforms   == ('snes',)                     ← the tag, read live when declared
# answer.translation ← every source's keys for sfc, as atlas.translate([("esde", "sfc")]) gives them
```

Two caveats state the tags that name no ES-DE platform id: `platform-unknown` (a token outside ES-DE's platform ids —
the same token ES-DE itself warns about and drops) and `platform-scraping-ignored` (the catalogue's deliberate `ignore`
opt-out).

The platform table is packaged data, cited to pinned builds and guarded by tests. It moves with atlas releases, not with
your code — so pin your atlas version and re-run your checks when you bump it.

## Where does this save live?

The direct route — you name the core:

```python
placement = inst.savefile_location(
    content_path="/run/media/deck/Emulation/roms/n64/Paper Mario (USA).z64",
    core_so="mupen64plus_next_libretro.so",
)
placement.dir          # '/run/media/deck/Emulation/retrodeck/saves/n64'  — concrete, holes filled
placement.root_kind    # 'savefile_directory' | 'content_directory' | 'system_directory' | 'working_directory'
                       # | 'emulator_directory' (a standalone emulator's own tree — see the entry route)
placement.needs        # ()  — nothing left for you to fill
placement.file_set     # what the save consists of — see below
placement.granularity  # a Granularity — how the save is grouped, plus every switch that selects it (see below);
                       # stated wherever the file set is, and None where atlas states no file set either
placement.fallback_dir # set when dir does not exist yet: RetroArch reverts here if it cannot create dir
placement.physical_dir # set when dir reaches its files through symlinks: the real backing path
placement.sources      # provenance — which config said what (prose, for debugging)
```

**Both save questions can refuse instead of answering, so branch on the type first.** When the core you name is not
installed on that arrangement — atlas read the directory RetroArch loads cores from and it is not in there — there is no
location to give, and inventing the directory a core that cannot run would use is exactly what atlas does not do. You
get an `Unresolved` with the code `core-not-installed`, the same word the firmware route uses for the same fact, and
`data["core_so"]` naming what you asked for:

```python
outcome = inst.savefile_location(content_path=rom, core_so="pcsx2_libretro.so")
if isinstance(outcome, atlas.Unresolved):
    ...  # outcome.code == atlas.UNRESOLVED_CORE_NOT_INSTALLED — this arrangement has no such core
else:
    outcome.dir
```

This is per arrangement, not per machine: on a two-arrangement machine one installation can answer while the other
refuses, which is what the aggregate route is for. A RetroDECK that is not set up refuses every placement the same way,
with the code `not-set-up` (see the health findings above). A core that _is_ installed and will not load is a different
case and still answers with a placement — see `core-generation-unestablished` in the caveat table. So is a core
directory atlas could not read: nothing was established there, so nothing is claimed.

Without `content_path`, the answer is a template and `needs` names the holes:

```python
placement = inst.savefile_location(core_so="mupen64plus_next_libretro.so")
placement.dir    # '/…/saves/<content_dir>'
placement.needs  # ('content_dir',)
```

A hole is named once even when the template repeats it: with `savefiles_in_content_dir` _and_ sort-by-content the
directory really is `<content_dir>/<content_dir>`. The two positions are **not** the same string — the root is the ROM's
directory, the sort stage is that directory's _name_, so a ROM in `/roms/psx` lands in `/roms/psx/psx`. Pass
`content_path` and atlas fills both correctly; `needs` only tells you which fact is missing.

**A save folder is tested where RetroArch tests it.** RetroArch keeps a `savefile_directory` or `savestate_directory`
only where it is an existing directory in its own view of the filesystem; otherwise it refuses the value and the root
that stood before it stays, which the answer states as `invalid-save-directory`, `data["layer"]` naming the file to fix.
On RetroDECK that view is its Flatpak sandbox, and atlas tests every layer's folder through its model of it: a folder
the sandbox hides — another app's `~/.var/app` tree, the host's `/var` — is refused even where the host has it, and a
sandbox spelling under `/var/config`, `/var/data`, `/var/cache` or `/var/tmp` is the app's own tree under
`~/.var/app/<app id>/`. On an ostree host a folder reached through a link in the host's root, such as `/mnt` to
`var/mnt`, is visible, because flatpak exposes the link's target. Where the model cannot tell — a Flatpak overrides file
that sets `filesystems`, a folder under `/run/user` — a folder from `retroarch.cfg` or an override is tested as the
host's own path, or passes untested with `sandbox-path-untranslated` where only the sandbox can spell it (`/run/user`),
and the answer carries **`save-directory-visibility-unestablished`**, a note, one per answer, `data["app_id"]` naming
the sandbox; the folders an appended file sets carry their own note (below). EmuDeck's and a bare RetroArch Flatpak's
sandbox is not modelled: their folders are tested as the host's, and no note says so — it would stand on every such
answer.

### What `content_path` may be

Pass the path the way RetroArch gets it, and atlas names the content the way RetroArch names it
(`runloop_path_set_basename`):

- **Content inside an archive** is `"<archive>#<entry>"` — `…/Pack.zip#Game.n64` is the ROM `Game` in `…/`, so its save
  is `Game.srm`, not `Pack.zip#Game.srm`. A `#` that is not preceded by `.zip`/`.7z`/`.zst`/`.apk` is an ordinary
  character in a file name.
- **A trailing slash** changes nothing (`…/Game.cue/` is `…/Game.cue`) — unless the last component carries no dot at
  all, in which case RetroArch derives no name and atlas says so (`content-path-unnamed`) instead of guessing.
- **A dot in a directory name** truncates the path there when the ROM itself has no extension: `/roms/My.Games/rom` is
  named `/roms/My` and the save lands one level up. That is upstream behaviour, mirrored deliberately.

### A launch that appends its own config — `appendconfig`

A launcher that starts RetroArch itself can hand it extra config files with `--appendconfig` — to keep the saves in a
store of its own, say. Ask both save questions with the same files and the answer is where the saves land with them:

```python
placement = inst.savefile_location(
    content_path=rom,
    core_so="mgba_libretro.so",
    appendconfig=["/home/deck/launcher/redirect.cfg"],
)
```

Pass the paths the launch writes on RetroArch's command line, absolute and in RetroArch's order. Several files are
several elements, or one element joined by `|` the way RetroArch's own value joins them; a relative path raises
`ValueError`, as a relative `cwd` does. The CLI takes `--appendconfig PATH` on `savefile-location` and
`savestate-location`, repeated or `|`-joined, every path taken in order — RetroArch itself keeps only the last
`--appendconfig` flag it is given, so a launch that wants several files joins them into one value.

atlas reads each file with the parser it reads `retroarch.cfg` with and puts it where RetroArch loads it: after the
global cfg, before the core, content-directory and game overrides, the later file winning per key. The settings the
answer reads from RetroArch's configuration see the files: the layout keys, `auto_overrides_enable` and
`rgui_config_directory` — an appended `"false"` keeps every override unread, as RetroArch keeps it —
`libretro_directory`, where RetroArch looks for a core named by its file name alone (as `core_so` names it above; a full
path is loaded as given), `libretro_info_path`, which says where the core's `.info` is, and the keys a core's own save
rules read, such as `system_directory`. What the answer tells you about the files:

- **`appended-config-unreachable`** refuses the question when RetroArch could not open one of them — missing, a
  directory, unreadable, or hidden by the program's sandbox. RetroArch skips such a file and launches without it, so
  there is no answer with the redirect. A file that is not valid UTF-8 refuses the same way: RetroArch reads it and
  applies it, atlas cannot read what it sets, and the message says so. `data["file"]` is the path as you passed it.
- **`appended-config-overridden`** is a note, one per key: an override sets a layout key your file sets, and wins. The
  answer is the override's folder; `data` names the `key`, the override's kind (`layer`) and its `file`.
- **`appended-config-visibility-unestablished`** is a note, one per answer: whether RetroArch's sandbox shows the files
  and the folders they set was not established, so they were read as this host's paths. atlas models RetroDECK's sandbox
  and states this only where that model cannot tell; EmuDeck's and a bare RetroArch Flatpak's carry it always.
  `data["app_id"]` names the sandbox. A RetroArch on the host has no sandbox and never carries it.
- **`appended-config-not-read`** rides a catalogue entry's answer when the entry runs a standalone emulator: it never
  reads RetroArch's configuration, so the answer is the one without your files.
- A folder your file sets that is not an existing directory is `invalid-save-directory` with `layer` `appended`, as for
  any other layer: RetroArch refuses it, and because the merge shadowed the global cfg's own root, the platform default
  stands. On RetroDECK the folder is tested inside its sandbox, as RetroArch tests it: one the sandbox hides or does not
  hold — another app's `~/.var/app` tree, the host's `/var` — is refused even where the host has it, and one the model
  cannot tell is read as the host's — refused where the host has no directory there either — with the visibility note.
  Keep the file and the folders it names under your home directory, which the RetroDECK sandbox shares, and outside
  other apps' `~/.var/app/<app>/` trees, which it does not.

### Reading the file set

`file_set.state` is one of three honest states — branch on it:

- `"observed"` — `files` are real basenames currently on disk. A snapshot, **not** the complete save: `complete` says
  whether a verified rule card closes the universe. **`complete` is reserved and always `false` today** — closing the
  universe means establishing which files the core can write at all for the active mode, and no shipped card's evidence
  goes that far yet. Treat `false` as "no completeness claim", never as "atlas checked and the set is open".
- `"declared"` — `files` are the names this configuration writes, from source-verified world knowledge rather than a
  look at the directory: either a rule card for a deviating core (Flycast's VMU set), or, for an ordinary core, the
  standard rule — RetroArch names the save after the content and writes only `.srm` and `.rtc`, and which of the two a
  core fills is recorded per core and system. A declared name may still be a **template** — see below.
- `"unknown"` — atlas refuses to guess; `files` is empty. Fall back to your own knowledge, and treat that fallback as
  yours, not as atlas's answer.

**A declared set can be empty, and that is not the same as `"unknown"`.** For most cores RetroArch writes no save file
at all — they fill none of the two memory ids — and the answer says so: `state == "declared"` with `files == ()`. Read
`state`, not the length of `files`: empty-and-declared means atlas established there are none, empty-and-unknown means
atlas has not looked. The declared emptiness always carries `core-own-writes-unestablished`, because it is a statement
about the **frontend** only: DeSmuME fills no memory id and still keeps Nintendo DS saves somewhere of its own. Treat it
as "nothing to fetch through RetroArch's naming rule", never as "this content has no save".

**Declared beats what is lying there, and that is the point.** For a core whose files are recorded, atlas does not look
in the save directory at all: a file under the content's stem is evidence about the _past_ — what a core option wrote
before it was switched, what another core left behind — and it cannot carry a claim about where this configuration
writes now. So a stale `Game.rtc` beside a core that cannot write one never appears in the answer.

Two consequences worth planning for. The set is an **upper bound over the system**: whether _this_ cartridge carries a
battery or a clock is a fact about the game, which atlas does not read, so treat the names as the files to look for
rather than files that must exist. And the standard rule needs to know **which system** is being asked about, because
one core is not one behaviour — mGBA answers a Game Boy cartridge's clock and a Game Boy Advance cartridge's not at all.
The catalogue route knows the system and gets the declaration; `savefile_location(core_so=…)` asked on its own does not,
and the set stays `"unknown"` rather than narrowing to a guess:

```python
entry = install.emulators_for("gb").entries[0]        # the catalogue names the system
entry.savefile_location(content_path=rom).file_set    # declared: ('Game.srm', 'Game.rtc')

install.savefile_location(content_path=rom, core_so="mgba_libretro.so").file_set   # unknown — no system
```

### Naming the system yourself

The catalogue is where a system normally comes from, and one arrangement has none: a **bare RetroArch** carries no
frontend catalogue at all, so `emulators_for` there answers `emulator-catalogue-unavailable` and nothing ever names a
system. Say it yourself and the answer follows:

```python
install.savefile_location(content_path=rom, core_so="mgba_libretro.so", system=("esde", "gb"))
#   file_set: declared ('Game.srm', 'Game.rtc')
install.savefile_location(content_path=rom, core_so="mgba_libretro.so", system="Nintendo - Game Boy Advance")
#   file_set: declared ('Game.srm',)          — same core, same ROM path, different system
install.savefile_location(content_path=rom, core_so="mgba_libretro.so", system=("esde", "n64"))
#   file_set: unknown ()                       — the record covers no such system; nothing is invented
```

`system` takes what every other question here takes — a bare RetroArch's own word is the libretro database name, and any
table source's pair reaches it ("Naming a system: a name or a pair") — and it is never derived from the core. A core's
own metadata says which systems it _can_ run (mGBA declares Game Boy, Game Boy Color and Game Boy Advance); it cannot
say which one the content in your hand is, and guessing would answer a Game Boy question with Game Boy Advance
behaviour. Name it, or accept the answer below.

**Without a system, a record still answers where its systems agree.** Most cores are one behaviour: of the 66 recorded
cores, 65 write the same files for every system they cover, so the answer holds whichever of them the content is. It
comes with `file-set-across-systems`, whose `data["sources"]` and `data["keys"]` name exactly the systems the claim is
scoped to, one pair per index:

```python
c = next(c for c in placement.caveats if c.code == "file-set-across-systems")
list(zip(c.data["sources"], c.data["keys"]))   # [('esde', 'gb'), ('esde', 'gbc')] — it holds for these, no other
```

The one core where the systems disagree is mGBA, which is also the reason the records are keyed by system at all — it
answers a Game Boy cartridge's clock and a Game Boy Advance cartridge's not at all. There the set stays `unknown` until
you name one.

```python
fs = placement.file_set
if fs.state in ("observed", "declared") and not placement.needs:
    paths = [os.path.join(placement.dir, name) for name in fs.files]
else:
    paths = my_own_fallback(system)   # "unknown", or a name only you can complete — your table, your risk
```

### When one save is several kinds of file — `file_set.groups`

`dir` and `files` describe **one directory**, and for most answers that is the whole save. Some emulators write more
than one kind of thing, in more than one place, for one game: MAME keeps a machine's battery memory in `mame/nvram/`,
its dip switches in `mame/cfg/` beside an emulator-wide `default.cfg`, and hard-disk write-differences in `mame/diff/`.
Handing that back as one flat list would tell you the names and hide which of them are the player's progress and which
belong to every game at once.

`groups` is that decomposition. Where a **card** decomposed a declared answer it is **the complete list of places** —
`dir` and `files` are one of them, the first. The standard rule decomposes too, one group per file RetroArch writes —
the `.srm`, and the `.rtc` where the core fills it — so that each file carries its own size claim. On an observed answer
it is what was found in the directory that was read, which is not the same promise (see "an observation's groups"
below). Each entry carries its own resolved `dir`, its own `files`, two fields that answer two different questions, and
whether its files keep their size:

```python
for g in placement.file_set.groups:
    g.dir          # '/…/saves/arcade/mame/cfg'  — resolved, this group's own directory
    g.files        # ('default.cfg',)            — basenames within it, or None (see below)
    g.granularity  # whose is it: 'per-game-file' | 'per-game-files' | 'per-game-directory' | 'shared-card' | 'shared-file'
    g.role         # what is it:  'battery' | 'memory-card' | 'disk-diff' | 'high-score' | 'settings' | 'notes' | 'unknown'
    g.size_fixed   # does each file keep its size: True | False | None (not established)
    g.slots        # the console's slots that read these files: ('1',), ('A', 'B'), () where it keeps no slots,
                   # or None (not established)
```

`slots` names the slots of the console that read a group's files, in the emulator's own words — a PlayStation's `1` and
`2` (a PlayStation 2 multitap's `1B` … `2D`), Dolphin's `A` and `B`, Flycast's `A1` … `D2` — from the path the emulator
resolves for each slot. A card group holding two slots' files is one group per slot, and two slots set to one file are
one group read by both. A folder whose card names atlas cannot state (PCEE2's card folder it cannot list) names the
slots switched on to open a card there. `None` says which slots read the group is not established, never that there are
none: RPCS3's virtual memory cards, whose slot is a per-game setting atlas does not read, and PCEE2's card folder under
a PCSX2 ini, whose multitap cards an unread setting may add. The save portability answer leaves a part kept per slot in
such a group `unestablished` (`slots-unestablished`).

`per-game-directory` says the directory itself is the unit: everything below it belongs to one game, so a sync client
packs and moves the tree whole (Cemu's `usr/save/<save_id>` — the per-title MLC subtree — is the first). Its `dir` may
carry a `<save_id>` template, with the hole in `needs` and the fill spelled out in the answer's caveat beside its
`save_id_spelling`, exactly as the file-name templates do it — Cemu's MLC unit, Azahar's 3DS unit and Dolphin's Wii
`title/<save_id>/data` carry one.

Where a card decomposed the answer, one walk over `groups` reaches every directory that card knows about.
`placement.dir` and `placement.file_set.files` stay exactly what they always were — the first group's directory and the
names in it — so a client that reads only those keeps working unchanged and gets the save's own state, which is the part
cards state first.

**The two fields are separate because they are different facts**, and MAME is the case that proves it: `<machine>.cfg`
and `default.cfg` sit in one directory with the same role and differ only in whom they belong to. So neither field can
be read off the other, and a client needs both.

**The rule for a save-syncing client** is one line, and it is the reason `role` exists:

```python
mine = [g for g in placement.file_set.groups if g.role != atlas.ROLE_SETTINGS]
```

Take every role but `settings` and `notes` — dip switches and input maps are configuration, not progress, and notes
(`notes`: MAME 2010 keeps the debugger's per-machine comment files as `<driver>.cmt`) are the user's own words, worth
lifting deliberately — into a library's per-game notes, say — rather than copying blind as save data. And never copy a
`shared-card` or `shared-file` group between machines without thinking: those files belong to every game at once, so
restoring one game's copy overwrites every other game's state in them. A tool making a _complete_ backup takes them all;
that is the caller's decision, which is exactly why atlas names them rather than filtering for you.

**`unknown` is a role, and it is the one that is not a licence.** It means the file is on the machine and nothing atlas
read says what kind of data it is. Three ways to get there: no rule card covers this core, the card covers it and names
neither this file nor its directory's contents, or two parts of the answer name the one file with different roles (see
"each file is in one group" below). A fourth exists in the resolver and you will not meet it today — two of the card's
groups speaking for the same directory without naming files, so no one role follows — because no shipped card states
two; it is a guard against a card that one day might, not a case to write code for. What it does _not_ mean is that a
name was unavailable: a card that states a directory's role and refuses its file names — ScummVM's slot files, a WHDLoad
drawer — has said what lies there, and what is found there carries that role. It is a value rather than a missing field
on purpose. A save sync once read "no role stated" as "ordinary progress" and copied a settings file the user had chosen
on that device over the other device's, because while the directory was still empty the declared answer had named the
roles and the observed one that replaced it named none. So the line above keeps `unknown` groups, and that is a decision
you should make deliberately rather than inherit:

```python
mine    = [g for g in placement.file_set.groups if g.role != atlas.ROLE_SETTINGS]
unsure  = [g for g in mine if g.role == atlas.ROLE_UNKNOWN]   # yours to decide about, not to assume
```

Copying an `unknown` group is the same bet as copying a file no answer described at all — the difference is that you can
now see you are making it. A one-way backup takes them; a two-way sync that overwrites the other device's copy has
something to think about. What you must not do is read the word as `battery`.

**`high-score` is in that set, and it is the one role whose merge is different.** An arcade machine keeps one score
table for everyone who ever played it, so it is not one player's progress the way a battery save is. When two devices
have both played the same game, a battery save merges by taking the newer one — and a score table does not: neither
side's is stale, and the right answer is the higher entries from both. A client that treats every non-`settings` group
alike still does no harm here, because copying the newer table only loses scores rather than a save; a client that reads
the role can merge instead of overwrite. That difference is the whole reason it is not spelled `battery`.

**A directory can be stated without its files, and it is still a group.** Where an emulator writes save data under names
that follow from nothing atlas reads — MAME names a hard disk's differencing image after the disk's entry in the
machine's own ROM table, and its memory cards after an index chosen in the emulator's own interface — the group carries
`files=None`:

```python
for g in placement.file_set.groups:
    if g.files is None:
        take_whole_directory(g.dir)      # there is save data here and I cannot list it
    else:
        take(g.dir, g.files)
```

`None` is not `()`. An empty list would say _this directory holds nothing_, which is the one thing such a group does not
say. A group with `None` contributes nothing to the flat `files`, which keeps that list exactly the names you can look
for. The reason travels beside the answer as a `file-names-unestablished` caveat carrying `dir`, `role` and the
`citation` behind the reading — that is where the sentence a person reads lives, but it is no longer the only place the
directory appears, so one loop over `groups` is enough and there is no second structure to correlate.

**`size_fixed` says whether a file keeps its size from one session to the next.** `True` where the save hardware or the
format fixes it, so a file that comes back shorter than it was has lost content — a guard against a truncated write can
compare lengths. `False` where the length follows the content: a folder save (a directory per game, Dolphin's GCI
folder, a PCSX2 folder card, PPSSPP's `SAVEDATA` tree), and every file RetroArch writes while `save_file_compression` is
on, which the answer states as `save-files-compressed` naming the key and the config layer and file that set it. `None`
where nobody has read the size yet — never a claim that it varies, so treat it as you would a file you know nothing
about. One exception rides beside a `True`: `size-fixed-except-trailing-fill` names a file the emulator may write longer
or shorter by a trailing run of one fill byte — Genesis Plus GX reports its SRAM up to the last byte that is not `0xff`,
and mGBA reports a Game Boy Advance save as 128 KiB of `0xff` until the game first touches it and then at the size of
the save type it detected. Strip that trailing run of `data["fill"]` before comparing; what is still shorter has lost
content, which for mGBA is a session that detected a smaller save type than the file holds:

```python
fills = {c.data["file"]: c.data["fill"] for c in placement.caveats
         if c.code == atlas.CAVEAT_SIZE_FIXED_EXCEPT_TRAILING_FILL}
for g in placement.file_set.groups:
    if g.size_fixed is True and g.files:
        for name in g.files:
            guard_against_shrinking(g.dir, name, strip_trailing=fills.get(name))
```

**The granularity block is how you show "is the wanted option active, and where does it change".** `value` is the
grouping in force and `mode` names the rule-card mode behind it (an option value like `"enabled"` where one option
governs, the card's own mode name like `"per-game"` where a rule selects, `None` where no card speaks). **`mode` is for
display, `value` is for branching**: `value` speaks a closed vocabulary this page lists, and three gates reject anything
outside it — the rule-card loader, the `FileGroup` constructor and the vector validator. `mode` is held to no vocabulary
anywhere: it is whatever decided the grouping calls itself, a rule card's own mode name (`"internal-shared"`, Beetle
Saturn's) or a word a standalone resolver composes from the emulator's own configuration (`"folder+none"`, the two
GameCube card slots Dolphin.ini describes). It is an open set that reads differently per emulator. Show it, log it, put
it in a diagnostic; do not key behaviour on it. `readings` is one entry per switch that went into the selection — for
Flycast one, for Beetle Saturn its two sharing switches, and for hatari exactly the one write-protect option the loaded
content's class made relevant:

```python
g = placement.granularity
for r in g.readings:
    r.key           # 'beetle_saturn_shared_int'
    r.value         # 'disabled'   — live-read; None where nothing states it and the provenance says what applies
    r.provenance    # 'core default: …' | 'retroarch-core-options.cfg: …'  — where the value came from (prose)
    r.options_file  # the file to edit to change this switch — change it, ask again, the new answer confirms
for a in g.alternatives:
    a.mode          # 'internal-shared'                       — another reachable mode
    a.options       # (('beetle_saturn_shared_int', 'enabled'), ('beetle_saturn_shared_ext', 'disabled'))
    a.values        # ('shared-file', 'per-game-file')        — every grouping in that mode, its own first
    a.caveats       # ()                                      — what the reached answer says about a switch it reads and this one does not
```

An alternative names the **full option combination** that reaches its mode, so "switch to per-game saves" is a concrete
edit of concrete keys in a concrete file, not a guess — and a test holds it there: every alternative the conformance
corpus publishes, except any the test names as unappliable, is written into the fixture it came from and the question
asked again, and the answer has to select exactly the mode the alternative named — and, wherever that answer declares
its groups, state exactly the groupings its `values` named, and where it declares none, state the one word `values`
names as its `granularity.value` — and state, about the switches only it reads, exactly the caveats its `caveats` names.
One special value: `g.value == atlas.GRANULARITY_NONE` (only ever beside `save-writes-discarded`) means this
configuration keeps no save at all — the readings and alternatives are then exactly the way out.

**A mixed mode states every grouping.** `granularity.value` is _one_ word — the first group's — and for the mode in
force that is exact, because `file_set.groups` carries every part with its own grouping and role. An alternative has no
groups to show, so its `values` lists every distinct grouping of the mode it names, the mode's own first: switching to
FinalBurn Neo's shared mode adds a card every game shares beside the per-game save, and
`('per-game-file',
'shared-card')` says so where a single word used to hide it. A client that wants one word reads
`values[0]`. A mode that carries no group has no groupings to list; its `values` is then the one word the paragraph
above describes.

**An alternative states its own caveats.** `a.caveats` is what the answer reached by that edit will say about a switch
the mode reads and the answer in force does not — each caveat exactly as that answer will state it, and empty wherever
that answer says nothing of the kind. It lives on the alternative and never in `placement.caveats`, whose caveats are
about the answer in force. The case today is Dolphin's flip of slot A to a raw card or a GCI folder at a path only the
emulator's sandbox can spell: the alternative carries that path's `sandbox-path-untranslated`, which says why the card
adds no group to the answer reached — and so, beside a slot that carries one, no grouping to `values` — and it tells a
mode that keeps no such card from one whose card atlas cannot reach before the edit is written.

**Reading nothing of this keeps today's answer.** `groups` is empty where nothing decomposed the answer: an `unknown`
set has no files to decompose, and a **savestate** answer is never decomposed in any state — that question has already
said what its files are, this content's states under names the emulator itself chooses and the answer spells out
(`<stem>.state`, the numbered slots, the auto slot), so a role beside them would only repeat the question; the set also
picks up the `.png` thumbnail RetroArch writes beside a state, which any decomposition would part from the state it
belongs to. Empty means _not decomposed_, never _no files_. What changed is the savefile observation: an answer that
found files has a group for every one of them. Where `groups` is populated, `files` is still exactly the names lying in
`dir`: every group under the first group's directory, and for a declared set in the card's own order. So a card that
splits one list into two by role moves no name out of `files`. A part under another root that resolves into `dir` itself
lies there too: Flycast's shared VMUs and console flash stay in the system directory's `dc`, and with the save directory
set to that same `dc` their names are in `files` beside the per-game VMU's.

**Each file is in one group.** A directory and name appear in at most one entry of `groups`, and the type refuses a
repeat. The settings an answer is read from can still meet one file twice — Dolphin's slot A raw card configured onto
the path slot B's cartridge save lies at, xemu's disk image and EEPROM on one path, two DuckStation or PCSX2 slots on
one card, MAME asked about content named `default` (its per-game `<rom_stem>.cfg` is then the shared `default.cfg`) —
and the answer states the file once, its `slots` every slot that met on it. Where every claim agreed, as two slots on
one card do, that is all. Where they disagreed, the one group keeps a field only where every claim stated the same value
— `role` is otherwise `unknown`, `size_fixed` is `None`, and `granularity` is `shared-file`, because a file that is not
one game's alone is never synced as one game's — and a `file-set-claims-merged` caveat names the file (`data["dir"]`,
`data["file"]`) with what the claims said: `roles`, `granularities` and `size_fixed`, each value once in the order the
claims came, `size_fixed` spelled `true`, `false` or `null`. A list with one value is a field they agreed on. One name
in two directories is two files and stays two groups: Kronos writes `<rom_stem>.ram` under both `kronos/saturn` and
`kronos/stv`. A directory whose names are not established is one group the same way: two PCSX2 slots naming one folder
card, or Dolphin's `GCIFolderAPath` and `GCIFolderBPath` naming one folder, state each directory once, with its
`file-names-unestablished` once beside it and no collision named. The granularity block follows the merge too: Genesis
Plus GX content named `4Mbit_cart` makes the per-game `<rom_stem>.brm` the shared `4Mbit_cart.brm`, and that answer's
`granularity.value` and every alternative naming its mode say `shared-file`, the word of the one group the answer
states.

**An observation's groups are what was found, and they describe one directory.** A declared set lists the parts a card
states, including the ones no file has been written for yet, in the order the card states them; an observed set lists
only what is there, in the directory that was read. Its two lists come out of different passes — the groups follow the
declaration's order, `files` follows the observation's (sorted basenames where atlas globs a directory, the card's own
candidate order where it checks the card's names one by one) — so compare them by name, never by position.

**The parts a card keeps in another directory are in no group of an observed answer, and each one is a caveat instead.**
Two carriers, chosen by where the part lies. A part under _another_ root — Flycast's unmoved shared cards — is a group
only where the set is declared, and `file-set-spans-roots` carries it in either state. A part under the _same_ root in
another subdirectory is `file-set-directories-unread`, one caveat per directory and only on an observation: Kronos
declares three groups across `kronos/saturn` and `kronos/stv`, and an observation of the first states one group and
names `kronos/stv`; MAME 2010 declares eight directories, and an observation states one and names seven. A third code
rides along wherever the file names follow from nothing atlas reads: `file-names-unestablished` names a directory
whether or not the observation read it — the directory that _was_ read, for ScummVM's slot files and WHDLoad's drawer,
and three of MAME 2010's seven beside their `file-set-directories-unread`. Two codes on one directory are two facts
about it: that the names are not derivable, and that nothing read it.

So a backup tool that must reach every place a save lives walks the groups _and_ the caveats. The declared answer is
still the full map in one structure — every directory the card knows is a group there, including the ones no file has
been written for yet. On an observation, `groups` is what was found in the directory that was read, every other
directory the card knows _under that root_ is named in a `file-set-directories-unread` caveat with its resolved path in
`data["dir"]`, and the parts under another root are the `file-set-spans-roots` caveats, which carry their file names
too. A short `groups` list is never a statement that the other directories are empty; the caveats say what it is
instead, which is that they were not looked at.

### A file set can carry a hole

`needs` is the answer's holes, not the directory's alone. Some cores name a save after the content's own platform-native
id rather than its file name — Flycast in its `All VMUs` mode writes `<save_id>.A1.bin` … `.D1.bin` (one per connected
port; `VMU A1` mode moves port A1 alone), where `save_id` is the disc's product number read from the ROM's header. atlas
states that set in full, keeps the `<save_id>` token in the names, and lists `save_id` in `needs`:

```python
placement.dir        # '/…/saves/dreamcast'      — resolved, nothing left to do
placement.needs      # ('save_id',)              — one fact still missing, and it is a file-name fact
placement.file_set   # declared: ('<save_id>.A1.bin', '<save_id>.B1.bin', '<save_id>.C1.bin', '<save_id>.D1.bin')
```

So check `needs` before joining names onto `dir`, exactly as you already do before using `dir` itself. A template is the
whole answer atlas can give: identifying content is not locating a save, so atlas opens no ROM to read an id out of it —
save where the emulator itself keys its saves by what the disc says and reads it to choose them, which atlas then reads
the same way (Dolphin's GameCube and Wii discs, the Dolphin section below). A `save_id` hole need not stand in any name
at all: Dolphin's GCI folder holds one that picks the files whose header carries the id, and a
`file-membership-by-header` caveat says how to fill it (the Dolphin section below).

Before filling, check the value against the spelling the answer states beside the fill:

```python
fill = next(c for c in placement.caveats if "save_id" in c.data)
atlas.checked_save_id(fill.data["save_id_spelling"], value)  # raises ValueError on a value of the wrong shape
```

A low word handed over where the hole takes the whole title id is such a value.

**Composing the two.** Fill `save_id` from whatever supplier knows the platform's id scheme — for example
[argosy-sigil](https://github.com/rommapp/argosy-sigil), which derives platform-native ids from ROM binaries and
deliberately leaves the emulator-side prefix and suffix to its consumer. It is _one_ supplier, not a dependency: atlas
neither imports it nor assumes it. For this hole sigil reads the product number in the Dreamcast disc header
(`T-8111N`), marked experimental, and trims it; Flycast, at `1dac369`, the build atlas reads, also replaces a space and
each of `/\:*?|<>` in the id with `_`, while sigil replaces nothing, so replace those in the id first, then fill. Where
sigil's id and a hole's spelling part in other ways, for Flycast and for the other holes, the comparison is §5 of
[`sigil-territory.md`](research/sigil-territory.md). A RomM server from 5.3.0 on runs sigil over its library during a
scan and serves what it read on every ROM whose scan read an id: `title_id`, `save_target` (sigil's `save_id`) and
`save_target_layout` (its `usage`) — a second way to the `save_id` without opening the ROM, though not to sigil's
`raw_serial`, the one sigil field holding both words the Cemu hole takes (§5); a low word alone is matched against the
title directories the Cemu answer lists instead (below). sigil also resolves which files under a save root belong to a
game; atlas answers that question itself (§3 there says why), so a client takes only the id from sigil. The one place
atlas states the rule rather than the files is Dolphin's GCI folder, where a file is a game's by bytes inside it:
without a disc to read it names the folder, the bytes and the value to compare, and the caller reads the files; with one
it compares those four bytes itself and names the files (the Dolphin section below). atlas's answer is not a claim about
every file a core writes past the frontend. Of the cores sigil's table covers, three are where the two part on this: for
Handy, SAME CDi and Nestopia on FDS, sigil's rows name files they attribute to the core itself, while atlas names only
what the frontend writes — nothing for Handy and SAME CDi, `<stem>.srm` for Nestopia — and whether the core writes more
is open (§2 there). Where no supplier knows the id, an unfilled template still tells you the shape, the count and the
directory — enough to recognize the files once they exist.

**When there is no id, the names change — and atlas says so.** The emulator uses the id only if the content carries one:
Flycast reads it from a Dreamcast disc header, and arcade content (or a disc that states none) is named after the ROM
instead. atlas cannot tell those apart — reading a ROM's header is identification, not location — so it states the
id-keyed set and puts the alternative in a `filenames-content-conditional` caveat, machine-readably and already filled
as far as atlas can fill it:

```python
c = next(c for c in placement.caveats if c.code == "filenames-content-conditional")
c.data["files"]                   # ['<save_id>.A1.bin', '<save_id>.B1.bin', …]  — the stated set
c.data["files_without_save_id"]   # ['Game.A1.bin', 'Game.B1.bin', …]           — if the content has no id
c.data["files_established_for"]   # 'console'  — which content class the set itself was established for
c.data["citation"]                # the source behind both, for when you need to check
```

The branch rule is the same question as filling the hole: ask your id supplier: an id → the first set with `save_id`
substituted; no id for this content → the second set, which needs nothing from you. No id from the supplier is not
always no id in the content: sigil gives none for some product numbers Flycast still names the file after (§5 of
[`sigil-territory.md`](research/sigil-territory.md)).

`files_established_for` is the second half, and it is about _which files exist_, not how they are spelled: Flycast
connects four VMUs on a Dreamcast and two on a Naomi board, so for arcade content two of the four stated names never
appear. When the key is present, treat the list as established for that content class only — outside it, the set is a
shape, not an inventory.

**A save can lie under two roots — and every part is stated.** Where a mode moves only part of the save — Flycast's
`VMU A1` moves the first controller's VMU under the save root and leaves the other three plus the console flash behind —
the parts that stay carry their own directory and files: as entries in `file_set.groups` where the set is declared, and
always as one `file-set-spans-roots` caveat per part, whose `data` names the resolved `dir` and the `files`. Resolved
means resolved: a part that stays "in the system directory" reports the content's own directory on a machine whose flag
moved that root, the same way the answer's `root_kind` would. The flat `files` stays the answer's own directory, as it
always was — walk `groups` where the set is declared, take the caveats' data on any state, and no part is missed.

**`root_kind` says which anchor won, and a card does not decide it alone.** A core whose card roots its saves in the
system directory (Flycast's shared VMUs) is not automatically anchored at `system_directory`: RetroArch hands such a
core the _content's_ own directory when `systemfiles_in_content_dir` is set or the key is cleared to nothing, and atlas
answers `content_directory` there — with `content_dir` in `needs` when you named no content. Where no config states the
key at all, the answer is RetroArch's platform default (`system` under the config tree), not a hole: a configured value
is never something you are asked to fill.

**The layering trap.** An id from such a supplier describes the platform's own structure, which is not automatically a
structure on the host. sigil's PS2 `save_id` (`BASLUS-…`, RomM's `save_target` for the same disc) names a directory
_inside_ a memory card image; whether anything of that is visible as a file at all is decided by the emulator's mode —
which is what atlas's `granularity` answers (`shared-card` for LRPS2's default: one `Mcd001.ps2` for every game, no
per-game path anywhere). Ask atlas first, then decide whether the identifier is relevant to a filesystem operation at
all.

**Two cores can write one folder.** PCEE2 and LRPS2 each compose `<system>/pcsx2/memcards` for their memory cards
themselves, so where both keep their cards there, each one's answer carries `save-files-shared-with-core` naming the
other: `data["core"]` names the other core by its card key (`pcsx2` on PCEE2's answer, `pcee2` on LRPS2's) and
`data["dir"]` the folder both write — the link's target where a link leads there, as `physical_dir` is. It is decided
for the game you ask about: read from the other core's own answer for the same content, so the other core not installed
states nothing, and neither does LRPS2 put in its per-game mode for that game — globally or by a per-game or per-folder
options file — on either answer, even though LRPS2 running other games may still write the folder; PCEE2 with both slots
switched off keeps no card, and LRPS2's answer then names no other core either. A card either core uses there can be the
other's too, so sync or back that folder up once, not once per core. Which cards PCEE2 uses comes from its two slot
switches and the folder's own listing: a slot's card option names a card only where the folder holds it, and the slot's
default — or the first card listed, where the default is not there — stands otherwise. Where the folder cannot be
listed, or a standalone `PCSX2.ini` stands under `<system>/pcsx2/inis` (the core adopts its memory-card settings), the
answer names the folder with `file-names-unestablished` and no file names.

### Placement caveats worth branching on

| Code                                       | Meaning                                                                                                                                                                                                  |
| ------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `sorted-dir-missing`                       | `dir` does not exist yet; RetroArch creates it on first save or reverts to `fallback_dir`                                                                                                                |
| `sorted-dir-uncreatable`                   | a file blocks the sorted dir — `dir` already is the unsorted root, `fallback_dir` is `None`                                                                                                              |
| `dead-symlink`                             | the directory is reached through a dead link; nothing can land there                                                                                                                                     |
| `symlink-loop`                             | the link chain never settles (`ELOOP`); nothing can land there either — check both codes                                                                                                                 |
| `save-dir-unlistable`                      | the directory could not be listed (`data["path"]`): `file_set` is _unknown_, not "no saves"                                                                                                              |
| `per-game-override`                        | this game's gamelist entry selects a different emulator (`data["label"]`) — ask with `content_path`                                                                                                      |
| `per-game-alternative-emulator`            | some games of this system select a different emulator — `data["count"]`, per label in `data["emulators"]`                                                                                                |
| `per-game-overrides-present`               | games carry emulator settings files layering over this answer (`data["token"]`, `dir`, `key`, `count`)                                                                                                   |
| `per-game-layer-unread`                    | whether any per-game config exists was not checked (`data["dir"]`, `data["key"]`) — not "none does"                                                                                                      |
| `per-game-build-layer-unread`              | a per-game layer the emulator's BUILD ships, at a path the build decides — never listed, never counted                                                                                                   |
| `cfg-value-rejected`                       | the file sets a value the emulator cannot read, so the value it had keeps governing                                                                                                                      |
| `appended-config-overridden`               | an override wins a layout key a file you appended sets (`data["key"]`, `layer`, `file`) — the answer is the override's                                                                                   |
| `appended-config-visibility-unestablished` | whether the program's sandbox shows the appended files was not established — read as the host's paths                                                                                                    |
| `save-directory-visibility-unestablished`  | save folder's or working directory's sandbox visibility unknown — host-read; a cfg or override folder under `/run/user` also carries `sandbox-path-untranslated`                                         |
| `cwd-hidden-in-sandbox`                    | RetroDECK's sandbox shows no directory at `data["cwd"]`: RetroArch runs in `data["working_directory"]` instead                                                                                           |
| `appended-config-not-read`                 | a standalone emulator reads no RetroArch config — the appended files change nothing in this answer                                                                                                       |
| `core-unaudited` / `core-suspect`          | no rule card for this core yet / options scan shows save-related keys nobody has verified                                                                                                                |
| `core-multi-option`                        | granularity deliberately unstated — depends on options atlas does not interpret (named in it)                                                                                                            |
| `filenames-content-conditional`            | the file set depends on the content: `data` carries the id-less spelling and the scope token, below                                                                                                      |
| `file-set-spans-roots`                     | part of the save stays under `data["dir"]` (`data["files"]`) — also in `groups` when declared                                                                                                            |
| `file-names-unestablished`                 | save data lives in `data["dir"]` and its names follow from nothing atlas reads — back it up whole                                                                                                        |
| `file-membership-by-header`                | a file of `data["dir"]` is the game's when its bytes at `offset`, `length` long, equal the `save_id` fill or `game_code` — Dolphin's GCI folder, below                                                   |
| `psn-save-prefix-may-differ`               | the unit matches by a PlayStation Network id (`data["prefix"]`); the game may save under its disc release's id instead                                                                                   |
| `ps3-save-prefix-may-differ`               | a PS3 unit matches by the title id (`data["prefix"]`); the game names its own folders and may keep some under another id                                                                                 |
| `redirect-outranked`                       | this machine's configuration outranks a stated redirect route, or makes it not apply (`data["argument"]`, `data["key"]`) — below                                                                         |
| `save-id-candidates`                       | the title directories the NAND or MLC holds, each spelled as the `save_id` it fills (`data["titles"]`) — below                                                                                           |
| `file-set-claims-merged`                   | two parts of the answer named one file and disagreed; it is one group, `data` lists what each said                                                                                                       |
| `file-set-directories-unread`              | this card also writes into `data["dir"]`, which the observation did not read — not "it is empty"                                                                                                         |
| `file-set-across-systems`                  | no system was named; the set holds for every system `data["sources"]` and `data["keys"]` name and for no other                                                                                           |
| `save-record-ambiguous`                    | the system asked stands for several ES-DE systems, and core `data["core"]`'s record states different files for the ones it holds (`data["sources"]`, `data["keys"]`), so no file set is applied          |
| `save-record-partial`                      | the system asked stands for several ES-DE systems, and core `data["core"]`'s record holds no entry for `data["sources"]` / `data["keys"]`: the set is the held ones' files, and states nothing for these |
| `save-record-unrecorded`                   | core `data["core"]`'s record holds no entry for the system asked (`data["source"]` and `data["key"]`, or `data["sources"]` and `data["keys"]` for several pairs), so no file set is applied              |
| `core-unqueryable`                         | the core could not be queried, `library_name` unknown — `data["reason"]` says which way                                                                                                                  |
| `core-generation-mismatch`                 | the recorded deviation names an option this core does not register — not applied, standard frame                                                                                                         |
| `core-generation-unestablished`            | the core could not be read, so its generation is unknown — the recorded deviation is not applied                                                                                                         |
| `core-option-value-unestablished`          | the core fits the card, but nothing states the value governing it — not applied, standard frame                                                                                                          |
| `core-options-unaudited`                   | card applied, answer unchanged: the core registers options its audit never examined (`data["added"]`)                                                                                                    |
| `core-mode-unestablished`                  | the card's selection rule could not decide (`data["reason"]` is a slug, below) — not applied                                                                                                             |
| `option-entry-retired`                     | the options file carries a key this core generation retired — the value there stopped applying                                                                                                           |
| `save-inside-content`                      | no separate save file exists: the loaded content file itself takes the writes — your call                                                                                                                |
| `save-inside-image`                        | the saves live inside `data["image"]` (a disk image), laid out per `data["layout"]` — whole-file                                                                                                         |
| `save-writes-discarded`                    | nothing keeps a save at all: the writes are discarded — the granularity block names the way out                                                                                                          |
| `save-files-compressed`                    | RetroArch compresses the files it writes (`data["key"]`, `layer`, `file`) — those groups' `size_fixed` is false                                                                                          |
| `save-files-shared-with-core`              | another core (`data["core"]`) writes its save files in the same folder, `data["dir"]` — sync or back it up once, not per core                                                                            |
| `size-fixed-except-trailing-fill`          | `data["file"]` keeps its size but may grow or shrink by a trailing run of `data["fill"]` alone — below                                                                                                   |
| `save-root-redirected`                     | the emulator's own config routes saves to `data["path"]`, outside every root kind — do not skip                                                                                                          |
| `save-root-revoked`                        | a flatpak override revokes the tree the save root lives under — writes never land here on the host                                                                                                       |
| `save-root-unresolvable`                   | the save trees anchor at the frontend _process's_ state (its cwd, its environment) — `data` names them                                                                                                   |
| `content-dir-observation`                  | the files were observed in the ROM's own directory — content files share the name, see below                                                                                                             |
| `content-path-unnamed`                     | the content path names no file; no file names stated, nothing observed                                                                                                                                   |
| `marker-missing`                           | health: the config marker this installation is detected by is gone                                                                                                                                       |
| `not-set-up`                               | health: RetroDECK is installed and its marker is not there — every other answer refuses with this                                                                                                        |
| `marker-unreadable`                        | health: the marker exists and its bytes could not be read                                                                                                                                                |
| `marker-invalid`                           | health: the marker parsed to something unusable                                                                                                                                                          |
| `root-missing`                             | health: the installation's own root is not an existing directory                                                                                                                                         |
| `saves-root-missing`                       | health: its saves root is not an existing directory                                                                                                                                                      |
| `bios-root-missing`                        | health: its BIOS folder is not an existing directory                                                                                                                                                     |
| `roms-root-missing`                        | health: the ROM root its frontend launches from is not an existing directory                                                                                                                             |
| `roms-root-not-absolute`                   | health: ES-DE's `ROMDirectory` is not an absolute path — no ROM root to check                                                                                                                            |
| `config-unreadable`                        | health: a bare RetroArch's or RetroDECK's `retroarch.cfg`, or the ES-DE settings that set the ROM root, could not be read                                                                                |
| `emulator-config-missing`                  | the settings file that would name the place is not there — the place is the defaults', not a reading (see below)                                                                                         |
| `companion-config-missing`                 | health: EmuDeck's claimed `org.libretro.RetroArch` config is gone or broken                                                                                                                              |
| `catalogue-invalid`                        | health: an `es_systems.xml` ES-DE refuses its whole catalogue load on — no systems run                                                                                                                   |
| `content-tree-unwired`                     | health: a texture/mods hub tree exists that no emulator-side link reaches — filed content is lost                                                                                                        |
| `unverified-version`                       | the rule card was never verified against this emulator version                                                                                                                                           |
| `arrangement-unverified`                   | this arrangement has never been observed live — the answer is derived (see above)                                                                                                                        |
| `arrangement-version-drifted`              | it was observed, on another version than this machine runs — re-verification pending                                                                                                                     |
| `sandbox-path-untranslated`                | a configured path exists only inside the emulator's Flatpak sandbox; nothing there was read                                                                                                              |
| `entry-format-unclaimed`                   | launchable: the running core does not claim this format — attempted, never refused, and unestablished                                                                                                    |
| `archive-contents-unread`                  | launchable: RetroArch opens the container and picks by the core's claims — the inside is unread                                                                                                          |
| `entry-format-unestablished`               | launchable: what the running entry reads was never established — not the same as "refuses"                                                                                                               |
| `entry-format-content-unread`              | launchable: the running entry's loader takes the extension and then reads the content, which atlas does not                                                                                              |
| `entry-format-build-dependent`             | launchable: the builds the running entry's loader card serves disagree on this extension — neither a take nor a refusal holds                                                                            |
| `emulator-list-derived`                    | the entries/systems come from the installed cores' own `.info`, not a catalogue — no launch command                                                                                                      |
| `platform-unmapped`                        | the asked id or system corresponds to no platform knowledge — don't invent a folder from the raw id                                                                                                      |
| `platform-source-unknown`                  | the asked pair names a source the platform table does not include — check the source name against the listed ones                                                                                        |
| `platform-excluded`                        | the source has the asked key and the table places it on no system on purpose — `reason` says why                                                                                                         |
| `platform-parts-unestablished`             | the pairs share the system only through different parts or overlaps of it, which the table cannot compare — `sources` and `keys` name those pairs                                                        |
| `platform-version-unapplied`               | a version was not applied: a bare folder pair names no single source, and an own-source pair is read live, never through the table                                                                       |
| `platform-unknown`                         | a catalogue's `<platform>` token is outside the platform vocabulary — ES-DE warns and drops it too                                                                                                       |
| `platform-scraping-ignored`                | the catalogue tags this system `ignore` — a deliberate opt-out, not a missing tag                                                                                                                        |

Two of those codes state per-game facts from different places, and they are distinct codes on purpose (#311).
`per-game-alternative-emulator` is a statement about the **frontend**: some games of this system select a different
emulator — `data["count"]` in total, and `data["emulators"]` maps each selected emulator label to how many games select
it, so you can tell whether this answer is even about the emulator that will run. `per-game-overrides-present` is a
statement about the **emulator**: some games carry a settings file that layers over this very answer, with `token`,
`dir` and `key` beside the `count`. Both can ride the same answer at once, because they come from different places —
switch on the code.

#### The values inside `data`

Three shapes, and the shape is fixed per **`(code, key)` pair** — not per key name. The same name means different things
under different codes: `options` is a list on `core-multi-option` and `core-generation-mismatch` and an object on
`core-mode-unestablished`; `key` is one config key as a string on `sandbox-path-untranslated`, `cfg-value-rejected` and
their siblings, and a list of them on the three codes that name a whole set of keys a per-game file could answer
differently (`per-game-layer-unread`, `per-game-overrides-present`, `per-game-build-layer-unread`); `declared` is one
declared path on the firmware requirement codes and a list on `firmware-declaration-unread`. Switch on the code first,
then read the key. A test holds this: every `(code, key)` in the conformance corpus carries one JSON type and never two.

- **a string** — one value, e.g. `dir`, `core`, `count`;
- **a list** — several values, in the order this answer states them;
- **an object** — one string said about each of several subjects, at seven pairs and only there:
  `per-game-alternative-emulator`'s `emulators` (each selected emulator label to how many games select it),
  `core-mode-unestablished`'s `options` (each option key to the value read for it), `firmware-search-candidates`'s
  `readings`, `images` and `image_regions`, each keyed by the path of a file the BIOS search kept,
  `save-part-unestablished`'s `cartridges` (each cartridge kind to the verdict for it), and
  `platform-source-version-differs`'s `pins` (each project a platform table column is read from to its pinned version).
  `image_regions` is not spelled `regions` precisely because other codes already spell `regions` as a list: no new key
  takes a name another code already gives a different shape. The names that already do are listed in the test that holds
  this.

A list is a JSON array, never a string you split on `", "`, and a one-element list is still an array — MAME's
`per-game-layer-unread.key` names a single ini setting and spells it `["state_directory"]`, because its siblings under
that code name several and a client must not have to test the type first. The save side spells these pairs as lists:
`filenames-content-conditional`'s `files` and `files_without_save_id`, `file-set-spans-roots.files`,
`file-set-across-systems`'s, `save-record-ambiguous`'s and `save-record-partial`'s `sources` / `keys` (and
`save-record-unrecorded`'s, where several pairs were asked), `core-mode-unestablished`'s `users` / `skipped` /
`unestablished`, `per-game-layer-unread`'s `key` / `files` / `unlistable`, `per-game-overrides-present.key`,
`per-game-build-layer-unread.key`, `core-multi-option.options`, `core-generation-mismatch.options`,
`core-mode-unestablished.members`, `core-options-unaudited`'s `added` and `removed`, `unverified-version.missing` and
`patch-formats-unestablished.formats`. The firmware side spells `regions` (on `firmware-path-names-no-file`,
`firmware-search-unverified` and `core-mode-unestablished`), `core-mode-unestablished.unstated`,
`firmware-declaration-unread.declared`, `firmware-directory-holds-no-image.paths`,
`firmware-scan-incomplete.unreadable`, `files` (on `core-without-systemname` and `system-assignment-derived`),
`system-assignment-may-hide-cores.cores`, the parallel `sources` and `keys` naming several systems or pairs (on
`firmware-core-substitute`, `system-ambiguous`, `system-unanimous` and `system-pairs-conflict`, as
`file-set-across-systems` and `save-record-ambiguous` and `save-record-partial` name them on the save side and
`platform-parts-unestablished` on the platform side, and on the refusals `standalone-unsupported`,
`standalone-variant-unestablished` and `core-file-foreign` an entry of a shared answer states for every candidate in
place of `source` and `key`, #784 D69) and `database` on both `core-without-systemname` and `system-assignment-derived`.
Order is contractual: it is the order the answer states, and two caveats naming the same names in different orders are
two statements.

An empty list and an absent key are different answers, and which a pair gives is fixed. `[]` says this answer states no
names under that key; whether none exist, none were read, or a listing failed is the code's business and the message's,
not the empty array's. Read off the emitters, and measured wherever the corpus reaches it: the pairs always stated and
carrying `[]` when they hold nothing are `file-set-spans-roots.files`, `system-assignment-derived.database`,
`core-without-systemname.database`, `core-options-unaudited.removed` and `core-mode-unestablished.unstated` wherever it
explains a core's firmware group; the ones present only when they have something to say, and simply absent otherwise,
are `core-mode-unestablished.members`, `per-game-layer-unread.unlistable`, `unverified-version.missing` and the per-user
`skipped`, `unestablished` and `build`. `per-game-layer-unread.files` is neither, because that code has four emulators'
emitters and they do not agree: MAME's states it, `[]` there when only a failed listing is left to state, and states no
`token`, while the DuckStation, PCSX2 and Dolphin emitters state `token`, `dir` and `key` and no `files`. Test for the
key before reading it.

A key a client **branches** on is a value from a closed set, never a sentence. Five of them are set out below; the two
others the constructor closes — `firmware-search-candidates`'s `readings` and `system-firmware-world-knowledge`'s
`evidence` — are documented with the question each rides on. (Older enumerations spell themselves their own way too:
`arrangement-unverified`'s `kind` is snake_case, and `verification`, `verdict`, `need` and `status` are closed sets.)

`core-mode-unestablished.reason` — why the card's selection rule could not decide. The sentence that used to sit here is
in `message`, and what it embedded is a key of its own (named in the third column):

| reason                                | what could not be decided                                                                                                | what the sentence embedded               |
| ------------------------------------- | ------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------- |
| `active-user-unrecorded`              | which user account the emulator runs as — nothing on disk records it                                                     | —                                        |
| `user-listing-unestablished`          | the user tree could not be listed, so which users exist is unknown                                                       | —                                        |
| `no-user-directory`                   | no user directory was found at all                                                                                       | —                                        |
| `no-listed-user-account`              | directories were found and the emulator's own listing keeps none of them                                                 | —                                        |
| `listed-user-account-unestablished`   | whether the listing would keep any of them was not established                                                           | —                                        |
| `configured-user-tree-named`          | the configured user is listed here, and its tree is the one named                                                        | —                                        |
| `configured-user-setup-unestablished` | whether the configured user is set up here was not established                                                           | —                                        |
| `configured-user-not-set-up`          | its directory exists and no file lists it as that user                                                                   | —                                        |
| `configured-user-has-no-tree`         | nothing here answers to the configured id                                                                                | —                                        |
| `no-user-preselected`                 | the configuration preselects no user                                                                                     | —                                        |
| `configured-user-id-unread`           | the id is stated in a construct atlas does not read                                                                      | —                                        |
| `configured-user-reach-unestablished` | whether the emulator's own listing reaches the user a launch would open                                                  | —                                        |
| `unset-user-id-is-listed`             | nothing is recorded — or an empty value is — and that empty id is one the listing holds                                  | —                                        |
| `first-listed-user-opened`            | the configuration records no user the listing holds, and the emulator opens the smallest listed id itself                | —                                        |
| `first-user-created`                  | the listing holds no user, and the emulator creates the first one at start                                               | —                                        |
| `emulator-build-unestablished`        | which rule picks the user turns on the emulator's build, and the build here is not one atlas reads                       | `build`                                  |
| `region-decided-by-disc`              | which console region boots is the running disc's                                                                         | `unstated`[^rd]                          |
| `disc-format-unread`                  | a question named the game's content and its image is of a format atlas does not read                                     | `content_path`, `disc`, `extension`[^rd] |
| `disc-unread`                         | a question named the game's content and its image, read or not, decided no region                                        | `content_path`, `disc`, `status`[^rd]    |
| `content-unopenable`                  | a question named the game's content and the emulator itself does not open it                                             | `content_path`, `extension`[^rd]         |
| `region-property-unread`              | a question named the game's content and DuckStation's `custom_properties.ini`, which can name its region, would not read | `content_path`, `path`[^rd]              |
| `data-root-decided-by-launch`         | the emulator's root is picked from the launch environment                                                                | —                                        |
| `slot-holds-agp-device`               | the slot's GBA cartridge adapter reads a `.sav` this host could not examine, so whether it holds a save is unestablished | `slot`                                   |
| `slot-device-uninterpreted`           | the configured slot device is one this card cannot read                                                                  | `slot`, `value`                          |
| `session-override-set`                | a per-session override (a movie or netplay session) is set                                                               | `key`                                    |
| `hdd-path-unset`                      | no hard-disk image is configured, so there is no disk to save onto                                                       | —                                        |
| `mlc-launch-flag-outranks-config`     | an `--mlc` launch flag outranks the configuration                                                                        | —                                        |
| `virtual-sd-disabled`                 | the emulated SD card is switched off                                                                                     | —                                        |
| `content-class-unnamed`               | the answer splits on the content's class and no content was named                                                        | —                                        |
| `content-class-unrecorded`            | the content's extension is outside every class the card records                                                          | `extension`                              |
| `archive-format-unread`               | the loaded archive is in a format atlas reads none of                                                                    | `extension`                              |
| `archive-unread`                      | the loaded archive's member list did not come back                                                                       | `status`                                 |
| `archive-content-ambiguous`           | the archive holds two WHDLoad volumes and the core's listing order picks one                                             | `volumes`                                |
| `archive-member-pinned`               | the launch path pins one member inside an archive, a shape no mode states                                                | `member`                                 |
| `archive-content-unrecognised`        | nothing inside the archive is a class, and its listing order picks what is mounted                                       | `entries`                                |
| `archive-content-mixed`               | the archive holds several classes and the core plays them all off one playlist                                           | `classes`                                |
| `hd-image-unread`                     | the hard-disk image's own filesystem decides the boot, and nothing here reads it                                         | `extension`                              |
| `hd-boot-absent`                      | the volume carries neither a startup script of its own nor a slave, so none boots                                        | —                                        |
| `whdload-savepath-unrecorded`         | WHDLoad is pointed somewhere other than the volume the modes are built on                                                | `savepath`, `savedir`                    |
| `whdload-prefs-unread`                | WHDLoad's prefs are there and this machine did not yield them                                                            | —                                        |
| `volume-boots-itself`                 | the mounted volume runs its own startup script, and it is read-only                                                      | `container`                              |
| `emulated-model-unrecorded`           | the emulated machine is outside the class's modes, or is not decided here at all                                         | `model`                                  |
| `savepath-config-unreadable`          | the emulator's own save-path configuration could not be read                                                             | —                                        |
| `savepath-untranslatable`             | the configured save path has no host spelling                                                                            | `path`                                   |
| `card-index-outside-recorded-names`   | card-image index options select files the recorded names do not cover                                                    | `options` (an object)                    |
| `ini-presence-unestablished`          | whether an ini on the search path exists could not be established                                                        | `members`                                |
| `ini-search-path-unlistable`          | a search directory could not be listed, so a higher ini may shadow what was read                                         | —                                        |
| `ini-outranked-by-cascade`            | inis on the search path outrank the one read, and which applies is binary-internal                                       | `members`                                |

[^rd]: `regions` and `dir` ride this reason and always did — they were keys of their own before this round, not facts
    lifted out of the sentence. `unstated` is the one that was: where the caveat explains a core's firmware group, it
    names the regions of the core's route that group carries no option for, in the route's order, and is `[]` where the
    group states every region; the sentence still names them. The DuckStation ranking also states this reason, naming
    the regions its candidates span, so no region is unstated there and it carries no `unstated`. The four reasons a
    question naming the game's content can end on — `disc-format-unread`, `disc-unread`, `content-unopenable`,
    `region-property-unread` — take `region-decided-by-disc`'s place on that group and carry the same `regions`,
    `unstated` and `dir`, the subject as `core_so` or, for DuckStation, `token`, plus `content_path` (the path the
    question named). `disc` is the image the region would be read from — that path, its playlist's first entry, the
    archive entry RetroArch extracts, spelled `<archive>#<entry>`, or the `.toc` Beetle PSX loads beside the content —
    on the two disc reasons; `status` is one of `missing`, `unreadable`, `not-a-disc`, `codec-unavailable` (a CHD codec,
    or the `zlib` a PBP's blocks need, the running Python lacks), `sector-invalid` (a sector Beetle reads fails its
    checksum) and `boot-line-absent` (Beetle's `SYSTEM.CNF` holds no `BOOT`); `extension` is a suffix without its dot;
    `path` is the properties file that would not read.

Five keys ride the sixteen per-user reasons independently of which one it is, so read them by presence rather than by
reason: `users` is always there and names the users whose trees the per-user groups point at — where none was found it
holds the single user the emulator starts with, a compiled default rather than one seen on this machine, and where the
listing came back short the answer's own `dir` names that user's tree whatever `users` holds; `configured_user` is there
whenever the configuration records a user id, including on reasons whose name does not mention one; `skipped` names
entries the emulator's own listing passes over, and `unestablished` those atlas could not decide — a deciding file it
could not look at, or an entry whose own `stat` failed, which leaves not even its kind known; and `build`, on Vita3K's
answers alone, names the release read wherever one was read — the build whose rule the answer applied, or, under
`emulator-build-unestablished`, the value no pinned build answers for — and is absent where nothing states a build.

`core-unqueryable.reason` — how the core probe came back. atlas loads the `.so` the way RetroArch does, in a subprocess,
and asks it what it calls itself; every way that read fails used to arrive as the same silence. The value is what the
machine observed and nothing else, so it is the one thing that separates a broken core from a host that cannot probe at
all:

| reason                | what was observed                                                                   |
| --------------------- | ----------------------------------------------------------------------------------- |
| `binary-inaccessible` | the `.so` did not `stat` — nothing there, or a path component that cannot be walked |
| `no-interpreter`      | nothing here could run a probe, so no process was started                           |
| `not-started`         | an interpreter was named and the spawn itself failed                                |
| `unloadable`          | this process's loader would not open the `.so`                                      |
| `crashed`             | the probe died by signal before printing the line that names the core               |
| `timed-out`           | the probe was killed at the timeout before printing that line                       |
| `unusable`            | the probe ended by itself and what it printed names no core                         |

`no-interpreter` is the one to act on rather than investigate: a frozen host registers an interpreter
(`register_core_probe_interpreter`) and every core answers. `unloadable` need not be about the core either — typically a
library the core declares it needs is not resolvable from the interpreter the probe runs under, though a `.so` that
loader can make no sense of lands there too. Either way, making the load work makes the same `.so` answer on the handle
you already hold, because a refusal from a probe that ended on its own is asked again rather than remembered. The
loader's own message stays at the machine seam and is in no answer, so the reason is what a client acts on. A crash or a
hang **after** the core named itself is not here at all: the probe prints that line before it takes the risk, so the
answer stands and no caveat rides.

The key is absent on the one route where no probe was made: a core whose location the configuration never established
has nothing observed about it, and the caveat states `core_so` alone. Test for the key before reading it.

`emulator-config-unreadable.reason` — set where the read got somewhere and still could not answer. Six values are the
scalar reader's own refusals — `second-document`, `anchor-or-alias`, `tag`, `substitution-cycle`,
`substitution-unknown`, `not-a-flat-mapping` — each naming the construct that stopped the whole file. The seventh is
`key-unread`: the file parsed, and the one key the answer hangs on is stated as a construct the reader does not read,
with `data["key"]` naming it. The eighth is `key-repeated`: the file parsed, and the one key the answer hangs on is
stated more than once, with `data["key"]` naming it. The reader answers with a repeated key's first statement, which is
the one a yaml-cpp lookup finds and so the one Vita3K reads — a `config.yml` that states a key more than once therefore
still answers, and the `user-id` and `user-auto-connect` readings say so in their `provenance` prose, while `pref-path`
answers that first statement and says nothing about the repetition. RPCS3 reads its own file the other way, applying
every statement in turn and keeping the last it reads as a scalar, so a `vfs.yml` that states its drive, or the variable
the drive is composed off, more than once gets this reason: which directory the emulator mounts is not something this
reader can state. The ninth is `unparseable`, and it is the one value that rides a caveat rather than a refusal: a
`melonDS.toml` that does not parse is one melonDS itself discards — it catches the syntax error and runs on its factory
defaults (Config.cpp:792, :797-804 at 1.1) — so the save and savestate answers stand on those defaults and say the file
was not read. Apart from it, only the two configurations this scalar reader opens — RPCS3's `vfs.yml` and Vita3K's
`config.yml` — ever state a `reason` at all. A refusal that could not open its file states none, and so do the refusals
of a file not parseable in its own format (xemu's TOML, Cemu's XML), which keep the code without a reason.
`data["config"]` names the file in every case, and a refusal Vita3K's save card gives carries `build` beside it where a
release was read, as Vita3K's save answer below sets out.

`filenames-content-conditional.files_established_for` — which class of content the declared names were established for:
`console`, `driver-named-content` (the emulator names the file after the driver or romset it identified, not after the
file you passed), `single-disk-image`, `unpacked-game-directory`, `raw-cartridge-image`, `menu-slot-saves`,
`default-save-name` (content that does not rename the save). Where the card states a paragraph about that class — most
do, `console` does not — it is in `message`, not in the data.

`save_id_spelling` on `filenames-content-conditional`, `file-names-unestablished` and `file-membership-by-header` — how
the `save_id` fill beside it is spelled, so a value can be checked before it fills the hole: `title-id-words` (two words
of eight lowercase hex digits joined by `/`, such as `00010000/524d4745` — Cemu, Azahar, and Dolphin's and PrimeHack's
Wii answer), `path-segment` (one segment naming an entry of its own — never empty, `.` or `..`, and never holding `/` or
a NUL — Flycast, SwanStation, DuckStation's per-game cards, PCSX2's texture directory) or `game-code` (exactly four
ASCII characters, each an uppercase letter or a digit — the GameCube game code Dolphin's and PrimeHack's GCI folder
compares, where a whole six-character game id fails) or `psp-game-id` (four ASCII uppercase letters and five digits,
such as `ULUS10064` — the PSP game id PPSSPP's savedata folders begin with, a prefix of their names rather than a whole
name) or `ps3-title-id` (the same shape, such as `BLUS30443` — the `TITLE_ID` a PS3 game's `PARAM.SFO` states, which its
savedata folders begin with under RPCS3). It rides wherever `save_id` does and nowhere else, and an answer carries a
`save_id` fill exactly where it carries the `<save_id>` hole — in `needs`, or in a path or file name a caveat states.
`atlas.checked_save_id(spelling, value)` returns the value or raises `ValueError`; a Wii disc's low word alone
(`524d4745`) fails `title-id-words`, which is the point, and a `..` fails `path-segment`, so a checked value never leads
a write out of the directory it fills.

`file-membership-by-header.limits` — the ways the emulator's handling of the directory reaches past the files the rule
picks, a list of words: `other-games-loaded` (the other games' files in the directory are loaded too, so a file that
does not match is another game's rather than a stray to remove) and `maker-code-not-compared` (only the bytes the rule
names are compared, not the maker code the header carries beside them). Dolphin's and PrimeHack's GCI folder states
both.

`invalid-save-directory.layer` — which layer of RetroArch's override chain stated the refused directory: `global`,
`appended` (a file the launch appended, named as the caller passed it), `core-override`, `content-dir-override` or
`game-override`, with `data["file"]` naming the file itself. The two were one string before, and splitting them is what
lets a client act on the kind without parsing the path back out. `appended-config-overridden.layer` takes the three
override kinds alone — only an override can win a key an appended file sets.

Five keys stay prose on purpose, because nothing branches on them: `citation` on the codes that carry one; the hole-fill
descriptions `save_id` and `rom_stem` on `filenames-content-conditional` and `file-names-unestablished` (and `save_id`
on `file-membership-by-header`), each saying in words what a caller must know to fill that hole, which no closed set
could say — the shape of a `save_id` value is the one part that is closed, and it rides beside the sentence as
`save_id_spelling`; `names` on `savestate-inside-image`, which describes how the entries inside a disk image are named
rather than listing them; and `description` on `firmware-image-identified` and `firmware-image-unlisted`, which
reproduces the core's own format string for rendering to a person (see the firmware section).

Treat caveat codes you do not recognize conservatively: the answer stands, but something about it is degraded.

The thirteen `health:` rows are the installation's own findings, riding here with the same codes and the same `data`
that `health()` reports — their `data` keys are in the table under [Finding installations](#finding-installations). The
marker, root, saves and BIOS folder findings, EmuDeck's `companion-config-missing` and a bare RetroArch's
`config-unreadable` travel in every answer, not just placements, ahead of what the query itself could not resolve; the
findings with their own reads follow the one-read model instead — `catalogue-invalid` rides the answers whose question
reads the catalogue, while `content-tree-unwired` and the ROM root findings (`roms-root-missing`,
`roms-root-not-absolute`, and `config-unreadable` about ES-DE's settings) ride `health()` alone. RetroDECK's own
`retroarch.cfg`, missing (`emulator-config-missing`, `config` alone) or unreadable (`config-unreadable`), rides exactly
the answers that read that file: the save, savestate, screenshot, texture, mod and soft-patch answers, the firmware
answers, and a launchability answer where judging an entry needed its core — not one that judged standalone entries
alone. Do not key on the position: on the entry route (`EmulatorEntry.savefile_location()`) the entry's own catalogue
caveats precede them. Match on the codes.

**Was the place read from the settings?** An answer can name a place its emulator's defaults decided, because the
settings file that would name it is missing, could not be read or did not parse. `atlas.PLACE_NOT_READ_CODES` is the set
of codes that say so — `emulator-config-missing`, `emulator-config-unreadable`, `config-unreadable`,
`companion-config-missing`, `marker-missing`, `marker-unreadable`, `marker-invalid` and `not-set-up` — so a client that
acts only on places read from the settings tests an answer's caveats against that tuple rather than against a list of
its own. A standalone emulator that was never started has no settings file yet; its answer stands on the compiled
defaults wherever they name a place and carries `emulator-config-missing` (`token`, `config`), and refuses with an
`Unresolved` of the same code where they name none (xemu, whose defaults name no disk image, and Vita3K, whose default
preference path is derived at run time and written nowhere). ScummVM's `scummvm.ini` says it the same way, and so do
libretro MAME's `mame.ini` and PUAE's `WHDLoad.prefs`, each naming the core under `core`. The libretro MAME core states
it only with its own paths and `mame_read_config` both on: with ini reading off the core reads no ini at all, so no file
is missing, and the answer's compiled-in trees already say where the saves go. The codes that describe the root itself
rather than whether a file was read — a redirected or unresolvable save root, a sandbox path with no host spelling — are
not in the tuple; the comment beside `PLACE_NOT_READ_CODES` in `atlas/installations.py` says why each stays out.

`content-dir-observation` is the one to plan for if you sync files: with `savefiles_in_content_dir` the save lies next
to the ROM, and the observation matches everything there under the ROM's name — the remaining tracks of a `.cue`, the
cover art, the archive the ROM came in. atlas states the whole set rather than filtering by an invented list of content
extensions; `complete` is `false`, and deciding which of those files are yours to upload is the client's call.

### Where a standalone emulator's saves live

A standalone catalogue entry answers `savefile_location` where a **standalone save card** covers the emulator its launch
command names — Dolphin, PPSSPP, xemu, Cemu, Azahar, DuckStation, PCSX2, melonDS, RPCS3 and Vita3K today, keyed by the
`%EMULATOR_…%` token the way the texture cards are. An EmuDeck catalogue may name the token or run a per-emulator
launcher script — an allowlisted launcher (`tools/launchers/cemu.sh`, `melonds.sh`, …) reaches the same card — and
either way the launch's binary variant gates the answer. Three variants are established: an AppImage under
`~/Applications` reads the host's own XDG tree; an **extracted binary** at `~/Applications/<Name>/<Name>`, which EmuDeck
unpacks some emulators into (Vita3K) and which ES-DE's own find rule looks for right after the AppImage patterns, reads
that same host tree; and a flatpak whose app id the **settings table** names reads the app's own homes below
`~/.var/app` — melonDS's `net.kuribo64.melonDS`, which `melonds.sh` runs outright and probes nothing for, plus xemu,
Dolphin and PPSSPP, which EmuDeck installs as flatpaks and the probe finds among the installed ones. The id is a
property of the installation rather than of the save question, so `emulator_settings.json` states it once for the
emulator — while it sat on the save card, an emulator without one could reach no trees at all (#288). A variant whose
config is not established (the Windows build under Proton via `-w`, a flatpak the table names no app id for) refuses
with `standalone-variant-unestablished` and the variant named in `data`. No frontend hands these emulators a save
directory, so the answer's `root_kind` is `emulator_directory`: the emulator's own tree, its shape read from the
emulator's own configuration the way the emulator reads it (Dolphin's `Dolphin.ini`, xemu's `xemu.toml`, Cemu's
`settings.xml` — each at the shipped release; PPSSPP's Linux memstick is fixed by the build, so its card names no config
at all). Each is looked for under the XDG base the **emulator** opens it from, which is not always where an arrangement
keeps it — xemu's `xemu.toml` lives under the data home while RetroDECK keeps the real directory in its config tree and
links it into place — and rerouted with symlinks the answer walks. The one exception is the emulator whose own default
walks into the content's directory — melonDS below.

```python
entry = inst.emulators_for("gc").entries[0]   # 'Dolphin (Standalone)'
p = entry.savefile_location()
p.root_kind          # 'emulator_directory'
p.dir                # '…/data/dolphin-emu/GC/<region>/Card A' — the GCI folder, one .gci per save
p.needs              # ('region', 'save_id') — the disc's region picks the tree, its game code the files in it
p.file_set.groups    # all three region trees, so you see the candidate set without filling anything
p.granularity.mode   # 'folder+none' — what sits in card slots A and B, read from Dolphin.ini
```

The granularity block is the same machinery the rule cards use: the readings name the switches that decided the mode
(`SlotA = 8` is the GCI-folder device) and the alternative names the one edit to the other scheme — `SlotA = 1`, the raw
card, where every game of a region shares one `MemoryCardA.<region>.raw` and the granularity says so.

In folder mode the answer also holds `save_id`, and it names no directory: Dolphin gives a running game the `.gci` files
in the folder whose header begins with its disc's game code — the first four characters of the game id — whatever the
files are named. One `file-membership-by-header` caveat per region folder says how to fill it: list `data["pattern"]`
(`*.gci`, not recursively, the extension in any case) in `data["dir"]`, read `data["length"]` bytes at `data["offset"]`
(4 at 0) from each file, and keep the files whose bytes equal the game code, spelled `save_id_spelling: 'game-code'`, so
`atlas.checked_save_id` refuses a whole six-character game id. The hole covers the files carrying the disc's own code
only; atlas keeps no list of games that save under another game's code. Two limits ride with it, as words in
`data["limits"]`: Dolphin compares the game code alone, not the maker code beside it in the header
(`maker-code-not-compared`), and outside netplay it loads the other games' files from the same folder as well
(`other-games-loaded`), so the folder is never one game's alone — a backup takes it whole, a per-game sync takes the
matched files and leaves the rest where they are. The names stay unstated (`file-names-unestablished`): Dolphin names a
file it writes from the save's own directory entry and keeps the name of one it finds. The raw card has no such hole —
there a game's saves are entries inside the image, not files on the host.

The Wii answer (`system="wii"`) is one title's save directory, `<NAND root>/title/<save_id>/data`, granularity
`per-game-directory`, with `save_id` in `needs` and `physical_dir` pointing at the real tree behind the arrangement's
symlink. The id is the one the disc's game partition ticket states, high word then low word, and
`file-names-unestablished` spells the fill (`save_id_spelling: 'title-id-words'`). The high word is the title's category
and stays part of the hole: a game disc is `00010000`, but not every disc is. Beside the hole rides `save-id-candidates`
(`dir`, `titles`, `unreadable`, `citation`), the title directories the NAND already holds, each spelled `"<hi>/<lo>"`
the way the hole is filled. Dolphin creates a disc's `title/<hi>/<lo>/data` every time it boots the disc
(`ES.cpp:830-870`, called at `Boot_BS2Emu.cpp:621` at 2603a), so a game started once is listed even before it saves. A
caller whose source names the disc by its low word alone — RomM's `save_target` does — matches that word against
`titles`: one entry fills the hole, two leave it ambiguous, none means no disc of that word was started on this machine.
Only names of the shape Dolphin creates (eight lowercase hex digits at both levels) are listed; an absent or empty
`title` tree states no caveat at all, and `data["unreadable"]` names where the listing stopped — empty when it read the
whole tree — so a missing match in a partial listing is not mistaken for "never started". A config that is not there at
all — an emulator never started — is answered from its compiled defaults with `emulator-config-missing` (`token`,
`config`) beside them, so the answer says the place is the defaults' rather than a reading. Its readings still name
`Dolphin.ini` as their options file: that is where a switch is edited, and Dolphin reads a file holding nothing but the
edited key. A config that exists and cannot be read refuses the whole question with `emulator-config-unreadable` — there
is no standard frame to step aside to. A config that reads fine but states an absolute directory only the emulator's
sandbox can spell refuses with `emulator-config-path-untranslatable` instead — the same fact the
`sandbox-path-untranslated` caveat states where an answer still stands around it, said as the outcome where nothing else
anchors, with the stated value in `data.path`. `data.path` is always the primary value; where one refusal covers several
stated files (xemu's save answer, naming a disk image and an EEPROM), `data.paths` additionally lists every
untranslatable value — the disk image first, then the EEPROM — whenever more than one is named. Which spellings
translate follows from the launch: where atlas can place it inside a sandbox, that app's bind points lead to its own
trees below `~/.var/app` and `/app` leads to its deployed files, while the sandbox-only prefixes left over are refused.
Where it cannot — an AppImage, an unpacked binary, a native install — every spelling but `/app` is the host path it
names, and `/app` alone is still refused rather than probed as an ordinary directory of this machine, because it names a
deployed package no launch here runs (#317). The firmware answers follow that rule too, and they follow it per launch
(#350): a standalone entry's sandbox is built from the same trees that entry's own launch reads, so the app whose
deployed files an `/app` value resolves against is the app the row launches. Everything the answer takes off those trees
is the row's own in the same way, down to whether the launch runs with a flatpak's pinned `XDG_CONFIG_HOME` (#492). Two
emulators show why that has to be the row's: two rows can launch one emulator differently — EmuDeck's melonDS through
its AppImage, which is unsandboxed, and through the installed flatpak, whose bases are pinned — and DuckStation is the
one carded emulator whose answer reads the flag, picking between two DataRoot candidates by whether that variable is
set. melonDS itself discards it, so neither row above would answer differently; the rule is written for the launch that
is both at once. Where that launch runs no app at all — an AppImage, or the executable EmuDeck unpacks from one — an
`/app` value lands nowhere and rides the `sandbox-path-untranslated` caveat beside an answer that still stands — the
caveat, never the `emulator-config-path-untranslatable` outcome, because a firmware answer is the emulator's own row and
always states one: an unreachable value withdraws what rested on it — that one file, or the directory a search would
have read — and the row stands, with the caveat naming the value nothing was read at. Savestates are their own wiring
and their own card family (`standalone_savestates.json`, #225): the same entry answers `savestate_location` through it,
and an emulator without a savestate card keeps the `standalone-unsupported` refusal there even where its save answers
(since #284 every save-carded emulator carries a savestate card too — for Cemu and Vita3K it is the stated no — so today
that refusal marks the rows neither family has examined).

**Name the disc, and Dolphin's answers name the game's own save.** Ask with `content_path=` naming a GameCube or Wii
disc image and atlas reads it the way Dolphin does (`atlas/dolphin_disc.py`, through the container — plain ISO, GCM or
NKit, CISO, GCZ, WBFS, WIA, RVZ). For a Wii disc whose ticket the image exposes (every container but WIA and RVZ) the
ticket's title id names the title; for a WIA or RVZ image the game code names the low word, and the high word is taken
from the NAND where its `title` tree holds exactly one directory of that low word — the one Dolphin created when it
booted the disc. Where it holds none (a device that never ran the game, which is when a sync downloads the save) or more
than one, the high word is `00010000`, the category of disc titles, and the source sentence says it is the disc-title
default, derived rather than read — wrong only for a disc that installs a channel (`00010004`), which a NAND that has
booted it names instead. A NAND that cannot be listed establishes neither, and the hole stays. The answer is that
title's own folder, `<NAND root>/title/<hi>/<lo>` (the folder `data` lies in, beside `content`, where Dolphin keeps the
disc's TMD), with nothing in `needs`. For a GameCube disc in a GCI-folder slot, the disc's region — its region code at
0x458, or, where a WIA or RVZ image hides that, the region its country code maps to, which the source sentence marks as
derived — picks the one folder, and the `.gci` files directly in it whose first four bytes are the disc's game code are
listed; `needs` is empty, and `file-membership-by-header` carries `game_code` instead of the `save_id` fill. A raw card
stays the shared card it is. In both answers the group carries `unit`, the explicit statement a sync client acts on:
`unit.kind == "own-folder"` says the group's directory is the game's save whole, and `unit.archive_folder` (the Wii low
word) is the folder an archive keeps its entries under — `<lo>/data/…`; `unit.kind == "own-files"` says the files
`unit.members` names in the shared directory are the game's save — possibly none, on a fresh card — and `archive_folder`
is `None`, the archive flat. `unit` is `None` on every other group, whatever its granularity says: RPCS3's
`per-game-directory` answer names the parent of every title's folders, and a unit is stated there only as the folders a
title id begins (below). A disc that does not read, one of the other platform, or a GameCube region nothing read
establishes, leaves the answer and its holes as they are without one.

**Name the disc, and PPSSPP's answer names the game's folders.** A PSP game saves in folders directly below
`PSP/SAVEDATA` whose names begin with the name it hands the savedata utility — by the platform's convention its own id,
`ULUS10064DATA00` beside `ULUS10064SETTINGS` — so one game's save is several sibling folders in a directory every game
shares. Ask with `content_path=` naming a plain ISO and atlas reads `DISC_ID` from the image's `PSP_GAME/PARAM.SFO`, the
id PPSSPP loads for the disc (`atlas/psp_disc.py`), normalised to nine characters (`ULUS-10064` loses its dash). The
group then carries `unit.kind == "own-folders-by-prefix"` with `unit.prefix` the id: the game's save is the directories
in SAVEDATA whose names begin with it, ASCII case aside, and `unit.members` lists the ones there now — possibly none,
for a game that has not saved yet, so a restore onto a fresh machine still has a unit to place. A folder beginning with
the prefix whose `PARAM.SFO` carries neither `SAVEDATA_FILE_LIST` nor `SAVEDATA_PARAMS` is a game-data install, not a
save (every savedata write sets both, an install neither; `CATEGORY` is `MS` on both and tells nothing), and is left out
of `members` — a restore removes the members and nothing else, then places the folders it carries; an upload packs each
member at the archive's top level, `<member>/…` (`archive_folder` is `None`). A folder with no `PARAM.SFO` is a member,
since an install always writes one. Where SAVEDATA, a matching folder or its `PARAM.SFO` cannot be read, or a
`PARAM.SFO` does not parse, no unit is stated: a client never removes a folder on a guess. Without a disc atlas reads —
no `content_path`, a CSO, PBP or CHD (containers PPSSPP opens and atlas does not), an image without
`PSP_GAME/PARAM.SFO`, an id that is not four letters and five digits — or where the folders were not established, the
answer keeps `needs: ('save_id',)`, and `file-names-unestablished` states the fill, spelled `psp-game-id`. The prefix is
the game's choice, not the emulator's: a PlayStation Network release (an `NP…` id) may save under its disc release's id
instead (`NPJH50804` saves as `ULJS00445`), and `psn-save-prefix-may-differ` says so beside such a unit; atlas keeps no
table that re-keys it.

**Name the 3DS image, and Azahar's answer names the title's two directories.** Azahar keeps a title's save on the
emulated SD at `Nintendo 3DS/<ID0>/<ID1>/title/<high>/<low>/data` — the save archive's files in `00000001/` and its
format record `00000001.metadata` beside them — and the title's extra data at `extdata/<HIGH>/<LOW>` beside the title
tree, uppercase hex there, the words those of the extdata id the game opens. Ask with `content_path=` naming a card
image (`.3ds`, `.cci`) or an NCCH (`.cxi`) and atlas reads the program id from the program's NCCH header — the id Azahar
runs the title under — and the extdata id its extended header grants, the way Azahar's own `ReadExtdataId` reads it
(`atlas/n3ds_rom.py`). The first group's `dir` is then the title's `data` directory, `needs` is empty, and its
`unit.kind == "own-folders-by-archive-root"`: `unit.archive_roots` maps `data` to that directory and, where the image
grants an extdata id, `extdata` to the extdata directory, which a second group states (`per-game-directory`). The roots
are the archive's: an upload packs each directory that exists as `data/…` and `extdata/…`; a restore replaces each
directory whose root the archive carries, leaves the other alone, never removes one the archive does not carry, and an
archive with any other top-level entry is not this unit's — the shape Argosy's `N3dsFolderHandler` uses, so the two read
each other's archives. Either directory may be absent, for a title that never saved or keeps its progress in one alone;
the unit is stated all the same, so a restore has somewhere to place them. The extdata id is the one the title is
granted, not one the game was seen to open: a game names the extdata it opens in its own request, and under extended
savedata access the header lists several and atlas, like Azahar, takes the first. A CIA, a compressed Z3DS image,
Azahar's console-encrypted file, an encrypted NCCH (one Azahar does not load) or bytes with no 3DS header leave the
answer without a title: `title/<save_id>/data/00000001` with the `save_id` hole spelled `title-id-words`, and the
extdata tree stated whole with its entries refused.

**Name the PS3 game, and RPCS3's answer names its folders.** A PS3 game saves through the savedata utility in folders
directly below `dev_hdd0/home/<user>/savedata`, named by the game itself — by convention its title id and a suffix,
`BLUS30443GAMEDATA` beside `BLUS30443-AUTOSAVE` — so, as on the PSP, one game's save is several sibling folders in a
directory every game shares, and the per-user group is never the game's folder whole. Ask with `content_path=` naming
the game and atlas reads the title id RPCS3 runs it under (`atlas/ps3_title.py`): for a folder dump, or its
`PS3_GAME/USRDIR/EBOOT.BIN`, the `TITLE_ID` of the `PARAM.SFO` RPCS3's boot loads — `PS3_GAME/PARAM.SFO` — the dump's
boot file found the way RPCS3 searches a directory for one; for an ISO image, the `TITLE_ID` of its
`PS3_GAME/PARAM.SFO`; for a PSN package, the title part of the content id its unencrypted header carries, the nine bytes
RPCS3 installs it under (`UP0006-NPUB30058_00-…` names `NPUB30058`). Where exactly one user account is listed, that
account's group then carries `unit.kind == "own-folders-by-prefix"` with `unit.prefix` the title id: the game's save is
the directories in that savedata whose names begin with it, ASCII case aside, and `unit.members` lists the ones there
now — possibly none. Every such folder is a save — the savedata utility writes nothing else there, and installed games
live under `dev_hdd0/game` — so none is left out; RPCS3's own scratch copies begin with a period. An upload packs each
member at the archive's top level and a restore removes the members and nothing else before placing the folders it
carries, as for the PSP. With two accounts or more no unit is stated, because which one the emulator runs is recorded
nowhere and a restore must not guess it; with none, a listing that came back short, an account left undecided or a
savedata that cannot be listed, none either. Then, and wherever the title id was not read — no `content_path`, a PSP or
PS Vita package, a `PARAM.SFO` RPCS3's loader keeps nothing of, an id that is not four letters and five digits — the
answer carries `needs: ('save_id',)` and `file-names-unestablished` states the fill, spelled `ps3-title-id`. The prefix
is the game's choice, not the emulator's: a game hands the utility any folder name and may list folders by other
prefixes than its own, so a disc release and its PSN one, or a sequel reading its predecessor's save, may keep folders
under another title's id. `ps3-save-prefix-may-differ` says so beside every unit; atlas keeps no table that re-keys it.

**Name the Wii U archive, and Cemu's answer names the title's save folder.** Cemu keeps a title's save in the MLC at
`usr/save/<high>/<low>` — `meta/` beside `user/<persistent id>/` and `user/common/`, lowercase hex, the words those of
the title id the emulator runs. Ask with `content_path=` naming a `.wua` and atlas reads the archive's index the way
Cemu's ZArchive reader opens it (`atlas/wua.py`: the 144-byte footer at the end, the file tree and the name table, none
of it compressed, so nothing is decompressed) and lists its top-level folders, each named `<title id>_v<version>` by
Cemu's packer. The title a launch runs is the one of a bootable type — a base title (`00050000`), a demo (`00050002`) or
a system title — never an update (`0005000e`) or downloadable content (`0005000c`) beside it. Exactly one such title
names the save: the first group's `dir` is `usr/save/<high>/<low>`, `needs` is empty, and its
`unit.kind == "own-folder"` with `unit.archive_folder` the low word — the folder an archive keeps its entries under,
`<low>/meta/…` and `<low>/user/…`, the shape Argosy's `WiiUFolderHandler` uploads a Wii U save in. The folder need not
exist yet: Cemu creates it when the game first initialises its save, and the unit is stated all the same. A folder dump
launched through its `code/<name>.rpx` (beside `content/` and `meta/`) is read the same way from `code/app.xml`'s
`title_id`. An archive bundling two bootable titles — Cemu would run the first in the archive's order, but no one game's
save is named — or holding none, a `.wud`, `.wux` or `.iso` disc image, an `.rpx` outside a dump (which Cemu runs under
a placeholder id), and bytes that are no archive Cemu's reader opens all leave the answer as it is without a content
path: `usr/save/<save_id>` with the hole spelled `title-id-words`, the reason riding `sources`. The id is the title
folder's name, which Cemu's packer writes from the title's own `app.xml`; atlas does not decompress `app.xml` to check
the two agree.

**Name the PS2 disc, and PCSX2's folder card names the game's directories.** A folder memory card is a directory at the
card's path holding one directory per save, each named by the game — by the platform's convention `B`, a region letter
and the product code, then a name of the game's own (`BASLUS-20152AC04`) — beside the card's own `_pcsx2_` bookkeeping
files. PCSX2 indexes such a card only behind a formatted `_pcsx2_superblock`, and shows a running game the directories
whose names _contain_ its filter: the disc's serial, or the strings its GameDB entry lists as `memcardFilters`. Ask with
`content_path=` naming an `.iso`, `.bin`, `.img` or `.mdf` and atlas reads the serial the way PCSX2 does
(`atlas/ps2_disc.py`: the image's layout by trial, the primary volume descriptor, `SYSTEM.CNF` in the root, its `BOOT2`
line spelled `SLUS-20152`). Where the slots hold exactly one folder card, that card's group carries
`unit.kind == "own-folders-by-prefix"` with `unit.prefix` the start of the game's directories — `BASLUS-20152` — and
`unit.members` the ones there now, matched ASCII case aside; `needs` stays empty. The prefix is read off the card: every
directory the filter shows the game must begin `B`, one shared region letter and the serial. A game that has not saved
yet is a unit of no members, its letter taken from the serial's family (`SLUS`/`SCUS` `A`, `SLES`/`SCES` `E`,
`SLPS`/`SLPM`/`SCPS` `I`); another family's never-saved game states no unit. A GameDB list of one serial is the serial
its directories carry — a second disc saving as its first (`SLES-82012` as `SLES-82011`); a list of several names no one
prefix. `ps2-save-prefix-may-differ` rides beside every unit: the game names its directories, and a game saving under
another serial or reading a predecessor's keeps directories the unit does not list. No unit is stated — the folder card
stays the tree it is, its names refused, the reason riding `sources` — where the disc is a CHD, CSO, ZSO or gzipped
image (containers PCSX2 opens and atlas does not; a DVD CHD's hunks use codecs atlas has no decoder for), names no PS2
serial, or cannot be read; where the slots hold several folder cards, the card's superblock is not formatted or the card
cannot be listed; or where the directories PCSX2 shows the game begin with two leads. A file card is one shared image
and never carries a unit.

**A GameCube card atlas cannot reach is not an empty slot.** A slot whose card path only the emulator's sandbox can
spell still holds the card the emulator writes to — whether those writes are kept cannot be told from here — and the
answer says so: no group for that card, because atlas has no directory to state one in, `sandbox-path-untranslated`
naming the key and the path, and never `save-writes-discarded`. Where no other slot carries a group, `granularity.value`
is that card's grouping — `shared-file` for a raw card, `per-game-files` for a GCI folder, and the first slot's where
both slots hold such a card. `dir` is then a stand-in, and the fields say when: in Dolphin's GameCube answer and
PrimeHack's, the one fork that answers through it, an answer whose `file_set.groups` is empty while `granularity.value`
is not `none` names `Dolphin.ini`'s own directory as `dir` — not where the card lies — and `physical_dir` and any link
caveat describe that directory too. The card's configured path is the `data.path` of the `sandbox-path-untranslated`
caveat whose `data.key` names that slot's path key. That holds for the slots the answer reads; the path a flip of slot A
would read is in that alternative's `caveats` instead (see **An alternative states its own caveats** under "When one
save is several kinds of file — `file_set.groups`").

**A GBA cartridge adapter's save is the `.sav` beside its cartridge.** With a slot set to 9, Dolphin loads the cartridge
`[Core] AgpCartAPath` or `AgpCartBPath` names and, beside it, the same path with its extension swapped for `.sav`, and
writes that file back at shutdown at the size it already has. A `.sav` with a size is therefore one `battery` group of
granularity `shared-file`, which every GameCube game run with that configuration writes; an unset key, a missing `.sav`
or an empty one keeps nothing, and where the other slot holds no card and no cartridge save either, that is
`save-writes-discarded`. A `.sav` atlas cannot size is stated like a card it cannot reach — no group, and where no other
slot carries one, `granularity.value` `shared-file`: a path only the sandbox can spell carries
`sandbox-path-untranslated` with the configured cartridge path in `data.path`, a relative one — opened from the
launching process's working directory — carries `save-dir-launch-dependent` with the relative `.sav` in `data.path`, and
one this host could not examine — including one whose size stats while its bytes do not read — carries
`core-mode-unestablished` with the reason `slot-holds-agp-device`. A question that names that working directory with
`cwd=` reads the relative `.sav` below it like an absolute one. The PrimeHack revision RetroDECK builds writes `.sav`
into that working directory even with the key unset, so there an unset key reads as the relative case.

**A slot device atlas cannot interpret refuses the question when the other slot gives the answer nothing to stand on.**
What such a device keeps, and where, is unknown, so when the other slot carries no group and no card or cartridge save
atlas cannot reach, the question refuses with `slot-device-uninterpreted`, `data` naming the `token`, the `slot`, the
`value` as configured, without surrounding quotes, and the `config` file. Beside a slot that carries one of those the
answer stands, and the device rides it as `core-mode-unestablished` with the reason of the same spelling. The device is
the value read the way Dolphin reads it, as a whole C integer literal — decimal, `0x` hexadecimal, leading-`0` octal,
and `0b` binary through the C library the deployed builds call — so `0x9`, `011` and `0b1001` are all the GBA cartridge
adapter, and an empty value is device 0. A value that is not such a literal (`abc`, `09`, `1_0`) or lies outside the
range of an `int` is the slot's default device, not a device atlas cannot interpret: `SlotA = abc` answers slot A's GCI
folder, and the slot's reading keeps `abc` as its `value`. Every `Dolphin.ini` value is read without one pair of
surrounding double quotes, as Dolphin reads it, so `MemcardAPath = "/mnt/cards/a.raw"` names `/mnt/cards/a.raw`.

DuckStation's answer states the same shape for a shared card at a path only its sandbox can spell, beside the
`save-writes-discarded` a `NonPersistent` slot carries for itself; `SavefilePlacement.dir` says which directory stands
in there.

**Dolphin and PrimeHack read every answer above through a per-game layer, and they say so.** While a game runs, both
load `<id>.ini` from _two_ GameSettings directories over the whole configuration — the user's own
`<data home>/<user dir>/GameSettings/` and a second one below the build's `Sys` tree — and both outrank `Dolphin.ini`
itself (LocalGame, then GlobalGame, then Base). Nothing filters what such a file may set: the loader writes every mapped
key into the layer, and the saveability filter runs only on the way out. So `[Core] MemcardAPath`, `MemcardBPath`,
`GCIFolderAPath` and `GCIFolderBPath` can move the GameCube cards for one game, `AgpCartAPath` and `AgpCartBPath` the
GBA cartridges and the `.sav` beside each, `[Dolphin.General] NANDRootPath` the Wii NAND, and
`[Dolphin.General] LoadPath` the `Load` directory that the texture tree _and_ the graphics-mod tree both hang below —
one key, both answers. (The section is `[Dolphin.General]`, not `[Main.General]`: a `General` key arrives only through
the free-form `<System>.<Section>` spelling, and the name Dolphin resolves for that system is `Dolphin`.)

Which game runs is not a fact atlas holds, so the answers stay the **global** reading and state the layer beside it —
and the two directories are two different statements, because one of them is a check atlas can make and the other never
is. The user's directory is listed: `per-game-overrides-present` where files sit there, with `data["count"]` and
`data["dir"]`, and `per-game-layer-unread` where the listing failed — which is not the same as "no game overrides this",
and never silence. The build's directory is at a path the build decides and writes nowhere on a running machine, so
`per-game-build-layer-unread` states it, carries **no** `data["dir"]`, and appears on every Dolphin-family answer the
layer reaches whatever the user's directory holds. Treat the first as "some games here answer differently — go read
those files", the second as "the emulator ships a layer atlas will never enumerate". Neither says a key _is_ set; both
say it _can_ be. `savestate_location` stays silent throughout, because the states tree is a compiled join off the user
directory that no configuration key moves.

**DuckStation reads its memory-card answer through a per-game layer too, and the useful half of what it says is what
that layer _cannot_ move.** While a game runs, `gamesettings/<serial>.ini` sits on top of the whole settings interface —
one file per disc set, since a multi-disc title is folded onto its set's first serial — and `Settings::Load` reads
`[MemoryCards] Card1Type`, `Card2Type`, `Card1Path`, `Card2Path` and `UsePlaylistTitle` through that interface rather
than through the base one. So a game can switch its own slots between the shared card and per-title `<name>_N.mcd`
files, and an **absolute** `CardNPath` is used verbatim rather than joined below the memory-card directory: that card
need not be inside the directory `savefile_location` names at all. The directory itself is fixed.
`[MemoryCards]
Directory` — like every `[Folders]` key of this emulator — is read by `EmuFolders::LoadConfig`, which is
handed the base settings at every call site there is, so no per-game file moves it. Read the pair as "the file can
leave, the folder cannot".

The statement is the PCSX2 vocabulary unchanged: `per-game-overrides-present` with `data["count"]`, `data["dir"]` and
`data["key"]` where files sit in the gamesettings directory, `per-game-layer-unread` where the listing failed or where
`[Folders] GameSettings` names a path only the emulator's sandbox can spell, and **silence** where the directory holds
none — which for this emulator really does mean "this answer holds for every game", because DuckStation ships no second
layer inside its own build the way Dolphin does. One thing gates all of it: `[Main] ApplyGameSettings`, the switch that
decides whether the layer is loaded at all. Where a machine's own `settings.ini` reads as false there, atlas says
nothing about a layer, because the launch opens no such file. An absent or unparseable value is not off — the emulator's
compiled default is on, and atlas keeps the default rather than inventing silence. `savestate_location`,
`texture_pack_location` and `mod_location` stay silent throughout: their directories are `[Folders]` keys, base-layer
only.

**PCSX2's layer moves a card's file name inside a directory it cannot move, and the answer says exactly that.** While a
game runs, `<DataRoot>/gamesettings/<serial>_<CRC>.ini` — or `<CRC>.ini`, the legacy spelling it falls back to — sits on
top of the settings interface, and every key `Pcsx2Config::LoadSave` reads comes through it. For the card answer that is
all sixteen `[MemoryCards]` slot keys — `Slot1_Enable` / `Slot1_Filename`, `Slot2_…`, and the six
`Multitap<port>_Slot<slot>_…` pairs — **plus the two `[Pad]` keys the multitap slots also depend on** (see below):
`Pcsx2Config::LoadSave` is `LoadSaveCore` _and_ `Pad.LoadSave`, so both sections come through the one layered read. So a
game can name a different card file for a slot, can hold a card in a slot this machine keeps empty, and can turn a whole
multitap on or off — `savefile_location` naming two cards is itself something a per-game file overturns.

**A multitap slot needs two switches, and the answer lists it only when it has both.**
`[MemoryCards]
Multitap<port>_Slot<slot>_Enable` says the slot holds a card; `[Pad] MultitapPort1` / `MultitapPort2`
says the multitap is plugged in at all. The ini keys are **one-based** where PCSX2's own C++ members are zero-based, so
the key that pairs with `Multitap1_…` is `MultitapPort1`; both default to off. With the tap off the running game cannot
address the slot at all — the multitap answers "absent" and the memory-card selector never moves off slot 0 of the port
— so the slot joins neither the mode string nor the file set even though its own enable is on. It is still not silent:
both switches that decided it travel in the granularity `readings`, which is what tells "configured and unreachable"
apart from "never configured", and tells you which line to flip.

What no per-game file reaches is the directory. `FullpathToMcd` joins the configured name onto the memory-card directory
and `Path::Combine` concatenates rather than letting the name replace it: even an **absolute** name lands below that
directory, because the separator it opens with is swallowed. (Where PCSX2 wants an absolute value to win it tests for
one — `LoadPathFromSettings` does exactly that for the `[Folders]` keys — and this join does not.) And
`[Folders]
MemoryCards` itself is read by `EmuFolders::LoadConfig`, which is handed the base layer at both of its call
sites, so nothing per-game touches it. Read the pair as "the name can change, the folder cannot" — the mirror image of
DuckStation, where the card file can leave the directory entirely. One thing a per-game name does decide beside the file
is the card's **kind**: the type is read off whatever sits at the composed path, so a per-game name can make a slot a
folder card where this answer states a file card.

The vocabulary is the one above: `per-game-overrides-present` with `data["count"]`, `data["dir"]` and a `data["key"]`
listing every key that answer depends on, section-qualified; `per-game-layer-unread` where the listing failed or where
`[Folders] GameSettings` names a path only the emulator's sandbox can spell; and **silence** where the directory holds
none, which really does mean "this answer holds for every game". Unlike DuckStation, **nothing gates it**: PCSX2 has no
`ApplyGameSettings`-style switch at all, and the two settings that look like one are not — `[EmuCore]
EnableGameFixes`
gates the game _database_'s fixes and `[EmuCore] EnablePatches` / `EnableCheats` gate the pnach patch and cheat system.
So the statement is unconditional wherever the layer reaches.

Three PCSX2 answers stay silent, each for a reason worth knowing. `savestate_location`: the states directory is a
`[Folders]` key, and a state's file name is composed from the disc's serial and CRC with no setting anywhere in it.
`mod_location`: the patches tree is a `[Folders]` key too, and the switch a per-game file _could_ flip is one atlas does
not read — the answer states `enabled` as unanswered, so there is no claim to qualify. And the **firmware** answer, for
a subtler reason: `[Filenames] BIOS` really is a layered key, but the only read that opens a BIOS image happens at boot
_before_ the layer for that game is installed, and nothing re-reads it afterwards. A key being layered is not the same
as its consumer running after the layer arrives — which is why DuckStation's BIOS answer speaks and PCSX2's does not.

Three more cards follow the same shapes. PPSSPP keeps a game's saves in folders directly below the memstick's
`PSP/SAVEDATA`, named `<game id><save name>` by the game itself (below). Cemu keys the per-title unit: `dir` is
`usr/save/<save_id>` below the MLC — the MLC resolved the way the emulator resolves it (an `--mlc` launch flag outranks
`settings.xml`, and the answer says so when it sees one) — with `needs: ('save_id',)`, granularity `per-game-directory`,
and the caveat spelling the fill (the title id, high then low word, each 8 lowercase hex digits, as two path segments)
with its citation. That unit is what a per-game sync client moves whole — the directory-based save shape
rommapp/romm#3866 asks for. Beside the hole rides `save-id-candidates`, the Wii answer's listing (above) over
`usr/save`: every title directory the tree holds, spelled `"<hi>/<lo>"`. Cemu creates a title's `usr/save/<hi>/<lo>/`
when the title initialises its save library, before its first save (`nn_save.cpp:305-336` at 2.6), under the base
title's id — an update's or a DLC's resolves to it — so a game is `00050000`, a demo `00050002`, and the three
`00050010` entries Cemu creates when it sets up the MLC are Mii Maker's. An executable launched bare, outside an
installed title, runs under a placeholder id, high word `ffffffff` and low word a hash of the executable
(`CafeSystem.cpp:830`), so it is listed as `fffffff3/<hash>`: the save library clears two bits of the high word
(`nn_save.cpp:326`). A game whose low word equals that hash only leaves the answer ambiguous. A caller holding a Wii U
title's low word alone — RomM's `save_target` does — matches it against `titles`: one entry fills the hole, two leave it
ambiguous, none means no title of that word set up its save here. xemu is the boundary case: every game's save lives
**inside** the emulated Xbox hard disk, so the answer names the image as one shared file and `save-inside-image` carries
the inside layout machine-readably (`data["layout"]` is `UDATA/<title id>`) — a file-level client backs the image up
whole or leaves it, a tool that parses FATX has the layout stated instead of rediscovered, and per-game sync is honestly
not on offer from outside.

Vita3K's tree hangs off one key, `pref-path`, with saves at `ux0/user/<user>/savedata` — the same per-user shape as
RPCS3, and an empty `pref-path` is a refusal rather than a guess, because the emulator falls back to a default it
derives at run time and writes nowhere. A `config.yml` that is not there at all falls back to the same default, and
refuses as `emulator-config-missing`. The user segment reaches a stronger answer than RPCS3's, and the readings spell
out why. Vita3K _does_ record the user it opened, as `user-id` in that same `config.yml`, and the emulator honours the
record when the id is among the users it listed itself and either the command line names an app to run — which is how
both frontends start a game — or `user-auto-connect` is on; that list comes from the directories under `ux0/user` whose
`user.xml` loads, keyed by the file's `id` attribute or the directory name's stem, and atlas reads each `user.xml` the
same way, so the check is the emulator's own rather than a guess from directory names. So where that listing completed
and holds the recorded id, a frontend launch reopens exactly that user, and **the answer's `dir` names its tree** —
composed from the identity, which the first save creates where no directory of that name exists yet. **Every user Vita3K
itself would list is a group of its own** where every entry found was decided, the reopening above being withdrawn on a
narrower condition of its own, that an entry found can end the emulator's walk, as the walk paragraph below sets out — a
directory without a `user.xml`, or with one that does not parse, is no user the emulator opens and is stated under
`skipped` instead — with the recorded id beside those groups as a `user-id` reading and as `configured_user` in the
`core-mode-unestablished` caveat, whose `reason` says which case this machine is: the recorded user's tree is the one
named; whether the emulator's own listing reaches that user could not be settled, because an entry found here can end
the walk that fills the listing and the order that walk takes is the directory's own, so the headline does not follow
the record; the recorded user is not set up here (its directory exists, but no `user.xml` lists it as that user — the
player picks); the recorded user has no tree here at all; whether it is set up could not be read (a `user.xml` atlas
could not read, stated under `unestablished`); no user the emulator would list was found at all (the directories found
are all skipped, and `users` names the stand-in); whether the emulator would list a user account here was not
established (at least one entry found is one atlas could not decide and none is listed, whatever else was skipped); or
the tree could not be listed, in which case `dir` names the stand-in tree whatever the short listing handed back, the
directories it did reach stay groups of their own, and a `save-dir-unlistable` caveat states the listing as short.
Nothing recorded is a case of its own rather than the end of the question: `user-id` defaults to an empty `std::string`,
so a `config.yml` that records none — or records one as the empty value `""` — hands `init_home` the empty id, and where
a directory is listed under exactly that id the record preselects it after all, `dir` names the tree that id composes,
and the reason says so. A `user-id` stated as a null node is an id of its own rather than a shorter way of writing that
one — and five plain scalars are that node: nothing after the colon, `~`, `null`, `Null` and `NULL`, the list
`IsNullString` folds. The key is read as a `std::string`, and yaml-cpp's string conversion answers a null node with the
literal `null` whichever of the five the file writes, so that is the id `init_home` looks up and the answer holds it
against the listing like any other recorded one — `configured_user` then carries the four-letter **string** `null`, the
id the emulator reads, and not a JSON null. A plain launch of the emulator without `user-auto-connect` opens the user
manager whatever is recorded — the headline follows the launch a frontend makes.

That is build 3996's rule, and Vita3K changed it: build 4103 (commit `e6ac4272`) asks no one. Every start, and every
launch again, opens the recorded user where the listing holds it, and otherwise the first user listed — the smallest id,
the empty one first — writing that id back to `user-id`; with no user listed it creates user `00` and opens that.
`user-auto-connect` governs nothing there and is not among the readings. So which build runs is read first, from the
release a RetroDECK deploy writes beside the binary (`components/vita3k/component_version`), the per-user caveat carries
it as `build` wherever a release was read — and so does each refusal the Vita3K save card gives,
`emulator-config-missing`, `emulator-config-unreadable` and `emulator-config-path-untranslatable`, by the same rule,
while a refusal given before the card is reached and the answers to other questions (savestates, texture packs) read no
build and carry none — and each build answers by its own rule: `reason` is `configured-user-tree-named` for a recorded
user that is listed, `first-listed-user-opened` where the record names no listed user (`dir` is that first user's tree),
and `first-user-created` where nothing is listed (`dir` is the tree user `00` will write). An entry atlas could not
decide can hold a smaller id or the recorded one, so beside such an entry the first-listed answer becomes
`listed-user-account-unestablished` — unless the record names no user and the smallest id listed is the empty one, which
nothing sorts before. A build that is neither, or one nothing on the machine states — EmuDeck runs the AppImage it
downloaded, whose build nothing atlas reads names — answers `emulator-build-unestablished`, with the release read as
`build` where one was read and no `build` where none was: the listed users' trees and the savedata path below each still
stand, because both builds compose them alike, and which of them a launch opens does not.

RPCS3 is the one whose directory takes two steps to reach. `vfs.yml` maps the emulated PS3's internal drive
(`/dev_hdd0/`) to a host directory, composed off a `$(EmulatorDir)` variable the same file defines — empty means the
emulator's own config directory. Below the drive, saves are folders named by each game, beginning with its title id,
under `home/<user>/savedata`. Which user the emulator runs as is a runtime selection nothing on disk records, so **every
user home RPCS3 itself would list is a group of its own where every entry found was decided**, and a caveat lists them:
a machine with two accounts gets two trees rather than a guess at which is in force. With an entry the survey could not
decide beside them — the two ways that happens are below — the caveat says instead that the accounts stated are the ones
established here, and names the undecided entries. It never says the listing could have stopped early, which is where
this differs from the Vita3K sentence: RPCS3's walk skips an entry whose `fstatat` fails and reads on into the next, so
an undecided entry costs the emulator's own list that entry at most. Where the tree holds no user home at all, the
caveat says exactly that — the directory named is the one the emulator creates at startup, not one found here — and a
tree that could not be listed carries `save-dir-unlistable` of its own, so "which users exist is unknown" is something a
client can branch on. Two more things ride along: the folders keep their names refused unless the question names the
game (they are the games' own, and **Name the PS3 game** above says what naming it adds), and a _second_ place saves
live rides as its own group — `savedata/vmc`, the virtual memory cards for PS1 and PS2 classics, outside the per-user
tree entirely, with `files: null` because what lands there has not been read, and `file-set-spans-roots` saying a sync
that walks only the per-user tree misses it. That card is also the first to read YAML, through a reader that names the
keys it does not read rather than guessing (`atlas.yaml_scalars`).

Both per-user surveys list the user root the way the emulators iterate it, then apply each emulator's own selection
rule. The listing is a directory walk on both sides — RPCS3's `fs::dir` is `readdir` (File.cpp:2091-2108 at build
7c6b3dcd), Vita3K's is `fs::directory_iterator` (get_users_list, user_management.cpp:87 at cb1f592c) — so a directory
whose name starts with a period is reached like any other, and atlas lists it too, through a second glob for
leading-period names. What each emulator then keeps differs. RPCS3's `GetUserAccounts` (user_account.cpp:35-66) keeps a
directory when its name passes `check_user` and a `localusername` file is in it. `check_user` is
`id = 0; if (user.size() == 8) std::from_chars(&user.front(), &user.back() + 1, id); return id;`
(system_utils.cpp:59-69): eight bytes whose leading digits read as a non-zero number, the result code never looked at —
so `1234abcd` passes and `00000000` does not — and the file test is `fs::is_file`, a stat that succeeds on something
other than a directory (File.cpp:1064-1079). **Only the directories that listing keeps are RPCS3 groups**; the ones it
passes over are stated under `skipped` in the `core-mode-unestablished` caveat's data, with the reason in its message,
and a directory whose `localusername` atlas could not stat is stated under `unestablished` rather than decided either
way. A name below `home` whose **own** `stat` failed is stated under `skipped` where `check_user` rejects the name —
that test reads nothing but the name, so a name it rejects is passed over whichever way the walk went — and under
`unestablished` otherwise, where it is not a skip at all: the walk that would reach it stats every entry and drops the
ones whose `fstatat` fails (unix_dir::read, File.cpp:2091-2105), so the emulator's verdict rests on a stat of its own,
which is exactly what atlas did not get. Where every entry found is passed over and none is unestablished, `reason` says
no account the emulator would list was found — not that no directory was; where at least one entry found is one atlas
could not decide instead, whatever else was passed over, `reason` says whether the emulator would list a user account
here was not established. Vita3K's rule is the `user.xml` load described above (get_users_list, user_management.cpp:89),
and the same three fates apply: a directory whose `user.xml` loads is a group, one without a `user.xml` or with one that
does not parse is stated under `skipped`, and one whose `user.xml` atlas could not read is stated under `unestablished`;
the recorded-user check then runs over that list. An entry whose own `stat` failed is `unestablished` here as well, for
a reason the library settles rather than leaves open: `get_users_list` tests `fs::is_directory` on a
`boost::filesystem::directory_entry`, which answers from the kind the walk cached out of `readdir`'s `d_type` and stats
only where that kind is absent (directory.hpp:544-547, directory.cpp:413-450 at the bundled Boost 1.89, which the build
uses when no system Boost 1.81 or newer is found, and which 1.81 reads alike) — so such an entry passes the directory
test and stands or falls on its `user.xml` like any other, is skipped, or ends the listing with a thrown
`filesystem_error`, by a `d_type` atlas does not read. That third road is why the sentence beside a Vita3K answer says
**every user Vita3K itself would list is stated only where every entry found was decided**: with an entry whose own
`stat` failed beside them, it says instead that the users stated are the ones established here and that the emulator's
own listing can end at such an entry — at any of them, since one throw ends the one walk — leaving whatever it had not
reached by then unlisted. It is also why the answer for a user the listing **does** hold stops short of the reopening: a
walk that ends before reaching that user leaves `gui.users` without it and opens the user manager, the order of that
walk is written nowhere, and so whether a launch reopens the user or the player picks is not established — `reason`
becomes `configured-user-reach-unestablished`, the headline drops to the first listed tree, and the sentence says the
user is among the ones listed here rather than among the ones the emulator would list. The other way an entry goes
undecided — a `user.xml` atlas could not read — ends nothing, so there the sentence drops the full-list claim without
naming an early end and the reopening stands. The stem that keys an id-less `user.xml` is boost::filesystem's
`path::stem`, and which of its two stems runs is the caller's: `BOOST_FILESYSTEM_VERSION` stands at 3 for anyone who
does not set it, and Vita3K's tree sets it nowhere, so the emulator compiles **`stem_v3`, the name cut at the rightmost
period wherever that period falls** (path.cpp:824-834), where `stem_v4` guards a period at position 0 (:836-846); both
leave `.` and `..` whole. atlas mirrors `stem_v3`: `.hidden.bak` keys `.hidden` and `..bak` keys `.`, as they do under
either stem, and `.hidden` — a leading period with no later one — keys the **empty string**. That is a key and not a
hole: `gui.users` is a `std::map<std::string, User>`, so the directory is listed and stated as a tree of its own, while
a `user-id` of `.hidden` matches nothing, because `init_home` asks `gui.users.contains`. A `user.xml` whose `id`
attribute is present and empty reaches the same key without the stem, pugixml's attribute test asking whether the
attribute exists rather than whether it says anything. **That key is the one an unset `user-id` names**, since the
setting defaults to an empty string, so a directory listed under it is the user that record preselects — the one a
launch naming an app reopens, on the same condition every recorded id is reopened under. The tree the answer then names
is the **user root itself**: `io.user_id` becomes that key, and the path `init_savedata_app_path` composes from it gains
no segment, because `append_v3` — the append this build compiles for the same reason it compiles `stem_v3` — adds an
empty component by adding nothing at all, separator included, and `append_v4` differs only in pushing a separator that
the next component would need anyway. A directory the emulator itself wrote never reaches the stem at all — `save_user`
stamps an explicit `id` equal to the directory name.

melonDS is the simplest card and the one whose default leaves the emulator's tree: one `<rom stem>.sav` per game where
`[Instance0] SaveFilePath` points, and an empty or absent value lands the save **beside the ROM itself** — the answer's
`root_kind` becomes `content_directory`, the directory a `<content_dir>` template until content is named. The resolver
fills the stem from a named content file itself; for a ROM inside an archive the hole stays open with the caveat saying
why (melonDS names the save after the file _inside_ the archive). The config is read the way `Config::Load` reads it:
`melonDS.toml`, a missing TOML falling back to the pre-1.0 `melonDS.ini` line by line — the file EmuDeck still writes,
so the migration door is one a real arrangement walks through — and an unparseable TOML yielding factory defaults rather
than a refusal, because that is what the emulator itself does.

#### Moving the saves for one launch — `redirects`

A save answer also says whether one launch can move the emulator's saves somewhere else without its configuration being
written: a caller that keeps saves in a store of its own either hands the launch a route, or copies the game's saves in
before the launch and out after it. `redirects` is the list of routes the emulator offers, read from its source at the
build its card pins:

```python
p = duckstation_entry.savefile_location()   # a catalogue entry launching DuckStation
[(r.via, r.name, r.argument, r.moves) for r in p.redirects]
# [('variable', 'XDG_CONFIG_HOME', '<dir>',
#   ('saves', 'savestates', 'configuration', 'firmware'))]
```

- `via` says how the launch carries the route: `flag` (append `name` and its `argument` to the command), `variable` (set
  `name` to the `argument` for the emulator's process alone, as `atlas/data/README.md` explains), or `working-directory`
  (start the emulator in a directory that holds the `argument`; `name` is `None`). `<dir>` and `<file>` mark where your
  path goes.
- `moves` is everything the route moves, not only the saves: `saves`, `savestates`, `configuration`, `firmware` and
  `installed-content`. Read it before you use a route. One that moves `configuration` starts the emulator from another
  settings file — a fresh one, unless you copy one in — and one that moves `firmware` or `installed-content` leaves the
  BIOS files, system titles or installed games behind. For such a whole-directory route, copying the saves in and out is
  often the better way. A route that moves only `saves` (Dolphin's `-C Dolphin.Core.GCIFolderAPathOverride=<dir>`, say)
  leaves everything else where it is.
- `[]` means none exists: the emulator offers no route (xemu keeps its saves inside a hard-disk image only its
  configuration names; melonDS follows paths only its configuration sets; Vita3K writes the folder a variable moves it
  to into its configuration), so copying is the way. `None` means nothing is stated: every answer from a RetroArch core
  carries `None` today, which says nothing either way about RetroArch's own routes.

Each route's limits — what ranks above it, what a fresh directory lacks, which device the slot must hold — are in its
`citation`, on the Python object only: the serialized answer carries `via`, `name`, `argument` and `moves`, and leaves
the prose out like every other.

The routes are the ones the emulator's source offers, the same on every machine. Whether one still moves the saves
**here** depends on the configuration the answer was read from, and where that configuration outranks a route or makes
it not apply, the answer says so with a `redirect-outranked` caveat, one per route and setting: `data` names the route
(`via`, `name`, `argument`) and the setting (`file`, `key`). A Cemu whose `settings.xml` names an MLC carries it for
`XDG_DATA_HOME` (`mlc_path`), an Azahar with custom storage switched on for its `XDG_DATA_HOME` (the
`[Data Storage] sdmc_directory` it names), and a Dolphin answer for every `-C` card-slot key whose slot holds another
device. The configuration counts as read, compiled defaults included: an unset `SlotB` is the default "no device", so
every Dolphin GameCube answer whose `Dolphin.ini` leaves slot B unset carries the caveat for the two slot-B keys
(`[Core] SlotB`). Check the caveats before you pick a route: one it names moves less than its `moves` says on this
machine, or nothing.

## Where do this ROM's savestates live?

### Where screenshots go

`screenshot_location` answers where RetroArch writes its screenshots (issue #142) — its own question beside the save
ones, because a screenshot is not save data and must never land in a sync's file set:

```python
placement = inst.screenshot_location(content_path=rom, core_so="mupen64plus_next_libretro.so")
placement.dir        # '/…/screenshots/n64' — or the content's own directory
placement.root_kind  # 'screenshot_directory' | 'content_directory' — the question's own two words
placement.needs      # ('content_dir',) when content-rooted and no content was named
```

Both arguments are optional: the core matters only because a per-core or per-game override can move the screenshot keys.
Three things this answer deliberately does not carry: no `file_set` (the default names are dated,
`<stem>-YYMMDD-HHMMSS.png`, so no closed set exists to state), no `fallback_dir` (RetroArch creates the directory at the
moment of the shot and simply fails the shot when it cannot), and no `granularity`. The family's own quirk is the
`invalid-screenshot-directory` caveat: a configured directory that does not exist is cleared at config load rather than
created, and the shots land beside the content — the caveat names the configured spelling so a client can say which line
to fix. The question answers on the direct route and the aggregate; the catalogue-entry route does not carry it yet.

`savestate_location` is `savefile_location`'s twin, and it takes the same two optional arguments:

```python
placement = inst.savestate_location(
    content_path="/run/media/deck/Emulation/roms/n64/Paper Mario (USA).z64",
    core_so="mupen64plus_next_libretro.so",
)
placement.dir        # '/run/media/deck/Emulation/retrodeck/states'
placement.root_kind  # 'savestate_directory' | 'content_directory'
placement.file_set   # the states lying there — '<stem>.state', '<stem>.state1', '<stem>.state.auto', '.png' thumbs
```

It answers off the same configs through RetroArch's savestate keys (`savestate_directory`, `savestates_in_content_dir`,
`sort_savestates_by_content_enable`, `sort_savestates_enable`), and everything you know about save placements holds: the
same override chain, the same holes in `needs`, the same `fallback_dir` when a sorted directory does not exist yet, the
same `physical_dir` through symlinks, the same caveat codes for the same conditions. The entry route has it too
(`entry.savestate_location(content_path=…)`), and so does the aggregate.

Three differences are worth knowing, and all three are things the answer states rather than things you have to remember:

- **No `granularity`.** The field is absent, not `None`. It says how a _core_ groups the save data it writes, and no
  core writes a savestate — RetroArch serializes it and never tells the core where it goes — so there is nothing for a
  rule card to state, now or later.
- **`root_kind` speaks the question's own vocabulary.** A savestate is never anchored at the saves root and never at a
  core's system directory. On RetroArch's routes it is `savestate_directory` or `content_directory`; a standalone
  entry's answer (below) adds the savefile family's `emulator_directory` — the tree the emulator owns — and
  `working_directory` for a relative configured value (melonDS's `SavestatePath`, xemu's `hdd_path`), which the emulator
  opens from wherever it was started.
- **The file set is narrower and sharper.** A savefile's extensions are the core's own, so the observation has to match
  everything under the ROM's stem; a savestate's names are RetroArch's own, so the observation matches `<stem>.state*`
  and nothing else. Two consequences: `content-dir-observation` does not appear on a state placement even when the
  states sit next to the ROM, and an input-movie `.replay` sharing the directory is not in the set. It is still an
  observation and never `complete` — how many slots were ever written is not written anywhere.

One caveat is this question's own:

| Code                          | Meaning                                                                                     |
| ----------------------------- | ------------------------------------------------------------------------------------------- |
| `core-savestates-unsupported` | this core's `.info` declares `savestate = "false"` — the directory resolves, states may not |

Take it as a warning, not a refusal. Two things override the declaration and atlas says so in the message: the cfg key
`core_info_savestate_bypass`, and a running core reporting a nonzero `retro_serialize_size()`, which nothing on disk can
answer. Where the `.info` could not be read at all you get `core-info-unreadable` or `info-path-unresolved` instead —
"atlas could not look" is never spelled as "states work here".

### Standalone entries answer through their own card family

A standalone catalogue entry answers `savestate_location` through `standalone_savestates.json` (#225), the savefile
family's twin: Dolphin, PrimeHack, PPSSPP, RPCS3 and Azahar keep a compiled states tree below their own directory —
`root_kind` is `emulator_directory`, `physical_dir` walks the arrangement's symlink — while PCSX2, melonDS and
DuckStation read the directory out of their own configuration (`[Folders] Savestates`, `[Instance0] SavestatePath`,
`[Folders] SaveStates`), through the same variant gate EmuDeck's save answers run. The ini keys are matched the way
SimpleIni matches them — ASCII case-insensitively — which is what makes RetroDECK's `SaveStates` spelling govern over
PCSX2's compiled `sstates`.

What no standalone card can give you is the file list: these emulators name their states from the running game's own
identity (PCSX2's `<serial> (<crc>).<slot>.p2s`, Dolphin's `<game_id>.s<slot>`, PPSSPP's
`<disc_id>_<disc_version>_<slot>.ppst`, RPCS3's per-title `<title>/<title>_…SAVESTAT` directories, Azahar's
`<program_id>.<slot>.cst`), which no content path derives — so the `file-names-unestablished` caveat carries the cited
pattern in `data["pattern"]` and the file set stays `unknown`. melonDS is the one exception: its states are the
content's own stem plus `.ml1`–`.ml8`, so with content named the declared set is concrete, an empty `SavestatePath`
lands them beside the ROM, and an archive keeps the `<rom_stem>` hole open — exactly the shapes its `.sav` answer takes.
An emulator without a savestate card refuses `standalone-unsupported`, byte-identically to the blanket refusal that
preceded the family.

Two heavyweights answer through shapes of their own (#284). xemu's savestates are QEMU internal snapshots written
**inside** the qcow2 hard disk `[sys.files] hdd_path` names — no file per state exists — so the answer names the image
as its one declared file and `savestate-inside-image` carries the image path and the entry naming (user-chosen, else
`vm-YYYYMMDDhhmmss`); a machine with no disk configured cannot snapshot at all and the question refuses with that fact
named. MAME's states root is `state_directory` out of whichever `mame.ini` the launch's `-inipath` names (else the
compiled `$HOME/.mame;/app/share/mame/ini` search path (the Flathub build define, byte-proven in the shipped binary —
not upstream's `#ifndef` fallback; the `/app` element resolves against the running deploy — RetroDECK's carries no
`share/mame` at all, while on EmuDeck the deploy is MAME's own `org.mamedev.MAME` flatpak, which ships a `mame.ini`
there) — read, not assumed: the RetroDECK commands that pass no `-inipath` land their states under `.mame/sta` in the
frontend's home, not under the arrangement's tree — the relative `sta` opens from the command's `%STARTDIR%=~/.mame`,
whose `~` ES-DE expands against its own `--home` (`FileData.cpp:1164` at v3.4.1), RetroDECK's app config home
`~/.var/app/net.retrodeck.retrodeck/config`, the folder `launch_command` states as `working_folder`; EmuDeck's ES-DE has
no `--home`, so there it is `~/.mame`), with one subdirectory per machine below it — the command's positional system
word, or the ROM's own stem on the `%BASENAME%` arcade rows — and the declared slots `auto`/`quick`/`0-9`/`a-z`, each
`<slot>.sta`. Every MAME answer carries `savestate-support-machine-dependent`: whether the launched system's driver is
flagged `MACHINE_SUPPORTS_SAVE` is compiled into the binary, and an unflagged one still writes the file with a warning.

#### MAME's per-system ini layer is read, not announced

Above `mame.ini` MAME parses a whole standard set of ini files, in ascending priority: `debug.ini`,
`vertical.ini`/`horizont.ini`, `raster.ini`/`vector.ini`/`lcd.ini`, `source/<sourcefile>.ini`, the grandparent's and the
parent's inis, and last `<system>.ini` (`parse_standard_inis`, `mameopts.cpp:37-97` at mame0287). The parser accepts
**any** registered option at that priority — `nvram_directory`, `state_directory`, `diff_directory`,
`snapshot_directory`, `cfg_directory`, `share_directory`, the rom and hash search paths, `statename` — so a per-machine
file can move any of them, and an equal-or-higher priority set overrides (`options.cpp:270`). MAME's ini is
**sectionless** (`name value` lines), so these keys carry no section: they are already fully qualified in MAME's own
language.

**One member of that set atlas can name, so it reads it.** MAME picks `<system>.ini` by the system's own short name
(`cursystem->name`, `mameopts.cpp:96`), and the launch states that word — the command's positional token, or the ROM's
own stem on the `%BASENAME%` arcade rows. atlas therefore opens the file and applies its lines over `mame.ini`'s. That
is not a partial improvement: `<system>.ini` parses at `OPTION_PRIORITY_DRIVER_INI`, the **highest** of the standard set
(`mameopts.h:31-39`), so a value read from it cannot be overturned by any other ini — only by the command line, which
outranks every ini at `OPTION_PRIORITY_CMDLINE` = 151. Where an arcade row is asked without content there is no system
word and no file name to compose, and the answer says so instead of opening a file for a machine nobody named.

The rest of the set stays unread **with the reason**: which of those files applies follows from the driver's orientation
flag, its screen devices, its source file and its clone chain, all compiled into the binary. Where such files actually
sit on the search path — checked with a listing, never assumed — the answer carries `per-game-layer-unread` naming them,
saying which member it _did_ read (`data["read"]`, absent when none was), and stating the precedence: each of them
parses **below** the driver ini, so a `state_directory` line in one governs only where the driver ini states none. A
`<system>.ini` that exists and cannot be read refuses the whole question, the way an unreadable `mame.ini` does — the
emulator would have parsed it.

The search path this layer is looked up on is the one in force _after_ `mame.ini`'s double parse, because
`parse_one_ini` re-reads `options.ini_path()` at every call (`mameopts.cpp:123`) — an `inipath` line in `mame.ini` moves
the layer, and a command-line `-inipath` cannot be moved at all.

**Every other MAME answer is silent about this layer, and each for a checked reason.** `savefile`, `texture` and `mod`
refuse `standalone-unsupported` before any directory is computed — MAME has no save, texture or mod card, so
`nvram_directory`, `diff_directory` and `share_directory` are keys atlas states nothing about, and there is no claim for
the layer to qualify. `screenshot` is the installation's own route answering the frontend's screenshot directory
(`no-core` rides every standalone entry), not MAME's `snapshot_directory`. `rom_location` answers the arrangement's ROM
tree, and every MAME command in both catalogues passes `-rompath` on the command line, which no ini can override. MAME
has no firmware card. The libretro `mame_libretro.so` core is a separate surface with a mode rule of its own, which
reads `mame.ini` and `<stem>.ini` the same way and refuses the mode where a cascade member it cannot attribute — a
`vertical.ini`, or a file in the `source/` tree — sits on its search path.

### A card can state the emulator has no savestates — and that is an answer

For nine emulators the honest finding is that the feature does not exist, and #284 makes that a stated, cited fact
instead of a generic refusal. The answer is the question's third shape:

```python
outcome = entry.savestate_location()

outcome.token      # 'CEMU' — the packaged card's own token, not the entry's `emulator` (below)
outcome.citation   # the spans and scans that establish the no — contractual
outcome.caveats    # () — or the one caveat a stated no can carry (below)
```

It serializes as `{"no_savestates": {"token": …, "citation": …, "caveats": […]}}` — its own top-level key, so the three
shapes are never mistakable. **That field is `token`, not `emulator`, and the difference is a vocabulary:** `token` is
atlas's own name for a carded emulator, while `emulator` on a catalogue entry or a firmware core is the spelling the
frontend's launch command uses. They agree on RetroDECK, whose commands carry the card's own token, and part company on
EmuDeck, where the entry for Cemu reports `cemu` (its launcher script) against this answer's `CEMU`. Join catalogue
answers to firmware answers on `emulator` together with `declared_index`; read `token` as what atlas's card is called,
except under `platform-unknown`, whose `token` is an ES-DE `<platform>` tag rather than a card. Inside a `data` mapping
each of the three words keeps to one vocabulary: no caveat or refusal spells a card token `emulator`, so a key named
`emulator` anywhere on the wire is always the launch identity and never the card; `token` is always a card's own token,
the same exception apart; and `core` is always a libretro core's short name (`swanstation`), never a card token and
never the full basename of the core file, which is what `core_so` carries (`swanstation_libretro.so`). The key is what
tells you which vocabulary you are reading, and it is the only thing that does: a core's short name can carry capitals
(`DoubleCherryGB` is one), so the value's case says nothing. Cemu 2.6 and Vita3K ship no state serializer; the Ryujinx
lineage (Ryubing) never had one; Ruffle's persistence is the SharedObjects tree; GZDoom's, ironwail's, OpenBOR's,
PICO-8's and Solarus's whole serialization is their savegame/cartdata system — the **save** question's business, and the
cards say so rather than blurring a quicksave into a machine snapshot. No tree-derived caveat ever rides a stated no
(health findings and link walks qualify paths, and the absence names none — it answers even where the EmuDeck variant
gate would refuse the save question). What does ride is everything that qualifies the claim itself: `unverified-version`
with `verification: "build-unestablished"` for the emulators no arrangement ships a build of (Ryubing, ironwail, PICO-8
— the citation then names the release or manual the record read); the arrangement evidence caveats
(`arrangement-unverified` / `arrangement-version-drifted`) exactly as on a placement — a stated no is world knowledge
pinned to the build a verified arrangement ships, and an arrangement atlas has not confirmed on this version says so;
and the entry's catalogue-status and `per-game-override` caveats, because a gamelist that would launch a different
emulator for this game is a statement about emulator identity — "Cemu has no savestates" needs the rider that Cemu may
not be what runs.

## Does the save carry over to another emulator? — `save_portability`

The save questions say where one entry keeps a game's save. When a game moves from one entry of a system to another, the
question is whether the second reads what the first wrote. Ask it of the two entries by their catalogue labels — the
`source` wrote the save, the `target` would read it:

```python
answer = install.save_portability("psx", source="Beetle PSX", target="SwanStation", content_path=rom)
answer.verdict         # 'not-readable' — the most severe of the parts
for part in answer.parts:
    part.memory, part.slot   # ('memory-card', '1'), then ('memory-card', '2')
    part.region              # None — a word of atlas.SAVE_REGIONS where an emulator keeps a memory per region
    part.verdict             # 'same-files', then 'not-readable'
    part.source_group        # the source's file group for this part, as its save answer states it
    part.target_group        # the target's, or None where the target keeps no such part
    part.moves               # on 'same-data': which of 'directory', 'name', 'granularity' differ
```

One verdict per part, because a save has parts that do not travel alike: Beetle PSX's first card is the same
`<rom_stem>.srm` SwanStation reads, and its second card has nowhere to go while SwanStation keeps no second card. The
summary is the most severe part, so it never says the save carries over whole when a part is lost. The verdicts, from
the mildest:

- `same-files` — the target reads the source's files where they lie, under their names.
- `same-data` — the same data, once placed or named as the target's own save answer names it; `moves` says what differs.
  `granularity` among them means one side keeps the part shared by every game and the other per game: copying one game's
  card over a shared one overwrites every other game's saves in it.
- `convertible` — the target reads it only after a conversion a source states: PCSX2's folder card into a file card, or
  a card RetroArch wrote compressed (`save_file_compression`) toward an emulator that opens the file itself.
- `unestablished` — nothing atlas read at a build it confirmed here settles it; the caveats say why.
- `not-readable` — the target keeps no such part in its live mode, or RetroArch loads the source's bytes as they are
  into a part the target keeps in another layout.

Both entries' save questions are asked with the `content_path`, `cwd` and `appendconfig` you pass, so the live mode each
one reads — Kronos's Beetle-saves switch, LRPS2's card mode, DuckStation's card types — decides the parts. A verdict
holds only where the machine names the build the emulators' sources were read at; elsewhere the part is `unestablished`
with `save-format-build-unconfirmed`, and its groups are still stated.

On the Game Boy a part can be laid out differently by the cartridge's kind — mGBA packs an MBC2 cartridge's RAM its own
way — or a core may not run that kind at all, or no read establishes its layout for a kind, and atlas does not read the
cartridge. Such a part is `unestablished` (a kind nobody read is `unestablished` too, never folded into the others), and
its `save-part-unestablished` caveat (`reason` `layout-differs-by-cartridge`) states what holds per kind, each a word of
`atlas.CARTRIDGE_STATEMENTS` — a verdict, or `no-game-data`:

```python
answer = install.save_portability("gb", source="Gambatte", target="mGBA", content_path=rom)
caveat = next(c for c in answer.caveats if c.code == atlas.CAVEAT_SAVE_PART_UNESTABLISHED)
caveat.data["cartridges"]        # {'mbc2': 'not-readable'} — keyed by a word of atlas.CARTRIDGE_KINDS
caveat.data["other_cartridges"]  # 'same-files' — every kind the mapping does not name
```

A cartridge clock exists only on the kinds in `atlas.CLOCK_CARTRIDGE_KINDS`, so a clock part's caveat says
`no-game-data` for every other kind: there is no clock there, and nothing of the game is lost with it.

On the Nintendo DS each emulator sizes a game's save its own way — a melonDS build by the save type its ROM list gives
the game's code, DeSmuME by how far the game writes — and atlas reads no game code, so two entries that size it apart
leave the part `unestablished`, with `save-part-unestablished` (`reason` `save-length-differs-by-game`) naming each
side's way — two lengths agree only where the rule and the revision do:

```python
answer = install.save_portability("nds", source="melonDS", target="melonDS DS", content_path=rom)
caveat = next(c for c in answer.caveats if c.code == atlas.CAVEAT_SAVE_PART_UNESTABLISHED)
caveat.data["source_length"]           # 'rom-list' — a word of atlas.SAVE_LENGTH_RULES
caveat.data["source_length_revision"]  # '7a3c11f' — melonDS 0.9.3's list
caveat.data["target_length_revision"]  # 'f6692df' — the list of the melonDS that melonDS DS builds
```

The two DeSmuME builds size it alike and keep the same `.dsv`, so between them the save is `same-data`.

Dolphin keeps a GameCube card per region, so each region is a part of its own, named by `part.region` (a word of
`atlas.SAVE_REGIONS`, `None` where an emulator keeps one memory for every region), and pairs with the target's card of
the same slot and region:

```python
answer = install.save_portability("gc", source="Dolphin (Standalone)", target="Dolphin", content_path=rom)
[(part.slot, part.region, part.verdict) for part in answer.parts]
# [('A', 'USA', 'same-data'), ('A', 'EUR', 'same-data'), ('A', 'JAP', 'same-data')]
```

Content that names no region in its header (a `.dol` or `.elf`) runs in each Dolphin's fallback region, which atlas does
not read, so asked with such a `content_path` every card part is `unestablished` (`reason` `region-not-in-content`). A
raw card and a GCI folder convert into each other through Dolphin's memory-card manager (`convertible`); a Wii title's
save is its data directory in the NAND (`internal-storage`). The records cover the PlayStation, PlayStation 2, Saturn,
Game Boy, Game Boy Color, Nintendo DS, GameCube and Wii entries so far; every other pair answers `unestablished` with
`save-format-unrecorded`. The evidence is in `docs/research/save-portability.md`.

## Where do texture packs go?

`texture_pack_location` answers where one emulator, configured as it is, reads replacement textures from — the directory
you install a pack into.

```python
outcome = inst.texture_pack_location(core_so="flycast_libretro.so")

outcome.dir           # '/run/media/deck/Emulation/retrodeck/bios/dc/textures'
outcome.physical_dir  # '/run/media/deck/Emulation/retrodeck/texture_packs/retroarch-core/Flycast/textures'
outcome.enabled       # True | False | None — is replacement switched on right now?
outcome.keying        # 'game-id' — how the tree below dir is divided per game (None where nothing cited says)
outcome.needs         # the holes left, same vocabulary as a save placement
outcome.caveats       # stated degradations
```

It takes the same two optional arguments the save questions take, the entry route has it
(`entry.texture_pack_location(content_path=…)`), and so does the aggregate. `content_path` never moves the directory — a
texture root belongs to the emulator, not to one game — but it does decide which per-game options file governs
`enabled`, so pass it when you have it.

**Two halves, two kinds of knowledge.** The root is read off your machine (the system directory as the core receives it,
or the save root as it stands); the fragment below it is per-core behaviour written in no config, so it is packaged,
versioned and source-cited (`atlas/data/texture_packs.json`). Move `system_directory` and the answer moves with it.

**`enabled` is a live read, and `None` is not "off".** The switch comes from the options file RetroArch would read first
(game `.opt`, folder `.opt`, per-core `.opt`, then the global one), and where no file states it, from the default the
**installed core** registers. `None` means neither answered — nothing on this machine states the option and the core
declared no default, or it is set to a value the record cannot interpret (`unknown-option-value` says which). A packs
directory whose feature is off is still the right directory: that is why these are two fields and not one hedged answer.

**`keying` is stated only where a citation backs it.** `game-id | serial | title-id | rom-name | pack | title` —
Flycast's own binary documents `system/dc/textures/<game-id>/`, so that row states `game-id`; a row whose evidence stops
short states `None`, which is not the claim that the tree is undivided. `title` is the odd one and is deliberately not
`rom-name`: DuckStation names a cheat file after the game's **title** — a custom one you set in its own list, else the
title its database gives the disc, and only failing both the content file's stem — so it is read off the emulator, not
derived from the path.

**Standalone emulators answer here without a config read — the save question needs one, and answers only where a card
carries it.** A texture pack usually lives at a default the emulator opens below an XDG base the distribution's flatpak
pins, so every carded emulator answers this question; a save routes through the emulator's own configuration, so
`savefile_location` answers only for emulators with a standalone _save_ card (the eight named in
[the standalone save answer](#where-a-standalone-emulators-saves-live)) and refuses for the rest. The same catalogue
entry can therefore answer this question and refuse that one:

```python
entries = inst.emulators_for("wii").entries
entry = next(e for e in entries if e.label == "PrimeHack (Standalone)")
entry.savefile_location()                            # Unresolved: standalone-unsupported
outcome = entry.texture_pack_location()
outcome.dir           # '/home/deck/.var/app/net.retrodeck.retrodeck/data/primehack/Load/Textures'
outcome.physical_dir  # the shared tree the distribution linked it into
outcome.enabled       # None — always, on a standalone row
```

`enabled` is always `None` there and always carries `emulator-config-unread` naming the file that would answer it
(Dolphin's `GFX.ini`, PPSSPP's `ppsspp.ini`, …): reading those means modelling each emulator's configuration, which is
its own roadmap block. Standalone rows are asked **through the entry route only** — the handle route's subject is a
core, and a standalone emulator has none.

Not every standalone emulator answers, and two of them answer differently. Where the texture directory is a value in the
emulator's own settings, a card may state the **key** instead of a subpath and its resolver reads it — PCSX2 does that
with `[Folders] Textures`, and reads `[EmuCore/GS] LoadTextureReplacements` from the same file, so `enabled` is a
reading there rather than `None`. **PCSX2's** `dir` is the load stage, `<Textures>/<serial>/replacements`, with
`save_id` in `needs`: replacements are read one level below the per-game directory, and naming only the root would send
a caller placing a pack where nothing reads it. That reading is the _global_ one, and PCSX2 has a second settings source
— a running game installs `<DataRoot>/gamesettings/<serial>_<crc>.ini` as a layer over the whole configuration. It
reaches exactly one half of this answer: `[EmuCore/GS] LoadTextureReplacements` comes through the layered settings
interface, so a game can have replacement on where this machine has it off, while `[Folders] Textures` is a folder key
and cannot move at all. Which game runs is not a fact atlas holds, so the answer stays the global reading and carries
`per-game-overrides-present` where such files exist here, with their count, their directory and the section-qualified
key — and says in the same breath which half no per-game file reaches. **Dolphin and PrimeHack** qualify their texture
and mod answers the same way and for the same reason, through `[Dolphin.General] LoadPath` — see the per-game layer
under the standalone save section, including the second, build-shipped layer that `per-game-build-layer-unread` states
and never counts. DuckStation states the directory key for a different reason: the root it resolves against is the
config home or the data home depending on how the launch was started, so a fixed base would answer correctly on one
arrangement and wrongly on the other — and its texture answer would disagree with its own cheat answer about where the
emulator keeps things. It reads no per-serial `replacements` tree of its own — and unlike the three emulators above it
states **no** per-game layer on either answer, because both directories are `[Folders]` keys, which that emulator reads
from its base settings alone. Where nobody has read an emulator's configuration the entry still refuses with
`standalone-unsupported`, so the split runs on evidence, not on the kind of entry. **On EmuDeck the same cards answer**,
below the bases the launch's own binary reads: an AppImage under `~/Applications` (or the executable EmuDeck unpacks
from one) reads the host's XDG tree, and a flatpak whose app id `emulator_settings.json` names reads the app's own
homes. That id is stated once per emulator, beside the directory spellings already keyed by it, so a question reaches
the trees whether or not the emulator has a card of any particular family — MAME's savestate answer refused on exactly
that until #288, having a complete savestate card and no save card. A launch whose binary establishes neither — the
Windows build under Proton, or a flatpak the table names no app id for (EmuDeck installs Cemu, Azahar, DuckStation,
PCSX2 and RPCS3 as AppImages, so none is established for them) — refuses with `standalone-variant-unestablished` and the
variant in `data`, which is a different instruction from "this emulator is not covered".

Five ways this question answers with `Unresolved` instead of a directory, and each is a different instruction — the rows
that read a configuration add two more, below the table:

| Code                               | Meaning                                                                                                             |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `core-not-installed`               | the machine established the core is not here — the same code the save routes use                                    |
| `standalone-unsupported`           | a standalone emulator whose directory is named only in its own config, so no card covers it                         |
| `standalone-variant-unestablished` | the card covers it, but nothing establishes which tree the launch's binary reads (EmuDeck; `data.variant` names it) |
| `texture-wiring-unestablished`     | atlas carries no texture wiring for this core                                                                       |
| `system-ambiguous`                 | an entry of a shared answer whose candidates' entries answer differently (`data.sources`, `data.keys`)              |

`texture-wiring-unestablished` is a statement about atlas, never about the emulator. It does **not** say the emulator
has no texture-pack feature; most cores are simply outside the packaged knowledge. Where the directory is a
configuration value (PCSX2, DuckStation), the config read itself can refuse the way the save routes' reads do: a
settings file that exists and cannot be read is `emulator-config-unreadable`, and one that reads fine but states an
absolute directory only the emulator's sandbox can spell is `emulator-config-path-untranslatable` with the stated value
in `data.path` — a sandbox-spelled value is translated to its host spelling where the map knows one, refused where it
does not, and never stated verbatim as if this host could read it.

Three caveats are this question's own:

| Code                          | Meaning                                                                          |
| ----------------------------- | -------------------------------------------------------------------------------- |
| `emulator-read-unestablished` | the directory is stated and nobody has established that this emulator reads it   |
| `emulator-config-unread`      | `enabled` is unanswered because the setting lives in a config atlas did not read |
| `feature-switch-absent`       | `enabled` is `false` and this build offers no way to turn it on                  |

The first rides the three cores that port a standalone emulator into a libretro core (Azahar, Dolphin, PPSSPP): they
build a user directory under a root nobody has watched them choose, which is the same open question atlas's audit
already carries for their saves. The Dolphin core's save question is answered from its source, and its texture and mod
trees are placed by the same reading — below the save directory RetroArch hands it, sorting applied, in `User` — but no
data it wrote has confirmed them, so the caveat stays there too, and says where RetroDECK links those trees instead.
Take it as "install here, and verify before you trust it". The symlink and read caveats you already know
(`dead-symlink`, `symlink-loop`, `sandbox-path-untranslated`, the health findings) mean here exactly what they mean on a
save placement.

The second rides every standalone row, always with `enabled` at `None`, and its `data` names the emulator and the file:
`{'emulator': 'DOLPHIN', 'config': '…/dolphin-emu/GFX.ini'}`. Read it as "the directory is right, go look in that file
yourself" — never as "replacement is off".

The third is the opposite kind of statement to the first, and the two can never appear together. `feature-switch-absent`
says the read path is established and this build gives you no way to use it: LRPS2 reads packs from
`<system_directory>/pcsx2/textures/<serial>/replacements/`, and the setting that would enable it
(`EmuCore/GS/LoadTextureReplacements`) is not a core option — the only thing that writes it anywhere in the build is the
defaults pass, writing the compiled `false`. So `enabled` is `false` as a fact about the binary rather than a reading of
a file, and no configuration you can edit changes it — only a different core build would. Because a build is exactly
what could add a writer, an installation running a different core version gets `unverified-version` beside the claim
instead of inheriting it.

**The shared browsing trees are not modelled.** RetroDECK links each emulator's own texture directory into
`texture_packs/`, so `dir` is the path the emulator opens and `physical_dir` the tree behind it — both true, and a
client copying files can use either. EmuDeck wires the opposite direction (links in `texturepacks/` pointing _into_ the
emulator's real directory), so nothing on the read path passes through them and no answer mentions them.

## Where do mods go?

`mod_location` answers where one emulator, configured as it is, reads mods from. It is a pair with the question after
it: this one is about **directories an emulator opens**, the next about **files the frontend applies to the ROM**. A
SNES hack is the clearest case of the split — no core in this table has a SNES mod directory at all, and the mechanism
that installs the hack is soft patching, the next question down.

```python
outcome = inst.mod_location(core_so="fbneo_libretro.so")

for tree in outcome.trees:
    tree.role          # 'patched' | 'ips' | 'romdata' — or None where the emulator has one tree
    tree.dir           # '/run/media/deck/Emulation/retrodeck/bios/fbneo/patched'
    tree.physical_dir  # the shared tree the distribution linked it into, or None
    tree.keying        # 'rom-name' — how the tree below dir is divided per game
outcome.enabled        # True | False | None — is mod loading switched on right now?
outcome.needs          # the holes left, same vocabulary as a save placement
outcome.caveats
```

**The answer is plural, and that is the point.** Most emulators read mods from one directory and `trees` is a
one-element list. FBNeo reads from three that are not alternatives but different mechanisms — a replacement romset, an
IPS patch set, a romdata file — all governed by one switch, so an answer that named one of them would be two-thirds
wrong for a caller holding an IPS patch. `role` tells them apart and is `None` where there is nothing to tell apart.
(The same shape will be needed elsewhere: a single question can have several true locations at once, which the save side
runs into where one core writes to two roots for one game.)

Everything else is the texture question's grammar, and means the same: the root is read off your machine and the
fragment below it is packaged, versioned and source-cited (`atlas/data/mods.json`); `enabled` is a live read of the
option that governs the feature, `None` where neither an options file nor the core stated one; `keying` is stated only
where a citation backs it. Both handle and entry routes have it, and so does the aggregate.

**One switch is written down rather than read**, because no machine states it: FBNeo registers its core options too late
for any probe to capture, and no options file mentions the key, so the card carries the upstream default (`enabled`)
with the build it was read at. An options file still wins wherever it speaks, and a machine running another build of the
core gets `unverified-version` beside the value.

**A tree may hang off a configuration value rather than an XDG join**, and DuckStation is the row that needs it: its
cheat files — the same mechanism PCSX2 keeps as `.pnach` patches — sit in `[Folders] Cheats`, and the root that key
resolves against is the config home or the data home depending on how the launch was started. So the card names the key
and its compiled default (`cheats`) instead of a base, and the answer follows the same read the save and BIOS questions
of that emulator make. Where no `settings.ini` exists on either candidate, the answer names the environment-unset side
and says so with `core-mode-unestablished` — the same word the save route uses, so the two never disagree about what is
unknown.

Five ways this question answers with `Unresolved` instead of a directory, and the row that reads a configuration adds
two more, below the table:

| Code                               | Meaning                                                                                                            |
| ---------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `core-not-installed`               | the machine established the core is not here                                                                       |
| `standalone-unsupported`           | a standalone emulator whose mod directory is named only in its own config (MAME's `pluginspath`)                   |
| `standalone-variant-unestablished` | the card covers it, but which tree the launch's binary reads is not established (EmuDeck; `data.variant` names it) |
| `mod-wiring-unestablished`         | atlas carries no mod wiring for this core — a statement about atlas, never about the emulator                      |
| `system-ambiguous`                 | an entry of a shared answer whose candidates' entries answer differently (`data.sources`, `data.keys`)             |

Where the tree hangs off a configuration value (DuckStation), the config read itself can refuse with the texture
question's own two codes: a `settings.ini` that exists and cannot be read is `emulator-config-unreadable` — refused
rather than answered with a default that file may well have overridden — and one that reads fine but states an absolute
directory only the emulator's sandbox can spell is `emulator-config-path-untranslatable` with the stated value in
`data.path`. An absolute value in that key goes through the launch's sandbox map like every other path this emulator's
configuration names: translated to its host spelling where the map knows one, refused where it does not, and never
stated verbatim as if this host could read it.

Standalone emulators answer through the catalogue entry, exactly as they do for texture packs and with the same
asymmetry against their saves. Two caveats are worth branching on, and one absence:

| Code                          | Meaning                                                                          |
| ----------------------------- | -------------------------------------------------------------------------------- |
| `emulator-read-unestablished` | the directory is stated and nobody has established that this emulator reads it   |
| `emulator-config-unread`      | `enabled` is unanswered because the setting lives in a config atlas did not read |
| `soft-patching-applies`       | this core's content is also patched by the frontend — see the next question      |

`emulator-config-unread` now rides a **core** row too: the Dolphin core's mod switch is not a core option at all but an
ordinary `GFX.ini` inside the user tree the core builds, and the caveat names that file on your machine. And where a row
carries **no** config caveat and `enabled` is still `None` — Azahar, in both its standalone and its core row — that is
the weaker statement on purpose: nobody has established that any switch exists, so the answer points nowhere rather than
at a file that may govern nothing.

**PCSX2 answers here from its configuration, the way it answers the texture question.** Both directories are `[Folders]`
keys read through the same helper: `Folders/Textures` for texture packs, `Folders/Patches` for `.pnach` patches, each
falling back to the emulator's own compiled default (`textures`, `patches`) below the DataRoot, resolving a relative
value against it, and translating an absolute one through the launch's sandbox. RetroDECK writes the texture key and
leaves the patches key unset, so on that arrangement the patches answer _is_ the compiled default — but it is now read
rather than assumed, so setting `Folders/Patches` yourself moves the answer with it instead of out from under it. The
switch stays unanswered either way: `[EmuCore] EnablePatches` lives in the same file this reads for the directory, and
`emulator-config-unread` names it.

**Cemu appears in this question and in the texture one, with the same directory.** On that emulator a graphic pack is
one mechanism: `rules.txt` replaces textures and `patches.txt` beside it patches the running title's code. Both
questions answer `Cemu/graphicPacks` because both are true, and neither is made to say "ask the other one".

## What patches this ROM before it loads?

`soft_patch_candidates` answers where a ROM hack goes. It is the other half of the question above: RetroArch's own
mechanism, not an emulator's — before a core sees the content, the frontend looks for a patch file **beside the ROM**
and applies it to the copy in memory. Where `mod_location` refuses because no core in the table has a mod directory for
that system, this is usually the answer the caller actually wanted.

```python
outcome = inst.soft_patch_candidates("/roms/snes/Chrono Trigger.sfc", core_so="snes9x_libretro.so")

[c.path for c in outcome.candidates]   # the four names, in the order RetroArch tries them:
# ['/roms/snes/Chrono Trigger.ips', '.../Chrono Trigger.bps',
#  '.../Chrono Trigger.ups', '.../Chrono Trigger.xdelta']
outcome.candidates[0].continuations    # ['…Trigger.ips1', … '…Trigger.ips9'] — the chain, in order
outcome.candidates[0].attempted        # True | False | None — does this build try this format?
outcome.applies                        # True | False | None — is this core patched at all?
```

The content path is the question's subject, so it is positional and required; `core_so` is optional and decides one
field. The aggregate has this question too.

**Nothing is written to disk.** The patch is applied to the in-memory buffer the core is handed — the ROM beside the
patch file is never modified, so "install a hack" here means "drop the patch file next to the ROM", and the original
stays what it was.

**How the names are built.** Take the content path, cut its last extension, append the format's own. Content inside an
archive is named after the **entry**, in the archive's directory: `roms/nes/pack.zip#Game.nes` is patched by
`roms/nes/Game.ips`. The first patch that applies wins; then indexed continuations `<name>1` … `<name>9` are applied on
top of it, stopping at the first gap, which is why each candidate carries its nine.

**`applies` is about the core, and it is a live read.** RetroArch patches the content _buffer_, so it patches only what
it loads into memory — every core that does not need a full path. Atlas reads the `needs_fullpath` declaration in the
core's own `.info`; `True` means this core is patched, `False` means it never is (disc and full-path cores: LRPS2,
PPSSPP, the Dolphin and Azahar cores…), and `None` means nothing established it — no core named, or that `.info` states
nothing (118 of the 292 files a stock RetroDECK 0.10.9b ships state nothing), or it could not be read
(`core-info-unreadable`, `info-path-unresolved` say which). Two further conditions ride every `True` and are not fields
because neither is a fact about your machine: only the **first** content file is patched, and only when it is not a
media type. A single-file launch — what every launcher does — meets both.

**`attempted` is about the build, and it is not readable at all.** Patching and its `.xdelta` applier are compile-time
flags; no setting, log or file on a running machine states how they were set. So atlas states them only where someone
read the binary: RetroDECK's shipped RetroArch was, and answers `True` for all four. Everywhere else each candidate is
`None` beside `patch-formats-unestablished` — which is _not_ "this format is unsupported", it is "nobody looked". The
file names are exact either way.

| Code                          | Meaning                                                                    |
| ----------------------------- | -------------------------------------------------------------------------- |
| `patch-formats-unestablished` | nobody has read this RetroArch build's patch flags                         |
| `content-path-unnamed`        | the path names no file, so no candidate is named (you get an empty list)   |
| `unverified-version`          | the build claim was established against another version of the arrangement |

One refusal, and it is the family's usual: naming a core this installation does not have gives `core-not-installed`. The
candidate names would still be true — they are the content's own — but the question was asked about a core that cannot
run here.

**Nothing on the machine switches this on or off.** There is no configuration key for soft patching anywhere in
RetroArch; the only things that change it are command-line flags (`--ips=`/`--bps=`/`--ups=`/`--xdelta=` force one
format, `--no-patch` blocks patching), and no launcher on either arrangement passes one. So on a normal launch the four
candidates above are simply what happens.

## Which emulator would launch this? (the catalogue)

**Every handle answers this**, and the ones that cannot answer it from a catalogue say why — so you never have to narrow
to a concrete handle to find out.

```python
answer = inst.emulators_for("n64", content_path=rom_path)
answer.entries                     # the launch entries, in effective priority order
answer.sources                     # what was read to say so (prose, for debugging)
answer.caveats                     # why there are no entries, when there are none

entry = answer.entries[0]          # the effective default (per-game altemulator > per-system choice > declared order)
entry.label, entry.kind            # 'Mupen64Plus-Next', 'libretro' — one of the three words below
entry.core_so                      # 'mupen64plus_next_libretro.so' — None on the other two kinds, which load no core
entry.emulator                     # 'mupen64plus_next_libretro.so' — the identity, on every entry that has one
entry.system                       # ('esde', 'n64') — an entry says what it launches, wherever it travels
entry.declared_index               # 0 — where the layer that declared the system put it, promotion aside
entry.selection                    # why it is first, when a user promoted it — None for declared order
entry.availability                 # 'startable' — whether the frontend finds what it launches
entry.launcher, entry.core_path    # what it would run, where, and the core
entry.caveats                      # this entry's own degradations, e.g. games selecting another emulator
entry.provenance                   # which catalogue layer declared it (prose, for debugging)

inst.systems().systems             # every system the installation lists (same answer shape, same caveats)
```

Whether each entry starts, and with what, is its launch answer:
[`availability`, `launcher` and `core_path`](#does-it-start-and-with-what--availability-launcher-core_path).

**`kind` is one of three words** — `atlas.CATALOGUE_KINDS` — and each states what the launch command was read to say:

| `kind`                   | what the command says                                                                      | `core_so`    |
| ------------------------ | ------------------------------------------------------------------------------------------ | ------------ |
| `libretro`               | it names a `*_libretro.so`, and RetroArch loads that core                                  | the basename |
| `standalone`             | it launches an emulator of its own: a `%EMULATOR_X%` token, a launcher script, a bare path | `null`       |
| `retroarch-foreign-core` | it launches RetroArch and hands it a core file this host cannot load                       | `null`       |

The third word is EmuDeck's `n3ds` overlay, which declares two rows handing RetroArch a Windows `*_libretro.dll` (they
name different files). Neither of the other two fits: nothing is loaded, so it is no libretro entry, and no emulator of
its own is launched, so calling it standalone would name an emulator the machine does not have — which is what such a
row used to answer. The reading is the suffix, not a list of platforms: a core file named the libretro way under
anything but this host's `.so`, in any spelling, is one this host cannot load. Two shapes are deliberately **not** this
— a RetroArch launch naming no core file at all (nothing was named), and ES-DE's Android spelling
`<core>_libretro_android.so` (the suffix is this host's, and the name is not one this reading takes apart). Both stay
standalone rows, as they always were.

Such an entry carries this caveat, with the file's own name in it — beside whatever else the entry carries, so an entry
a game's `altemulator` also speaks about carries two:

```json
{
  "code": "core-file-foreign",
  "data": { "core_file": "citra_libretro.dll", "label": "Citra", "source": "esde", "key": "n3ds" }
}
```

Where you meet the same code, and what it replaces:

- the **catalogue** answer states the row like any other, with that caveat on the entry (`entry.caveats`);
- `firmware_for_system` states it with `declaration: "absent"` and the same code — not `standalone-unsupported` (an
  emulator that _is_ here whose rules atlas has no source for) and not `core-not-installed` (a core of this host that
  the cores directory was read well enough to miss). `absent` is written at three places and the caveat beside it is
  what tells them apart: a core the **caller** named and a core a **catalogue row** names are both a core of this host
  that is not here, and each carries `core-not-installed` where the cores were enumerated or
  `firmware-declaration-unknown` where that enumeration never ran; this third one carries `core-file-foreign` and looked
  for nothing at all, the command naming no file this host could open, so it says nothing about what is installed;
- the four entry placement routes — `savefile_location`, `savestate_location`, `texture_pack_location`, `mod_location` —
  refuse with `core-file-foreign` as the unresolved code, on every arrangement;
- the **firmware inventory** lists no such row, and carries no caveat of that code either, so the row leaves no trace
  there: the inventory carries installed cores and carded standalone emulators, and this is neither — exactly as an
  un-carded standalone row is neither. Ask `firmware_for_system` for the row;
- `launchable` answers `entry-not-accepted` and states the code: the entry that would run takes no file at all. The
  refusal is established from the command rather than from a loader, so no format word is stated, and `alternatives`
  names the sibling rows established to read the file. This is the one answer that carries the code **twice**, in
  `caveats` and again in `entry.caveats` with the same data, and the two are different statements about one row: at
  answer level it is this answer's reason for its verdict — the other two refusals that verdict has put theirs in
  `sources`, which is prose and not contractual — and on the entry it is the entry's own fact, which rides wherever
  entries are enumerated. Read either; do not count them.

**`emulator` is the identity; `label` is presentation.** The identity is the emulator the entry launches, spelled the
way the launch command itself spells it: the core file's basename for a libretro entry (the same string `core_so`
carries), and for a standalone one the name the command states — ES-DE's `%EMULATOR_X%` token `X` (`DUCKSTATION`,
`AZAHAR`), or on EmuDeck the `tools/launchers/<name>.sh` script it runs (`bigpemu`, `cemu`, `xenia`). Nothing is
invented or renamed: the value is the frontend's own word, read off this machine. **Join on it together with
`declared_index`** — the firmware answer's cores carry both fields under the same names, so "the user picked this entry,
now show me its firmware" is one comparison of one pair. Each half does its own job. The identity names an **emulator,
not a row**, and several rows of one system can share it (EmuDeck's `Cemu (Native)` and `Cemu (Proton)` are both
`cemu`); `declared_index` names the row, the shipped position this answer's entries carry under that same name. The
label is not the join: an arrangement puts whatever reads well there, and two emulators can carry labels one word apart.
One neighbour not to confuse it with: the savestate answer's stated no carries `token`, atlas's own name for a carded
emulator (`CEMU`), where this field carries the frontend's spelling of the same emulator (`cemu` on EmuDeck) — one
emulator, two vocabularies, two field names. It is `null` where atlas could not identify an emulator from the command —
the shape it was written for is EmuDeck's `n3ds` rows, RetroArch launches naming a Windows `.dll`, where the only
`%EMULATOR_…%` token is `%EMULATOR_RETROARCH%`: the frontend's runner, never an emulator. Those rows carry
`retroarch-foreign-core` as their `kind`, and the two fields say different things about them — the kind says what the
command was read to be, the identity says atlas could name no emulator in it. **Never match on a `null` identity by
itself** — it would collapse EmuDeck's two `n3ds` rows into one — but the pair still joins them, because each keeps its
own `declared_index` in both answers. A `null` says atlas could not identify the emulator, never "this entry launches
nothing"; the entry itself is as real as any other. Whether atlas holds firmware or save knowledge for the emulator does
not enter into it — the identity is not gated on what atlas knows.

**`declared_index` is the shipped order; the list is in the effective one.** It is the entry's 0-based place in the
launch list ES-DE builds from the `<command>` elements of the layer that declared the system — the bundled
`es_systems.xml`, or the `custom_systems` overlay where that redefines the system — and a promotion never changes it. So
the entry with `declared_index` 0 is the frontend's _own_ default, and that is what to read when your client wants what
ES-DE would do with the user's choice set aside; `entries[0]` is the effective default and may be a promoted entry. The
pair is also the only way to tell the two selection cases apart, because `entries[0].selection` is set in both: an entry
promoted out of the middle carries a non-zero `declared_index`, while a user selecting the entry that was already first
carries `0`.

The positions are ES-DE's, not a count of the elements, because ES-DE does not keep every element
(`SystemData.cpp:1028-1071` @ v3.4.1, and the list it fills at `:1139`). Three rules, all decided by the label:

- A **duplicate label** is dropped and takes no position, so the next command is the frontend's next position.
- A `<command>` with **no `label` attribute**, once anything is kept, **ends the walk** — that element and every later
  one are gone. A first command with no label therefore caps the system at one entry whatever follows it.
- Everything else is kept **whatever its text is**. An **empty or whitespace-only** command is a launch command of `""`
  to ES-DE, which gives it a position and its own row in the alternative-emulator list; atlas states no entry for it,
  because it names nothing to launch. That is the one thing that gaps the numbering, and the only one.

Two consequences worth planning for. `declared_index` values in an answer are distinct and ascending in declared order,
but a gap is legal, so do not treat them as list indices. And **the lookup for `declared_index == 0` can come up empty**
— it does exactly when the layer's first kept command has no text — so a client whose default is the frontend's default
needs a branch for "the frontend's default launches nothing", not an assumed hit. A commented-out `<command>` is not an
element and takes no position, which is why RetroDECK's many commented-out standalone entries do not push the numbers
around. The field is `null` on a derived entry (below): no layer declared it, so there is no declared position to state.

An empty `entries` is six different facts, and the five `emulator-catalogue-*` codes are how you tell them apart —
**none of them present** means the catalogue was read and declares no emulator for that system, an answer about the
machine and one of the two you may act on as "nothing here":

| caveat code                        | what it means                                                                                                                                       | what to do                                                                               |
| ---------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| _(none of the five)_               | read, and the frontend knows no emulator for this system                                                                                            | trust it                                                                                 |
| `emulator-catalogue-unavailable`   | this arrangement ships no frontend catalogue at all — the entries beside it are **derived** (see below)                                             | use them; `emulator-list-derived` states their nature                                    |
| `emulator-catalogue-unestablished` | it may have one; atlas has not established where                                                                                                    | same — but do not report "no emulators"                                                  |
| `emulator-catalogue-unreadable`    | atlas could not read a catalogue here — missing, unreadable, or empty                                                                               | surface it; the machine may be broken                                                    |
| `emulator-catalogue-sealed`        | part of the catalogue is sealed away (EmuDeck's AppImage-embedded bundled layer could not be opened); only the on-disk layers answered              | use the entries you got; an empty list is "nothing readable declares this", never "none" |
| `emulator-catalogue-exclusive`     | the custom `es_systems.xml` declares itself the whole catalogue (`<loadExclusive/>`); the bundled layer is not loaded — by the frontend or by atlas | trust it like a read catalogue; an empty list is a real "none"                           |

`sealed` and `exclusive` are the two of the five that also accompany real entries, and they hedge in opposite
directions. On an EmuDeck machine with ES-DE, a system EmuDeck's own `custom_systems` overlay declares answers fully
(ES-DE's merge replaces a same-name bundled system entirely; an overlay declaration ES-DE skips replaces nothing: where
the bundled layer is read its declaration is the system, and while it is sealed the system is answered as one the
readable layers do not declare), and `sealed` says the frontend may declare more systems than the answer can list.
`exclusive` says the opposite: a document-level `<loadExclusive/>` in the custom `es_systems.xml` makes ES-DE skip the
bundled file wholesale, so the enumeration you got is the complete catalogue in force — on EmuDeck it replaces `sealed`,
because nothing sealed away applies.

`sealed` is also capability-dependent since the AppImage reader landed: atlas opens the AppImage's embedded
`es_systems.xml` itself (a pure-stdlib squashfs walk, `atlas.squashfs`) wherever the runtime has the image's codec —
`compression.zstd` arrives with Python 3.14, and `backports.zstd` (the same code, published for older interpreters) is
accepted equally. So is the module a host hands over with `atlas.register_zstd_provider`, which is what a host that
vendors the codec under its own packaging needs. A host application that carries the backport grants its 3.12 or 3.13
runtime the capability without atlas gaining a dependency — and the catalogue is then complete: nothing sealed, no list
derived, and an embedded system's `<platform>` tag reads live like any other. On 3.12 and 3.13 without a provider, and
wherever the image is missing, replaced or restructured, the sealed state stays exactly what it always was. The
capability is the _runtime's_, so the same machine can answer differently under two Pythons — both answers are honest,
and the caveat says which one you got.

Read the four codes, not the emptiness of `caveats`: a broken installation puts the health findings every answer carries
in front of any of these, so `if not answer.caveats:` is not the "read and declares nothing" test — a broken marker,
root or BIOS folder alone keeps it from firing. Filter to the codes (or ask `health()` separately, which is the same
question asked directly).

```python
refusals = {c.code for c in answer.caveats} & {
    "emulator-catalogue-unavailable", "emulator-catalogue-unestablished", "emulator-catalogue-unreadable",
    "emulator-catalogue-sealed",
}
if not answer.entries and not refusals:
    nothing_here(system)          # the frontend genuinely knows no emulator for it
```

**The derived enumeration (issue #133).** A machine with no readable catalogue still carries an answer: every installed
core declares what it is for in the `.info` beside it. On a bare RetroArch — and on EmuDeck for a system its readable
layers do not declare — `emulators_for` now answers with entries **derived** from those declarations, through the same
versioned systemname map (and the same selection) the firmware route has always used, so the two questions can never
derive different lists. Such an answer carries `emulator-list-derived`, and the code means three things at once: the
order claims no default (no catalogue, no user selection — there is no "entry that would run"), no entry carries a
launch command (`command` is empty — a catalogue declares those, and inventing one would be a guess), and a catalogue
could declare a different list. The entries are otherwise real: `core_so` names the core, `emulator` names it too (the
enumeration is where the entry came from, so the identity stands with no command to read it out of), the label is the
core's own `corename`, and the entry routes work — `entry.savefile_location(...)` answers, because a derived entry is a
core and the core question was always answerable there. `systems()` on these arrangements lists the systems the cores
file under, marked the same way. What stays unchanged: `launchable` (with no frontend there is no entry that decides
which core runs, issue #783), and a system the readable EmuDeck layers _do_ declare (the catalogue's own answer, never
overridden by a derivation). RetroDECK, and EmuDeck where ES-DE is on the disk, derive the entries of a system they name
by a cited pair the same way, since no ES-DE catalogue declares one (#784 D57): `emulators_for` lists them,
`launch_command` names the first and no command, and `launchable` stays `unknown` with `emulator-list-derived` beside
it. The catalogue's status (sealed, exclusive, unreadable) does not ride these answers, as it rides no firmware answer
for such a system; RetroDECK's `systems()` lists the catalogue's systems alone.

`unavailable` is a statement about the machine; `unestablished` and `sealed` are statements about atlas, and a client
that renders either as an absence is telling its user something nobody checked. `exclusive` is a statement about the
machine and deliberately **not** in the refusal set above: with it riding, an empty list is the frontend's real answer,
so the snippet's `nothing_here` branch is exactly where it should land. One more code can ride along without being a
refusal, and it is EmuDeck's: `frontend-marker-mismatch` (the disk and `settings.sh`'s `doInstallESDE` record disagree
about ES-DE being installed — the disk decided the answer).

The per-game step is ES-DE's, so it happens on the ES-DE-driven handles (RetroDECK, and EmuDeck where an ES-DE is
present), and it matches on the path: pass the ROM the way it lies under the system's ROM directory — which is exactly
`rom_location(system).dir`, the same directory the ROM question answers. Gamelist entries are relative to that directory
and are resolved against it, and a folder entry covers the files directly inside it. A path somewhere else — a copy, a
staging directory — matches no game, and the answer is then the per-system one. Two files of the same name at different
depths are two different games, and only the one the gamelist names carries the override.

That comparison is **lexical** — `.`, `..` and repeated slashes are folded, symlinks are not followed. RetroDECK's tree
uses symlinks liberally, so a ROM spelled through one (or through any other route to the same file) will not match its
per-game entry, and you get the per-system answer instead. Resolving links would cost a read per gamelist entry per
query, which is the one thing atlas's one-read-per-source rule exists to avoid; spelling the path the way
`rom_location(system).dir` gives it to you costs you nothing.

**If the anchor cannot be resolved, the per-game step is skipped and the answer says so.** The directory comes off the
frontend's own `ROMDirectory`, and that can refuse — see the ROM section below for the four codes. When one of them
appears on `emulators_for(system, content_path=…)` or on an entry's `savefile_location`, read it as "a per-game override
may apply here and atlas could not check": the entry order you got is the per-system one. It does not happen on a stock
installation — the distribution writes that setting in the same step that generates the ROM tree, so a machine with
system directories has the setting too.

The entry answers the save question itself, so the core never round-trips through your code:

```python
result = entry.savefile_location(content_path=rom_path)
if isinstance(result, atlas.Unresolved):
    # a typed domain outcome, not an exception — e.g. standalone emulators are not resolvable yet
    print(result.code)             # 'standalone-unsupported'
else:
    use(result.dir)
```

Always handle the `Unresolved` branch: standalone emulators (DuckStation, PCSX2-SA, …) are catalogued but outside the
resolver's coverage, and pretending otherwise is exactly what atlas refuses to do. The entry route refuses on one more
code than that — `core-not-installed`, when the catalogue names a libretro core this installation does not have — and an
entry of a shared answer on one more, `system-ambiguous`, where its candidates' entries answer differently; so match on
the code rather than assuming which refusal you got.

`standalone-unsupported` is one word on both routes: the placement route answers it as the `Unresolved` code above, and
the firmware route as a caveat on a core whose `declaration` is `"unsupported"`. Both say the same thing — the emulator
is installed, atlas has no source for its rules — which is a different axis from `arrangement-unverified`: that one says
a reading was never confirmed on a live machine, this one says there was no reading to confirm.

A carded standalone emulator answers instead of refusing: its `declaration` is `"packaged"`, and the entry carries real
requirements — Cemu's `keys.txt` is the first (the title/disc keys encrypted dumps need; `need` is `optional` because
decrypted content runs without it). Packaged means exactly what it says: the emulator ships no `.info`, so what it
expects is atlas's card, established from the emulator's source at the shipped release and stated as such by the
`firmware-packaged-declaration` caveat on the entry — never dressed up as a machine read. Everything about _this_
machine stays live: the destination is the emulator's own probe path resolved against this arrangement's trees (through
symlinks, like every requirement path), `found` is what actually sits there, and the card is judged — `requirements_met`
answers over it the way it answers over a `.info`. On Cemu's key file `checked` stays `"unknown"` on a present file,
because no packaged identity can exist for a user-supplied key file; only DuckStation's search reads bytes, and it is
the card that carries an identity. Such a requirement carries `core_so: null` and `system_source: "card"`, and its
`path` may lie outside the firmware root — the emulator's own tree is the door that matters.

A card states its probes one of three ways, and melonDS is the second: **the paths are configuration values**, not fixed
names under a tree. Its card names the keys (`[DS] BIOS9Path`, `[DSi] NANDPath`, …) and the resolver reads each value
the way `OpenLocalFile` reads it — absolute as spelled, anything else below the melonDS config directory. Which keys are
probed at all is read live too, because the emulator decides it live: `verifySetup` asks two switches, so DSi mode adds
the DSi BIOS pair and the NAND, and with `Emu.ExternalBIOSEnable` **off** — melonDS's compiled default — DS games boot
on the emulator's built-in replacement and nothing external is probed:

```python
answer = inst.firmware_for_system("nds")
core = answer.cores[0]                    # 'melonDS (Standalone)'
core.declaration                           # 'packaged'
[r.file_name for r in core.requirements]   # [] with the switch off — the true answer, not an unread one
[c.code for c in core.caveats]             # [..., 'firmware-builtin-replacement']
```

That empty list is a statement, and `firmware-builtin-replacement` is what keeps it from reading as "nothing is
configurable": its data names the switch (`Emu.ExternalBIOSEnable`) whose flip creates the requirements, and the console
type as read. The two arrangements land on opposite sides of it — one switches external BIOS on and points the paths at
its BIOS directory, the other writes all seven paths and leaves the switch off, so they are parked behind something that
is not reading them. A probed key whose value names no file (unset, or ending in a directory step) is refused by name
with `firmware-path-names-no-file` rather than answered with the config directory dressed up as a BIOS file, and the
other keys of the same probe set still answer — so a caller sees exactly which one is unconfigured. When the governing
configuration exists and cannot be read, the entry's `declaration` is `"unreadable"` with `emulator-config-unreadable`:
which files this launch would probe is unknown, which is not "needs nothing".

**PCSX2 takes two settings to name one file**, and the pair is worth knowing about: `[Folders] Bios` gives the directory
and `[Filenames] BIOS` the image inside it, chosen by the user in the emulator. A fresh install has the directory set
and the name empty, and then no game boots at all — so an empty name is stated with `firmware-path-names-no-file` whose
data carries the `dir` a BIOS belongs in. That is a different answer from a _chosen_ image that is not there, which is a
required requirement reported `found: "missing"`, and a client would act differently on the two: one says "pick one",
the other says "fetch this one".

The two settings are **not** symmetric, and the asymmetry is upstream's. `[Folders] Bios` is a directory: an absolute
value there wins outright. `[Filenames] BIOS` is a name: `FullpathToBios` joins it onto that directory with the same
`Path::Combine` the memory-card answer uses, so an absolute value there is joined **below** the BIOS directory rather
than opened where it points — the leading separator is swallowed. So in one file, one absolute value is a path and the
other is not, and atlas composes each the way the emulator does.

**xemu shows which files a card deliberately leaves out.** Five paths sit in its machine settings and only three are
firmware: the boot ROM, the flash image and the hard disk, the three xemu's own documentation calls necessary to run it
at all. Only one of them actually holds the launch — a flash image the emulator cannot open — while a missing boot ROM
or hard disk is reported without holding it, which is why `need: "required"` is joined by prose that says what each
absence costs. The EEPROM does not appear in the firmware answer at all, because the emulator generates one where none
exists and it is the console's own settings — the save answer already names it as a settings group, and stating it twice
would file save data under firmware. The disc path does not appear either: it is content. The hard disk _is_ in both
answers on purpose: xemu asks for one, and every save lives inside it, so each answer names it and says which aspect it
means. One more shape can appear here: a _relative_ value in those settings is opened by the xemu process from wherever
it was started, so it has no destination this answer could state — the file drops out of `requirements` and rides the
`firmware-path-launch-dependent` caveat instead, whose data carries the key, the value as written, and the
`<cwd>`-templated path a launcher's working directory completes. Asked with `cwd=`, the value is completed below that
folder and the file is an ordinary requirement, observed like any other.

**DuckStation names no file at all**, which is the third way a card can state its probes and the one that changes what
`verify` means. `[BIOS] SearchDirectory` names a directory, three per-region keys may name an image inside it, and where
they are empty — the state both arrangements ship — the emulator keeps every file of an accepted size and works out what
it is by hashing it against a table compiled into its binary. That is how it behaves as shipped, and the word its entry
carries is `locating: "by-name-then-content"` all the same: the three region keys are read **first**, and it is only
because they ship empty that the search is what answers. The word describes the emulator's **code**, not the arrangement
that happens to leave the keys blank — fill one in and the named half answers. See
[How the emulator finds it](#how-the-emulator-finds-it--locating). The same search now answers for a libretro core too:
SwanStation is a fork of this emulator and reads a directory the same way, against its own older table and over the
first 512 KiB of each candidate, so one piece of machinery serves both and what differs between them rides on the table.
Atlas carries both tables, so the answer can name the image; what it will not do is claim one without reading the bytes:

```python
answer = inst.firmware_for_system("psx")             # no verify: presence is not the question here
core = answer.cores[0]                                # 'DuckStation (Legacy) (Standalone)'
[r.file_name for r in core.requirements]              # [] — nothing was hashed, so nothing is claimed
[c.code for c in core.caveats]                        # [..., 'firmware-search-unverified']

answer = inst.firmware_for_system("psx", verify=True)
core = answer.cores[0]
[r.file_name for r in core.requirements]              # ['scph5500.bin'] — the image this launch would boot
[c.code for c in core.caveats]                        # [..., 'firmware-image-identified', 'firmware-image-ambiguous']
```

Read those three codes as one sentence about content. `firmware-search-unverified` carries the directory, the count of
files whose size the emulator accepts, and the `regions` the unanswered search speaks for. That count is a count by size
alone: the filter reads the stat and nothing else, and the PlayStation's accepted size is not its alone — `sizes.ps1` in
`atlas/data/duckstation_bios.json` is 512 KiB, which is also the size `atlas/data/firmware_hashes.json` records for the
Saturn's `sega_101.bin` — so a Saturn dump left in that directory is kept and counted with the rest, which is why the
size test cannot be the answer. The vector `retrodeck-duckstation-searches-a-directory-and-recognises-the-image` holds
one: `mpr-17933.bin` passes the filter and comes back `unrecognised`. `firmware-image-identified` names what the picked
file _is_ in the emulator's own words (`SCPH-5500 (v3.0 09-09-96 J)`) and the region it belongs to. And
`firmware-image-ambiguous` is the honest limit: where several images rank alike, the emulator keeps whichever one the
directory hands it last, and no read reproduces that order — so the file named is one of the tied images, and which of
them boots is not established. Among the caveat's data are `tied`, how many ranked alike, and `chosen`, the file the
requirement named; the vector `duckstation-two-images-that-rank-alike-leave-the-pick-to-the-directory` holds the case.
An image the table does not know is not a fault either: DuckStation boots it with a warning, so it is stated as the pick
with `firmware-content-unidentified` beside it.

**One more code names every file the search kept**, so a client showing the directory can say which file is which.
`firmware-search-candidates` rides beside the pick under `verify` and carries `dir`, `token` and three objects keyed by
path. `readings` holds every kept file: `identified` where a row of the emulator's own table holds those bytes,
`unrecognised` where the bytes came back and no row holds them, `unreadable` where they did not come back at all.
`images` and `image_regions` hold only the files a row names, so a path missing from them is the table holding no row —
there is no placeholder to mistake for a name, and a client reads each fact by the path it is about rather than by
counting along a list. Read two paths mapped to one `images` value as **one image the directory holds twice**, not as
two images: the emulator recognises a BIOS by hashing it, so one dump saved under a second name is the same row reached
twice, which is what makes "which of these may I delete" answerable. Without `verify` nothing was hashed, so the code is
absent and `firmware-search-unverified` carries the count instead.

**The requirement carries that reading, not just the caveat.** The pick is made by hashing, so where the table knows the
bytes the requirement answers `checked: "verified"` with an `identity` built from the row — `md5` as the table pins it,
`size` the accepted size the file was read at, `sha1` `null` because this table pins none, `known_as` empty because this
emulator names no BIOS file — and `requirements_met` is `True`. Where the table does not know them it answers
`checked: "unrecognised"` with no identity and `satisfied: None`, and the verdict stays unsaid: the emulator boots such
an image, so the reading is neither a proof nor a refutation. An ambiguous pick is still `verified`, and reading why is
worth a moment: a known image never ranks with an unknown one, so the files in a tie are known together — what the tie
leaves open is _which_ image boots, never whether one is there.

The search states no requirement at all where it never got to a file — no `verify`, or a directory nothing was kept from
(no file of an accepted size, or a listing that could not be read) — and an empty packaged list is `None`, with **one
exception: a search that ran to the end and kept nothing**. With every region key empty, an empty directory, nothing at
the `SearchDirectory` path and a file in its place are each a listing with no file of an accepted size in it;
DuckStation's search returns nothing there and the boot stops. So the entry takes its system from the card:
`system_firmware` is `cannot-run-without-firmware`, `system_firmware_met` is `False`, and `requirements_met` is `False`
through it, while `requirements` stays empty — no setting names a file, and a directory is not a file's destination —
and `firmware-path-names-no-file` carries the directory, with the `system-firmware-world-knowledge` mark beside it. The
size stat settles that, so it holds with and without `verify`. It holds only where the DataRoot is established: with no
`settings.ini` on either candidate and a launch that does not pin XDG, the search directory is one of two candidates
(`core-mode-unestablished`), so an empty one demonstrates nothing and the answer stays `None`. A listing that could not
be read stays `None` too, and so does a directory of images the table does not know: DuckStation boots one of those with
a warning, so it is no absence. A red light over this emulator therefore comes from that empty search or from a region
key naming an image that is not there, and a stat settles both without hashing. Where the search did reach a file whose
bytes would not come back, it names that file with `checked: "unread"` and the read failure beside it, the same answer a
region key naming that file would give.

**When a region key names an image, the answer becomes alternatives.** One launch reads exactly one of `PathNTSCU`,
`PathNTSCJ` and `PathPAL` — `GetBIOSImage` switches on the console region, which under the shipped Auto setting is the
running disc's own — so a named image and the search's find for the remaining regions are never two files one launch
needs. The keys hold names rather than paths, with the same asymmetry PCSX2's pair above has: `GetBIOSImage` joins the
value onto `[BIOS] SearchDirectory` with the same `Path::Combine`, so an absolute value there is joined **below** the
search directory rather than opened where it points — the leading separator is swallowed — while an absolute
`SearchDirectory` itself wins outright. The entry then answers a single `FirmwareAlternatives` group: the named image as
the option of its one region, the search's find (or its degradation caveats) covering the regions left over, every
option carrying its `regions` as data. Pick the option whose `regions` contain your disc's region; a region no option
lists has nothing stated for it and the caveats say why. Only the everything-searched state — every key empty, which is
what both arrangements ship — stays a plain, unconditional requirement.

A named option is read for content exactly as a found one is **when you pass `verify`**, and that is upstream's doing
rather than a choice: the value is combined with the search directory and handed to the same loader the search calls per
candidate, and the size gate, the whole-file hash and the table lookup all sit inside it. So under `verify` a named
image the table knows carries `verified` with its identity, one no row holds carries `"unrecognised"`, and where a key
names the very file the search would also pick, the two options the group carries for that one path say the same thing
about its bytes. Without `verify` nothing is hashed on either side, and the two routes differ in shape rather than in
what they claim: the named option answers `"unknown"` with `satisfied: true`, which says only that a file is in place
under the name the setting spells, while the search states no requirement at all and says so in
`firmware-search-unverified`.

One state reads differently and it is the one to act on: a named file whose size is none of the three the emulator
accepts is one it refuses to load at all, so that launch boots nothing. The option answers `checked: "refused"` with
`satisfied: false` and no identity, and `firmware-image-refused` beside it carries the size read and the three accepted
(`path`, `token`, `size`, `accepted`) so the sentence you show says why. That verdict needs no `verify`: the gate is a
stat, not a read, and `refused` is the one `checked` value that by itself fails a present file without one. The search
never reaches it, because it keeps only files of an accepted size in the first place.

Those same three keys are the second family DuckStation's **per-game layer** reaches, so this answer carries the layer
statement described under the standalone save section — same codes, same gate, its own keys. They travel a different
door from the memory-card ones: `GetBIOSImage` reads them through `Host::GetStringSettingValue`, which reads the layered
interface, unlike the `Host::GetBase*SettingValue` family beside it. The asymmetry repeats here and is worth reading the
same way: a per-game file can name a **different image inside** the search directory, and `[BIOS] SearchDirectory`
itself cannot move, because it comes through `EmuFolders::LoadConfig` on the base layer. So a game that carries its own
ini can turn the everything-searched state above into a named image for its region, and nothing about the directory
changes.

### Does it start, and with what? — `availability`, `launcher`, `core_path`

Every catalogue entry also says whether the frontend's own lookup finds what it launches, and where (issue #84). This is
ES-DE's lookup — the find rules in `es_find_rules.xml`, evaluated the way `FileData::findEmulator` evaluates them for
the launcher and `launchGame`'s core lookup for a libretro entry's core — and **not a promise that the program runs**: a
launcher can be found and still crash, miss its firmware or refuse the file.

```python
entry.availability   # 'startable' | 'not-installed' | 'unestablished' — atlas.AVAILABILITIES
entry.launcher       # what ES-DE would run for the emulator token, and where — None unless startable
entry.core_path      # the core file ES-DE's core lookup finds, on a startable libretro entry — None otherwise
```

| `availability`  | what it means                                                                                                                                                                | its reason caveat                                                                          |
| --------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------ |
| `startable`     | the launcher is found, and for a libretro entry its core too                                                                                                                 | none                                                                                       |
| `not-installed` | rules exist and nothing they name is there, the program a command without an emulator token names is found nowhere or its launcher script is missing, or the core is missing | `emulator-not-found`, `program-not-found`, `launcher-script-missing`, `core-not-installed` |
| `unestablished` | atlas cannot tell — no rules, an unread rules file, a path it cannot see, an unevaluated case                                                                                | one of the five below                                                                      |

Every value other than `startable` comes with **exactly one** reason caveat on the entry, and the entry's caveats list
the catalogue's own first and the launch answer's last. Read any value you do not know as `unestablished`: a later
release adds words (`needs-setup` is the next one), and that reading stays correct.

| reason code                     | verdict         | `data`                                                                                                  | what to do                                                                                                                                                                                                                                                                                                                                                                                                            |
| ------------------------------- | --------------- | ------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `emulator-not-found`            | `not-installed` | `emulator_token`, `searched` (the rule entries as written, in order)                                    | say the emulator is not installed; `searched` is where the frontend looked                                                                                                                                                                                                                                                                                                                                            |
| `program-not-found`             | `not-installed` | `program` (the command's first word as written), `searched` (the directories it was tried in, in order) | a command without an emulator token names a program the frontend finds neither as a file nor on its `PATH`; `PLACEHOLDER`, the catalogues' word for a system with no Linux emulator, answers this way, and `program` is how a client recognises it                                                                                                                                                                    |
| `launcher-script-missing`       | `not-installed` | `path` (the script as the command writes it)                                                            | an EmuDeck `/bin/bash <script>` row whose script is not there — no file, a dead link or a directory; bash is found, the launch fails at the script                                                                                                                                                                                                                                                                    |
| `core-not-installed`            | `not-installed` | `core_so`, `searched` (the corepath entries as written, in order)                                       | say the core is missing — the same code the placement routes use                                                                                                                                                                                                                                                                                                                                                      |
| `emulator-rules-missing`        | `unestablished` | `emulator_token`                                                                                        | the frontend itself refuses ("missing find rules"); where it would look is written nowhere                                                                                                                                                                                                                                                                                                                            |
| `core-rules-missing`            | `unestablished` | `core_token` (the `%CORE_X%` token, `RETROARCH`)                                                        | the same for the core: no layer defines the core, or the one that does gives it no corepath entries                                                                                                                                                                                                                                                                                                                   |
| `find-rules-unreadable`         | `unestablished` | `layer`: `bundled`                                                                                      | the bundled rules — the shipped file, or the `resources/` copy that stands in for it — could not be read or parsed, so what the frontend searches is unknown                                                                                                                                                                                                                                                          |
| `launch-path-unestablished`     | `unestablished` | `path`                                                                                                  | the lookup reached a path atlas cannot see the way the frontend sees it, so the entries after it cannot decide either                                                                                                                                                                                                                                                                                                 |
| `launch-resolution-unsupported` | `unestablished` | `installation` (the kind), or `{}` for one command's shape                                              | not evaluated in this release: bare RetroArch and derived entries (`installation`); and (`{}`) a command using `%EMUPATH%`, one with no `%EMULATOR_X%` token that carries a `%PRECOMMAND_X%`, a libretro command naming its core by path, a `%CORE_X%` with no end, and a row handing RetroArch a core file of another host; on the answer itself (`{}`), a system whose commands are all blank, which lists no entry |

Two keys name what the frontend looked for, each in the spelling the command carries: `emulator_token` is the `X` of
`%EMULATOR_X%` (the name `es_find_rules.xml` keys its `<emulator>` by, `RYUBING`), and `core_token` the `X` of
`%CORE_X%` (its `<core>`, `RETROARCH`). A command with a `%PRECOMMAND_X%` searches for that first, over the same rules,
and where it is the pre-command that is missing, `emulator_token` names the pre-command (`WINE`, say), not the entry's
emulator. Neither key is a card's `token` — the frontend's word, not atlas's — so join them to nothing but the find
rules and the command.

Five caveats are **notes**, never reasons:

- `find-rules-unreadable` with `layer: custom`, beside any verdict — the user's `custom_systems/es_find_rules.xml`
  exists and does not parse. ES-DE skips such a file and reads the bundled one, and so does the verdict beside it.
- `launch-path-assumed`, beside any verdict of an entry whose search went through the `PATH` or the working directory
  atlas assumes for the frontend. Through the `PATH`: every entry whose emulator has `systempath` rules, since those are
  tried first — a hit there, a `staticpath` hit after them, a miss of every rule, a missing core after a hit — and every
  command without an emulator token whose first word was not found as a file and was then searched on the `PATH`.
  Through the working directory: every command without an emulator token whose first word has no leading `/`, found
  there or not. A search that stopped before it reached either carries none. `search_path` lists the `PATH` directories
  in order, and `working_directory` the directory assumed. A frontend on the host takes both from whatever started it,
  which no file on the machine states, so atlas searched ones it assumed; a frontend started with others may find
  another program, or none. EmuDeck's entries carry it.
- `find-rules-rewritten-at-start`, beside any verdict — EmuDeck's launcher rewrites the custom find rules before every
  ES-DE start, and the next start would write `entry` as the rule for `emulator_token` (`DOLPHIN`, `CEMU`, `RYUJINX`),
  which the file does not carry yet. The verdict is the file as it stands on disk; the note says what the next start
  makes of it.
- `command-rewritten-at-start`, beside any verdict of an EmuDeck launcher-script row — the custom `es_systems.xml`
  carries EmuDeck's template path `/run/media/mmcblk0p1/Emulation`, and EmuDeck's launcher replaces it with the
  `emulationPath` setting across that file before every ES-DE start. `path` is the script as the file names it and
  `rewritten` the path the next start writes; the verdict is the file as it stands.
- `run-game-differs`, beside `startable` only — RetroDECK's own direct start, `run_game.sh`, would run something else
  (`run_game_path`), or nothing (`""`). It reads only the shipped rules, never expands `~` and takes no `|` entry. The
  verdict stays ES-DE's; the note is for a client that starts games through `run_game.sh` today.

**`launcher`** carries what ES-DE would substitute for the `%EMULATOR_X%` token — or, for a command without one, the
program its first word names — in the frontend's own spelling:

| key                   | carries                                                                                                                                                           |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `path`                | the file the rule found — for RetroDECK a path **inside its sandbox**, such as `/app/retrodeck/components/…`; what ES-DE runs unless `replacement_command` is set |
| `replacement_command` | for a rule entry with a `\|`, the command after it as written, which ES-DE runs instead; otherwise `null`                                                         |
| `app_id`              | the sandbox `path` is valid in — `net.retrodeck.retrodeck`; `null` for a frontend on the host                                                                     |
| `rule`                | `systempath` (found on the frontend's `PATH`), `staticpath` (a path), or `command` (no rule: the command's own first word) — `atlas.LAUNCH_RULES`                 |
| `entry`               | the rule entry that matched, as written, before `~`, `%ESPATH%` or a wildcard was expanded; for `command`, the command's first word as written                    |

A path is valid only where `app_id` says: where `replacement_command` is `null`, a RetroDECK launcher starts with
`flatpak run --command=<path> <app_id>`, never from the host; where it is set, that command is what ES-DE runs and
`path` only selected it. What the launcher reads from RetroDECK's own start — a variable such as `rd_shared_libs`, which
`flatpak run --command` does not set — is part of the launch command answer (`distribution_environment`,
[below](#what-would-the-frontend-run--launch_command)), not of this one. `~` in a rule is ES-DE's home, which RetroDECK
sets with `--home "${XDG_CONFIG_HOME}"` — the app's config directory, not the user's — so an AppImage in the user's own
`~/Applications` is not one RetroDECK's frontend finds. For a libretro entry the launcher is RetroArch, the runner, and
**`core_path`** names the core file `launchGame`'s core lookup finds in the `corepath` directories, in the same spelling
(`/var/config/retroarch/cores/<core>.so` for RetroDECK).

**On EmuDeck** the frontend is upstream ES-DE as an AppImage, running on the host: `app_id` is `null` and `path` is the
host's own, and `~` is the user's home, because EmuDeck starts ES-DE with no `--home`. Its find rules come in three
layers — the custom `~/ES-DE/custom_systems/es_find_rules.xml`, the bundled file inside the AppImage, and
`~/ES-DE/resources/systems/linux/es_find_rules.xml`, which replaces the bundled file where it exists. Reading the
AppImage needs a zstd provider (see "The zstd codec under a host's own packaging" above); without one only the names the
custom file defines are answered, and every other entry is `unestablished` with `find-rules-unreadable` naming the
bundled layer. The `systempath` rules are searched over the `PATH` EmuDeck's launcher hands ES-DE as atlas assembles it
from the scripts that build it (`atlas/data/frontend_path.json`), which is what `launch-path-assumed` says, beside the
working directory below. A rule under `%ESPATH%` points inside the AppImage's own mount, which atlas does not open, so
it answers `launch-path-unestablished` with the path as the rule writes it.

**A command without an emulator token** goes through ES-DE's second method on both frontends: its first word — up to a
space, or between quotes — is the program, tested as a file and otherwise searched on the frontend's `PATH`
(`FileData.cpp:2595-2649` at v3.4.1). A hit is `startable` with `rule: command`; a miss everywhere is
`program-not-found`. A word without a leading `/` is tested in the frontend's working directory first. EmuDeck's
launcher starts ES-DE from its backend checkout, `~/.config/EmuDeck/backend`, so atlas assumes that directory the way it
assumes the `PATH`, lists it first in `searched`, and states `launch-path-assumed` wherever it was tried. RetroDECK's
working directory is whatever Steam or the desktop started the Flatpak in, written nowhere, so there such a word answers
`launch-path-unestablished` — RetroDECK's deployed catalogue holds no command without a token in force (its
`PLACEHOLDER` systems are commented out). EmuDeck's own catalogue writes its launcher-script rows as
`/bin/bash <script> …`: where the second method finds `/bin/bash`, the launch turns on bash opening the script, so the
row is checked for a regular file at the script's path, links followed — `launcher-script-missing` where there is none,
`launch-path-unestablished` where atlas cannot tell or the word is not one path to the shell (a quote, a `$`, a glob or
an operator in it).

From the vectors (`launch.json`), a component found, then an emulator that is not there (other fields elided):

```json
{
  "label": "Dolphin (Standalone)",
  "kind": "standalone",
  "emulator": "DOLPHIN",
  "availability": "startable",
  "launcher": {
    "path": "/app/retrodeck/components/dolphin/component_launcher.sh",
    "replacement_command": null,
    "app_id": "net.retrodeck.retrodeck",
    "rule": "staticpath",
    "entry": "/app/retrodeck/components/dolphin/component_launcher.sh"
  },
  "core_path": null,
  "caveats": []
}
```

```json
{
  "label": "Ryubing (Standalone)",
  "kind": "standalone",
  "emulator": "RYUBING",
  "availability": "not-installed",
  "launcher": null,
  "core_path": null,
  "caveats": [
    {
      "code": "emulator-not-found",
      "data": {
        "emulator_token": "RYUBING",
        "searched": ["ryubing", "/var/data/retrodeck/external_components/ryubing/Ryujinx.sh"]
      }
    }
  ]
}
```

The launchability answer's `entry` is the same entry and carries the same three fields.

## Where do this system's ROMs live? (and what launches them)

The same catalogue declares, per system, the directory its ROMs sit in and the file extensions the frontend will launch.
Both are read off the machine:

```python
placement = inst.rom_location("n64")
placement.dir            # '/run/media/deck/Emulation/retrodeck/roms/n64'  — or None, see below
placement.physical_dir   # None normally; the backing directory when `dir` goes through symlinks
placement.extensions     # ('.n64', '.N64', '.z64', '.Z64', '.zip', '.ZIP')
placement.caveats
```

`dir` and `physical_dir` are the same pair a save placement answers with, and they mean the same thing here: where a
distribution wires a tree into place with a symlink, the frontend-side path and the physical path are both true and
answer different questions. Write through `dir` unless you specifically need the backing location.

**`dir` is also the anchor** the per-game emulator override matches against, because it is the directory ES-DE launches
from — so a ROM named the way it lies under `rom_location(system).dir` is a ROM the catalogue question can place
per-game.

Need the ROM **root** rather than one system's directory? That is `roms_dir()` on the RetroDECK and EmuDeck handles: the
value the frontend substitutes for `%ROMPATH%`, with no `<path>` applied. The per-system directory is usually that root
plus the system name and not reliably so — the catalogue declares the `<path>`, and a custom system may declare anything
— which is why they are two questions and only `rom_location` answers the second. `roms_dir()` returns `None` where the
resolution refuses, for those of the reasons below that belong to the root — on EmuDeck that includes an arrangement
running no ES-DE atlas can find; it cannot carry which, so ask `rom_location(system)` or
[`roots()`](#where-each-root-folder-came-from--roots) when you need that.

A system's directory carries no provenance of its own: it is the ROM root plus the `<path>` the catalogue declares, so
the ROM root's provenance in `roots()` is its provenance — a `dir` under a `frontend-default` root is under a folder
nobody configured.

**Do not recompute either of these from a table of your own.** The directory is the catalogue's `<path>` with ES-DE's
`%ROMPATH%` substituted from the setting ES-DE substitutes it from, so it follows a user who moved their library; a map
in your code does not, and it is wrong silently. The extensions are the declaration verbatim — both cases where the file
lists both cases — because which of them to act on is the frontend's business and not something atlas filters for you.

**`dir` is `None` whenever atlas resolved no directory, and the caveat says which of seven reasons.** Four are the ones
the catalogue question already has — the arrangement ships no catalogue (`emulator-catalogue-unavailable`), atlas has
not established where it keeps one (`emulator-catalogue-unestablished`), it could not be read
(`emulator-catalogue-unreadable`), or the readable layers declare nothing for this system while the rest is sealed away
(`emulator-catalogue-sealed`). Three belong to this question, and they split along the line that decides what you can do
about them — the first two are facts about the machine, the last a statement about atlas:

| caveat                         | what it means                                                                         |
| ------------------------------ | ------------------------------------------------------------------------------------- |
| `rom-path-undeclared`          | the catalogue was read and declares no such system, or declares it without a `<path>` |
| `rom-path-unresolved`          | the frontend's ROM-directory setting holds something that is not an absolute path     |
| `frontend-settings-unreadable` | the file that setting lives in is there and atlas could not read it                   |

**An unset ROM-directory setting is not one of those cases** — it resolves. The frontend has a documented home-relative
default, and on both arrangements its home is knowable rather than guessable: on RetroDECK the launcher hands ES-DE an
explicit `--home` pointing at the app's own config tree, which is the same tree the setting was read from; on EmuDeck it
hands none, so the home is the user's own and the default is `~/ROMs`. So `dir` comes back as that home's `ROMs`
directory, and the answer is a reading rather than an assumption. Resolving is not asserting the directory exists —
nothing stats it, and an absent one is the ordinary missing-directory state.

Neither home moves out from under that reading. RetroDECK's is pinned by Flatpak itself — the `XDG_*_HOME` variables are
force-set to the per-app directories after every override file has been applied — so nothing an override says can move
the tree, and the answers resolve against the config home atlas read. EmuDeck's ES-DE is an AppImage, which looks for a
`portable.txt` inside the image's own mount, never in the folder the image sits in, so a `portable.txt` beside it moves
nothing and atlas states nothing about one.

A settings file that is **missing** is the unset case, and one that is **there and unreadable** is not: the frontend
reads that file without trouble, so whatever it says is the configuration in force, and answering the default would name
a directory belonging to a configuration nobody established. That is what `frontend-settings-unreadable` says, and it
carries the read status in `data["status"]` (`unreadable`, `invalid-text`, or `unparseable`).

Never read `None` as "look in the default place" — where there is a default worth standing behind, atlas has already
applied it. `rom-path-unresolved` carries the declared path in `data["declared"]`, so a client that knows its own setup
can finish the substitution atlas refused to guess at.

Extensions survive an unresolved directory: which files launch is declared in the same element and does not depend on
where they sit.

**Treat the extension list as declared text, not as a clean vocabulary.** atlas passes the tokens through exactly as the
catalogue writes them, and real catalogues contain mistakes: the shipped build this was measured against declares one
system's list with a token whose leading dot is simply missing, and another system's with the same token twice. So do
not assume every token starts with `.`, and do not assume the list is a set. Normalize into whatever shape your own
matching needs — but do it on your side, on a copy. atlas will not clean the list, because a cleaned list is a claim
about what the frontend launches, and the frontend launches what its own typo says: a dot-less token matches nothing
there either, and inventing the dot would make atlas's answer disagree with the machine.

### Every system at once — `rom_locations()`

A client that needs the ROM folder of every system — to refuse a place for its own folder that lies inside one, say —
asks once instead of looping over `systems()`:

```python
answer = inst.rom_locations()
for entry in answer.placements:   # one per system, in the order systems() lists them
    entry.system                  # ('esde', 'n64')
    entry.placement               # exactly what rom_location(('esde', 'n64')) answers, caveats included
answer.caveats                    # the systems answer's caveats, once for the whole answer
```

Each entry is the per-system answer, so everything above holds for it unchanged — including a `None` directory and the
caveat saying which of the seven reasons. What the answer adds is the systems answer's statement about the installation
as a whole: its `caveats` are what `systems()` states, so an empty `placements` says which empty it is, exactly as an
empty `systems()` does. One question reads and parses the catalogue and the frontend's settings once for every system,
where the loop would read them once per system.

## Is this file launchable here?

A client that has a path and a system needs to know whether the emulator that would run starts it — and when the answer
is no, **which kind of no** (issues #36, #776). The question is the emulator's, never whether ES-DE's scan would list
the path: a client that starts a game with the resolver's command and the file's real path does not go through ES-DE's
scan at all. ES-DE decides which entry runs; that entry is judged on what it is handed:

```python
answer = inst.launchable("dreamcast", "/run/media/deck/roms/dreamcast/Game (Track 1).bin")
answer.verdict       # 'launchable' | 'entry-not-accepted' | 'unestablished' | 'needs-installation' | 'unknown'
answer.extension     # '.bin' — the token ES-DE derives (name from the last dot, case preserved)
answer.accepted      # ('.chd', '.cue', '.gdi') — the system's declared list, verbatim
answer.entry         # the entry that would run — on the three verdicts about it, with its launch answer
answer.alternatives  # entry labels established to take the path — on 'entry-not-accepted' alone
answer.installers    # the emulators that install the file — on 'needs-installation' alone, None on every other
answer.boots         # what the judged entry boots — where its emulator's own boot was read
answer.opens         # the files the judged entry's emulator opens through it — where that emulator's open was read
```

`entry` carries the catalogue entry's [launch answer](#does-it-start-and-with-what--availability-launcher-core_path)
too: whether the frontend finds what it launches is a different question from whether it takes this file, and both are
answered.

`label` names the entry to judge, for a client that starts the game through an entry of its own choice rather than the
one the frontend would pick:

```python
answer = inst.launchable("n3ds", "/roms/n3ds/Game.zip", label="Citra")
```

The entry is chosen exactly as [`launch_command`](#what-would-the-frontend-run--launch_command) chooses it, and the
verdict, `entry` and `alternatives` are then about the named entry — `alternatives` names the other entries established
to take the file, the one the frontend would pick included. On a system ES-DE loads, a label the system's entries do not
carry is refused as `launch_command` refuses it: verdict `unknown` with `launch-command-label-unknown`, whatever the
file, since a verdict about another entry would answer a question nobody asked. A bare RetroArch, which has no
catalogue, and a sealed EmuDeck asked about a system only its installed cores declare answer `unknown` with or without a
label, and refuse a label their core-derived entries do not carry the same way. Without `label` the entry that would run
is judged.

The five verdicts never collapse:

- **`launchable`** — the entry's reading takes the path; `entry` is the emulator that would run, resolved through the
  same selection hierarchy `emulators_for` applies (per-game override first), and judged the way that emulator judges
  what it is handed (see below).
- **`entry-not-accepted`** — the entry that would run is **established** not to start the path. `entry` names the
  refusing entry — it _is_ the finding — and `alternatives` the declared entries established to take it; the remedies
  are that verdict's own: unpack, pick another file, or select one of them.
- **`unestablished`** — the entry's reading ended without a take or a refusal: an emulator whose loader atlas has not
  read (a standalone without a card), a card whose builds disagree, a boot or an open that stops short, a directory a
  core opens through its own loader, a file the libretro core does not claim — not an archive, which RetroArch opens and
  searches, so it stays `launchable` with `archive-contents-unread` (D11 of issue #776). The riding caveats say which,
  and what the reading did establish — `boots`, `opens` — stays on the answer.
- **`needs-installation`** — the format is real content for the platform and an installation step has to run before
  anything launches: recorded world knowledge with its citation in the sources (`atlas/data/launch_formats.json` — a PSN
  `.pkg` is the case that founded it). It is answered before any entry is asked, whatever the accept-list says, because
  "find another file" is the wrong advice for a digital-only title whose only form is the package. `installers` names
  who installs it (see below).
- **`unknown`** — the system is not one this catalogue declares or runs (no `<extension>` or no `<command>`, which ES-DE
  skips), the catalogue could not be read, (EmuDeck) the layer that might declare it is sealed inside the AppImage, or a
  `label` names no entry of the system. A statement about the look, never about the path — the riding caveats say which,
  and a client that treated it as a 'no' would be told something nobody checked.

**How the frontend expects it named — `frontend-name-unscanned`.** A client that links its library into the frontend's
names its links by ES-DE's scan rules, so they are stated as data beside the verdict, never as the verdict. ES-DE lists
a file whose name's token from its **last** dot, case preserved, is **exactly** one of the system's declared tokens —
which is why catalogues list `.z64` and `.Z64` separately — and a directory whose name ends in such a token other than
`.`, which it then takes as one game launched through the file of its own name inside it, where one is; a name without a
dot yields `"."`, ES-DE's own sentinel. Where the scan would not list the path under its name, the caveat says so:

```python
caveat.data["kind"]       # 'file' | 'directory' — what ES-DE's scan meets at the path
caveat.data["extension"]  # the token it derives, e.g. '.CHD', or '.' for a directory without a dot
caveat.data["names"]      # every token that would make it list the path, in the accept-list's order
caveat.data["reason"]     # 'token-not-listed' | 'directory-without-token'
```

A `.CHD` file on a `.chd`-only list is the emulator's to judge — RetroArch folds case against the core's claims — and
the caveat names `.chd` among the tokens the frontend would scan it under. A PS3 game folder kept under its library name
boots by what it holds, and the caveat names the `.ps3` suffix among the rest. The caveat says nothing about where the
path lies: a client asks with its own library's paths, outside the folder ES-DE scans, and where a game goes for ES-DE
is the [ROM location](#where-do-this-systems-roms-live-and-what-launches-them) question.

**Who installs it — `installers`.** A `needs-installation` verdict names the emulators that install the file, so a
client can say "install it in RPCS3 first" and check that RPCS3 is there without writing the emulator in itself:

```python
answer = inst.launchable("ps3", "/roms/ps3/Game.pkg")
for installer in answer.installers:
    installer.emulator   # 'RPCS3' — ES-DE's own token, the X of %EMULATOR_X%, as a standalone entry's emulator spells it
    installer.entry      # the system's declared entry that runs it, with its availability — or None
```

The list has three states, and they never collapse:

- **entries** — each installing emulator the record names, in its order. Its `entry` is the system's declared entry
  whose `emulator` is that token; where several are, the one the frontend's selection hierarchy puts first (per-game
  override first), the same choice `emulators_for` makes. Its `availability` says whether the frontend finds the
  emulator. `entry` is `None` where the system declares no entry running it — RetroDECK keeps AzaharPlus's command in a
  comment, so a `.cia` names Azahar with its entry and AzaharPlus with none.
- **`()`** — the format still has to be installed, and no emulator RetroDECK or EmuDeck sets up installs it: a PS4
  `.pkg`, whose installer shadPS4 removed. The verdict still tells the caller it has the right file.
- **`None`** — every verdict but `needs-installation`, which is the only one whose remedy is an emulator's.

`label` plays no part in it: the remedy is to install the file, whichever entry the caller would start it through. The
formats and their installers are recorded, each with its citation, in `atlas/data/launch_formats.json`. A `.cia` is
recorded as an installer and not as Azahar content: booting one only offers to install it, so Azahar's loader card does
not claim it, and a `.cia` answers `needs-installation` whatever a catalogue's accept-list says.

**The per-entry judgment** is made on what `%ROM%` hands the entry — the path itself, or the file of its own name inside
a directory ES-DE takes as a file — and splits along the boundary rule. A **libretro** entry's formats are read live off
the installed core, and they are _claims_, not gates: RetroArch checks nothing on a direct load and hands the file over,
so a file outside the claims is attempted, never refused — and whether the core reads it is something nobody
established, so it answers `unestablished` with `entry-format-unclaimed` stating the absent promise. Archives run
through RetroArch's own hands — a container the core does not claim is opened and searched for the first file matching
the claims, so the verdict stands with `archive-contents-unread` (what is inside is something atlas does not read); a
`block_extract` core handed a container it never claimed is the one libretro refusal the claims can establish; a core
whose open atlas reads is judged by that reading instead (below). A **standalone** entry opens the file itself: its
recorded loader decides (`launch_formats.json`'s `emulators` block, matched case-insensitively — the gate is the loader,
not ES-DE's case-exact scan), and an emulator without a card answers `unestablished` with `entry-format-unestablished` —
never a refusal, because an entry nobody read is not an entry known to refuse the file. Two routes stand beside the
claims and the cards: an entry whose emulator's own boot atlas reads (RPCS3, for the command shapes below) and one whose
emulator's open of a disc file atlas reads (DuckStation, SwanStation and the mednafen cores, see
[what it opens](#is-this-file-launchable-here)) is judged by that reading, which answers before any card. RPCS3 has no
card and is read anyway; an RPCS3 entry in any other command shape, such as one without `--no-gui`, is an entry nobody
read and keeps `entry-format-unestablished`. A standalone loader that opens an archive itself answers a taken archive
`launchable` with `archive-contents-unread`, the statement RetroArch's archive hands earn: what loads is inside it.

**A directory** is judged by what the emulator does with a directory, never by its name (issue #776): no emulator here
asks for one with a particular suffix, which is ES-DE's scan rule and goes only into the naming caveat. A directory
holding a file of its own name is that file, since `%ROM%` names it. Any other directory reaches the entry as itself:

- **A libretro entry** — RetroArch at a79435a reads the content of a core that takes it as bytes into memory, and a
  directory yields none, so the load fails (`task_content.c:1465-1481`): `entry-not-accepted` with
  `entry-takes-no-directory`. The core's `need_fullpath` decides which side it is on, read off the core beside its
  claims.
- **Not established** — `unestablished` with `entry-directory-unread`, whose `reason` says why: `own-loader`, a core
  that takes its content by path and so is handed the directory, where its own loader decides and atlas has not read it;
  `content-override-unread`, a core that takes bytes but where the directory's name carries an extension, and a content
  override the core may register for that extension could hand it the path instead; `core-unread`, a core whose reading
  does not say how it takes its content.
- **A standalone entry** — its card's `directories` statement decides, read at every build the card serves: the names
  inside a directory its loader starts one by. PPSSPP starts a directory holding `EBOOT.PBP`, booting that file, or one
  holding `PSP_GAME`, mounted as the disc, and the take reads the content after, as its file takes do
  (`entry-format-content-unread`); Azahar, Dolphin, PrimeHack, DuckStation and PCSX2 start none, so the entry answers
  `entry-not-accepted` with `entry-takes-no-directory`. An emulator without a card answers `unestablished`, as for a
  file; RPCS3's boot and the shell entry read a directory themselves (below).

Beside a directory verdict, `entry-directory-holds` names the files inside it the entry would take as files of their own
— the remedy where the directory does not start, and what a start rests on where it does. A libretro entry names the
files its core claims and a card's entry the files its card takes, by their extension; RPCS3 handed the path names the
files its `Load` takes by what they hold — an ISO 9660 image, a SELF or ELF, a savestate by its suffix — and a file
whose content cannot be read is not named. The serial and shell entries name none. A `.pkg` directory is no package: the
install-first record is about a file of the format, so a directory named like one is judged by what it holds.

**Dolphin and PrimeHack** have cards read at the builds RetroDECK ships, Dolphin f84df020 and PrimeHack 81bfb96 (issue
#618), for every entry ES-DE's and RetroDECK's catalogues declare for them — gc, wii, triforce, primehack, and ES-DE's
consolearcade. Both loaders take a file by its extension, folding its ASCII case: the disc images `.gcm` `.iso` `.tgc`
`.wbfs` `.ciso` `.gcz` `.wia` `.rvz` `.nfs`, the executables `.dol` and `.elf`, a `.dff` FIFO log, a `.wad`, a `.json`
game-mod descriptor and a `.m3u` or `.m3u8` list. Neither opens an archive, so a `.zip` or `.7z` a system's list
declares answers `entry-not-accepted` on both. Past the extension both loaders read the content — the disc's magic, the
WAD's header, the list's entries, the descriptor — and atlas does not: a taken extension answers `launchable` with
`entry-format-content-unread`, and `boots` stays `None`. Reading the content, and what a list, a descriptor, an
extracted disc or a split image boots, is issue #732. `.bin` is where the builds part. Dolphin's disc set carries it;
PrimeHack's carries it at the build EmuDeck installs from Flathub (53f53e0f) and not at RetroDECK's, so on PrimeHack a
`.bin` answers `unestablished` with `entry-format-build-dependent`, since neither a take nor a refusal holds on every
machine the card serves.

Both cards answer for the command those catalogues give the emulator, `-b -e %ROM%` after its token. A leading
`env NAME=value…` (RetroDECK's) or an `%INJECT%` of a per-game prefix file (ES-DE's own) in front of the token leaves
those arguments as they are: the injected text is placed in front of the emulator, and atlas does not read it. An entry
handing the emulator anything else keeps `entry-format-unestablished`.

**PCSX2, PPSSPP and DuckStation** have cards read at the builds RetroDECK ships, PCSX2 v2.8.2, PPSSPP v1.20.4 and
DuckStation 1f6de046b (issue #744). Each card names the build it was read at, one its save card pins, and where the
emulator is deployed a test fails unless the binary carries that build's stamp. Every take reads the content after,
which atlas does not, so a taken extension answers `launchable` with `entry-format-content-unread` — except an archive a
loader opens itself, PPSSPP's `.zip`, which answers with `archive-contents-unread` instead.

- **PCSX2** (ps2, `-batch %ROM%`) boots any file with no extension check and picks its reader by the extension. It takes
  `.iso` `.bin` `.img` `.mdf` `.nrg` (and the list's `.ngr`) `.chd` `.cso` `.zso` `.gz` `.dump` and `.elf`. It refuses
  what it never reads as a game: a `.zip`, `.7z`, `.ciso` or `.isz` goes to the flat reader unopened and boots the BIOS
  with no game, and a `.cue`, `.m3u` or `.desktop` shortcut is too small to be an image, so the start fails.
- **PPSSPP** (psp, `%ROM%`) identifies a file by its bytes. It takes `.chd` `.cso` `.iso` `.pbp` `.elf` and `.prx`, and
  refuses `.7z`, an archive it identifies and never boots. It opens a `.zip` itself and boots the first image inside, so
  a `.zip` answers `launchable` with `archive-contents-unread`.
- **DuckStation** (psx, `-batch %ROM%`) answers only where the open reading above does not read the file: it takes
  `.chd` `.ecm` `.pbp`, the executables `.exe` `.psexe` (and `.ps-exe` `.psx`) and the PSF files `.psf` `.minipsf`, and
  refuses every extension its disc open does not know — `.toc` `.mdf` `.cbn` `.z` `.znx` `.7z` `.zip`. The upstream
  build EmuDeck installs also opens a `.ccd` and boots a `.cpe` or `.elf`, so those answer
  `entry-format-build-dependent`. A DuckStation entry handed a bare `%ROM%` keeps the open reading and answers
  `entry-format-unestablished` for the card's formats.

PCSX2's newest release and PPSSPP's Flathub build, the ones EmuDeck installs, decide no extension differently. The files
those formats open in turn — a CHD's parent, `libps.exe`, a PSF's libraries, a PBP's per-disc SBI — and DuckStation's
LibCrypt check are not read.

**What it boots — `boots`.** For some entries atlas reads the emulator's own boot of the file rather than a loader card,
and judges the file itself instead of its extension: whether the entry boots it, and what. A `launchable` verdict on
such an entry states the answer, so one call tells a client both that the file launches through the entry and what to
place or bake:

```python
answer = inst.launchable("ps3", "/roms/ps3/Game.ps3", label="RPCS3 Directory (Standalone)")
answer.boots.file       # '/roms/ps3/Game.ps3/PS3_GAME/USRDIR/EBOOT.BIN' — what the emulator's loader is handed
answer.boots.disc_root  # '/roms/ps3/Game.ps3' — what it mounts as the disc, or None for a game booted without one
```

`boots` is `None` on every verdict but `launchable` and `unestablished`, and on every entry whose emulator's boot atlas
does not read — a verdict with `boots` `None` says nothing about what boots. Where the reading cannot reach a verdict,
the verdict is `unestablished`, `boots` keeps whatever the reading did establish, and a caveat names the step that
stopped it. Where it establishes a refusal, the verdict is `entry-not-accepted` with the reason as a caveat, and
`alternatives` names the entries the same reading establishes to boot the file.

**RPCS3's boot.** The entries that hand RPCS3 the file's path — ES-DE's `RPCS3 Directory` and `RPCS3 ISO`, both
`%EMULATOR_RPCS3% --no-gui %ROM%` — are judged the way RPCS3 d5213de6 boots that path: the build RetroDECK ships and the
RPCS3 save card pins. EmuDeck's RPCS3 is an AppImage atlas does not open, so its build is not pinned, and the reading is
applied to it as RPCS3 at that revision boots (`atlas/rpcs3_boot.py` carries every citation). `%ROM%` is ES-DE's: a
`.ps3` folder holding a file of its own name hands RPCS3 that file. Then:

- **A folder** is searched for exactly four boot files, in order: `EBOOT.BIN`, `USRDIR/EBOOT.BIN`,
  `USRDIR/ISO.BIN.EDAT`, `PS3_GAME/USRDIR/EBOOT.BIN`. None of them is nothing to boot (`boot-nothing-found`) — RPCS3
  looks no further down, so a folder holding the game one level deeper refuses. Where a downloaded game is placed stays
  the client's own rule.
- **An image** is recognised by its content (`CD001`), not its name. One declaring a single region, or carrying the 3k3y
  mark of a decrypted dump, boots, and `boots` names the image as both file and disc. One declaring encrypted regions is
  judged as RPCS3's key check judges it: atlas follows the image's ISO 9660 tree to the licence
  (`PS3_GAME/LICDIR/LIC.DAT`) and the executable (`PS3_GAME/USRDIR/EBOOT.BIN`) and reads their first 16 bytes. Both in
  the clear, it boots. Otherwise the key file RPCS3 looks for decides — the image's name with `.dkey` or `.key` beside
  it, then the same names in the `data/redump` folder of RPCS3's configuration directory. One found is tested by AES
  decryption, which atlas does not run — or, where the image holds neither block, applied untested — so the answer is
  not established (`boot-iso-key-untested`, naming the file). With none, an image that carries its own key in its 3k3y
  sector, or one holding neither block to judge, boots, and an encrypted one refuses (`boot-disc-key-missing`). Where
  the redump folder cannot be told, nothing is stated (`boot-key-folder-unresolved`), and an image whose tree atlas does
  not follow — past its bounds of 32 volume descriptors and 1 MiB per directory, or with a record RPCS3 refuses — is not
  established either (`boot-iso-encryption-unread`). One whose region count is out of range is not followed
  (`boot-iso-regions-invalid`). RPCS3 also reads the rest of the image's tree before it boots, which atlas does not
  check. An image that would boot meets the configured disc directory below as a boot file does.
- **A boot file** — a SELF or an ELF by its first four bytes — is mounted with its disc: the outermost directory above
  it named `PS3_GAME` or `PS3_GMnn` whose parent holds a `PS3_DISC.SFB` opening with `.SFB` makes that parent
  `disc_root`. Without one, the PARAM.SFO decides: a disc game (`DG`) fails to mount and refuses
  (`boot-disc-root-missing`); game data (`GD`) boots through RPCS3's game registry, which atlas does not read
  (`boot-registry-unread`); `1P` and `PE` are not followed (`boot-category-unestablished`); every other category, and a
  PARAM.SFO that is missing or that RPCS3's loader keeps nothing of, boots with no disc (`disc_root` `None`). A boot
  file inside RPCS3's own `dev_hdd0/game` — where a package install puts a game — is read the same way, its category
  from the `PARAM.SFO` beside its folder: `HG` and every other category booting without a disc boots there as
  `/dev_hdd0/game/<folder>/…`, so an installed game's folder, or its `USRDIR/EBOOT.BIN`, boots (`disc_root` `None`).
  Three routes there are not followed: a disc root above the file (RPCS3 moves the dump out of its drive first), a `DG`
  title (mounted from the drive as the disc and recorded in the registry) — both `boot-inside-internal-drive` — and
  `GD`, `1P` and `PE` as anywhere else. Where that drive is cannot be told, nothing is stated (`boot-drive-unresolved`).
  An installed game's folder is named by its title id and carries no extension the `ps3` accept-list holds, so asked of
  this question it answers `not-accepted` before any boot is read: the frontend would never scan it. A client starting
  it itself takes its command from `launch_command`, which does not judge the accept-list.
- **The configured disc directory** stands in front of any disc a boot would mount, an image's own included: the one
  `vfs.yml` names as `/dev_bdvd/`, or RPCS3's compiled default `$(EmulatorDir)dev_bdvd/`. Where it holds a
  `PS3_DISC.SFB`, RPCS3 mounts it as the disc instead, which is not followed (`boot-disc-dir-configured`, naming the
  directory). Where it cannot be told — RPCS3's configuration tree is not established or `vfs.yml` is not read,
  `vfs.yml` states it as a construct atlas does not read or more than once, or the default is composed off a
  `$(EmulatorDir)` atlas does not read — nothing is stated (`boot-disc-dir-unresolved`). A boot file meets
  `boot-drive-unresolved` first where the tree or `vfs.yml` is not read, so this code reaches it only through the
  directory's own statement; a bootable image meets this code itself. A refusal of the image's key check comes first and
  stands whatever the directory holds.
- **Any other file** — the serial text a `.ps3` folder carries for the Game Serial entry, a stray PARAM.SFO — refuses
  (`boot-file-unbootable`). A `.SAVESTAT`, `.zst` or `.gz` file is one RPCS3 opens as a savestate where it carries the
  RPCS3SAV magic, which is not followed (`boot-savestate-unread`).
- **Nothing at the path** is never a refusal: what the entry boots once the content is there is not established
  (`boot-path-missing`), so a client can ask before it places a file. A path atlas cannot tell, or a file on the way it
  cannot read — a PARAM.SFO among them, and one larger than the 64 KiB atlas parses — is not established either
  (`boot-path-unestablished`).

Two failures stay outside the reading: a boot file is taken by its first four bytes, so a SELF that needs a licence
RPCS3 does not find fails later on decryption, and an ELF none of its loaders takes is refused there too.

The Game Serial entry (`%EMULATOR_RPCS3% --no-gui %RPCS3_GAMEID%:%INJECT%=%BASENAME%.ps3`) hands RPCS3 a serial it
resolves through its own game registry, which atlas does not read: the verdict is `unestablished` with `boots` `None`
and `boot-registry-unread`, whose `registry` names the file. Reading that registry is issue #727.

**The shell entry.** An entry that runs `%ROM%` through the shell — ES-DE's `RPCS3 Shortcut`,
`%EMULATOR_OS-SHELL%
%ROM%` — refuses a `%ROM%` that is a directory (`entry-takes-no-directory`): the shell cannot run
one. That entry is the one ES-DE puts first for `ps3`, so a disc dump folder asked about without a label answers
`entry-not-accepted`, with the Directory and ISO entries as `alternatives`. Every other file stays as the entry answers
it without a card.

**What it opens — `opens`.** A disc's `.cue` and its `.bin` tracks, and an `.m3u` listing several discs, are all files
an entry may be handed. What tells a file to start from a file another one opens is what the emulator does with each,
and for some entries atlas reads that (issue #716): each file the emulator opens or looks for through the launched file,
in the order it does so, and the file its open stopped at.

```python
answer = inst.launchable("psx", "/roms/psx/Game/Game.m3u")
[(o.path, o.how, o.by, o.present) for o in answer.opens]
# [('/roms/psx/Game/Game (Disc 1).cue', 'named', '/roms/psx/Game/Game.m3u', True),
#  ('/roms/psx/Game/Game (Disc 1).bin', 'named', '/roms/psx/Game/Game (Disc 1).cue', True),
#  ('/roms/psx/Game/Game (Disc 1).sbi', 'name-derived', '/roms/psx/Game/Game (Disc 1).cue', False), ...]
```

`path` is the path the emulator opens, joined onto the naming file's directory as the emulator joins it. `how` is
`named` where the text of another file names it — a cue sheet's `FILE` line, a playlist's line — and `name-derived`
where the emulator derives it from a file's own name: the `.sbi` beside an image, the `.img` and `.sub` of a `.ccd`, the
`.mdf` of an `.mds`, the `<cue stem>.bin` a cue's missing first file is looked for as, a `.ppf` where the emulator's
setting loads patches or could not be read (`opens-setting-unread`). `by` is that other file, and `present` whether a
file is there — `None` where that cannot be told. A companion the emulator looks for and goes on without, such as a
`.sbi` that is not there, is listed with `present` `False`, so a client adopting, checking or cleaning up an install
sees every file the emulator touches. Every lookup is the filesystem's own, exactly as spelled: on Linux's own
filesystems a name in other case is a file that is not there.

`opens` stands on `launchable`, on `unestablished`, and on `entry-not-accepted`, where it lists what the emulator got to
before it stopped and the file it stopped at, and is `None` everywhere else: on every entry whose emulator's open atlas
does not read, on a file type this reading does not cover, and where the launched file itself is not there or could not
be read (`opens-file-unread`) — never a refusal, so a client can ask before it places a file. This version reads these
entries, each at the build atlas pins for it (`atlas/disc_opens.py` carries every citation):

- **DuckStation (standalone, the `-batch %ROM%` and `%ROM%` commands) and SwanStation** share one open: a `.cue`, an
  `.m3u`, a bare `.bin`, `.img` or `.iso`, and an `.mds`. A cue sheet is parsed whole before any file opens, in the
  grammar that takes `BINARY` alone; its files are opened track by track, and a first file that is not there is looked
  for again as the sheet's own path with `bin` for its extension — where that is there, the answer follows it. A
  playlist opens its first entry at launch and every other only when the player switches discs, so a nested playlist
  contributes its first entry alone. DuckStation reads `[CDROM] LoadImagePatches` from its settings file and looks for a
  `.ppf` beside every image it opens; SwanStation reads the core option `swanstation_CDROM_LoadImagePatches` over the
  options files RetroArch reads for the content, and looks for one beside the launched path alone. A patch DuckStation
  cannot apply fails the open, so one beside the launched image that is there, or whose presence cannot be told, answers
  `unestablished` (`opens-content-unread`, `opens-file-unread`); beside a later playlist disc, opened only when the
  player switches to it, the same caveat rides a `launchable` answer. SwanStation reopens the image unpatched, so its
  patch decides nothing. Where the setting could not be read, the `.ppf` is looked for all the same.
- **Beetle PSX and Beetle PSX HW, Beetle Saturn, Beetle PCE, Beetle PCE Fast and Beetle PC-FX** read a `.cue`, a `.ccd`
  and an `.m3u` with mednafen's loader: every `FILE` is opened at its line, the track type after it decides — `BINARY`
  and the raw audio types each core takes (Beetle PSX none) are taken, the types an audio reader opens are decided by
  the file's bytes (`opens-content-unread`), and every other type, MP3 among them, ends the sheet
  (`opens-track-refused`). A playlist's discs are all opened at load. Beetle PSX loads the `.toc` of the content's name
  in place of the content where one is there, which this reading does not follow (`opens-format-unread`).
- **Flycast** reads a `.gdi`, a `.cue` and an `.m3u` with parsers of its own. A `.gdi` opens each track whose sector
  size is not 0; a `.cue` opens a track's file at its `INDEX 01` line, never checks the `FILE` type and checks the track
  mode after the file opened. Either sheet joins every name onto its own directory with a `/`, an absolute name too, and
  needs three tracks — a `.cue` none where it has a `REM SESSION` line. A `.gdi` past 8192 bytes and a `.cue` past 65535
  are refused by their size. A playlist is one only where the file's name, cut to its first 127 bytes, ends in `.m3u` or
  `.M3U`; a `#` in the first column skips a line, one leading and one trailing `"` are dropped, a relative line joins
  the content's directory, and its first disc is opened at launch, every other only on a disc switch. A disc named in
  the playlist that is an arcade cartridge or an executable is not followed (`opens-format-unread`).
- **Genesis Plus GX** reads a `.cue`, an `.m3u` of any case, and a bare `.bin` or `.iso`. A cue sheet is read in
  127-byte pieces, only spaces leading a line; a `FILE` name is written after the last separator of the path built
  before it and cut where the whole path reaches 255 bytes, a file that will not open ends the parse, a type other than
  `BINARY` or `MOTOROLA` is decided by the file's bytes (`opens-content-unread`), and 99 tracks end it. The `.sub` it
  looks for is the last path it built with its last four bytes replaced, so for a sheet of several files it follows the
  last track's name. Any other file is a CD data track or a cartridge by its first bytes, which atlas does not read, and
  the `.cue` of its name is listed. Without that `.cue` both load — a data track mounts alone, a file of up to 10 MiB
  loads as a cartridge — so such a file stays `launchable` with an `opens-content-unread` caveat that leaves the take as
  it is; with the `.cue`, or past the cartridge size, its bytes decide what opens or whether it launches, and the take
  is not established. A file atlas reads as text, such as a `.Cue` a playlist names, is no CD (`opens-format-refused`):
  at launch the core loads it as a cartridge. A playlist names at most four discs, each joined onto the content's
  directory with a `/` whatever it holds — a blank line too, which names the directory itself; the lines past the fourth
  are never read (`opens-entry-ignored`, whose `data.limit` states that number, `"4"`). The first disc is loaded at
  launch, the others only on a disc switch, which runs `cdd_load` alone: no cartridge loads there, and a disc that
  mounts no track fails the switch.

Where the emulator itself stops opening the set, the entry answers `entry-not-accepted` with the reason: a file that is
not there (`opens-file-missing`), a track type its reader refuses (`opens-track-refused`), a sheet or playlist its
parser refuses or a playlist that reaches itself again (`opens-sheet-refused`), an image of no suffix it opens
(`opens-format-refused`), a path too long to open (`opens-path-too-long`). That is DuckStation and SwanStation for the
disc opened at launch, and Beetle PSX for a directly launched file; Flycast for the disc opened at launch; Genesis Plus
GX where no track of the disc loaded at launch mounts — its first file missing, a sheet with no track, a file that is no
cue sheet and no CD — because it then loads that file as a cartridge instead, and where a sheet it parses at launch, the
`.cue` of a cartridge's name included, crashes it (`opens-sheet-refused`) — a `TRACK` line naming `MODE1/2048`,
`MODE1/2352` or `MODE2/2352` or an `INDEX 01` before any `FILE` line opened the first track's file makes it read or seek
on a stream it never opened — and a content path of 256 bytes or more, of which it keeps 255 and opens that other path.
Where the emulator goes on without the file, the entry stays `launchable` with the file listed and the same caveat
naming it: DuckStation and SwanStation for discs after the first, which they open only on a disc switch; Beetle PSX for
a disc inside a playlist, which it loads whether it opened or not; Beetle Saturn, PCE, PCE Fast and PC-FX for every cue
track and disc, because their loader discards what the sheet's read returns; Flycast for discs after the first; and
Genesis Plus GX for a later track of a sheet, whose disc mounts with the tracks before it, and for discs after the
first. A playlist that reaches itself again through another stops every mednafen core alike, which recurses into it
without end. Beetle PCE and PCE Fast never load an `.m3u` at all: their loader marks a load good only in its single-disc
branch, so every playlist answers `entry-not-accepted` with `opens-playlist-refused`, after the discs it opened.

Which of the two a caveat of these six codes is stands in its data key `effect` (`atlas.OPENS_EFFECTS`): `stops` where
the emulator stops there, the refusal an `entry-not-accepted` answer of this reading always holds, and `goes-on` where
it goes on without the file. A refusal can carry go-on caveats of the same codes ahead of its stop — Beetle PCE's
playlist whose second disc is not there states that disc as `opens-file-missing` with `goes-on` before its
`opens-playlist-refused` with `stops` — so neither the code nor the order tells the stop; `effect` does. A third word,
`unestablished`, rides one caveat alone: Genesis Plus GX's `opens-path-too-long` at a sheet path of 255 bytes or more
opened at launch, where what the core does next is not established (below), so the take is unestablished rather than
refused; at a disc switch the same caveat goes on.

What atlas does not read is stated rather than guessed and, where the emulator needs it to launch, leaves the take
unestablished on a `launchable` verdict: a file whose bytes the emulator decides by — an audio track an audio reader
opens, an `.mds` or `.ccd` descriptor, a patch DuckStation applies, an `.sbi` the newer mednafen cores check
(`opens-content-unread`); a format this reading does not follow inside a playlist, such as a `.chd`
(`opens-format-unread`); a file whose presence cannot be told (`opens-file-unread`). A track's length against its file's
size is not read either. A path the system cannot open at all — 4096 bytes or more, Linux's limit whatever the
filesystem — fails the open on it: it is stated once with `opens-path-too-long`, cut to 512 characters, and never looked
up or listed; a long name inside a shorter path goes to the real lookup, since how long a name may be is each
filesystem's own. The walk is bounded by 4096 distinct files, 16 nested playlists, 1024 tracks in one sheet, 65536
steps, 32 MiB read and 1 MiB of answer (1048576 characters of listed paths, held disc paths, kept playlist entries,
sheet tracks and refused sheets' files and types, caveats with the keys they are remembered by, and sources) — every
file opened or looked for is a step, again on every visit, since the emulators open an entry named twice twice, and so
is every line of a playlist read and of a cue sheet parsed or walked. A mednafen core's playlists and sheets are read
afresh on every visit; DuckStation and SwanStation read a nested playlist or a sheet once per spelling of its path and
keep only its first entry, cut short where it is too long to open, or its tracks. Every read is charged to the byte
bound, a read that comes back without text by the file's size up to its bound, and the bound is checked after each read,
so a reading stops at most one read past it; a caveat is stated once per code, file and `effect`. Past any bound the
answer stops short (`opens-bound-exceeded`). `boots` stays `None` for these entries. Where an emulator's parser reads a
value it never set — Flycast's at a `.gdi` declaring more tracks than it holds, Genesis Plus GX's copy of a sheet path
of 255 bytes — what follows is undefined, and the take is unestablished. PCSX ReARMed, PicoDrive, Opera and the other
alternatives are issue #736.

## What would the frontend run? — `launch_command`

A client that starts the emulator itself, instead of handing the file to the frontend, needs the command the frontend
would run for it — resolved and taken apart, not the raw `es_systems.xml` string a catalogue entry carries (issue #573):

```python
answer = inst.launch_command("gc", "/roms/gc/Game.iso")            # the frontend's own choice of entry
answer = inst.launch_command("adam", "/roms/adam/Game.dsk", label="MAME [Tape] (Standalone)")
answer.entry                       # the catalogue entry, with its launch answer
answer.command.program             # LaunchProgram(variant='flatpak', app_id='net.retrodeck.retrodeck',
                                   #               command='/app/retrodeck/components/dolphin/component_launcher.sh')
answer.command.arguments           # ('-b', '-e', '/roms/gc/Game.iso')
answer.command.environment         # (EnvironmentVariable(name='QT_QPA_PLATFORM', value='xcb'),)
answer.command.working_folder      # WorkingFolder(frontend_path=..., host_path=..., created_if_missing=True) or None
answer.command.injections          # (Injection(file='/roms/xbox/Game.esprefix', outcome='absent'),) …
answer.command.distribution_environment
    # (DistributionVariable(name='rd_shared_libs', value='/app/retrodeck/components/shared-libs',
    #                       set_by='/app/libexec/all_vars.sh:49', provided=True), ...), () or None
```

`label` names the entry: labels are unique per system and are what ES-DE stores for a per-game choice. Without it the
entry is the one `emulators_for` puts first for this file, per-game override first. `content_path` is the path as the
frontend sees it and must be absolute (a relative one raises `ValueError`). The question does not judge whether the
frontend takes the file at all — `launchable` answers that.

**How it is built.** The command is assembled the way ES-DE's `FileData::launchGame` assembles it (v3.4.1 — RetroDECK's
fork carries it unchanged on Linux, and EmuDeck's AppImage is that release, as its `usr/bin/es-de` states), with the
program and core the entry's own launch lookup found, and then read the way the frontend's shell reads it. So:

- `program` is tagged by `variant`: `flatpak` with the `app_id` and the `command` inside it — every RetroDECK program,
  since the frontend runs inside its sandbox and so does everything it starts; `appimage` or `native` with a `path` —
  EmuDeck's, whose ES-DE runs on the host: the file ES-DE runs, `appimage` where it is named as one (`.AppImage`, in any
  case) and `native` otherwise. A Flatpak export ES-DE finds on the `PATH` is `native` with the export's path, the
  wrapper that runs `flatpak run`, which a caller can start unchanged; its app id is not stated apart. The keys a
  variant does not use are `null`.
- `arguments` are in the frontend's spelling, every placeholder resolved: `%ROM%`, `%ROMRAW%`, `%BASENAME%`,
  `%FILENAME%`, `%ROMPATH%` (the ROM root), `%GAMEDIR%`, `%GAMEDIRRAW%`, `%ESPATH%`, `%EMUDIR%`, and `~`, which is
  ES-DE's `--home` — for RetroDECK the app's config directory, not the user's home; for EmuDeck, whose ES-DE starts
  without one, the user's home.
- A leading `env NAME=value …` becomes `environment`, in its order, and the program is the word after it.
- `%STARTDIR%` becomes `working_folder`, in the frontend's spelling and the host's; ES-DE creates the folder where it is
  missing. `host_path` is `null` where atlas cannot place the folder, and `launch-path-unestablished` names it.
- Each `%INJECT%` reads its file beside the content the way ES-DE does — lines joined with nothing between them, at most
  4096 bytes — splices the text in, and states the file with what came of it: `injected`, `absent`, `empty` or
  `oversized`.
- A directory ES-DE takes as a file is launched through the file of its own name inside it, where there is one.
- A command without an emulator token runs as the catalogue writes it, its first word the program ES-DE found; a
  wildcard in that word becomes the file it matched, wherever the word stands in the command.

**What is refused.** `command` is `null` exactly where the answer refuses, and one caveat says why: the entry's own
launch reason where it is not `startable`, or `launch-command-label-unknown`, `frontend-build-unpinned` (the deployed
frontend is not the build atlas's reading of `launchGame` is pinned to; `version` names the build it states, absent
where none is read), `frontend-build-sealed` (EmuDeck's build sits in its AppImage and this runtime lacks the image's
codec — see [the zstd codec](#the-zstd-codec-under-a-hosts-own-packaging) for what grants it),
`launch-command-shell-syntax` (the shell would read more than plain words — `construct` says which: a pipe, a `;`, `&&`,
a `$` or backtick, a redirection, a glob, a brace, a NUL an injected file carries, …), `launch-command-env-option`,
`launch-command-desktop-file` (`%ENABLESHORTCUTS%` with a `.desktop` file, whose `Exec` line ES-DE runs instead),
`launch-command-entry-invalid` (a `%STARTDIR%` or `%INJECT%` entry ES-DE itself refuses),
`launch-command-inject-unreadable` or `launch-command-inject-loop` for an `%INJECT%` file atlas cannot read or one that
injects itself again, `launch-command-rom-root-unestablished` (the command uses `%ROMPATH%` and the ROM root is not
established — the answer's other caveats say why), `launch-command-no-program` (the command reads as no words at all),
`launch-command-beyond-limits` (taking the command apart goes beyond a bound atlas keeps — `limit` names it:
`command-length` 16384 characters, `substitutions` 256, `rescans` 64 passes of one replacement, `injections` 16
`%INJECT%` entries, `inject-file-size` an injection file over 1 MiB, which is never read; ES-DE itself bounds only the
4096 bytes one injection splices in), and `launch-command-second-shell-unsafe` (below). On EmuDeck two more:
`launcher-script-unpinned` (below), and `launch-path-unestablished` with `path` `%ESPATH%` for a command that hands the
program ES-DE's own directory, which for an AppImage frontend is inside the image's mount. An entry derived from the
installed cores while EmuDeck's bundled catalogue is sealed carries no command and answers with its own
`launch-resolution-unsupported`. A bare RetroArch has no frontend catalogue at all and answers through the catalogue's
own caveats.

**EmuDeck's launcher scripts.** Some EmuDeck commands run one of EmuDeck's launcher scripts: a `/bin/bash <script>` row,
or a token whose find rule found a file under `toolsPath/launchers` — compared once the links on the way are followed,
so a card spelled through its udisks mount under `/run/media/deck/` or through the `/run/media/<label>` link SteamOS
keeps to it (`/run/media/<device>` for a card without a label) is one directory. A `/bin/bash -c` row or a script of the
user's own elsewhere is an ordinary command. The program is what ES-DE runs, the script itself or `/bin/bash` with the
script as its first argument, and the script runs steps of its own around the emulator, which `launcher_script` states
beside the command:

```python
script = answer.command.launcher_script   # None where the command runs no launcher script
script.path        # the script, as the command or the find rule spells it
script.variant     # the emulator's build it starts: appimage, binary, flatpak, proton or unestablished
script.steps       # (LauncherStep(code='backend-update', runs=True), ...), in the order the script runs them
script.pinned_at   # the EmuDeck backend revision the reading was made at
```

`runs` is `true` or `false` where the script, EmuDeck's settings or the machine's files decide it the way EmuDeck tests
them — `cloud_sync_status`, `cloud_sync_provider`, `netPlay` and `autoMap`, whether `toolsPath/rclone/rclone` is there,
the device's product name EmuDeck reads (`/sys/devices/virtual/dmi/id/product_name`: its controller fixes leave a Steam
Deck alone), and for Ryujinx whether its binary is there and its `Config.json` still names an SDL2 gamepad, which is
when its fix installs it again (`emulator-install`) — and `null` where state at launch decides it (the network, the save
folder's markers, which emulator file the script finds) or where atlas cannot read what decides it. The steps describe a
launch that reaches the emulator: a script that exits early because it finds no emulator to run skips the steps after
that point. The codes (`LAUNCHER_STEPS`): `backend-update` (the backend is updated from upstream before anything else
runs, and the steps listed after it are read from the deployed files, which this update can replace),
`emulator-install`, `launch-fixes`, `service-stop`, `saves-marker-write`, `cloud-sync-download`, `service-start`,
`cloud-sync-check`, `emulator-made-executable`, `proton-install`, `proton-prefix-create`, `cloud-sync-upload` and
`saves-marker-removal`; each constant's docstring says what the step does. EmuDeck's housekeeping inside its own trees —
its backend checkout, `~/.config/EmuDeck`, logs in its tools folder — is not a step. `variant` is `unestablished` where
the script picks the build at launch in a way atlas does not model, which is every script that searches for one.

A reading holds for exactly the files it was made from: the script by the git blob hash of its deployed copy, and every
backend file it sources and every file it runs or copies on its launch path by theirs
(`atlas/data/emudeck_launchers.json`). The backend revision is provenance, not the gate. Where the script, or any file
it rests on, is not one a reading is pinned for, the command is refused with `launcher-script-unpinned`, whatever the
frontend build: `path` names the script, and `helper` the first file that differs, is missing or cannot be read.

**What the program reads from its distribution's start.** Started from the frontend, a program inherits whatever its
distribution's own start exported before the frontend ran. A caller that starts the program itself starts it outside
that start, so `distribution_environment` lists what the program reads from it, in the order it first reads it — a
variable the caller passes for the program to find (`flatpak run --env=NAME=value --command=…`):

```python
for variable in answer.command.distribution_environment or ():
    variable.name      # 'rd_shared_libs'
    variable.value     # '/app/retrodeck/components/shared-libs', or None where atlas does not read what it is
    variable.set_by    # '/app/libexec/all_vars.sh:49' — the start file and line, in the sandbox's spelling
    variable.provided  # whether this installation provides it
```

On RetroDECK the program is a component launcher (`/app/retrodeck/components/<component>/component_launcher.sh`), and
the start is `bin/retrodeck`, which sources `global.sh`: `all_vars.sh` under `allexport`, `conf_read`, which exports
every key of `retrodeck.json`'s `paths`, and every component's `component_functions.sh`, under `allexport` too. The
launchers read `rd_shared_libs`, the folder of libraries RetroDECK ships beside its components, and
`DEFAULT_LD_LIBRARY_PATH`, and compose `LD_LIBRARY_PATH` out of them themselves — most overwrite a caller's own
`LD_LIBRARY_PATH`, so passing `rd_shared_libs` is what takes effect; started without it, Dolphin, PPSSPP, Cemu, xemu,
PrimeHack, OpenBOR and Solarus lack libraries they load, and melonDS loads the runtime's Qt instead of the one RetroDECK
ships. Some read a folder from RetroDECK's settings: PICO-8 `bios_path` and `screenshots_path`, Ruffle `saves_path`,
PortMaster `roms_path`. XRoar's launcher also reads `xroar_config`, which its own `component_functions.sh` sets, in a
line it logs. A variable the start writes as a literal carries it as `value`. Two are computed from what the sandbox
starts with, and atlas reads that on the machine: `DEFAULT_LD_LIBRARY_PATH` (`all_vars.sh:54`,
`DEFAULT_LD_LIBRARY_PATH=${LD_LIBRARY_PATH}`) and `xroar_config` (`"$XDG_CONFIG_HOME/xroar/xroar.conf"`). `flatpak run`
never passes the host's `LD_LIBRARY_PATH` into the sandbox — it unsets it, and the runtime's metadata, the app's and the
overrides files then apply their `[Environment]` and `unset-environment` on top, in that order — so on a stock
RetroDECK, where none of them sets it, `DEFAULT_LD_LIBRARY_PATH` is the empty string. Where the runtime ships no
`ldconfig`, Flatpak puts `/app/lib` and every active extension's library folder there instead, which atlas does not
derive, and the value is `null`; where the app's or the runtime's metadata cannot be read, the runtime's deploy is not
there or cannot be read, or what the runtime holds at `bin/ldconfig` cannot be told, it is `null` too, beside the note
`launch-environment-unread`, which names the variable and the file (`variable`, `file`). An overrides file that cannot
be read counts as absent, as it does for Flatpak. `XDG_CONFIG_HOME` is the app's config home
(`~/.var/app/net.retrodeck.retrodeck/config`), which Flatpak sets after every metadata and overrides value, so none can
move it; but `conf_read` exports every key of `retrodeck.json`'s `paths` and `options` under its own name before the
component functions files run, so where the settings hold a key named `XDG_CONFIG_HOME`, `xroar_config` is `null`. Any
other computed line — another variable, a substitution, an operator — carries `null`. Not read, because they are not on
disk: a `--env` on the `flatpak run` command that starts RetroDECK, and a `BASH_ENV` in the host's environment, which
passes into the sandbox and which bash reads before RetroDECK's start runs. A folder from the settings carries the
setting's value, and `null` where `retrodeck.json` holds no string under the key. `provided` is `true` where the start
file defines the variable and a path it names is there as the sandbox reaches it: a value that names no path is provided
by its line alone, and so is a library search list like `DEFAULT_LD_LIBRARY_PATH` — `LD_LIBRARY_PATH` standing as a
whole element of the value — which names folders to search, none of which has to exist, since the dynamic loader skips a
folder that is not there (#574 D14); a folder from the settings is provided only where it is set and there. Whether the
libraries under `rd_shared_libs` then load is not judged in the answer; a development tripwire holds that against the
deployed release.

What a launcher reads is read off its text at one release and pinned (`atlas/data/retrodeck_launchers.json`): the
launcher by the git blob hash of its deployed copy, and the start file that defines each variable it reads by its own —
`all_vars.sh` for `rd_shared_libs` and `DEFAULT_LD_LIBRARY_PATH`, `other_functions.sh` for a folder, the component's own
`component_functions.sh` for `xroar_config`. Values are always read live. Where the program is no launcher a reading is
pinned for — a launcher of another release, an external component under `/var/data`, `bash` or any other program — or a
start file it rests on is not the one the reading was made from, the command is still answered,
`distribution_environment` is `null`, and the note `launch-environment-unpinned` says so: `path` names the program and
`blob` its hash, and `start_file` and `start_blob` the start file that differs and its hash. A hash atlas could not take
— a program named by a bare name, a file the sandbox does not show — is absent from the data.

On EmuDeck the list is empty: its Flatpak exports, its AppImages and its launcher scripts need nothing beyond the
command and a normal user session. A bare RetroArch has no frontend command, so no list.

Never stated: a variable a launcher reads that no start provides (`ffmpeg_path`, which five RetroDECK launchers read and
nothing defines; PortMaster's `component_path`, which it never sets), a function (`log`, which the start exports and a
launcher without it reports as missing and goes on past; Ruffle's `check_desktop_mode`, which the start does not
export), and the session's own variables — `HOME`, `DISPLAY`, `WAYLAND_DISPLAY`, `XDG_RUNTIME_DIR`,
`DBUS_SESSION_BUS_ADDRESS` and the like — which any start inside a user's session carries. What a program the launcher
runs reads is not the launcher's own read and is not stated either: GZDoom's launcher runs `bin/gzdoom.sh`, which runs
RetroDECK's start (`global.sh`) itself where `GLOBAL_SOURCED` is not set, and no variable a caller could pass avoids
that usefully.

**Four notes beside an answered command.** `launch-environment-unpinned` and `launch-environment-unread` are the two
above. `launch-command-placeholder-unknown` names a `%NAME%` ES-DE does not resolve and leaves in the argument as
written (RPCS3's `%RPCS3_GAMEID%`, which the emulator reads itself). `launch-command-argument-broken` names a
placeholder whose value ES-DE's own substitution does not carry through the shell — `getEscapedPath` leaves `|`,
backticks, tabs and line breaks alone and turns a `\` into a `/`, and `%ROMRAW%` is not escaped at all — and the
argument then carries the value the placeholder stands for, which the frontend itself would not pass.

**A second shell.** An escaped path inside quotes keeps ES-DE's backslashes, because they are there for the shell the
argument is handed to: `bash -c "%ROM%"` passes `My\ Game.sh`, and the second shell reads it as `My Game.sh`. That
reading is checked too. Where the text the first shell yields would not read as exactly one plain word equal to the path
— a `|`, a `$` or `"` ES-DE escaped for the first shell only, a line break, a backtick — the whole command is refused
with `launch-command-second-shell-unsafe`, naming the placeholder: re-quoting it would be a command ES-DE never builds,
and passing it on would run what the file name spells. Where a shell is evident — the command string after `-c` when the
program is `sh`, `bash` or `dash`, or what `%EMULATOR_OS-SHELL%` found, found by walking the shell's options as it does
(`-ec`, `-c -e X`, `-c -- X`, `-o posix -c`; an option the walk cannot read makes every word a command string) — that
string is read again as the second shell reads it, the values together with the command's own text around them, and
every value in it must come out literal, in one word and unchanged, with no expansion, operator, reserved word or
assignment formed with it — a word right after `;`, `&&`, `|`, `(`, `)` or a word that opens a command list (`then`,
`do`, `else`, `!`, `time`, `{` …) counts as a command again, and bash outside POSIX mode (`bash` without `--posix`, or
switched back by `+o posix` or a `set +o posix` in the string) also expands a `~` after the `=` or a `:` of any
assignment-shaped word — quoted or not, escaped or raw: unquoted, the first shell takes ES-DE's backslashes off, so
`sh -c %ROM%` with `a;b.sh` would hand the second shell two commands, and `sh -c './%BASENAME%_run'` with a basename
ending in `$` would expand `$_run`. A raw value inside quotes anywhere else (`%ROMRAW%`, `%GAMEDIRRAW%`) carries no sign
of a second shell — the MAME core reads quotes of its own in the command line a libretro argument hands it — so it keeps
the first shell's reading alone, and a wrapper that evaluates its argument in a shell of its own is a case atlas does
not see.

## Install a PS3 package — `package_install_command`

A PSN game reaches RPCS3 as a package (`.pkg`), often beside a licence package or a `.rap`/`.edat` file, and has to be
installed before anything launches — `launchable` answers a package `needs-installation`, naming RPCS3.
`package_install_command(system, content_path, label=None)` takes that install apart the way `launch_command` takes a
launch apart:

```python
answer = handle.package_install_command("ps3", "/home/deck/retrodeck/roms/ps3/Game")
answer.command              # LaunchCommand: the RPCS3 entry's own program and environment,
                            # arguments ("--headless", "--installpkg", "/home/deck/retrodeck/roms/ps3/Game")
answer.exit_status_reports_outcome   # False: RPCS3 exits 0 whatever came of the install
for target in answer.package_targets:  # in the order RPCS3 installs them
    target.package, target.title_id, target.content_type
    target.destination      # package-game-folder | package-licence-folder | package-elsewhere
                            # | package-destination-unread
    target.install_folder   # PackageInstallPath(frontend_path, host_path): <dev_hdd0>/game/<title id>
    target.boot_file        # <dev_hdd0>/game/<title id>/USRDIR/EBOOT.BIN — game folders only
answer.licence_files        # the .rap and .edat files copied first
answer.licence_folder       # <dev_hdd0>/home/00000001/exdata
```

`content_path` is a package or a folder of them, in the emulator's spelling. A folder is replaced by the files directly
in it, sorted by name, case aside; every file whose path contains `.rap`, then `.edat`, is copied into the licence
folder, and every one containing `.pkg` is installed in turn — the first that fails ends the install and the ones before
it stay. A package goes where its unencrypted metadata says: a licence (content type `0x0B`) into the licence folder; a
theme, widget, VSH module, avatar or memory card somewhere of its own (`package-elsewhere`); anything else into
`<dev_hdd0>/game/<folder>`, the folder being the nine bytes at offset 55 of its header — the title id — or the directory
an install-directory packet names in their place. `<dev_hdd0>` is the drive `vfs.yml` names, read exactly as the save
answer reads it.

**Check the boot file.** The exit status says nothing, so the install succeeded for a game exactly where its `boot_file`
stands afterwards. A patch or an add-on installs into its game's folder and carries no executable; whether a package
carries one lies in its encrypted file table, which atlas does not open. Then record the installed game itself —
`boot_file.frontend_path`, or its folder — as the content: `launch_command` builds its launch, the boot reading names it
booting from `dev_hdd0/game` (above), and the save answer reads the same title id from the `PARAM.SFO` beside it.

The installer runs as RPCS3's user `00000001` (`--headless` without `--user-id`), and RPCS3 reads licences at launch for
the user its own settings make current, which atlas does not read. Where the drive holds another account, or which it
holds is not established, `package-licence-account` says so.

Stated today for RPCS3 under RetroDECK alone. The entry is the one `label` names, or the first in the frontend's order
whose emulator has an installer atlas reads, preferring one that hands it the file's path. Every other entry and
arrangement answers no command with `package-install-unstated` (`data`: `installation`, `entry`). A command refused by
`launch_command` is refused here with the same caveats. Beside a command: `package-install-takes-nothing` (`path`) where
nothing there is a package, `package-install-path-unread` (`path`) where what lies there cannot be told,
`package-header-unread` (`package`) where one package's header or metadata was not read or names a folder RPCS3 refuses
or escapes, and `package-drive-unresolved` where the drive is not established, so no folder is stated.

## Firmware

Four questions, verification strictly opt-in. The first three share one answer shape (`FirmwareAnswer`);
`identify_firmware` answers off content, so it has its own (`FirmwareIdentification`):

```python
inst.firmware_for_core("mgba_libretro.so")                  # what does this core want, and where?
inst.firmware_for_system("gba")                             # which cores run this system, what does each want?
inst.firmware_inventory(verify=True)                        # every installed emulator, plus what nothing claims
inst.identify_firmware(md5="32fbbd84…")                     # this content: what is it, where does it go?
```

`firmware_for_system` enumerates the way the arrangement does. Where a frontend catalogue answers (RetroDECK; EmuDeck
while an ES-DE is on disk), the emulator list is the frontend's own — entries whose core is not installed and standalone
emulators included, stated as such — and the same `emulator-catalogue-*` statements that ride the catalogue question
ride this answer: EmuDeck's sealed statement included, with `frontend-marker-mismatch` beside it when its condition
holds. Where none does, the list is derived from the installed cores' own `systemname` and
`emulator-catalogue-unavailable` says so. An id the readable layers of a sealed catalogue do not declare answers empty
with `firmware-declaration-unknown` — a look that failed, never `system-unknown` — because the declaration may sit in
the layer nobody could read. A held system no emulator is listed for — one whose catalogue commands are all blank, or
one an EmuDeck without ES-DE derives no core for — answers `firmware-declaration-unknown`, a look that found nothing to
read, since with no emulator read no absence was established; `system-unknown` is said only by the resolution, for a
system the installation does not hold.

`firmware_inventory` enumerates the installed cores and, where a frontend catalogue declares which emulators launch
which system, the standalone emulators atlas carries a firmware card for: Cemu, PCSX2, melonDS, xemu and DuckStation
today. Their entries come after the libretro ones, in catalogue order, and carry `declaration: "packaged"` with
`core_so: null` — the same answer `firmware_for_system` gives for the same emulator. A standalone emulator atlas has no
card for is not an entry here: that its rules are outside the resolver's coverage is a statement `firmware_for_system`
makes per catalogue row, and repeating it would add rows that say nothing about the tree this answer is about.

Three arrangements, three different answers about the standalone half. On a bare RetroArch no frontend enumerates
anything and the answer is the installed cores alone. Where the catalogue **could not be read** the answer names no
standalone emulator either — and says so: `emulator-catalogue-unreadable` rides it, and an empty answer reports
`firmware-declaration-unknown` rather than the established `no-firmware-declaration`, because whether a card would have
been declared is exactly what nobody could ask. Where part of it could not be consulted — EmuDeck's bundled
`es_systems.xml`, sealed inside the AppImage — `emulator-catalogue-sealed` rides it once, with no system in its data,
and the readable layers answer. Every further statement about that catalogue's own health rides too, the same ones
`firmware_for_system` carries and in the same order: a layer ES-DE refuses wholesale (`catalogue-invalid`), a custom
layer that declared itself exclusive, and on EmuDeck the two that qualify which ES-DE was read at all.

Carrying the cards is what stops one file being two answers. A card's own read claims what it looked at, the way a
listed folder's read does: every file a DuckStation search kept (its size gate's survivors, the set the emulator's own
recognition runs over) and every destination a card names. Those files leave `unclaimed`, because on RetroDECK
DuckStation's search directory _is_ the firmware root — so a BIOS image there was that card's satisfied requirement in
`firmware_for_system` and a file nobody asks for in `firmware_inventory` at the same time. The claim is by resolved
path, so a card destination an arrangement links into the firmware tree claims its target. A destination outside the
root is met by the scan only through a link in the tree — the scan lists no directory outside it, and follows a file
link in its directories to the target — and the card's claim is what keeps that file out of `unclaimed`.

Reading a `FirmwareAnswer`:

```python
answer = inst.firmware_for_core("pcsx_rearmed_libretro.so", verify=True)
answer.root                        # the live system_directory (None + caveat only when the key is cleared)
for core in answer.cores:
    core.emulator                  # the identity — the same word the catalogue entry carries, or None
    core.declared_index            # the catalogue row it was built from, or None (no row behind it)
    core.declaration               # 'read' | 'absent' (not installed) | 'unreadable' | 'unsupported' — four empties
    core.locating                  # 'by-name' | 'by-name-then-content' | 'unestablished'
                                   #   which door the emulator opens to find firmware — never null (see below)
    core.requirements_met          # True | False | None — THE field to render (see below)
    core.system_firmware           # what is RECORDED about this core's system — world knowledge (see below)
    core.system_firmware_met       # True | False | None — the console-level verdict requirements_met folds in
    for entry in core.requirements:
        if isinstance(entry, atlas.FirmwareAlternatives):   # one launch needs exactly ONE option — see below
            reqs = entry.options   # each option carries req.regions, the console regions it serves
        else:
            reqs = (entry,)        # an unconditional requirement (entry.regions is None)
        for req in reqs:
            req.file_name, req.path    # what the core opens, and the absolute resolved destination
            req.need                   # 'required' | 'optional'   — what the emulator asks for
            req.declared_kind          # 'file' | 'directory'      — what the core OPENS the path at
            req.present                # True | False | None       — what lies at the destination
            req.checked                # 'verified' | 'mismatch' | 'unchecked' | 'unknown' | 'not-comparable'
                                       #   | 'unrecognised' | 'refused' — or None, when nothing is there
            req.identity               # the packaged identity, or None; req.identity.kind is 'file' | 'archive'
                                       #   req.identity.sha1 is None where the table that named it pins none
            req.satisfied              # True | False | None       — present AND nothing contradicts it;
                                       #   over a folder the core lists, the verdict about what it holds
            req.supplied_by            # the distribution's own copy, or None — see below
    core.refused                   # declarations atlas would not follow, each with the reason it was refused
for file in answer.unclaimed:      # in the tree, asked for or claimed by no installed emulator
    file.path                      # the absolute resolved path
    file.identity, file.known_as   # what the bytes are, by CONTENT — None/() without verify
    file.description               # the table's own name for the content, or None
    file.console                   # the system the bytes belong to, or None — never from the file name
    for concern in file.concerns:  # the installed emulators these bytes concern
        concern.emulator           # the identity, the same word core.emulator carries
        concern.relation           # 'recognises' (its own table holds them) | 'declares' (its .info names them)
```

**Joining a firmware answer back to the entry the user picked: `(core.emulator, core.declared_index)`.** Both are the
catalogue entry's own fields, under the same names and with the same values. The identity is the core file's basename
for a libretro core and the launch command's own word for a standalone one, `null` where no command identified an
emulator; the position is the shipped place of the catalogue row this answer was built from, `null` where no catalogue
row was behind it at all — the inventory's libretro entries, `firmware_for_core`, a derived enumeration (the inventory's
carded standalone entries were built from a catalogue row and carry one). `label` does not join: it is a display name,
and on a derived enumeration the firmware core carries none at all while its identity stands. `core_so` does not join
either, because a standalone emulator has none.

So a client that asked `emulators_for(system)`, let the user pick a row, and now wants that row's firmware matches the
pair. Neither half carries it alone. The identity is not enough where two rows launch one emulator, because both cores
then carry the one value and the position is what separates them; and where the identity is `null` the position still
joins the row — EmuDeck's two `n3ds` rows identify no emulator and are told apart by their positions in both answers —
while matching that `null` on its own would collapse them. Two asymmetries to plan for. A sealed catalogue can leave the
firmware answer with no core to match at all: where the readable layers declare no such system, the catalogue answer
derives its entries from the installed cores while the firmware answer comes back empty, and both answers state
`emulator-catalogue-sealed`, the catalogue one with `emulator-list-derived` beside it and the firmware one with
`firmware-declaration-unknown`. And passing a `content_path` promotes the row a per-game `altemulator` names in the
catalogue answer only, since the firmware answer names no content — so match on the pair, never on the place in the
list.

A libretro core deployed **without its `.info`** answers `declaration: "unreadable"` with `core-info-unreadable` and no
requirements — the core is here, and what it wants is unknown. For a core atlas has read the source of, a packaged
declaration stands in the missing file's place (`atlas/data/core_declarations.json`): PCEE2, which RetroDECK ships
without its `.info`, answers `declaration: "packaged"`, with `core-info-packaged` (`core_so`) leading its caveats and
the folder `pcsx2/bios` as its requirement. Only a missing `.info` is answered that way — one that is there is read as
it stands, one that is there and cannot be read stays `unreadable` — and only for a core with an entry, so every other
core shipped without its `.info` keeps `core-info-unreadable`. Its requirements carry `system_source: "systemname"`: the
entry states the `systemname` a `.info` for the core states, the one field taken from upstream's packaging rather than
from the core's source.

### Two fields, two owners — `requirements` and `requirements_met`

`requirements` is what the **emulator itself declared**, reproduced. Every entry and every `need` on it is the value
that core's own `.info` carries, read live off the machine — a core that marks a file it cannot start without `optional`
still reads `optional` here. Under `declaration: "packaged"` it is the packaged card's or declaration's instead, read
from the emulator's source, and the caveat beside it says so. A `need` moves in two places only, both to `optional` and
both where something beside the row already states what the launch needs: a row one of the route's own spellings covers,
beside the alternatives group that speaks for it, and every row filed under a system the packaged table excuses the core
for on that question (below).

One field inside an entry has two owners along the same line, and it is `description`: under a `read` declaration it is
the packager's own `firmwareN_desc`, prose atlas passes through and never acts on, while under a `packaged` one there is
no packager to quote and the sentence is atlas's own, composed from the card. Both are prose for a human, and neither is
something to match on.

`requirements_met` is **atlas's own verdict** about that declaration, and it draws on **world knowledge** as well as on
what was read from the machine. The world knowledge is a packaged, source-cited table of which systems do not start
without a firmware image (`atlas/data/system_firmware.json`, and [the readings behind it](research/system-firmware.md)),
because that is the half a `.info` has no way to state: the format says "optional" or "required" per file and cannot say
"this machine does not start without one of these". So a core that knows its system needs a BIOS can only mark every
image optional, and read on the declaration alone that says nothing is missing over a machine that will not boot.

**It judges a packaged card as it judges a `.info`.** A card is a declaration too — which files the emulator opens, read
from its own source at the shipped release — and what sits at those destinations is read off this machine exactly as the
`.info` route reads it, so the same verdict applies: `True` where every required file is in place and nothing
established contradicts it, `False` where one is demonstrably absent or wrong. What the `True` rests on differs per card
and is worth knowing: over Cemu, PCSX2, melonDS and xemu the destinations carry no packaged identity at all, so a
present file is `checked: "unknown"` and the `True` says only that the right name is in the right place — the same
lower-bound `True` the `.info` route has always answered for a file the hash table does not cover. DuckStation is the
one card that reaches further, because that emulator recognises its BIOS by content and atlas carries the table it
recognises with.

The one place a card is read differently from a `.info` is the **empty list**, and it reads the opposite way: a core
whose `.info` declares nothing needs nothing, so `requirements_met` is `True`, while a card with no requirement
established nothing — melonDS with external BIOS switched off probes no path, DuckStation asked without `verify` hashes
nothing — so `requirements_met` is `None`. An empty `requirements` under `declaration: "packaged"` is never an
all-clear. The one empty card that answers otherwise is DuckStation's search that ran to the end and kept nothing over
an established DataRoot (above): that is an absence demonstrated at the console level, so `system_firmware_met` is
`False` and `requirements_met` with it.

`core.system_firmware` is what the table says about this core's system, and it is on the answer so the verdict is never
a black box:

| value                          | what it says                                                                                             |
| ------------------------------ | -------------------------------------------------------------------------------------------------------- |
| `cannot-run-without-firmware`  | the system needs an image, and this core needs one of its own — one it declares, or one its search finds |
| `core-supplies-an-alternative` | it needs one, and this core carries its own substitute                                                   |
| `runs-without-firmware`        | somebody established that the system starts with no image present                                        |
| `open`                         | nobody has established which                                                                             |
| `null`                         | **nothing is recorded about this system** — never "nothing is needed"                                    |

Read that last row twice: `null` is the state of a system nobody has looked at, and a client rendering it as an
all-clear reports something nobody checked. It is also the answer for a core whose system could not be established at
all — one whose declaration was never read has no system on this answer to state anything about.

What the reading does to `requirements_met`: over `cannot-run-without-firmware` the images of the needing system are a
**disjunction** — that system needs one of them, not all — so any image of its own that is usable keeps that system's
need met, and only every one of them being demonstrably absent or wrong, or a search that ran to completion over an
established DataRoot and found no file it would open, makes it `False`. An image nobody judged, or a declaration atlas
refused to follow, leaves `None` instead: neither establishes that the core has nothing. The reading narrows the field
everywhere but one place, described next.

**One core's verdict can follow the system you ask about.** The table can scope an exemption to some of the systems a
core runs. PUAE boots its built-in AROS kickstart whenever the kickstart it would use is missing, and a CD32 disc does
not boot under AROS — while all five Amiga systems are one `systemname`, so every kickstart PUAE declares is filed under
`amiga`. So the Amiga entry excuses PUAE and PUAE 2021 on `amiga`, `amiga600` and `amiga1200` alone:

```python
inst.firmware_for_system("amiga").cores[0]      # PUAE, no kickstart in place
# system_firmware 'core-supplies-an-alternative', requirements_met True,
# all four kickstarts the .info marks required read need 'optional'
inst.firmware_for_system("amigacd32").cores[0]  # the same core, the same machine
# system_firmware 'cannot-run-without-firmware', requirements_met False, the four read 'required'
inst.firmware_for_core("puae_libretro.so").cores[0]  # names no system: answers as declared, False
```

That is the one answer the reading turns green. A question naming no system — `firmware_for_core`, `firmware_inventory`
— finds the core unexcused, because a CD32 or CDTV launch still needs its images. Every PUAE block carries
`firmware-core-substitute` with `core`, `substitute` (`AROS`) and `sources` / `keys` (the three computers), on every
question: the substitute is of limited compatibility, a title it cannot run fails at run time and no file read predicts
it, so a real kickstart is preferred even where the verdict is green.

The set that disjunction asks over is **the images filed under the system that needs one**, never every image the core
declares, and where two systems need one it is asked of each: a disjunction inside each system, a conjunction across
them, so `True` only when every needing system has an image of its own. That is what a core declaring for several
systems needs: mGBA declares Game Boy boot ROMs beside its GBA BIOS, and a usable Game Boy dump is no answer for a Game
Boy Advance that needs a BIOS — over that machine, only a GBA BIOS is. A declaration like that one — boot images for the
Game Boy, the Game Boy Color, the Super Game Boy and the Game Boy Advance — resolves to as many systems as the per-file
override table files those names under, and that table files the Super Game Boy dumps under `snes`, because the
cartridge runs in an SNES rather than in a Game Boy. The entries the table of systems has for those machines are
recorded `open`, so nothing about them turns on the state yet. Where a core in this state declares for one system the
conjunction has one term, its disjunction spans the whole declaration, and the field reads as it always did — which is
every core reaching that state measured so far: 76 core blocks in the vector corpus, all for one system, counted over
every core block in `vectors/machines/*.json` whose `system_firmware` is `cannot-run-without-firmware` and, per block,
the distinct `system` values of its requirements and their alternatives — or, for a block with no requirement, the
`system` of its `system-firmware-world-knowledge` caveats, which is where the system DuckStation's empty search was for
is serialized. The count moves with the corpus and the property does not, so the property is the one held mechanically:
`tests/test_system_firmware.py` walks the same rule and fails naming the block the day one declares for two systems.
Which images a system's name covers is as fine as the per-file override table makes it — a `.info` files every image
under one `systemname`, so where nothing separates them they are one system's images.

**`core.system_firmware_met` states that system-level verdict on its own**, so a client can tell why a `False`
`requirements_met` is false. `True` where the system runs without firmware, the core carries its own substitute, or
every needing system has an image of its own; `False` as soon as one demonstrably has none; `None` where what is left is
unjudged — and `None` wherever the need itself is not established: an unjudged declaration, or a `system_firmware` of
`null` or `open`. The relation runs one way. A `False` here makes `requirements_met` `False`, and a `True` here does not
make it `True`, because the declaration is judged beside it. A `None` here beside a `True` `requirements_met` is the
expected shape over a system nobody recorded or recorded `open`: the declaration is met, and whether the console needs
an image beyond it is nobody's established answer.

That is the field a client judging an alternatives group by the game's own region reads. `False` says the console has no
usable image of its own, which holds for every region, including one no option lists. `True` or `None` beside a `False`
`requirements_met` says the failure lies elsewhere — in the group's stated regions, or in a required file of the
declaration — and leaves a region no option lists unestablished.

Where the table states something — `cannot-run-without-firmware` in either shape, or `runs-without-firmware` — the core
carries a `system-firmware-world-knowledge` caveat with `system` and `evidence`, the latter being `verified` or
`derived`. It carries provenance and nothing else: the verdict is the field's job, and one fact stated twice is one fact
that can disagree with itself. Its purpose is the boundary atlas draws everywhere — what is on the running machine is
read, and what is written nowhere on it is marked as world knowledge rather than implied.

It does **not** ride an `open` system, and that is the one place the two vocabularies here touch: `open` is both a
`system_firmware` value and an evidence level, and it means the same thing in both — nobody has established the answer.
An open entry therefore has nothing to add beyond the field value already on the core, so no caveat rides it, and `open`
never appears as an `evidence` value. A caveat in atlas is a degradation a client acts on, not a general provenance
note, and one that restates the field beside it would only devalue the ones that carry something to do.

A core's `requirements` list is a conjunction — every entry is needed — and one entry may be a `FirmwareAlternatives`
group, and then what is needed is exactly one of its options: the console region decides which, and each option's
`regions` names the regions whose launch it serves (disjoint across the group, so the pick is never ambiguous). Today
one emulator emits it — DuckStation, whose per-region BIOS keys are read one-per-launch — and everything else stays
plain requirements. The group's own `satisfied` is the honest lift over the region atlas cannot read: `True` when every
option is met, `False` when every option fails, `None` for the mixed group, and `requirements_met` folds it in through
exactly that.

**Some cores open a declaration as a folder, and `declared_kind` says which.** `firmwareN_path` is a bare string with no
type, no other typed field in a `.info` holds the difference, and RetroArch's own presence check is one stat that
answers alike for a file and a directory. The `firmwareN_desc` beside the path does sometimes say it in prose — LRPS2's
reads `'pcsx2/bios' folder` — but a description is what a packager wrote, so atlas does not read it. The answer comes
from a curated table in `atlas/firmware.py` instead, one row per `(core, declared path)`, each read from that core's own
source at the shipped version. LRPS2's `pcsx2/bios` is the first row: the core lists that folder to find out which BIOS
images it has. It is a property of the _declaration_, so it holds when nothing is there, which is the case a consumer
acts on:

- `found: "missing"` with `declared_kind: "directory"` is **create this folder**, not fetch this file. Without the field
  the two are the same word, and the user who has not created the folder is exactly the one who needs the instruction.
- `found: "directory"` there is the right shape and carries no caveat about the shape. The folder is what the core
  lists, so `satisfied` is the verdict about what it _holds_, read the way the core reads it — see
  [What a listed folder holds](#what-a-listed-folder-holds) — while `found` and `present` keep describing the folder and
  `checked` stays `"unknown"`, because no packaged identity belongs to a folder.
- `found: "file"` there is the wrong shape, and it is stated rather than hedged: the core lists that path and a plain
  file has no inside, so `satisfied` is `False` and `firmware-path-not-a-directory` carries the path plus the
  `table_version` that made the call. `checked` stays `"unknown"` — nothing was hashed, because no packaged identity can
  belong to a folder.

Everything the table does not name is `declared_kind: "file"`. That is a default, not a finding — nothing has been read
about such a declaration — and what it buys you is that a declaration with no row answers exactly as it did before the
table existed. The mirror image of the wrong-shape case is `firmware-path-obstructed`: a directory sitting where a
**file** declaration points, which establishes nothing either way and is still not a missing file. It rides every route,
not just the `.info` one, so its message says what was read rather than what the table holds.

### How the emulator finds it — `locating`

`requirements` says which files an emulator wants. `locating` says how it goes looking for them, and the two together
are what a client needs before it can turn a missing file into an instruction. It is world knowledge — read out of the
emulator's own source at a pinned revision, packaged in `atlas/data/core_firmware.json` with a citation per fact, and
never derived from this machine — and it is never `null`: an emulator that is not installed, or whose declaration could
not be read, is still the emulator the knowledge describes.

| `locating`             | what it says                                                                                      |
| ---------------------- | ------------------------------------------------------------------------------------------------- |
| `by-name`              | the emulator opens files by name — the declared or configured names are what it reads             |
| `by-name-then-content` | a configured name is opened first, and a search by content follows only where that file cannot be |
| `unestablished`        | no source was read for this emulator, so which door it uses is unknown                            |

`unestablished` is a claim about atlas, not about the emulator. Something finds the firmware; nobody here has
established what. The requirement list beside that word is a **lower bound of unknown kind** — the declaration,
faithfully reproduced, with no statement about whether those names are what the launch opens.

What it changes for a client is the sentence beside a missing file. Under `by-name` a name is the whole answer: put a
file of one of the names that emulator opens in that place and it finds it, and no other file will do however right its
bytes are. Which names those are is the route's to say rather than the declaration's — a core that tries several
spellings of one image states them beside its requirement, and Beetle PSX below is that case. Under
`by-name-then-content` a missing named file is not yet a failure, because the search by content may still answer it —
which is also why a DuckStation requirement reads "found by the search, not named by any setting": its per-region keys
ship empty, so the half that actually answers is the search, and the requirement names what the search found rather than
what a setting asked for.

The list is three words because three is what something here produces. A value no packaged entry states and no rule
returns would be a branch you could write and never enter, so it is not published — and a word is added the day a
reading needs it, which is a compatible change, rather than kept in reserve, which is not the same thing at all. An
emulator read to search a directory while naming no file whatsoever would be the next word.

SwanStation is the libretro example of `by-name-then-content`, and the one the field was written for. Its deployed
`.info` declares five images and marks every one optional (counting rule: `atlas.core_info.enumerate_firmware` over the
shipped file), so on the declaration alone the answer reads as a core with nothing required. The core opens one name per
console region from its own options — the defaults are `scph5500.bin`, `scph5501.bin` and `scph5502.bin` — under the
frontend's system directory, and accepts whatever sits there if its size is one of three, consulting no table at all.
Only when that file is absent or refused does it list the directory and recognise what it holds against a table of its
own compiled into the binary. So a SwanStation that will not boot is not answered by "one of these five names is
missing", and one that does boot may be booting a file none of them names.

**The answer says so rather than leaving it to the word.** Beside the declared rows — reproduced exactly as the file
states them, `optional` and all — the core carries one further entry for the route itself. The console region decides
which image a launch opens and the shipped `Auto` takes it from the disc, so that entry is an alternatives group with
one option per region, and a launch needs the option whose `regions` contain its own:

```python
answer = inst.firmware_for_system("psx", verify=True)
core = next(c for c in answer.cores if c.core_so == "swanstation_libretro.so")
core.locating                                         # 'by-name-then-content'
[type(r).__name__ for r in core.requirements]         # [..., 'FirmwareAlternatives'] — the declared rows, then the route
group = core.requirements[-1]
[(o.regions, o.file_name, o.checked) for o in group.options]
# [(('ntsc-j', 'ntsc-u', 'pal'), 'a-playstation-bios', 'verified')]
[c.code for c in core.caveats]
# [..., 'firmware-search-candidates', 'firmware-image-identified', 'core-mode-unestablished']
```

Two regions whose launches open the same file under the same reading are **one** option carrying both, which is what a
search find usually is: the directory answers every region it was asked about. Where the region option pins a region
instead, one launch is every launch and the entry is a single unconditional requirement with no `regions` and no
`core-mode-unestablished` beside it. A region has **no option** in exactly two cases. The search could not settle for it
— files of an accepted size were not hashed (`firmware-search-unverified`) or the directory would not list
(`firmware-scan-incomplete`), each naming the regions whose answer rested on that read — and its named file does not
boot: stating the named path as missing would claim an absence over files nobody read. Or its configured name is refused
— a name that would climb out of the firmware root, the refusal naming the key and the value — and the search finds
nothing, so there is no destination to keep. Every other region keeps an option: one whose named file is absent and
whose settled search found nothing keeps the name the core opens, with `firmware-path-names-no-file` saying the
directory holds no image it would take; and one whose name was refused takes the search's find where there is one.
`core-mode-unestablished` names in `regions` only the regions the group actually carries an option for, and in
`unstated` the rest, in the route's order — so a client sees a region the group never answered without collecting it
from the caveats beside it, and where no option was reached at all there is no group and no statement about which of
them a disc selects. The readings behind all of it, and behind both Beetle PSX builds, are in
[how a core locates firmware](research/core-firmware-locating.md).

**Beetle PSX is the other shape, and it is `by-name` with names of its own.** Its deployed `.info` declares five images
and marks the three region ones _required_, and no launch needs three: the core asks for firmware once per load, for one
console region, and walks that region's own list of spellings — three names for Japan, nine for North America, six for
Europe — opening the first that exists. So a directory holding `SCPH-5501.bin` starts it while the declaration spells
`scph5501.bin`, and there is no size gate and no listing anywhere in the route.

The answer is a group again, one option per region, and each option names the spelling that is actually there — or,
where none is, the first name of that region's list, which is the one the core reports as missing on screen. The names
themselves ride the answer, one caveat per list the launch consults:

```python
answer = inst.firmware_for_system("psx", verify=True)
core = next(c for c in answer.cores if c.core_so == "mednafen_psx_libretro.so")
core.locating                                         # 'by-name'
group = core.requirements[-1]
[(o.regions, o.declared, o.file_name) for o in group.options]
# [(('ntsc-u',), 'scph5501.bin', 'SCPH-5501.bin'), (('ntsc-j',), 'scph5500.bin', 'scph5500.bin'), ...]
[c.data["spellings"] for c in core.caveats if c.code == "firmware-name-spellings"]
# [('scph5500.bin', 'SCPH5500.bin', 'SCPH-5500.bin'), ...]
```

Three things about that group are worth reading twice. The **declared rows beside it are `optional`**, including the
three the file marks required: the group is the statement of what a launch needs, and each of those rows is one spelling
of one of its options — left `required` they would read as a conjunction and a machine holding the right image for its
disc would answer `False`. The option carries **no `identity`**, and `satisfied` follows presence alone. This core pins
no image to a name, and the SHA1 it compares after opening one only warns, so a file that differs is booted anyway. That
expected digest is on the `firmware-name-spellings` caveat instead, where it says which image the names are _for_ rather
than what the launch requires. And a **directory** standing at one of those names ends the walk there: the core's
existence test is an open for reading, which succeeds on a directory, so it stops and then reads nothing — the option
names that directory, present and unconfirmed, and the spellings behind it are never reached.

One option can serve every region here too, and for a different reason than SwanStation's: `beetle_psx_override_bios`
(`beetle_psx_hw_override_bios` on the hardware-renderer build) selects a region-free image, which the core tries ahead
of every region list and which serves whichever region the disc turns out to be. Where the selected image is at neither
of its two spellings, `firmware-configured-image-missing` says the configured value names no file and the per-region
options answer instead — with the override's own spellings stated beside theirs, because the launch does try them first.

**PCEE2 and LRPS2 are `by-name-then-content` with a folder in place of a table.** Their one option, `pcsx2_bios`, names
a file inside the `pcsx2/bios` folder each declares, and where it names none the core takes an image off its own
listing: PCEE2's value `auto` takes the first file whose ROMDIR header passes its test, of any size, and LRPS2's default
is the first file of 4 to 8 MiB its listing found passing the same test. Both doors are the folder declaration's own,
described in [What a listed folder holds](#what-a-listed-folder-holds), so no further entry rides beside it: the word
says a missing named file is not the end, and the folder verdict is what answers then.

The word itself moves no verdict: `requirements_met` answers to the requirement list, and a word about how a file is
found can neither satisfy a requirement nor fail one. What the group in that list does is the ordinary thing an
alternatives group does — it folds into `requirements_met` the way DuckStation's always has.

**Asking about one game.** `firmware_for_system` and `firmware_for_core` take an optional `content_path`: the absolute
path the launch is handed, an `.m3u`, a single image or an archive; a relative one raises `ValueError`, as
`launch_command` raises, and the CLI's `--content` refuses it as a usage error. With it, every group the console region
selects — SwanStation's, both Beetle PSX builds', and DuckStation's once a region key names an image — asks the
emulator's own region rule about that game's disc and states the answer beside its options: `region` (`ntsc-u`,
`ntsc-j`, `pal`) and `region_source` — where it came from: the region `setting`, DuckStation's per-path
`custom-property`, the disc's `license` string, its `serial`, or the `emulator-default` NTSC-U all three boot where the
disc places none. The group's `satisfied` is then the one option's whose `regions` hold that region:

```python
answer = inst.firmware_for_system("psx", verify=True, content_path="/roms/psx/Game.m3u")
core = next(c for c in answer.cores if c.core_so == "swanstation_libretro.so")
group = core.requirements[-1]
group.region, group.region_source        # ('ntsc-u', 'license')
group.satisfied                          # the NTSC-U option's verdict
```

An `.m3u` is read the way each emulator reads it, and its first entry is the disc all three decide from. Each rule is
ported, not shared — DuckStation and SwanStation read the licence string first and the serial second, DuckStation
requiring the executable the serial names to exist and matching its prefix by "starts with", SwanStation matching the
leading letters exactly; Beetle reads `SYSTEM.CNF` first, with its own four-character grammar, and the licence second —
so the three can disagree about one disc, and each answers as its emulator boots. This version reads `.cue` sheets, bare
`.bin`/`.img`/`.iso` images, CHDs (version 5, hunks in `cdlz`, `cdzl` or `cdzs`) and PBPs whose first track is raw Mode
2. A PBP's first disc decides; DuckStation and SwanStation refuse one whose `PARAM.SFO` is not `BOOTABLE` or not of
`CATEGORY` `ME`, and one encrypted with Sony's keys, which Beetle PSX decrypts and atlas does not read
(`disc-format-unread` for Beetle, `content-unopenable` for the other two). Under SwanStation and Beetle PSX a `.zip` or
`.apk` answers from the entry RetroArch extracts: the first, by name and ignoring case, whose extension the core claims
— its `valid_extensions`, read off the installed core — written to RetroArch's `cache_directory` or, where that is
empty, beside the archive, and read as content of its own format. A cue sheet extracted without the file it names, and
an `.m3u` without its first disc, is content the core cannot open; a `.7z` or `.zst` is a format atlas does not read;
and DuckStation opens no archive at all. Beetle PSX loads the `.toc` of the content's name from beside it, wherever one
is there, in place of whatever it is handed — a cue sheet, a CHD, a PBP, an `.m3u`, or the entry an archive is extracted
to, looked for where it is written — and atlas does not read the cdrdao `.toc` format, so there its answer is
`disc-format-unread` naming that file. Where `cache_directory` is set to a place atlas cannot locate (`default` or a
relative path), whether such a `.toc` lies beside the entry is unknown, so Beetle's entry answers `disc-unread` with
status `unreadable` — as a cue sheet or an `.m3u` there does under either core, its files looked for beside it. A CHD in
`cdzs` needs a zstd provider — the one `register_zstd_provider` hands over, or `compression.zstd` / `backports.zstd` —
and where the running Python has none, or lacks `lzma` or `zlib` for the other two, the answer says `disc-unread` with
status `codec-unavailable`: the same file reads elsewhere. A CHD that names a parent is read through the parent
DuckStation finds among the files of its folder; SwanStation and Beetle PSX open no such CHD, and SwanStation none in
`cdzs`. Where the region was not decided the group keeps its per-region answer, `region` and `region_source` are `null`,
and `core-mode-unestablished` says why with one of four reasons in place of `region-decided-by-disc`:
`disc-format-unread` (an image atlas does not read, a CHD with `cdfl` hunks and an encrypted PBP under Beetle and the
`.toc` Beetle loads beside the content among them), `disc-unread` (no region came from the image, with its `status`: it
was read and decided nothing, or, extracted into a `cache_directory` atlas cannot locate, it was left unread because
what the core looks for beside it — a cue sheet's or a playlist's files, and under Beetle the `.toc` — cannot be found),
`content-unopenable` (content the emulator itself does not open — Beetle opens no bare `.bin`, SwanStation no `cdzs`
CHD, DuckStation no CHD whose parent its search does not find, and DuckStation and SwanStation no PBP they refuse), or
`region-property-unread` (DuckStation's `custom_properties.ini` is there and would not read, and it can name the
region). A region pinned by a setting is unchanged: a SwanStation option that pins one, in any options file RetroArch
reads for that game, still makes the entry a single requirement, while DuckStation's `[Console] Region` states
`region_source: "setting"` on its group. A region from DuckStation's `custom_properties.ini` rides
`region-property-unconfirmed`: the emulator applies it only where its game list holds the path, and that list is a
binary cache atlas does not read. Without `content_path` every answer is what it was, and the group carries neither key;
DuckStation with no region key set has no group, and stays as it is.

### What a listed folder holds

A folder declaration's `satisfied` is earned the way the core earns its own answer. LRPS2 at the shipped 14d19f8 lists
`<system>/pcsx2/bios` whenever the core has not yet read a `pcsx2_bios` value in this loaded instance (`setting_bios`
empty, `libretro/main.cpp:1801`) — the first `retro_init` after the core is loaded, since the option is read at content
load (`check_variables`, `main.cpp:360-365`, called from `retro_load_game` at `:1926`, after `retro_init` at `:1789`)
and nothing clears it afterwards, so a re-init without unloading skips the listing — non-recursively with
`FileSystem::FindFiles(..., "*", FILESYSTEM_FIND_FILES, ...)` and no hidden-files flag (`main.cpp:1807`), keeps only
files with `4 MiB <= size <= 8 MiB` (`MIN_BIOS_SIZE` / `MAX_BIOS_SIZE`, `main.cpp:1810-1816`; the same constants in
`pcsx2/ps2/BiosTools.cpp:31-32`), and validates each survivor by content with `IsBIOS` (`main.cpp:1818`;
`BiosTools.cpp:325-335`), which reads the ROMDIR header (`LoadBiosVersion`, `BiosTools.cpp:60-173`) — no hash table
anywhere. It needs exactly one image: the first found becomes the `pcsx2_bios` option's default (`main.cpp:1832-1834`),
`LoadBIOS` opens one file (`BiosTools.cpp:281`), and when the configured one is absent `FindBiosImage` returns the first
file passing `IsBIOS` regardless of region (`BiosTools.cpp:241-250`; the fallback `:270-278`). The core itself opens a
configured image with no size filter (`BiosTools.cpp:281-306`, only `filesize > 0`), but a launch through RetroArch
hands it only a name its listing offered, so that name is within the same bounds; the option does not stop the listing —
set, `LoadBIOS` opens the named file rather than the first the listing found, which is
[what a setting names](#when-a-setting-names-the-image). Atlas lists the same folder at its resolved path, stats the
sizes, and reads each file of an accepted size the way the core reads it: the ROMDIR walk `LoadBiosVersion` makes —
performed step for step by `atlas/ps2_bios.py` and asked of the machine seam as `read_ps2_bios_header` — is the verdict,
and the md5 against the packaged identities filed under the `pcsx2/bios/` prefix — 73 of them, a _subset_ of what the
header check accepts — is the name. The curated row states the prefix, the size range, the content read and the option
that can name a file inside the folder (`FIRMWARE_DECLARED_DIRECTORY`, version 6), and the caveats reuse the codes the
DuckStation search already taught you beside codes of their own:

| the folder holds                                                                           | `satisfied`                                  | stated by                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ------------------------------------------------------------------------------------------ | -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| a listing that failed                                                                      | `None`                                       | `firmware-scan-incomplete` (`dir`, `unreadable`) — nothing about contents nobody saw                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| no file of an accepted size — empty, or only other sizes                                   | `False`                                      | `firmware-directory-holds-no-candidate` (`dir`, `core_so`, `need`, `table_version`), with or without `verify`: the size is a stat and the core's own first filter, so it settles it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| files of an accepted size, no `verify`                                                     | `None`                                       | `firmware-search-unverified` (`dir`, `candidates`, `need`, `core_so`) — a content question not asked for content is not answered "yes"; the header check is a content read, and none is made                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| an image by the header check whose bytes the table lists, `verify`                         | `True`                                       | one `firmware-image-identified` per such image, in path order (`path`, `image`, `md5`, `table`, `core_so`, `description`, `zone`, `version`, `date`, `serial`) — all of them, none picked: the core offers them all as option values, up to 127 — the fill loop stops one short of the 128-slot `RETRO_NUM_CORE_OPTION_VALUES_MAX` to leave room for the terminator (`main.cpp:1828`, `:1833`; `libretro.h:6394`)                                                                                                                                                                                                                                                                                                                           |
| an image by the header check whose bytes the table does not list, `verify`                 | `True`                                       | `firmware-image-unlisted` (`path`, `description`, `zone`, `version`, `date`, `serial`, `md5`, `table`, `core_so`) — the table lists what `System.dat` lists, a subset of what the check accepts, so this is an image the core offers, named by its own header; `md5` is the digest when taken and `""` when not, and `table` is the packaged table's version it is absent from when `md5` is non-empty — with `md5` empty the table was not consulted                                                                                                                                                                                                                                                                                       |
| an image by the header check whose bytes could not be hashed, `verify`                     | `True`                                       | `firmware-image-unlisted` with `md5` empty, worded without a table lookup nobody made, beside `firmware-unreadable` (`path`) for the digest that was not taken — a digest the seam could not produce is a read failure beside a header that came back, never bytes the table does not know; the header is the verdict and stands, and what the table calls the bytes stays unestablished                                                                                                                                                                                                                                                                                                                                                    |
| accepted sizes, `verify`, every one read and none passes the header check                  | `False`                                      | `firmware-directory-holds-no-image` (`dir`, `candidates`, `paths`, `core_so`, `table_version`) — each file was read the way the core reads it and fails the one content test the listing makes; `candidates` counts them and agrees with the same key on `firmware-search-unverified`, since every file of an accepted size was read, and `paths` names them, sorted and joined with `", "`, the shape `firmware-scan-incomplete` gives its `unreadable`; a rejected candidate whose digest could not be taken keeps this verdict and adds `firmware-unreadable` (`path`) beside it — a read failure beside a header that came back, stating that the one thing the digest could have added, a table hit the header denies, was not checked |
| a candidate whose bytes the table lists and whose header does not read as a BIOS, `verify` | `None`, unless another candidate is an image | `firmware-image-contradicted` (`path`, `image`, `md5`, `core_so`, `table`, `table_version`) — two reads over one file disagree, and neither is taken over the other                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| a candidate whose header read did not come back, `verify`                                  | as the rest                                  | `firmware-unreadable` (`path`) per such file — the ROMDIR read the core's own test makes did not come back, so nothing is stated about the file, whatever its digest matched; with nothing else passing the check the verdict is `None`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |

`image` is the table's own name for the content (`ps2-0200e-20040614.bin`) whatever the file is called: the core accepts
any name, so the name is by bytes. `table` is the packaged table's schema version (its `_meta.version`). `description`
is the label the core builds from the fourteen-byte `ROMVER` string and the `EXTINFO` serial and shows as the
`pcsx2_bios` option's label (`main.cpp:1819`, `:1829`; the format at `BiosTools.cpp:147-155` — the zone left-justified
in seven, `v` major.minor, the date as day/month/year, two spaces, `Console` or `Devel` or nothing, the serial), and
where the file is shorter than the walked table says, the core's truncation suffix follows (`BiosTools.cpp:165-170`), so
the field can end in `50%`; `zone` is the word the zone letter maps to (`BiosTools.cpp:117-133`), `version` is
`major.minor`, `date` is `year-month-day` in the version string's own order, and `serial` is the `EXTINFO` string, empty
where the walk met none. Several images are more choice, not a conflict and not "better". `requirements_met` follows
`satisfied` as it always has, and `hash_checked` says whether `verify` ran.

A distribution may link the folder onto an ancestor — RetroDECK links `pcsx2/bios` onto the BIOS root — and then the
listing at the resolved path sees every other system's dumps too. That is why the size test comes first, as it does in
the core: a 512 KiB PlayStation image is dropped by its stat before a byte of it is read. `path` is the resolved
destination and `declared` the declaration as spelled, so on RetroDECK `path` for `pcsx2/bios` is the BIOS root itself.

#### When a setting names the image

Once `pcsx2_bios` holds a name, the folder verdict answers a question the launch no longer asks. `check_variables` reads
the option and writes it to `Filenames/BIOS` (`main.cpp:360-365`), `FullpathToBios` joins it onto the folder with
`Path::Combine` (`Pcsx2Config.cpp:994-1000`), and `LoadBIOS` opens that one path (`BiosTools.cpp:281`). The setting does
not replace the listing — `retro_init` runs it whenever the core has not read a value yet, to fill the option's own
values — it replaces the listing's verdict. Those values are the whole of what the option can hold: the core declares
none of its own (`libretro/libretro_core_options.h:117-128`) and fills them with the bare names of the files its listing
keeps — 4 to 8 MiB and passing `IsBIOS`, the first of them the default (`main.cpp:1813-1834`) — and RetroArch hands a
core a stored value only where it matches one the core declared (`core_option_manager.c:1031-1053`, the guard at
`:1037`, at `a79435a`). So a stored name the listing would not produce never reaches the core, and the launch reads the
default instead: the first image the listing kept. Where RetroArch keeps the value is the ordinary options chain: the
per-core `.opt` unless `global_core_options` is on, then the global options file. Reading the per-core file means
knowing the core's `library_name`, which lives in the binary, so a core that cannot be queried states `core-unqueryable`
and the global file is the whole of what was read — unless there is no per-core directory at all, in which case there
was nothing to miss and nothing is said.

The states the option can be in:

| the option                                                          | the requirement                                                   | stated by                                                                                                                                                                                                                                                       |
| ------------------------------------------------------------------- | ----------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| names a file that is there, of 4 to 8 MiB, passing the header check | that file: `declared_kind: "file"`, `path` the joined destination | `firmware-image-configured` (`core`, `key`, `name`, `options_file`) — `declared` stays the `.info`'s folder path, because the declaration is still the folder and only the name came from a setting; `contents_satisfied` is absent, since no folder was judged |
| names a file that is there, without a content check                 | that file, `checked: "unchecked"`, `satisfied` `null`             | `firmware-image-configured` — whether the core offers it turns on its header, which nobody read                                                                                                                                                                 |
| names a file whose header read did not come back                    | that file                                                         | `firmware-image-configured` beside `firmware-unreadable` (`path`) — whether the core offers it is unestablished, so the name stands                                                                                                                             |
| names a path that will not stat                                     | still that path, `found: "inaccessible"`                          | `firmware-image-configured` beside `firmware-path-inaccessible` — whether anything the core would offer is there is unestablished, so `satisfied` is `null`                                                                                                     |
| names a file of another size                                        | the folder                                                        | `firmware-configured-image-not-offered` (`core`, `key`, `name`, `dir`) — the size is a stat, the listing's first test, so it settles this with or without `verify`                                                                                              |
| names a file that is there and fails the header check               | the folder                                                        | `firmware-configured-image-not-offered`                                                                                                                                                                                                                         |
| names a directory, a hidden name, or one carrying a separator       | the folder                                                        | `firmware-configured-image-not-offered` — the listing offers bare names of unhidden files only, so none of these is ever a value, and nothing is composed                                                                                                       |
| names a file that is not there                                      | the folder                                                        | `firmware-configured-image-missing` (`core`, `key`, `name`, `dir`) — not offered either, but stated as the stale name it is                                                                                                                                     |
| is unset or empty                                                   | the folder                                                        | nothing — `retro_init` fills this option's _default_ from the folder it just listed (`main.cpp:1832-1834`), and a default is not a stored value                                                                                                                 |

`checked` on the named file is the packaged prefix table's answer about its **bytes**, never about its name: the core
takes any name inside the folder. `verified` where `pcsx2/bios/` lists them, `unrecognised` where it does not, `unread`
where they would not come back, and `unchecked` without a content check. `unrecognised` means _bytes the packaged table
does not know, and the core opens them regardless_: the header check passed them when the listing offered the name, and
the table is no part of that offer, nor of the open (`LoadBIOS` loads the configured file whatever its header reads as,
the ROMDIR walk at `BiosTools.cpp:294` having its return discarded). None of this moves where a download goes: a
`needs`/identification answer still names the declared folder as the destination, because that is what the core declares
and a setting does not change it.

The core's own code, read without RetroArch in front of it, would follow more than that: `Path::Combine` joins any value
onto the folder, a directory at the name passes the core's stat (`path_is_valid`, `BiosTools.cpp:270`), and the header
has no say in the open. atlas still carries that reading — composing a separator literally, refusing a value that leaves
the firmware root with `firmware-path-escapes-root`, stating a directory as `firmware-path-obstructed` — but no shipped
row reaches it, because both cores that read this option offer only what their listing accepts.

**PCEE2 reads the same option, and offers only what its listing accepts too.** PCEE2 is a port of current PCSX2 that
RetroDECK ships without its `.info`; its packaged declaration names the same folder, and its row differs from LRPS2's in
two ways (`WizzardSK/pcee2-libretro@340ce04`). Its listing filters by **no size** — every file in the folder goes to the
header check (`Libretro.cpp:640-657`, `:660-680`) — so "nothing to read" means an empty folder, a 2 MiB image the header
check passes is an image, and a stored name is never turned away for its size. And its option has a value that names no
file: `auto`, the default, asks for the listing and composes no path, and is answered as an unset option is. Its values
are `auto` plus the bare names of the files that listing accepts, filled at every core load, so every other row of the
table above holds for it as it does for LRPS2.

**Why is `satisfied` `None`?** Every route to it, in one place:

| route                                                                                     | `found`        | `checked`        | what says so                       |
| ----------------------------------------------------------------------------------------- | -------------- | ---------------- | ---------------------------------- |
| the destination could not be looked at                                                    | `inaccessible` | `None`           | `firmware-path-inaccessible`       |
| a directory sits where the core reads a file                                              | `directory`    | `unknown`        | `firmware-path-obstructed`         |
| a known identity, and `verify` was not passed                                             | `file`         | `unchecked`      | `hash_checked: false`              |
| a known identity whose bytes could not be read                                            | `file`         | `unknown`        | `firmware-unreadable`              |
| an archive identity whose bytes differ                                                    | `file`         | `not-comparable` | `firmware-identity-not-comparable` |
| a listed folder with candidates, and `verify` was not passed                              | `directory`    | `unknown`        | `firmware-search-unverified`       |
| a listed folder whose candidate the table names and the header check denies, none passing | `directory`    | `unknown`        | `firmware-image-contradicted`      |
| a listed folder whose candidates' header reads did not come back, none passing            | `directory`    | `unknown`        | `firmware-unreadable`              |
| a listed folder that could not be listed                                                  | `directory`    | `unknown`        | `firmware-scan-incomplete`         |
| a configured image, and `verify` was not passed                                           | `file`         | `unchecked`      | `hash_checked: false`              |
| a configured name atlas could not stat                                                    | `inaccessible` | `None`           | `firmware-path-inaccessible`       |
| a configured image whose bytes the packaged prefix does not list                          | `file`         | `unrecognised`   | `firmware-image-configured`        |
| a configured image whose bytes could not be read                                          | `file`         | `unread`         | `firmware-unreadable`              |

Nothing else reaches `None`. A file the table does not cover is `True` (nothing further can ever be established about
it), a missing destination or a wrong shape is `False`, and a folder holding nothing of an accepted size, or nothing
that passes the core's own header check, is `False`.

A file a folder declaration's read accounted for — an image by the header check, a candidate the table names and the
check denies, or one whose bytes it could not read — is claimed by that declaration and stays out of `unclaimed`, stated
once by the read that saw it. The claim is by resolved path, so a listed entry that is a link into another directory
claims its target, while the caveat names the entry the listing saw — the name the core lists and opens through the
link. A candidate that fails the check and matches nothing under the row's prefix is claimed by nobody, so the unclaimed
scan states it wherever that scan reaches — and identifies it against the whole of each packaged table, which may know
it under another prefix.

`unclaimed` never lists dot-files — the scan globs each directory and a wildcard does not match a leading dot, so
tooling residue like `.directory` stays out of the answer by design (a core that _declares_ a dotted path still gets its
requirement: declarations are resolved, never globbed).

### A file reached through a link

`path` is where the bytes are once every link on the way is followed, on every route that resolves a named place. A link
inside the firmware root has always been read that way — RetroDECK links `pcsx2/bios` back onto the root, and a
declaration through it states the file at the root. A file at the declared place that is a link **leading out of the
firmware root** is read the same way: a client that keeps firmware in a store of its own and links each file into place
gets a requirement whose `path` is the link's target, with `found`, `checked` and `satisfied` judged at the target,
where the core reads it. The core then carries `firmware-file-linked-outside-root`, because nothing else in the answer
says the file lives outside the tree.

The two routes that find a file by **listing** a directory are the deliberate exception: they state it under the entry
they listed — the name the core lists and opens through the link — while its bytes are still read at the target. One is
the LRPS2 folder listing, whose contents are not requirements but statements beside the folder's requirement
(`firmware-image-identified` and its siblings, under their `path` key); the other is SwanStation's directory search,
whose pick is a requirement option with that entry as its `path`. DuckStation's directory search, on its standalone
card, states its pick under the listed entry the same way, but carries no link statement. So pair a link statement with
what it is about by `link` on the two libretro listing routes and by `target` everywhere else:

| where the link was met                                                       | rides      | the stated path is | data                                                    |
| ---------------------------------------------------------------------------- | ---------- | ------------------ | ------------------------------------------------------- |
| a declared file (a `.info` row)                                              | the core   | `target`           | `core_so`, `declared`, `need`, `root`, `link`, `target` |
| a file a core option names (LRPS2's `pcsx2_bios`, SwanStation's region keys) | the core   | `target`           | `core_so`, `declared`, `key`, `link`, `target`          |
| a name in a core's own list of spellings (Beetle PSX)                        | the core   | `target`           | `core_so`, `declared`, `link`, `target`                 |
| a candidate the LRPS2 folder listing keeps                                   | the core   | `link`             | `core_so`, `link`, `target`, `need`                     |
| a candidate SwanStation's directory search keeps                             | the core   | `link`             | `core_so`, `link`, `target`, `dir`                      |
| a file in the tree that nothing claims                                       | the answer | `target`           | `link`, `target`                                        |

`link` is the place the core opens, inside the root; `target` is where the chain ends. Each row carries the keys its
route's other statements carry — the first three are the keys `firmware-path-escapes-root` carries on that route — so a
consumer finds the subject under the same keys whether the name was followed or refused. Whether a link leaves the root
is decided on two ends — the directory the name lies in, and where the chain ends — so a link to another name inside the
root that links out from there is one link out, with `link` the declared place. An identification hands requirements
back without their core, so it carries each such statement whose `target` is the `path` of a requirement in its answer,
whatever that requirement's system source — and none about a file it does not hand back. It never hands back a listing's
file, so there the match is always on `target`.

**One link can be named once per route that read it.** Beetle PSX opens `scph5501.bin` as a declared `.info` row and
again while walking its own spellings; SwanStation opens it as a declared row, through its region key, and as a
candidate of its directory search. Each read states the link with its own keys, so the same `link` may appear two or
three times on one core. Match on `link` rather than counting statements.

A link whose target is gone is a file the core cannot open: `found` is `missing`, `path` names the target as the place
the bytes belong, and `satisfied` is `False` for a required file — never a refusal. A target that is a directory answers
what a directory at any file answers, `firmware-path-obstructed` at the target. In both cases the link statement rides
beside it.

What leaves the root through a **directory** is still refused as `firmware-path-escapes-root`: where the chain ends
outside the root and the directory the name resolves into lies outside it too — a `../` climb, or a declared path whose
directory is linked out of the root. A file in such an outside directory that links back into the root resolves inside
it and is answered there, as it always was. A folder a core lists — LRPS2's `pcsx2/bios` — linked out of the root is
refused as well, because that folder is the directory part of every file the core opens below it. The unclaimed scan
follows a file link in the tree the same way: an entry nothing claims is listed under its target, with the answer-level
statement naming the link it was met as, and the scan still lists no directory outside the root. A standalone emulator
has no firmware root to leave, so the places its answers name follow links wherever they lead — its directory search's
pick, as on SwanStation's, is stated under the listed entry — and carry no such statement.

### What an unclaimed file says about itself

With `verify`, each entry's bytes are looked up in **every packaged table atlas carries** — the libretro `System.dat`
table and DuckStation's own BIOS table — in one pass over the tree. Where both know them the `identity` is the libretro
one, because that table pins a `sha1` and the names the content goes by while a content-keyed emulator table pins
neither; the other table's reading is not lost, it states its own `concerns` entry. DuckStation's table is consulted
only for a file whose size is one of the three the emulator accepts, which is its own first filter — and no second hash
is paid for it, since the md5 the libretro lookup needs is the md5 that table matches on.

Three fields carry what was found, and all three are `None`/empty without `verify` and for bytes no table knows:

- **`description`** — the table's own name for the content, for a person to read. One rule, the identity's: the table
  that states the identity states this too. The libretro table's is the names the content goes by joined with `", "`
  (`"scph5501.bin, scph7003.bin"`); DuckStation's is the row's own description (`"DTL-H1100 (v2.2 03-06-96 D)"`), which
  names no file, because that emulator names none.
- **`console`** — the system the bytes belong to, **never inferred from the file name**, which is the one thing not to
  be trusted about a file nobody declared. Two sources state it: an emulator table's size class, which is a console (of
  DuckStation's three, 512 KiB is `psx`, 4 MiB is `ps2` and 3.9 MiB is `ps3`), and the system attribution of the
  declarations that name the content — every installed core whose own declared path the table pins these bytes for,
  which is the same path-then-base-name reading the requirement route makes of that declaration. Exactly one system has
  to result. Two or more make it `null`, because a file two machines claim is not a file one of them owns, and a core
  whose `.info` states no `systemname` at all contributes none (`_unknown` is a fact about that core, not a machine).
- **`concerns`** — the installed emulators these bytes matter to, sorted, without duplicates. `recognises` means the
  emulator's own recognition table holds them, so it would know the file by content wherever its search reaches
  (DuckStation). `declares` means a libretro core's `.info` declares a name the packaged table pins these bytes for, so
  the bytes are what that declaration asks for. An emulator whose card carries no table of its own never appears — Cemu,
  PCSX2, melonDS and xemu name their files outright, and what they want is stated by their own entries.

**An entry here states what is known about a file and satisfies nothing.** No requirement is answered by it and no
`requirements_met` moves: the file carries a name nobody declared, which is what puts it in this list, and a `declares`
concern is a statement about the bytes rather than about a core having what it needs. So a PlayStation dump filed by
hand reads:

```python
UnclaimedFile(
    path="/mnt/sd/retrodeck/bios/psx-devkit.bin",
    identity=FirmwareIdentity(md5="ca5cfc...", sha1=None, size=524288, kind="file"),
    description="DTL-H1100 (v2.2 03-06-96 D)",
    console=("esde", "psx"),
    concerns=(Concern(emulator="DUCKSTATION", relation="recognises"),),
)
```

A core's requirement list is what its `.info`'s own `firmware_count` enumerates — RetroArch reads `firmware0_…` up to
`firmware<count-1>_…` and nothing else, so a `.info` without a readable count declares no firmware at all however many
paths it lists, and a path past the count is never asked for. Where the file and that enumeration disagree the core
carries a `firmware-declaration-unread` caveat naming the keys the emulator does not take, and its message says why for
each: a slot past the count or without one, a spelling RetroArch never composes (`firmware_path`, `firmwareA_path`,
`firmware00_path`), or an empty value it discards. No `firmware…path` key is ever dropped in silence — it is read or it
is stated. A declared path is composed with the firmware root the way RetroArch composes it, which has no special case
for an absolute one: `firmware0_path =
"/etc/passwd"` lands at `<root>/etc/passwd`. Read `req.path`, never re-join
`req.declared` yourself.

The two axes never merge: `need` is what the emulator asks for, `checked` is what the machine says. `"unchecked"` means
_we did not look_ (you passed `verify=False`); `"unknown"` means _we looked and cannot tell_ (no packaged identity for
this file); `"unrecognised"` means _we read the bytes and the emulator's own table has no row for them_;
`"not-comparable"` means _we looked, the bytes differ, and that decides nothing_; `"refused"` means _the emulator will
not open this file at all_, which a stat settles and no other value carries by itself; `"unread"` means _we asked for
the bytes and they did not come back_, which is a statement about atlas's read and none about the emulator's.
`"unknown"` and `"unrecognised"` are the two easy to run together, and they part company over what is beside them:
`"unknown"` **with no identity** is a file nothing can ever be established about, so `satisfied` is `True` — beside an
identity it is now only the shape cases below, where `satisfied` is `None`, `False` or the folder's own verdict — while
`"unrecognised"` is a reading that came back without a name, so `satisfied` is always `None`. The last one is for the 24
packaged identities that are archives rather than dumps — MAME romset zips, plus data packs and program jars released
and versioned with the project that builds their core — whose whole-file hash pins one packaging of one version, so a
difference from it is the ordinary state of a correct file. `req.identity.kind` says which kind an identity is before
you ask for verification, and the `firmware-identity-not-comparable` caveat that rides with the value carries
`archive_reason` (`romset` or `core-bundled`), the word to show instead of calling the file broken, plus
`table_version`, the version of the curated list that made the call. **Never render `not-comparable` as a failure**: it
is a withheld verdict, `satisfied` is `None`, and an exact hit on such a file still answers `verified`. Render
`requirements_met` as your traffic light: `True` only when everything required is there and nothing established
contradicts it, `False` when something is missing or has wrong bytes — or when the core's system cannot start without an
image and none of the ones it declares is in place — and `None` when it could not be established. Never coerce `None` to
green.

The per-file `checked` beside that light is the comparison's own statement, and every value pins what `satisfied` may be
beside it — the pair is what you render for one file:

| `checked`        | `satisfied`                                                                                          | what it says                                                                                                                                                                                                                                                                                                                                                | what it does not say                                                                                                                                                          |
| ---------------- | ---------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `verified`       | `True`                                                                                               | the bytes were compared with the packaged identity and match — this file is the right one                                                                                                                                                                                                                                                                   | that the core can start: one file is right, and `requirements_met` is the verdict over the whole declaration                                                                  |
| `mismatch`       | `False`                                                                                              | a file is there and its bytes are not the pinned ones — the one value that means _present with the wrong bytes_, and it appears only when `verify` ran (`hash_checked: true`)                                                                                                                                                                               | that the file is absent — `present` is `True`; a missing file is never `mismatch`, it is `null`                                                                               |
| `unchecked`      | `None`                                                                                               | a packaged identity exists and the bytes were not compared with it, because `verify` was not passed (`hash_checked: false`)                                                                                                                                                                                                                                 | that anything is wrong, or that anything is right — a file under the right name is there, and the verdict costs one `verify=True` query                                       |
| `unknown`        | `True` for a file with no identity; `None`, `False` or the folder's verdict in the shape cases below | no packaged identity exists to compare against (`identity` is `None`), so a file under the right name is all that can ever be established and `satisfied` is `True` with nothing hashed — the same value rides the shape cases below, where the shape answered instead of the bytes. Bytes that were asked for and did not come back are `unread`, not this | that the bytes were checked, and that `True` beside it is an all-clear — nothing was compared; it is not a failure either                                                     |
| `not-comparable` | `None`                                                                                               | the bytes differ from the pinned ones and the identity is an archive, so the difference settles nothing (see above)                                                                                                                                                                                                                                         | that the file is wrong — never render it as a failure; an exact hit on the same file still answers `verified`                                                                 |
| `unrecognised`   | `None`                                                                                               | the bytes were read and the emulator's own table has no row for them (`identity` is `None`, `hash_checked: true`) — DuckStation's search is where it appears, and that emulator boots such an image saying "Using an unknown BIOS"                                                                                                                          | that the file is wrong, and that it is right — the reading came back without a name, which is why it is not `unknown`'s `True`                                                |
| `refused`        | `False`                                                                                              | the emulator will not open this file at all and the launch boots nothing from it — DuckStation's size gate is the case, a named image whose size is none of the three it loads (`identity` is `None`)                                                                                                                                                       | that the bytes are wrong: none were read. a stat settles it, so it is the one value here that by itself fails a present file without `verify`                                 |
| `unread`         | `None`                                                                                               | the bytes were asked for under `verify` and did not come back, so the comparison never happened — it says nothing about whether the emulator can read them, since the read that failed is atlas's own                                                                                                                                                       | that the file is wrong or right: nothing was compared. An `identity` rides it where a table pins one for the declared name, and is `None` where the table is keyed by content |
| `null`           | `False` when missing, `None` when inaccessible                                                       | nothing is at the destination, or the path could not be looked at — `found` is `missing` or `inaccessible` — so there were no bytes to compare                                                                                                                                                                                                              | that a check failed: nothing was checked; read `found` to tell _not there_ from _could not look_                                                                              |

The shape cases `unknown` also rides, each with the `satisfied` the shape established:

- a directory where the core reads a file — `None` (`firmware-path-obstructed`);
- a file where the core lists a folder — `False`: the wrong shape, so nothing inside it is reachable;
- a listed folder — the verdict on what it holds, `True`, `False` or `None` (see "What a listed folder holds" above).

### Some of it is the distribution's, not the user's — `supplied_by`

A firmware root holds more than dumps a user put there. RetroDECK's RetroArch component prepare copies whole trees into
it — Dolphin's `Sys` folder, blueMSX's machine ROMs, the PPSSPP assets, ECWolf's data pack — and `dolphin_libretro.info`
declares one of them (`dolphin-emu/Sys/codehandler.bin`) as **required** firmware. No firmware library has that file.
`supplied_by` is set exactly where the bytes at the destination are the bytes the distribution ships:

```python
req.supplied_by.distribution   # 'retrodeck' — who would put it back
req.supplied_by.label          # 'RetroDECK' — the same distribution, spelled for a person to read
req.supplied_by.source         # the shipped file on this host, the one that was hashed
req.supplied_by.card_version   # the revision of the packaged copy list that named the pair
```

`label` is the one of the four you only render — "provided by RetroDECK", never a string to compare; `distribution`
stays the key, and both serialize (see [The name to show a person](#the-name-to-show-a-person--label)).

**Two consequences for a client that offers to delete or replace firmware.** Such a file is restored by the
distribution's own component prepare — the repair is a component reset, not a download, and for the file this started
with no library carries it at all. And it is never the user's to lose: a "remove this BIOS" action over it throws away
part of the installation, which is the sighting the field exists for.

It is stated whether or not you passed `verify`, because the question is _whose file is this_ rather than _are the bytes
right_, and it is bounded: only a destination the copy list covers is ever hashed. It is a third axis and never a value
of `checked` — on a RetroDECK, `ecwolf.pk3` is `supplied_by` RetroDECK **and** `not-comparable`, and both statements
stand.

`None` claims nothing at all, and it is the ordinary value: the file differs from the shipped one (it is the user's,
whatever it is), no entry covers this destination, or atlas has read no copy step for this distribution — RetroDECK is
the only one so far, so every other arrangement answers `None` throughout. Two caveats say the question was asked and
could not be answered, one per side of the comparison — neither `None` may be read as "the user's file":

| caveat                                | what it means                                                                                        | which file could not be read |
| ------------------------------------- | ---------------------------------------------------------------------------------------------------- | ---------------------------- |
| `firmware-supplied-source-unreadable` | the shipped copy could not be read — no deploy, an unreadable tree, or bytes that will not come back | the distribution's           |
| `firmware-unreadable`                 | the file at the destination is there and its bytes will not come back                                | the one at `req.path`        |

The first carries `path` (the destination) and `source` (the shipped file in the distribution's own spelling); the
second carries `path` alone. `firmware-unreadable` is the same code the identity check uses for the same fact, and it is
stated once per requirement however many routes tried to read those bytes — so it also appears without `verify`, over
files the packaged table has no identity for, `codehandler.bin` above among them. There the provenance check is the only
route that reads those bytes at all, so the failure is stated with nothing to check it against: `supplied_by` stays
`None`, and the caveat is what says why.

**A third `None`, and the one that tells a client what to do: the installer fills the directory.** EmuDeck places
nothing into the firmware root from a tree of its own — it downloads an archive and unpacks it into that root, with no
checksum in the script and none of the archive's members named in it. So there is nothing on the machine to hash
against, `supplied_by` stays `None`, and what atlas can state is about the **directory** instead.
`firmware-installer-download` rides on the **core** and carries `dir` (the directory, on this host), `distribution`,
`url`, `card_version` (the revision of the packaged table) and `revision` (the release of the distribution its citations
were read at — the reading is the whole warrant here, since nothing on the machine confirms it):

```python
core.caveats        # 'firmware-installer-download' → the tree below `dir` is the installer's to fill
```

Read it as: a file present below `dir` is of unestablished provenance rather than the user's own dump, and a declared
file missing below `dir` is one the installer fetches rather than one to go and find — **under the step's own
condition**, which for EmuDeck's PPSSPP tree is that the directory is empty when the step runs. A directory holding
anything at all is skipped, so a half-filled tree stays half-filled and the missing file is not fetched after all. That
condition is recorded in the packaged table and is not a data key, so this paragraph is where a contract reader learns
it; a client that wants to act on it reads `atlas/data/distribution_downloads.json`.

Read it as nothing more — it is not a weaker `supplied_by`, it says nothing about any particular file's bytes, and it is
not a promise that the fetch has run or will. It is stated once per core and directory, whether or not a file is there,
and only for a core that declares something below such a directory. An unclaimed file under the same tree is listed as
unclaimed exactly as before: the unclaimed scan is about files nothing declares, and this statement is about a directory
something declares into.

The download flow runs off content, not names:

```python
ident = inst.identify_firmware(md5=server_row["md5_hash"])
ident.known_as                     # every name this dump is known under
for req in ident.requirements:     # every destination on THIS machine that wants it
    place_file_at(req.path)        # a file to write, or a folder to write into — req.declared_kind
```

A destination has the shape the declaring core opens, and `req.declared_kind` is which: `"file"` is a path to write,
matched because the packaged table pins these bytes for the name that core declared. `"directory"` is a folder to write
_into_ — LRPS2 declares `pcsx2/bios` and no file in it, lists the folder and validates each survivor of its size filter
by that file's ROMDIR header, so the name inside is yours and atlas states none. Such a requirement is matched because
the packaged table files this content under the prefix the folder's curated row states. It carries no `identity` for two
reasons at once: the core recognises an image by its header rather than by any name, and atlas looks an identity up by
the declared path, which for a folder names no table entry to find. Where you want a conventional name anyway, take a
basename from `known_as`. `found: "missing"` on one of these is the folder to create, not a dump to go looking for.

Two things not to read into such a requirement. `satisfied` is the verdict about what the folder **already holds**,
never about the file you are about to put there — this question always asks without a content check, so it is `false`
for a folder that is absent, holds nothing of a size the core accepts, or has a plain file sitting where the core lists
a folder, and `null` wherever atlas established nothing: the path could not be looked at, the folder could not be
listed, or it holds candidates whose bytes nobody read. A `false` there is never a reason not to place your file. And
where one content has both a folder destination and a file destination that falls **inside** that folder, the two are
one write, not two: place the file under its declared name and the folder destination is served by the same copy.

Pass at least `md5` or `sha1`: a size is not an identity, and a request carrying only one is answered with an empty
identification plus `firmware-content-unstated` rather than an exception. Two more codes sit next to it when `identity`
comes back `None`: `firmware-content-unidentified` (the packaged table does not cover this content — a normal answer)
and `firmware-content-contradictory` (the table knows a digest you passed, and the entry it names disagrees with
something else you passed — check your own values, not the table). Each caveat's `data` carries every field you stated,
so you can see which one was rejected.

An answer with no requirements says which kind of empty it is, and the code is the branch — never the message:

| caveat                         | what it means                                                 | what to do                                      |
| ------------------------------ | ------------------------------------------------------------- | ----------------------------------------------- |
| `system-unknown`               | the system asked is not held here — `resolution` is `unknown` | check your vocabulary (RomM slug vs ES-DE name) |
| `no-firmware-declaration`      | read, and nothing declares it — an established absence        | nothing needed                                  |
| `no-firmware-requirement`      | declared, but nothing became a requirement                    | read `core.refused` and the core caveats        |
| `firmware-declaration-unknown` | atlas could not establish what is declared                    | treat as unknown; never as "nothing needed"     |
| `system-directory-cleared`     | the key is set to nothing, so the root is per-run             | name content, or fix the config                 |

These are **answer-level** codes, in `answer.caveats`. Two facts about an individual emulator live on the entry instead,
in `core.caveats`: `core-not-installed`, and `standalone-unsupported` for one that is here but whose rules are not
covered (`declaration="unsupported"`). A system whose only emulator is standalone therefore answers
`firmware-declaration-unknown` at the top and carries the reason on the core — branch on both collections.

An answer's own caveat list states an identical observation once, whichever entry made it; each entry keeps its own
`core.caveats`. Where a catalogue names one core under two entries — RetroDECK 0.10.9b's ES-DE catalogue lists ps2 with
two of its commands on `pcsx2_libretro.so`, labelled `LRPS2` and `PCSX2`
(`components/es-de/share/es-de/resources/systems/linux/es_systems.xml` in the Flatpak) — each entry answers its own
rows, and a caveat the second entry would add to `answer.caveats` with the same `code` and `data` as one already there
is dropped, the first occurrence kept.

A per-system or per-core answer whose emulators were all read and declare nothing carries no such caveat: each entry
says it itself with `declaration="read"` and an empty requirement list, which is the honest "needs nothing".

**An absent `system_directory` is not one of these.** RetroArch seeds `system` under its config tree before reading any
config, so atlas resolves the key's absence to that directory and answers in full — the same directory the placement
route has resolved since it started answering for cores rooted there. Only a key set to blank or the literal `default`
refuses, because what a core is handed then depends on the run: with content loaded RetroArch passes the content's own
directory, and a firmware question names no content.

Two more say a directory could not be read, and both mean the answer is narrower than the machine:

| caveat                        | what it means                                    | what to do                                                                                                                                                                                               |
| ----------------------------- | ------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `core-enumeration-incomplete` | the core directory could not be listed           | the core list is what was visible, not what is shipped                                                                                                                                                   |
| `firmware-scan-incomplete`    | a scanned firmware directory could not be listed | `unclaimed` is partial; do not read it as a clean tree — and a listed folder that could not be listed answers `None`, while a BIOS search that could not list its directory states no requirement at all |

`core-enumeration-incomplete` carries `data["path"]`, the directory that could not be read. `firmware-scan-incomplete`
carries `path` from the unclaimed scan, and `dir` plus `unreadable` from a folder declaration's listing or a DuckStation
search — the directory asked for, and the places the walk stopped short at, as a list.

The firmware caveats spell their multi-valued keys as JSON arrays, the same rule the save side follows (see
[The values inside `data`](#the-values-inside-data)): `regions` on `firmware-path-names-no-file`,
`firmware-search-unverified` and the region-conditional `core-mode-unestablished`, which carries `unstated` beside it;
`declared` on `firmware-declaration-unread`; `paths` on `firmware-directory-holds-no-image`; `unreadable` on
`firmware-scan-incomplete`; `files` on `core-without-systemname` and `system-assignment-derived`; `cores` on
`system-assignment-may-hide-cores`; and `database` on `core-without-systemname` and `system-assignment-derived`, which
carries the systems atlas parsed out of the `.info` rather than that field's own pipe-joined spelling. One key here is
deliberately not machine-readable and never will be: `description` on `firmware-image-identified` and
`firmware-image-unlisted` reproduces the core's own format string (`BiosTools.cpp:147-155` at 14d19f8) with its column
padding intact, for rendering to a person. The fields beside it — `zone`, `version`, `date`, `serial` — are the
machine-readable halves.

## Answers as plain JSON

Every answer type has one canonical serializer — the same code the conformance vectors assert:

```python
from atlas import savefile_placement_contract, firmware_contract, health_contract, installation_contract
json.dumps(savefile_placement_contract(placement))
json.dumps(health_contract(inst.health()))   # what installation_contract() puts under 'health'
```

Structured fields in these dicts are contractual; prose (`sources`, caveat messages) is deliberately absent. An
aggregate answer has no serializer of its own — `installation_answers_contract` composes the label with whichever of
these you asked for, so a labelled answer and a handle-route answer serialize identically.

Per question, [the contract reference](contract-reference.md) is the generated field-by-field lookup for what comes back
— what each field is called, whether it can be `null`, and a sentence or two on what it means.

### Telling the shapes apart, including one you have never seen

Everything below is about **one installation's answer** — what a `--installation` invocation prints whole, and what sits
under `answer` in each entry of the labelled list the CLI prints without one (see
[The command line](#the-command-line)). The aggregate itself is a JSON array, so unpack it first and apply this to each
entry.

One installation's answer takes one of several shapes, and two of them are not the answer's own fields. Normally a
serialized answer carries **its fields flat** at the top level, and which fields those are is the question's own
business — a savefile placement leads with `dir`, a mod placement with `trees`, a soft-patching answer with
`candidates`. At the top level there are exactly two exceptions, and each announces itself as a **single-key object
naming its shape**: a refusal is `{"unresolved": {"code": …, "data": {…}}}`, and a savestate question's stated no is
`{"no_savestates": {"token": …, "citation": …, "caveats": […]}}`. (The same single-key discriminator style appears once
more further in, around a firmware requirement that is a choice between region images — `{"alternatives": [ … ]}` inside
`cores[].requirements[]`. It is documented with the firmware answer; watch for it if you walk that list.)

**Those two are the shape the contract promises for anything added later**, so a client can recognize a shape it does
not know instead of misreading it: what is not a question's own flat answer arrives as a single-key wrapper naming
itself. Check the two you know by name, then check the field you are about to use actually **has a value**:

```python
answer = json.loads(document)              # one installation's answer (see above)
if "unresolved" in answer:
    refused(answer["unresolved"]["code"])
elif "no_savestates" in answer:
    no_such_feature(answer["no_savestates"])
elif answer.get("dir") is not None:        # the field THIS question answers with
    act_on(answer)
else:
    nothing_to_act_on(answer)              # no value in this question's field, or a shape newer
                                           # than this client — the two are told apart below
```

**Test the value, not the key.** A flat answer may carry `null` in its own leading field, and that is an answer rather
than a gap: `rom_location` never refuses, so where it resolved no directory it says `"dir": null` and the caveats say
which way it went. Reading that as a directory is the failure this whole section exists to prevent — a `None` joined
onto a file name puts the file somewhere nobody looks.

**The last branch therefore catches two different things, and they want different handling.** Either atlas answered this
question and resolved no value — the ordinary field names are all there, and `caveats` says which way it went, which is
what you log and what you show a person — or the object is a shape this client does not know, in which case the key is
the only thing to log and the release note is where its meaning lives. Tell them apart by whether the fields you expect
are present at all.

Presence and value do different jobs here, which is why the two tests above look contradictory and are not. **Presence
classifies the shape**: your question's field names are there, so this is that question's answer. **Value decides the
action**: the field holds something, so there is something to act on. Testing presence to decide the action is the
mistake — that is the `rom_location` trap. Testing value to decide the shape is the other one, and it lands a resolved
nothing in the same bucket as an object from the future.

**In both cases take the branch a refusal takes, and never fall through into the answer branch.** There is nothing to
raise either: atlas answered, in one case with a null and in the other in a spelling this client does not know yet.

Read the instruction narrowly, though: an unknown wrapper is not automatically a refusal in **meaning**. `no_savestates`
is an answer — the emulator has no such feature — and a client that reports it as "atlas could not answer" tells its
user something false. What the rule settles is only what to **do**: without knowing the shape you cannot act on it, and
not acting is exactly what the refusal branch already does correctly. When a new key starts showing up in your logs,
read the release note and give it a branch of its own.

### Which answers have a summary field, and which never will

Three subjects carry one, each because the first thing a client asks is exactly what the field states:

| subject                | field              | shape                 | why                                                        |
| ---------------------- | ------------------ | --------------------- | ---------------------------------------------------------- |
| `health()`             | `ok`               | `True` / `False`      | always answerable — ok is the absence of findings          |
| a firmware core        | `requirements_met` | `True`/`False`/`None` | `None` where it cannot be established; never read as green |
| a firmware requirement | `satisfied`        | `True`/`False`/`None` | present _and_ nothing contradicts it; `None` when unjudged |

The shape rule is the difference between them: a plain boolean only where the fact can always be established, and the
third state wherever "cannot tell" is reachable.

A summary combines fields — `satisfied` reads `found`, `checked`, `identity` and `need` together, and over a folder the
core lists, what listing it established. The other booleans on these answers do something else, and none of them answers
"is this good?":

- **what the run did**: `hash_checked` (you passed `verify`), `answer.cores` being listed at all;
- **what one field contains**: `file_set.complete` says the list is closed, not that the placement is usable (and it is
  reserved today — see [Reading the file set](#reading-the-file-set));
- **a shorthand for one richer field**: `req.present` is `req.found` collapsed to a boolean, and `found` stays the
  authoritative one — a directory sitting at the destination is not a missing file, and only `found` can say so.

Read the shorthand when it answers your question, and the field behind it when the distinction matters.

No other answer gets one, and that is deliberate rather than pending. A placement's summary would restate `dir`, a
catalogue's would restate `entries` plus the refusal codes, an identification's would restate `identity` — a second
spelling of the same fact, to be kept in step through every future change, and the day the two disagree you would
believe the summary. Read the field that _is_ the answer.

## The command line

The same answers from any language: `emu-atlas` (installed with the package; `python -m atlas` works without the console
script) takes one question per invocation and writes its contract JSON to stdout. The output is exactly the
serialization above — no CLI dialect — and the conformance vectors are run through the CLI too, so a subprocess consumer
is held to the same bytes a Python caller is.

```bash
emu-atlas detect
emu-atlas savefile-location --core mgba_libretro.so --content /roms/gba/Game.gba
emu-atlas savefile-location --core mgba_libretro.so --installation retrodeck
emu-atlas savefile-location --core desmume2015_libretro.so --content /roms/nds/Game.nds --cwd /home/deck/launch
emu-atlas emulators-for gba
emu-atlas launchable dreamcast /roms/dc/Game.chd
emu-atlas firmware-for-core --core mgba_libretro.so --verify
emu-atlas identify-firmware --md5 a860e8c0b6d573d191e4ec7db1b1e4f6
emu-atlas health
```

Every question above has a subcommand under its own name (`savestate-location`, `screenshot-location`,
`texture-pack-location`, `mod-location`, `soft-patch-candidates`, `systems`, `systems-for-platform`,
`systems-for-platforms` (one `--pair SOURCE:KEY[@VERSION]` per pair), `platform-ids`, `rom-location`, `rom-locations`,
`firmware-for-system`, `firmware-inventory`); `emu-atlas --help` lists them. Two answer forms, both from the sections
above: without `--installation` every detected installation answers and the output is the labelled list
(`installation_answers_contract`); with `--installation <kind>` the first handle of that kind answers alone, in the
question's bare shape. `--home` asks about another home directory. `--cwd` is `cwd=` on the save, savestate and firmware
questions; a value that is not an absolute path is a usage error.

The exit code separates answering from asking. `0` is an answer — an `unresolved` payload and an empty list are answers,
exactly as in the library. `2` is a question that could not be put: a usage error, or an `--installation` kind this
machine does not have (stderr says so; stdout stays empty). Nothing else rides the exit code, so `emu-atlas ... | jq`
never parses a half-answer.

The entry routes (asking one catalogue entry directly) stay library-only for now: naming an entry on a command line is a
design of its own, and the conformance suite names them as deliberately uncovered.

### No Python at all

Each release ships `emu-atlas-<tag>-x86_64-linux.tar.gz`: the CLI with its own pinned CPython 3.14, for consumers that
own no interpreter — a Go client, a shell script, a plugin whose host runtime is not yours to choose. Unpack it anywhere
and run `./emu-atlas <question>`; the tree answers from where it sits, writes nothing outside it, and carries every
capability the library has (3.14 is the first interpreter with `compression.zstd`, so the AppImage reader is fully
open). The bundle is a directory of plain files — the unmodified
[python-build-standalone](https://github.com/astral-sh/python-build-standalone) runtime, the release wheel unpacked into
its `site-packages`, and a launcher script short enough to read — and the full test suite runs against every built
bundle before it is attached. A consumer with a Python does not want this artifact: install the wheel, or vendor the
package (zero dependencies — a directory copy).

## Chained flows

The composite questions a sync plugin actually asks, each as a chain of the queries above. The shapes follow Tender's
flows.

### Flow 1 — "Upload this ROM's save"

```python
installations = atlas.detect(home=user_home)
inst = pick_installation(installations)          # your policy — every handle answers the catalogue step below
if not inst.health().ok:
    return surface_health(inst.health())         # don't sync against a broken installation

system = ("romm", rom.platform_slug)             # your source's key as a pair; the platform table translates it
catalogue = inst.emulators_for(system, content_path=rom.file_path)
if not catalogue.entries:                        # no entries is four facts — the caveat says which
    return needs_a_core_from_you(catalogue.caveats)
entry = apply_user_overrides(catalogue.entries, rom)  # your per-game/per-platform pins beat the frontend default

result = entry.savefile_location(content_path=rom.file_path)
if isinstance(result, atlas.Unresolved):
    return unsupported(result.code)              # standalone emulator — atlas will not guess

if result.root_kind == atlas.ROOT_CONTENT_DIRECTORY:
    return skip("saves live next to the ROM — sync policy decision")

save_dir = result.physical_dir or result.dir     # sync the real backing files behind RetroDECK's symlinks
if result.file_set.state in ("observed", "declared") and not result.needs:
    names = result.file_set.files
else:
    names = my_extension_fallback(system)        # unknown, or a template hole only you can fill (see needs)

upload(stat_and_hash(os.path.join(save_dir, n)) for n in names)   # mtime/size/hash are yours to gather
```

### Flow 2 — "Download a save before launch"

Same chain down to `save_dir`, then the direction flips. `dir` is the target either way — one caveat changes what you
have to do first:

```python
if any(c.code == "sorted-dir-missing" for c in result.caveats):
    try:
        os.makedirs(result.dir, exist_ok=True)   # create what RetroArch would create on first save
        target_dir = result.dir
    except OSError:
        target_dir = result.fallback_dir         # creation failed — RetroArch would revert to this root too
else:
    target_dir = result.dir                      # 'sorted-dir-uncreatable' included: dir already IS the unsorted root
```

For a save that does not exist locally yet, atlas can only name the files where a rule card declares them
(`file_set.state == "declared"`); otherwise the expected filename is your call (a sync client might derive
`<rom_stem>.<server extension>`). A declared set with `save_id` in `needs` is the in-between case: the names are stated
but one of them is yours to complete, so a download that writes `<rom_stem>.…` there would land beside the save the
emulator reads, not on it.

### Flow 3 — "Render the BIOS page for a platform"

```python
answer = inst.firmware_for_system(system)                 # verify=False: fast, presence-only
for core in answer.cores:
    row = render_core(core.label, light=core.requirements_met)   # True/False/None → green/red/grey
    for entry in core.requirements:
        if isinstance(entry, atlas.FirmwareAlternatives):        # one of these, the console region decides
            for req in entry.options:
                row.add(req.file_name, need=req.need, present=req.present,
                        checked=req.checked, regions=req.regions)
        else:
            row.add(entry.file_name, need=entry.need, present=entry.present, checked=entry.checked)
# user clicks "verify" → same call with verify=True; hashing is opt-in by design, cache the result yourself
```

### Flow 4 — "The user downloaded firmware — install it"

```python
ident = inst.identify_firmware(md5=downloaded_md5)
if any(c.code == "firmware-content-unidentified" for c in ident.caveats):
    return ask_user()                             # atlas does not know this dump — normal, not an error
files = [r for r in ident.requirements if r.declared_kind != "directory"]
folders = [r for r in ident.requirements if r.declared_kind == "directory"]
for req in files:                                 # every named destination that wants this content
    copy(tmp_file, req.path)                      # the core opens this exact name
    # or place it by link: symlink(store_copy, req.path) where nothing is there yet
for req in folders:                               # every listed folder whose core recognises it by header
    if any(dirname(f.path) == req.path for f in files):
        continue                                  # a file copy above already sits inside: one write, not two
    if req.found == "missing":
        make_directory(req.path)                  # a folder to create, not a dump to go fetch
    elif req.found != "directory":                # a file in the way, or a path atlas could not look at
        report(req)                               # nothing to write into — do not copy over it
        continue
    inside_name = basename(ident.known_as[0])     # any name you like: the core reads headers, not names
    copy(tmp_file, join(req.path, inside_name))   # a requirement exists, so known_as is never empty
```

Placing a file by link instead of a copy works through the same `req.path`: create the link there, pointing into your
own store. The next answer states the requirement at the file in your store — at a named place `path` is where the bytes
are — and `firmware-file-linked-outside-root` names the link you wrote as `link`, so you recognise your own placement by
the `target` you linked to. The statement is not a field of the requirement: it rides `core.caveats` in a firmware
answer and `ident.caveats` here, and the requirement it is about is the one whose `path` equals its `data["target"]` —
an identification hands back no file a listing found, so here the match is never on `link`. Where one matches, the link
sits at the statement's `link`: a copy to `req.path` writes into whatever the link points at, so replacing the placement
means replacing the link at `link`. Link a file, never the folder a core lists — a folder linked out of the firmware
root is refused ([A file reached through a link](#a-file-reached-through-a-link)).

### Flow 5 — "Did the layout drift since the last sync?"

Handles are live — every query re-reads its sources. So drift detection is: ask again, compare. One read is remembered
rather than repeated, and it is narrow enough not to blunt that: a core's own report is kept per machine object under
the `.so`'s path, mtime and size, and a rebuild moves that key. A probe that failed is kept only where it had to be
killed for hanging, so where a placement carried `core-unqueryable` for want of a host library, the core answers with
its `library_name` at the next question, on the handle you already hold. What the memory costs a caller who re-detects
instead is under [the standard query pattern](#the-standard-query-pattern).

```python
placement = entry.savefile_location(content_path=rom.file_path)
if isinstance(placement, atlas.Unresolved):
    return                                        # nothing to compare: no location was answered
if placement.dir != last_seen_dir(rom):
    migrate(from_=last_seen_dir(rom), to=placement.dir)
    # placement.sources names which config produced the change — log it for the user
```

## Boundaries — what atlas will not tell you

Honest limits you must cover yourself today (roadmap: `ROADMAP.md`):

- **Vocabulary translation.** atlas translates between the vocabularies its platform table includes (see
  [Arriving from a public platform id](#arriving-from-a-public-platform-id)); a vocabulary outside them — your own, or a
  product the table does not ship — is yours to map onto one of them. Separately, atlas itself speaks the frontend's
  system names (ES-DE) where a catalogue exists and an atlas slug where none does — `firmware_for_system` states that
  switch with the `emulator-catalogue-unavailable` caveat rather than translating, and closing that seam is atlas's own
  open work.
- **Standalone emulators.** Catalogued, but placements answer `Unresolved` until the standalone block lands.
- **Reverse lookup is a non-goal, not a gap.** Atlas is forward-only (ROM → placement); "which ROM owns this save path"
  is not on the roadmap. Inverting a placement would mean reading a directory and guessing which content produced each
  name — precisely the guess the forward answer exists to avoid, and undecidable wherever a core names saves after
  something other than the ROM stem. **Invert it yourself instead**: walk your own library's forward answers and build
  the index from them, `{placement → rom}` for the ROMs you know about. That index is exact for every ROM you hold, it
  says nothing about files you never asked for (which is the honest answer), and it costs one pass you already have the
  inputs for.
- **File metadata is the client's job, deliberately.** Placements name files; mtime, size and hash are yours to gather.
  That is not atlas withholding a cheap field — it is refusing to make every placement pay for one. Answering it would
  add a stat per named file to answers that mostly do not want it, and a hash means reading the bytes: the seam prices
  them separately for exactly this reason (`file_size` is a stat, `file_digest` reads the file). Ask the filesystem
  directly, or reach through the same seam atlas uses — `Machine.file_size` and `Machine.file_digest` (`md5`/`sha1`) are
  the escape hatch when you want your reads to go through the fixture seam in tests too.
- **Sync decisions.** What to do when local and server disagree is deliberately out of scope (gavel's territory).
