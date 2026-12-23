"""Validate the shape of every vector file under vectors/ (schema 5). Stdlib only.

Catches malformed vectors independently of the runner: a vector file must
parse, carry the family header and schema matching its directory, and every
vector must have the family's declared input/expected shape with no stray
keys. Expected blocks are the canonical contract serializations
(atlas/contract.py) in full — the runner asserts them with exact equality, so
the validator requires every stable field to be present. Canonical inputs must
be unique across ALL files of a family: a duplicated input would let one
guarantee silently shadow another.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from collections.abc import Callable
from typing import Any, NamedTuple, NoReturn

REPO_ROOT = Path(__file__).resolve().parents[1]

# Schema 5 asks more of a port than 4 did: a machine answers a core probe with
# the way it came back, a fixture states that per core, and `core-unqueryable`
# carries it as `reason`. A port built to 4 answers one unknown for every
# failure, so the corpus is not the same contract; the number says so instead
# of leaving it to be discovered one failing vector at a time. (Schema 4 was
# where a machine answered two archive reads — the member list of a zip or an
# LhA, and the WHDLoad slave inside one — and a fixture modeled both; schema 3
# where `glob` began reporting how much of the walk it could read, and where a
# fixture could state a directory that exists and cannot be listed.)
SCHEMA = 5

INPUT_FIELDS_REQUIRED = {"home", "files"}
INPUT_FIELDS_OPTIONAL = {
    "symlinks",
    "cores",
    "dirs",
    "inaccessible",
    "unlistable",
    "appimages",
    "appimage_stamps",
    "ps2_bios_headers",
    "ps3_files",
    "dolphin_discs",
    "switch_packages",
    "eden_profiles",
    "psp_discs",
    "ps2_discs",
    "pcsx2_superblocks",
    "psp_param_sfos",
    "n3ds_roms",
    "wua_archives",
    "ps3_titles",
    "disc_identities",
    "archives",
    "archive_texts",
    "whdload_slaves",
    "savefile_query",
    "aggregate_query",
    "catalogue_query",
    "systems_query",
    "launchable_query",
    "launch_command_query",
    "extra_content_query",
    "package_install_query",
    "save_portability_query",
    "rom_location_query",
    "rom_locations_query",
    "entry_savefile_query",
    "savestate_query",
    "entry_savestate_query",
    "screenshot_query",
    "texture_query",
    "entry_texture_query",
    "soft_patch_query",
    "mod_query",
    "entry_mod_query",
    "firmware_query",
    "identify_query",
    "platform_systems_query",
    "platform_pairs_query",
    "platform_ids_query",
    "roots_query",
}
# What every query accepts, in one registry (issue #668): QUERY_FAMILY_FIELDS
# maps each query input key but aggregate_query to the fields its family
# accepts, and AGGREGATE_QUESTION_FIELDS, for the one family asked per
# question, maps each of the aggregate's questions to the fields it takes.
# Every query validator takes its accepted set from here, so a field cannot be
# accepted without being listed, and tests/test_vectors_readme.py holds every
# field listed here to a description in vectors/README.md. Which of the fields
# a family requires, and how a value is spelled, stay with its validator.
#
# The savefile, savestate and texture-pack questions take the same three
# arguments, because they are one question asked about three families — one
# vocabulary, not three that have to be kept in step. Content plays a part in
# the texture answer too, and a narrower part than in the other two: it never
# moves the directory a core builds its tree in, but it does decide which
# per-game options file states whether replacement is on.
_PLACEMENT_QUERY_FIELDS = frozenset({"content_path", "core_so", "installation"})
# The same placement asked through a catalogue entry: the system whose
# catalogue holds the entry, and the label that names it.
_ENTRY_QUERY_FIELDS = frozenset({"installation", "system", "label", "content_path"})
# The working folder the launch will use (issue #581) is taken by the questions
# whose answer can depend on it — saves, savestates, firmware — so a family that
# otherwise shares their keys refuses it: a texture query carrying one would
# state an input no answer reflects. The files a RetroArch launch appends
# (issue #637) are taken by exactly the save and savestate families, spelled as
# RetroArch's own --appendconfig value: one string, several absolute paths
# joined by '|'.
APPENDCONFIG = "appendconfig"
_LAUNCH_QUERY_FIELDS = frozenset({"cwd", APPENDCONFIG})
QUERY_FAMILY_FIELDS: dict[str, frozenset[str]] = {
    # The save question alone takes the content's system: it keys a core's
    # recorded file set (#784 D44), and every other placement answers the same
    # with or without one.
    "savefile_query": _PLACEMENT_QUERY_FIELDS | _LAUNCH_QUERY_FIELDS | {"system"},
    "savestate_query": _PLACEMENT_QUERY_FIELDS | _LAUNCH_QUERY_FIELDS,
    "screenshot_query": _PLACEMENT_QUERY_FIELDS,
    "texture_query": _PLACEMENT_QUERY_FIELDS,
    "mod_query": _PLACEMENT_QUERY_FIELDS,
    "soft_patch_query": _PLACEMENT_QUERY_FIELDS,
    "entry_savefile_query": _ENTRY_QUERY_FIELDS | _LAUNCH_QUERY_FIELDS,
    "entry_savestate_query": _ENTRY_QUERY_FIELDS | _LAUNCH_QUERY_FIELDS,
    "entry_texture_query": _ENTRY_QUERY_FIELDS,
    "entry_mod_query": _ENTRY_QUERY_FIELDS,
    "catalogue_query": frozenset({"installation", "system", "content_path"}),
    # The systems question takes no arguments — only which handle answers it.
    "systems_query": frozenset({"installation"}),
    # A label names the entry to judge instead of the one that would run
    # (issue #715), as it names the launch command's entry.
    "launchable_query": frozenset({"installation", "system", "content_path", "label"}),
    # The launch command question (issue #573) is asked of one file as one
    # system's content, optionally of the entry a label names; the file is the
    # frontend's spelling and absolute, as the question requires.
    "launch_command_query": frozenset({"installation", "system", "content_path", "label"}),
    # Whether an entry's emulator loads a game's updates and add-ons from
    # folders is asked of one system's entry, optionally named by its label,
    # and optionally of one content path, absolute as the question requires.
    "extra_content_query": frozenset({"installation", "system", "content_path", "label"}),
    # A package install is asked of one system and one absolute path — a
    # package or a folder of them — optionally of the entry a label names.
    "package_install_query": frozenset({"installation", "system", "content_path", "label"}),
    # Whether one entry reads the save another wrote (issue #577) is asked of
    # two catalogue entries of one system, named by their labels, and takes
    # every argument the entry's own save question takes, which it asks of
    # both.
    "save_portability_query": frozenset({"installation", "system", "source", "target", "content_path"})
    | _LAUNCH_QUERY_FIELDS,
    # ROM placement is asked of one system; content plays no part in where a
    # system's ROMs live, so unlike the catalogue query this one takes no path.
    "rom_location_query": frozenset({"installation", "system"}),
    # Every system's ROM placement at once (issue #670) is asked of the systems
    # the systems question lists, so like that question it takes no arguments —
    # only which handle answers it.
    "rom_locations_query": frozenset({"installation"}),
    # The platform questions (issue #68): forward takes a public vocabulary and
    # a value in it, reverse takes one system.
    "platform_systems_query": frozenset({"installation", "vocabulary", "value"}),
    # The multi-pair form (#784 D7, D9) takes the pairs, each [source, key] or [source, key, version].
    "platform_pairs_query": frozenset({"installation", "pairs"}),
    "platform_ids_query": frozenset({"installation", "system"}),
    # The roots question (issue #612) is always asked of one arrangement by
    # name, as its CLI form asks it.
    "roots_query": frozenset({"installation"}),
    "firmware_query": frozenset({"installation", "kind", "core_so", "system", "verify", "cwd", "content_path"}),
    "identify_query": frozenset({"installation", "md5", "sha1", "size"}),
}
# The aggregate asks EVERY detected handle one question, so it names the
# question instead of a handle, and what it accepts is held per question rather
# than in QUERY_FAMILY_FIELDS. The fan-out is the same for every question it
# mirrors, so the vocabulary is the questions that make the LABEL provable —
# one with a full payload per arrangement, one whose arrangements refuse for
# different reasons — rather than every question the surface offers; widening
# it means teaching the runner to ask, and giving the answer a shape below.
#
# Per question: (the keys it is asked by, the keys it may also carry). The map
# is the single source of both rules, because a key the runner never passes on
# — a core_so on a catalogue question — makes the vector state something no
# answer can reflect, and half a rule refuses only half of those.
AGGREGATE_QUESTION_FIELDS = {
    "savefile_location": ({"question"}, {"content_path", "core_so", "cwd", APPENDCONFIG}),
    "savestate_location": ({"question"}, {"content_path", "core_so", "cwd", APPENDCONFIG}),
    "texture_pack_location": ({"question"}, {"content_path", "core_so"}),
    "emulators_for": ({"question", "system"}, {"content_path"}),
}
AGGREGATE_ANSWER_FIELDS = {"installation", "answer"}
# The save-portability vocabularies, mirrored from atlas.save_portability and
# atlas.save_formats: a part's and a pair's verdict, mildest first (the order
# the pair's summary is the most severe of), what differs on a same-data part,
# and the memory a part holds.
KNOWN_PORTABILITY_VERDICTS = ["same-files", "same-data", "convertible", "unestablished", "not-readable"]
KNOWN_SAVE_MOVES = ["directory", "name", "granularity"]
KNOWN_SAVE_MEMORIES = {
    "memory-card",
    "internal-backup-ram",
    "cartridge-backup-ram",
    "cartridge-ram",
    "cartridge-clock",
    "internal-storage",
}
# The regions a part is kept apart for (#577 D21), mirrored from
# atlas.save_formats.SAVE_REGIONS.
KNOWN_SAVE_REGIONS = {"USA", "EUR", "JAP"}
SAVE_PORTABILITY_FIELDS = {"verdict", "source", "target", "parts", "caveats", "resolution"}
SAVE_PART_FIELDS = {"memory", "slot", "region", "verdict", "source_group", "target_group", "moves", "conversion"}
# The launchability verdicts — the vocabulary expected.launchable.verdict draws
# from, mirrored from atlas.installations.LAUNCH_VERDICTS.
KNOWN_LAUNCH_VERDICTS = {
    "launchable",
    "entry-not-accepted",
    "unestablished",
    "needs-installation",
    "unknown",
}
# A command taken apart, mirrored from atlas.launch_command: the program's four
# keys whatever its variant, and the closed sets of variants and of what one
# %INJECT% did.
LAUNCH_COMMAND_FIELDS = {
    "program",
    "arguments",
    "environment",
    "working_folder",
    "injections",
    "launcher_script",
    "distribution_environment",
}
PROGRAM_FIELDS = {"variant", "app_id", "command", "path"}
KNOWN_PROGRAM_VARIANTS = {"flatpak", "appimage", "native"}
WORKING_FOLDER_FIELDS = {"frontend_path", "host_path", "created_if_missing"}
KNOWN_INJECTION_OUTCOMES = {"injected", "absent", "empty", "oversized"}
# An EmuDeck launcher script beside the command, mirrored from
# atlas.launch_command: its keys, the closed set of builds it starts and the
# closed set of steps, in the order a script runs them.
LAUNCHER_SCRIPT_FIELDS = {"path", "variant", "steps", "pinned_at"}
# One variable a program reads from its distribution's start, mirrored from
# atlas.launch_command.DistributionVariable.
DISTRIBUTION_VARIABLE_FIELDS = {"name", "value", "set_by", "provided"}
KNOWN_EMUDECK_VARIANTS = {"appimage", "binary", "flatpak", "proton", "unestablished"}
LAUNCHER_STEP_ORDER = (
    "backend-update",
    "emulator-install",
    "launch-fixes",
    "service-stop",
    "saves-marker-write",
    "cloud-sync-download",
    "service-start",
    "cloud-sync-check",
    "emulator-made-executable",
    "proton-install",
    "proton-prefix-create",
    "cloud-sync-upload",
    "saves-marker-removal",
)
# The platform table's own columns, read off the packaged table (stdlib json,
# no atlas import); the statuses, relations and tag sources mirror
# atlas.platforms / atlas.installations — closed sets.
PLATFORM_TABLE = REPO_ROOT / "atlas" / "data" / "platform_table.json"
PLATFORM_SOURCES = list(json.loads(PLATFORM_TABLE.read_text(encoding="utf-8"))["sources"])
# The keys the table places on no row on purpose, with the reason each pair's caveat repeats (#784 D35).
PLATFORM_EXCLUDED = {
    (entry["source"], entry["key"]): entry["reason"]
    for entry in json.loads((REPO_ROOT / "atlas" / "data" / "platform_excluded.json").read_text(encoding="utf-8"))[
        "excluded"
    ]
}
# The pseudo-source of a bare folder name and the folder vocabularies it is the union of (#784 D14).
PLATFORM_FOLDER_SOURCE = "folder"
PLATFORM_FOLDER_SOURCES = ("esde", "retrodeck", "emudeck", "romm-folder", "batocera", "knulli", "rocknix")
# Why a pair answers unknown, one code per cause: a source the table lacks (#784 D31), a key the table
# excludes on purpose (D35), a key its source lacks.
PLATFORM_UNKNOWN_PAIR_CODES = frozenset({"platform-unmapped", "platform-source-unknown", "platform-excluded"})
# The pairs share a system only through different parts or overlaps of it (#784 D40).
PLATFORM_PARTS_UNESTABLISHED = "platform-parts-unestablished"
# The translation's caveats a handle answer repeats: why a pair is unknown, and that pairs meet through parts or
# overlaps.
PLATFORM_LIFTED_CODES = PLATFORM_UNKNOWN_PAIR_CODES | {PLATFORM_PARTS_UNESTABLISHED}
KNOWN_PLATFORM_RELATIONS = {"exactMatch", "broadMatch", "narrowMatch", "relatedMatch"}
KNOWN_PLATFORM_PAIR_STATUSES = {"known", "unknown"}
KNOWN_PLATFORM_INTERSECTION_STATUSES = {"agreed", "conflict", "unknown"}
KNOWN_PLATFORM_STATUSES = {"declared", "disabled", "absent"}
# A system an answer names, as a pair (#784 D47), and how the system a question
# was asked about was resolved (D44, D49): the tiers that may name it — related
# systems never do — and the codes one of which says why none was named.
SYSTEM_PAIR_FIELDS = {"source", "key"}
RESOLUTION_FIELDS = {"status", "system", "relation", "candidates", "translation"}
RESOLUTION_RELATIONS = {"exactMatch", "broadMatch", "narrowMatch"}
# How the resolution ended (D52), mirroring atlas.platforms' SYSTEM_RESOLUTION_STATUSES, each unresolved status
# with the caveat code that states its reason beside it.
RESOLUTION_STATUS_REASONS = {
    "resolved": None,
    "unknown": "system-unknown",
    "ambiguous": "system-ambiguous",
    "unanimous": "system-unanimous",
    "conflict": "system-pairs-conflict",
}
# The statuses that list the systems the asked pairs named alike (D65 b), and the one whose answer is the
# answer every one of them gives, whose entries name no system (D62, D65 e).
CANDIDATE_STATUSES = {"ambiguous", "unanimous"}
SHARED_STATUS = "unanimous"
UNRESOLVED_SYSTEM_CODES = {code for code in RESOLUTION_STATUS_REASONS.values() if code is not None}
KNOWN_PLATFORM_TAG_SOURCES = {"catalogue", "vocabulary"}
# The roots question (issue #612) is answered by two arrangements alone. Its
# entries come in one fixed order, and the vocabularies mirror
# atlas.installations' INSTALLATION_ROOTS and ROOT_PROVENANCES — closed sets.
ROOTS_KINDS = {"retrodeck", "emudeck"}
ROOTS_ORDER = ["installation", "roms", "bios", "saves"]
KNOWN_ROOT_PROVENANCES = {"read", "frontend-default", "assumed"}
ROOT_ENTRY_FIELDS = {"root", "path", "provenance", "setting", "caveats"}
ROOT_SETTING_FIELDS = {"file", "key"}
KNOWN_FIRMWARE_QUERY_KINDS = {"core", "system", "inventory"}
INSTALLATION_FIELDS = {"kind", "label", "kinds", "root", "health"}
PLACEMENT_FIELDS = {
    "dir",
    "root_kind",
    "needs",
    "fallback_dir",
    "physical_dir",
    "file_set",
    "granularity",
    "caveats",
}
# A save placement also states `redirects`: null for an answer from a
# RetroArch core, which states nothing about them, and a list for a standalone
# emulator's — empty where its source offers no route (atlas/standalone_saves.py).
SAVEFILE_PLACEMENT_FIELDS = PLACEMENT_FIELDS | {"redirects"}
REDIRECT_FIELDS = {"via", "name", "argument", "moves"}
KNOWN_REDIRECT_VIAS = {"flag", "variable", "working-directory"}
# The one `via` that names nothing: the route is the launch's own directory.
REDIRECT_VIA_UNNAMED = "working-directory"
# In the order a route lists them, which is the order atlas exports them in.
KNOWN_REDIRECT_SCOPES = ["saves", "savestates", "configuration", "firmware", "installed-content"]
# A savestate placement is a save placement without `granularity`, and the
# omission is the contract: no core writes a savestate, so no rule card can
# ever state how one groups them (atlas/placement.py). Derived from the save
# set rather than spelled out, so the two can never drift in the fields they
# do share.
SAVESTATE_PLACEMENT_FIELDS = PLACEMENT_FIELDS - {"granularity"}
# A screenshot placement is the save shape minus the three fields whose
# domain is empty there (no file set of dated names, no fallback, no
# granularity) — see atlas/placement.py.
SCREENSHOT_PLACEMENT_FIELDS = {"dir", "root_kind", "needs", "physical_dir", "caveats"}
KNOWN_SCREENSHOT_ROOT_KINDS = {"screenshot_directory", "content_directory"}
# A texture placement shares only the fields its own question has. Written out
# rather than derived from the save set, because here the difference is not a
# subtraction: three save fields are gone (`root_kind` nobody asked for,
# `fallback_dir` is RetroArch's path math for files it writes itself, and a
# `file_set` below a texture root would report the caller's own downloads back
# to it) and two fields are new.
TEXTURE_PLACEMENT_FIELDS = {"dir", "needs", "physical_dir", "enabled", "keying", "caveats"}
# The soft-patching answer has no directory at all: its subject is the content,
# and what it answers with is the candidate files beside it. `applies` is the one
# live per-core reading (does this core load its content into memory), and it is
# nullable for the reason every nullable field here is — nothing established it.
# A mod placement is the texture placement with its directory trio moved inside
# `trees`: this family's answer is plural because an emulator may read mods from
# several directories that are different mechanisms rather than alternatives.
MOD_PLACEMENT_FIELDS = {"trees", "needs", "enabled", "caveats"}
MOD_TREE_FIELDS = {"role", "dir", "physical_dir", "keying"}
SOFT_PATCH_FIELDS = {"candidates", "applies", "caveats"}
SOFT_PATCH_CANDIDATE_FIELDS = {"format", "path", "continuations", "attempted"}
# The formats RetroArch tries beside the content, in the order it tries them.
# The ORDER is contractual, not just the set: a port that answers the four in
# another order answers a different question.
PATCH_FORMAT_ORDER = ("ips", "bps", "ups", "xdelta")
# One digit, 1 through 9 — upstream's own bound (task_patch.c:1121-1147).
PATCH_CONTINUATIONS = 9
# How the tree below a texture root is divided per game. World knowledge, so it
# is stated only where a citation backs it and is null otherwise — never a claim
# that the tree is undivided.
KNOWN_KEYINGS = {"game-id", "serial", "title-id", "rom-name", "pack", "title"}
FILE_SET_FIELDS = {"state", "files", "complete", "groups"}
FILE_GROUP_FIELDS = {"dir", "files", "granularity", "role", "size_fixed", "slots", "unit"}
# The statement that a group's folder, or named files in it, are one game's own
# save (atlas.placement.SaveUnitStatement): its fields and its four kinds.
SAVE_UNIT_FIELDS = {"kind", "members", "archive_folder", "prefix", "archive_roots"}
KNOWN_SAVE_UNIT_KINDS = {"own-folder", "own-files", "own-folders-by-prefix", "own-folders-by-archive-root"}
# The byte a fixed-size save may be padded with at its end
# (size-fixed-except-trailing-fill's data["fill"]).
KNOWN_SIZE_FILLS = {"0xff", "0x00"}
# How far a file-membership-by-header rule reaches: the ways the emulator's
# handling of the directory goes past the files the rule picks.
KNOWN_FILE_MEMBERSHIP_LIMITS = {"other-games-loaded", "maker-code-not-compared"}
# Named once because three rules read it: an entry's own check types the value,
# wherever the entry appears, the catalogue answer's check reads the whole list of
# them at once, and a firmware core carries the position of the catalogue row it was
# built from under the same name.
DECLARED_INDEX = "declared_index"
FIRMWARE_FIELDS = {"root", "hash_checked", "cores", "unclaimed", "caveats", "resolution"}
FIRMWARE_CORE_FIELDS = {
    "core_so",
    "emulator",
    DECLARED_INDEX,
    "label",
    "declaration",
    "locating",
    "requirements_met",
    "system_firmware",
    "system_firmware_met",
    "requirements",
    "refused",
    "caveats",
}
REFUSED_FIELDS = {"declared", "need", "reason"}
KNOWN_REFUSAL_REASONS = {
    "firmware-path-escapes-root",
    "firmware-path-unresolvable",
    "firmware-path-names-no-file",
    "firmware-root-unusable",
}
KNOWN_PATH_KINDS = {"file", "directory", "missing", "inaccessible"}
# What the CORE opens a declaration at, off the curated table in
# atlas/firmware.py — a property of the declaration, so it stands whether or
# not anything is at the destination. Two words, and `file` is the default a
# declaration nobody has read from source gets: no typed field holds the
# difference, and RetroArch's own presence check is one `path_is_valid` stat
# that answers alike for both shapes.
# The `declared_kind` vocabulary, named rather than spelled out: the same two
# words spell a path kind elsewhere in this file, and `found == "directory"` is
# what is AT the destination, never what the core opens there. Only
# DECLARED_DIRECTORY is compared against below; DECLARED_FILE is here because a
# vocabulary half-named is one a reader has to go looking for, and it is what
# the known-kinds set is built from rather than a second spelling of the word.
DECLARED_FILE = "file"
DECLARED_DIRECTORY = "directory"
KNOWN_DECLARED_KINDS = {DECLARED_FILE, DECLARED_DIRECTORY}
FIRMWARE_REQUIREMENT_FIELDS = {
    "core_so",
    "system",
    "system_source",
    "need",
    "file_name",
    "path",
    "declared",
    "declared_kind",
    "identity",
    "found",
    "present",
    "checked",
    "satisfied",
    "supplied_by",
}
# Whose file is at the destination, when it is the distribution's own copy.
# `source` is the shipped file that was hashed — a host path, so the claim can
# be re-checked — `card_version` the revision of the packaged copy list that
# named the pair, and `label` how that distribution spells its own name, the one
# field here for rendering rather than branching.
SUPPLIED_BY_FIELDS = {"distribution", "label", "source", "card_version"}
# The distributions atlas has read a copy step for. A closed set, like the
# console regions: a word outside it is a claim no packaged card backs.
KNOWN_SUPPLYING_DISTRIBUTIONS = {"retrodeck"}
# An entry of a core's requirements list may be an alternatives group instead
# of a requirement — one launch needs exactly one of its options, the console
# region decides — discriminated by its single key, the way `unresolved` and
# `no_savestates` are. Each option is a full requirement plus `regions`.
FIRMWARE_ALTERNATIVES_FIELDS = {"alternatives"}
# A question that names the game's content adds two keys to every such group:
# the console region the emulator decides for that content and where it came
# from, both null where nothing was decided. A question naming no content
# carries neither — the shape every group had before (#661).
FIRMWARE_DECIDED_ALTERNATIVES_FIELDS = FIRMWARE_ALTERNATIVES_FIELDS | {"region", "region_source"}
KNOWN_REGION_SOURCES = {"setting", "custom-property", "license", "serial", "emulator-default"}
FIRMWARE_ALTERNATIVE_OPTION_FIELDS = FIRMWARE_REQUIREMENT_FIELDS | {"regions"}
# The console regions of the one emitting card (DuckStation's, the words its
# region_keys spell) — a closed vocabulary, like the keyings above.
KNOWN_FIRMWARE_REGIONS = {"ntsc-u", "ntsc-j", "pal"}
KNOWN_DECLARATION_STATES = {"read", "unreadable", "absent", "unsupported", "packaged"}
# Which declarations carry something for `requirements_met` to weigh, and which
# force it to null before a file is looked at — a declaration read off the
# machine and atlas's own packaged card are both judged, the other three state
# nothing about files. That is one fact with two uses here: the same two are
# the declarations allowed to carry requirements at all
# (`_validate_core_requirements`), because a declaration that states no file
# has nothing to weigh. The halves are disjoint and cover
# KNOWN_DECLARATION_STATES exactly, and
# tests/test_validate_vectors.py::TestTheVocabularyIsOneVocabulary pins that
# against atlas's own pair — a sixth state falling into neither would be judged
# by whichever side an inequality left it on.
JUDGED_DECLARATIONS = {"read", "packaged"}
UNJUDGED_DECLARATIONS = {"unreadable", "absent", "unsupported"}
KNOWN_SYSTEM_SOURCES = {"override", "systemname", "core", "none", "card"}
# The sentinel a requirement's system carries where nothing names the core's
# system: a statement about the core, not a system, so it is the one bare
# string a system field may hold (#784 D49).
UNKNOWN_SYSTEM = "_unknown"
# What is recorded about the SYSTEM behind a core, and therefore world
# knowledge rather than a reading of the fixture. `null` is the fifth state
# beside these four, and it means nothing is recorded — never "nothing is
# needed".
KNOWN_SYSTEM_FIRMWARE_STATES = {
    "cannot-run-without-firmware",
    "core-supplies-an-alternative",
    "runs-without-firmware",
    "open",
}
# Which door an emulator opens to find firmware — world knowledge like the
# states above, and unlike them never null: an emulator nobody read a source
# for states `unestablished`, which is a claim about atlas rather than an
# absence of one.
KNOWN_LOCATING = {
    "by-name",
    "by-name-then-content",
    "unestablished",
}
UNCLAIMED_FIELDS = {"path", "identity", "known_as", "description", "console", "concerns"}
CONCERN_FIELDS = {"emulator", "relation"}
# How an installed emulator is concerned with a file nobody declared: its own
# recognition table holds the bytes, or its .info declares a name the packaged
# table pins them for. Neither is a requirement.
KNOWN_CONCERN_RELATIONS = {"recognises", "declares"}
IDENTIFICATION_FIELDS = {"identity", "known_as", "requirements", "caveats"}
IDENTITY_FIELDS = {"md5", "sha1", "size", "kind"}
# What kind of thing a packaged identity is. It decides what a difference
# from the pinned bytes means, so it is contract, not decoration — and
# `archive_reason` deliberately is not: why the bytes moved travels on the
# caveat that rides with `not-comparable`.
KNOWN_IDENTITY_KINDS = {"file", "archive"}
KNOWN_FIRMWARE_NEEDS = {"required", "optional"}
KNOWN_FIRMWARE_CHECKED = {
    "verified",
    "mismatch",
    "unchecked",
    "unknown",
    "not-comparable",
    "unrecognised",
    "refused",
    "unread",
}
# The `checked` values that may stand where no packaged identity does. Each
# says something different about why: nothing was compared, the bytes were
# read and no row holds them, the emulator would not open the file at all, or
# the bytes were asked for and did not come back. Only `unread` also stands
# WITH an identity, because a table keyed by the declared name pins one before
# any byte is read while a content-keyed table has nothing to pin without them.
NO_IDENTITY_CHECKED = {"unknown", "unrecognised", "refused", "unread"}
GRANULARITY_FIELDS = {"value", "mode", "readings", "alternatives"}
READING_FIELDS = {"key", "value", "options_file"}
ALTERNATIVE_FIELDS = {"mode", "options", "values", "caveats"}
# The one granularity value no file group may carry: it says no save data is
# kept at all (write protection discarding the writes), and a group is a place
# save data lives. Valid for granularity.value and an alternative's value only.
GRANULARITY_VALUE_NONE = "none"
CAVEAT_FIELDS = {"code", "data"}
EMULATOR_FIELDS = {
    "system",
    "label",
    "kind",
    "core_so",
    "emulator",
    DECLARED_INDEX,
    "selection",
    "availability",
    "launcher",
    "core_path",
    "caveats",
}
# The entry's launch answer (#84): its verdict, what the frontend would run, and
# the one reason caveat each verdict but ``startable`` carries — keyed by the
# verdict it gives. ``find-rules-unreadable`` is a reason only for the bundled
# layer; on the custom one it is a note beside any verdict.
KNOWN_AVAILABILITIES = {"startable", "not-installed", "unestablished"}
LAUNCHER_FIELDS = {"path", "replacement_command", "app_id", "rule", "entry"}
KNOWN_LAUNCH_RULES = {"systempath", "staticpath", "command"}
LAUNCH_REASONS = {
    "emulator-not-found": "not-installed",
    "program-not-found": "not-installed",
    "launcher-script-missing": "not-installed",
    "core-not-installed": "not-installed",
    "emulator-rules-missing": "unestablished",
    "core-rules-missing": "unestablished",
    "find-rules-unreadable": "unestablished",
    "launch-resolution-unsupported": "unestablished",
    "launch-path-unestablished": "unestablished",
    # Several Eden AppImages found and none named: which one runs is not established.
    "appimage-ambiguous": "unestablished",
}
# The three ways a catalogue answer carries no entries, each a different claim:
# the arrangement has none, its one could not be read, or atlas has not
# established where it keeps one. None of them can accompany actual entries.
# The fourth family member, "emulator-catalogue-sealed", is deliberately NOT
# here: it states that part of the catalogue could not be opened while the
# readable part answered, so it accompanies real entries as legitimately as an
# empty list. The fifth, "emulator-catalogue-exclusive", is no refusal either:
# the custom layer declared itself the whole catalogue (<loadExclusive/>), so
# the enumeration it accompanies — entries or legitimately empty — is complete.
NO_CATALOGUE_CODES = {
    "emulator-catalogue-unavailable",
    "emulator-catalogue-unreadable",
    "emulator-catalogue-unestablished",
}
# Each installation kind, and the name that distribution writes for itself —
# packaged world knowledge on atlas's side (atlas/data/distribution_labels.json),
# hand-copied here like every other vocabulary in this file. The label is
# presentation: a client renders it and branches on the identifier beside it.
# Every kind has one, which is why the kind vocabulary is these keys rather than
# a second list — a kind with no label is not a kind atlas can answer for.
KNOWN_DISTRIBUTION_LABELS = {
    "retrodeck": "RetroDECK",
    "emudeck": "EmuDeck",
    "bare_retroarch_flatpak": "RetroArch (Flatpak)",
    "bare_retroarch_native": "RetroArch (native)",
    "eden_appimage": "Eden (AppImage)",
}
KNOWN_KINDS = set(KNOWN_DISTRIBUTION_LABELS)
KNOWN_FILE_STATUSES = {"unreadable", "invalid-text"}
BLOB_FIELDS = {"md5", "sha1", "git-blob", "size"}
KNOWN_HEALTH_ISSUES = {
    "marker-missing",
    "marker-unreadable",
    "marker-invalid",
    "root-missing",
    "saves-root-missing",
    "bios-root-missing",
    "roms-root-missing",
    "roms-root-not-absolute",
    "companion-config-missing",
    "config-unreadable",
    "catalogue-invalid",
    "content-tree-unwired",
    "not-set-up",
    # RetroDECK's own retroarch.cfg is not there — the standalone routes' code
    # for a missing settings file, stated here as a finding.
    "emulator-config-missing",
    # More than one Eden AppImage found and none named.
    "appimage-ambiguous",
}
KNOWN_ROOT_KINDS = {
    "savefile_directory",
    "content_directory",
    "system_directory",
    "working_directory",
    "emulator_directory",
}
# Closed around its own question: a savestate is never anchored at the saves
# root, and never at a core's system directory — no card can move it there.
# emulator_directory and working_directory joined with the standalone savestate
# cards (#225): the tree a standalone emulator owns, and the launch's cwd a
# relative melonDS SavestatePath anchors at — the savefile family's own words.
KNOWN_STATE_ROOT_KINDS = {
    "savestate_directory",
    "content_directory",
    "emulator_directory",
    "working_directory",
}
# The holes a placement may hand back — each one a value the CALLER fills from
# the content at hand. Closed like every other vocabulary here, and for the
# sharpest reason of them all: a hole nobody can fill is worse than a stated
# unknown, because a client reads it as work it is supposed to do. Nothing a
# config states belongs here either; that is atlas's own to resolve.
KNOWN_HOLES = {"content_dir", "content_dir_name", "cwd", "library_name", "profile_id", "region", "rom_stem", "save_id"}
# How a ``save_id`` fill is spelled — the value of a caveat's
# ``save_id_spelling``, which rides beside its ``save_id`` fill sentence.
KNOWN_SAVE_ID_SPELLINGS = {"title-id-words", "path-segment", "game-code", "psp-game-id", "ps3-title-id"}
KNOWN_GRANULARITIES = {
    "shared-card",
    "shared-file",
    "per-game-file",
    "per-game-files",
    "per-game-directory",
}
KNOWN_ROLES = {"battery", "memory-card", "disk-diff", "high-score", "settings", "notes", "unknown"}
KNOWN_FILE_SET_STATES = {"observed", "declared", "unknown"}
KNOWN_EMULATOR_KINDS = {"libretro", "standalone", "retroarch-foreign-core"}
# How a file an entry's emulator opens came to be opened (atlas.OPENED_HOWS).
KNOWN_OPENED_HOWS = {"named", "name-derived"}

KNOWN_CAVEAT_CODES = {
    "core-rules-missing",
    "emulator-not-found",
    "program-not-found",
    "launcher-script-missing",
    "emulator-rules-missing",
    "find-rules-unreadable",
    "launch-resolution-unsupported",
    "launch-path-unestablished",
    "run-game-differs",
    "launch-path-assumed",
    "find-rules-rewritten-at-start",
    "command-rewritten-at-start",
    "launch-command-shell-syntax",
    "launch-command-env-option",
    "launch-command-desktop-file",
    "launch-command-entry-invalid",
    "launch-command-inject-unreadable",
    "launch-command-inject-loop",
    "launch-command-label-unknown",
    "frontend-build-unpinned",
    "frontend-build-sealed",
    "launcher-script-unpinned",
    "launch-environment-unpinned",
    "launch-environment-unread",
    "launch-command-placeholder-unknown",
    "launch-command-argument-broken",
    "launch-command-second-shell-unsafe",
    "launch-command-rom-root-unestablished",
    "launch-command-no-program",
    "launch-command-beyond-limits",
    "no-core",
    "core-unqueryable",
    "sorted-dir-missing",
    "sorted-dir-uncreatable",
    "dead-symlink",
    "symlink-loop",
    "filenames-unverified",
    "filenames-content-conditional",
    "file-names-unestablished",
    "file-membership-by-header",
    "file-set-across-systems",
    "save-record-ambiguous",
    "save-record-partial",
    "save-record-unrecorded",
    "file-set-claims-merged",
    "file-set-directories-unread",
    "file-set-spans-roots",
    "unknown-option-value",
    "system-directory-cleared",
    "per-game-overrides-present",
    "per-game-alternative-emulator",
    "per-game-override",
    "per-game-layer-unread",
    "per-game-build-layer-unread",
    "unverified-version",
    "invalid-save-directory",
    "appended-config-overridden",
    "appended-config-visibility-unestablished",
    "save-directory-visibility-unestablished",
    "cwd-hidden-in-sandbox",
    "appended-config-not-read",
    "invalid-screenshot-directory",
    "core-suspect",
    "core-unaudited",
    "core-multi-option",
    "core-generation-mismatch",
    "core-generation-unestablished",
    "core-option-value-unestablished",
    "core-options-unaudited",
    "option-entry-retired",
    "core-own-writes-unestablished",
    "arrangement-unverified",
    "arrangement-version-drifted",
    "sandbox-path-untranslated",
    "app-relative-path-unexpanded",
    "cfg-line-dropped",
    "cfg-value-rejected",
    "content-dir-observation",
    "content-path-unnamed",
    "core-savestates-unsupported",
    "no-firmware-declaration",
    "no-firmware-requirement",
    "firmware-declaration-unknown",
    "firmware-packaged-declaration",
    "firmware-builtin-replacement",
    # The save route's refusal word, doubling as the firmware route's caveat
    # for the same fact — one fact, one code on both routes.
    "emulator-config-unreadable",
    # A settings file that is not there: the caveat where the defaults name a
    # place, the refusal of the same spelling where they name none.
    "emulator-config-missing",
    "info-path-unresolved",
    "core-dir-unresolved",
    "firmware-root-missing",
    "core-not-installed",
    "core-file-foreign",
    "standalone-unsupported",
    "emulator-catalogue-unavailable",
    "firmware-unreadable",
    "firmware-identity-not-comparable",
    "firmware-supplied-source-unreadable",
    "firmware-installer-download",
    "firmware-content-unidentified",
    "system-unknown",
    "system-ambiguous",
    "system-unanimous",
    "system-pairs-conflict",
    "rom-path-undeclared",
    "rom-path-unresolved",
    "frontend-settings-unreadable",
    "system-assignment-derived",
    "core-without-systemname",
    "system-assignment-may-hide-cores",
    "system-firmware-world-knowledge",
    "firmware-core-substitute",
    "core-info-unreadable",
    "core-info-packaged",
    "emulator-catalogue-unreadable",
    "emulator-catalogue-unestablished",
    "emulator-catalogue-sealed",
    "emulator-catalogue-exclusive",
    "emulator-list-derived",
    "frontend-marker-mismatch",
    "firmware-path-obstructed",
    "firmware-path-not-a-directory",
    "firmware-directory-holds-no-candidate",
    "firmware-directory-holds-no-image",
    "firmware-path-inaccessible",
    "firmware-path-escapes-root",
    "firmware-file-linked-outside-root",
    "firmware-path-unresolvable",
    "firmware-path-names-no-file",
    "firmware-path-launch-dependent",
    "firmware-root-unusable",
    "firmware-declaration-unread",
    "firmware-content-contradictory",
    "firmware-content-unstated",
    "firmware-configured-image-missing",
    "firmware-configured-image-not-offered",
    "firmware-image-configured",
    "firmware-image-identified",
    "firmware-image-refused",
    "firmware-image-unlisted",
    "firmware-image-contradicted",
    "firmware-image-ambiguous",
    "firmware-name-spellings",
    "firmware-search-unverified",
    "firmware-search-candidates",
    "region-property-unconfirmed",
    "firmware-scan-incomplete",
    "core-enumeration-incomplete",
    "save-dir-launch-dependent",
    "save-inside-content",
    "save-inside-image",
    "savestate-inside-image",
    "savestate-support-machine-dependent",
    "save-writes-discarded",
    "save-format-build-unconfirmed",
    "save-format-unrecorded",
    "save-answer-unresolved",
    "entry-label-unknown",
    "save-part-unestablished",
    "save-files-compressed",
    "redirect-outranked",
    "save-files-shared-with-core",
    "size-fixed-except-trailing-fill",
    "core-mode-unestablished",
    "save-root-redirected",
    "save-root-revoked",
    "save-root-unresolvable",
    "save-dir-unlistable",
    "save-id-candidates",
    "active-profile-unestablished",
    "psn-save-prefix-may-differ",
    "ps3-save-prefix-may-differ",
    "ps2-save-prefix-may-differ",
    "appimage-ambiguous",
    "extra-content-folders-unstated",
    "extra-content-scanned-beside-launch",
    "content-outside-extra-content-folders",
    "package-install-unstated",
    "package-install-takes-nothing",
    "package-install-path-unread",
    "package-header-unread",
    "package-drive-unresolved",
    "package-licence-account",
    "emulator-read-unestablished",
    "emulator-config-unread",
    "feature-switch-absent",
    "patch-formats-unestablished",
    "soft-patching-applies",
    "entry-format-unclaimed",
    "archive-contents-unread",
    "entry-format-unestablished",
    "entry-format-content-unread",
    "entry-format-build-dependent",
    "opens-file-missing",
    "opens-track-refused",
    "opens-sheet-refused",
    "opens-format-refused",
    "opens-format-unread",
    "opens-playlist-refused",
    "opens-content-unread",
    "opens-file-unread",
    "opens-setting-unread",
    "opens-bound-exceeded",
    "opens-path-too-long",
    "opens-entry-ignored",
    "boot-path-missing",
    "boot-path-unestablished",
    "boot-nothing-found",
    "boot-file-unbootable",
    "boot-disc-root-missing",
    "boot-registry-unread",
    "boot-category-unestablished",
    "boot-inside-internal-drive",
    "boot-drive-unresolved",
    "boot-savestate-unread",
    "boot-iso-regions-invalid",
    "boot-iso-encryption-unread",
    "boot-iso-key-untested",
    "boot-key-folder-unresolved",
    "boot-disc-key-missing",
    "boot-disc-dir-configured",
    "boot-disc-dir-unresolved",
    "entry-takes-no-directory",
    "entry-directory-unread",
    "entry-directory-holds",
    "frontend-name-unscanned",
    "platform-unmapped",
    "platform-source-unknown",
    "platform-excluded",
    "platform-version-unapplied",
    "platform-parts-unestablished",
    "platform-source-version-differs",
    "platform-unknown",
    "platform-scraping-ignored",
    # An installation's health findings are caveats with their own stable
    # codes, and an answer computed on a broken installation carries them
    # directly — so the caveat vocabulary contains the health vocabulary by
    # construction rather than by a second list that can drift from it. The
    # envelope code "health" is deliberately absent: it retired with schema 3's
    # grammar, and a vector still spelling it names a code no resolver emits.
    *KNOWN_HEALTH_ISSUES,
}
# The codes that may stand in for "nothing could be read here". Each says a
# different thing to a client — nothing declares firmware, nothing declared
# became a requirement, what is declared could not be established, the
# identifier is unknown here, the named core is absent — and none of them may
# be read as "nothing needed". An answer whose asked pairs named no single
# system has no cores because no system was named, which the ambiguous and
# conflict codes state (#784 D44).
NOTHING_READ_CODES = {
    "no-firmware-declaration",
    "firmware-declaration-unknown",
    "system-unknown",
    "system-ambiguous",
    "system-pairs-conflict",
    "core-not-installed",
    "core-file-foreign",
}
# An identification without an identity says which kind of nothing it is: the
# table does not know this content, the request contradicts itself, or it named
# no content at all.
UNIDENTIFIED_CODES = {
    "firmware-content-unidentified",
    "firmware-content-contradictory",
    "firmware-content-unstated",
}
# The refusals a placement question may answer with instead of a location.
# "core-not-installed" is the firmware route's word for the same fact, and
# deliberately the same string: one fact, one code on both routes.
KNOWN_UNRESOLVED_CODES = {
    "appended-config-unreachable",
    "standalone-unsupported",
    "standalone-variant-unestablished",
    "core-not-installed",
    "core-file-foreign",
    "texture-wiring-unestablished",
    "mod-wiring-unestablished",
    "emulator-config-unreadable",
    "emulator-config-missing",
    "emulator-config-path-untranslatable",
    "slot-device-uninterpreted",
    "not-set-up",
    "appimage-ambiguous",
    "system-ambiguous",
}


class VectorError(Exception):
    pass


def fail(message: str) -> NoReturn:
    raise VectorError(message)


def _require_exact(name: str, obj: Any, fields: set[str], what: str) -> None:
    if not isinstance(obj, dict) or set(obj) != fields:
        fail(f"{name}: {what} must be exactly the fields {sorted(fields)}, got {obj!r}")


def _validate_handle_selector(name: str, family: str, query: Any) -> None:
    """The optional 'which handle answers this' key every query family shares.

    One spelling of the rule: the runner selects by ``kind``, so a selector
    naming something that is not a kind can never match a detected handle.
    """
    if "installation" in query and query["installation"] not in KNOWN_KINDS:
        fail(f"{name}: input.{family}.installation must be one of {sorted(KNOWN_KINDS)}")


def _validate_cwd(name: str, family: str, query: Any) -> None:
    """A working folder is an absolute path — the library refuses any other at the call."""
    if "cwd" in query and not (isinstance(query["cwd"], str) and query["cwd"].startswith("/")):
        fail(f"{name}: input.{family}.cwd must be an absolute path, got {query['cwd']!r}")


def _validate_appendconfig(name: str, family: str, query: Any) -> None:
    """The appended files as RetroArch's command line spells them — every '|'-joined path absolute."""
    if APPENDCONFIG not in query:
        return
    value = query[APPENDCONFIG]
    paths = [piece for piece in value.split("|") if piece] if isinstance(value, str) else []
    if not paths or not all(path.startswith("/") for path in paths):
        fail(f"{name}: input.{family}.appendconfig must be absolute paths joined by '|', got {value!r}")


def _validate_query(name: str, query: Any, family: str = "savefile_query") -> None:
    """A placement question asked of a core — *family* says which one it is.

    Every family in :data:`_PLAIN_QUERY_KEYS` takes the same three keys, so all
    are held to one rule; only the message names the key the vector actually
    wrote. The save and savestate
    families take the working folder and the appended files too
    (:data:`QUERY_FAMILY_FIELDS`).
    """
    if not isinstance(query, dict):
        fail(f"{name}: input.{family} must be an object")
    keys = set(query)
    fields = QUERY_FAMILY_FIELDS[family]
    if not keys or not keys <= fields:
        fail(f"{name}: input.{family} keys must be a non-empty subset of {sorted(fields)}")
    for key in keys - {"system"}:
        if not isinstance(query[key], str) or not query[key]:
            fail(f"{name}: input.{family}.{key} must be a non-empty string")
    if "system" in query:
        _validate_system_argument(f"{name}: input.{family}.system", query["system"])
    _validate_cwd(name, family, query)
    _validate_appendconfig(name, family, query)
    _validate_handle_selector(name, family, query)


def _validate_firmware_query_fields(name: str, query: Any) -> None:
    for key in ("installation", "kind", "core_so", "cwd", "content_path"):
        if key in query and (not isinstance(query[key], str) or not query[key]):
            fail(f"{name}: input.firmware_query.{key} must be a non-empty string")
    if "system" in query:
        _validate_system_argument(f"{name}: input.firmware_query.system", query["system"])
    if "verify" in query and not isinstance(query["verify"], bool):
        fail(f"{name}: input.firmware_query.verify must be a boolean")
    _validate_cwd(name, "firmware_query", query)
    if "content_path" in query and not str(query["content_path"]).startswith("/"):
        # The library refuses a relative one at the call, as launch_command does.
        fail(f"{name}: input.firmware_query.content_path must be an absolute path, got {query['content_path']!r}")
    _validate_handle_selector(name, "firmware_query", query)


def _validate_firmware_query_kind(name: str, query: Any) -> None:
    """Each kind of firmware query carries exactly what that kind answers by."""
    kind = query.get("kind")
    if kind not in KNOWN_FIRMWARE_QUERY_KINDS:
        fail(f"{name}: input.firmware_query.kind must be one of {sorted(KNOWN_FIRMWARE_QUERY_KINDS)}")
    if kind == "core" and "core_so" not in query:
        fail(f"{name}: a 'core' firmware query needs input.firmware_query.core_so")
    if kind == "system" and "system" not in query:
        fail(f"{name}: a 'system' firmware query needs input.firmware_query.system")
    if kind == "inventory" and ({"core_so", "system", "content_path"} & set(query)):
        fail(f"{name}: an 'inventory' firmware query takes neither core_so nor system nor content_path")


def _validate_firmware_query(name: str, query: Any) -> None:
    fields = QUERY_FAMILY_FIELDS["firmware_query"]
    if not isinstance(query, dict) or not set(query) <= fields:
        fail(f"{name}: input.firmware_query keys must be a subset of {sorted(fields)}")
    _validate_firmware_query_fields(name, query)
    _validate_firmware_query_kind(name, query)


def _validate_identify_query(name: str, query: Any) -> None:
    fields = QUERY_FAMILY_FIELDS["identify_query"]
    if not isinstance(query, dict) or not set(query) <= fields:
        fail(f"{name}: input.identify_query keys must be a subset of {sorted(fields)}")
    for key in ("installation", "md5", "sha1"):
        if key in query and (not isinstance(query[key], str) or not query[key]):
            fail(f"{name}: input.identify_query.{key} must be a non-empty string")
    if "size" in query and not isinstance(query["size"], int):
        fail(f"{name}: input.identify_query.size must be an integer")
    _validate_handle_selector(name, "identify_query", query)
    if not ({"md5", "sha1", "size"} & set(query)):
        fail(f"{name}: input.identify_query must state some content — md5, sha1, or size")


def _validate_entry_query(name: str, query: Any, family: str = "entry_savefile_query") -> None:
    if not isinstance(query, dict):
        fail(f"{name}: input.{family} must be an object")
    keys = set(query)
    fields = QUERY_FAMILY_FIELDS[family]
    if "system" not in keys or not keys <= fields:
        # The optional fields in the order the message has always named them.
        named = [key for key in ("label", "content_path", "cwd", APPENDCONFIG, "installation") if key in fields]
        optional = "/".join(f"'{field}'" for field in named)
        fail(f"{name}: input.{family} must carry 'system' plus optional {optional}")
    _validate_system_argument(f"{name}: input.{family}.system", query["system"])
    for key in keys - {"system"}:
        if not isinstance(query[key], str) or not query[key]:
            fail(f"{name}: input.{family}.{key} must be a non-empty string")
    _validate_cwd(name, family, query)
    _validate_appendconfig(name, family, query)
    _validate_handle_selector(name, family, query)


def _validate_catalogue_query(name: str, query: Any) -> None:
    if not isinstance(query, dict):
        fail(f"{name}: input.catalogue_query must be an object")
    keys = set(query)
    if "system" not in keys or not keys <= QUERY_FAMILY_FIELDS["catalogue_query"]:
        fail(
            f"{name}: input.catalogue_query must carry 'system' plus optional "
            "'content_path'/'installation'"
        )
    _validate_system_argument(f"{name}: input.catalogue_query.system", query["system"])
    for key in keys - {"system"}:
        if not isinstance(query[key], str) or not query[key]:
            fail(f"{name}: input.catalogue_query.{key} must be a non-empty string")
    _validate_handle_selector(name, "catalogue_query", query)


def _validate_rom_location_query(name: str, query: Any) -> None:
    if not isinstance(query, dict):
        fail(f"{name}: input.rom_location_query must be an object")
    fields = QUERY_FAMILY_FIELDS["rom_location_query"]
    if not set(query) <= fields or "system" not in query:
        fail(
            f"{name}: input.rom_location_query must carry 'system' plus optional "
            f"{sorted(fields - {'system'})}"
        )
    _validate_system_argument(f"{name}: input.rom_location_query.system", query["system"])
    _validate_handle_selector(name, "rom_location_query", query)


def _validate_rom_locations_query(name: str, query: Any) -> None:
    fields = QUERY_FAMILY_FIELDS["rom_locations_query"]
    if not isinstance(query, dict) or not set(query) <= fields:
        fail(f"{name}: input.rom_locations_query keys must be a subset of {sorted(fields)}")
    _validate_handle_selector(name, "rom_locations_query", query)


def _validate_systems_query(name: str, query: Any) -> None:
    fields = QUERY_FAMILY_FIELDS["systems_query"]
    if not isinstance(query, dict) or not set(query) <= fields:
        fail(f"{name}: input.systems_query keys must be a subset of {sorted(fields)}")
    _validate_handle_selector(name, "systems_query", query)


def _validate_roots_query(name: str, query: Any) -> None:
    fields = QUERY_FAMILY_FIELDS["roots_query"]
    if not isinstance(query, dict) or frozenset(query) != fields:
        fail(f"{name}: input.roots_query must carry exactly {sorted(fields)}")
    if query["installation"] not in ROOTS_KINDS:
        fail(f"{name}: input.roots_query.installation must be one of {sorted(ROOTS_KINDS)}")


def _validate_launch_command_query(name: str, query: Any) -> None:
    # The file and its system are the question's subject; the label is the one
    # optional choice of entry, and an absolute path is what the question takes.
    if not isinstance(query, dict):
        fail(f"{name}: input.launch_command_query must be an object")
    keys = set(query)
    if not {"system", "content_path"} <= keys or not keys <= QUERY_FAMILY_FIELDS["launch_command_query"]:
        fail(
            f"{name}: input.launch_command_query must carry 'system' and 'content_path' plus "
            "optional 'label' and 'installation'"
        )
    _validate_system_argument(f"{name}: input.launch_command_query.system", query["system"])
    for key in keys - {"system"}:
        if not isinstance(query[key], str) or not query[key]:
            fail(f"{name}: input.launch_command_query.{key} must be a non-empty string")
    if not query["content_path"].startswith("/"):
        fail(f"{name}: input.launch_command_query.content_path must be absolute")
    _validate_handle_selector(name, "launch_command_query", query)


def _validate_extra_content_query(name: str, query: Any) -> None:
    # The system names whose entry is asked about; the label and the content
    # path are optional, and a path is absolute as the question requires.
    if not isinstance(query, dict):
        fail(f"{name}: input.extra_content_query must be an object")
    keys = set(query)
    if "system" not in keys or not keys <= QUERY_FAMILY_FIELDS["extra_content_query"]:
        fail(f"{name}: input.extra_content_query must carry 'system' plus optional 'label', 'content_path' and 'installation'")
    _validate_system_argument(f"{name}: input.extra_content_query.system", query["system"])
    for key in keys - {"system"}:
        if not isinstance(query[key], str) or not query[key]:
            fail(f"{name}: input.extra_content_query.{key} must be a non-empty string")
    if "content_path" in query and not query["content_path"].startswith("/"):
        fail(f"{name}: input.extra_content_query.content_path must be absolute")
    _validate_handle_selector(name, "extra_content_query", query)


def _validate_package_install_query(name: str, query: Any) -> None:
    # The system and the absolute path are the question's subject; the label
    # is optional.
    if not isinstance(query, dict):
        fail(f"{name}: input.package_install_query must be an object")
    keys = set(query)
    if not {"system", "content_path"} <= keys <= QUERY_FAMILY_FIELDS["package_install_query"]:
        fail(
            f"{name}: input.package_install_query must carry 'system' and 'content_path' plus optional 'label' "
            "and 'installation'"
        )
    _validate_system_argument(f"{name}: input.package_install_query.system", query["system"])
    for key in keys - {"system"}:
        if not isinstance(query[key], str) or not query[key]:
            fail(f"{name}: input.package_install_query.{key} must be a non-empty string")
    if not query["content_path"].startswith("/"):
        fail(f"{name}: input.package_install_query.content_path must be absolute")
    _validate_handle_selector(name, "package_install_query", query)


def _validate_save_portability_query(name: str, query: Any) -> None:
    # The system and the two labels are the question's subject; the rest are
    # the save question's own arguments, held to its rules.
    if not isinstance(query, dict):
        fail(f"{name}: input.save_portability_query must be an object")
    keys = set(query)
    if not {"system", "source", "target"} <= keys or not keys <= QUERY_FAMILY_FIELDS["save_portability_query"]:
        fail(
            f"{name}: input.save_portability_query must carry 'system', 'source' and 'target' plus "
            "optional 'content_path', 'cwd', 'appendconfig' and 'installation'"
        )
    _validate_system_argument(f"{name}: input.save_portability_query.system", query["system"])
    for key in keys - {"system"}:
        if not isinstance(query[key], str) or not query[key]:
            fail(f"{name}: input.save_portability_query.{key} must be a non-empty string")
    if query["source"] == query["target"]:
        fail(f"{name}: input.save_portability_query names one entry twice, which the library refuses at the call")
    _validate_cwd(name, "save_portability_query", query)
    _validate_appendconfig(name, "save_portability_query", query)
    _validate_handle_selector(name, "save_portability_query", query)


def _validate_launchable_query(name: str, query: Any) -> None:
    # Both halves are the question's subject: a verdict without a path has
    # nothing to hand the emulator, and one without a system has no entry
    # to judge.
    if not isinstance(query, dict):
        fail(f"{name}: input.launchable_query must be an object")
    keys = set(query)
    if not {"system", "content_path"} <= keys or not keys <= QUERY_FAMILY_FIELDS["launchable_query"]:
        fail(
            f"{name}: input.launchable_query must carry 'system' and 'content_path' plus "
            "optional 'label' and 'installation'"
        )
    _validate_system_argument(f"{name}: input.launchable_query.system", query["system"])
    for key in keys - {"system"}:
        if not isinstance(query[key], str) or not query[key]:
            fail(f"{name}: input.launchable_query.{key} must be a non-empty string")
    _validate_handle_selector(name, "launchable_query", query)


def _validate_platform_systems_query(name: str, query: Any) -> None:
    if not isinstance(query, dict):
        fail(f"{name}: input.platform_systems_query must be an object")
    keys = set(query)
    if not {"vocabulary", "value"} <= keys or not keys <= QUERY_FAMILY_FIELDS["platform_systems_query"]:
        fail(
            f"{name}: input.platform_systems_query must carry 'vocabulary' and 'value' plus "
            "optional 'installation'"
        )
    # Any source may be asked: one the table does not hold answers unknown.
    if not isinstance(query["vocabulary"], str) or not query["vocabulary"]:
        fail(f"{name}: input.platform_systems_query.vocabulary must be a non-empty string")
    if not isinstance(query["value"], str) or not query["value"]:
        fail(f"{name}: input.platform_systems_query.value must be a non-empty string")
    _validate_handle_selector(name, "platform_systems_query", query)


def _validate_platform_pairs_query(name: str, query: Any) -> None:
    if not isinstance(query, dict) or not {"pairs"} <= set(query) <= QUERY_FAMILY_FIELDS["platform_pairs_query"]:
        fail(f"{name}: input.platform_pairs_query must carry 'pairs' plus optional 'installation'")
    _validate_pairs(f"{name}: input.platform_pairs_query", query["pairs"])
    _validate_handle_selector(name, "platform_pairs_query", query)


def _validate_platform_ids_query(name: str, query: Any) -> None:
    if not isinstance(query, dict) or not {"system"} <= set(query) <= QUERY_FAMILY_FIELDS["platform_ids_query"]:
        fail(
            f"{name}: input.platform_ids_query must carry 'system' plus optional 'installation'"
        )
    _validate_system_argument(f"{name}: input.platform_ids_query.system", query["system"])
    _validate_handle_selector(name, "platform_ids_query", query)


def _validate_aggregate_question(name: str, query: dict[str, Any]) -> None:
    """Each question carries what that question is asked by, and nothing else.

    Both halves come off :data:`AGGREGATE_QUESTION_FIELDS`, so a question
    cannot end up with its missing keys refused and its stray ones accepted:
    a key the runner does not pass on for this question is a vector stating
    something no answer below can reflect.
    """
    question = query.get("question")
    if question not in AGGREGATE_QUESTION_FIELDS:
        fail(f"{name}: input.aggregate_query.question must be one of {sorted(AGGREGATE_QUESTION_FIELDS)}")
    required, optional = AGGREGATE_QUESTION_FIELDS[question]
    keys = set(query)
    missing = sorted(required - keys)
    if missing:
        fail(f"{name}: a {question!r} aggregate query needs {missing}")
    stray = sorted(keys - required - optional)
    if stray:
        fail(f"{name}: a {question!r} aggregate query is not asked by {stray} — the runner never passes it on")


def _validate_aggregate_query(name: str, query: Any) -> None:
    if not isinstance(query, dict):
        fail(f"{name}: input.aggregate_query must be an object")
    # Naming a handle here would ask the aggregate to choose one, which is the
    # one thing it does not do: it asks every detected installation. Its own
    # message, because "not asked by" would read as a missing feature.
    if "installation" in query:
        fail(
            f"{name}: input.aggregate_query takes no 'installation' — the aggregate asks every "
            "detected handle; use the query family of a single question to name one"
        )
    if "system" in query:
        _validate_system_argument(f"{name}: input.aggregate_query.system", query["system"])
    for key in set(query) - {"system"}:
        if not isinstance(query[key], str) or not query[key]:
            fail(f"{name}: input.aggregate_query.{key} must be a non-empty string")
    _validate_aggregate_question(name, query)
    _validate_cwd(name, "aggregate_query", query)
    _validate_appendconfig(name, "aggregate_query", query)


def _scoped_digest_field(key: Any) -> tuple[str, int] | None:
    """``"md5:524288"`` read as its algorithm and its scope, or ``None``.

    The blob key an emulator that hashes a fixed prefix needs: the digest of
    the file's first N bytes, which is a fact about different bytes from the
    file's own digest. One spelling per state, so the scope is written in
    decimal with no leading zero and must be at least one byte — a zero-byte
    scope is the digest of nothing, and ``042`` would be a second spelling of
    ``42``.
    """
    if not isinstance(key, str):
        return None
    algorithm, separator, scope = key.partition(":")
    if not separator or algorithm not in ("md5", "sha1") or not scope.isdigit():
        return None
    if scope != str(int(scope)) or int(scope) < 1:
        return None
    return algorithm, int(scope)


def _validate_scoped_digest(name: str, path: str, key: str, scope: int, size: Any) -> None:
    """One scoped digest key, against the size the same blob states.

    A scope at least the file's own length answers what the whole-file digest
    answers, so stating it separately is one fact written twice — refused here
    rather than resolved, because the two spellings can disagree and the
    machine reads only one of them.
    """
    if isinstance(size, int) and size <= scope:
        fail(
            f"{name}: input.files[{path!r}].{key} scopes a digest to {scope} bytes over a file "
            f"of {size} — that read yields the whole file, so the bare algorithm states it"
        )


def _validate_blob_spec(name: str, path: str, spec: Any) -> None:
    # A binary blob: it exists, reads as invalid-text, and answers the
    # declared identity for file_size / file_digest.
    unknown = sorted(key for key in spec if key not in BLOB_FIELDS and _scoped_digest_field(key) is None)
    if not set(spec) or unknown:
        fail(
            f"{name}: input.files[{path!r}] blob spec keys must be non-empty and each one of "
            f"{sorted(BLOB_FIELDS)} or a scoped digest 'md5:<bytes>' / 'sha1:<bytes>' — got {unknown}"
        )
    if "size" in spec and (not isinstance(spec["size"], int) or spec["size"] < 0):
        fail(f"{name}: input.files[{path!r}].size must be a non-negative integer")
    for key in spec:
        scoped = _scoped_digest_field(key)
        if key != "size" and (not isinstance(spec[key], str) or not spec[key]):
            fail(f"{name}: input.files[{path!r}].{key} must be a non-empty string")
        if scoped is not None:
            _validate_scoped_digest(name, path, key, scoped[1], spec.get("size"))


def _validate_status_spec(name: str, path: str, spec: dict[str, Any]) -> None:
    # A read failure, optionally with the size the stat still answers: a
    # chmod-000 file is a file of a known size whose bytes cannot be read.
    # No digest may join it — that is the read this file does not survive.
    #
    # Stricter than FixtureMachine on purpose, and this is the one place the
    # two are allowed to differ: the machine's grammar is convenience for
    # hand-written unit fixtures, while the corpus is the normative artifact a
    # port is checked against, so each state gets exactly ONE spelling here. A
    # blob and {"status": "invalid-text", ...} describe the same file; a port
    # author comparing two vectors must not have to work out that they agree.
    if spec["status"] not in KNOWN_FILE_STATUSES or not set(spec) <= {"status", "size"}:
        fail(
            f"{name}: input.files[{path!r}] status spec must be "
            f"{{'status': one of {sorted(KNOWN_FILE_STATUSES)}}}, optionally with 'size'"
        )
    if "size" in spec and (not isinstance(spec["size"], int) or spec["size"] < 0):
        fail(f"{name}: input.files[{path!r}].size must be a non-negative integer")


def _validate_file_spec(name: str, path: str, spec: Any) -> None:
    """One input.files entry: string content, a read failure, or a blob."""
    if isinstance(spec, str):
        return
    if not isinstance(spec, dict):
        fail(f"{name}: input.files[{path!r}] must be string content or an object spec")
    if "status" in spec:
        _validate_status_spec(name, path, spec)
        return
    _validate_blob_spec(name, path, spec)


def _validate_input_files(name: str, files: Any) -> None:
    if not isinstance(files, dict):
        fail(f"{name}: input.files must be an object")
    for path, spec in files.items():
        if not isinstance(path, str):
            fail(f"{name}: input.files keys must be strings")
        _validate_file_spec(name, path, spec)


def _validate_input_paths(name: str, inp: Any) -> None:
    """The directories, unreadable paths, and links a fixture machine declares."""
    for list_key in ("dirs", "inaccessible", "unlistable"):
        entries = inp.get(list_key, [])
        if not isinstance(entries, list) or not all(isinstance(e, str) and e for e in entries):
            fail(f"{name}: input.{list_key} must be a list of non-empty path strings")
    # The two unreadable lists answer opposite things about the same question —
    # does the stat succeed? — so a path in both describes no machine. It is
    # worth refusing rather than resolving, because the tempting reading is
    # that both together spell a mode-000 directory: they do not. Such a
    # directory answers *directory* for itself and belongs in 'unlistable'
    # alone; 'inaccessible' would make the resolver refuse it a step earlier
    # than the real machine does, and the vector would prove the wrong path.
    contradictory = sorted(set(inp.get("inaccessible", [])) & set(inp.get("unlistable", [])))
    if contradictory:
        fail(
            f"{name}: {contradictory} are in both input.inaccessible and input.unlistable — a path "
            "whose stat fails cannot also be a directory whose stat succeeds. A mode-000 directory "
            "is 'unlistable'; name its children in 'inaccessible' if they matter."
        )
    symlinks = inp.get("symlinks", {})
    if not isinstance(symlinks, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in symlinks.items()
    ):
        fail(f"{name}: input.symlinks must be an object of link paths to target strings")


def _validate_core_options(name: str, so_path: str, options: Any) -> None:
    if not isinstance(options, dict):
        fail(f"{name}: input.cores[{so_path!r}].options must be an object of option definitions")
    for opt_key, opt_spec in options.items():
        if (
            not isinstance(opt_key, str)
            or not isinstance(opt_spec, dict)
            or not set(opt_spec) <= {"default", "values"}
            or not isinstance(opt_spec.get("values", []), list)
        ):
            fail(
                f"{name}: input.cores[{so_path!r}].options[{opt_key!r}] must be "
                "{'default': str|null, 'values': [str, ...]}"
            )


# The probe states a fixture core may declare — mirrored from FixtureMachine
# (atlas/machine.py): every way a probe goes unanswered that a declaration can
# state about a path it names. "binary-inaccessible" is not among them, because
# that is what a path with nothing at it answers: a fixture states it by
# declaring no core there, the way an absent AppImage is an undeclared path.
CORE_STATES = {"no-interpreter", "not-started", "unloadable", "crashed", "timed-out", "unusable"}


def _validate_input_cores(name: str, cores: Any) -> None:
    if not isinstance(cores, dict):
        fail(f"{name}: input.cores must be an object of .so paths to core answers")
    for so_path, spec in cores.items():
        if not isinstance(so_path, str):
            fail(f"{name}: input.cores keys must be strings")
        _validate_core_spec(name, so_path, spec)


def _validate_core_spec(name: str, so_path: str, spec: Any) -> None:
    """The three spellings one declared core may have, and no fourth."""
    if spec is None:
        return  # present, and the loader refuses it
    if isinstance(spec, str):
        if spec not in CORE_STATES:
            fail(f"{name}: core {so_path!r} state must be one of {sorted(CORE_STATES)}, got {spec!r}")
        return
    if not isinstance(spec, dict) or not isinstance(spec.get("library_name"), str):
        fail(
            f"{name}: input.cores[{so_path!r}] must be null, one of {sorted(CORE_STATES)}, "
            "or an object with a string library_name"
        )
    options = spec.get("options")
    if options is not None:
        _validate_core_options(name, so_path, options)


# Which validator each optional query key goes through. Three groups, because
# there are three shapes of question and not fifteen: a placement question asked
# of a core, the same asked through a catalogue entry, and the ones that carry
# their own vocabulary. The key doubles as the label a failure reports under, so
# the table states the pairing once instead of repeating it per family — and a
# family added tomorrow is a line here rather than another branch.
_PLAIN_QUERY_KEYS = (
    "savefile_query",
    "savestate_query",
    "screenshot_query",
    "texture_query",
    "mod_query",
    "soft_patch_query",
)
_ENTRY_QUERY_KEYS = (
    "entry_savefile_query",
    "entry_savestate_query",
    "entry_texture_query",
    "entry_mod_query",
)
_OWN_QUERY_VALIDATORS = {
    "aggregate_query": _validate_aggregate_query,
    "catalogue_query": _validate_catalogue_query,
    "systems_query": _validate_systems_query,
    "launchable_query": _validate_launchable_query,
    "launch_command_query": _validate_launch_command_query,
    "extra_content_query": _validate_extra_content_query,
    "package_install_query": _validate_package_install_query,
    "save_portability_query": _validate_save_portability_query,
    "rom_location_query": _validate_rom_location_query,
    "rom_locations_query": _validate_rom_locations_query,
    "firmware_query": _validate_firmware_query,
    "identify_query": _validate_identify_query,
    "platform_systems_query": _validate_platform_systems_query,
    "platform_pairs_query": _validate_platform_pairs_query,
    "platform_ids_query": _validate_platform_ids_query,
    "roots_query": _validate_roots_query,
}


def _validate_soft_patch_subject(name: str, inp: Any) -> None:
    """The one query whose content is required rather than optional.

    The content is that question's subject, not a modifier: the patch files are
    named after it, so a query without one asks about no file at all. Its own
    rule rather than a branch inside the dispatch, because it is a statement
    about that question and not about how queries are shaped.
    """
    query = inp.get("soft_patch_query")
    if query is not None and not query.get("content_path"):
        fail(f"{name}: soft_patch_query must name the content_path it asks about")


def _validate_input_queries(name: str, inp: Any) -> None:
    """The optional question an input asks, at most one shape per family."""
    for key in _PLAIN_QUERY_KEYS:
        if key in inp:
            _validate_query(name, inp[key], key)
    for key in _ENTRY_QUERY_KEYS:
        if key in inp:
            _validate_entry_query(name, inp[key], key)
    for key, validate in _OWN_QUERY_VALIDATORS.items():
        if key in inp:
            validate(name, inp[key])
    _validate_soft_patch_subject(name, inp)


def _validate_input(name: str, inp: Any) -> None:
    if not isinstance(inp, dict):
        fail(f"{name}: input must be an object")
    keys = set(inp)
    if not INPUT_FIELDS_REQUIRED <= keys or not keys <= (INPUT_FIELDS_REQUIRED | INPUT_FIELDS_OPTIONAL):
        fail(f"{name}: input keys must be {sorted(INPUT_FIELDS_REQUIRED)} plus optional {sorted(INPUT_FIELDS_OPTIONAL)}")
    if not isinstance(inp["home"], str) or not inp["home"]:
        fail(f"{name}: input.home must be a non-empty string")
    _validate_input_files(name, inp["files"])
    _validate_input_paths(name, inp)
    _validate_input_cores(name, inp.get("cores", {}))
    _validate_input_appimages(name, inp.get("appimages", {}))
    _validate_input_appimage_stamps(name, inp.get("appimage_stamps", {}), inp.get("appimages", {}))
    _validate_input_ps2_bios_headers(name, inp.get("ps2_bios_headers", {}), inp["files"])
    _validate_input_ps3_files(name, inp.get("ps3_files", {}), inp["files"])
    _validate_input_dolphin_discs(name, inp.get("dolphin_discs", {}), inp["files"])
    _validate_input_switch_packages(name, inp.get("switch_packages", {}), inp["files"])
    _validate_input_eden_profiles(name, inp.get("eden_profiles", {}), inp["files"])
    _validate_input_psp_discs(name, inp.get("psp_discs", {}), inp["files"])
    _validate_input_ps2_discs(name, inp.get("ps2_discs", {}), inp["files"])
    _validate_input_pcsx2_superblocks(name, inp.get("pcsx2_superblocks", {}), inp["files"])
    _validate_input_psp_param_sfos(name, inp.get("psp_param_sfos", {}), inp["files"])
    _validate_input_n3ds_roms(name, inp.get("n3ds_roms", {}), inp["files"])
    _validate_input_wua_archives(name, inp.get("wua_archives", {}), inp["files"])
    _validate_input_ps3_titles(name, inp.get("ps3_titles", {}), inp["files"])
    _validate_input_archives(name, inp.get("archives", {}), inp["files"])
    _validate_input_disc_identities(name, inp.get("disc_identities", {}), inp["files"], inp.get("archives", {}))
    _validate_input_archive_texts(name, inp.get("archive_texts", {}), inp.get("archives", {}))
    _validate_input_whdload_slaves(name, inp.get("whdload_slaves", {}), inp)
    _validate_input_queries(name, inp)


# The AppImage modeling vocabulary — mirrored from FixtureMachine
# (atlas/machine.py): whole-archive states RealMachine can report short of
# opening the image, and per-entry states short of the entry's text. An absent
# AppImage is an undeclared path, an absent entry an undeclared entry.
APPIMAGE_STATES = {"unreadable", "not-appimage", "capability-missing"}
APPIMAGE_ENTRY_STATES = {"unreadable", "invalid-text"}


def _validate_input_appimages(name: str, appimages: Any) -> None:
    if not isinstance(appimages, dict):
        fail(f"{name}: input.appimages must be an object")
    for path, spec in appimages.items():
        if not isinstance(path, str) or not path.startswith("/"):
            fail(f"{name}: appimage paths must be absolute, got {path!r}")
        _validate_appimage_spec(name, path, spec)


def _validate_appimage_spec(name: str, path: str, spec: Any) -> None:
    if isinstance(spec, str):
        if spec not in APPIMAGE_STATES:
            fail(
                f"{name}: appimage {path!r} whole-archive state must be one of "
                f"{sorted(APPIMAGE_STATES)}, got {spec!r}"
            )
        return
    if not isinstance(spec, dict):
        fail(f"{name}: appimage {path!r} must map entries or name a whole-archive state")
    for inner, value in spec.items():
        _validate_appimage_entry(name, path, inner, value)


def _validate_appimage_entry(name: str, path: str, inner: Any, value: Any) -> None:
    if not isinstance(inner, str) or not inner or inner.startswith("/"):
        fail(f"{name}: appimage {path!r} entry names must be relative paths, got {inner!r}")
    if isinstance(value, str):
        return
    if (
        not isinstance(value, dict)
        or set(value) != {"status"}
        or value["status"] not in APPIMAGE_ENTRY_STATES
    ):
        fail(
            f"{name}: appimage {path!r} entry {inner!r} must be text or "
            f"{{'status': one of {sorted(APPIMAGE_ENTRY_STATES)}}}"
        )


# The stamp-read modeling vocabulary — mirrored from FixtureMachine
# (atlas/machine.py): the two states the search reaches over bytes it read,
# short of the stamp itself. A stamp describes an AppImage entry's bytes, so
# it names an entry an image declared with entries carries, and not one
# declared unreadable; a declared entry with no stamp answers "no-stamp" at
# the seam, which keeps a vector that forgot the key from passing a build off
# as stamped.
APPIMAGE_STAMP_STATES = {"no-stamp", "ambiguous"}


def _validate_input_appimage_stamps(name: str, stamps: Any, appimages: Any) -> None:
    if not isinstance(stamps, dict):
        fail(f"{name}: input.appimage_stamps must be an object")
    for path, entries in stamps.items():
        image = appimages.get(path)
        if not isinstance(image, dict):
            fail(f"{name}: appimage stamp {path!r} must name an appimage declared with entries")
        if not isinstance(entries, dict):
            fail(f"{name}: appimage stamp {path!r} must map entries to a stamp or a state")
        for inner, stamp in entries.items():
            _validate_appimage_stamp(name, path, image, inner, stamp)


def _validate_appimage_stamp(name: str, path: str, image: dict[str, Any], inner: Any, stamp: Any) -> None:
    if inner not in image:
        fail(f"{name}: appimage stamp {path!r} entry {inner!r} must name an entry the appimage declares")
    if isinstance(image[inner], dict) and image[inner].get("status") == "unreadable":
        fail(f"{name}: appimage stamp {path!r} entry {inner!r} sits on an unreadable entry, which no search reads")
    if not isinstance(stamp, str) or not stamp:
        fail(
            f"{name}: appimage stamp {path!r} entry {inner!r} must be the stamp or one of "
            f"{sorted(APPIMAGE_STAMP_STATES)}"
        )


# The PS2 BIOS header modeling vocabulary — mirrored from FixtureMachine
# (atlas/machine.py): the states RealMachine can report about a file it
# opened, short of the two strings the ROMDIR walk yields. A header describes
# a declared file's bytes, so its path names one, and not one declared
# unreadable; a declared file with no header answers "missing" at the seam,
# which the folder route states as a read that did not happen.
PS2_BIOS_HEADER_STATES = {"unreadable", "not-a-bios"}
PS2_BIOS_HEADER_FIELDS = {"romver", "serial"}
# The lengths the core reads the two strings at (pcsx2/ps2/BiosTools.cpp:85,
# :95 at 14d19f8): fourteen bytes of version, a serial of at most fifteen.
PS2_BIOS_ROMVER_LENGTH = 14
PS2_BIOS_SERIAL_LENGTH = 15


def _validate_input_ps2_bios_headers(name: str, headers: Any, files: Any) -> None:
    if not isinstance(headers, dict):
        fail(f"{name}: input.ps2_bios_headers must be an object")
    for path, spec in headers.items():
        if not isinstance(path, str) or path not in files:
            fail(f"{name}: ps2 bios header {path!r} must name a declared file")
        file_spec = files[path]
        if isinstance(file_spec, dict) and file_spec.get("status") == "unreadable":
            fail(f"{name}: ps2 bios header {path!r} sits on an unreadable file, whose bytes answer no test")
        _validate_ps2_bios_header_spec(name, path, spec)


def _validate_ps2_bios_header_spec(name: str, path: str, spec: Any) -> None:
    if isinstance(spec, str):
        if spec not in PS2_BIOS_HEADER_STATES:
            fail(
                f"{name}: ps2 bios header {path!r} state must be one of "
                f"{sorted(PS2_BIOS_HEADER_STATES)}, got {spec!r}"
            )
        return
    if not isinstance(spec, dict) or set(spec) != PS2_BIOS_HEADER_FIELDS:
        fail(
            f"{name}: ps2 bios header {path!r} must be a state or an object with exactly "
            f"{sorted(PS2_BIOS_HEADER_FIELDS)}"
        )
    if not all(isinstance(value, str) for value in spec.values()):
        fail(f"{name}: ps2 bios header {path!r} romver and serial must be strings")
    # The strings stand for the bytes the core reads, so each character is one
    # byte (latin-1) — which also makes the character counts below byte counts.
    for key in ("romver", "serial"):
        if any(ord(char) > 0xFF for char in spec[key]):
            fail(f"{name}: ps2 bios header {path!r} {key} must be one byte per character (latin-1)")
    if len(spec["romver"]) != PS2_BIOS_ROMVER_LENGTH:
        fail(f"{name}: ps2 bios header {path!r} romver must be {PS2_BIOS_ROMVER_LENGTH} characters")
    if len(spec["serial"]) > PS2_BIOS_SERIAL_LENGTH:
        fail(f"{name}: ps2 bios header {path!r} serial must be at most {PS2_BIOS_SERIAL_LENGTH} characters")
    if "\x00" in spec["serial"]:
        fail(f"{name}: ps2 bios header {path!r} serial must carry no NUL, which a C string cannot hold")


# What RPCS3's boot reads of a file — mirrored from FixtureMachine
# (atlas/machine.py, atlas/ps3_file.py): the leading bytes, the image header
# where the file is an ISO, and the category the PARAM.SFO loader keeps, which
# only a file opening with the PARAM.SFO magic can carry and only one of the
# loader's own (PSF.cpp:274 at RPCS3 d5213de6).
PS3_FILE_FIELDS = {"magic", "iso", "category", "savestate"}
# The eight bytes an uncompressed RPCS3 savestate opens with (savestate_utils.cpp:189).
PS3_SAVESTATE_MAGIC = "RPCS3SAV"
PS3_SAVESTATE_LEADING = PS3_SAVESTATE_MAGIC[:4]
PS3_ISO_FIELDS = {"regions", "watermark"}
PS3_ISO_OPTIONAL = {"blocks"}
PS3_ISO_BLOCKS = {"clear", "encrypted", "none"}
PS3_ISO_WATERMARKS = {"encrypted", "decrypted"}
PS3_PSF_MAGIC = "\x00PSF"
PS3_PSF_CATEGORIES = {
    "GD", "DG", "HG", "AM", "AP", "AS", "AT", "AV", "BV", "WT", "HM",
    "CB", "SF", "2P", "2G", "1P", "PP", "MN", "PE", "2D", "SD", "MS",
}  # fmt: skip


# The Dolphin disc modeling vocabulary — mirrored from FixtureMachine
# (atlas/machine.py) and atlas/dolphin_disc.py: the containers the reader
# opens, the two platforms, and the one state a declared image may answer short
# of its facts. A declared image with no entry answers "unreadable".
DOLPHIN_DISC_FIELDS = {"container", "platform", "game_id", "revision", "region_code", "title_id"}
DOLPHIN_DISC_CONTAINERS = {"plain", "ciso", "gcz", "wbfs", "wia", "rvz"}
DOLPHIN_DISC_PLATFORMS = {"gc", "wii"}
DOLPHIN_DISC_STATES = {"not-a-disc"}


def _validate_input_dolphin_discs(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.dolphin_discs must be an object")
    for path, spec in declared.items():
        if not isinstance(path, str) or path not in files:
            fail(f"{name}: dolphin disc {path!r} must name a declared file")
        file_spec = files[path]
        if isinstance(file_spec, dict) and file_spec.get("status") == "unreadable":
            fail(f"{name}: dolphin disc {path!r} sits on an unreadable file, whose bytes state nothing")
        if isinstance(spec, str) and spec in DOLPHIN_DISC_STATES:
            continue
        _validate_dolphin_disc_spec(name, path, spec)


# switch_packages: the path of a Switch package `files` declares -> the file
# names its PFS0 header lists, or "not-a-package". A declared file with no
# entry answers "unreadable".
SWITCH_PACKAGE_STATES = {"not-a-package"}
# eden_profiles: the path of an Eden profiles.dat `files` declares -> the UUIDs
# of the users it lists (at most eight, each thirty-two lowercase hex digits,
# not all zero), or "short".
EDEN_PROFILES_STATES = {"short"}


def _declared_readable(name: str, what: str, path: Any, files: Any) -> None:
    if not isinstance(path, str) or path not in files:
        fail(f"{name}: {what} {path!r} must name a declared file")
    file_spec = files[path]
    if isinstance(file_spec, dict) and file_spec.get("status") == "unreadable":
        fail(f"{name}: {what} {path!r} sits on an unreadable file, whose bytes state nothing")


def _validate_input_switch_packages(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.switch_packages must be an object")
    for path, spec in declared.items():
        _declared_readable(name, "switch package", path, files)
        if isinstance(spec, str) and spec in SWITCH_PACKAGE_STATES:
            continue
        if not isinstance(spec, list) or not all(isinstance(entry, str) for entry in spec):
            fail(f"{name}: switch package {path!r} must be 'not-a-package' or a list of file names")


def _validate_input_eden_profiles(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.eden_profiles must be an object")
    for path, spec in declared.items():
        _declared_readable(name, "eden profiles", path, files)
        if isinstance(spec, str) and spec in EDEN_PROFILES_STATES:
            continue
        if (
            not isinstance(spec, list)
            or len(spec) > 8
            or not all(
                isinstance(uuid, str) and re.fullmatch("[0-9a-f]{32}", uuid) is not None and uuid != "0" * 32
                for uuid in spec
            )
        ):
            fail(
                f"{name}: eden profiles {path!r} must be 'short' or at most eight UUIDs of thirty-two "
                "lowercase hex digits, not all zero"
            )


# psp_discs: the path of a PSP disc image `files` declares -> what PPSSPP reads
# of it, {"container": "iso", "disc_id": <DISC_ID as stated>}, or
# "format-not-read" (a CSO, PBP or CHD) / "not-a-disc". psp_param_sfos: the
# path of a PARAM.SFO `files` declares -> the keys it holds, or "not-an-sfo".
PSP_DISC_STATES = {"format-not-read", "not-a-disc"}
PSP_PARAM_SFO_STATES = {"not-an-sfo"}


def _validate_input_psp_discs(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.psp_discs must be an object")
    for path, spec in declared.items():
        _declared_readable(name, "psp disc", path, files)
        if isinstance(spec, str) and spec in PSP_DISC_STATES:
            continue
        if (
            not isinstance(spec, dict)
            or set(spec) != {"container", "disc_id"}
            or spec["container"] != "iso"
            or not isinstance(spec["disc_id"], str)
            or not spec["disc_id"]
        ):
            fail(
                f"{name}: psp disc {path!r} must be 'format-not-read', 'not-a-disc' or "
                '{"container": "iso", "disc_id": <non-empty string>}'
            )


# ps2_discs: the path of a PS2 disc image `files` declares -> the boot line
# PCSX2 names it by, {"disc_type": "ps2"|"ps1", "boot": <the BOOT2/BOOT value
# as written>}, or "format-not-read" / "not-a-disc". pcsx2_superblocks: the
# path of a folder card's _pcsx2_superblock `files` declares -> "formatted" or
# "unformatted".
PS2_DISC_STATES = {"format-not-read", "not-a-disc"}
PS2_DISC_TYPES = {"ps2", "ps1"}
PCSX2_SUPERBLOCK_STATES = {"formatted", "unformatted"}


def _validate_input_ps2_discs(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.ps2_discs must be an object")
    for path, spec in declared.items():
        _declared_readable(name, "ps2 disc", path, files)
        if isinstance(spec, str) and spec in PS2_DISC_STATES:
            continue
        if (
            not isinstance(spec, dict)
            or set(spec) != {"disc_type", "boot"}
            or spec["disc_type"] not in PS2_DISC_TYPES
            or not isinstance(spec["boot"], str)
            or "\0" in spec["boot"]
        ):
            fail(
                f"{name}: ps2 disc {path!r} must be 'format-not-read', 'not-a-disc' or "
                '{"disc_type": "ps2"|"ps1", "boot": <string>}'
            )


def _validate_input_pcsx2_superblocks(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.pcsx2_superblocks must be an object")
    for path, spec in declared.items():
        _declared_readable(name, "pcsx2 superblock", path, files)
        if spec not in PCSX2_SUPERBLOCK_STATES:
            fail(f"{name}: pcsx2 superblock {path!r} must be one of {sorted(PCSX2_SUPERBLOCK_STATES)}")


def _validate_input_psp_param_sfos(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.psp_param_sfos must be an object")
    for path, spec in declared.items():
        _declared_readable(name, "psp param.sfo", path, files)
        if isinstance(spec, str) and spec in PSP_PARAM_SFO_STATES:
            continue
        if (
            not isinstance(spec, list)
            or not all(isinstance(key, str) and key for key in spec)
            or len(set(spec)) != len(spec)
        ):
            fail(f"{name}: psp param.sfo {path!r} must be 'not-an-sfo' or a list of distinct non-empty keys")


# wua_archives: the path of a Wii U archive `files` declares -> its top-level
# title folders, {"title_folders": ["<16 hex>_v<version>", ...]} in the
# archive's order, or "format-not-read" / "not-an-archive".
WUA_ARCHIVE_STATES = {"format-not-read", "not-an-archive"}
_WUA_TITLE_FOLDER = re.compile(r"[0-9a-fA-F]{16}_v(0|[1-9][0-9]{0,4})")


def _is_wua_title_folder(value: Any) -> bool:
    match = isinstance(value, str) and _WUA_TITLE_FOLDER.fullmatch(value)
    return bool(match) and int(value.split("_v", 1)[1]) <= 0xFFFF


def _validate_input_wua_archives(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.wua_archives must be an object")
    for path, spec in declared.items():
        _declared_readable(name, "wua archive", path, files)
        if isinstance(spec, str) and spec in WUA_ARCHIVE_STATES:
            continue
        if (
            not isinstance(spec, dict)
            or set(spec) != {"title_folders"}
            or not isinstance(spec["title_folders"], list)
            or not all(_is_wua_title_folder(folder) for folder in spec["title_folders"])
        ):
            fail(
                f"{name}: wua archive {path!r} must be one of {sorted(WUA_ARCHIVE_STATES)} or "
                '{"title_folders": ["<16 hex>_v<version>", ...]}'
            )


# n3ds_roms: the path of a 3DS image `files` declares -> what Azahar reads of it,
# {"container": "ncsd"|"ncch", "program_id": <16 hex>, "extdata_id": <16 hex>|null,
# "extdata_basis": "exheader-id"|"extended-access-first"|null}, or
# "format-not-read" / "encrypted" / "not-a-rom".
N3DS_ROM_STATES = {"format-not-read", "encrypted", "not-a-rom"}
N3DS_ROM_FIELDS = {"container", "program_id", "extdata_id", "extdata_basis"}
N3DS_EXTDATA_BASES = {"exheader-id", "extended-access-first"}
_HEX16 = re.compile(r"[0-9a-f]{16}")


def _validate_input_n3ds_roms(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.n3ds_roms must be an object")
    for path, spec in declared.items():
        _declared_readable(name, "n3ds rom", path, files)
        if isinstance(spec, str) and spec in N3DS_ROM_STATES:
            continue
        if (
            not isinstance(spec, dict)
            or set(spec) != N3DS_ROM_FIELDS
            or spec["container"] not in ("ncsd", "ncch")
            or not isinstance(spec["program_id"], str)
            or not _HEX16.fullmatch(spec["program_id"])
        ):
            fail(
                f"{name}: n3ds rom {path!r} must be one of {sorted(N3DS_ROM_STATES)} or "
                '{"container": "ncsd"|"ncch", "program_id": <16 lowercase hex>, "extdata_id", "extdata_basis"}'
            )
        _validate_n3ds_extdata(name, path, spec)


# ps3_titles: the path of a PS3 game file `files` declares -> the title id it
# states, {"source": "param-sfo"|"pkg"|"iso", "title_id": <as stated>}, or
# "format-not-read" / "executable" / "no-title-id". A package may add what its
# metadata states: "content_type" (an unsigned 32-bit integer) and, beside it,
# "install_dir" (a string).
PS3_TITLE_STATES = {"format-not-read", "executable", "no-title-id"}
PS3_TITLE_SOURCES = {"param-sfo", "pkg", "iso"}


def _validate_input_ps3_titles(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.ps3_titles must be an object")
    for path, spec in declared.items():
        _declared_readable(name, "ps3 title", path, files)
        if isinstance(spec, str) and spec in PS3_TITLE_STATES:
            continue
        if (
            not isinstance(spec, dict)
            or not {"source", "title_id"} <= set(spec) <= {"source", "title_id", "content_type", "install_dir"}
            or spec["source"] not in PS3_TITLE_SOURCES
            or not isinstance(spec["title_id"], str)
            or not spec["title_id"]
            or "\0" in spec["title_id"]
        ):
            fail(
                f"{name}: ps3 title {path!r} must be one of {sorted(PS3_TITLE_STATES)} or "
                '{"source": "param-sfo"|"pkg"|"iso", "title_id": <non-empty string>}'
            )
        _validate_ps3_package_metadata(name, path, spec)


def _validate_ps3_package_metadata(name: str, path: str, spec: dict[str, Any]) -> None:
    """A package's metadata, where a vector models it: a content type, and an install directory only beside one."""
    if "content_type" not in spec and "install_dir" not in spec:
        return
    content_type = spec.get("content_type")
    if (
        spec["source"] != "pkg"
        or isinstance(content_type, bool)
        or not isinstance(content_type, int)
        or not 0 <= content_type <= 0xFFFFFFFF
        or ("install_dir" in spec and not isinstance(spec["install_dir"], str))
    ):
        fail(
            f"{name}: ps3 title {path!r}: a package's metadata is content_type (an unsigned 32-bit integer) and "
            "optionally install_dir (a string) beside it"
        )


def _validate_n3ds_extdata(name: str, path: str, spec: Any) -> None:
    extdata, basis = spec["extdata_id"], spec["extdata_basis"]
    if extdata is None and basis is None:
        return
    if (
        not isinstance(extdata, str)
        or not _HEX16.fullmatch(extdata)
        or int(extdata, 16) == 0
        or basis not in N3DS_EXTDATA_BASES
    ):
        fail(
            f"{name}: n3ds rom {path!r} states extdata_id (16 lowercase hex, not zero) and extdata_basis "
            f"({sorted(N3DS_EXTDATA_BASES)}) together, or both null"
        )


def _is_number(value: Any, bits: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 1 << bits


def _validate_dolphin_disc_spec(name: str, path: str, spec: Any) -> None:
    if not isinstance(spec, dict) or set(spec) != DOLPHIN_DISC_FIELDS:
        fail(f"{name}: dolphin disc {path!r} must be 'not-a-disc' or an object with exactly {sorted(DOLPHIN_DISC_FIELDS)}")
    if spec["container"] not in DOLPHIN_DISC_CONTAINERS or spec["platform"] not in DOLPHIN_DISC_PLATFORMS:
        fail(
            f"{name}: dolphin disc {path!r} container must be one of {sorted(DOLPHIN_DISC_CONTAINERS)} and "
            f"platform one of {sorted(DOLPHIN_DISC_PLATFORMS)}"
        )
    game_id = spec["game_id"]
    if not isinstance(game_id, str) or len(game_id) != 6 or any(ord(char) > 0xFF for char in game_id):
        fail(f"{name}: dolphin disc {path!r} game_id must be six one-byte characters (latin-1)")
    if not _is_number(spec["revision"], 8):
        fail(f"{name}: dolphin disc {path!r} revision must be the byte the header holds")
    region, title = spec["region_code"], spec["title_id"]
    if region is not None and (spec["platform"] != "gc" or not _is_number(region, 32)):
        fail(f"{name}: dolphin disc {path!r} region_code must be null or a GameCube disc's u32")
    if title is not None and (
        spec["platform"] != "wii" or not isinstance(title, str) or re.fullmatch("[0-9a-f]{16}", title) is None
    ):
        fail(f"{name}: dolphin disc {path!r} title_id must be null or a Wii disc's sixteen lowercase hex digits")


def _validate_input_ps3_files(name: str, declared: Any, files: Any) -> None:
    if not isinstance(declared, dict):
        fail(f"{name}: input.ps3_files must be an object")
    for path, spec in declared.items():
        if not isinstance(path, str) or path not in files:
            fail(f"{name}: ps3 file {path!r} must name a declared file")
        file_spec = files[path]
        if isinstance(file_spec, dict) and file_spec.get("status") == "unreadable":
            fail(f"{name}: ps3 file {path!r} sits on an unreadable file, whose bytes state nothing")
        _validate_ps3_file_spec(name, path, spec)


def _validate_ps3_file_spec(name: str, path: str, spec: Any) -> None:
    if not isinstance(spec, dict) or "magic" not in spec or not set(spec) <= PS3_FILE_FIELDS:
        fail(f"{name}: ps3 file {path!r} must be an object with magic and optionally iso, category and savestate")
    magic, category = spec["magic"], spec.get("category", "")
    if not isinstance(magic, str) or len(magic) > 4 or any(ord(char) > 0xFF for char in magic):
        fail(f"{name}: ps3 file {path!r} magic must be at most four one-byte characters (latin-1)")
    if not isinstance(category, str):
        fail(f"{name}: ps3 file {path!r} category must be a string")
    if category and (magic != PS3_PSF_MAGIC or category not in PS3_PSF_CATEGORIES):
        fail(
            f"{name}: ps3 file {path!r} states a category only beside the PARAM.SFO magic, and only one "
            "the loader keeps"
        )
    savestate = spec.get("savestate", False)
    if not isinstance(savestate, bool):
        fail(f"{name}: ps3 file {path!r} savestate must be true or false")
    if savestate and magic != PS3_SAVESTATE_LEADING:
        fail(f"{name}: ps3 file {path!r} states a savestate only beside the magic {PS3_SAVESTATE_LEADING!r}")
    _validate_ps3_iso(name, path, spec.get("iso"))


def _validate_ps3_iso(name: str, path: str, iso: Any) -> None:
    if iso is None:
        return
    if not isinstance(iso, dict) or not PS3_ISO_FIELDS <= set(iso) <= PS3_ISO_FIELDS | PS3_ISO_OPTIONAL:
        fail(
            f"{name}: ps3 file {path!r} iso must be null or an object with regions and watermark, "
            "and optionally blocks"
        )
    regions = iso["regions"]
    if not isinstance(regions, int) or isinstance(regions, bool) or not 0 <= regions <= 0xFFFFFFFF:
        fail(f"{name}: ps3 file {path!r} iso regions must be the u32 the header holds")
    if iso["watermark"] is not None and iso["watermark"] not in PS3_ISO_WATERMARKS:
        fail(f"{name}: ps3 file {path!r} iso watermark must be null or one of {sorted(PS3_ISO_WATERMARKS)}")
    if iso.get("blocks") is not None and iso["blocks"] not in PS3_ISO_BLOCKS:
        fail(f"{name}: ps3 file {path!r} iso blocks must be null or one of {sorted(PS3_ISO_BLOCKS)}")


# The disc identity modeling vocabulary — mirrored from FixtureMachine
# (atlas/machine.py): the states RealMachine can report about an image it
# opened, short of the identity, and the four facts an identity states. The
# path names a declared file, not an unreadable one, and one whose suffix the
# reader opens — any other answers "format-not-read" from its suffix alone. A
# declared image with no entry answers "missing", which keeps a vector that
# forgot the key from proving a region nobody modeled.
DISC_IDENTITY_STATES = {"missing", "unreadable", "not-a-disc"}
DISC_IDENTITY_FIELDS = {"license", "system_cnf", "boot_found", "edc_valid"}
DISC_IDENTITY_SUFFIXES = {".cue", ".bin", ".img", ".iso", ".chd", ".pbp"}
# A PBP: "unreadable" alone, or both readers' opening facts beside the four
# facts or a state of the read of the disc.
PBP_FIELDS = {"duckstation_refuses", "encrypted", "identity"}
PBP_READ_STATES = {"unreadable", "not-a-disc", "format-not-read", "codec-unavailable"}
# An archive entry is spelled the way RetroArch spells content inside an
# archive (atlas.content_path.archive_delimiter): the archive, the first '#'
# behind one of these suffixes, the entry.
ARCHIVE_DELIMITED = (".zip", ".zst", ".apk")


def _archive_entry_key(key: str) -> tuple[str, str] | None:
    """``(archive, entry)`` for a key in ``<archive>#<entry>`` spelling, else ``None``."""
    at = key.find("#")
    while at != -1:
        if at > 3 and key[at - 3 : at - 1] == ".7" and key[at - 1] in "zZ":
            return key[:at], key[at + 1 :]
        if at > 4 and key[at - 4 : at].lower() in ARCHIVE_DELIMITED:
            return key[:at], key[at + 1 :]
        at = key.find("#", at + 1)
    return None


def _validate_entry_key(name: str, what: str, key: str, archives: Any) -> None:
    """A declaration about an archive entry stands on an entry the archive's declared listing names."""
    archive, entry = _archive_entry_key(key) or ("", "")
    listed = archives.get(archive) if isinstance(archives, dict) else None
    if not isinstance(listed, list) or entry not in listed:
        fail(f"{name}: {what} {key!r} must name an entry `archives` lists in that archive")
# A CHD declares a state where its header was not read, and otherwise the
# header's facts beside what the read found after them: the four facts, or a
# state a read past the header can end in — "parent-not-found" only where the
# header names a parent. A CHD names no file but its parent, so it is never
# "missing".
CHD_HEADER_STATES = {"unreadable", "not-a-disc", "format-not-read"}
CHD_FIELDS = {"codecs", "requires_parent", "identity"}
CHD_READ_STATES = {"unreadable", "not-a-disc", "format-not-read", "codec-unavailable", "parent-not-found"}
# The licence bytes the read keeps (atlas.psx_disc.LICENSE_LENGTH).
DISC_LICENSE_LENGTH = 0x48


def _validate_input_disc_identities(name: str, identities: Any, files: Any, archives: Any) -> None:
    if not isinstance(identities, dict):
        fail(f"{name}: input.disc_identities must be an object")
    for path, spec in identities.items():
        _validate_disc_identity_path(name, path, files, archives)
        suffix = os.path.splitext(path)[1].lower()
        if suffix not in DISC_IDENTITY_SUFFIXES:
            fail(f"{name}: disc identity {path!r} has a suffix no reader opens, so it answers format-not-read")
        if suffix == ".chd":
            _validate_chd_spec(name, path, spec)
        elif suffix == ".pbp":
            _validate_pbp_spec(name, path, spec)
        else:
            _validate_disc_identity_spec(name, path, spec)


def _validate_disc_identity_path(name: str, path: Any, files: Any, archives: Any) -> None:
    """An identity describes bytes the fixture holds: a readable declared file, or an entry a listing names."""
    if isinstance(path, str) and _archive_entry_key(path) is not None:
        _validate_entry_key(name, "disc identity", path, archives)
        return
    if not isinstance(path, str) or path not in files:
        fail(f"{name}: disc identity {path!r} must name a declared file")
    file_spec = files[path]
    if isinstance(file_spec, dict) and file_spec.get("status") == "unreadable":
        fail(f"{name}: disc identity {path!r} sits on an unreadable file, whose bytes yield no identity")


def _validate_pbp_spec(name: str, path: str, spec: Any) -> None:
    if isinstance(spec, str):
        if spec != "unreadable":
            fail(f"{name}: disc identity {path!r} is a PBP: its only state is 'unreadable', got {spec!r}")
        return
    if not isinstance(spec, dict) or set(spec) != PBP_FIELDS:
        fail(f"{name}: disc identity {path!r} is a PBP: 'unreadable' or an object with exactly {sorted(PBP_FIELDS)}")
    if not isinstance(spec["duckstation_refuses"], bool) or not isinstance(spec["encrypted"], bool):
        fail(f"{name}: disc identity {path!r} duckstation_refuses and encrypted must be booleans")
    identity = spec["identity"]
    if isinstance(identity, str):
        if identity not in PBP_READ_STATES:
            fail(f"{name}: disc identity {path!r} read state must be one of {sorted(PBP_READ_STATES)}, got {identity!r}")
        return
    _validate_disc_identity_spec(name, path, identity)


def _validate_input_archive_texts(name: str, texts: Any, archives: Any) -> None:
    if not isinstance(texts, dict):
        fail(f"{name}: input.archive_texts must be an object")
    for key, text in texts.items():
        if not isinstance(key, str) or _archive_entry_key(key) is None:
            fail(f"{name}: archive text {key!r} must be spelled <archive>#<entry>")
        _validate_entry_key(name, "archive text", key, archives)
        if not isinstance(text, str):
            fail(f"{name}: archive text {key!r} must be a string")


def _validate_chd_spec(name: str, path: str, spec: Any) -> None:
    if isinstance(spec, str):
        if spec not in CHD_HEADER_STATES:
            fail(f"{name}: disc identity {path!r} state must be one of {sorted(CHD_HEADER_STATES)}, got {spec!r}")
        return
    if not isinstance(spec, dict) or set(spec) != CHD_FIELDS:
        fail(f"{name}: disc identity {path!r} is a CHD: a state or an object with exactly {sorted(CHD_FIELDS)}")
    codecs = spec["codecs"]
    if not isinstance(codecs, list) or len(codecs) > 4 or not all(
        isinstance(tag, str) and len(tag) == 4 and all(ord(char) <= 0xFF for char in tag) for tag in codecs
    ):
        fail(f"{name}: disc identity {path!r} codecs must be at most four tags of four one-byte characters")
    if not isinstance(spec["requires_parent"], bool):
        fail(f"{name}: disc identity {path!r} requires_parent must be a boolean")
    identity = spec["identity"]
    if isinstance(identity, str):
        if identity not in CHD_READ_STATES:
            fail(f"{name}: disc identity {path!r} read state must be one of {sorted(CHD_READ_STATES)}, got {identity!r}")
        if identity == "parent-not-found" and not spec["requires_parent"]:
            fail(f"{name}: disc identity {path!r} cannot miss a parent its header does not name")
        return
    _validate_disc_identity_spec(name, path, identity)


def _validate_disc_identity_spec(name: str, path: str, spec: Any) -> None:
    if isinstance(spec, str):
        if spec not in DISC_IDENTITY_STATES:
            fail(f"{name}: disc identity {path!r} state must be one of {sorted(DISC_IDENTITY_STATES)}, got {spec!r}")
        return
    if not isinstance(spec, dict) or set(spec) != DISC_IDENTITY_FIELDS:
        fail(f"{name}: disc identity {path!r} must be a state or an object with exactly {sorted(DISC_IDENTITY_FIELDS)}")
    license_text, system_cnf = spec["license"], spec["system_cnf"]
    if not isinstance(license_text, str) or not (system_cnf is None or isinstance(system_cnf, str)):
        fail(f"{name}: disc identity {path!r} license must be a string and system_cnf a string or null")
    if not isinstance(spec["boot_found"], bool) or not isinstance(spec["edc_valid"], bool):
        fail(f"{name}: disc identity {path!r} boot_found and edc_valid must be booleans")
    # The strings stand for bytes, one per character (latin-1).
    if any(ord(char) > 0xFF for char in license_text + (system_cnf or "")):
        fail(f"{name}: disc identity {path!r} text must be one byte per character (latin-1)")
    if len(license_text) > DISC_LICENSE_LENGTH:
        fail(f"{name}: disc identity {path!r} license must be at most {DISC_LICENSE_LENGTH} characters")


# The archive modeling vocabulary — mirrored from FixtureMachine
# (atlas/machine.py): the states RealMachine can report about a file it
# opened, short of a member list. A listing describes a declared file's bytes,
# so its path names one, and not one declared unreadable; a declared file with
# no listing answers "not-archive" at the seam, which is what keeps a vector
# that forgot the key from passing a file off as a listable archive.
ARCHIVE_STATES = {"unreadable", "not-archive"}
# The suffixes a reader claims. One rule decides what a container is, and both
# machines share it: an archive suffix is read by the archive reader, a
# directory is listed as itself, anything else is not a container. An `.apk`
# is a zip, which only the listing of an archive RetroArch extracts reads
# (Machine.list_disc_archive); PUAE's walk opens none.
ARCHIVE_SUFFIXES = {"zip", "apk", "lha", "lzh"}
# And the slave read's own two, which are all it adds: everything the
# container can answer comes from the archive declaration, so the two reads
# cannot contradict each other.
WHDLOAD_SLAVE_STATES = {"no-slave", "ambiguous", "slave-unreadable"}
WHDLOAD_SLAVE_FIELDS = {"slave", "version", "name", "selected_by"}
# How a named member was arrived at: the core's own boot-script search, or
# atlas's inference from an archive that offers WHDLoad exactly one slave.
WHDLOAD_SELECTION_ROUTES = {"script", "only-slave"}
# The version from which a slave has a ws_name field at all (WHDLoad autodoc,
# WHDLoad.Slave: the fields from ws_name on are evaluated only for
# ws_Version >= 10).
WHDLOAD_NAMED_FROM_VERSION = 10


def _validate_input_archives(name: str, archives: Any, files: Any) -> None:
    if not isinstance(archives, dict):
        fail(f"{name}: input.archives must be an object")
    for path, spec in archives.items():
        _validate_archive_path(name, path, files)
        _validate_archive_spec(name, path, spec)


def _validate_archive_path(name: str, path: Any, files: Any) -> None:
    """An archive declaration names a readable file a reader claims by its suffix."""
    if not isinstance(path, str) or path not in files:
        fail(f"{name}: archive {path!r} must name a declared file")
    if path.rpartition(".")[2].lower() not in ARCHIVE_SUFFIXES:
        fail(
            f"{name}: archive {path!r} must carry one of the suffixes a reader claims "
            f"{sorted(ARCHIVE_SUFFIXES)} — a directory container is listed from the fixture "
            "itself and is never declared here"
        )
    file_spec = files[path]
    if isinstance(file_spec, dict) and file_spec.get("status") == "unreadable":
        fail(f"{name}: archive {path!r} sits on an unreadable file, whose bytes answer no walk")


def _validate_archive_spec(name: str, path: str, spec: Any) -> None:
    if isinstance(spec, str):
        if spec not in ARCHIVE_STATES:
            fail(f"{name}: archive {path!r} state must be one of {sorted(ARCHIVE_STATES)}, got {spec!r}")
        return
    if not isinstance(spec, list) or not all(isinstance(member, str) for member in spec):
        fail(f"{name}: archive {path!r} must be a state or a list of member names")
    for member in spec:
        _validate_archive_member(name, path, member)


def _validate_archive_member(name: str, path: str, member: str) -> None:
    """A member name is an archive-internal path: relative, and '/'-separated."""
    segments = member.rstrip("/").split("/")
    if not member or member.startswith("/") or "\\" in member:
        fail(f"{name}: archive {path!r} member {member!r} must be a relative, '/'-separated path")
    if any(segment in ("", ".", "..") for segment in segments):
        fail(f"{name}: archive {path!r} member {member!r} names an empty, '.' or '..' segment")


def _validate_input_whdload_slaves(name: str, slaves: Any, inp: Any) -> None:
    if not isinstance(slaves, dict):
        fail(f"{name}: input.whdload_slaves must be an object")
    archives = inp.get("archives", {})
    for path, spec in slaves.items():
        members = archives.get(path) if isinstance(archives, dict) else None
        if not isinstance(members, list):
            members = _fixture_directory_members(name, path, inp)
        _validate_whdload_slave_spec(name, path, spec, members)


def _fixture_directory_members(name: str, path: Any, inp: Any) -> list[str]:
    """A directory container's listing, read off the fixture the way the machine reads it."""
    if not isinstance(path, str) or not _fixture_has_directory(path, inp):
        fail(
            f"{name}: whdload slave {path!r} must name the container the core mounts — an archive "
            "whose member list is declared, or a directory this fixture states"
        )
    prefix = path.rstrip("/") + "/"
    sources = (*inp.get("files", {}), *inp.get("cores", {}))
    return sorted(known[len(prefix) :] for known in sources if known.startswith(prefix))


def _fixture_has_directory(path: str, inp: Any) -> bool:
    """Is *path* a directory in this fixture — stated, or the parent of something stated?"""
    if path in inp.get("dirs", []) or path in inp.get("unlistable", []):
        return True
    prefix = path.rstrip("/") + "/"
    known = (*inp.get("files", {}), *inp.get("cores", {}), *inp.get("dirs", []))
    return any(entry.startswith(prefix) for entry in known)


def _validate_whdload_slave_spec(name: str, path: str, spec: Any, members: list[Any]) -> None:
    if isinstance(spec, str):
        if spec not in WHDLOAD_SLAVE_STATES:
            fail(
                f"{name}: whdload slave {path!r} state must be one of "
                f"{sorted(WHDLOAD_SLAVE_STATES)}, got {spec!r}"
            )
        return
    if not isinstance(spec, dict) or set(spec) != WHDLOAD_SLAVE_FIELDS:
        fail(
            f"{name}: whdload slave {path!r} must be a state or an object with exactly "
            f"{sorted(WHDLOAD_SLAVE_FIELDS)}"
        )
    if spec["slave"] not in members:
        fail(f"{name}: whdload slave {path!r} names {spec['slave']!r}, which its archive does not list")
    if spec["selected_by"] not in WHDLOAD_SELECTION_ROUTES:
        fail(
            f"{name}: whdload slave {path!r} selected_by must be one of "
            f"{sorted(WHDLOAD_SELECTION_ROUTES)}, got {spec['selected_by']!r}"
        )
    _validate_whdload_slave_fields(name, path, spec)


def _validate_whdload_slave_fields(name: str, path: str, spec: dict[str, Any]) -> None:
    version, program = spec["version"], spec["name"]
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        fail(f"{name}: whdload slave {path!r} version must be the slave's own ws_Version")
    if program is not None and (not isinstance(program, str) or not program):
        fail(f"{name}: whdload slave {path!r} name must be ws_name or null")
    if program is not None and version < WHDLOAD_NAMED_FROM_VERSION:
        fail(
            f"{name}: whdload slave {path!r} is older than version {WHDLOAD_NAMED_FROM_VERSION}, "
            "which has no ws_name field at all"
        )


def _validate_distribution_label(name: str, identifier: str, label: Any, where: str) -> None:
    """The label beside an identifier is that identifier's packaged spelling.

    Checked against the table rather than merely for being a string, because a
    label is what a person reads: a vector free to state any spelling would let
    a port render ``Retrodeck`` and still pass, which is the exact defect the
    field exists to remove. The identifier is validated by the caller — this
    speaks only for the name beside it, and refuses a label the table has no
    spelling to hold against, which is a gap in the table rather than in the
    vector.
    """
    expected = KNOWN_DISTRIBUTION_LABELS.get(identifier)
    if expected is None:
        fail(f"{name}: nothing spells {identifier!r}, so its {where} label states a name nobody set")
    if label != expected:
        fail(f"{name}: {where} label for {identifier!r} must be {expected!r}, got {label!r}")


def _validate_installations(name: str, installations: Any) -> None:
    if not isinstance(installations, list):
        fail(f"{name}: expected.installations must be a list")
    for inst in installations:
        _require_exact(name, inst, INSTALLATION_FIELDS, "each installation")
        if inst["kind"] not in KNOWN_KINDS:
            fail(f"{name}: installation kind must be one of {sorted(KNOWN_KINDS)}, got {inst['kind']!r}")
        _validate_distribution_label(name, inst["kind"], inst["label"], "installation")
        kinds = inst["kinds"]
        if not isinstance(kinds, list) or not kinds or not all(k in KNOWN_KINDS for k in kinds):
            fail(f"{name}: installation kinds must be a non-empty list of known kinds, got {kinds!r}")
        if not isinstance(inst["root"], str) or not inst["root"]:
            fail(f"{name}: installation root must be a non-empty string")
        _validate_health(name, inst["health"])


def _validate_health(name: str, health: Any) -> None:
    """An installation's health: its findings, each a caveat like any other.

    Bare codes were the old shape. A finding carries the path it is about (and
    the read status or marker key behind it), so it serializes as ``{code,
    data}`` — and a vector that states only the code would pin an answer that
    has lost what a client acts on.
    """
    _validate_caveats(name, health)
    unknown = sorted({finding["code"] for finding in health} - KNOWN_HEALTH_ISSUES)
    if unknown:
        fail(
            f"{name}: installation health findings must be issue codes from "
            f"{sorted(KNOWN_HEALTH_ISSUES)}, got {unknown}"
        )


def _validate_caveats(name: str, caveats: Any) -> None:
    if not isinstance(caveats, list):
        fail(f"{name}: caveats must be a list")
    for caveat in caveats:
        _require_exact(name, caveat, CAVEAT_FIELDS, "each caveat")
        if caveat["code"] not in KNOWN_CAVEAT_CODES:
            fail(f"{name}: caveat code must be one of {sorted(KNOWN_CAVEAT_CODES)}, got {caveat['code']!r}")
        data = caveat["data"]
        if not isinstance(data, dict) or not all(
            isinstance(key, str) and _is_caveat_value(caveat["code"], key, value)
            for key, value in data.items()
        ):
            fail(
                f"{name}: caveat data values must each be a string, a list of strings, or one "
                f"of the documented objects of strings, got {data!r}"
            )
        _validate_save_id_fill(name, caveat["code"], data)
        if caveat["code"] == "size-fixed-except-trailing-fill" and data.get("fill") not in KNOWN_SIZE_FILLS:
            fail(f"{name}: size-fixed-except-trailing-fill.fill must be one of {sorted(KNOWN_SIZE_FILLS)}")
        if caveat["code"] == "file-membership-by-header" and not (
            isinstance(data.get("limits"), list) and set(data["limits"]) <= KNOWN_FILE_MEMBERSHIP_LIMITS
        ):
            fail(
                f"{name}: file-membership-by-header.limits must be a list of "
                f"{sorted(KNOWN_FILE_MEMBERSHIP_LIMITS)}"
            )


def _validate_save_id_fill(name: str, code: str, data: dict[str, Any]) -> None:
    """A ``save_id`` fill sentence and its spelling ride together, the spelling a known word."""
    if ("save_id" in data) != ("save_id_spelling" in data):
        fail(f"{name}: {code} states one of 'save_id' and 'save_id_spelling' without the other")
    spelling = data.get("save_id_spelling")
    if spelling is not None and spelling not in KNOWN_SAVE_ID_SPELLINGS:
        fail(
            f"{name}: {code}.save_id_spelling must be one of {sorted(KNOWN_SAVE_ID_SPELLINGS)}, "
            f"got {spelling!r}"
        )


def _validate_save_id_stated(name: str, needs: list[str], caveats: list[Any], what: str) -> None:
    """The answer carries ``<save_id>`` exactly when a caveat states what fills it.

    It carries the hole in ``needs``, or in a path or file name one of its
    caveats states — the fill's own keys aside. The caveat's names count
    because Flycast's and SwanStation's per-game modes, asked without content
    under a content-sorted save root, carry the hole there alone: their file
    set is unknown and ``needs`` holds ``content_dir`` only.
    """
    named = any(
        "<save_id>" in word
        for caveat in caveats
        for key, value in caveat["data"].items()
        if key not in ("save_id", "save_id_spelling")
        for word in _data_words(value)
    )
    held = "save_id" in needs or named
    stated = any("save_id" in caveat["data"] for caveat in caveats)
    if held != stated:
        fail(
            f"{name}: {what} {'carries' if held else 'carries no'} <save_id> and "
            f"{'no' if held else 'a'} caveat states its fill — the hole and its spelling ride together"
        )


def _data_words(value: Any) -> list[str]:
    """Every string one caveat data value states: itself, its items, or an object's keys and values."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [*value.keys(), *value.values()]
    return list(value)


# The only places a data value is an OBJECT of strings rather than a string or
# a list of them. Each is keyed to its own code, so an object can never turn up
# where a client does not expect one. Two are about a configuration: the
# alternative-emulator tally, which maps an emulator label to how many games
# select it, and the card-image index options a Beetle PSX card refuses on,
# which map an option key to the value read for it. Three are the BIOS search's
# listing, which says one thing about each of several files, keyed by the path
# it is about. One is a save part's verdict per cartridge kind, keyed by the
# kind (#577 D15). One is the pinned version of each project a platform
# table column is read from, keyed by the project (#784 D42).
OBJECT_VALUED_KEYS = {
    ("platform-source-version-differs", "pins"),
    ("per-game-alternative-emulator", "emulators"),
    ("core-mode-unestablished", "options"),
    ("firmware-search-candidates", "readings"),
    ("firmware-search-candidates", "images"),
    ("firmware-search-candidates", "image_regions"),
    ("save-part-unestablished", "cartridges"),
}


def _is_caveat_value(code: str, key: str, value: Any) -> bool:
    """The three shapes a caveat data value may have, and no fourth.

    A string is one value; a list of strings is several, in the emitter's own
    order (the file, key, region and format lists); and an object of strings
    maps a subject to what is said about it — a tally, or one word per file —
    allowed only at the pairs :data:`OBJECT_VALUED_KEYS` names.
    """
    if isinstance(value, str):
        return True
    if isinstance(value, list):
        return all(isinstance(item, str) for item in value)
    return (
        (code, key) in OBJECT_VALUED_KEYS
        and isinstance(value, dict)
        and all(isinstance(dk, str) and isinstance(dv, str) for dk, dv in value.items())
    )


def _validate_file_set(name: str, file_set: Any) -> None:
    _require_exact(name, file_set, FILE_SET_FIELDS, "savefile_location.file_set")
    if file_set["state"] not in KNOWN_FILE_SET_STATES:
        fail(f"{name}: file_set.state must be one of {sorted(KNOWN_FILE_SET_STATES)}")
    if not isinstance(file_set["files"], list) or not all(isinstance(f, str) for f in file_set["files"]):
        fail(f"{name}: file_set.files must be a list of strings")
    if not isinstance(file_set["complete"], bool):
        fail(f"{name}: file_set.complete must be a boolean")
    if file_set["state"] == "unknown" and (file_set["files"] or file_set["complete"]):
        fail(f"{name}: an unknown file_set carries no files and no completeness claim")
    _validate_file_groups(name, file_set)


def _validate_group_slots(name: str, slots: Any) -> None:
    """A group's slots: a list of distinct words, empty where the emulator keeps no slots (#577 D23), or null where
    which slots read the group is not established (#577 D24)."""
    if slots is not None and (
        not isinstance(slots, list)
        or not all(isinstance(slot, str) and slot for slot in slots)
        or len(set(slots)) != len(slots)
    ):
        fail(f"{name}: file group slots must be a list of distinct non-empty strings, or null")


def _validate_one_file_group(name: str, group: Any) -> None:
    """One group's own shape — its directory, its names, and its two words."""
    _require_exact(name, group, FILE_GROUP_FIELDS, "file_set.groups[]")
    if not isinstance(group["dir"], str) or not group["dir"]:
        fail(f"{name}: every file group states a directory")
    if group["files"] is not None:
        if not isinstance(group["files"], list) or not all(
            isinstance(f, str) for f in group["files"]
        ):
            fail(f"{name}: file group files must be a list of strings, or null")
        if not group["files"]:
            # null is the directory whose names are not established; an empty
            # list would claim the directory holds nothing, which is the one
            # thing such a group does not say.
            fail(f"{name}: a file group with no files is not a group — use null")
    if group["granularity"] not in KNOWN_GRANULARITIES:
        fail(f"{name}: file group granularity must be one of {sorted(KNOWN_GRANULARITIES)}")
    if group["role"] not in KNOWN_ROLES:
        fail(f"{name}: file group role must be one of {sorted(KNOWN_ROLES)}")
    _validate_group_slots(name, group["slots"])
    if group["size_fixed"] is not None and not isinstance(group["size_fixed"], bool):
        # null is "not established", never a third spelling of false.
        fail(f"{name}: file group size_fixed must be true, false or null")
    if group["unit"] is not None:
        _validate_save_unit(name, group["unit"])
        _validate_unit_holds_its_group(name, group)


def _validate_unit_holds_its_group(name: str, group: Any) -> None:
    """An ``own-folders-by-archive-root`` unit names its own group's directory among its roots."""
    roots = group["unit"]["archive_roots"]
    if roots is not None and group["dir"] not in roots.values():
        fail(f"{name}: an own-folders-by-archive-root unit's group directory is one of its archive roots")


def _is_entry_name(value: Any) -> bool:
    return isinstance(value, str) and value not in ("", ".", "..") and "/" not in value and "\0" not in value


def _validate_save_unit(name: str, unit: Any) -> None:
    """A group's save-unit statement: a kind, the members exactly where it names them, and entry names."""
    _require_exact(name, unit, SAVE_UNIT_FIELDS, "file_set.groups[].unit")
    if unit["kind"] not in KNOWN_SAVE_UNIT_KINDS:
        fail(f"{name}: file group unit kind must be one of {sorted(KNOWN_SAVE_UNIT_KINDS)}")
    members = unit["members"]
    if (members is None) != (unit["kind"] in ("own-folder", "own-folders-by-archive-root")):
        fail(f"{name}: a file group unit states members exactly when its kind is members")
    if members is not None and (
        not isinstance(members, list)
        or not all(_is_entry_name(member) for member in members)
        or len(set(members)) != len(members)
    ):
        fail(f"{name}: file group unit members must be distinct entry names")
    if unit["archive_folder"] is not None and not _is_entry_name(unit["archive_folder"]):
        fail(f"{name}: file group unit archive_folder must be null or an entry name")
    _validate_save_unit_prefix(name, unit)
    _validate_save_unit_archive_roots(name, unit)


def _validate_save_unit_archive_roots(name: str, unit: Any) -> None:
    """``own-folders-by-archive-root`` maps one or more root names to absolute directories, and packs at the top."""
    roots = unit["archive_roots"]
    if (roots is None) != (unit["kind"] != "own-folders-by-archive-root"):
        fail(f"{name}: a file group unit states archive_roots exactly when its kind is own-folders-by-archive-root")
    if roots is None:
        return
    if not isinstance(roots, dict) or not roots:
        fail(f"{name}: file group unit archive_roots must be a non-empty object")
    if list(roots) != sorted(roots):
        fail(f"{name}: file group unit archive_roots are in root-name order")
    for root, directory in roots.items():
        if not _is_entry_name(root):
            fail(f"{name}: file group unit archive root {root!r} must be an entry name")
        if not isinstance(directory, str) or not directory.startswith("/"):
            fail(f"{name}: file group unit archive root {root!r} must name an absolute directory")
    if unit["archive_folder"] is not None:
        fail(f"{name}: an own-folders-by-archive-root unit packs at the archive's top level (archive_folder null)")


def _validate_save_unit_prefix(name: str, unit: Any) -> None:
    """``own-folders-by-prefix`` states a prefix every member begins with (ASCII case aside), and packs at the top."""
    prefix = unit["prefix"]
    if (prefix is None) != (unit["kind"] != "own-folders-by-prefix"):
        fail(f"{name}: a file group unit states a prefix exactly when its kind is own-folders-by-prefix")
    if prefix is None:
        return
    if not _is_entry_name(prefix):
        fail(f"{name}: file group unit prefix must be an entry name")
    if unit["archive_folder"] is not None:
        fail(f"{name}: an own-folders-by-prefix unit packs at the archive's top level (archive_folder null)")
    if not all(member[: len(prefix)].upper() == prefix.upper() for member in unit["members"]):
        fail(f"{name}: every own-folders-by-prefix member begins with the unit's prefix")


def _validate_file_groups(name: str, file_set: Any) -> None:
    """A decomposed set, and the two ways it must agree with the flat one."""
    groups = file_set["groups"]
    if not isinstance(groups, list):
        fail(f"{name}: file_set.groups must be a list")
    if groups and file_set["state"] == "unknown":
        fail(f"{name}: an unknown file_set has no files to decompose into groups")
    for group in groups:
        _validate_one_file_group(name, group)
    if groups:
        here = [
            f
            for g in groups
            if g["dir"] == groups[0]["dir"] and g["files"] is not None
            for f in g["files"]
        ]
        # The sequence is held only where it is stated. A card states its parts
        # in its own order; an observation's two lists come out of different
        # passes — the groups follow the declaration, while `files` follows the
        # observation (sorted basenames from a globbed directory, the card's own
        # candidate order where its names are checked one by one) — so only the
        # names are held there. Neither may lose, invent or double a name, and
        # neither says anything about a set that carries no groups at all.
        observed = file_set["state"] == "observed"
        ordered = "" if observed else ", in order"
        if (sorted(here) if observed else here) != (
            sorted(file_set["files"]) if observed else file_set["files"]
        ):
            fail(
                f"{name}: file_set.files must be every group in the answer's own directory whose "
                f"names are established{ordered} — got {file_set['files']}, groups say {here}"
            )


def _validate_reading(name: str, reading: Any) -> None:
    """One granularity reading: a switch, its live value, where it changes."""
    _require_exact(name, reading, READING_FIELDS, "granularity reading")
    if not isinstance(reading["key"], str) or not reading["key"]:
        fail(f"{name}: a granularity reading's key must be a non-empty string")
    if reading["value"] is not None and not isinstance(reading["value"], str):
        fail(f"{name}: a granularity reading's value must be null or a string")
    if reading["options_file"] is not None and not isinstance(reading["options_file"], str):
        fail(f"{name}: a granularity reading's options_file must be null or a string")


def _validate_alternative(name: str, alternative: Any, granularity_values: set[str]) -> None:
    """One reachable mode: its name, the option combination, its grouping, its caveats."""
    _require_exact(name, alternative, ALTERNATIVE_FIELDS, "granularity alternative")
    if not isinstance(alternative["mode"], str) or not alternative["mode"]:
        fail(f"{name}: an alternative's mode must be a non-empty string")
    options = alternative["options"]
    if not isinstance(options, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in options.items()
    ):
        fail(f"{name}: an alternative's options must map option keys to values, both strings")
    values = alternative["values"]
    if not isinstance(values, list) or not values:
        fail(f"{name}: an alternative's values must be a non-empty list — its mode groups somehow")
    if any(value not in granularity_values for value in values):
        fail(f"{name}: every alternative's granularity must be one of {sorted(granularity_values)}")
    _validate_caveats(name, alternative["caveats"])


def _validate_granularity(name: str, granularity: Any) -> None:
    _require_exact(name, granularity, GRANULARITY_FIELDS, "granularity")
    granularity_values = KNOWN_GRANULARITIES | {GRANULARITY_VALUE_NONE}
    if granularity["value"] not in granularity_values:
        fail(f"{name}: granularity.value must be one of {sorted(granularity_values)}")
    mode = granularity["mode"]
    if mode is not None and (not isinstance(mode, str) or not mode):
        fail(f"{name}: granularity.mode must be null or a non-empty string")
    readings = granularity["readings"]
    if not isinstance(readings, list):
        fail(f"{name}: granularity.readings must be a list")
    for reading in readings:
        _validate_reading(name, reading)
    alternatives = granularity["alternatives"]
    if not isinstance(alternatives, list):
        fail(f"{name}: granularity.alternatives must be a list")
    for alternative in alternatives:
        _validate_alternative(name, alternative, granularity_values)


def _validate_placement_core(name: str, placement: Any, *, root_kinds: set[str], what: str) -> None:
    """The fields both placement questions answer — one rule, applied twice.

    *root_kinds* is the vocabulary of the question being validated, which is
    the whole reason this takes a parameter: a savestate placement naming
    ``savefile_directory`` is exactly the confusion the split vocabularies
    exist to catch, and a shared set would wave it through.
    """
    if not isinstance(placement["dir"], str) or not placement["dir"]:
        fail(f"{name}: {what}.dir must be a non-empty string")
    if placement["root_kind"] not in root_kinds:
        fail(f"{name}: {what}.root_kind must be one of {sorted(root_kinds)}")
    needs = placement["needs"]
    if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
        fail(f"{name}: {what}.needs must be a list of strings")
    unknown_holes = sorted(set(needs) - KNOWN_HOLES)
    if unknown_holes:
        fail(f"{name}: {what}.needs must be holes from {sorted(KNOWN_HOLES)}, got {unknown_holes}")
    for opt_dir in ("fallback_dir", "physical_dir"):
        value = placement[opt_dir]
        if value is not None and (not isinstance(value, str) or not value):
            fail(f"{name}: {what}.{opt_dir} must be null or a non-empty string")
    _validate_file_set(name, placement["file_set"])
    _validate_caveats(name, placement["caveats"])
    _validate_save_id_stated(name, needs, placement["caveats"], what)


def _validate_redirect(name: str, redirect: Any) -> None:
    """One redirect route: how it is carried, what it names, and what it moves."""
    _require_exact(name, redirect, REDIRECT_FIELDS, "redirect")
    via = redirect["via"]
    if via not in KNOWN_REDIRECT_VIAS:
        fail(f"{name}: a redirect's via must be one of {sorted(KNOWN_REDIRECT_VIAS)}")
    route_name = redirect["name"]
    if via == REDIRECT_VIA_UNNAMED:
        if route_name is not None:
            fail(f"{name}: a {REDIRECT_VIA_UNNAMED} redirect names nothing, so its name must be null")
    elif not isinstance(route_name, str) or not route_name:
        fail(f"{name}: a {via} redirect's name must be a non-empty string")
    if not isinstance(redirect["argument"], str) or not redirect["argument"]:
        fail(f"{name}: a redirect's argument must be a non-empty string")
    moves = redirect["moves"]
    if not isinstance(moves, list) or any(scope not in KNOWN_REDIRECT_SCOPES for scope in moves):
        fail(f"{name}: a redirect's moves must be a list of {KNOWN_REDIRECT_SCOPES}")
    if moves != sorted(set(moves), key=KNOWN_REDIRECT_SCOPES.index):
        fail(f"{name}: a redirect's moves must name each value once, in {KNOWN_REDIRECT_SCOPES} order")
    if "saves" not in moves and "savestates" not in moves:
        fail(f"{name}: a redirect must move the saves or the savestates")


def _validate_savefile_placement(name: str, placement: Any) -> None:
    _require_exact(name, placement, SAVEFILE_PLACEMENT_FIELDS, "savefile_location")
    _validate_placement_core(name, placement, root_kinds=KNOWN_ROOT_KINDS, what="savefile_location")
    if placement["granularity"] is not None:
        _validate_granularity(name, placement["granularity"])
    redirects = placement["redirects"]
    if redirects is None:
        return
    if not isinstance(redirects, list):
        fail(f"{name}: savefile_location.redirects must be null or a list")
    for redirect in redirects:
        _validate_redirect(name, redirect)


def _validate_screenshot_placement(name: str, placement: Any) -> None:
    _require_exact(name, placement, SCREENSHOT_PLACEMENT_FIELDS, "screenshot_location")
    if not isinstance(placement["dir"], str) or not placement["dir"]:
        fail(f"{name}: screenshot_location.dir must be a non-empty string")
    if placement["root_kind"] not in KNOWN_SCREENSHOT_ROOT_KINDS:
        fail(
            f"{name}: screenshot_location.root_kind must be one of "
            f"{sorted(KNOWN_SCREENSHOT_ROOT_KINDS)}"
        )
    needs = placement["needs"]
    if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
        fail(f"{name}: screenshot_location.needs must be a list of strings")
    unknown_holes = sorted(set(needs) - KNOWN_HOLES)
    if unknown_holes:
        fail(f"{name}: screenshot_location.needs must be holes from {sorted(KNOWN_HOLES)}, got {unknown_holes}")
    value = placement["physical_dir"]
    if value is not None and (not isinstance(value, str) or not value):
        fail(f"{name}: screenshot_location.physical_dir must be null or a non-empty string")
    _validate_caveats(name, placement["caveats"])


def _validate_savestate_placement(name: str, placement: Any) -> None:
    """A savestate placement — the save shape minus the field it cannot have.

    ``_require_exact`` is what enforces the omission: a vector carrying
    ``"granularity": null`` here is refused rather than quietly accepted, so
    the contract stays the one the serializer actually produces.
    """
    _require_exact(name, placement, SAVESTATE_PLACEMENT_FIELDS, "savestate_location")
    _validate_placement_core(
        name, placement, root_kinds=KNOWN_STATE_ROOT_KINDS, what="savestate_location"
    )
    if placement["file_set"]["complete"]:
        fail(
            f"{name}: savestate_location.file_set.complete must be false — which slots exist is a live "
            "setting away from changing, so no savestate observation is ever closed"
        )


def _validate_unresolved(name: str, outcome: Any, what: str) -> bool:
    """Is this the typed refusal? Refuses a malformed one either way."""
    if not (isinstance(outcome, dict) and set(outcome) == {"unresolved"}):
        return False
    unresolved = outcome["unresolved"]
    _require_exact(name, unresolved, {"code", "data"}, f"{what}.unresolved")
    if unresolved["code"] not in KNOWN_UNRESOLVED_CODES:
        fail(f"{name}: unresolved code must be one of {sorted(KNOWN_UNRESOLVED_CODES)}")
    # A refusal's data speaks the same value vocabulary a caveat's does, and it
    # was never checked: the code alone passed while the block below it could
    # have held anything at all.
    data = unresolved["data"]
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and _is_caveat_value(unresolved["code"], key, value)
        for key, value in data.items()
    ):
        fail(
            f"{name}: {what}.unresolved data values must each be a string, a list of strings, "
            f"or one of the documented objects of strings, got {data!r}"
        )
    return True


def _validate_savefile_outcome(name: str, outcome: Any, what: str = "savefile_location") -> None:
    """A savefile answer in either shape: the placement, or the typed refusal.

    Both routes refuse the same way and for the same reasons — a standalone
    emulator on the entry route, a core this installation does not have on
    either — so one validator holds the pair everywhere the answer appears.
    """
    if not _validate_unresolved(name, outcome, what):
        _validate_savefile_placement(name, outcome)


def _validate_screenshot_outcome(name: str, outcome: Any) -> None:
    if isinstance(outcome, dict) and "unresolved" in outcome:
        _validate_unresolved(name, outcome, what="screenshot_location")
        return
    _validate_screenshot_placement(name, outcome)


def _validate_savestate_absence(name: str, outcome: Any, what: str) -> bool:
    """Is this the stated no? Refuses a malformed one either way.

    The savestate question's third shape (#284): ``no_savestates`` states,
    with its citation, that the emulator has no such feature — an answer, not
    a refusal — and the only caveats that may ride it are the card's own. Its
    emulator field is ``token``, atlas's packaged-card vocabulary, and not
    ``emulator``, which everywhere else in the contract is the frontend's own
    spelling.
    """
    if not (isinstance(outcome, dict) and set(outcome) == {"no_savestates"}):
        return False
    absence = outcome["no_savestates"]
    _require_exact(name, absence, {"token", "citation", "caveats"}, f"{what}.no_savestates")
    for field in ("token", "citation"):
        if not isinstance(absence[field], str) or not absence[field]:
            fail(f"{name}: {what}.no_savestates.{field} must be a non-empty string")
    _validate_caveats(name, absence["caveats"])
    return True


def _validate_savestate_outcome(name: str, outcome: Any, what: str = "savestate_location") -> None:
    """A savestate answer in any of its three shapes — placement, stated no, refusal."""
    if _validate_unresolved(name, outcome, what):
        return
    if _validate_savestate_absence(name, outcome, what):
        return
    _validate_savestate_placement(name, outcome)


def _validate_texture_placement(name: str, placement: Any, what: str) -> None:
    """A texture placement: the directory, the switch, and how the tree is keyed.

    ``enabled`` and ``keying`` are both nullable and null means something
    different in each — nothing established whether replacement is on, and
    nothing cited says how the tree is divided — so both are required to be
    present rather than omittable. A field a vector may leave out is a field a
    port may forget to answer.
    """
    _require_exact(name, placement, TEXTURE_PLACEMENT_FIELDS, what)
    if not isinstance(placement["dir"], str) or not placement["dir"]:
        fail(f"{name}: {what}.dir must be a non-empty string")
    needs = placement["needs"]
    if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
        fail(f"{name}: {what}.needs must be a list of strings")
    unknown_holes = sorted(set(needs) - KNOWN_HOLES)
    if unknown_holes:
        fail(f"{name}: {what}.needs must be holes from {sorted(KNOWN_HOLES)}, got {unknown_holes}")
    physical = placement["physical_dir"]
    if physical is not None and (not isinstance(physical, str) or not physical):
        fail(f"{name}: {what}.physical_dir must be null or a non-empty string")
    if physical is not None and needs:
        # A template is not a path: nothing can be link-resolved through a hole,
        # so a vector stating both locks in an answer the resolver cannot give.
        fail(f"{name}: {what} states a physical_dir for a directory that is still a template")
    enabled = placement["enabled"]
    if enabled is not None and not isinstance(enabled, bool):
        fail(f"{name}: {what}.enabled must be true, false, or null")
    keying = placement["keying"]
    if keying is not None and keying not in KNOWN_KEYINGS:
        fail(f"{name}: {what}.keying must be null or one of {sorted(KNOWN_KEYINGS)}")
    _validate_caveats(name, placement["caveats"])
    _validate_save_id_stated(name, needs, placement["caveats"], what)


def _validate_texture_outcome(name: str, outcome: Any, what: str = "texture_pack_location") -> None:
    """A texture answer in either shape: the placement, or the typed refusal."""
    if not _validate_unresolved(name, outcome, what):
        _validate_texture_placement(name, outcome, what)


def _validate_mod_tree(name: str, tree: Any, what: str) -> None:
    _require_exact(name, tree, MOD_TREE_FIELDS, what)
    if not isinstance(tree["dir"], str) or not tree["dir"]:
        fail(f"{name}: {what}.dir must be a non-empty string")
    physical = tree["physical_dir"]
    if physical is not None and (not isinstance(physical, str) or not physical):
        fail(f"{name}: {what}.physical_dir must be null or a non-empty string")
    role = tree["role"]
    if role is not None and (not isinstance(role, str) or not role):
        fail(f"{name}: {what}.role must be null or a non-empty string")
    keying = tree["keying"]
    if keying is not None and keying not in KNOWN_KEYINGS:
        fail(f"{name}: {what}.keying must be null or one of {sorted(KNOWN_KEYINGS)}")


def _validate_mod_placement(name: str, placement: Any, what: str) -> None:
    """A mod placement: the trees, the switch, and the holes they all share."""
    _require_exact(name, placement, MOD_PLACEMENT_FIELDS, what)
    trees = placement["trees"]
    if not isinstance(trees, list) or not trees:
        # An emulator with no directory is a refusal, not an empty list.
        fail(f"{name}: {what}.trees must be a non-empty list")
    for index, tree in enumerate(trees):
        _validate_mod_tree(name, tree, f"{what}.trees[{index}]")
    roles = [tree["role"] for tree in trees if isinstance(tree, dict)]
    if len(trees) == 1:
        if roles != [None]:
            fail(f"{name}: {what} states one tree, which names no role — there is nothing to tell apart")
    elif None in roles or len(set(roles)) != len(roles):
        fail(f"{name}: {what} states several trees, so each names its own distinct role")
    needs = placement["needs"]
    if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs):
        fail(f"{name}: {what}.needs must be a list of strings")
    unknown_holes = sorted(set(needs) - KNOWN_HOLES)
    if unknown_holes:
        fail(f"{name}: {what}.needs must be holes from {sorted(KNOWN_HOLES)}, got {unknown_holes}")
    if needs and any(tree.get("physical_dir") is not None for tree in trees if isinstance(tree, dict)):
        # A template is not a path: nothing can be link-resolved through a hole.
        fail(f"{name}: {what} states a physical_dir for a directory that is still a template")
    enabled = placement["enabled"]
    if enabled is not None and not isinstance(enabled, bool):
        fail(f"{name}: {what}.enabled must be true, false, or null")
    _validate_caveats(name, placement["caveats"])


def _validate_mod_outcome(name: str, outcome: Any, what: str = "mod_location") -> None:
    """A mod answer in either shape: the placement, or the typed refusal."""
    if not _validate_unresolved(name, outcome, what):
        _validate_mod_placement(name, outcome, what)


def _validate_soft_patch_candidate(name: str, candidate: Any, what: str) -> None:
    _require_exact(name, candidate, SOFT_PATCH_CANDIDATE_FIELDS, what)
    for key in ("format", "path"):
        if not isinstance(candidate[key], str) or not candidate[key]:
            fail(f"{name}: {what}.{key} must be a non-empty string")
    if not candidate["path"].endswith("." + candidate["format"]):
        # The name IS the format: RetroArch composes it by appending the
        # extension to the content's basename, so a path that ends elsewhere
        # states a file the frontend never looks for.
        fail(f"{name}: {what}.path must end in the format's own extension")
    continuations = candidate["continuations"]
    if not isinstance(continuations, list) or len(continuations) != PATCH_CONTINUATIONS:
        fail(f"{name}: {what}.continuations must list {PATCH_CONTINUATIONS} indexed follow-ups")
    for index, path in enumerate(continuations, start=1):
        if path != f"{candidate['path']}{index}":
            fail(f"{name}: {what}.continuations[{index - 1}] must be the path with '{index}' appended")
    if candidate["attempted"] is not None and not isinstance(candidate["attempted"], bool):
        fail(f"{name}: {what}.attempted must be true, false, or null")


def _validate_soft_patch_outcome(name: str, outcome: Any, what: str = "soft_patch_candidates") -> None:
    """A soft-patching answer in either shape: the candidates, or the typed refusal."""
    if _validate_unresolved(name, outcome, what):
        return
    _require_exact(name, outcome, SOFT_PATCH_FIELDS, what)
    candidates = outcome["candidates"]
    if not isinstance(candidates, list):
        fail(f"{name}: {what}.candidates must be a list")
    # Each candidate first, then the list as a whole: a malformed one would
    # otherwise trip the order rule and name the wrong defect.
    for candidate in candidates:
        _validate_soft_patch_candidate(name, candidate, f"{what} candidate")
    if candidates and [c["format"] for c in candidates] != list(PATCH_FORMAT_ORDER):
        fail(f"{name}: {what}.candidates must be the four formats in attempt order {PATCH_FORMAT_ORDER}")
    if outcome["applies"] is not None and not isinstance(outcome["applies"], bool):
        fail(f"{name}: {what}.applies must be true, false, or null")
    _validate_caveats(name, outcome["caveats"])


def _validate_identity(name: str, identity: Any, what: str) -> None:
    _require_exact(name, identity, IDENTITY_FIELDS, what)
    if not isinstance(identity["md5"], str) or not identity["md5"]:
        fail(f"{name}: {what} md5 must be a non-empty string")
    # A table that pins no sha1 answers null for it — DuckStation's recognises
    # an image by md5 alone. An empty string would be a hash nobody has rather
    # than a hash nobody pins, so it is refused the way a bad md5 is.
    if identity["sha1"] is not None and (
        not isinstance(identity["sha1"], str) or not identity["sha1"]
    ):
        fail(f"{name}: {what} sha1 must be a non-empty string or null")
    if not isinstance(identity["size"], int) or identity["size"] < 0:
        fail(f"{name}: {what} size must be a non-negative integer")
    if identity["kind"] not in KNOWN_IDENTITY_KINDS:
        fail(f"{name}: {what} kind must be one of {sorted(KNOWN_IDENTITY_KINDS)}")


def _validate_requirement_fields(
    name: str, entry: Any, fields: set[str] = FIRMWARE_REQUIREMENT_FIELDS
) -> None:
    _require_exact(name, entry, fields, "each firmware requirement")
    for key in ("file_name", "path", "declared"):
        if not isinstance(entry[key], str) or not entry[key]:
            fail(f"{name}: firmware requirement {key} must be a non-empty string")
    if entry["system"] != UNKNOWN_SYSTEM:
        _validate_system_pair(f"{name}: firmware requirement system", entry["system"])
    # core_so is null exactly for a card-declared requirement: a standalone
    # emulator has no .so, and inventing one would collide with the real
    # namespace.
    if entry["core_so"] is not None and (not isinstance(entry["core_so"], str) or not entry["core_so"]):
        fail(f"{name}: firmware requirement core_so must be null or a non-empty string")
    if (entry["core_so"] is None) != (entry["system_source"] == "card"):
        fail(f"{name}: a requirement without a core is exactly a card-declared one")
    if entry["need"] not in KNOWN_FIRMWARE_NEEDS:
        fail(f"{name}: firmware requirement need must be one of {sorted(KNOWN_FIRMWARE_NEEDS)}")
    if entry["system_source"] not in KNOWN_SYSTEM_SOURCES:
        fail(f"{name}: firmware requirement system_source must be one of {sorted(KNOWN_SYSTEM_SOURCES)}")
    if entry["declared_kind"] not in KNOWN_DECLARED_KINDS:
        fail(f"{name}: firmware requirement declared_kind must be one of {sorted(KNOWN_DECLARED_KINDS)}")
    if (entry["system_source"] == "none") != (entry["system"] == UNKNOWN_SYSTEM):
        fail(f"{name}: a requirement's system is {UNKNOWN_SYSTEM!r} exactly where nothing names it")


def _validate_requirement_path(
    name: str,
    entry: Any,
    root: str,
    named_by: frozenset[str],
    spelled: frozenset[str],
    linked: frozenset[str],
) -> None:
    # The root itself is a legal destination: LRPS2 declares the FOLDER
    # "pcsx2/bios", and RetroDECK links it back to the firmware root, so that
    # declaration resolves to the root exactly.
    #
    # A card-declared requirement is the exception to containment: its
    # destination is the standalone emulator's own tree (Cemu probes its keys
    # below its user data path), which no firmware root contains.
    #
    # *linked* is the other: a file at a place inside the root that is a link
    # leading out of it is answered at its target, and the answer must say so
    # — firmware-file-linked-outside-root, whose ``target`` this set holds.
    # Without a statement naming this very path, a destination outside the
    # root is a resolver reading where nothing led it.
    if (
        entry["system_source"] != "card"
        and entry["path"] != root
        and not entry["path"].startswith(f"{root}/")
        and entry["path"] not in linked
    ):
        fail(f"{name}: a requirement's path must be the absolute destination under the root {root!r}")
    if os.path.normpath(entry["path"]) != entry["path"]:
        fail(f"{name}: a requirement's path must be normalized — no '..' segment may survive into an answer")
    # A declared value that ends in a name keeps that name through the
    # emulator's combine, so the two spellings must agree. One that ends in a
    # separator spells no name of its own: the combine folds it onto the
    # directory, and file_name follows the composed path instead (#320).
    #
    # *named_by* is the one way the two may part: a core option naming a file
    # inside a folder the .info declares. The declaration stays the folder and
    # the name comes from the setting, so the answer MUST say which setting and
    # which value — firmware-image-configured, whose ``name`` this set holds,
    # reduced to the name the emulator's combine ends in. Without a statement
    # naming this very file the mismatch is a resolver renaming one silently,
    # which is what the rule exists to catch.
    #
    # *spelled* is the second way, and it is the same discipline: a core that
    # tries several spellings of one image opens the first that exists, so the
    # declaration keeps the name its .info states while file_name is the name
    # this machine answers under. The answer must say which names those are —
    # firmware-name-spellings, whose lists this set holds — or the mismatch is
    # again a resolver renaming a file with nothing behind it (#474).
    declared_tail = os.path.basename(entry["declared"])
    if declared_tail:
        if (
            declared_tail != entry["file_name"]
            and entry["file_name"] not in named_by
            and entry["file_name"] not in spelled
        ):
            fail(f"{name}: a requirement's file_name must be the name the core spelled at the end of 'declared'")
    elif entry["file_name"] != os.path.basename(entry["path"]):
        fail(f"{name}: a declaration spelling no name composes onto its directory — file_name must be the end of 'path'")
    # 'declared' is not required to be relative. RetroArch composes it with the
    # system directory whatever it looks like (fill_pathname_join,
    # file_path.c:983-993), so an absolute declaration lands under the root like
    # any other one. The containment rule is the path check above, not the
    # spelling of 'declared'.


def _validate_supplied_by(name: str, entry: Any) -> None:
    """The provenance statement: whose file is at the destination.

    It stands only over a file — a provenance claim about a path with nothing
    at it would be about a file that does not exist — and its ``source`` is
    absolute, because it names the shipped copy on this host so the equality
    behind the claim can be re-checked. ``null`` needs no justification: it is
    the ordinary value and claims nothing.
    """
    supplied = entry["supplied_by"]
    if supplied is None:
        return
    if entry["found"] != "file":
        fail(f"{name}: supplied_by says the FILE at the destination is the distribution's copy")
    _require_exact(name, supplied, SUPPLIED_BY_FIELDS, "a supplied_by statement")
    for key in ("distribution", "label", "source", "card_version"):
        if not isinstance(supplied[key], str) or not supplied[key]:
            fail(f"{name}: supplied_by {key} must be a non-empty string")
    if supplied["distribution"] not in KNOWN_SUPPLYING_DISTRIBUTIONS:
        fail(
            f"{name}: supplied_by distribution must be one of "
            f"{sorted(KNOWN_SUPPLYING_DISTRIBUTIONS)}"
        )
    _validate_distribution_label(name, supplied["distribution"], supplied["label"], "supplied_by")
    if not supplied["source"].startswith("/"):
        fail(f"{name}: supplied_by source must be the shipped file's absolute path on this host")


def _validate_requirement_presence(name: str, entry: Any) -> None:
    found = entry["found"]
    if found not in KNOWN_PATH_KINDS:
        fail(f"{name}: firmware requirement found must be one of {sorted(KNOWN_PATH_KINDS)}")
    present = entry["present"]
    expected_present = None if found == "inaccessible" else found in ("file", "directory")
    if present is not expected_present:
        fail(f"{name}: with found={found!r} the requirement's present must be {expected_present!r}")
    identity = entry["identity"]
    if identity is not None:
        _validate_identity(name, identity, "a requirement's identity")


def _validate_absent_requirement(name: str, found: str, checked: Any, satisfied: Any) -> None:
    """Nothing is at the destination, so there is no verdict to carry."""
    if checked is not None:
        fail(f"{name}: nothing is there to check, so checked must be null")
    expected = False if found == "missing" else None
    if satisfied is not expected:
        fail(f"{name}: with found={found!r} the requirement's satisfied must be {expected!r}")


# What each `checked` value obliges `satisfied` to be, and the sentence that
# says why. Every value settles `satisfied` on its own, so the table is the
# whole rule: it must cover KNOWN_FIRMWARE_CHECKED exactly, and a test pins
# that, because a value arriving with no rule would be looked up here and
# crash mid-validation.
SATISFIED_BY_CHECKED: dict[str, tuple[Any, str]] = {
    # The invariant a present-but-wrong file used to slip through.
    "mismatch": (False, "a file whose bytes are known to be wrong is never satisfied, present or not"),
    # Its counterpart, and the reason the fifth value exists: over an archive
    # identity a difference from the pinned bytes is a packaging, so it is
    # neither a verdict (`mismatch`) nor an all-clear.
    "not-comparable": (None, "'not-comparable' establishes nothing, so satisfied must be null"),
    "unchecked": (None, "an identity that exists and was not verified is not an all-clear"),
    # Over a FILE this value means no table covers it, because the shape cases
    # answer elsewhere and a read failure is `unread` — so the name in the
    # right place is the whole of what can ever be established.
    "unknown": (True, "a file no table covers is satisfied by being in place under the right name"),
    # The bytes were read and no row of the emulator's own table holds them.
    # It boots such an image, so this is neither a failure nor an all-clear.
    "unrecognised": (None, "'unrecognised' bytes are no verdict, so satisfied must be null"),
    # The emulator turned the file down before reading it, so the launch boots
    # nothing from it — the one present-file failure a stat settles.
    "refused": (False, "a file the emulator refuses is never satisfied"),
    # The bytes were asked for and did not come back, so the comparison the
    # emulator makes never happened — a statement about atlas's read.
    "unread": (None, "bytes that did not come back establish nothing, so satisfied must be null"),
    "verified": (True, "a verified file is satisfied"),
}


def _refuse_unreachable_checked(
    name: str, identity: Any, checked: Any, *, hash_checked: bool, keyed_by_content: bool
) -> None:
    """Could this ``checked`` value have been produced at all, on this run?

    The rules here are about the *reach* of the check rather than its outcome,
    and they run before any verdict rule — so a value the run could never have
    reached is reported as that, not as a wrong ``satisfied``.

    :data:`NO_IDENTITY_CHECKED` is the set that may stand where no identity
    does, and each member says something different about why: ``unknown``
    that nothing was compared, ``unrecognised`` that the bytes were read and
    the emulator's own table holds no row for them, ``refused`` that the
    emulator would not open the file at all — settled by a stat, so it is the
    one value that by itself fails a present file on a run without hash
    checking — and ``unread`` that the bytes were asked for and did not come
    back. The message names the set rather than counting it in prose.

    ``unchecked`` joins them for two shapes only: a file a core option named
    inside a folder declaration, and an option of an alternatives group on a
    ``by-name-then-content`` route. The table that covers either destination is
    keyed by CONTENT, so it names the bytes only once they are read and there
    is no identity to pin before that — what is outstanding without a content
    check is the identity and the comparison together, which is exactly what
    the word means. Everywhere else a table pins the identity off the declared
    NAME before a byte is read, so ``unchecked`` with none is a dropped lookup —
    an option of a ``by-name`` route included.

    Whatever the shape, ``unchecked`` stands only on a run without hash
    checking: a run that asked for the bytes answers what it found or could
    not find, never a comparison nobody asked for.
    """
    allowed = NO_IDENTITY_CHECKED | ({"unchecked"} if keyed_by_content else set())
    if identity is None and checked not in allowed:
        fail(
            f"{name}: with no known identity, checked must be one of "
            f"{sorted(allowed)}, got {checked!r}"
        )
    if identity is not None and not hash_checked and checked != "unchecked":
        fail(f"{name}: without hash checking a known identity can only be 'unchecked', never a verdict")
    if checked == "unchecked" and hash_checked:
        fail(f"{name}: 'unchecked' says nobody asked for the bytes, which a run with hash checking did")
    if checked in ("unrecognised", "unread") and not hash_checked:
        fail(f"{name}: {checked!r} says the bytes were asked for, which a run without hash checking did not do")
    if checked == "refused" and identity is not None:
        fail(f"{name}: a file the emulator refuses was never looked up, so 'refused' carries no identity")


def _refuse_not_comparable_over_a_dump(name: str, identity: Any) -> None:
    """Only an archive identity can withhold the verdict; a dump's bytes compare."""
    # An absent identity already failed the reachability rule above; naming it
    # again is what keeps the lookup below honest rather than assumed.
    if identity is None or identity["kind"] != "archive":
        fail(f"{name}: only an archive identity can be 'not-comparable' — a dump's bytes do compare")


def _refuse_unknown_beside_an_identity(name: str, identity: Any, checked: Any) -> None:
    """Over a FILE, ``unknown`` and an identity no longer meet.

    The pair used to carry two facts at once: a shape that answered instead of
    the bytes, and a read that failed. The read failure is ``unread`` now, and
    a shape is never a file — a directory at a file declaration still answers
    ``unknown`` beside the identity its table pins, and that requirement never
    reaches this rule
    (tests/test_machine_vectors.py::TestUnknownNoLongerCarriesAReadFailure).
    """
    if checked == "unknown" and identity is not None:
        fail(
            f"{name}: a file whose table pins an identity cannot be 'unknown' — bytes that did "
            "not come back are 'unread', and a shape that answered is not a file"
        )


def _validate_file_requirement(
    name: str, identity: Any, checked: Any, satisfied: Any, *, hash_checked: bool, keyed_by_content: bool
) -> None:
    """A file is at the destination: what was checked settles what is satisfied.

    Two questions in order, because they fail differently: whether the run could
    have reached this ``checked`` at all, and then what that value obliges
    ``satisfied`` to be. The verdict rules are one per value and mutually
    exclusive, so exactly one of them ever applies.
    """
    _refuse_unreachable_checked(
        name, identity, checked, hash_checked=hash_checked, keyed_by_content=keyed_by_content
    )
    _refuse_unknown_beside_an_identity(name, identity, checked)
    if checked == "not-comparable":
        _refuse_not_comparable_over_a_dump(name, identity)
    expected, why = SATISFIED_BY_CHECKED[checked]
    if satisfied is not expected:
        fail(f"{name}: {why}")


def _validate_file_at_a_folder_declaration(name: str, checked: Any, satisfied: Any) -> None:
    """A file sits where the core opens a folder — the shape settles it.

    The core lists that path and reads what is inside; a regular file has no
    inside, so nothing there is reachable however right the file itself looks.
    That is established, which is why `satisfied` is false rather than null —
    and it is not a byte verdict, so `checked` stays 'unknown': no identity was
    weighed, and none could be.
    """
    if checked != "unknown" or satisfied is not False:
        fail(f"{name}: a file where the core opens a folder is checked='unknown' with satisfied false")


def _validate_directory_at_the_destination(name: str, entry: Any, *, hash_checked: bool) -> None:
    """A directory is at the destination — what it settles depends on what the core opens there.

    `checked` is 'unknown' either way: no packaged identity belongs to a
    folder, so no bytes at the destination were weighed. Where the core reads
    a FILE the directory is in the way and establishes nothing — `satisfied`
    null. Where the core lists a FOLDER the directory is the right shape and
    `satisfied` is the verdict over its contents, read the way the core reads
    them: false when it holds no file of a size the core accepts (a stat, so
    it needs no content check) and when every candidate was read and fails
    the core's own header check, null when files of an accepted size were not
    read, when a candidate's header read did not come back, when the table
    names a candidate the header denies and none passes, or when the folder
    could not be listed, and true only for an image the core's own header
    check passed — which only a content check can establish, so true without
    hash checking is a verdict the run could never have reached.
    """
    if entry["checked"] != "unknown":
        fail(f"{name}: a directory at the destination is checked='unknown' — no identity belongs to a folder")
    satisfied = entry["satisfied"]
    if entry["declared_kind"] != DECLARED_DIRECTORY:
        if satisfied is not None:
            fail(f"{name}: a directory where the core reads a file establishes nothing, so satisfied must be null")
        return
    if satisfied is True and not hash_checked:
        fail(
            f"{name}: a folder declaration is satisfied only by an image the core's own header check passed, "
            "and without a content check nothing was read"
        )


def _validate_requirement_verdict(
    name: str, entry: Any, *, hash_checked: bool, keyed_by_content: bool
) -> None:
    found = entry["found"]
    checked = entry["checked"]
    satisfied = entry["satisfied"]
    if satisfied is not None and not isinstance(satisfied, bool):
        fail(f"{name}: firmware requirement satisfied must be true, false, or null")
    if found in ("missing", "inaccessible"):
        _validate_absent_requirement(name, found, checked, satisfied)
        return
    if checked not in KNOWN_FIRMWARE_CHECKED:
        fail(f"{name}: firmware requirement checked must be one of {sorted(KNOWN_FIRMWARE_CHECKED)}")
    if found == "directory":
        _validate_directory_at_the_destination(name, entry, hash_checked=hash_checked)
        return
    if entry["declared_kind"] == DECLARED_DIRECTORY:
        _validate_file_at_a_folder_declaration(name, checked, satisfied)
        return
    _validate_file_requirement(
        name,
        entry["identity"],
        checked,
        satisfied,
        hash_checked=hash_checked,
        keyed_by_content=keyed_by_content,
    )


def _validate_requirement(
    name: str,
    entry: Any,
    *,
    root: str,
    hash_checked: bool,
    fields: set[str] = FIRMWARE_REQUIREMENT_FIELDS,
    named_by: frozenset[str] = frozenset(),
    spelled: frozenset[str] = frozenset(),
    linked: frozenset[str] = frozenset(),
    recognised_by_content: bool = False,
) -> None:
    _validate_requirement_fields(name, entry, fields)
    _validate_requirement_path(name, entry, root, named_by, spelled, linked)
    _validate_requirement_presence(name, entry)
    _validate_requirement_verdict(
        name,
        entry,
        hash_checked=hash_checked,
        keyed_by_content=recognised_by_content
        or (
            entry["file_name"] in named_by
            and os.path.basename(entry["declared"]) != entry["file_name"]
        ),
    )
    _validate_supplied_by(name, entry)


def _validate_alternatives(
    name: str,
    entry: Any,
    *,
    core_so: Any,
    locating: Any,
    root: str,
    hash_checked: bool,
    spelled: frozenset[str] = frozenset(),
    linked: frozenset[str] = frozenset(),
    for_content: bool = False,
) -> None:
    """An alternatives group: one launch needs exactly one option, the region decides.

    Every option is a full requirement plus ``regions`` — a non-empty list of
    known console regions, disjoint across the group's options: two options
    one region could pick between would leave the pick unstated, which is the
    exact defect the shape exists to remove.

    Under ``by-name-then-content`` (*locating*, the core block's) the emulator
    recognises an option's image by its content, so an option is covered by a
    table keyed by content — what :func:`_refuse_unreachable_checked` needs to
    know to let it be ``unchecked`` with no identity.
    """
    fields = FIRMWARE_DECIDED_ALTERNATIVES_FIELDS if for_content else FIRMWARE_ALTERNATIVES_FIELDS
    _require_exact(name, entry, fields, "an alternatives entry")
    if for_content:
        _validate_decided_region(name, entry)
    options = entry["alternatives"]
    if not isinstance(options, list) or not options:
        fail(f"{name}: an alternatives entry must carry a non-empty list of options")
    claimed: set[str] = set()
    for option in options:
        _validate_requirement(
            name,
            option,
            root=root,
            hash_checked=hash_checked,
            fields=FIRMWARE_ALTERNATIVE_OPTION_FIELDS,
            spelled=spelled,
            linked=linked,
            recognised_by_content=locating == "by-name-then-content",
        )
        if option["core_so"] != core_so:
            fail(f"{name}: an alternatives option must name the core it is listed under")
        _validate_option_regions(name, option["regions"], claimed)
        claimed.update(option["regions"])


def _validate_option_regions(name: str, regions: Any, claimed: set[str]) -> None:
    """One option's regions: known, none repeated, none another option of the group already claimed."""
    if not isinstance(regions, list) or not regions:
        fail(f"{name}: an alternatives option must state the regions whose launch it serves")
    unknown = sorted(set(regions) - KNOWN_FIRMWARE_REGIONS)
    if unknown:
        fail(f"{name}: option regions must be from {sorted(KNOWN_FIRMWARE_REGIONS)}, got {unknown}")
    if len(set(regions)) != len(regions):
        fail(f"{name}: an option must not repeat a region within its own list")
    overlap = claimed.intersection(regions)
    if overlap:
        fail(f"{name}: option regions must be disjoint across a group — {sorted(overlap)} is claimed twice")


def _validate_decided_region(name: str, entry: Any) -> None:
    """A region and its source, from their vocabularies, stated together or not at all."""
    region, source = entry["region"], entry["region_source"]
    if (region is None) != (source is None):
        fail(f"{name}: a group's region and region_source are null together or stated together")
    if region is not None and region not in KNOWN_FIRMWARE_REGIONS:
        fail(f"{name}: a group's region must be one of {sorted(KNOWN_FIRMWARE_REGIONS)}, got {region!r}")
    if source is not None and source not in KNOWN_REGION_SOURCES:
        fail(f"{name}: a group's region_source must be one of {sorted(KNOWN_REGION_SOURCES)}, got {source!r}")


def _validate_core_identity(name: str, core: Any) -> None:
    core_so = core["core_so"]
    if core_so is not None and (not isinstance(core_so, str) or not core_so):
        fail(f"{name}: firmware core core_so must be null or a non-empty string")
    label = core["label"]
    if label is not None and (not isinstance(label, str) or not label):
        fail(f"{name}: firmware core label must be null or a non-empty string")
    if core_so is None and label is None:
        fail(f"{name}: an emulator with neither a core nor a catalogue label cannot be identified")
    _validate_emulator_identity(name, core, "firmware core")
    _validate_declared_index(name, core, "firmware core")
    if core["declaration"] not in KNOWN_DECLARATION_STATES:
        fail(f"{name}: firmware core declaration must be one of {sorted(KNOWN_DECLARATION_STATES)}")


def _validate_core_requirements(
    name: str, core: Any, *, root: str, hash_checked: bool, for_content: bool = False
) -> None:
    requirements = core["requirements"]
    if not isinstance(requirements, list):
        fail(f"{name}: firmware core requirements must be a list")
    if core["declaration"] not in JUDGED_DECLARATIONS and requirements:
        fail(f"{name}: a core atlas could not read declares nothing — its requirements must be empty")
    if core["declaration"] != "read" and not core["caveats"]:
        fail(
            f"{name}: a declaration that was not read off the machine must state why (or, "
            "packaged, its provenance) — an unexplained list reads as 'needs nothing'"
        )
    # The file names this core says a setting of its own chose, rather than its
    # .info — each the end of what the emulator's combine composed.
    named_by = frozenset(
        os.path.basename(caveat["data"]["name"])
        for caveat in core["caveats"]
        if caveat["code"] == "firmware-image-configured" and isinstance(caveat["data"].get("name"), str)
    )
    # The names this core tries for one image, over every list it stated.
    spelled = frozenset(
        spelling
        for caveat in core["caveats"]
        if caveat["code"] == "firmware-name-spellings"
        for spelling in caveat["data"].get("spellings", ())
    )
    linked = _linked_targets(core["caveats"])
    for entry in requirements:
        if isinstance(entry, dict) and "alternatives" in entry:
            _validate_alternatives(
                name,
                entry,
                core_so=core["core_so"],
                locating=core["locating"],
                root=root,
                hash_checked=hash_checked,
                spelled=spelled,
                linked=linked,
                for_content=for_content,
            )
            continue
        if entry["core_so"] != core["core_so"]:
            fail(f"{name}: a requirement must name the core it is listed under")
        _validate_requirement(
            name,
            entry,
            root=root,
            hash_checked=hash_checked,
            named_by=named_by,
            spelled=spelled,
            linked=linked,
        )


def _validate_core_refusals(name: str, core: Any) -> None:
    refused = core["refused"]
    if not isinstance(refused, list):
        fail(f"{name}: firmware core refused must be a list")
    for item in refused:
        _require_exact(name, item, REFUSED_FIELDS, "each refused declaration")
        if not isinstance(item["declared"], str) or not item["declared"]:
            fail(f"{name}: a refused declaration must state what was declared")
        if item["need"] not in KNOWN_FIRMWARE_NEEDS:
            fail(f"{name}: a refused declaration's need must be one of {sorted(KNOWN_FIRMWARE_NEEDS)}")
        if item["reason"] not in KNOWN_REFUSAL_REASONS:
            fail(f"{name}: a refusal must say which fact it rests on: {sorted(KNOWN_REFUSAL_REASONS)}")
        # This is also what keeps a refused declaration from vanishing from the
        # answer: every refusal demands a caveat carrying its own reason, so a
        # core with refusals and no caveats is refused here, one item in.
        if not any(c["code"] == item["reason"] for c in core["caveats"]):
            fail(f"{name}: a refusal's reason must be stated as a caveat on the same core")


def _group_verdict(group: Any) -> Any:
    """The three-valued lift an alternatives group answers with.

    ``True`` when every option is satisfied (met whichever region the disc
    sets), ``False`` when every option fails (no region boots), ``None`` for
    the mixed group — whether THIS launch is served depends on a run-time
    fact atlas cannot read. Where the group states a decided ``region`` that
    fact is known, and the verdict is the one option's whose regions hold it,
    ``None`` where no option does.
    """
    options = group["alternatives"]
    if group.get("region") is not None:
        chosen = [option for option in options if group["region"] in option["regions"]]
        return chosen[0]["satisfied"] if chosen else None
    verdicts = {option["satisfied"] for option in options}
    if verdicts == {True}:
        return True
    if verdicts == {False}:
        return False
    return None


def _declared_images(core: Any) -> list[Any]:
    """Every image the block declares, alternatives groups flattened."""
    return [
        option
        for requirement in core["requirements"]
        for option in requirement.get("alternatives", [requirement])
    ]


def _system_image_in_place(core: Any) -> bool | None:
    """Does the core have the image its SYSTEM cannot start without? Three-valued.

    ``True`` wherever the question does not arise, so only a core the table
    says needs an image and does not excuse can narrow a verdict. There the
    images of the needing system are a disjunction — one usable image is what
    the system asks for — so ``True`` on any satisfied image, ``False`` only
    when every one of them is demonstrably not, and ``None`` in between: an
    undetermined image might be the one that would serve, and a refused
    declaration is one atlas would not follow to a destination, so neither
    settles the absence.

    A needing block with no image at all is ``False``: in the package a
    needing system comes off a requirement or off a search that ran to the end
    and kept nothing (:attr:`atlas.firmware.CoreFirmware.absent_by_search`),
    so a block that declares none can only be that demonstrated absence.

    **This reads one needing system, which is all the wire can carry.** The
    package asks that disjunction per needing system and conjoins the results
    (:attr:`atlas.firmware.CoreFirmware._system_image_in_place`), and the
    systems the packaged table named are not serialized — an answer carries
    the verdict, not the table's reasons for it. So this holds only blocks
    whose requirements resolve to a single system, where the needing system is
    necessarily that one and the scope is the whole list;
    :func:`_needing_system_is_on_the_wire` is what keeps the others out.
    """
    if core["system_firmware"] != "cannot-run-without-firmware":
        return True
    images = _declared_images(core)
    if not images:
        return False
    if any(image["satisfied"] is True for image in images):
        return True
    if images and not core["refused"] and all(image["satisfied"] is False for image in images):
        return False
    return None


def _needing_system_is_on_the_wire(core: Any) -> bool:
    """Can this block's system-level need be recomputed from what it serializes?

    Yes for a core the reading does not narrow — any state but the one that
    does, an excused need included. Yes for one whose requirements resolve to
    a **single** system:
    the state is derived from the systems the requirements carry and a need
    names at least one of them, so with one system on the block the needing
    system is that system and the recomputation is exact.

    No for a core reaching several, because the block does not say which of
    them the table named — and both ways of guessing publish a wrong
    expectation. Assuming every system needs an image would reject a correct
    answer where one of them is recorded ``open``; assuming one of them would
    reject the answer where both are needs. Such a block is therefore not
    recomputed here rather than recomputed by a guess, and the shape is not
    unchecked: ``tests/test_firmware.py`` holds the per-system rule over a
    two-system fixture with a table of its own, which a vector cannot carry.

    Nothing is skipped today. Counted over every ``expected.firmware.cores[]``
    block in ``vectors/machines/*.json`` whose ``system_firmware`` is
    ``cannot-run-without-firmware``, by the distinct ``system`` values of its
    ``requirements[]`` and their ``alternatives[]`` — or, for a block with no
    requirement, the ``system`` of its ``system-firmware-world-knowledge``
    caveats: 76 blocks, each resolving to one system. A block with no
    requirement names no system in its requirements and is recomputed all the
    same, because :func:`_system_image_in_place` answers it without asking
    which system it is.
    """
    if core["system_firmware"] != "cannot-run-without-firmware":
        return True
    return len({_system_identity(image["system"]) for image in _declared_images(core)}) <= 1


def _declaration_verdict(core: Any) -> bool | None:
    """``requirements_met`` from the block's own declaration, system reading left out.

    The half of the derivation that needs nothing but this block: what was
    declared, what was found, and what was refused. The system-level reading
    is folded in by the caller, because that is the half a multi-system block
    cannot carry.

    Two declarations are weighed and three are not
    (:data:`JUDGED_DECLARATIONS`), and the packaged one reads its empty list
    differently: a card with no requirement established nothing — a probe
    whose switch is off, a search whose bytes were never read — while a
    ``.info`` declaring nothing needs nothing.
    """
    if core["declaration"] in UNJUDGED_DECLARATIONS:
        return None
    if core["declaration"] == "packaged" and not core["requirements"]:
        return None
    plain = [r for r in core["requirements"] if "alternatives" not in r]
    groups = [r for r in core["requirements"] if "alternatives" in r]
    required = [r for r in plain if r["need"] == "required"]
    if any(r["satisfied"] is False for r in required) or any(
        _group_verdict(group) is False for group in groups
    ):
        return False
    if any(r["satisfied"] is None for r in required) or any(
        _group_verdict(group) is None for group in groups
    ):
        return None
    # A required file atlas refused to look at is not an all-clear.
    return None if any(r["need"] == "required" for r in core["refused"]) else True


def _validate_core_verdict_bound(name: str, core: Any, met: Any, declared: bool | None) -> None:
    """What still holds where the system term cannot be recomputed.

    Two answers the term cannot reach, held exactly: an unjudged declaration
    answers ``null`` whatever the table says about the system, because the
    verdict stops there; and a declaration whose own reading is ``false`` is
    already the narrowest answer, which a reading that only narrows cannot
    lift. A declaration answering ``null`` keeps the half that matters most —
    it may never be ``true`` — and only a declaration green on its own is left
    unheld, which is exactly the case the missing term decides.
    """
    if core["declaration"] in UNJUDGED_DECLARATIONS or declared is False:
        if met is not declared:
            fail(
                f"{name}: requirements_met must be {declared!r} for this core — the system-level reading "
                "this block cannot carry does not reach that answer, and only ever narrows"
            )
    elif declared is None and met is True:
        fail(
            f"{name}: requirements_met must be null or false for this core — its declaration alone leaves "
            "it unsaid, and the system-level reading only ever narrows that further"
        )


def _validate_core_verdict(name: str, core: Any, met: Any) -> None:
    """``requirements_met`` is derived, never asserted: recompute and compare.

    Where :func:`_needing_system_is_on_the_wire` says the system term cannot be
    recomputed, only that term is dropped and the rest still holds —
    :func:`_validate_core_verdict_bound` says which part and why.
    """
    declared = _declaration_verdict(core)
    if not _needing_system_is_on_the_wire(core):
        _validate_core_verdict_bound(name, core, met, declared)
        return
    system_image = _system_image_in_place(core)
    if core["declaration"] in UNJUDGED_DECLARATIONS:
        expected = None
    elif declared is False or system_image is False:
        expected = False
    elif declared is None or system_image is None:
        expected = None
    else:
        expected = True
    if met is not expected:
        fail(
            f"{name}: requirements_met must be {expected!r} for this core — it is the field a client "
            "renders as its traffic light, and deriving it wrongly is the whole failure mode"
        )


def _validate_core_console_verdict(name: str, core: Any, met: Any) -> None:
    """``system_firmware_met`` is derived, never asserted: recompute and compare.

    ``null`` wherever the need is not established — a system nothing is
    recorded about or recorded ``open`` — and elsewhere the system-level
    reading :func:`_system_image_in_place` recomputes. Where
    :func:`_needing_system_is_on_the_wire` says that reading cannot be
    recomputed, the one-way relation still holds: a ``false`` here is a
    ``false`` verdict, because ``requirements_met`` folds it in.

    An unjudged declaration needs no term of its own here, unlike in the
    package: by the time this runs, :func:`_validate_core_requirements` has
    refused one that declares anything, and :func:`_validate_firmware_core`
    has refused a ``system_firmware`` stated over no requirement on any
    declaration but ``packaged`` — so every unjudged block that reaches this
    has ``system_firmware`` ``null``, and the first term answers it.
    """
    console = core["system_firmware_met"]
    if console is not None and not isinstance(console, bool):
        fail(f"{name}: firmware core system_firmware_met must be true, false, or null")
    if console is False and met is not False:
        fail(
            f"{name}: system_firmware_met is false, so requirements_met must be false — the verdict "
            "folds the console-level one in"
        )
    if core["system_firmware"] in (None, "open"):
        expected = None
    elif _needing_system_is_on_the_wire(core):
        expected = _system_image_in_place(core)
    else:
        return
    if console is not expected:
        fail(
            f"{name}: system_firmware_met must be {expected!r} for this core — null where the need is not "
            "established, and the system-level reading wherever it is"
        )


def _validate_firmware_core(
    name: str, core: Any, *, root: str, hash_checked: bool, for_content: bool = False
) -> None:
    _require_exact(name, core, FIRMWARE_CORE_FIELDS, "each firmware core")
    _validate_core_identity(name, core)
    _validate_core_requirements(name, core, root=root, hash_checked=hash_checked, for_content=for_content)
    # The one number a client renders: it may never be true out of
    # ignorance, and never with a required file that is not usable.
    met = core["requirements_met"]
    if met is not None and not isinstance(met, bool):
        fail(f"{name}: firmware core requirements_met must be true, false, or null")
    if core["locating"] not in KNOWN_LOCATING:
        fail(
            f"{name}: firmware core locating must be one of {sorted(KNOWN_LOCATING)}, "
            f"got {core['locating']!r} — the field is never null"
        )
    state = core["system_firmware"]
    if state is not None and state not in KNOWN_SYSTEM_FIRMWARE_STATES:
        fail(
            f"{name}: firmware core system_firmware must be null or one of "
            f"{sorted(KNOWN_SYSTEM_FIRMWARE_STATES)}, got {state!r}"
        )
    if state is not None and not core["requirements"] and core["declaration"] != "packaged":
        # The state is read off the systems the requirements carry, so a core
        # with no requirement has no system on this answer to state one about —
        # except a packaged card whose own search ran to the end and kept
        # nothing, which states the system it searched for
        # (atlas.firmware.CoreFirmware.absent_by_search, refused on every other
        # declaration).
        fail(
            f"{name}: firmware core system_firmware is stated about the systems this core's "
            "requirements name, and this core names none"
        )
    _validate_core_refusals(name, core)
    _validate_core_verdict(name, core, met)
    _validate_core_console_verdict(name, core, met)
    _validate_caveats(name, core["caveats"])


def _linked_targets(caveats: Any) -> frozenset[str]:
    """Every target a firmware-file-linked-outside-root statement in *caveats* names."""
    return frozenset(
        caveat["data"]["target"]
        for caveat in caveats
        if caveat["code"] == "firmware-file-linked-outside-root"
        and isinstance(caveat["data"].get("target"), str)
    )


def _validate_unclaimed(
    name: str, entry: Any, *, root: str, hash_checked: bool, linked: frozenset[str] = frozenset()
) -> None:
    _require_exact(name, entry, UNCLAIMED_FIELDS, "each unclaimed file")
    # Outside the root only where the answer names the link in the tree that
    # led the scan there (*linked*, as for a requirement's path).
    if not isinstance(entry["path"], str) or (
        not entry["path"].startswith(f"{root}/") and entry["path"] not in linked
    ):
        fail(f"{name}: an unclaimed file's path must be absolute under the root {root!r}")
    identity = entry["identity"]
    known_as = entry["known_as"]
    if not isinstance(known_as, list) or not all(isinstance(n, str) and n for n in known_as):
        fail(f"{name}: unclaimed known_as must be a list of non-empty names")
    _validate_concerns(name, entry["concerns"])
    if entry["console"] is not None:
        _validate_system_pair(f"{name}: an unclaimed file's console", entry["console"])
    if identity is None:
        _validate_unidentified(name, entry)
    else:
        _validate_identified(name, entry, hash_checked=hash_checked)


def _validate_unidentified(name: str, entry: Any) -> None:
    """What an entry no table knew may say: its path, and nothing more.

    All four follow from the identity — no table knew these bytes, so none
    named them, no size class placed them and no emulator's table holds them.
    """
    if entry["known_as"]:
        fail(f"{name}: an unrecognised file is known as nothing — known_as must be empty")
    if entry["description"] is not None or entry["console"] is not None or entry["concerns"]:
        fail(
            f"{name}: an unidentified file says nothing about itself — description, console "
            "and concerns all follow from a table knowing the bytes"
        )


def _validate_identified(name: str, entry: Any, *, hash_checked: bool) -> None:
    """What an entry a packaged table knew must carry, and what it need not.

    A table that pins a sha1 is one keyed by name, and then the name it was
    matched under is the least it is known by. A content-keyed emulator table
    pins no sha1 and names no file at all, so an empty ``known_as`` is its
    honest answer — while its own name for the content is not optional either
    way.
    """
    identity = entry["identity"]
    _validate_identity(name, identity, "an unclaimed file's identity")
    if not entry["known_as"] and identity["sha1"] is not None:
        fail(
            f"{name}: recognised content is known under at least the name it was matched by, "
            "unless the table that named it pins no sha1 and so names no file"
        )
    if not isinstance(entry["description"], str) or not entry["description"]:
        fail(f"{name}: identified content carries the table's own name for it, as a non-empty string")
    if not hash_checked:
        fail(f"{name}: an unclaimed file is identified by content — impossible without hash checking")


def _validate_concerns(name: str, concerns: Any) -> None:
    """The emulators a file nobody declared concerns — sorted, and each stated once.

    The order is the contract's, not the emitter's convenience: a client that
    diffs two answers over one machine compares lists, and two orderings of one
    set would read as a change. Sorted by the pair, which is how the resolver
    sorts it.
    """
    if not isinstance(concerns, list):
        fail(f"{name}: unclaimed concerns must be a list")
    seen = []
    for concern in concerns:
        _require_exact(name, concern, CONCERN_FIELDS, "each unclaimed concern")
        if not isinstance(concern["emulator"], str) or not concern["emulator"]:
            fail(f"{name}: a concern names the emulator it is about")
        if concern["relation"] not in KNOWN_CONCERN_RELATIONS:
            fail(
                f"{name}: a concern's relation must be one of "
                f"{sorted(KNOWN_CONCERN_RELATIONS)}, got {concern['relation']!r}"
            )
        seen.append((concern["emulator"], concern["relation"]))
    if len(set(seen)) != len(seen):
        fail(f"{name}: one emulator states one concern of a kind, not two")
    if seen != sorted(seen):
        fail(f"{name}: unclaimed concerns are sorted by emulator and relation")


def _validate_firmware_coverage(name: str, firmware: Any, cores: Any) -> None:
    """An answer that established nothing must say so, and never overclaim.

    A packaged declaration counts as an establishment: the card is the
    source, its provenance caveat rides the entry, and the destinations were
    read live — the answer is not empty-for-lack-of-looking.
    """
    if not any(core["declaration"] in ("read", "packaged") for core in cores) and not any(
        c["code"] in NOTHING_READ_CODES for c in firmware["caveats"]
    ):
        fail(
            f"{name}: with no core declaration read, the answer must carry one of {sorted(NOTHING_READ_CODES)} "
            "— empty must never read as complete"
        )
    if any(c["code"] == "system-unknown" for c in firmware["caveats"]):
        if cores:
            fail(f"{name}: 'system-unknown' means nothing covers the identifier — no emulator may be listed")
        # A read failure is not evidence about the machine. Claiming an
        # identifier is unknown requires that the enumeration actually ran.
        blind = {"emulator-catalogue-unreadable", "info-path-unresolved"}
        if any(c["code"] in blind for c in firmware["caveats"]):
            fail(
                f"{name}: 'system-unknown' claims the machine has no such emulator, which an answer that "
                "could not read the enumeration may never say"
            )


def _validate_firmware(name: str, firmware: Any, *, for_content: bool = False, asked: bool = True) -> None:
    """A firmware answer; *for_content* says the question named the game's content (``firmware_query.content_path``),
    *asked* that it was the question about a system (``firmware_query.kind`` is ``system``).
    """
    _require_exact(name, firmware, FIRMWARE_FIELDS, "firmware")
    _validate_resolution(f"{name}: expected.firmware", firmware, asked=asked)
    root = firmware["root"]
    if root is not None and (not isinstance(root, str) or not root):
        fail(f"{name}: firmware.root must be null or a non-empty string")
    hash_checked = firmware["hash_checked"]
    if not isinstance(hash_checked, bool):
        fail(f"{name}: firmware.hash_checked must be a boolean")
    cores = firmware["cores"]
    unclaimed = firmware["unclaimed"]
    if not isinstance(cores, list) or not isinstance(unclaimed, list):
        fail(f"{name}: firmware.cores and firmware.unclaimed must be lists")
    if root is None:
        if cores or unclaimed:
            fail(
                f"{name}: without a root there is nothing to resolve against — cores and unclaimed must be empty"
            )
        _validate_caveats(name, firmware["caveats"])
        return
    for core in cores:
        _validate_firmware_core(name, core, root=root, hash_checked=hash_checked, for_content=for_content)
    for entry in unclaimed:
        _validate_unclaimed(
            name, entry, root=root, hash_checked=hash_checked, linked=_linked_targets(firmware["caveats"])
        )
    _validate_firmware_coverage(name, firmware, cores)
    _validate_caveats(name, firmware["caveats"])


def _validate_identified_content(name: str, identification: Any) -> None:
    """Content is either recognised — and then named — or explicitly not."""
    identity = identification["identity"]
    known_as = identification["known_as"]
    if not isinstance(known_as, list) or not all(isinstance(n, str) and n for n in known_as):
        fail(f"{name}: identification known_as must be a list of non-empty names")
    if identity is None:
        if known_as or identification["requirements"]:
            fail(f"{name}: unrecognised content has no names and satisfies nothing")
        if not any(c["code"] in UNIDENTIFIED_CODES for c in identification["caveats"]):
            fail(
                f"{name}: content with no identity must say which kind of nothing it is "
                f"({sorted(UNIDENTIFIED_CODES)}), or an empty answer reads as 'wanted nowhere'"
            )
        return
    _validate_identity(name, identity, "the identification's identity")
    if not known_as:
        fail(f"{name}: recognised content is known under at least one name")


def _validate_identified_requirements(name: str, identification: Any) -> None:
    """Every destination in an identification is one this content goes to — per declared shape.

    A **file** declaration names the file, so the packaged table pins an
    identity for that name and the entry carries exactly the queried one. That
    is the original rule of this route and it is unchanged: a requirement for
    other bytes in an answer about these would be the claim the whole module
    refuses to make.

    A **folder** declaration is the exception, and carries no identity at all.
    The core lists the folder and reads each file's own header, so it names no
    file to pin — what ties such a declaration to this content is that the
    table files the content under the folder's identity prefix. A vector
    cannot show that: the prefix lives in the curated row and the row is not
    part of any serialized answer, so the tie is held by the resolver's own
    tests rather than here. What this gate can still hold is that no folder
    entry invents an identity, which would be a second shape for a fact the
    per-core route states in one place.
    """
    identity = identification["identity"]
    for entry in identification["requirements"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            fail(f"{name}: each identified requirement must carry its absolute destination path")
        if entry.get("declared_kind") == DECLARED_DIRECTORY:
            if entry.get("identity") is not None:
                fail(
                    f"{name}: a folder declaration pins no identity — the core reads each file's own "
                    "header — so an identified folder destination carries identity null"
                )
        elif entry.get("identity") != identity:
            fail(f"{name}: identification returns only requirements that expect exactly this content")
        # The destination directory stands in for the root here: an
        # identification is about content, and carries no root of its own.
        _validate_requirement(
            name, entry, root=os.path.dirname(entry["path"]), hash_checked=False
        )


def _validate_identification(name: str, identification: Any, query: dict[str, Any]) -> None:
    _require_exact(name, identification, IDENTIFICATION_FIELDS, "identification")
    _validate_identified_content(name, identification)
    _validate_identified_requirements(name, identification)
    # A size is not an identity, so a request carrying only one identifies
    # nothing — and says that, instead of the caller meeting an exception.
    if not ({"md5", "sha1"} & set(query)) and not any(
        c["code"] == "firmware-content-unstated" for c in identification["caveats"]
    ):
        fail(f"{name}: a query with neither md5 nor sha1 names no content and must answer that it does not")
    _validate_caveats(name, identification["caveats"])


def _validate_declared_index(name: str, block: Any, subject: str) -> None:
    """The declared position, on whichever of the two shapes carries it.

    A position is a place in ES-DE's launch list, so it is null or a
    non-negative integer and nothing else. What it may not be checked against
    here is the identity: a row is a row whether or not anything identified
    the emulator it launches, and a firmware core built from no catalogue row
    has no position while still naming its own core. The claim that ties the
    two together is between ANSWERS, not inside one block, and the corpus test
    tests/test_machine_vectors.py::TestEveryIdentityIsAWordTheCommandCarries
    holds it: where one machine is asked both questions about one system, the
    firmware entries' (emulator, declared_index) pairs are the catalogue
    entries' pairs as a set — and in the same order too wherever no
    ``content_path`` promotes a row, which is a test of its own there.
    """
    index = block[DECLARED_INDEX]
    if index is not None and (not isinstance(index, int) or isinstance(index, bool) or index < 0):
        fail(f"{name}: {subject} {DECLARED_INDEX} must be null or an integer >= 0")


def _validate_emulator_identity(name: str, entry: Any, subject: str) -> None:
    """The identity field, on whichever of the two shapes carries it.

    One rule beyond the type, and it is the one a forgotten construction site
    trips: an emulator the answer names a ``.so`` for is identified by that
    ``.so``. The identity of a libretro entry *is* the core file the command
    loads, so a block stating a ``core_so`` and a different identity — a
    ``null`` among them — states two answers to one question.
    """
    identity = entry["emulator"]
    if identity is not None and (not isinstance(identity, str) or not identity):
        fail(f"{name}: {subject} emulator must be null or a non-empty string")
    if entry["core_so"] is not None and identity != entry["core_so"]:
        fail(
            f"{name}: {subject} states core_so {entry['core_so']!r} and emulator {identity!r} — "
            "the core a launch loads is what identifies it, so the two cannot differ"
        )


def _shared(answer: dict[str, Any]) -> bool:
    """Whether *answer* is the one several named systems give alike — its resolution ``unanimous`` (D62)."""
    resolution = answer.get("resolution")
    return isinstance(resolution, dict) and resolution.get("status") == SHARED_STATUS


def _validate_emulator(name: str, entry: Any, shared: bool = False) -> None:
    """One catalogue entry; *shared* says it is an entry of a shared answer, which names no system (D65 e)."""
    _require_exact(name, entry, EMULATOR_FIELDS, "each emulator")
    if not isinstance(entry["label"], str) or not entry["label"]:
        fail(f"{name}: emulator label must be a non-empty string")
    if entry["kind"] not in KNOWN_EMULATOR_KINDS:
        fail(f"{name}: emulator kind must be one of {sorted(KNOWN_EMULATOR_KINDS)}")
    core_so = entry["core_so"]
    if core_so is not None and (not isinstance(core_so, str) or not core_so):
        fail(f"{name}: emulator core_so must be null or a non-empty string")
    _validate_emulator_identity(name, entry, "catalogue entry")
    selection = entry["selection"]
    if selection is not None and not isinstance(selection, str):
        fail(f"{name}: emulator selection must be null or a string")
    _validate_declared_index(name, entry, "emulator")
    if shared != (entry["system"] is None):
        fail(f"{name}: an emulator names no system exactly in an answer whose resolution is unanimous")
    if entry["system"] is not None:
        _validate_system_pair(f"{name}: emulator system", entry["system"])
    _validate_caveats(name, entry["caveats"])
    _validate_launch(name, entry)


def _launch_reasons(caveats: list[Any]) -> list[str]:
    """The reason codes among an entry's caveats — the custom layer's skip is a note, not one."""
    return [
        c["code"]
        for c in caveats
        if c["code"] in LAUNCH_REASONS
        and not (c["code"] == "find-rules-unreadable" and c["data"].get("layer") == "custom")
    ]


def _validate_launcher(name: str, launcher: Any) -> None:
    _require_exact(name, launcher, LAUNCHER_FIELDS, "an emulator's launcher")
    for key in ("path", "entry"):
        if not isinstance(launcher[key], str) or not launcher[key]:
            fail(f"{name}: launcher.{key} must be a non-empty string")
    for key in ("replacement_command", "app_id"):
        if launcher[key] is not None and not isinstance(launcher[key], str):
            fail(f"{name}: launcher.{key} must be a string or null")
    if launcher["rule"] not in KNOWN_LAUNCH_RULES:
        fail(f"{name}: launcher.rule must be one of {sorted(KNOWN_LAUNCH_RULES)}")


def _validate_launch(name: str, entry: dict[str, Any]) -> None:
    """The launch answer: a known verdict, a launcher exactly when startable, one reason otherwise."""
    availability = entry["availability"]
    if availability not in KNOWN_AVAILABILITIES:
        fail(f"{name}: emulator availability must be one of {sorted(KNOWN_AVAILABILITIES)}")
    startable = availability == "startable"
    if startable != (entry["launcher"] is not None):
        fail(f"{name}: an emulator carries a launcher exactly when its availability is startable")
    if entry["launcher"] is not None:
        _validate_launcher(name, entry["launcher"])
    if entry["core_path"] is not None and (not startable or entry["kind"] != "libretro"):
        fail(f"{name}: core_path stands only on a startable libretro entry")
    reasons = _launch_reasons(entry["caveats"])
    if startable and reasons:
        fail(f"{name}: a startable emulator states the reason caveats {reasons}")
    if not startable and [LAUNCH_REASONS[code] for code in reasons] != [availability]:
        fail(f"{name}: availability {availability!r} needs exactly one reason caveat for it, got {reasons}")


def _no_catalogue_codes_in(caveats: list[Any]) -> list[str]:
    """The stated reasons, if any, that no catalogue was read.

    An answer that names anything has, by definition, read a catalogue; these
    codes say the opposite, and a vector asserting both would lock in an answer
    no arrangement can produce.
    """
    return sorted({c["code"] for c in caveats} & NO_CATALOGUE_CODES)


def _validate_rom_location_dirs(name: str, placement: dict[str, Any], label: str) -> None:
    """The pair of directory views: each a non-empty string or null, and the
    physical view never stated without the resolved dir it backs."""
    for key in ("dir", "physical_dir"):
        if placement[key] is not None and (not isinstance(placement[key], str) or not placement[key]):
            fail(f"{name}: {label}.{key} must be a non-empty string or null")
    if placement["physical_dir"] is not None and placement["dir"] is None:
        fail(f"{name}: {label}.physical_dir without a dir — nothing was resolved to back")


def _validate_rom_location(name: str, placement: Any, label: str = "expected.rom_location") -> None:
    """A ROM placement: the pair of directory views, the declaration, and why not.

    *label* is where the placement sits, for the complaint: the per-system
    question's block, or one entry of the every-system one.
    """
    fields = {"dir", "physical_dir", "extensions", "caveats", "resolution"}
    if not isinstance(placement, dict) or set(placement) != fields:
        fail(f"{name}: {label} must carry exactly {sorted(fields)}")
    _validate_resolution(f"{name}: {label}", placement)
    _validate_rom_location_dirs(name, placement, label)
    if not isinstance(placement["extensions"], list) or not all(
        isinstance(e, str) and e for e in placement["extensions"]
    ):
        fail(f"{name}: {label}.extensions must be a list of non-empty strings")
    _validate_caveats(name, placement["caveats"])
    # Both facts come out of the same <system> element, so a catalogue nobody
    # read yields neither — an expectation stating either alongside one of those
    # codes locks in an answer no resolver can produce.
    unread = _no_catalogue_codes_in(placement["caveats"])
    if unread and (placement["dir"] or placement["extensions"]):
        fail(f"{name}: {label} states an answer and {unread}")
    # No directory is never the whole answer: every branch that resolves none
    # says which kind of none it is, and a vector asserting silence would lock
    # in the one shape the caveats exist to prevent — a client reading null as
    # "look in the default place".
    if placement["dir"] is None and not placement["caveats"]:
        fail(f"{name}: {label} resolved no dir and states no caveat saying why")


def _validate_rom_locations(name: str, answer: Any) -> None:
    """Every system's ROM placement: one entry per listed system, and the systems answer's caveats.

    Each entry's placement is held to the per-system question's own form, and
    the top-level caveats are the systems answer's, held to its rule: systems
    listed beside a code saying no catalogue was read is an answer no resolver
    gives, unless the list was derived from the emulators instead.
    """
    _require_exact(name, answer, {"placements", "caveats"}, "expected.rom_locations")
    if not isinstance(answer["placements"], list):
        fail(f"{name}: expected.rom_locations.placements must be a list")
    systems: list[tuple[str, str]] = []
    for entry in answer["placements"]:
        _require_exact(name, entry, {"system", "placement"}, "each expected.rom_locations entry")
        _validate_system_pair(f"{name}: an expected.rom_locations entry's system", entry["system"])
        system = (entry["system"]["source"], entry["system"]["key"])
        _validate_rom_location(name, entry["placement"], f"expected.rom_locations[{system}]")
        if entry["placement"]["resolution"]["system"] != entry["system"]:
            fail(f"{name}: expected.rom_locations[{system}] is resolved to another system")
        systems.append(system)
    if len(set(systems)) != len(systems):
        fail(f"{name}: expected.rom_locations names a system more than once")
    _validate_caveats(name, answer["caveats"])
    unread = _no_catalogue_codes_in(answer["caveats"])
    derived = any(c["code"] == "emulator-list-derived" for c in answer["caveats"])
    if systems and unread and not derived:
        fail(f"{name}: expected.rom_locations states systems and {unread} without emulator-list-derived")


def _validate_declared_indexes(name: str, entries: list[Any], *, derived: bool) -> None:
    """The declared positions of one answer: all absent, or a permutation of ``0..n-1``.

    An answer is wholly derived or wholly declared, never a mix, so the two
    cases are exhaustive. Derived entries carry no position at all: no layer
    declared them, and a number beside ``emulator-list-derived`` would claim a
    shipped place that does not exist.

    A declared answer's values must cover ``0..n-1`` exactly. Promotion moves an
    entry to the front without touching its position, so the effective order is
    always a permutation of the declared one, and a gap or a repeat is a block
    somebody typed instead of generating. Exactly one shape gaps the run
    honestly: a layer declaring an **empty or whitespace-only** ``<command>``,
    which ES-DE keeps as a position (``SystemData.cpp:1068-1069`` @ v3.4.1)
    while atlas states no entry for it. Nothing else can — the reader mirrors
    the rest of ES-DE's walk, so a duplicate label and an ended walk take no
    position either. No fixture has that shape: across the corpus the layers
    spell 718 ``<command>`` occurrences, 713 of them elements and the other
    five inside XML comments, and not one of them is empty.
    The day a fixture wants one, this rule is what says so out loud instead of
    letting a silent gap through.
    """
    indexes = [entry[DECLARED_INDEX] for entry in entries]
    if derived:
        if any(index is not None for index in indexes):
            fail(f"{name}: expected.catalogue is derived and still states a declared_index")
        return
    if any(index is None for index in indexes):
        fail(f"{name}: expected.catalogue was declared by a layer and an entry states no declared_index")
    if sorted(indexes) != list(range(len(indexes))):
        fail(f"{name}: expected.catalogue declared_index values {sorted(indexes)} are not 0..{len(indexes) - 1}")


def _validate_catalogue(name: str, catalogue: Any) -> None:
    """A catalogue answer: the entries, and why there are none when there are none."""
    if not isinstance(catalogue, dict) or set(catalogue) != {"entries", "caveats", "resolution"}:
        fail(f"{name}: expected.catalogue must be {{'entries': [...], 'caveats': [...], 'resolution': ...}}")
    _validate_resolution(f"{name}: expected.catalogue", catalogue)
    if not isinstance(catalogue["entries"], list):
        fail(f"{name}: expected.catalogue.entries must be a list")
    for entry in catalogue["entries"]:
        _validate_emulator(name, entry, _shared(catalogue))
    _validate_caveats(name, catalogue["caveats"])
    unread = _no_catalogue_codes_in(catalogue["caveats"])
    # A derived answer is the one legal pairing (issue #133): the entries come
    # from the installed cores' own declarations, and the no-catalogue code
    # beside them says exactly why they had to.
    derived = any(c["code"] == "emulator-list-derived" for c in catalogue["caveats"])
    if catalogue["entries"] and unread and not derived:
        fail(f"{name}: expected.catalogue states entries and {unread} without emulator-list-derived")
    _validate_declared_indexes(name, catalogue["entries"], derived=derived)


def _validate_platform_systems(name: str, answer: Any, label: str = "systems_for_platform") -> None:
    """A forward platform answer: the projected translation, matches with status and provenance."""
    # The asked pairs are read from translation.pairs, never echoed beside it (#784 D41).
    fields = {"translation", "matches", "caveats"}
    if not isinstance(answer, dict) or set(answer) != fields:
        fail(f"{name}: expected.{label} must carry exactly {sorted(fields)}")
    validate_translation_projection(f"{name}: expected.{label}.translation", answer["translation"])
    if not isinstance(answer["matches"], list):
        fail(f"{name}: expected.{label}.matches must be a list")
    for match in answer["matches"]:
        _validate_platform_match(name, match)
    _validate_caveats(name, answer["caveats"])
    _validate_lifted(f"{name}: expected.{label}", answer)
    if answer["translation"]["intersection_status"] != "agreed" and answer["matches"]:
        fail(f"{name}: expected.{label} matches nothing unless the pairs agree on a system")
    _validate_platform_match_reasons(name, answer, label)


def _validate_lifted(where: str, answer: dict[str, Any]) -> None:
    """The outer answer states why a pair is unknown, and that pairs meet only through parts or overlaps, exactly as
    the translation does — lifted, never restated."""
    inner = [c for c in answer["translation"]["caveats"] if c["code"] in PLATFORM_LIFTED_CODES]
    outer = [c for c in answer["caveats"] if c["code"] in PLATFORM_LIFTED_CODES]
    if inner != outer:
        fail(
            f"{where} states the translation's own caveat for every unknown pair and for pairs meeting "
            "through parts or overlaps, and no other"
        )


def _validate_platform_match_reasons(name: str, answer: dict[str, Any], label: str) -> None:
    """Each match is a system the translation names, or a declared system carrying an exact platform tag of it."""
    intersection = answer["translation"]["intersection"]
    # A match is named as a pair, so its source says which column of the intersection names it.
    named = {(s["source"], k["key"]) for s in intersection for k in s["keys"]}
    exact = {
        k["key"] for s in intersection if s["source"] == "esde-platform" for k in s["keys"] if k["relation"] == "exactMatch"
    }
    for match in answer["matches"]:
        if _system_identity(match["system"]) in named:
            continue
        if match["status"] == "declared" and exact & set(match["platforms"]):
            continue
        fail(
            f"{name}: expected.{label} matches {match['system']!r}, which the translation does not name "
            "and which is no declared system carrying an exact platform tag of it"
        )


def _validate_projected_source(where: str, entry: Any) -> None:
    if not isinstance(entry, dict) or set(entry) != {"source", "status", "keys"}:
        fail(f"{where}: each entry carries exactly source, status and keys")
    if entry["source"] not in PLATFORM_SOURCES:
        fail(f"{where}: {entry['source']!r} is not a source of the platform table")
    if entry["status"] not in {"keys", "none"} or (entry["status"] == "keys") != bool(entry["keys"]):
        fail(f"{where}.{entry['source']}: status is 'keys' exactly when keys are listed, else 'none'")
    for key in entry["keys"]:
        if (
            not isinstance(key, dict)
            or set(key) != {"key", "relation"}
            or not isinstance(key["key"], str)
            or key["relation"] not in KNOWN_PLATFORM_RELATIONS
        ):
            fail(
                f"{where}.{entry['source']}: each key is {{key, relation}}, relation one of "
                f"{sorted(KNOWN_PLATFORM_RELATIONS)}"
            )


def _validate_projected_sources(where: str, sources: Any, *, every: bool) -> None:
    """Per source its status and keys — every source of the table, in its order, when *every*."""
    if not isinstance(sources, list):
        fail(f"{where} must be a list of {{source, status, keys}}")
    for entry in sources:
        _validate_projected_source(where, entry)
    if every and [entry["source"] for entry in sources] != PLATFORM_SOURCES:
        fail(f"{where} must list every source of the table, in table order")


def _validate_projected_pair(where: str, pair: Any) -> None:
    fields = {"source", "key", "version", "status", "sources"}
    if not isinstance(pair, dict) or set(pair) != fields:
        fail(f"{where} must carry exactly {sorted(fields)}")
    if not isinstance(pair["source"], str) or not isinstance(pair["key"], str):
        fail(f"{where}: source and key are strings")
    if pair["version"] is not None and not isinstance(pair["version"], str):
        fail(f"{where}: version is a string or null")
    if pair["status"] not in KNOWN_PLATFORM_PAIR_STATUSES:
        fail(f"{where}: status must be one of {sorted(KNOWN_PLATFORM_PAIR_STATUSES)}")
    known = pair["status"] == "known"
    if not known and pair["sources"] != []:
        fail(f"{where}: an unknown pair carries no sources")
    if known:
        _validate_projected_sources(f"{where}.sources", pair["sources"], every=True)


def validate_translation_projection(where: str, projection: Any) -> None:
    """A translation in the projection both vector families assert (vectors/README.md)."""
    fields = {"table_version", "pairs", "intersection_status", "intersection", "conflict", "caveats"}
    if not isinstance(projection, dict) or set(projection) != fields:
        fail(f"{where} must carry exactly {sorted(fields)}")
    if not isinstance(projection["table_version"], int) or projection["table_version"] < 1:
        fail(f"{where}.table_version must be a positive integer")
    if not isinstance(projection["pairs"], list) or not projection["pairs"]:
        fail(f"{where}.pairs must be a non-empty list")
    for index, pair in enumerate(projection["pairs"]):
        _validate_projected_pair(f"{where}.pairs[{index}]", pair)
    status = projection["intersection_status"]
    if status not in KNOWN_PLATFORM_INTERSECTION_STATUSES:
        fail(f"{where}.intersection_status must be one of {sorted(KNOWN_PLATFORM_INTERSECTION_STATUSES)}")
    agreed = status == "agreed"
    if not agreed and projection["intersection"] != []:
        fail(f"{where}: the intersection lists sources exactly when it is agreed")
    if agreed:
        _validate_projected_sources(f"{where}.intersection", projection["intersection"], every=True)
    conflict = projection["conflict"]
    if not isinstance(conflict, list) or not all(
        isinstance(p, dict) and set(p) == {"source", "key", "version"} for p in conflict
    ):
        fail(f"{where}.conflict must be a list of {{source, key, version}}")
    if (status == "conflict") != bool(conflict):
        fail(f"{where}: conflict names pairs exactly when the intersection is a conflict")
    _validate_caveats(where, projection["caveats"])
    _validate_pair_caveats(where, projection)


def _unknown_pair_caveat(source: str, key: str) -> tuple[str, dict[str, Any]]:
    """The one caveat an unknown pair states, by its cause (#784 D31, D35): its code and its data."""
    if source != PLATFORM_FOLDER_SOURCE and source not in PLATFORM_SOURCES:
        return "platform-source-unknown", {"source": source, "key": key, "sources": PLATFORM_SOURCES}
    folders = PLATFORM_FOLDER_SOURCES if source == PLATFORM_FOLDER_SOURCE else (source,)
    reasons = [PLATFORM_EXCLUDED[(f, key)] for f in folders if (f, key) in PLATFORM_EXCLUDED]
    if reasons:
        return "platform-excluded", {"source": source, "key": key, "reason": reasons[0]}
    return "platform-unmapped", {"source": source, "key": key}


def _validate_pair_caveats(where: str, projection: dict[str, Any]) -> None:
    """Each unknown pair states its cause once, and a version on a bare folder pair says it was not applied."""
    expected = []
    unapplied = []
    for pair in projection["pairs"]:
        if pair["status"] == "unknown":
            code, data = _unknown_pair_caveat(pair["source"], pair["key"])
            expected.append({"code": code, "data": data})
        if pair["source"] == PLATFORM_FOLDER_SOURCE and pair["version"] is not None:
            unapplied.append(
                {"code": "platform-version-unapplied", "data": {k: pair[k] for k in ("source", "key", "version")}}
            )
    stated = [c for c in projection["caveats"] if c["code"] in PLATFORM_UNKNOWN_PAIR_CODES]
    if stated != expected:
        fail(f"{where}: every unknown pair states the one caveat of its cause, in pair order: {expected}")
    if [c for c in projection["caveats"] if c["code"] == "platform-version-unapplied"] != unapplied:
        fail(f"{where}: a version on a bare folder pair is stated as not applied, and only there: {unapplied}")
    _validate_parts_caveat(where, projection)


def _validate_parts_caveat(where: str, projection: dict[str, Any]) -> None:
    """Pairs that share a system only through parts or overlaps of it say so once, naming at least two known pairs
    in order.

    A pair is the same index in the data's two lists, ``sources`` and ``keys``.
    """
    stated = [c for c in projection["caveats"] if c["code"] == PLATFORM_PARTS_UNESTABLISHED]
    if not stated:
        return
    if len(stated) > 1 or projection["intersection_status"] != "agreed":
        fail(f"{where}: {PLATFORM_PARTS_UNESTABLISHED} is stated once, and only for pairs that agree on a system")
    data = stated[0]["data"]
    known = [{"source": p["source"], "key": p["key"]} for p in projection["pairs"] if p["status"] == "known"]
    named = (
        [{"source": s, "key": k} for s, k in zip(data["sources"], data["keys"])]
        if set(data) == {"sources", "keys"} and len(data["sources"]) == len(data["keys"])
        else []
    )
    if len(named) < 2 or not _in_order(named, known):
        fail(
            f"{where}: {PLATFORM_PARTS_UNESTABLISHED} names, as {{sources, keys}}, at least two known pairs "
            "in pair order"
        )


def _in_order(named: list[Any], known: list[dict[str, str]]) -> bool:
    """*named* is *known* with some pairs left out, none added and none moved."""
    rest = iter(known)
    return all(any(pair == candidate for candidate in rest) for pair in named)


def _validate_platform_match(name: str, match: Any) -> None:
    fields = {"system", "status", "platforms", "tags_source"}
    if not isinstance(match, dict) or set(match) != fields:
        fail(f"{name}: each systems_for_platform match must carry exactly {sorted(fields)}")
    _validate_system_pair(f"{name}: a match's system", match["system"])
    if match["status"] not in KNOWN_PLATFORM_STATUSES:
        fail(f"{name}: a match's status must be one of {sorted(KNOWN_PLATFORM_STATUSES)}")
    if match["tags_source"] not in KNOWN_PLATFORM_TAG_SOURCES:
        fail(f"{name}: a match's tags_source must be one of {sorted(KNOWN_PLATFORM_TAG_SOURCES)}")
    if not isinstance(match["platforms"], list) or not all(
        isinstance(p, str) and p for p in match["platforms"]
    ):
        fail(f"{name}: a match's platforms must be a list of non-empty strings")


def _validate_platform_ids(name: str, answer: Any) -> None:
    """A reverse platform answer: the tags, the projected translation, and the qualifying status."""
    fields = {"system", "status", "tags_source", "platforms", "translation", "caveats", "resolution"}
    if not isinstance(answer, dict) or set(answer) != fields:
        fail(f"{name}: expected.platform_ids must carry exactly {sorted(fields)}")
    _validate_resolution(f"{name}: expected.platform_ids", answer)
    if answer["resolution"]["system"] != answer["system"]:
        fail(f"{name}: expected.platform_ids answers for another system than its resolution names")
    if answer["system"] is None:
        # Pairs naming no single system: the asked pairs' translation, and nothing about a system.
        if answer["status"] is not None or answer["tags_source"] is not None or answer["platforms"]:
            fail(f"{name}: expected.platform_ids names no system and still states its status or tags")
        validate_translation_projection(f"{name}: expected.platform_ids.translation", answer["translation"])
        _validate_caveats(name, answer["caveats"])
        return
    _validate_system_pair(f"{name}: expected.platform_ids.system", answer["system"])
    if answer["status"] not in KNOWN_PLATFORM_STATUSES:
        fail(f"{name}: expected.platform_ids.status must be one of {sorted(KNOWN_PLATFORM_STATUSES)}")
    if answer["tags_source"] not in KNOWN_PLATFORM_TAG_SOURCES:
        fail(
            f"{name}: expected.platform_ids.tags_source must be one of "
            f"{sorted(KNOWN_PLATFORM_TAG_SOURCES)}"
        )
    if not isinstance(answer["platforms"], list) or not all(
        isinstance(p, str) and p for p in answer["platforms"]
    ):
        fail(f"{name}: expected.platform_ids.platforms must be a list of non-empty strings")
    validate_translation_projection(f"{name}: expected.platform_ids.translation", answer["translation"])
    _validate_caveats(name, answer["caveats"])
    _validate_lifted(f"{name}: expected.platform_ids", answer)


def _validate_launchable(name: str, answer: Any) -> None:
    """A launchability answer: the verdict, and the couplings only it may state.

    ``entry`` travels with the three verdicts about the entry that would run
    — an emulator named for a file nothing launches would answer a different
    question, and a launchable verdict or a refusal without the entry has
    thrown half its answer away. ``alternatives`` is ``entry-not-accepted``'s
    remedy alone (and may be empty even there — none established is a legal
    answer). ``installers`` is ``needs-installation``'s, a list there (empty
    where nothing here installs the file) and ``null`` on every other verdict.
    ``boots`` rides ``launchable`` and ``unestablished`` alone, and is
    ``null`` there too wherever the entry's own boot was not read. ``opens``
    rides the three verdicts that name an entry, and is ``null`` there too
    wherever the entry's own open was not read.
    """
    fields = {
        "verdict",
        "extension",
        "accepted",
        "entry",
        "alternatives",
        "installers",
        "boots",
        "opens",
        "caveats",
        "resolution",
    }
    if not isinstance(answer, dict) or set(answer) != fields:
        fail(f"{name}: expected.launchable must carry exactly {sorted(fields)}")
    _validate_resolution(f"{name}: expected.launchable", answer)
    if answer["verdict"] not in KNOWN_LAUNCH_VERDICTS:
        fail(f"{name}: expected.launchable.verdict must be one of {sorted(KNOWN_LAUNCH_VERDICTS)}")
    if not isinstance(answer["extension"], str) or not answer["extension"]:
        fail(f"{name}: expected.launchable.extension must be a non-empty string")
    for list_key in ("accepted", "alternatives"):
        if not isinstance(answer[list_key], list) or not all(
            isinstance(token, str) and token for token in answer[list_key]
        ):
            fail(f"{name}: expected.launchable.{list_key} must be a list of non-empty strings")
    _validate_boots(name, answer)
    _validate_opens(name, answer)
    _validate_launchable_entry(name, answer)
    if answer["alternatives"] and answer["verdict"] != "entry-not-accepted":
        fail(f"{name}: expected.launchable.alternatives travels with 'entry-not-accepted' alone")
    if answer["entry"] is not None:
        _validate_emulator(name, answer["entry"], _shared(answer))
    _validate_installers(name, answer["verdict"], answer["installers"], _shared(answer))
    _validate_caveats(name, answer["caveats"])


def _validate_launchable_entry(name: str, answer: dict[str, Any]) -> None:
    """The entry that would run: stated on a take and on a refusal, possible on an unestablished reading, and on
    no other verdict."""
    entry_verdicts = {"launchable", "entry-not-accepted", "unestablished"}
    if answer["entry"] is not None and answer["verdict"] not in entry_verdicts:
        fail(f"{name}: expected.launchable.entry travels with {sorted(entry_verdicts)} alone")
    if answer["entry"] is None and answer["verdict"] in ("launchable", "entry-not-accepted"):
        fail(f"{name}: expected.launchable.entry must be stated on a '{answer['verdict']}' verdict")


def _validate_boots(name: str, answer: dict[str, Any]) -> None:
    """What the judged entry boots: ``null``, or a file beside a disc root or ``null`` — on a launchable or an
    unestablished verdict about an entry alone, the coupling the answer type holds. Checked before the entry's own
    coupling, so a boot stated without its entry is named as that."""
    boots = answer["boots"]
    if boots is None:
        return
    if answer["verdict"] not in ("launchable", "unestablished") or answer["entry"] is None:
        fail(f"{name}: expected.launchable.boots travels with a 'launchable' or 'unestablished' verdict about an entry")
    _require_exact(name, boots, {"file", "disc_root"}, "expected.launchable.boots")
    if not isinstance(boots["file"], str) or not boots["file"].startswith("/"):
        fail(f"{name}: expected.launchable.boots.file must be an absolute path")
    root = boots["disc_root"]
    if root is not None and (not isinstance(root, str) or not root.startswith("/")):
        fail(f"{name}: expected.launchable.boots.disc_root must be an absolute path or null")


def _validate_opens(name: str, answer: dict[str, Any]) -> None:
    """What the entry's emulator opens: ``null``, or a list of files — on a verdict that names an entry alone, the
    coupling the answer type holds. Each file is an absolute path, how it came to be opened, the absolute path of
    the file that names it or whose name it derives from, and whether it is there: ``true``, ``false`` or
    ``null``."""
    opens = answer["opens"]
    if opens is None:
        return
    if answer["verdict"] not in ("launchable", "entry-not-accepted", "unestablished") or answer["entry"] is None:
        fail(f"{name}: expected.launchable.opens travels with a verdict about an entry alone")
    if not isinstance(opens, list):
        fail(f"{name}: expected.launchable.opens must be a list or null")
    for opened in opens:
        _require_exact(name, opened, {"path", "how", "by", "present"}, "each expected.launchable.opens entry")
        for key in ("path", "by"):
            if not isinstance(opened[key], str) or not opened[key].startswith("/"):
                fail(f"{name}: expected.launchable.opens.{key} must be an absolute path")
        if opened["how"] not in KNOWN_OPENED_HOWS:
            fail(f"{name}: expected.launchable.opens.how must be one of {sorted(KNOWN_OPENED_HOWS)}")
        if opened["present"] not in (True, False, None):
            fail(f"{name}: expected.launchable.opens.present must be true, false or null")


def _validate_installers(name: str, verdict: Any, installers: Any, shared: bool) -> None:
    """The emulators a needs-installation verdict names: a list there, ``null`` everywhere else.

    Each names its emulator once, by a non-empty token, beside the entry that
    runs it or ``null`` — and an entry stated there runs that very emulator,
    since the token is what the two are joined on. *shared* says the answer is
    a shared one, whose entries name no system.
    """
    if verdict != "needs-installation":
        if installers is not None:
            fail(f"{name}: expected.launchable.installers travels with 'needs-installation' alone")
        return
    if not isinstance(installers, list):
        fail(f"{name}: expected.launchable.installers must be a list on 'needs-installation'")
    seen: set[str] = set()
    for installer in installers:
        _require_exact(name, installer, {"emulator", "entry"}, "each installer")
        emulator = installer["emulator"]
        if not isinstance(emulator, str) or not emulator or emulator in seen:
            fail(f"{name}: an installer's emulator must be a non-empty token, named once")
        seen.add(emulator)
        entry = installer["entry"]
        if entry is None:
            continue
        _validate_emulator(name, entry, shared)
        if entry.get("emulator") != emulator:
            fail(f"{name}: an installer's entry must run the emulator it is named for")


def _validate_launch_command(name: str, answer: Any) -> None:
    """A launch command answer: the entry, the command taken apart, and a stated reason wherever there is none.

    A command stands only beside a startable entry. Without one the answer
    says why: a caveat of its own, or the entry's own launch reason where the
    entry is not startable.
    """
    _require_exact(name, answer, {"entry", "command", "caveats", "resolution"}, "expected.launch_command")
    _validate_resolution(f"{name}: expected.launch_command", answer)
    entry, command = answer["entry"], answer["command"]
    if entry is not None:
        _validate_emulator(name, entry, _shared(answer))
    _validate_caveats(name, answer["caveats"])
    startable = entry is not None and entry.get("availability") == "startable"
    if command is None:
        if not answer["caveats"] and (entry is None or startable):
            fail(f"{name}: expected.launch_command without a command states why")
        return
    if not startable:
        fail(f"{name}: expected.launch_command carries a command beside a startable entry alone")
    _validate_command_body(name, command)


PACKAGE_INSTALL_FIELDS = {
    "entry",
    "command",
    "exit_status_reports_outcome",
    "package_targets",
    "licence_files",
    "licence_folder",
    "caveats",
    "resolution",
}
PACKAGE_TARGET_FIELDS = {"package", "title_id", "content_type", "destination", "install_folder", "boot_file"}
PACKAGE_DESTINATIONS = {
    "package-game-folder",
    "package-licence-folder",
    "package-elsewhere",
    "package-destination-unread",
}


def _validate_package_install(name: str, answer: Any) -> None:
    """A package-install answer: a command or why not, and what the install leaves only beside a command.

    A game's folder carries its boot file and every other destination none; a
    destination left unread says why.
    """
    _require_exact(name, answer, PACKAGE_INSTALL_FIELDS, "expected.package_install_command")
    _validate_resolution(f"{name}: expected.package_install_command", answer)
    if answer["entry"] is not None:
        _validate_emulator(name, answer["entry"])
    _validate_caveats(name, answer["caveats"])
    command = answer["command"]
    if command is None:
        if not answer["caveats"]:
            fail(f"{name}: expected.package_install_command without a command states why")
        if (
            answer["exit_status_reports_outcome"] is not None
            or answer["package_targets"]
            or answer["licence_files"]
            or answer["licence_folder"] is not None
        ):
            fail(f"{name}: expected.package_install_command states what an install leaves only beside a command")
        return
    _validate_command_body(name, command)
    if not isinstance(answer["exit_status_reports_outcome"], bool):
        fail(f"{name}: expected.package_install_command.exit_status_reports_outcome is true or false beside a command")
    if not isinstance(answer["licence_files"], list) or not all(
        isinstance(f, str) and f.startswith("/") for f in answer["licence_files"]
    ):
        fail(f"{name}: expected.package_install_command.licence_files are absolute paths")
    _validate_install_path(name, answer["licence_folder"])
    targets = answer["package_targets"]
    if not isinstance(targets, list):
        fail(f"{name}: expected.package_install_command.package_targets is a list")
    codes = {caveat["code"] for caveat in answer["caveats"]}
    for target in targets:
        _validate_package_target(name, target, codes)


def _validate_package_target(name: str, target: Any, codes: set[str]) -> None:
    """One package an install takes: its destination, its content type, and a boot file in a game's folder alone."""
    _require_exact(name, target, PACKAGE_TARGET_FIELDS, "each package target")
    if target["destination"] not in PACKAGE_DESTINATIONS:
        fail(f"{name}: a package target's destination is one of {sorted(PACKAGE_DESTINATIONS)}")
    content_type = target["content_type"]
    if content_type is not None and (isinstance(content_type, bool) or not isinstance(content_type, int)):
        fail(f"{name}: a package target's content_type is an integer or null")
    _validate_install_path(name, target["install_folder"])
    _validate_install_path(name, target["boot_file"])
    game = target["destination"] == "package-game-folder"
    if target["boot_file"] is not None and (not game or target["install_folder"] is None):
        fail(f"{name}: a boot file stands only in a game's folder")
    if target["destination"] == "package-destination-unread" and "package-header-unread" not in codes:
        fail(f"{name}: a package whose destination is unread says why")


def _validate_install_path(name: str, path: Any) -> None:
    if path is None:
        return
    _require_exact(name, path, {"frontend_path", "host_path"}, "a package install path")
    if not (isinstance(path["frontend_path"], str) and path["frontend_path"].startswith("/")):
        fail(f"{name}: a package install path's frontend_path is absolute")
    if path["host_path"] is not None and not (
        isinstance(path["host_path"], str) and path["host_path"].startswith("/")
    ):
        fail(f"{name}: a package install path's host_path is absolute or null")


EXTRA_CONTENT_FIELDS = {"entry", "loads_from_folders", "folders", "content_folder_scanned", "caveats", "resolution"}
EXTRA_CONTENT_FOLDER_FIELDS = {"path", "subfolders_scanned", "registered_before_launch", "extensions"}


def _validate_extra_content(name: str, answer: Any, query: Any) -> None:
    """An extra-content answer: a three-valued statement, the folders behind a true one, and the content's verdict.

    ``null`` is never silent — a caveat says why. Folders stand only beside a
    ``true`` statement, and the content's verdict only where the query named
    content.
    """
    _require_exact(name, answer, EXTRA_CONTENT_FIELDS, "expected.extra_content_folders")
    _validate_resolution(f"{name}: expected.extra_content_folders", answer)
    if answer["entry"] is not None:
        _validate_emulator(name, answer["entry"])
    _validate_caveats(name, answer["caveats"])
    loads = answer["loads_from_folders"]
    if loads is not None and not isinstance(loads, bool):
        fail(f"{name}: expected.extra_content_folders.loads_from_folders is true, false or null")
    if loads is None and not answer["caveats"]:
        fail(f"{name}: expected.extra_content_folders without a statement states why")
    folders = answer["folders"]
    if not isinstance(folders, list) or (folders and loads is not True):
        fail(f"{name}: expected.extra_content_folders.folders is a list, empty unless loads_from_folders is true")
    for folder in folders:
        _validate_extra_content_folder(name, folder)
    scanned = answer["content_folder_scanned"]
    if scanned is not None and not isinstance(scanned, bool):
        fail(f"{name}: expected.extra_content_folders.content_folder_scanned is true, false or null")
    if scanned is not None and "content_path" not in query:
        fail(f"{name}: expected.extra_content_folders.content_folder_scanned needs content in the query")


def _validate_extra_content_folder(name: str, folder: Any) -> None:
    """One folder scanned for extra content: an absolute path, two flags, and lowercase dotted extensions."""
    _require_exact(name, folder, EXTRA_CONTENT_FOLDER_FIELDS, "each extra content folder")
    if not (isinstance(folder["path"], str) and folder["path"].startswith("/")):
        fail(f"{name}: an extra content folder's path is absolute")
    if not isinstance(folder["subfolders_scanned"], bool):
        fail(f"{name}: an extra content folder's subfolders_scanned is true or false")
    if folder["registered_before_launch"] is not None and not isinstance(folder["registered_before_launch"], bool):
        fail(f"{name}: an extra content folder's registered_before_launch is true, false or null")
    extensions = folder["extensions"]
    if not isinstance(extensions, list) or not all(
        isinstance(e, str) and e.startswith(".") and e == e.lower() for e in extensions
    ):
        fail(f"{name}: an extra content folder's extensions are lowercase and dotted")


def _validate_save_part(name: str, part: Any) -> None:
    """One part of a pair: its memory and slot, its verdict, both groups, and what rides only one verdict."""
    _require_exact(name, part, SAVE_PART_FIELDS, "each save portability part")
    if part["memory"] not in KNOWN_SAVE_MEMORIES:
        fail(f"{name}: a part's memory must be one of {sorted(KNOWN_SAVE_MEMORIES)}")
    if part["slot"] is not None and (not isinstance(part["slot"], str) or not part["slot"]):
        fail(f"{name}: a part's slot must be null or a non-empty string")
    if part["region"] is not None and part["region"] not in KNOWN_SAVE_REGIONS:
        fail(f"{name}: a part's region must be null or one of {sorted(KNOWN_SAVE_REGIONS)}")
    if part["verdict"] not in KNOWN_PORTABILITY_VERDICTS:
        fail(f"{name}: a part's verdict must be one of {KNOWN_PORTABILITY_VERDICTS}")
    _validate_one_file_group(name, part["source_group"])
    if part["target_group"] is not None:
        _validate_one_file_group(name, part["target_group"])
    moves = part["moves"]
    if not isinstance(moves, list) or not set(moves) <= set(KNOWN_SAVE_MOVES):
        fail(f"{name}: a part's moves must be a list drawn from {KNOWN_SAVE_MOVES}")
    if moves != sorted(set(moves), key=KNOWN_SAVE_MOVES.index):
        fail(f"{name}: a part's moves name each value once, in {KNOWN_SAVE_MOVES} order")
    if bool(moves) != (part["verdict"] == "same-data"):
        fail(f"{name}: a part's moves stand exactly where its verdict is same-data")
    conversion = part["conversion"]
    if conversion is not None:
        _require_exact(name, conversion, {"rule", "length"}, "a part's conversion")
        if part["verdict"] != "convertible":
            fail(f"{name}: a conversion stands only on a convertible part")


def _validate_save_portability(name: str, answer: Any) -> None:
    """A pair: the two entries, one verdict per part, and a summary no milder than its most severe part."""
    _require_exact(name, answer, SAVE_PORTABILITY_FIELDS, "expected.save_portability")
    _validate_resolution(f"{name}: expected.save_portability", answer)
    for side in ("source", "target"):
        if answer[side] is not None:
            _validate_emulator(name, answer[side], _shared(answer))
    if answer["verdict"] not in KNOWN_PORTABILITY_VERDICTS:
        fail(f"{name}: expected.save_portability.verdict must be one of {KNOWN_PORTABILITY_VERDICTS}")
    parts = answer["parts"]
    if not isinstance(parts, list):
        fail(f"{name}: expected.save_portability.parts must be a list")
    for part in parts:
        _validate_save_part(name, part)
    _validate_caveats(name, answer["caveats"])
    severity = KNOWN_PORTABILITY_VERDICTS.index
    if any(severity(part["verdict"]) > severity(answer["verdict"]) for part in parts):
        fail(f"{name}: expected.save_portability.verdict is milder than one of its parts")
    if not parts and answer["verdict"] != "unestablished":
        fail(f"{name}: a pair with no part to judge answers unestablished")


def _validate_command_body(name: str, command: Any) -> None:
    """One command taken apart: the program by its variant, plain-string arguments, the environment, the folder."""
    _require_exact(name, command, LAUNCH_COMMAND_FIELDS, "expected.launch_command.command")
    _validate_program(name, command["program"])
    arguments = command["arguments"]
    if not isinstance(arguments, list) or not all(isinstance(argument, str) for argument in arguments):
        fail(f"{name}: the command's arguments must be a list of strings")
    for variable in command["environment"]:
        _require_exact(name, variable, {"name", "value"}, "each environment variable")
        if not (isinstance(variable["name"], str) and variable["name"]) or not isinstance(variable["value"], str):
            fail(f"{name}: an environment variable has a non-empty name and a string value")
    if command["working_folder"] is not None:
        _validate_working_folder(name, command["working_folder"])
    for injection in command["injections"]:
        _require_exact(name, injection, {"file", "outcome"}, "each injection")
        if injection["outcome"] not in KNOWN_INJECTION_OUTCOMES:
            fail(f"{name}: an injection's outcome must be one of {sorted(KNOWN_INJECTION_OUTCOMES)}")
    if command["launcher_script"] is not None:
        _validate_launcher_script(name, command["launcher_script"])
    if command["distribution_environment"] is not None:
        _validate_distribution_environment(name, command["distribution_environment"])


def _validate_distribution_environment(name: str, variables: Any) -> None:
    """What the program reads from its distribution's start: named variables, each set by a file, provided or not."""
    if not isinstance(variables, list):
        fail(f"{name}: distribution_environment is a list or null")
    for variable in variables:
        _require_exact(name, variable, DISTRIBUTION_VARIABLE_FIELDS, "each distribution_environment variable")
        if not (isinstance(variable["name"], str) and variable["name"]):
            fail(f"{name}: a distribution_environment variable has a non-empty name")
        if variable["value"] is not None and not isinstance(variable["value"], str):
            fail(f"{name}: a distribution_environment variable's value is a string or null")
        if not (isinstance(variable["set_by"], str) and variable["set_by"]):
            fail(f"{name}: a distribution_environment variable names the start file that sets it")
        if not isinstance(variable["provided"], bool):
            fail(f"{name}: a distribution_environment variable's provided is true or false")


def _validate_launcher_script(name: str, script: Any) -> None:
    """The launcher script: its path, the build it starts, its steps once each in run order, the revision read."""
    _require_exact(name, script, LAUNCHER_SCRIPT_FIELDS, "the command's launcher_script")
    if not (isinstance(script["path"], str) and script["path"]):
        fail(f"{name}: a launcher script has a path")
    pinned_at = script["pinned_at"]
    if not (isinstance(pinned_at, str) and len(pinned_at) == 40 and all(c in "0123456789abcdef" for c in pinned_at)):
        fail(f"{name}: launcher_script.pinned_at is the full revision hash the reading was made at")
    if not isinstance(script["steps"], list):
        fail(f"{name}: launcher_script.steps is a list")
    if script["variant"] not in KNOWN_EMUDECK_VARIANTS:
        fail(f"{name}: launcher_script.variant must be one of {sorted(KNOWN_EMUDECK_VARIANTS)}")
    order: list[int] = []
    for step in script["steps"]:
        _require_exact(name, step, {"code", "runs"}, "each launcher step")
        if step["code"] not in LAUNCHER_STEP_ORDER:
            fail(f"{name}: a launcher step's code must be one of {list(LAUNCHER_STEP_ORDER)}")
        if step["runs"] is not None and not isinstance(step["runs"], bool):
            fail(f"{name}: a launcher step runs true, false or null")
        order.append(LAUNCHER_STEP_ORDER.index(step["code"]))
    if order != sorted(set(order)):
        fail(f"{name}: launcher steps appear once each, in the order a script runs them")


def _validate_program(name: str, program: Any) -> None:
    """The program's four keys: the ones its variant uses stated, the others null."""
    _require_exact(name, program, PROGRAM_FIELDS, "the command's program")
    if program["variant"] not in KNOWN_PROGRAM_VARIANTS:
        fail(f"{name}: program.variant must be one of {sorted(KNOWN_PROGRAM_VARIANTS)}")
    used = {"app_id", "command"} if program["variant"] == "flatpak" else {"path"}
    for key in PROGRAM_FIELDS - {"variant"}:
        stated = isinstance(program[key], str) and bool(program[key])
        if stated != (key in used) or (key not in used and program[key] is not None):
            fail(f"{name}: a {program['variant']} program carries {sorted(used)} and null elsewhere")


def _validate_working_folder(name: str, folder: Any) -> None:
    """The folder in the frontend's spelling, the host's or null, and whether the frontend creates it."""
    _require_exact(name, folder, WORKING_FOLDER_FIELDS, "the working folder")
    if not isinstance(folder["frontend_path"], str) or not isinstance(folder["created_if_missing"], bool):
        fail(f"{name}: the working folder has a frontend_path and a created_if_missing flag")
    if folder["host_path"] is not None and not str(folder["host_path"]).startswith("/"):
        fail(f"{name}: the working folder's host_path is absolute or null")


def _validate_systems(name: str, answer: Any) -> None:
    """A systems answer: every system the installation lists, and why none when none."""
    if not isinstance(answer, dict) or set(answer) != {"systems", "caveats"}:
        fail(f"{name}: expected.systems must be {{'systems': [...], 'caveats': [...]}}")
    if not isinstance(answer["systems"], list):
        fail(f"{name}: expected.systems.systems must be a list")
    for system in answer["systems"]:
        _validate_system_pair(f"{name}: each expected.systems system", system)
    if len({_system_identity(system) for system in answer["systems"]}) != len(answer["systems"]):
        fail(f"{name}: expected.systems names a system more than once")
    _validate_caveats(name, answer["caveats"])
    unread = _no_catalogue_codes_in(answer["caveats"])
    derived = any(c["code"] == "emulator-list-derived" for c in answer["caveats"])
    if answer["systems"] and unread and not derived:
        fail(f"{name}: expected.systems states systems and {unread} without emulator-list-derived")


def _validate_roots(name: str, answer: Any) -> None:
    """A roots answer: the four roots in their fixed order, and the installation's findings."""
    _require_exact(name, answer, {"roots", "caveats"}, "expected.roots")
    roots = answer["roots"]
    if not isinstance(roots, list) or [
        entry.get("root") if isinstance(entry, dict) else None for entry in roots
    ] != ROOTS_ORDER:
        fail(f"{name}: expected.roots.roots must be one entry per root, in the order {ROOTS_ORDER}")
    for entry in roots:
        _validate_root_entry(name, entry)
    _validate_caveats(name, answer["caveats"])


def _validate_root_entry(name: str, entry: Any) -> None:
    """One root: a path with its provenance, or neither and the caveat saying why."""
    _require_exact(name, entry, ROOT_ENTRY_FIELDS, "each root")
    which = entry["root"]
    path, provenance = entry["path"], entry["provenance"]
    if path is None:
        if provenance is not None or not entry["caveats"]:
            fail(f"{name}: root {which!r} without a path carries no provenance and states why")
    else:
        if not (isinstance(path, str) and path.startswith("/")):
            fail(f"{name}: root {which!r} path must be absolute, got {path!r}")
        if provenance not in KNOWN_ROOT_PROVENANCES or entry["caveats"]:
            fail(
                f"{name}: root {which!r} with a path carries one of {sorted(KNOWN_ROOT_PROVENANCES)} "
                "and no caveats"
            )
    if entry["setting"] is not None:
        _validate_root_setting(name, which, entry["setting"])
    _validate_caveats(name, entry["caveats"])


def _validate_root_setting(name: str, which: Any, setting: Any) -> None:
    """The setting that decides a root: an absolute file and a key in it."""
    _require_exact(name, setting, ROOT_SETTING_FIELDS, f"root {which!r} setting")
    if not (isinstance(setting["file"], str) and setting["file"].startswith("/")):
        fail(f"{name}: root {which!r} setting.file must be an absolute path")
    if not (isinstance(setting["key"], str) and setting["key"]):
        fail(f"{name}: root {which!r} setting.key must be a non-empty string")


def _validate_aggregate_answer(name: str, answered: Any, question: str) -> None:
    """One labelled answer: the handle it came from, and that question's own form.

    The answer is held to the shape that question already has — the aggregate
    adds none of its own. A question whose vocabulary was widened without a
    shape to validate it by is refused here rather than checked as some other
    question's answer.
    """
    _require_exact(name, answered, AGGREGATE_ANSWER_FIELDS, "each aggregate answer")
    if question == "savefile_location":
        _validate_savefile_outcome(name, answered["answer"])
    elif question == "savestate_location":
        _validate_savestate_outcome(name, answered["answer"])
    elif question == "texture_pack_location":
        _validate_texture_outcome(name, answered["answer"])
    elif question == "emulators_for":
        _validate_catalogue(name, answered["answer"])
    else:
        fail(f"{name}: no answer shape is defined for the aggregate question {question!r}")


def _validate_aggregate(name: str, aggregate: Any, query: dict[str, Any], installations: Any) -> None:
    """The aggregate answer: every detected installation's answer, labelled, in order.

    The labels are held to ``expected.installations`` exactly — same handles,
    same order, none dropped and none added. That is the whole guarantee the
    aggregate makes: it fans out over what detection found, in detection order,
    and never picks a winner. It is also what makes the empty machine a
    truthful answer rather than a special case — no installations, no answers.
    """
    if not isinstance(aggregate, list):
        fail(f"{name}: expected.aggregate must be a list")
    for answered in aggregate:
        _validate_aggregate_answer(name, answered, query["question"])
    labels = [answered["installation"] for answered in aggregate]
    _validate_installations(name, labels)
    if labels != installations:
        fail(
            f"{name}: expected.aggregate must answer for exactly the detected installations, in "
            f"detection order — got {[label['kind'] for label in labels]}, "
            f"expected {[inst['kind'] for inst in installations]}"
        )


# Every key an expected block may carry. 'installations' is the one that is
# always there — a vector states what the machine has even when it asks
# nothing — and the rest are the optional expectations below.
_EXPECTED_KEYS = {
    "installations",
    "savefile_location",
    "aggregate",
    "catalogue",
    "systems",
    "launchable",
    "launch_command",
    "extra_content_folders",
    "package_install_command",
    "save_portability",
    "rom_location",
    "rom_locations",
    "entry_savefile_location",
    "savestate_location",
    "entry_savestate_location",
    "screenshot_location",
    "texture_pack_location",
    "entry_texture_pack_location",
    "soft_patch_candidates",
    "mod_location",
    "entry_mod_location",
    "firmware",
    "identification",
    "systems_for_platform",
    "systems_for_platforms",
    "platform_ids",
    "roots",
}
# Each optional expectation and the query that asks for it: a vector states
# both or neither, because an expectation nobody asked for and a question with
# no expectation are the same defect seen from two sides.
_EXPECTATION_PAIRINGS = (
    ("aggregate", "aggregate_query"),
    ("catalogue", "catalogue_query"),
    ("systems", "systems_query"),
    ("systems_for_platform", "platform_systems_query"),
    ("systems_for_platforms", "platform_pairs_query"),
    ("platform_ids", "platform_ids_query"),
    ("roots", "roots_query"),
    ("launchable", "launchable_query"),
    ("launch_command", "launch_command_query"),
    ("extra_content_folders", "extra_content_query"),
    ("package_install_command", "package_install_query"),
    ("save_portability", "save_portability_query"),
    ("rom_location", "rom_location_query"),
    ("rom_locations", "rom_locations_query"),
    ("savefile_location", "savefile_query"),
    ("entry_savefile_location", "entry_savefile_query"),
    ("savestate_location", "savestate_query"),
    ("screenshot_location", "screenshot_query"),
    ("entry_savestate_location", "entry_savestate_query"),
    ("texture_pack_location", "texture_query"),
    ("entry_texture_pack_location", "entry_texture_query"),
    ("mod_location", "mod_query"),
    ("entry_mod_location", "entry_mod_query"),
    ("soft_patch_candidates", "soft_patch_query"),
    ("firmware", "firmware_query"),
    ("identification", "identify_query"),
)
# The expectations that need something to have been detected. Two optional
# keys stand outside it. 'aggregate' is deliberately outside: asking every
# installation on a machine that has none is a question with a truthful empty
# answer, not a question nobody can answer, and one vector states exactly that.
# 'rom_location' is outside too, and no vector uses the latitude — nothing on
# record says whether that is meant, so it stands as it is rather than being
# tightened on a guess.
_RESOLVER_EXPECTATIONS = {
    "savefile_location",
    "savestate_location",
    "entry_savefile_location",
    "entry_savestate_location",
    "screenshot_location",
    "texture_pack_location",
    "entry_texture_pack_location",
    "soft_patch_candidates",
    "mod_location",
    "entry_mod_location",
    "catalogue",
    "systems",
    "rom_locations",
    "launchable",
    "launch_command",
    "extra_content_folders",
    "package_install_command",
    "save_portability",
    "firmware",
    "identification",
    "systems_for_platform",
    "systems_for_platforms",
    "platform_ids",
    "roots",
}


def _pairing_complaint(name: str, expectation: str, query: str) -> str:
    """How a broken pairing reads. The savefile wording is the older one, kept."""
    if expectation == "savefile_location":
        return f"{name}: a {query} and a {expectation} expectation must appear together"
    return f"{name}: {query} and {expectation} expectation must appear together"


def _validate_expected_pairings(name: str, keys: set[str], inp: dict[str, Any]) -> None:
    """Every expectation travels with the query that asks for it, and vice versa."""
    for expectation, query in _EXPECTATION_PAIRINGS:
        if (expectation in keys) != (query in inp):
            fail(_pairing_complaint(name, expectation, query))


class _BlockCheck(NamedTuple):
    """One expectation block and the check that reads it.

    The check takes the vector's name and the block, and nothing else. Where a
    validator wants more — the label it complains under when two questions
    share it, the query the answer is held against, the installations the
    aggregate fans out over — the table binds it below, so what is handed over
    is checked where it is written rather than swallowed at the call.
    """

    key: str
    validate: Callable[[str, Any], None]


def _block_checks(expected: dict[str, Any], inp: dict[str, Any]) -> tuple[_BlockCheck, ...]:
    """The dispatch table: every optional expectation, in the order they are read.

    Built per vector because two of the checks are bound to that vector's own
    input. The bindings are lazy — each runs only if its block is there, which
    is why the two queries can be read directly rather than defensively.
    """
    return (
        _BlockCheck("savefile_location", _validate_savefile_outcome),
        _BlockCheck(
            "aggregate",
            lambda name, block: _validate_aggregate(
                name, block, inp["aggregate_query"], expected["installations"]
            ),
        ),
        _BlockCheck("catalogue", _validate_catalogue),
        _BlockCheck("rom_location", _validate_rom_location),
        _BlockCheck("rom_locations", _validate_rom_locations),
        _BlockCheck("systems", _validate_systems),
        _BlockCheck("systems_for_platform", _validate_platform_systems),
        _BlockCheck(
            "systems_for_platforms",
            lambda name, block: _validate_platform_systems(name, block, "systems_for_platforms"),
        ),
        _BlockCheck("platform_ids", _validate_platform_ids),
        _BlockCheck("roots", _validate_roots),
        _BlockCheck("launchable", _validate_launchable),
        _BlockCheck("launch_command", _validate_launch_command),
        _BlockCheck("package_install_command", _validate_package_install),
        _BlockCheck(
            "extra_content_folders",
            lambda name, block: _validate_extra_content(name, block, inp["extra_content_query"]),
        ),
        _BlockCheck("save_portability", _validate_save_portability),
        _BlockCheck("savestate_location", _validate_savestate_outcome),
        _BlockCheck("screenshot_location", _validate_screenshot_outcome),
        _BlockCheck(
            "entry_savefile_location",
            lambda name, block: _validate_savefile_outcome(name, block, "entry_savefile_location"),
        ),
        _BlockCheck(
            "entry_savestate_location",
            lambda name, block: _validate_savestate_outcome(name, block, "entry_savestate_location"),
        ),
        _BlockCheck("texture_pack_location", _validate_texture_outcome),
        _BlockCheck(
            "entry_texture_pack_location",
            lambda name, block: _validate_texture_outcome(
                name, block, "entry_texture_pack_location"
            ),
        ),
        _BlockCheck("mod_location", _validate_mod_outcome),
        _BlockCheck(
            "entry_mod_location",
            lambda name, block: _validate_mod_outcome(name, block, "entry_mod_location"),
        ),
        _BlockCheck("soft_patch_candidates", _validate_soft_patch_outcome),
        _BlockCheck(
            "firmware",
            lambda name, block: _validate_firmware(
                name,
                block,
                for_content="content_path" in inp.get("firmware_query", {}),
                asked=inp.get("firmware_query", {}).get("kind") == "system",
            ),
        ),
        _BlockCheck(
            "identification",
            lambda name, block: _validate_identification(name, block, inp["identify_query"]),
        ),
    )


def _validate_expected_blocks(name: str, expected: dict[str, Any], inp: dict[str, Any]) -> None:
    """Each expectation the vector states, checked by the validator that reads it."""
    for check in _block_checks(expected, inp):
        if check.key in expected:
            check.validate(name, expected[check.key])


def _validate_expected(name: str, expected: Any, inp: dict[str, Any]) -> None:
    if not isinstance(expected, dict):
        fail(f"{name}: expected must be an object")
    keys = set(expected)
    if "installations" not in keys or not keys <= _EXPECTED_KEYS:
        fail(
            f"{name}: expected keys must be 'installations' plus optional "
            f"{sorted(_EXPECTED_KEYS - {'installations'})}"
        )
    _validate_expected_pairings(name, keys, inp)
    _validate_installations(name, expected["installations"])
    if (keys & _RESOLVER_EXPECTATIONS) and not expected["installations"]:
        fail(f"{name}: a resolver expectation needs a detected installation to answer it")
    _validate_expected_blocks(name, expected, inp)


def validate_machines_vector(vector: dict[str, Any]) -> None:
    name = vector["name"]
    if not set(vector) <= {"name", "rationale", "input", "expected"}:
        fail(f"{name}: vector keys must be name/rationale/input/expected")
    if "rationale" in vector and not isinstance(vector["rationale"], str):
        fail(f"{name}: rationale must be a string when present")
    _validate_input(name, vector.get("input"))
    _validate_expected(name, vector.get("expected"), vector.get("input", {}))


# The platform-table family (issue #785): pairs in, the projected translation
# out. Data only — no machine — so a client can run it against its reading of
# the vendored table (#784 D27). Its schema counts its own generations.
PLATFORM_TABLE_SCHEMA = 1


def _validate_pairs(name: str, pairs: Any) -> None:
    if not isinstance(pairs, list) or not pairs:
        fail(f"{name}: input.pairs must be a non-empty list")
    for pair in pairs:
        if (
            not isinstance(pair, list)
            or len(pair) not in (2, 3)
            or not all(isinstance(part, str) and part for part in pair)
        ):
            fail(f"{name}: each input pair is [source, key] or [source, key, version], all non-empty strings")


def _validate_system_pair(where: str, pair: Any) -> None:
    """A system an answer names (#784 D47): a ``{source, key}`` object, both non-empty strings."""
    if (
        not isinstance(pair, dict)
        or set(pair) != SYSTEM_PAIR_FIELDS
        or not all(isinstance(pair[part], str) and pair[part] for part in SYSTEM_PAIR_FIELDS)
    ):
        fail(f"{where} must be a {{source, key}} object of non-empty strings, got {pair!r}")


def _system_identity(system: Any) -> Any:
    """A system field as a set member: the pair as a tuple, the sentinel as itself."""
    return (system["source"], system["key"]) if isinstance(system, dict) else system


def _validate_resolution(where: str, answer: dict[str, Any], *, asked: bool = True) -> None:
    """How the system the question was asked about was resolved (#784 D44, D49, D52).

    ``resolution`` is ``null`` exactly where the question was asked about no
    system (*asked* false), which only a firmware question can be. Otherwise
    its ``status`` says how it ended: ``resolved`` names the one system the
    question answered for and the tier that named it; ``ambiguous`` and
    ``unanimous`` list two or more ``candidates`` with their catalogue status;
    ``unknown`` and ``conflict`` name neither — and the answer's own caveats
    carry the code stating the reason of every status but ``resolved``.
    ``system-unanimous`` stands only beside ``unanimous``, and never beside
    ``system-ambiguous``: one answer does not state both that the candidates
    answer alike and that they answer differently. Related systems are
    never a tier. ``translation`` is the platform table's answer for the pairs
    that went through it, in the projection, or ``null``.
    """
    resolution = answer["resolution"]
    if (resolution is None) == asked:
        fail(f"{where}.resolution is null exactly where the question named no system")
    if resolution is None:
        return
    _require_exact(where, resolution, RESOLUTION_FIELDS, "resolution")
    status, system, relation = resolution["status"], resolution["system"], resolution["relation"]
    candidates = resolution["candidates"]
    if status not in RESOLUTION_STATUS_REASONS:
        fail(f"{where}.resolution.status must be one of {sorted(RESOLUTION_STATUS_REASONS)}")
    if (status == "resolved") != (system is not None):
        fail(f"{where}.resolution names a system exactly when its status is resolved")
    if (system is None) != (relation is None):
        fail(f"{where}.resolution states a relation exactly for a resolved system")
    if system is not None:
        _validate_system_pair(f"{where}.resolution.system", system)
        if relation not in RESOLUTION_RELATIONS:
            fail(f"{where}.resolution.relation must be one of {sorted(RESOLUTION_RELATIONS)}")
    _validate_candidates(where, status, candidates)
    _validate_resolution_translation(where, resolution)
    reason = RESOLUTION_STATUS_REASONS[status]
    codes = {c["code"] for c in answer["caveats"]}
    if reason is not None and reason not in codes:
        fail(f"{where}.resolution is {status} and the answer does not state {reason}")
    if status == SHARED_STATUS and RESOLUTION_STATUS_REASONS["ambiguous"] in codes:
        fail(f"{where}.resolution is {status} and the answer also states system-ambiguous")
    if status != SHARED_STATUS and RESOLUTION_STATUS_REASONS[SHARED_STATUS] in codes:
        fail(f"{where}.resolution is {status} and the answer states system-unanimous")


def _validate_resolution_translation(where: str, resolution: dict[str, Any]) -> None:
    """What the table's translation says, the resolution says too (the type's rules, :class:`SystemResolution`).

    Only an agreed translation names candidates or a system the pairs are not
    exactly, and a table conflict is the resolution's conflict. An unknown
    resolution may carry no translation: a name read live that the
    installation does not hold names nothing here too (#784 D53).
    """
    translation = resolution["translation"]
    if translation is not None:
        validate_translation_projection(f"{where}.resolution.translation", translation)
    intersection = None if translation is None else translation["intersection_status"]
    if (resolution["candidates"] or resolution["relation"] not in (None, "exactMatch")) and intersection != "agreed":
        fail(f"{where}.resolution names candidates or a relation other than exactMatch without an agreed translation")
    if intersection == "conflict" and resolution["status"] != "conflict":
        fail(f"{where}.resolution is {resolution['status']} beside a table conflict")


def _validate_candidates(where: str, status: str, candidates: Any) -> None:
    """A resolution's candidates: two or more systems with their status, exactly where it is ambiguous or unanimous."""
    if not isinstance(candidates, list) or (status in CANDIDATE_STATUSES) != (len(candidates) >= 2) or (
        candidates and status not in CANDIDATE_STATUSES
    ):
        fail(
            f"{where}.resolution.candidates lists two or more systems, exactly where the status is ambiguous or "
            "unanimous"
        )
    for candidate in candidates:
        _require_exact(where, candidate, {"system", "status"}, "each resolution candidate")
        _validate_system_pair(f"{where}.resolution.candidates[].system", candidate["system"])
        if candidate["status"] not in KNOWN_PLATFORM_STATUSES:
            fail(f"{where}.resolution.candidates[].status must be one of {sorted(KNOWN_PLATFORM_STATUSES)}")
    if len({(c["system"]["source"], c["system"]["key"]) for c in candidates}) != len(candidates):
        fail(f"{where}.resolution.candidates names each system once")


def _validate_system_argument(where: str, system: Any) -> None:
    """A question's system (#784 D10, D49): a bare name, one pair, or a non-empty list of pairs.

    A pair is ``[source, key]`` or ``[source, key, version]``, every part a
    non-empty string, as the platform questions take them.
    """
    def is_pair(value: Any) -> bool:
        return isinstance(value, list) and len(value) in (2, 3) and all(isinstance(p, str) and p for p in value)

    named = isinstance(system, str) and bool(system)
    listed = isinstance(system, list) and bool(system) and all(is_pair(pair) for pair in system)
    if not (named or is_pair(system) or listed):
        fail(f"{where} must be a non-empty name, a [source, key(, version)] pair or a non-empty list of pairs")


def validate_platform_table_vector(vector: dict[str, Any]) -> None:
    name = vector["name"]
    if not set(vector) <= {"name", "rationale", "input", "expected"} or not {"input", "expected"} <= set(vector):
        fail(f"{name}: vector keys must be name/rationale/input/expected")
    if "rationale" in vector and not isinstance(vector["rationale"], str):
        fail(f"{name}: rationale must be a string when present")
    inp = vector["input"]
    if not isinstance(inp, dict) or set(inp) != {"pairs"}:
        fail(f"{name}: input must carry exactly 'pairs'")
    _validate_pairs(name, inp["pairs"])
    validate_translation_projection(f"{name}: expected", vector["expected"])
    asked = [[pair[0], pair[1].strip(), pair[2] if len(pair) == 3 else None] for pair in inp["pairs"]]
    echoed = [[p["source"], p["key"], p["version"]] for p in vector["expected"]["pairs"]]
    if asked != echoed:
        fail(f"{name}: expected.pairs must echo the asked pairs in order")


FAMILIES = {
    "machines": ("machines", validate_machines_vector, SCHEMA),
    "platform-table": ("platform-table", validate_platform_table_vector, PLATFORM_TABLE_SCHEMA),
}


def validate_file(
    path: Path, family_name: str, validate_vector, seen_inputs: dict[str, str], schema: int = SCHEMA
) -> int:
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        fail(f"not valid JSON: {exc}")
    for key in ("family", "schema", "spec", "description", "vectors"):
        if key not in data:
            fail(f"missing top-level key {key!r}")
    if data["family"] != family_name:
        fail(f"family must be {family_name!r}, got {data['family']!r}")
    if data["schema"] != schema:
        fail(f"schema must be {schema}, got {data['schema']!r}")
    names: set[str] = set()
    for idx, vector in enumerate(data["vectors"]):
        name = vector.get("name")
        if not isinstance(name, str) or not name:
            fail(f"vector #{idx}: missing or empty name")
        if name in names:
            fail(f"vector #{idx}: duplicate name {name!r}")
        names.add(name)
        validate_vector(vector)
        # Canonical inputs are unique across the whole family — a duplicate
        # would let one guarantee silently shadow another (REVIEW M5).
        canonical = json.dumps(vector["input"], sort_keys=True)
        if canonical in seen_inputs:
            fail(f"vector {name!r}: duplicate canonical input (already used by {seen_inputs[canonical]!r})")
        seen_inputs[canonical] = name
    return len(data["vectors"])


def main() -> None:
    total = 0
    file_count = 0
    for directory, (family_name, validate_vector, schema) in sorted(FAMILIES.items()):
        files = sorted((REPO_ROOT / "vectors" / directory).glob("*.json"))
        if not files:
            print(f"no vector files found under vectors/{directory}/")
            raise SystemExit(1)
        seen_inputs: dict[str, str] = {}
        for path in files:
            try:
                total += validate_file(path, family_name, validate_vector, seen_inputs, schema)
            except VectorError as exc:
                print(f"{path.relative_to(REPO_ROOT)}: {exc}")
                raise SystemExit(1) from None
            file_count += 1
    print(f"OK: {total} vectors across {file_count} files")


if __name__ == "__main__":
    main()
