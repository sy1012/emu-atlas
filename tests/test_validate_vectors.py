"""Tests for scripts/validate_vectors.py — the gate the corpus is held to.

The validator is what stands between a hand-edited vector and a corpus that
lies: it refuses a vector whose expected block could not come out of any
machine, and it is the only check a port author can run without the reference
implementation. It had no tests of its own, which meant every rule in it was a
rule nobody had ever seen fire.

So each rule gets one deliberately invalid vector, in a table, asserted to raise
with the message that names the rule. Two things make the table honest rather
than decorative:

- **the base shapes are validated clean first** (:class:`TestTheBaseShapesAreValid`)
  — a case built on an already-invalid base would pass for the wrong reason, and
  every case here is one mutation away from a base;
- **the message is asserted**, not just the exception type. A rule that fires
  for the wrong reason is a rule that will fire on a good vector one day — and
  the sweep found one rule that could never fire at all, which is now deleted
  rather than left as belt-and-braces nobody could reach.

``tests/test_machine_vectors.py`` keeps its own grammar cases: those read as
documentation of the contradictions a vector can state, and they run through the
runner's file where a port author meets them. The sweep lives here.
"""

from __future__ import annotations

import importlib
import json
import pkgutil
import re
from pathlib import Path
from typing import Any

import pytest

import atlas
from atlas import installations
from atlas.contract import resolution_contract, system_contract
from atlas.platforms import LIFTED_CODES, SYSTEM_TIERS, UNKNOWN_PAIR_CODES, SystemResolution
from scripts import validate_vectors
from scripts.validate_vectors import VectorError, validate_machines_vector
from scripts.validate_vectors import (
    _validate_emulator,  # pyright: ignore[reportPrivateUsage] - the one entry's rules, without a whole vector
    _validate_input_queries,  # pyright: ignore[reportPrivateUsage] - the query rules, without an expectation
)

# A vector is plain JSON on the way in — the validator's whole job is to decide
# whether this shape is one the corpus may carry, so nothing here is narrower.
Vector = dict[str, Any]

HOME = "/home/deck"
ROM = "/mnt/sd/retrodeck/roms/gb/Game.gb"
SAVES = "/mnt/sd/retrodeck/saves"
BIOS = "/mnt/sd/retrodeck/bios"
CORE_SO = "mgba_libretro.so"
SYSTEM = "gb"


def _pair(key: str = SYSTEM, source: str = "esde") -> dict[str, str]:
    """A system as an answer names it (#784 D47)."""
    return {"source": source, "key": key}


def _resolution(key: str = SYSTEM) -> dict[str, Any]:
    """The resolution of a bare name read live: the system as asked, exact (#784 D49)."""
    return {"status": "resolved", "system": _pair(key), "relation": "exactMatch", "candidates": [], "translation": None}


# Where a supplied_by statement's shipped file lies on this host: inside the
# Flatpak deploy, which is what makes it an absolute host path rather than the
# distribution's own /app spelling.
DEPLOY_EXTRAS = (
    "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/retrodeck"
    "/components/retroarch/rd_extras"
)

INSTALLATION = {
    "kind": "retrodeck",
    "label": "RetroDECK",
    "kinds": ["retrodeck"],
    "root": "/mnt/sd/retrodeck",
    "health": [],
}
FINDING = {"code": "root-missing", "data": {"path": "/mnt/sd/retrodeck"}}


def _vector(expected=None, *, installed=False, **input_keys) -> Vector:
    """A shape-valid vector: a machine, and whatever question the case asks.

    The validator never runs the resolver, so an input only has to be a
    well-formed machine — the expected block is not required to be what that
    machine would actually answer. That is what keeps every case below one
    mutation wide.
    """
    detected = [dict(INSTALLATION)] if installed else []
    return {
        "name": "synthetic",
        "input": {"home": HOME, "files": {f"{HOME}/marker": ""}, **input_keys},
        "expected": {"installations": detected, **(expected or {})},
    }


def _file_set(**overrides) -> Vector:
    return {"state": "unknown", "files": [], "complete": False, "groups": [], **overrides}


def _group(**overrides) -> Vector:
    return {
        "dir": SAVES,
        "files": ["a.srm"],
        "granularity": "per-game-file",
        "role": "battery",
        "unit": None,
        "slots": [],
        **overrides,
    }


def _placement(**overrides) -> Vector:
    return {
        "dir": SAVES,
        "root_kind": "savefile_directory",
        "needs": [],
        "fallback_dir": None,
        "physical_dir": None,
        "file_set": _file_set(),
        "granularity": None,
        "caveats": [],
        "redirects": None,
        **overrides,
    }


def _redirect(**overrides) -> Vector:
    return {"via": "flag", "name": "--mlc", "argument": "<dir>", "moves": ["saves", "firmware"], **overrides}


def _granularity(**overrides) -> Vector:
    return {
        "value": "shared-card",
        "mode": "on",
        "readings": [{"key": "opt", "value": "on", "options_file": "/opts.cfg"}],
        "alternatives": [
            {"mode": "off", "options": {"opt": "off"}, "values": ["per-game-file"], "caveats": []}
        ],
        **overrides,
    }


def _identity(**overrides) -> Vector:
    return {"md5": "0" * 32, "sha1": "1" * 40, "size": 256, "kind": "file", **overrides}


def _unclaimed(**overrides) -> Vector:
    """One unclaimed entry, unidentified — the shape every field-level case starts from."""
    return {
        "path": f"{BIOS}/x.bin",
        "identity": None,
        "known_as": [],
        "description": None,
        "console": None,
        "concerns": [],
        **overrides,
    }


def _named(**overrides) -> Vector:
    """One unclaimed entry the libretro table identified — identity, name and description."""
    return _unclaimed(
        **{
            "identity": _identity(),
            "known_as": ["gb_bios.bin"],
            "description": "gb_bios.bin",
            **overrides,
        }
    )


def _supplied(**overrides) -> Vector:
    return {
        "distribution": "retrodeck",
        "label": "RetroDECK",
        "source": f"{DEPLOY_EXTRAS}/dolphin-emu/Sys/codehandler.bin",
        "card_version": "1",
        **overrides,
    }


def _requirement(**overrides) -> Vector:
    return {
        "core_so": CORE_SO,
        "system": _pair(),
        "system_source": "systemname",
        "need": "required",
        "file_name": "gb_bios.bin",
        "path": f"{BIOS}/gb_bios.bin",
        "declared": "gb_bios.bin",
        "declared_kind": "file",
        "identity": None,
        "found": "missing",
        "present": False,
        "checked": None,
        "satisfied": False,
        "supplied_by": None,
        **overrides,
    }


def _core(**overrides) -> Vector:
    return {
        "core_so": CORE_SO,
        "emulator": overrides.get("core_so", CORE_SO),
        "declared_index": None,
        "label": None,
        "declaration": "read",
        "locating": "unestablished",
        "requirements_met": False,
        "system_firmware": None,
        "system_firmware_met": None,
        "requirements": [_requirement()],
        "refused": [],
        "caveats": [],
        **overrides,
    }


def _gba_requirement(**overrides) -> Vector:
    """The second system's image, beside the Game Boy one ``_requirement`` builds."""
    return _requirement(
        system=_pair("gba"),
        file_name="gba_bios.bin",
        path=f"{BIOS}/gba_bios.bin",
        declared="gba_bios.bin",
        **overrides,
    )


def _search_absence_core(**overrides) -> Vector:
    """DuckStation's card where its search ran to the end and kept nothing.

    No requirement, and the system its card searched for stated all the same,
    with the world-knowledge mark beside the caveat that names the directory.
    """
    return _core(
        core_so=None,
        emulator="DUCKSTATION",
        label="DuckStation (Legacy) (Standalone)",
        declaration="packaged",
        requirements=[],
        system_firmware="cannot-run-without-firmware",
        caveats=[
            {"code": "firmware-packaged-declaration", "data": {}},
            {"code": "firmware-path-names-no-file", "data": {}},
            {"code": "system-firmware-world-knowledge", "data": {"source": "esde", "key": "psx", "evidence": "verified"}},
        ],
        **overrides,
    )


def _two_system_core(**overrides) -> Vector:
    """A core declaring for two systems, in the state whose need is asked per system.

    The shape the validator cannot recompute in full: which of the two systems
    the packaged table named is not serialized, so the system term is dropped
    and only what the declaration decides is still held.
    """
    return _core(
        **{
            "system_firmware": "cannot-run-without-firmware",
            "requirements": [
                _requirement(system_source="override", need="optional"),
                _gba_requirement(need="optional"),
            ],
            **overrides,
        }
    )


def _firmware(**overrides) -> Vector:
    return {
        "root": BIOS,
        "hash_checked": False,
        "cores": [_core()],
        "unclaimed": [],
        "caveats": [],
        "resolution": None,
        **overrides,
    }


def _emulator(**overrides) -> Vector:
    return {
        "system": _pair(),
        "label": "mGBA",
        "kind": "libretro",
        "core_so": CORE_SO,
        "emulator": overrides.get("core_so", CORE_SO),
        "declared_index": 0,
        "selection": None,
        "availability": "unestablished",
        "launcher": None,
        "core_path": None,
        "caveats": [{"code": "launch-resolution-unsupported", "data": {}}],
        **overrides,
    }


def _identification(**overrides) -> Vector:
    return {
        "identity": None,
        "known_as": [],
        "requirements": [],
        "caveats": [{"code": "firmware-content-unidentified", "data": {}}],
        **overrides,
    }


# --- the base shapes, one per question the corpus can ask ---------------------


def _base_plain() -> Vector:
    return _vector()


def _base_placement(**overrides) -> Vector:
    return _vector(
        {"savefile_location": _placement(**overrides)}, installed=True, savefile_query={"content_path": ROM}
    )


def _base_firmware(**overrides) -> Vector:
    return _vector(
        {"firmware": _firmware(**overrides)},
        installed=True,
        firmware_query={"kind": "core", "core_so": CORE_SO},
    )


def _base_identification(**overrides) -> Vector:
    return _vector(
        {"identification": _identification(**overrides)},
        installed=True,
        identify_query={"md5": "0" * 32},
    )


def _base_catalogue(**overrides) -> Vector:
    block = {"entries": [_emulator()], "caveats": [], "resolution": _resolution(), **overrides}
    return _vector({"catalogue": block}, installed=True, catalogue_query={"system": SYSTEM})


def _installer_entry(**overrides) -> Vector:
    return _emulator(**{"label": "RPCS3", "kind": "standalone", "core_so": None, "emulator": "RPCS3", **overrides})


def _base_launchable(**overrides) -> Vector:
    block = {
        "verdict": "needs-installation",
        "extension": ".pkg",
        "accepted": [".iso"],
        "entry": None,
        "alternatives": [],
        "installers": [
            {"emulator": "RPCS3", "entry": _installer_entry()},
            {"emulator": "AZAHARPLUS", "entry": None},
        ],
        "boots": None,
        "opens": None,
        "caveats": [],
        "resolution": _resolution(),
        **overrides,
    }
    return _vector({"launchable": block}, installed=True, launchable_query={"system": SYSTEM, "content_path": ROM})


BOOT_FILE = "/roms/ps3/Game.ps3/PS3_GAME/USRDIR/EBOOT.BIN"


def _launchable_boot(**overrides) -> Vector:
    """A launchable verdict about an entry, the one place a boot may stand."""
    return _base_launchable(verdict="launchable", entry=_installer_entry(), installers=None, **overrides)


OPENED = {"path": "/roms/ps3/Game (Track 1).bin", "how": "named", "by": "/roms/ps3/Game.cue", "present": True}


def _base_systems(**overrides) -> Vector:
    block = {"systems": [_pair()], "caveats": [], **overrides}
    return _vector({"systems": block}, installed=True, systems_query={})


def _rom_placement(**overrides) -> Vector:
    return {
        "dir": f"{HOME}/roms/{SYSTEM}",
        "physical_dir": None,
        "extensions": [".gb"],
        "caveats": [],
        "resolution": _resolution(),
        **overrides,
    }


def _base_rom_locations(**overrides) -> Vector:
    block = {"placements": [{"system": _pair(), "placement": _rom_placement()}], "caveats": [], **overrides}
    return _vector({"rom_locations": block}, installed=True, rom_locations_query={})


def _projection(status: str = "known", **overrides) -> dict[str, Any]:
    from scripts.validate_vectors import PLATFORM_SOURCES

    found = {"esde": [{"key": "cps1", "relation": "exactMatch"}], "screenscraper": [{"key": "6", "relation": "exactMatch"}]}
    sources = [
        {"source": source, "status": "keys" if source in found else "none", "keys": found.get(source, [])}
        for source in PLATFORM_SOURCES
    ]
    known = status == "known"
    return {
        "table_version": 1,
        "pairs": [{"source": "screenscraper", "key": "6", "version": None, "status": status, "sources": sources if known else []}],
        "intersection_status": "agreed" if known else "unknown",
        "intersection": sources if known else [],
        "conflict": [],
        "caveats": [],
        **overrides,
    }


def _with_exact_tag(tag: str) -> dict[str, Any]:
    """The base projection with *tag* an exact ES-DE platform key of the intersection."""
    projection = _projection()
    for entry in projection["intersection"]:
        if entry["source"] == "esde-platform":
            entry.update(status="keys", keys=[{"key": tag, "relation": "exactMatch"}])
    return projection


MATCHES_CPS1 = [{"system": _pair("cps1"), "status": "declared", "platforms": ["arcade"], "tags_source": "catalogue"}]


def _base_platform_systems(**overrides) -> Vector:
    block = {
        "translation": _projection(),
        "matches": MATCHES_CPS1,
        "caveats": [],
        **overrides,
    }
    return _vector(
        {"systems_for_platform": block},
        installed=True,
        platform_systems_query={"vocabulary": "screenscraper", "value": "6"},
    )


def _base_platform_ids(**overrides) -> Vector:
    block = {
        "system": _pair("cps1"),
        "status": "declared",
        "tags_source": "catalogue",
        "platforms": ["arcade"],
        "translation": _projection(),
        "caveats": [],
        "resolution": _resolution("cps1"),
        **overrides,
    }
    return _vector({"platform_ids": block}, installed=True, platform_ids_query={"system": "cps1"})


def _texture(**overrides) -> Vector:
    return {
        "dir": f"{HOME}/bios/dc/textures",
        "needs": [],
        "physical_dir": None,
        "enabled": None,
        "keying": None,
        "caveats": [],
        **overrides,
    }


def _save_id_caveat(**data) -> Vector:
    """A caveat stating a ``save_id`` fill and its spelling, the pair a hole needs."""
    return {
        "code": "filenames-content-conditional",
        "data": {"files": ["<save_id>.bin"], "save_id": "the serial", "save_id_spelling": "path-segment",
                 **data},
    }


def _membership_caveat(**data) -> Vector:
    """A GCI folder's member rule beside its ``save_id`` hole; a key given as ``None`` is left out."""
    stated = {
        "token": "DOLPHIN",
        "dir": f"{HOME}/GC/USA/Card A",
        "pattern": "*.gci",
        "offset": "0",
        "length": "4",
        "save_id": "the disc's game code",
        "save_id_spelling": "game-code",
        "limits": ["other-games-loaded", "maker-code-not-compared"],
        "citation": "GCMemcardDirectory.cpp:209 at dolphin 2609",
        **data,
    }
    return {
        "code": "file-membership-by-header",
        "data": {key: value for key, value in stated.items() if value is not None},
    }


def _base_texture(**overrides) -> Vector:
    return _vector(
        {"texture_pack_location": _texture(**overrides)},
        installed=True,
        texture_query={"core_so": CORE_SO},
    )


def _base_entry_texture(outcome=None) -> Vector:
    return _vector(
        {"entry_texture_pack_location": outcome if outcome is not None else _texture()},
        installed=True,
        entry_texture_query={"system": SYSTEM},
    )


def _mod_tree(**overrides) -> Vector:
    return {
        "role": None,
        "dir": f"{HOME}/bios/fbneo/patched",
        "physical_dir": None,
        "keying": None,
        **overrides,
    }


def _mods(**overrides) -> Vector:
    return {"trees": [_mod_tree()], "needs": [], "enabled": None, "caveats": [], **overrides}


def _base_mods(**overrides) -> Vector:
    return _vector(
        {"mod_location": _mods(**overrides)}, installed=True, mod_query={"core_so": CORE_SO}
    )


def _base_entry_mods(outcome=None) -> Vector:
    return _vector(
        {"entry_mod_location": outcome if outcome is not None else _mods()},
        installed=True,
        entry_mod_query={"system": SYSTEM},
    )


CONTENT = f"{HOME}/roms/nes/Game.nes"
PATCH_STEM = f"{HOME}/roms/nes/Game"


def _candidate(fmt: str, **overrides) -> Vector:
    return {
        "format": fmt,
        "path": f"{PATCH_STEM}.{fmt}",
        "continuations": [f"{PATCH_STEM}.{fmt}{index}" for index in range(1, 10)],
        "attempted": None,
        **overrides,
    }


def _soft_patch(**overrides) -> Vector:
    return {
        "candidates": [_candidate(fmt) for fmt in ("ips", "bps", "ups", "xdelta")],
        "applies": None,
        "caveats": [],
        **overrides,
    }


def _base_soft_patch(**overrides) -> Vector:
    return _vector(
        {"soft_patch_candidates": _soft_patch(**overrides)},
        installed=True,
        soft_patch_query={"content_path": CONTENT},
    )


def _base_entry(outcome=None) -> Vector:
    return _vector(
        {"entry_savefile_location": outcome if outcome is not None else _placement()},
        installed=True,
        entry_savefile_query={"system": SYSTEM},
    )


def _base_aggregate(answers=None) -> Vector:
    aggregate = (
        answers
        if answers is not None
        else [{"installation": dict(INSTALLATION), "answer": _placement()}]
    )
    return _vector(
        {"aggregate": aggregate},
        installed=True,
        aggregate_query={"question": "savefile_location"},
    )


def _base_platform_systems_by_tag() -> Vector:
    """A declared system the translation does not name, matched through an exact platform tag."""
    return _base_platform_systems(
        translation=_with_exact_tag("cps1"),
        matches=[{"system": _pair("cps1-hack"), "status": "declared", "platforms": ["cps1"], "tags_source": "catalogue"}],
    )


def _base_platform_systems_source_unknown() -> Vector:
    """A pair in a source the table does not include: unknown, stated with platform-source-unknown (#784 D31)."""
    return _unknown_pair("mobygames", "1", "platform-source-unknown", sources=validate_vectors.PLATFORM_SOURCES)


BASES = {
    "plain": _base_plain,
    "placement": _base_placement,
    "firmware": _base_firmware,
    "identification": _base_identification,
    "catalogue": _base_catalogue,
    "launchable": _base_launchable,
    "systems": _base_systems,
    "rom_locations": _base_rom_locations,
    "platform_systems": _base_platform_systems,
    "platform_systems_by_tag": _base_platform_systems_by_tag,
    "platform_systems_source_unknown": _base_platform_systems_source_unknown,
    "platform_ids": _base_platform_ids,
    "entry": _base_entry,
    "texture": _base_texture,
    "entry_texture": _base_entry_texture,
    "mods": _base_mods,
    "entry_mods": _base_entry_mods,
    "soft_patch": _base_soft_patch,
    "aggregate": _base_aggregate,
}


class TestTheBaseShapesAreValid:
    """Every case below is a base plus one mutation — so the bases must pass.

    Without this, a base that quietly stopped validating would turn the whole
    table green for the wrong reason: each case would still raise, just never
    for the rule it names.
    """

    @pytest.mark.parametrize("shape", sorted(BASES))
    def test_the_base_validates(self, shape):
        validate_machines_vector(BASES[shape]())


def case(vector: Vector, message: str, *, id: str) -> object:
    """One deliberately invalid vector and the rule it must trip.

    The parameter is called ``id`` because that is what it becomes — pytest's
    test id, which is how a failure names itself in the run output.
    """
    return pytest.param(vector, message, id=id)


def _with(vector: Vector, **input_keys) -> Vector:
    vector["input"].update(input_keys)
    return vector


VECTOR_SHAPE_CASES = [
    case(
        {**_vector(), "stray": 1},
        "vector keys must be name/rationale/input/expected",
        id="vector-stray-key",
    ),
    case({**_vector(), "rationale": 7}, "rationale must be a string", id="vector-rationale-type"),
    case({"name": "synthetic", "input": [], "expected": {}}, "input must be an object", id="input-not-object"),
    case({"name": "synthetic", "input": {"files": {}}, "expected": {}}, "input keys must be", id="input-missing-home"),
    case(_with(_vector(), stray_key="x"), "input keys must be", id="input-stray-key"),
    case({"name": "s", "input": {"home": "", "files": {}}, "expected": {"installations": []}},
         "input.home must be a non-empty string", id="input-home-empty"),
    case({"name": "s", "input": {"home": HOME, "files": []}, "expected": {"installations": []}},
         "input.files must be an object", id="input-files-not-object"),
    case({"name": "s", "input": {"home": HOME, "files": {}}, "expected": []},
         "expected must be an object", id="expected-not-object"),
    case({"name": "s", "input": {"home": HOME, "files": {}}, "expected": {}},
         "expected keys must be", id="expected-missing-installations"),
    case(_vector({"stray": {}}), "expected keys must be", id="expected-stray-key"),
]

INPUT_FILE_CASES = [
    case({"name": "s", "input": {"home": HOME, "files": {"/a": 7}}, "expected": {"installations": []}},
         "must be string content or an object spec", id="file-spec-type"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"status": "nope"}}},
          "expected": {"installations": []}}, "status spec must be", id="file-status-unknown"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"status": "unreadable", "md5": "x"}}},
          "expected": {"installations": []}}, "status spec must be", id="file-status-stray-key"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"status": "unreadable", "size": -1}}},
          "expected": {"installations": []}}, "size must be a non-negative integer", id="file-status-size"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {}}}, "expected": {"installations": []}},
         "blob spec keys must be", id="blob-empty"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"nope": 1}}}, "expected": {"installations": []}},
         "blob spec keys must be", id="blob-stray-key"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"md5": ""}}}, "expected": {"installations": []}},
         "md5 must be a non-empty string", id="blob-md5-empty"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"size": -1}}}, "expected": {"installations": []}},
         "size must be a non-negative integer", id="blob-size-negative"),
    # A scoped digest — the first N bytes, which an emulator reading a
    # fixed-length image hashes. One spelling per state, and never a second
    # name for a digest the file's own size already answers.
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"md5:0": "x"}}},
          "expected": {"installations": []}}, "blob spec keys must be", id="blob-scope-zero"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"md5:0524288": "x"}}},
          "expected": {"installations": []}}, "blob spec keys must be", id="blob-scope-leading-zero"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"sha256:512": "x"}}},
          "expected": {"installations": []}}, "blob spec keys must be", id="blob-scope-algorithm"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"md5:524288": ""}}},
          "expected": {"installations": []}}, "must be a non-empty string", id="blob-scope-empty"),
    case({"name": "s", "input": {"home": HOME, "files": {"/a": {"md5:524288": "x", "size": 8}}},
          "expected": {"installations": []}}, "the bare algorithm states it", id="blob-scope-inside-the-file"),
    # Reachable only through the Python API — JSON object keys are strings by
    # construction. The rule earns its place anyway: the validator is importable,
    # and a generator building vectors in memory is exactly what would hit it.
    case({"name": "s", "input": {"home": HOME, "files": {7: ""}}, "expected": {"installations": []}},
         "input.files keys must be strings", id="file-key-not-a-string"),
]

INPUT_PATH_CASES = [
    case(_with(_vector(), dirs="/saves"), "input.dirs must be a list", id="dirs-not-list"),
    case(_with(_vector(), dirs=[""]), "input.dirs must be a list", id="dirs-empty-string"),
    case(_with(_vector(), unlistable=[7]), "input.unlistable must be a list", id="unlistable-type"),
    case(_with(_vector(), inaccessible=["/a"], unlistable=["/a"]),
         "are in both input.inaccessible and input.unlistable", id="both-unreadable-lists"),
    case(_with(_vector(), symlinks=["/a"]), "input.symlinks must be an object", id="symlinks-not-object"),
    case(_with(_vector(), symlinks={"/a": 7}), "input.symlinks must be an object", id="symlinks-target-type"),
]

A_BLOB = {"md5": "77" * 16, "size": 4194304}
A_ROMVER = "0200EC20040614"

INPUT_PS2_BIOS_HEADER_CASES = [
    case(_with(_vector(), ps2_bios_headers=[]), "input.ps2_bios_headers must be an object", id="headers-not-object"),
    case(_with(_vector(), ps2_bios_headers={"/a": "not-a-bios"}), "must name a declared file",
         id="header-on-undeclared-file"),
    case(_with(_vector(), files={"/a": {"status": "unreadable", "size": 4}}, ps2_bios_headers={"/a": "not-a-bios"}),
         "sits on an unreadable file", id="header-on-unreadable-file"),
    case(_with(_vector(), files={"/a": A_BLOB}, ps2_bios_headers={"/a": "corrupt"}), "state must be one of",
         id="header-state-unknown"),
    case(_with(_vector(), files={"/a": A_BLOB}, ps2_bios_headers={"/a": {"romver": A_ROMVER}}),
         "must be a state or an object with exactly", id="header-missing-serial"),
    case(_with(_vector(), files={"/a": A_BLOB}, ps2_bios_headers={"/a": {"romver": 14, "serial": ""}}),
         "romver and serial must be strings", id="header-field-type"),
    case(_with(_vector(), files={"/a": A_BLOB}, ps2_bios_headers={"/a": {"romver": "0200E", "serial": ""}}),
         "romver must be 14 characters", id="header-romver-length"),
    case(_with(_vector(), files={"/a": A_BLOB}, ps2_bios_headers={"/a": {"romver": A_ROMVER, "serial": "x" * 16}}),
         "serial must be at most 15 characters", id="header-serial-length"),
    case(_with(_vector(), files={"/a": A_BLOB}, ps2_bios_headers={"/a": {"romver": A_ROMVER[:-1] + "€", "serial": ""}}),
         "romver must be one byte per character (latin-1)", id="header-romver-not-latin1"),
    case(_with(_vector(), files={"/a": A_BLOB}, ps2_bios_headers={"/a": {"romver": A_ROMVER, "serial": "SCPH-€"}}),
         "serial must be one byte per character (latin-1)", id="header-serial-not-latin1"),
    case(_with(_vector(), files={"/a": A_BLOB}, ps2_bios_headers={"/a": {"romver": A_ROMVER, "serial": "SCPH\x00"}}),
         "serial must carry no NUL", id="header-serial-nul"),
]

A_PS3_FILE = "/roms/ps3/Game.ps3/PARAM.SFO"
A_PS3_FILES = {A_PS3_FILE: A_BLOB}

# What RPCS3's boot reads of a file (#618): the leading bytes, an image header
# or null, and a category only beside the PARAM.SFO magic.
INPUT_PS3_FILE_CASES = [
    case(_with(_vector(), ps3_files=[]), "input.ps3_files must be an object", id="ps3-files-not-object"),
    case(_with(_vector(), ps3_files={A_PS3_FILE: {"magic": ".SFB"}}), "must name a declared file",
         id="ps3-file-on-undeclared-file"),
    case(_with(_vector(), files={A_PS3_FILE: {"status": "unreadable"}}, ps3_files={A_PS3_FILE: {"magic": ".SFB"}}),
         "sits on an unreadable file", id="ps3-file-on-unreadable-file"),
    case(_with(_vector(), files=A_PS3_FILES, ps3_files={A_PS3_FILE: {"category": "HG"}}),
         "must be an object with magic", id="ps3-file-without-magic"),
    case(_with(_vector(), files=A_PS3_FILES, ps3_files={A_PS3_FILE: {"magic": "SCE\x00\x00"}}),
         "magic must be at most four one-byte characters", id="ps3-file-magic-too-long"),
    case(_with(_vector(), files=A_PS3_FILES, ps3_files={A_PS3_FILE: {"magic": "RPCS", "savestate": 1}}),
         "savestate must be true or false", id="ps3-file-savestate-not-bool"),
    case(_with(_vector(), files=A_PS3_FILES, ps3_files={A_PS3_FILE: {"magic": ".SFB", "savestate": True}}),
         "states a savestate only beside the magic", id="ps3-file-savestate-beside-another-magic"),
    case(_with(_vector(), files=A_PS3_FILES, ps3_files={A_PS3_FILE: {"magic": ".SFB", "category": "HG"}}),
         "states a category only beside the PARAM.SFO magic", id="ps3-file-category-beside-another-magic"),
    case(_with(_vector(), files=A_PS3_FILES, ps3_files={A_PS3_FILE: {"magic": "\x00PSF", "category": "XX"}}),
         "states a category only beside the PARAM.SFO magic", id="ps3-file-category-the-loader-drops"),
    case(_with(_vector(), files=A_PS3_FILES, ps3_files={A_PS3_FILE: {"magic": "", "iso": {"regions": 1}}}),
         "iso must be null or an object with regions and watermark", id="ps3-file-iso-shape"),
    case(_with(_vector(), files=A_PS3_FILES, ps3_files={A_PS3_FILE: {"magic": "", "iso": {"regions": True, "watermark": None}}}),
         "iso regions must be the u32", id="ps3-file-iso-regions"),
    case(_with(_vector(), files=A_PS3_FILES, ps3_files={A_PS3_FILE: {"magic": "", "iso": {"regions": 2, "watermark": "maybe"}}}),
         "iso watermark must be null or one of", id="ps3-file-iso-watermark"),
    case(_with(_vector(), files=A_PS3_FILES,
               ps3_files={A_PS3_FILE: {"magic": "", "iso": {"regions": 2, "watermark": None, "blocks": "maybe"}}}),
         "iso blocks must be null or one of", id="ps3-file-iso-blocks"),
]

A_DOLPHIN_DISC = "/roms/gc/Game.rvz"
A_DOLPHIN_DISCS = {A_DOLPHIN_DISC: A_BLOB}
A_DOLPHIN_FACTS = {"container": "rvz", "platform": "gc", "game_id": "GALE01", "revision": 0, "region_code": None,
                   "title_id": None}

# What Dolphin reads of a disc image: every fact stated, in its own shape, or "not-a-disc".
INPUT_DOLPHIN_DISC_CASES = [
    case(_with(_vector(), dolphin_discs=[]), "input.dolphin_discs must be an object", id="dolphin-discs-not-object"),
    case(_with(_vector(), dolphin_discs={A_DOLPHIN_DISC: "not-a-disc"}), "must name a declared file",
         id="dolphin-disc-on-undeclared-file"),
    case(_with(_vector(), files={A_DOLPHIN_DISC: {"status": "unreadable"}}, dolphin_discs={A_DOLPHIN_DISC: "not-a-disc"}),
         "sits on an unreadable file", id="dolphin-disc-on-unreadable-file"),
    case(_with(_vector(), files=A_DOLPHIN_DISCS, dolphin_discs={A_DOLPHIN_DISC: "unreadable"}),
         "must be 'not-a-disc' or an object", id="dolphin-disc-state-outside-the-vocabulary"),
    case(_with(_vector(), files=A_DOLPHIN_DISCS, dolphin_discs={A_DOLPHIN_DISC: {**A_DOLPHIN_FACTS, "container": "nfs"}}),
         "container must be one of", id="dolphin-disc-container"),
    case(_with(_vector(), files=A_DOLPHIN_DISCS, dolphin_discs={A_DOLPHIN_DISC: {**A_DOLPHIN_FACTS, "game_id": "GALE"}}),
         "game_id must be six", id="dolphin-disc-game-id"),
    case(_with(_vector(), files=A_DOLPHIN_DISCS, dolphin_discs={A_DOLPHIN_DISC: {**A_DOLPHIN_FACTS, "revision": 256}}),
         "revision must be the byte", id="dolphin-disc-revision"),
    case(_with(_vector(), files=A_DOLPHIN_DISCS,
               dolphin_discs={A_DOLPHIN_DISC: {**A_DOLPHIN_FACTS, "title_id": "0001000047414c45"}}),
         "title_id must be null or a Wii disc's", id="dolphin-disc-title-on-gamecube"),
    case(_with(_vector(), files=A_DOLPHIN_DISCS,
               dolphin_discs={A_DOLPHIN_DISC: {**A_DOLPHIN_FACTS, "platform": "wii", "region_code": 1}}),
         "region_code must be null or a GameCube disc's", id="dolphin-disc-region-on-wii"),
]

A_DISC = "/roms/psx/Game.cue"
A_CHD = "/roms/psx/Game.chd"
A_DISC_IDENTITY = {"license": "Licensed  by", "system_cnf": "BOOT = cdrom:\\SLUS_000.01;1", "boot_found": True,
                   "edc_valid": True}
A_CHD_SPEC = {"codecs": ["cdlz", "cdzl"], "requires_parent": False, "identity": A_DISC_IDENTITY}
A_PBP = "/roms/psx/Game.pbp"
A_PBP_SPEC = {"duckstation_refuses": False, "encrypted": False, "identity": A_DISC_IDENTITY}
A_ZIP = "/roms/psx/Game.zip"

INPUT_DISC_IDENTITY_CASES = [
    case(_with(_vector(), disc_identities=[]), "input.disc_identities must be an object", id="disc-not-object"),
    case(_with(_vector(), disc_identities={A_DISC: "not-a-disc"}), "must name a declared file",
         id="disc-on-undeclared-file"),
    case(_with(_vector(), files={A_DISC: {"status": "unreadable"}}, disc_identities={A_DISC: "not-a-disc"}),
         "sits on an unreadable file", id="disc-on-unreadable-file"),
    case(_with(_vector(), files={"/roms/psx/Game.ecm": A_BLOB}, disc_identities={"/roms/psx/Game.ecm": "missing"}),
         "has a suffix no reader opens", id="disc-on-unread-suffix"),
    case(_with(_vector(), files={A_DISC: ""}, disc_identities={A_DISC: "format-not-read"}), "state must be one of",
         id="disc-state-unknown"),
    case(_with(_vector(), files={A_DISC: ""}, disc_identities={A_DISC: {"license": ""}}),
         "must be a state or an object with exactly", id="disc-fields"),
    case(_with(_vector(), files={A_DISC: ""}, disc_identities={A_DISC: {**A_DISC_IDENTITY, "system_cnf": 7}}),
         "system_cnf a string or null", id="disc-field-type"),
    case(_with(_vector(), files={A_DISC: ""}, disc_identities={A_DISC: {**A_DISC_IDENTITY, "edc_valid": "yes"}}),
         "must be booleans", id="disc-boolean"),
    case(_with(_vector(), files={A_DISC: ""}, disc_identities={A_DISC: {**A_DISC_IDENTITY, "license": "x" * 73}}),
         "license must be at most 72 characters", id="disc-license-length"),
    case(_with(_vector(), files={A_DISC: ""}, disc_identities={A_DISC: {**A_DISC_IDENTITY, "system_cnf": "€"}}),
         "one byte per character (latin-1)", id="disc-not-latin1"),
    case(_with(_vector(), files={A_CHD: A_BLOB}, disc_identities={A_CHD: "missing"}), "state must be one of",
         id="chd-header-state"),
    case(_with(_vector(), files={A_CHD: A_BLOB}, disc_identities={A_CHD: A_DISC_IDENTITY}), "is a CHD",
         id="chd-bare-facts"),
    case(_with(_vector(), files={A_CHD: A_BLOB}, disc_identities={A_CHD: {**A_CHD_SPEC, "codecs": ["cdlz", "zs"]}}),
         "four tags of four", id="chd-codec-tag"),
    case(_with(_vector(), files={A_CHD: A_BLOB}, disc_identities={A_CHD: {**A_CHD_SPEC, "codecs": ["cdlz"] * 5}}),
         "four tags of four", id="chd-codec-count"),
    case(_with(_vector(), files={A_CHD: A_BLOB}, disc_identities={A_CHD: {**A_CHD_SPEC, "requires_parent": 1}}),
         "requires_parent must be a boolean", id="chd-parent-flag"),
    case(_with(_vector(), files={A_CHD: A_BLOB}, disc_identities={A_CHD: {**A_CHD_SPEC, "identity": "missing"}}),
         "read state must be one of", id="chd-read-state"),
    case(_with(_vector(), files={A_CHD: A_BLOB},
               disc_identities={A_CHD: {**A_CHD_SPEC, "identity": "parent-not-found"}}),
         "cannot miss a parent", id="chd-unnamed-parent"),
    case(_with(_vector(), files={A_CHD: A_BLOB},
               disc_identities={A_CHD: {**A_CHD_SPEC, "identity": {**A_DISC_IDENTITY, "edc_valid": 1}}}),
         "must be booleans", id="chd-identity-facts"),
    case(_with(_vector(), files={A_PBP: A_BLOB}, disc_identities={A_PBP: "not-a-disc"}), "its only state",
         id="pbp-state"),
    case(_with(_vector(), files={A_PBP: A_BLOB}, disc_identities={A_PBP: A_DISC_IDENTITY}), "is a PBP",
         id="pbp-bare-facts"),
    case(_with(_vector(), files={A_PBP: A_BLOB}, disc_identities={A_PBP: {**A_PBP_SPEC, "encrypted": 0}}),
         "must be booleans", id="pbp-flag"),
    case(_with(_vector(), files={A_PBP: A_BLOB}, disc_identities={A_PBP: {**A_PBP_SPEC, "identity": "missing"}}),
         "read state must be one of", id="pbp-read-state"),
    case(_with(_vector(), files={A_PBP: A_BLOB},
               disc_identities={A_PBP: {**A_PBP_SPEC, "identity": {**A_DISC_IDENTITY, "boot_found": 1}}}),
         "must be booleans", id="pbp-identity-facts"),
    case(_with(_vector(), files={A_ZIP: A_BLOB}, archives={A_ZIP: ["Other.cue"]},
               disc_identities={f"{A_ZIP}#Game.cue": "missing"}),
         "must name an entry `archives` lists", id="entry-unlisted"),
    case(_with(_vector(), files={A_ZIP: A_BLOB}, disc_identities={f"{A_ZIP}#Game.cue": "missing"}),
         "must name an entry `archives` lists", id="entry-on-undeclared-archive"),
    case(_with(_vector(), files={A_ZIP: A_BLOB}, archives={A_ZIP: ["Game.txt"]},
               disc_identities={f"{A_ZIP}#Game.txt": "missing"}),
         "has a suffix no reader opens", id="entry-unread-suffix"),
]

INPUT_ARCHIVE_TEXT_CASES = [
    case(_with(_vector(), archive_texts=[]), "input.archive_texts must be an object", id="texts-not-object"),
    case(_with(_vector(), archive_texts={"/roms/psx/Game.m3u": ""}), "must be spelled <archive>#<entry>",
         id="text-not-an-entry"),
    case(_with(_vector(), files={A_ZIP: A_BLOB}, archives={A_ZIP: []}, archive_texts={f"{A_ZIP}#Game.m3u": ""}),
         "must name an entry `archives` lists", id="text-unlisted"),
    case(_with(_vector(), files={A_ZIP: A_BLOB}, archives={A_ZIP: ["Game.m3u"]},
               archive_texts={f"{A_ZIP}#Game.m3u": 1}),
         "must be a string", id="text-not-a-string"),
]

AN_IMAGE = "/Applications/ES-DE.AppImage"
A_BINARY = "usr/bin/es-de"

INPUT_APPIMAGE_STAMP_CASES = [
    case(_with(_vector(), appimage_stamps=[]), "input.appimage_stamps must be an object", id="stamps-not-object"),
    case(_with(_vector(), appimage_stamps={AN_IMAGE: {A_BINARY: "3.4.1"}}),
         "must name an appimage declared with entries", id="stamp-on-undeclared-image"),
    case(_with(_vector(), appimages={AN_IMAGE: "capability-missing"}, appimage_stamps={AN_IMAGE: {A_BINARY: "1"}}),
         "must name an appimage declared with entries", id="stamp-on-whole-image-state"),
    case(_with(_vector(), appimages={AN_IMAGE: {A_BINARY: "text"}}, appimage_stamps={AN_IMAGE: "3.4.1"}),
         "must map entries to a stamp or a state", id="stamps-not-a-map"),
    case(_with(_vector(), appimages={AN_IMAGE: {"other": "text"}}, appimage_stamps={AN_IMAGE: {A_BINARY: "3.4.1"}}),
         "must name an entry the appimage declares", id="stamp-on-undeclared-entry"),
    case(_with(_vector(), appimages={AN_IMAGE: {A_BINARY: {"status": "unreadable"}}},
               appimage_stamps={AN_IMAGE: {A_BINARY: "3.4.1"}}),
         "sits on an unreadable entry", id="stamp-on-unreadable-entry"),
    case(_with(_vector(), appimages={AN_IMAGE: {A_BINARY: "text"}}, appimage_stamps={AN_IMAGE: {A_BINARY: ""}}),
         "must be the stamp or one of", id="stamp-empty"),
]

INPUT_CORE_CASES = [
    case(_with(_vector(), cores=[]), "input.cores must be an object", id="cores-not-object"),
    case(_with(_vector(), cores={"/a.so": {}}), "or an object with a string library_name",
         id="core-without-library-name"),
    case(_with(_vector(), cores={"/a.so": "binary-inaccessible"}), "state must be one of",
         id="core-state-a-declaration-cannot-make"),
    case(_with(_vector(), cores={"/a.so": "answered"}), "state must be one of",
         id="core-state-outside-the-vocabulary"),
    case(_with(_vector(), cores={"/a.so": {"library_name": "X", "options": []}}),
         "options must be an object", id="core-options-not-object"),
    case(_with(_vector(), cores={"/a.so": {"library_name": "X", "options": {"k": {"stray": 1}}}}),
         "must be", id="core-option-spec"),
    case(_with(_vector(), cores={"/a.so": {"library_name": "X", "options": {"k": {"values": "no"}}}}),
         "must be", id="core-option-values-type"),
    case(_with(_vector(), cores={7: None}), "input.cores keys must be strings", id="core-key-not-a-string"),
]

QUERY_CASES = [
    case(_vector({"savefile_location": _placement()}, installed=True, savefile_query="nope"),
         "input.savefile_query must be an object", id="query-not-object"),
    case(_vector({"savefile_location": _placement()}, installed=True, savefile_query={}),
         "input.savefile_query keys must be a non-empty subset", id="query-empty"),
    case(_vector({"savefile_location": _placement()}, installed=True, savefile_query={"nope": "x"}),
         "input.savefile_query keys must be a non-empty subset", id="query-stray-key"),
    case(_vector({"savefile_location": _placement()}, installed=True, savefile_query={"content_path": ""}),
         "must be a non-empty string", id="query-empty-value"),
    case(_vector({"savefile_location": _placement()}, installed=True,
                 savefile_query={"content_path": ROM, "installation": "nope"}),
         "installation must be one of", id="query-unknown-handle"),
    case(_vector({"catalogue": {"entries": [], "caveats": []}}, installed=True, catalogue_query="x"),
         "input.catalogue_query must be an object", id="catalogue-query-not-object"),
    case(_vector({"catalogue": {"entries": [], "caveats": []}}, installed=True, catalogue_query={}),
         "must carry 'system'", id="catalogue-query-no-system"),
    case(_vector({"catalogue": {"entries": [], "caveats": []}}, installed=True,
                 catalogue_query={"system": SYSTEM, "nope": "x"}),
         "must carry 'system'", id="catalogue-query-stray"),
    case(_vector({"catalogue": {"entries": [], "caveats": []}}, installed=True,
                 catalogue_query={"system": ""}), "must be a non-empty name, a [source, key(, version)] pair",
         id="catalogue-query-empty-value"),
    case(_vector({"systems": {"systems": [], "caveats": []}}, installed=True, systems_query="x"),
         "input.systems_query keys must be a subset", id="systems-query-not-object"),
    case(_vector({"systems": {"systems": [], "caveats": []}}, installed=True,
                 systems_query={"nope": "x"}), "input.systems_query keys must be a subset", id="systems-query-stray"),
    case(_vector({"entry_savefile_location": _placement()}, installed=True, entry_savefile_query="x"),
         "input.entry_savefile_query must be an object", id="entry-query-not-object"),
    case(_vector({"entry_savefile_location": _placement()}, installed=True, entry_savefile_query={}),
         "must carry 'system'", id="entry-query-no-system"),
    case(_vector({"entry_savefile_location": _placement()}, installed=True,
                 entry_savefile_query={"system": SYSTEM, "nope": "x"}), "must carry 'system'", id="entry-query-stray"),
    case(_vector({"entry_savefile_location": _placement()}, installed=True, entry_savefile_query={"system": 7}),
         "must be a non-empty name, a [source, key(, version)] pair", id="entry-query-value-type"),
    case(_vector({"savefile_location": _placement()}, installed=True,
                 savefile_query={"content_path": ROM, "cwd": "launch"}),
         "input.savefile_query.cwd must be an absolute path", id="query-cwd-relative"),
    case(_vector({"texture_pack_location": _texture()}, installed=True,
                 texture_query={"core_so": CORE_SO, "cwd": "/home/deck/launch"}),
         "input.texture_query keys must be a non-empty subset", id="query-cwd-on-a-family-that-takes-none"),
    case(_vector({"entry_savefile_location": _placement()}, installed=True,
                 entry_savefile_query={"system": SYSTEM, "cwd": "launch"}),
         "input.entry_savefile_query.cwd must be an absolute path", id="entry-query-cwd-relative"),
    case(_vector({"entry_texture_pack_location": _texture()}, installed=True,
                 entry_texture_query={"system": SYSTEM, "cwd": "/home/deck/launch"}),
         "must carry 'system' plus optional 'label'/'content_path'/'installation'",
         id="entry-query-cwd-on-a-family-that-takes-none"),
    case(_vector({"savefile_location": _placement()}, installed=True,
                 savefile_query={"content_path": ROM, "appendconfig": "/home/deck/a.cfg|b.cfg"}),
         "input.savefile_query.appendconfig must be absolute paths joined by '|'", id="query-appendconfig-relative"),
    case(_vector({"savestate_location": _placement()}, installed=True,
                 savestate_query={"content_path": ROM, "appendconfig": "||"}),
         "input.savestate_query.appendconfig must be absolute paths joined by '|'",
         id="query-appendconfig-names-no-path"),
    case(_vector({"texture_pack_location": _texture()}, installed=True,
                 texture_query={"core_so": CORE_SO, "appendconfig": "/home/deck/a.cfg"}),
         "input.texture_query keys must be a non-empty subset", id="query-appendconfig-on-a-family-that-takes-none"),
    case(_vector({"entry_savefile_location": _placement()}, installed=True,
                 entry_savefile_query={"system": SYSTEM, "appendconfig": "a.cfg"}),
         "input.entry_savefile_query.appendconfig must be absolute paths joined by '|'",
         id="entry-query-appendconfig-relative"),
]

FIRMWARE_QUERY_CASES = [
    case(_vector({"firmware": _firmware()}, installed=True, firmware_query={"kind": "core", "nope": 1}),
         "input.firmware_query keys must be a subset", id="firmware-query-stray"),
    case(_vector({"firmware": _firmware()}, installed=True, firmware_query={"kind": "nope"}),
         "input.firmware_query.kind must be one of", id="firmware-query-unknown-kind"),
    case(_vector({"firmware": _firmware()}, installed=True, firmware_query={"kind": "core"}),
         "a 'core' firmware query needs", id="firmware-query-core-without-so"),
    case(_vector({"firmware": _firmware()}, installed=True, firmware_query={"kind": "system"}),
         "a 'system' firmware query needs", id="firmware-query-system-without-system"),
    case(_vector({"firmware": _firmware()}, installed=True,
                 firmware_query={"kind": "inventory", "core_so": CORE_SO}),
         "takes neither core_so nor system", id="firmware-query-inventory-with-core"),
    case(_vector({"firmware": _firmware()}, installed=True,
                 firmware_query={"kind": "core", "core_so": ""}), "must be a non-empty string",
         id="firmware-query-empty-value"),
    case(_vector({"firmware": _firmware()}, installed=True,
                 firmware_query={"kind": "core", "core_so": CORE_SO, "verify": "yes"}),
         "verify must be a boolean", id="firmware-query-verify-type"),
    case(_vector({"firmware": _firmware()}, installed=True,
                 firmware_query={"kind": "core", "core_so": CORE_SO, "cwd": ""}),
         "input.firmware_query.cwd must be a non-empty string", id="firmware-query-cwd-empty"),
    case(_vector({"firmware": _firmware()}, installed=True,
                 firmware_query={"kind": "inventory", "cwd": "launch"}),
         "input.firmware_query.cwd must be an absolute path", id="firmware-query-cwd-relative"),
    case(_vector({"firmware": _firmware()}, installed=True,
                 firmware_query={"kind": "core", "core_so": CORE_SO, "content_path": ""}),
         "input.firmware_query.content_path must be a non-empty string", id="firmware-query-content-empty"),
    case(_vector({"firmware": _firmware()}, installed=True,
                 firmware_query={"kind": "inventory", "content_path": A_DISC}),
         "takes neither core_so nor system nor content_path", id="firmware-query-inventory-with-content"),
    case(_vector({"firmware": _firmware()}, installed=True,
                 firmware_query={"kind": "core", "core_so": CORE_SO, "content_path": "roms/Game.cue"}),
         "input.firmware_query.content_path must be an absolute path", id="firmware-query-content-relative"),
]

IDENTIFY_QUERY_CASES = [
    case(_vector({"identification": _identification()}, installed=True, identify_query={"nope": 1}),
         "input.identify_query keys must be a subset", id="identify-query-stray"),
    case(_vector({"identification": _identification()}, installed=True, identify_query={"md5": ""}),
         "must be a non-empty string", id="identify-query-empty-md5"),
    case(_vector({"identification": _identification()}, installed=True, identify_query={"size": "big"}),
         "size must be an integer", id="identify-query-size-type"),
    case(_vector({"identification": _identification()}, installed=True, identify_query={}),
         "must state some content", id="identify-query-states-nothing"),
]

AGGREGATE_QUERY_CASES = [
    case(_vector({"aggregate": []}, aggregate_query="x"),
         "input.aggregate_query must be an object", id="aggregate-query-not-object"),
    case(_vector({"aggregate": []}, aggregate_query={"question": "savefile_location", "installation": "retrodeck"}),
         "takes no 'installation'", id="aggregate-query-names-handle"),
    case(_vector({"aggregate": []}, aggregate_query={"question": "nope"}),
         "aggregate_query.question must be one of", id="aggregate-query-unknown-question"),
    case(_vector({"aggregate": []}, aggregate_query={"question": "emulators_for"}),
         "aggregate query needs", id="aggregate-query-missing-key"),
    case(_vector({"aggregate": []}, aggregate_query={"question": "savefile_location", "system": SYSTEM}),
         "is not asked by", id="aggregate-query-stray-key"),
    case(_vector({"aggregate": []}, aggregate_query={"question": ""}),
         "must be a non-empty string", id="aggregate-query-empty-value"),
    case(_vector({"aggregate": []}, aggregate_query={"question": "texture_pack_location", "cwd": "/home/deck/x"}),
         "is not asked by", id="aggregate-query-cwd-on-a-question-that-takes-none"),
    case(_vector({"aggregate": []}, aggregate_query={"question": "savestate_location", "cwd": "launch"}),
         "input.aggregate_query.cwd must be an absolute path", id="aggregate-query-cwd-relative"),
    case(_vector({"aggregate": []}, aggregate_query={"question": "texture_pack_location",
                                                     "appendconfig": "/home/deck/a.cfg"}),
         "is not asked by", id="aggregate-query-appendconfig-on-a-question-that-takes-none"),
    case(_vector({"aggregate": []}, aggregate_query={"question": "savefile_location", "appendconfig": "a.cfg"}),
         "input.aggregate_query.appendconfig must be absolute paths joined by '|'",
         id="aggregate-query-appendconfig-relative"),
]

PAIRING_CASES = [
    case(_vector({"savefile_location": _placement()}, installed=True),
         "a savefile_query and a savefile_location expectation must appear together", id="pair-save-location"),
    case(_vector(installed=True, savefile_query={"content_path": ROM}),
         "a savefile_query and a savefile_location expectation must appear together", id="pair-query-alone"),
    case(_vector({"catalogue": {"entries": [], "caveats": []}}, installed=True),
         "catalogue_query and catalogue expectation", id="pair-catalogue"),
    case(_vector({"systems": {"systems": [], "caveats": []}}, installed=True),
         "systems_query and systems expectation", id="pair-systems"),
    case(_vector({"entry_savefile_location": _placement()}, installed=True),
         "entry_savefile_query and entry_savefile_location expectation", id="pair-entry"),
    case(_vector({"firmware": _firmware()}, installed=True),
         "firmware_query and firmware expectation", id="pair-firmware"),
    case(_vector({"identification": _identification()}, installed=True),
         "identify_query and identification expectation", id="pair-identification"),
    case(_vector({"aggregate": []}), "aggregate_query and aggregate expectation", id="pair-aggregate"),
    case(_vector({"texture_pack_location": _texture()}, installed=True),
         "texture_query and texture_pack_location expectation", id="pair-texture"),
    case(_vector(installed=True, texture_query={"core_so": CORE_SO}),
         "texture_query and texture_pack_location expectation", id="pair-texture-query-alone"),
    case(_vector({"entry_texture_pack_location": _texture()}, installed=True),
         "entry_texture_query and entry_texture_pack_location expectation", id="pair-entry-texture"),
    case(_vector({"mod_location": _mods()}, installed=True),
         "mod_query and mod_location expectation", id="pair-mods"),
    case(_vector(installed=True, mod_query={"core_so": CORE_SO}),
         "mod_query and mod_location expectation", id="pair-mods-query-alone"),
    case(_vector({"entry_mod_location": _mods()}, installed=True),
         "entry_mod_query and entry_mod_location expectation", id="pair-entry-mods"),
    case(_vector({"soft_patch_candidates": _soft_patch()}, installed=True),
         "soft_patch_query and soft_patch_candidates expectation", id="pair-soft-patch"),
    case(_vector(installed=True, soft_patch_query={"content_path": CONTENT}),
         "soft_patch_query and soft_patch_candidates expectation", id="pair-soft-patch-query-alone"),
    # The content is that question's subject, not a modifier: a query that names
    # other keys and not that one asks about no file at all.
    case(_vector({"soft_patch_candidates": _soft_patch()}, installed=True,
                 soft_patch_query={"core_so": CORE_SO}),
         "soft_patch_query must name the content_path", id="soft-patch-query-without-content"),
    # An empty path is refused a step earlier, by the rule every query shares —
    # asserted here so the two guarantees cannot collapse into one.
    case(_vector({"soft_patch_candidates": _soft_patch()}, installed=True,
                 soft_patch_query={"content_path": ""}),
         "soft_patch_query.content_path must be a non-empty string",
         id="soft-patch-query-empty-content"),
    case(_vector({"savefile_location": _placement()}, savefile_query={"content_path": ROM}),
         "needs a detected installation", id="expectation-without-installation"),
]

INSTALLATION_CASES = [
    case({"name": "s", "input": {"home": HOME, "files": {}}, "expected": {"installations": {}}},
         "expected.installations must be a list", id="installations-not-list"),
    case(_vector({"installations": [{**INSTALLATION, "stray": 1}]}),
         "each installation must be exactly the fields", id="installation-stray-field"),
    case(_vector({"installations": [{**INSTALLATION, "kind": "nope"}]}),
         "installation kind must be one of", id="installation-unknown-kind"),
    case(_vector({"installations": [{**INSTALLATION, "label": "Retrodeck"}]}),
         "installation label for 'retrodeck' must be", id="installation-mis-spelled-label"),
    case(_vector({"installations": [{**INSTALLATION, "kinds": []}]}),
         "installation kinds must be a non-empty list", id="installation-empty-kinds"),
    case(_vector({"installations": [{**INSTALLATION, "kinds": ["nope"]}]}),
         "installation kinds must be a non-empty list", id="installation-unknown-kinds"),
    case(_vector({"installations": [{**INSTALLATION, "root": ""}]}),
         "installation root must be a non-empty string", id="installation-empty-root"),
    case(_vector({"installations": [{**INSTALLATION, "health": [{"code": "nope", "data": {}}]}]}),
         "caveat code must be one of", id="health-unknown-code"),
    case(_vector({"installations": [{**INSTALLATION, "health": [{"code": "no-core", "data": {}}]}]}),
         "installation health findings must be issue codes", id="health-non-health-code"),
    case(_vector({"installations": [{**INSTALLATION, "health": {}}]}),
         "caveats must be a list", id="health-not-list"),
    case(_vector({"installations": [{**INSTALLATION, "health": [{"code": "root-missing"}]}]}),
         "each caveat must be exactly the fields", id="caveat-missing-data"),
    case(_vector({"installations": [{**INSTALLATION, "health": [{"code": "root-missing", "data": {"n": 1}}]}]}),
         "caveat data values must each be", id="caveat-data-not-strings"),
    case(_vector({"installations": [{**INSTALLATION, "health": [{"code": "root-missing", "data": {"n": ["a", 1]}}]}]}),
         "caveat data values must each be", id="caveat-data-list-of-non-strings"),
    case(_vector({"installations": [{**INSTALLATION,
                                     "health": [{"code": "root-missing", "data": {"emulators": {"a": "1"}}}]}]}),
         "caveat data values must each be", id="caveat-data-tally-under-the-wrong-code"),
]

PLACEMENT_CASES = [
    case(_base_placement(dir=""), "savefile_location.dir must be a non-empty string", id="placement-empty-dir"),
    case(_base_placement(root_kind="nope"), "savefile_location.root_kind must be one of", id="placement-root-kind"),
    case(_base_placement(needs="content_dir"), "savefile_location.needs must be a list", id="placement-needs-not-list"),
    case(_base_placement(needs=["rom_step"]), "savefile_location.needs must be holes from", id="placement-unknown-hole"),
    # The save_id hole and the caveat stating its fill ride together (#614):
    # each without the other, a fill without its spelling, and a spelling
    # outside the vocabulary.
    case(_base_placement(needs=["save_id"]), "savefile_location carries <save_id> and no caveat states its fill",
         id="placement-save-id-hole-without-its-fill"),
    case(_base_placement(caveats=[_save_id_caveat(files=["a.bin"])]),
         "savefile_location carries no <save_id> and a caveat states its fill",
         id="placement-save-id-fill-without-its-hole"),
    case(_base_placement(caveats=[{"code": "filenames-content-conditional", "data": {"files": ["<save_id>.bin"]}}]),
         "savefile_location carries <save_id> and no caveat states its fill",
         id="placement-save-id-named-in-a-caveat-without-its-fill"),
    case(_base_placement(needs=["save_id"], caveats=[{"code": "filenames-content-conditional",
                                                      "data": {"save_id": "the serial"}}]),
         "states one of 'save_id' and 'save_id_spelling' without the other", id="placement-save-id-without-spelling"),
    case(_base_placement(needs=["save_id"], caveats=[_save_id_caveat(save_id_spelling="serial")]),
         "save_id_spelling must be one of", id="placement-save-id-spelling-outside-the-vocabulary"),
    # A membership rule's limits are words of their vocabulary, as a list, and
    # always stated (#615).
    case(_base_placement(needs=["save_id"], caveats=[_membership_caveat(limits=["nope"])]),
         "file-membership-by-header.limits must be a list of", id="placement-membership-limit-outside-the-vocabulary"),
    case(_base_placement(needs=["save_id"], caveats=[_membership_caveat(limits="other-games-loaded")]),
         "file-membership-by-header.limits must be a list of", id="placement-membership-limits-a-bare-string"),
    case(_base_placement(needs=["save_id"], caveats=[_membership_caveat(limits=None)]),
         "file-membership-by-header.limits must be a list of", id="placement-membership-limits-missing"),
    case(_base_placement(fallback_dir=""), "must be null or a non-empty string", id="placement-empty-fallback"),
    case(_base_placement(physical_dir=7), "must be null or a non-empty string", id="placement-physical-type"),
    case(_vector({"savefile_location": {**_placement(), "stray": 1}}, installed=True, savefile_query={"content_path": ROM}),
         "savefile_location must be exactly the fields", id="placement-stray-field"),
    case(_base_placement(file_set={"state": "unknown", "files": []}),
         "savefile_location.file_set must be exactly the fields", id="file-set-missing-field"),
    case(_base_placement(file_set=_file_set(state="nope")), "file_set.state must be one of", id="file-set-state"),
    case(_base_placement(file_set=_file_set(state="observed", files="a.srm")),
         "file_set.files must be a list of strings", id="file-set-files-type"),
    case(_base_placement(file_set=_file_set(state="observed", complete="yes")),
         "file_set.complete must be a boolean", id="file-set-complete-type"),
    case(_base_placement(file_set=_file_set(files=["a.srm"])),
         "an unknown file_set carries no files", id="file-set-unknown-with-files"),
    case(_base_placement(file_set=_file_set(complete=True)),
         "an unknown file_set carries no files", id="file-set-unknown-complete"),
    case(_base_placement(file_set=_file_set(groups=[_group()])),
         "an unknown file_set has no files to decompose", id="file-set-unknown-with-groups"),
    case(_base_placement(file_set=_file_set(state="observed", files=["a.srm", "a.smpc"],
                                            groups=[_group(size_fixed=None)])),
         "whose names are established", id="file-set-observed-group-loses-a-name"),
    case(_base_placement(file_set=_file_set(state="declared", files=["b.srm", "a.srm"],
                                            groups=[_group(size_fixed=None),
                                                    _group(files=["b.srm"], size_fixed=None)])),
         "whose names are established, in order", id="file-set-declared-groups-out-of-order"),
    case(_base_placement(file_set=_file_set(state="observed", files=["a.srm"],
                                            groups=[_group(role="unaudited", size_fixed=None)])),
         "file group role must be one of", id="file-group-role"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "disc", "members": None,
                                                                                  "archive_folder": None,
                                                                                  "prefix": None, "archive_roots": None})])),
         "file group unit kind must be one of", id="file-group-unit-kind"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folder", "members": [],
                                                                                  "archive_folder": None,
                                                                                  "prefix": None, "archive_roots": None})])),
         "states members exactly when its kind is members", id="file-group-unit-folder-with-members"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-files",
                                                                                  "members": ["../a.gci"],
                                                                                  "archive_folder": None,
                                                                                  "prefix": None, "archive_roots": None})])),
         "unit members must be distinct entry names", id="file-group-unit-member-path"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folders-by-prefix",
                                                                                  "members": ["ULUS10064DATA"],
                                                                                  "archive_folder": None,
                                                                                  "prefix": None, "archive_roots": None})])),
         "states a prefix exactly when its kind is own-folders-by-prefix", id="file-group-unit-prefix-missing"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-files",
                                                                                  "members": [],
                                                                                  "archive_folder": None,
                                                                                  "prefix": "ULUS10064", "archive_roots": None})])),
         "states a prefix exactly when its kind is own-folders-by-prefix", id="file-group-unit-prefix-stray"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folders-by-prefix",
                                                                                  "members": ["ULES00001DATA"],
                                                                                  "archive_folder": None,
                                                                                  "prefix": "ULUS10064", "archive_roots": None})])),
         "begins with the unit's prefix", id="file-group-unit-prefix-member-mismatch"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folders-by-prefix",
                                                                                  "members": [],
                                                                                  "archive_folder": "ULUS10064",
                                                                                  "prefix": "ULUS10064", "archive_roots": None})])),
         "packs at the archive's top level", id="file-group-unit-prefix-archive-folder"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folders-by-archive-root",
                                                                                  "members": None,
                                                                                  "archive_folder": None,
                                                                                  "prefix": None,
                                                                                  "archive_roots": None})])),
         "states archive_roots exactly when its kind is own-folders-by-archive-root", id="file-group-unit-roots-missing"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folder",
                                                                                  "members": None,
                                                                                  "archive_folder": None,
                                                                                  "prefix": None,
                                                                                  "archive_roots": {"data": SAVES}})])),
         "states archive_roots exactly when its kind is own-folders-by-archive-root", id="file-group-unit-roots-stray"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folders-by-archive-root",
                                                                                  "members": None,
                                                                                  "archive_folder": None,
                                                                                  "prefix": None,
                                                                                  "archive_roots": {"extdata": "/e", "data": SAVES}})])),
         "archive_roots are in root-name order", id="file-group-unit-roots-order"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folders-by-archive-root",
                                                                                  "members": None,
                                                                                  "archive_folder": None,
                                                                                  "prefix": None,
                                                                                  "archive_roots": {"data": "relative"}})])),
         "must name an absolute directory", id="file-group-unit-roots-relative"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folders-by-archive-root",
                                                                                  "members": None,
                                                                                  "archive_folder": None,
                                                                                  "prefix": None,
                                                                                  "archive_roots": {"data": "/elsewhere"}})])),
         "group directory is one of its archive roots", id="file-group-unit-roots-without-the-group"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folders-by-archive-root",
                                                                                  "members": None,
                                                                                  "archive_folder": "x",
                                                                                  "prefix": None,
                                                                                  "archive_roots": {"data": SAVES}})])),
         "packs at the archive's top level", id="file-group-unit-roots-archive-folder"),
    case(_base_placement(file_set=_file_set(state="declared", files=["a.srm"],
                                            groups=[_group(size_fixed=None, unit={"kind": "own-folder"})])),
         "file_set.groups[].unit must be exactly the fields", id="file-group-unit-shape"),
    case(_base_placement(file_set=_file_set(state="observed", files=["a.srm"],
                                            groups=[_group(slots="1", size_fixed=None)])),
         "file group slots must be a list", id="file-group-slots-not-a-list"),
    case(_base_placement(file_set=_file_set(state="observed", files=["a.srm"],
                                            groups=[_group(slots=["1", "1"], size_fixed=None)])),
         "file group slots must be a list of distinct", id="file-group-slots-repeated"),
    case(_base_placement(redirects={}),
         "savefile_location.redirects must be null or a list", id="redirects-not-a-list"),
    case(_base_placement(redirects=[{**_redirect(), "citation": "prose"}]),
         "redirect must be exactly the fields", id="redirect-stray-field"),
    case(_base_placement(redirects=[_redirect(via="config-file")]),
         "a redirect's via must be one of", id="redirect-via"),
    case(_base_placement(redirects=[_redirect(via="working-directory", argument="<dir>/user/")]),
         "a working-directory redirect names nothing", id="redirect-working-directory-named"),
    case(_base_placement(redirects=[_redirect(name=None)]),
         "a flag redirect's name must be a non-empty string", id="redirect-flag-unnamed"),
    case(_base_placement(redirects=[_redirect(argument="")]),
         "a redirect's argument must be a non-empty string", id="redirect-argument-empty"),
    case(_base_placement(redirects=[_redirect(moves=["saves", "keys"])]),
         "a redirect's moves must be a list of", id="redirect-scope-unknown"),
    case(_base_placement(redirects=[_redirect(moves=["firmware", "saves"])]),
         "must name each value once, in", id="redirect-scopes-out-of-order"),
    case(_base_placement(redirects=[_redirect(moves=["configuration"])]),
         "a redirect must move the saves or the savestates", id="redirect-moves-no-save"),
    case(_base_placement(granularity={**_granularity(), "stray": 1}),
         "granularity must be exactly the fields", id="granularity-stray-field"),
    case(_base_placement(granularity=_granularity(value="nope")),
         "granularity.value must be one of", id="granularity-value"),
    case(_base_placement(granularity=_granularity(alternatives=[{"mode": "off"}])),
         "granularity alternative must be exactly the fields", id="granularity-alternatives-shape"),
    case(_base_placement(
             granularity=_granularity(
                 alternatives=[{"mode": "off", "options": {"opt": "off"}, "values": ["nope"], "caveats": []}]
             )
         ),
         "every alternative's granularity must be one of", id="granularity-alternative-value"),
    case(_base_placement(
             granularity=_granularity(readings=[{"key": "", "value": None, "options_file": None}])
         ),
         "reading's key must be a non-empty string", id="granularity-reading-empty-key"),
    case(_base_placement(
             granularity=_granularity(
                 alternatives=[
                     {"mode": "off", "options": [["opt", "off"]], "values": ["per-game-file"], "caveats": []}
                 ]
             )
         ),
         "options must map option keys to values", id="granularity-alternative-options-shape"),
    case(_base_placement(
             granularity=_granularity(
                 alternatives=[{"mode": "off", "options": {"opt": "off"}, "values": ["per-game-file"],
                                "caveats": [{"code": "not-a-caveat", "data": {}}]}]
             )
         ),
         "caveat code must be one of", id="granularity-alternative-caveat-code"),
]

TEXTURE_CASES = [
    case(_base_texture(dir=""), "texture_pack_location.dir must be a non-empty string", id="texture-empty-dir"),
    case(_base_texture(needs="content_dir"), "texture_pack_location.needs must be a list", id="texture-needs-not-list"),
    case(_base_texture(needs=["rom_step"]), "texture_pack_location.needs must be holes from", id="texture-unknown-hole"),
    case(_base_texture(needs=["save_id"]), "texture_pack_location carries <save_id> and no caveat states its fill",
         id="texture-save-id-hole-without-its-fill"),
    case(_base_texture(physical_dir=""), "must be null or a non-empty string", id="texture-empty-physical"),
    # Nothing can be link-resolved through a hole, so a vector stating both
    # pins an answer the resolver cannot give.
    case(_base_texture(needs=["content_dir"], physical_dir="/real"),
         "physical_dir for a directory that is still a template", id="texture-physical-through-a-hole"),
    case(_base_texture(enabled="yes"), "enabled must be true, false, or null", id="texture-enabled-type"),
    case(_base_texture(keying="per-game"), "keying must be null or one of", id="texture-unknown-keying"),
    case(_vector({"texture_pack_location": {**_texture(), "stray": 1}}, installed=True,
                 texture_query={"core_so": CORE_SO}),
         "texture_pack_location must be exactly the fields", id="texture-stray-field"),
    # The three fields a save placement has and this question does not: naming
    # one would put a promise in the corpus no serializer produces.
    case(_vector({"texture_pack_location": {**_texture(), "root_kind": "system_directory"}}, installed=True,
                 texture_query={"core_so": CORE_SO}),
         "texture_pack_location must be exactly the fields", id="texture-root-kind"),
    case(_vector({"texture_pack_location": {**_texture(), "file_set": _file_set()}}, installed=True,
                 texture_query={"core_so": CORE_SO}),
         "texture_pack_location must be exactly the fields", id="texture-file-set"),
    case(_base_entry_texture({"unresolved": {"code": "nope", "data": {}}}),
         "unresolved code must be one of", id="entry-texture-unknown-unresolved-code"),
]

MOD_CASES = [
    case(_base_mods(trees=[]), "mod_location.trees must be a non-empty list", id="mods-no-tree"),
    case(_base_mods(trees=[_mod_tree(dir="")]), "dir must be a non-empty string", id="mods-empty-dir"),
    case(_base_mods(trees=[_mod_tree(physical_dir="")]), "must be null or a non-empty string",
         id="mods-empty-physical"),
    case(_base_mods(trees=[_mod_tree(role="")]), "role must be null or a non-empty string",
         id="mods-empty-role"),
    case(_base_mods(trees=[_mod_tree(keying="per-game")]), "keying must be null or one of",
         id="mods-unknown-keying"),
    case(_base_mods(trees=[{**_mod_tree(), "stray": 1}]), "must be exactly the fields",
         id="mods-tree-stray-field"),
    # The role tells several trees apart; on a lone tree it is vocabulary a
    # client has to learn to ignore, so the corpus may not carry one.
    case(_base_mods(trees=[_mod_tree(role="patched")]), "states one tree, which names no role",
         id="mods-lone-tree-with-a-role"),
    case(_base_mods(trees=[_mod_tree(dir="/a"), _mod_tree(dir="/b")]),
         "each names its own distinct role", id="mods-several-trees-without-roles"),
    case(_base_mods(trees=[_mod_tree(dir="/a", role="same"), _mod_tree(dir="/b", role="same")]),
         "each names its own distinct role", id="mods-repeated-roles"),
    case(_base_mods(needs="content_dir"), "mod_location.needs must be a list", id="mods-needs-not-list"),
    case(_base_mods(needs=["rom_step"]), "mod_location.needs must be holes from", id="mods-unknown-hole"),
    # Nothing can be link-resolved through a hole, whichever tree states it.
    case(_base_mods(needs=["content_dir"], trees=[_mod_tree(physical_dir="/real")]),
         "physical_dir for a directory that is still a template", id="mods-physical-through-a-hole"),
    case(_base_mods(enabled="yes"), "enabled must be true, false, or null", id="mods-enabled-type"),
    case(_vector({"mod_location": {**_mods(), "stray": 1}}, installed=True,
                 mod_query={"core_so": CORE_SO}),
         "mod_location must be exactly the fields", id="mods-stray-field"),
    # The texture question's own field: a mod answer keeps its directories
    # inside `trees`, so a top-level one would be a shape no serializer emits.
    case(_vector({"mod_location": {**_mods(), "dir": "/x"}}, installed=True,
                 mod_query={"core_so": CORE_SO}),
         "mod_location must be exactly the fields", id="mods-top-level-dir"),
    case(_base_entry_mods({"unresolved": {"code": "nope", "data": {}}}),
         "unresolved code must be one of", id="entry-mods-unknown-unresolved-code"),
]

SOFT_PATCH_CASES = [
    case(_base_soft_patch(candidates="ips"), "candidates must be a list", id="patch-candidates-not-list"),
    # The order is contractual, not just the set: a port answering the four in
    # another order answers a different question.
    case(_base_soft_patch(candidates=[_candidate(f) for f in ("bps", "ips", "ups", "xdelta")]),
         "must be the four formats in attempt order", id="patch-wrong-order"),
    case(_base_soft_patch(candidates=[_candidate(f) for f in ("ips", "bps", "ups")]),
         "must be the four formats in attempt order", id="patch-missing-format"),
    case(_base_soft_patch(applies="yes"), "applies must be true, false, or null", id="patch-applies-type"),
    case(_vector({"soft_patch_candidates": {**_soft_patch(), "stray": 1}}, installed=True,
                 soft_patch_query={"content_path": CONTENT}),
         "soft_patch_candidates must be exactly the fields", id="patch-stray-field"),
]


def _patched(**overrides) -> Vector:
    """A vector whose FIRST candidate carries *overrides* — the rest stay legal."""
    first = _candidate("ips", **overrides)
    rest = [_candidate(fmt) for fmt in ("bps", "ups", "xdelta")]
    return _base_soft_patch(candidates=[first, *rest])


SOFT_PATCH_CANDIDATE_CASES = [
    case(_patched(format=""), "must be a non-empty string", id="patch-empty-format"),
    case(_patched(path=""), "must be a non-empty string", id="patch-empty-path"),
    # The name IS the format: RetroArch composes it by appending the extension
    # to the content's basename, so a path ending elsewhere names a file the
    # frontend never looks for.
    case(_patched(path=f"{PATCH_STEM}.bps"), "must end in the format's own extension",
         id="patch-path-format-mismatch"),
    case(_patched(continuations=[]), "must list 9 indexed follow-ups", id="patch-no-continuations"),
    case(_patched(continuations=[f"{PATCH_STEM}.ips{i}" for i in range(1, 9)]),
         "must list 9 indexed follow-ups", id="patch-eight-continuations"),
    case(_patched(continuations=[f"{PATCH_STEM}.ips{i}" for i in range(2, 11)]),
         "must be the path with '1' appended", id="patch-continuations-misnumbered"),
    case(_patched(attempted="yes"), "attempted must be true, false, or null", id="patch-attempted-type"),
    case(_patched(stray=1), "must be exactly the fields", id="patch-candidate-stray-field"),
]

ENTRY_CASES = [
    case(_base_entry({"unresolved": {"code": "nope", "data": {}}}),
         "unresolved code must be one of", id="entry-unknown-unresolved-code"),
    case(_base_entry({"unresolved": {"code": "standalone-unsupported"}}),
         "entry_savefile_location.unresolved must be exactly the fields", id="entry-unresolved-missing-data"),
    # A refusal's data speaks the caveat value vocabulary; it used to pass
    # unchecked while only its code was validated.
    case(_base_entry({"unresolved": {"code": "standalone-unsupported", "data": {"emulator": 1}}}),
         "unresolved data values must each be", id="entry-unresolved-data-not-a-value"),
    case(_base_entry({"unresolved": {"code": "standalone-unsupported", "data": {"paths": ["a", 2]}}}),
         "unresolved data values must each be", id="entry-unresolved-data-list-of-non-strings"),
    case(_base_entry({"unresolved": {"code": "standalone-unsupported", "data": {"emulators": {"a": "1"}}}}),
         "unresolved data values must each be", id="entry-unresolved-tally-under-the-wrong-code"),
]

# The pair this fixture uses: a bare RetroArch has no catalogue at all, so the
# entries beside that code came from the installed cores instead (issue #133).
# It is not the only pairing — the EmuDeck route derives for a system its
# readable layers do not declare and pairs the same code with
# `emulator-catalogue-sealed` (installations.py:17272-17282; corpus vector
# emudeck-esde-sealed-is-not-declares-none).
DERIVED_CAVEATS = [
    {"code": "emulator-catalogue-unavailable", "data": {}},
    {"code": "emulator-list-derived", "data": {"system": SYSTEM}},
]

CATALOGUE_CASES = [
    case(_vector({"catalogue": []}, installed=True, catalogue_query={"system": SYSTEM}),
         "expected.catalogue must be", id="catalogue-not-object"),
    case(_base_catalogue(entries={}), "expected.catalogue.entries must be a list", id="catalogue-entries-not-list"),
    case(_base_catalogue(entries=[{**_emulator(), "stray": 1}]),
         "each emulator must be exactly the fields", id="emulator-stray-field"),
    case(_base_catalogue(entries=[_emulator(label="")]),
         "emulator label must be a non-empty string", id="emulator-empty-label"),
    case(_base_catalogue(entries=[_emulator(kind="nope")]), "emulator kind must be one of", id="emulator-kind"),
    case(_base_catalogue(entries=[_emulator(core_so="")]),
         "emulator core_so must be null or a non-empty string", id="emulator-empty-core-so"),
    case(_base_catalogue(entries=[_emulator(emulator="")]),
         "catalogue entry emulator must be null or a non-empty string", id="emulator-empty-identity"),
    case(_base_catalogue(entries=[_emulator(emulator=None)]),
         "the core a launch loads is what identifies it", id="emulator-identity-missing-on-a-core"),
    case(_base_catalogue(entries=[_emulator(emulator="mgba")]),
         "the core a launch loads is what identifies it", id="emulator-identity-disagrees-with-the-core"),
    case(_base_catalogue(entries=[_emulator(selection=7)]),
         "emulator selection must be null or a string", id="emulator-selection-type"),
    case(_base_catalogue(entries=[_emulator(system="")]),
         "emulator system must be a {source, key} object", id="emulator-empty-system"),
    case(_base_catalogue(caveats=[{"code": "emulator-catalogue-unreadable", "data": {}}]),
         "states entries and", id="catalogue-entries-and-unread"),
    case(_base_catalogue(entries=[_emulator(declared_index="0")]),
         "declared_index must be null or an integer", id="emulator-declared-index-type"),
    case(_base_catalogue(entries=[_emulator(declared_index=-1)]),
         "declared_index must be null or an integer", id="emulator-declared-index-negative"),
    # The declared order the answer was permuted from has to be recoverable
    # from the answer: a gap, a repeat or a missing position is a block
    # somebody typed instead of running the resolver.
    case(_base_catalogue(entries=[_emulator(declared_index=0), _emulator(declared_index=2)]),
         "are not 0..1", id="catalogue-declared-index-gap"),
    case(_base_catalogue(entries=[_emulator(declared_index=0), _emulator(declared_index=0)]),
         "are not 0..1", id="catalogue-declared-index-repeat"),
    case(_base_catalogue(entries=[_emulator(declared_index=None)]),
         "states no declared_index", id="catalogue-declared-entry-without-a-position"),
    case(_base_catalogue(entries=[_emulator()], caveats=DERIVED_CAVEATS),
         "is derived and still states a declared_index", id="catalogue-derived-entry-with-a-position"),
]

# The emulators a needs-installation verdict names (#717): a list there, null
# on every other verdict, each emulator once and beside an entry that runs it.
def _unresolved(*candidates: str, code: str = "system-ambiguous", status: str = "ambiguous") -> Vector:
    """A catalogue answer for pairs that named no single system, and the caveat saying why (#784 D44, D52)."""
    resolution = {
        "status": status,
        "system": None,
        "relation": None,
        "candidates": [{"system": _pair(key), "status": "declared"} for key in candidates],
        "translation": _projection(),
    }
    return _base_catalogue(entries=[], caveats=[{"code": code, "data": {}}], resolution=resolution)


def _conflict_projection() -> dict[str, Any]:
    """A translation of two known pairs that share no system."""
    projection = _projection()
    first = projection["pairs"][0]
    projection["pairs"] = [first, {**first, "source": "esde", "key": "cps1"}]
    conflicting = [{k: pair[k] for k in ("source", "key", "version")} for pair in projection["pairs"]]
    projection.update(intersection_status="conflict", intersection=[], conflict=conflicting)
    return projection


def _shared_catalogue(*, entry_system: Any = None, code: str = "system-unanimous", candidates: int = 2) -> Vector:
    """A catalogue answer several named systems give alike (#784 D62, D65): its entries name no system."""
    resolution = {
        "status": "unanimous",
        "system": None,
        "relation": None,
        "candidates": [{"system": _pair(key), "status": "declared"} for key in ("sfc", "snes")[:candidates]],
        "translation": _projection(),
    }
    return _base_catalogue(
        entries=[_emulator(system=entry_system)], caveats=[{"code": code, "data": {}}], resolution=resolution
    )


def _with_caveats(vector: Vector, caveats: list[dict[str, Any]]) -> Vector:
    """*vector*'s catalogue answer with *caveats* in place of its own."""
    vector["expected"]["catalogue"]["caveats"] = caveats
    return vector


# The cause a translation states for its one unknown pair (ScreenScraper 6).
_UNMAPPED_SS6 = {"code": "platform-unmapped", "data": {"source": "screenscraper", "key": "6"}}
AMBIGUOUS = [{"system": _pair("sfc"), "status": "declared"}, {"system": _pair("snes"), "status": "absent"}]
# How the system a question was asked about was resolved (#784 D44, D49), and the system argument's three forms.
RESOLUTION_CASES = [
    case(_base_catalogue(resolution={"system": _pair()}), "resolution must be exactly the fields",
         id="resolution-shape"),
    case(_base_catalogue(resolution={**_resolution(), "relation": None}),
         "states a relation exactly for a resolved system", id="resolution-system-without-relation"),
    case(_base_catalogue(resolution={**_resolution(), "status": "unknown", "system": None},
                         caveats=[{"code": "system-unknown", "data": {}}]),
         "states a relation exactly for a resolved system", id="resolution-relation-without-system"),
    case(_base_catalogue(resolution={**_resolution(), "relation": "relatedMatch"}),
         "resolution.relation must be one of", id="resolution-related-is-no-tier"),
    case(_base_catalogue(resolution={**_resolution(), "system": "gb"}),
         "resolution.system must be a {source, key} object", id="resolution-system-not-a-pair"),
    case(_base_catalogue(resolution={**_resolution(), "candidates": AMBIGUOUS}),
         "candidates lists two or more systems, exactly where the status is ambiguous or unanimous",
         id="resolution-candidates-beside-a-system"),
    case(_unresolved("sfc"),
         "candidates lists two or more systems, exactly where the status is ambiguous or unanimous", id="resolution-one-candidate"),
    case(_unresolved("sfc", "snes", status="unknown", code="system-unknown"),
         "candidates lists two or more systems, exactly where the status is ambiguous or unanimous",
         id="resolution-candidates-beside-unknown"),
    case(_unresolved(status="ambiguous"),
         "candidates lists two or more systems, exactly where the status is ambiguous or unanimous",
         id="resolution-ambiguous-without-candidates"),
    case(_unresolved("sfc", "snes", code="system-unknown"),
         "resolution is ambiguous and the answer does not state system-ambiguous",
         id="resolution-candidates-without-their-caveat"),
    case(_shared_catalogue(code="system-ambiguous"),
         "resolution is unanimous and the answer does not state system-unanimous",
         id="resolution-unanimous-without-its-caveat"),
    case(_with_caveats(_shared_catalogue(), [{"code": "system-unanimous", "data": {}}, {"code": "system-ambiguous", "data": {}}]),
         "resolution is unanimous and the answer also states system-ambiguous",
         id="resolution-unanimous-beside-system-ambiguous"),
    case(_with_caveats(_unresolved("sfc", "snes"), [{"code": "system-ambiguous", "data": {}}, {"code": "system-unanimous", "data": {}}]),
         "resolution is ambiguous and the answer states system-unanimous",
         id="resolution-ambiguous-beside-system-unanimous"),
    case(_shared_catalogue(candidates=1),
         "candidates lists two or more systems, exactly where the status is ambiguous or unanimous",
         id="resolution-unanimous-with-one-candidate"),
    case(_shared_catalogue(entry_system=_pair("sfc")),
         "an emulator names no system exactly in an answer whose resolution is unanimous",
         id="resolution-unanimous-entry-naming-a-system"),
    case(_base_catalogue(entries=[_emulator(system=None)]),
         "an emulator names no system exactly in an answer whose resolution is unanimous",
         id="resolution-resolved-entry-naming-no-system"),
    case(_base_launchable(installers=[{"emulator": "RPCS3", "entry": _installer_entry(system=None)}]),
         "an emulator names no system exactly in an answer whose resolution is unanimous",
         id="resolution-resolved-installer-entry-naming-no-system"),
    case(_base_catalogue(entries=[], resolution={**_resolution(), "status": "unknown", "system": None, "relation": None,
                                                 "translation": _projection("unknown", caveats=[_UNMAPPED_SS6])}),
         "resolution is unknown and the answer does not state system-unknown", id="resolution-none-without-why"),
    case(_base_catalogue(entries=[], caveats=[{"code": "system-unknown", "data": {}}],
                         resolution={**_resolution(), "status": "conflict", "system": None, "relation": None}),
         "resolution is conflict and the answer does not state system-pairs-conflict",
         id="resolution-conflict-without-its-caveat"),
    case(_base_catalogue(resolution={**_resolution(), "status": "named"}),
         "resolution.status must be one of", id="resolution-status-vocabulary"),
    case(_base_catalogue(entries=[], caveats=[{"code": "system-unknown", "data": {}}],
                         resolution={**_resolution(), "status": "unknown"}),
         "names a system exactly when its status is resolved", id="resolution-system-beside-unknown"),
    case(_base_catalogue(resolution={**_resolution(), "system": None, "relation": None}),
         "names a system exactly when its status is resolved", id="resolution-resolved-without-system"),
    case(_base_catalogue(resolution=None), "resolution is null exactly where the question named no system",
         id="resolution-null-on-a-question-naming-a-system"),
    case(_with(_base_firmware(), firmware_query={"kind": "system", "system": SYSTEM}),
         "resolution is null exactly where the question named no system", id="resolution-null-on-a-firmware-system"),
    case(_base_firmware(resolution=_resolution()),
         "resolution is null exactly where the question named no system", id="resolution-on-a-firmware-core"),
    case(_base_catalogue(entries=[], caveats=[{"code": "system-ambiguous", "data": {}}],
                         resolution={"status": "ambiguous", "system": None, "relation": None,
                                     "translation": _projection(),
                                     "candidates": [{**AMBIGUOUS[0], "status": "here"}, AMBIGUOUS[1]]}),
         "candidates[].status must be one of", id="resolution-candidate-status"),
    case(_base_catalogue(entries=[], caveats=[{"code": "system-ambiguous", "data": {}}],
                         resolution={"status": "ambiguous", "system": None, "relation": None,
                                     "translation": _projection(), "candidates": [AMBIGUOUS[0], AMBIGUOUS[0]]}),
         "candidates names each system once", id="resolution-candidate-twice"),
    case(_base_catalogue(resolution={**_resolution(), "relation": "broadMatch"}),
         "names candidates or a relation other than exactMatch without an agreed translation",
         id="resolution-tier-without-the-table"),
    case(_base_catalogue(resolution={**_resolution(), "relation": "broadMatch",
                                     "translation": _projection("unknown", caveats=[_UNMAPPED_SS6])}),
         "names candidates or a relation other than exactMatch without an agreed translation",
         id="resolution-tier-beside-an-unknown-translation"),
    case(_base_catalogue(entries=[], caveats=[{"code": "system-ambiguous", "data": {}}],
                         resolution={"status": "ambiguous", "system": None, "relation": None, "translation": None,
                                     "candidates": AMBIGUOUS}),
         "names candidates or a relation other than exactMatch without an agreed translation",
         id="resolution-candidates-without-the-table"),
    case(_base_catalogue(resolution={**_resolution(), "translation": _conflict_projection()}),
         "resolution is resolved beside a table conflict", id="resolution-system-beside-a-table-conflict"),
    case(_base_catalogue(entries=[], caveats=[{"code": "system-unknown", "data": {}}],
                         resolution={**_resolution(), "status": "unknown", "system": None, "relation": None,
                                     "translation": _conflict_projection()}),
         "resolution is unknown beside a table conflict", id="resolution-unknown-beside-a-table-conflict"),
    case(_base_launchable(resolution={"system": None}), "resolution must be exactly the fields",
         id="resolution-shape-on-launchable"),
    case(_base_platform_ids(resolution=_resolution("cps2")), "answers for another system than its resolution names",
         id="platform-ids-resolution-names-another-system"),
    case(_base_platform_ids(system=None, resolution={**_resolution(), "status": "conflict", "system": None,
                                                      "relation": None},
                            caveats=[{"code": "system-pairs-conflict", "data": {}}]),
         "names no system and still states its status or tags", id="platform-ids-unresolved-with-a-status"),
    case(_base_rom_locations(placements=[{"system": _pair(), "placement": _rom_placement(resolution=_resolution("gba"))}]),
         "is resolved to another system", id="rom-locations-placement-resolved-elsewhere"),
    case(_base_systems(systems=[_pair(), _pair()]), "expected.systems names a system more than once",
         id="systems-repeated"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(system="_unknown")])]),
         "a requirement's system is '_unknown' exactly where nothing names it", id="requirement-unknown-named-by-a-source"),
    case(_with(_base_launchable(), launchable_query={"system": ["esde"], "content_path": ROM}),
         "must be a non-empty name, a [source, key(, version)] pair", id="query-system-half-a-pair"),
    case(_with(_base_launchable(), launchable_query={"system": [["esde", "gb"], ["esde"]], "content_path": ROM}),
         "must be a non-empty name, a [source, key(, version)] pair", id="query-system-list-with-half-a-pair"),
    case(_with(_base_launchable(), launchable_query={"system": [], "content_path": ROM}),
         "must be a non-empty name, a [source, key(, version)] pair", id="query-system-empty-list"),
]


LAUNCHABLE_CASES = [
    case(_base_launchable(verdict="unknown"),
         "installers travels with 'needs-installation' alone", id="launchable-installers-off-their-verdict"),
    case(_base_launchable(installers=None),
         "installers must be a list on 'needs-installation'", id="launchable-installers-null-on-their-verdict"),
    case(_base_launchable(installers=[{"emulator": "RPCS3"}]),
         "each installer must be exactly the fields", id="launchable-installer-shape"),
    case(_base_launchable(installers=[{"emulator": "", "entry": None}]),
         "an installer's emulator must be a non-empty token, named once", id="launchable-installer-empty-token"),
    case(_base_launchable(installers=[{"emulator": "RPCS3", "entry": None}, {"emulator": "RPCS3", "entry": None}]),
         "an installer's emulator must be a non-empty token, named once", id="launchable-installer-repeated"),
    case(_base_launchable(installers=[{"emulator": "RPCS3", "entry": _emulator()}]),
         "an installer's entry must run the emulator it is named for", id="launchable-installer-entry-elsewhere"),
    case(_base_launchable(installers=[{"emulator": "RPCS3", "entry": _installer_entry(label="")}]),
         "emulator label must be a non-empty string", id="launchable-installer-entry-invalid"),
    case(_base_launchable(boots={"file": BOOT_FILE, "disc_root": None}),
         "boots travels with a 'launchable' or 'unestablished' verdict about an entry",
         id="launchable-boots-off-their-verdict"),
    case(_base_launchable(verdict="launchable", installers=None, boots={"file": BOOT_FILE, "disc_root": None}),
         "boots travels with a 'launchable' or 'unestablished' verdict about an entry",
         id="launchable-boots-without-an-entry"),
    case(_base_launchable(verdict="entry-not-accepted", installers=None, entry=_installer_entry(),
                          boots={"file": BOOT_FILE, "disc_root": None}),
         "boots travels with a 'launchable' or 'unestablished' verdict about an entry",
         id="launchable-boots-on-a-refusal"),
    case(_base_launchable(verdict="launchable", installers=None),
         "expected.launchable.entry must be stated on a 'launchable' verdict", id="launchable-take-without-its-entry"),
    case(_base_launchable(verdict="unknown", installers=None, entry=_installer_entry()),
         "expected.launchable.entry travels with", id="launchable-entry-off-its-verdicts"),
    case(_launchable_boot(boots={"file": BOOT_FILE}),
         "expected.launchable.boots must be exactly the fields", id="launchable-boots-shape"),
    case(_launchable_boot(boots={"file": "Game.ps3/EBOOT.BIN", "disc_root": None}),
         "boots.file must be an absolute path", id="launchable-boots-relative-file"),
    case(_launchable_boot(boots={"file": BOOT_FILE, "disc_root": ""}),
         "boots.disc_root must be an absolute path or null", id="launchable-boots-empty-root"),
    case(_base_launchable(opens=[OPENED]),
         "opens travels with a verdict about an entry alone", id="launchable-opens-off-their-verdict"),
    case(_base_launchable(verdict="launchable", installers=None, opens=[OPENED]),
         "opens travels with a verdict about an entry alone", id="launchable-opens-without-an-entry"),
    case(_launchable_boot(opens={"path": OPENED["path"]}),
         "opens must be a list or null", id="launchable-opens-not-a-list"),
    case(_launchable_boot(opens=[{**OPENED, "kind": "file"}]),
         "each expected.launchable.opens entry must be exactly the fields", id="launchable-opens-shape"),
    case(_launchable_boot(opens=[{**OPENED, "by": "Game.cue"}]),
         "opens.by must be an absolute path", id="launchable-opens-relative-by"),
    case(_launchable_boot(opens=[{**OPENED, "how": "guessed"}]),
         "opens.how must be one of", id="launchable-opens-how"),
    case(_launchable_boot(opens=[{**OPENED, "present": "yes"}]),
         "opens.present must be true, false or null", id="launchable-opens-present"),
]

SYSTEMS_CASES = [
    case(_vector({"systems": []}, installed=True, systems_query={}),
         "expected.systems must be", id="systems-not-object"),
    case(_base_systems(systems="gb"), "expected.systems.systems must be a list", id="systems-not-list"),
    case(_base_systems(systems=[""]), "each expected.systems system must be a {source, key} object",
         id="systems-empty-name"),
    case(_base_systems(caveats=[{"code": "emulator-catalogue-unavailable", "data": {}}]),
         "states systems and", id="systems-and-unread"),
]

UNREAD_CATALOGUE = [{"code": "emulator-catalogue-unreadable", "data": {}}]
ROM_LOCATIONS_CASES = [
    case(_base_rom_locations(sources=[]), "expected.rom_locations must be exactly the fields",
         id="rom-locations-stray-key"),
    case(_base_rom_locations(placements={}), "expected.rom_locations.placements must be a list",
         id="rom-locations-placements-not-list"),
    case(_base_rom_locations(placements=[{"system": SYSTEM}]),
         "each expected.rom_locations entry must be exactly the fields", id="rom-locations-entry-without-placement"),
    case(_base_rom_locations(placements=[{"system": "", "placement": _rom_placement()}]),
         "rom_locations entry's system must be a {source, key} object", id="rom-locations-empty-system"),
    case(_base_rom_locations(placements=[{"system": _pair(), "placement": _rom_placement(dir=None)}]),
         "expected.rom_locations[('esde', 'gb')] resolved no dir and states no caveat",
         id="rom-locations-silent-placement"),
    case(_base_rom_locations(placements=[{"system": _pair(), "placement": _rom_placement(physical_dir=f"{HOME}/x",
                                                                                         dir=None)}]),
         "expected.rom_locations[('esde', 'gb')].physical_dir without a dir", id="rom-locations-physical-without-dir"),
    case(_base_rom_locations(placements=[{"system": _pair(), "placement": _rom_placement()}] * 2),
         "names a system more than once", id="rom-locations-repeated-system"),
    case(_base_rom_locations(caveats=[{"code": "nope", "data": {}}]),
         "caveat code must be one of", id="rom-locations-unknown-code"),
    case(_base_rom_locations(caveats=UNREAD_CATALOGUE),
         "expected.rom_locations states systems and", id="rom-locations-systems-and-unread"),
    case(_vector({"rom_locations": {"placements": [], "caveats": UNREAD_CATALOGUE}}, rom_locations_query={}),
         "a resolver expectation needs a detected installation", id="rom-locations-nothing-detected"),
    case(_base_rom_locations() | {"input": {"home": HOME, "files": {f"{HOME}/marker": ""},
                                            "rom_locations_query": "x"}},
         "input.rom_locations_query keys must be a subset", id="rom-locations-query-not-object"),
    case(_with(_base_rom_locations(), rom_locations_query={"system": SYSTEM}),
         "input.rom_locations_query keys must be a subset", id="rom-locations-query-stray"),
    case(_with(_base_rom_locations(), rom_locations_query={"installation": "nope"}),
         "input.rom_locations_query.installation must be one of", id="rom-locations-query-unknown-handle"),
    case(_vector({"rom_locations": {"placements": [], "caveats": UNREAD_CATALOGUE}}, installed=True),
         "rom_locations_query and rom_locations expectation", id="pair-rom-locations"),
]

# Issue #785: the translation is asserted in its projection, and the answer
# states platform-unmapped (or platform-source-unknown) exactly when its pair is unknown.
UNMAPPED = {"code": "platform-unmapped", "data": {"source": "screenscraper", "key": "6"}}
PLATFORM_SYSTEMS_CASES = [
    case(_base_platform_systems(translation=_projection(conflict=[{"source": "esde", "key": "gb", "version": None}])),
         "conflict names pairs exactly when", id="platform-systems-conflict-without-status"),
    case(_base_platform_systems(caveats=[UNMAPPED]),
         "states the translation's own caveat for every unknown pair", id="platform-systems-known-and-unmapped"),
    case(_base_platform_systems(translation=_projection("unknown")),
         "every unknown pair states the one caveat of its cause", id="platform-systems-unknown-not-unmapped"),
    case(_base_platform_systems(translation=_projection("unknown", caveats=[UNMAPPED]), caveats=[UNMAPPED]),
         "matches nothing unless the pairs agree on a system", id="platform-systems-unknown-with-matches"),
    case(_base_platform_systems(translation=_projection(intersection=[{"source": "esde", "status": "keys", "keys": [{"key": "cps1", "relation": "closeMatch"}]}])),
         "relation one of", id="platform-systems-foreign-relation"),
    case(_base_platform_systems(translation=_projection(intersection=[{"source": "mobygames", "status": "none", "keys": []}])),
         "is not a source of the platform table", id="platform-systems-foreign-source"),
    case(_base_platform_systems(translation=_projection(intersection=[{"source": "esde", "status": "none", "keys": []}])),
         "must list every source of the table", id="platform-systems-missing-source"),
    case(_base_platform_systems(matches=[{"system": _pair("nes"), "status": "declared", "platforms": ["nes"], "tags_source": "catalogue"}]),
         "matches {'source': 'esde', 'key': 'nes'}, which the translation does not name",
         id="platform-systems-match-the-translation-names-not"),
    case(_base_platform_systems(translation=_with_exact_tag("cps1"), matches=[{"system": _pair("cps1-hack"), "status": "disabled", "platforms": ["cps1"], "tags_source": "catalogue"}]),
         "matches {'source': 'esde', 'key': 'cps1-hack'}, which the translation does not name",
         id="platform-systems-disabled-match-by-tag"),
    case(_base_platform_ids(caveats=[{"code": "platform-unmapped", "data": {"source": "esde", "key": "cps1"}}]),
         "states the translation's own caveat for every unknown pair", id="platform-ids-known-and-unmapped"),
    case(_base_platform_ids(translation=_projection("unknown")),
         "every unknown pair states the one caveat of its cause", id="platform-ids-unknown-not-unmapped"),
]

def _unknown_pair(
    source: str, key: str, code: str, version: str | None = None, stated_key: str | None = None, **data: Any
) -> Vector:
    """A forward answer to one unknown pair, stating *code* as its cause inside the translation and outside it.

    The caveat names *stated_key* where one is given, and the pair's own key otherwise.
    """
    projection = _projection("unknown")
    projection["pairs"][0].update(source=source, key=key, version=version)
    caveat = {"code": code, "data": {"source": source, "key": key if stated_key is None else stated_key, **data}}
    projection["caveats"] = [caveat]
    return _base_platform_systems(translation=projection, matches=[], caveats=[caveat])


SS_6 = {"source": "screenscraper", "key": "6"}
ESDE_CPS1 = {"source": "esde", "key": "cps1"}


def _meeting_through_parts(
    named: Any, *, lifted: bool = True, conflict: bool = False, data: Any = None, times: int = 1
) -> Vector:
    """A forward answer to two known pairs, screenscraper/6 and esde/cps1, stating that they meet through parts or
    overlaps.

    The caveat names *named* (or carries *data*), is lifted onto the answer unless *lifted* is false, and rides
    a conflict instead of an agreed intersection where *conflict* is true.
    """
    projection = _projection()
    first = projection["pairs"][0]
    projection["pairs"] = [first, {**first, **ESDE_CPS1}]
    if conflict:
        conflicting = [{k: pair[k] for k in ("source", "key", "version")} for pair in projection["pairs"]]
        projection.update(intersection_status="conflict", intersection=[], conflict=conflicting)
    pairs = {"sources": [p["source"] for p in named or ()], "keys": [p["key"] for p in named or ()]}
    caveat = {"code": "platform-parts-unestablished", "data": pairs if data is None else data}
    projection["caveats"] = [caveat] * times
    return _base_platform_systems(
        translation=projection, matches=[] if conflict else MATCHES_CPS1, caveats=[caveat] * times if lifted else []
    )


# #784 D31, D32, D35: each unknown pair states the one caveat of its cause, and a version on a bare
# folder pair says it was not applied.
CAUSE = "every unknown pair states the one caveat of its cause"
PLATFORM_CAUSE_CASES = [
    case(_unknown_pair("romm", "bubble", "platform-unmapped"), CAUSE, id="platform-excluded-key-stated-unmapped"),
    case(_unknown_pair("romm", "dc", "platform-excluded", reason="r"), CAUSE, id="platform-unmapped-key-stated-excluded"),
    case(_unknown_pair("mobygames", "1", "platform-unmapped"), CAUSE, id="platform-unknown-source-stated-unmapped"),
    case(_unknown_pair("mobygames", "1", "platform-source-unknown", stated_key="2", sources=validate_vectors.PLATFORM_SOURCES),
         CAUSE, id="platform-unknown-source-stated-for-another-key"),
    case(_unknown_pair("folder", "nowhere", "platform-unmapped", version="1.0"),
         "a version on a bare folder pair is stated as not applied", id="platform-folder-version-unstated"),
    case(_base_platform_systems(vocabulary="screenscraper", value="6"),
         "must carry exactly", id="platform-asked-pair-echoed-beside-the-translation"),
]

# #784 D40: pairs that meet only through parts or overlaps say so once, naming the known pairs that do, in pair order,
# and the outer answer repeats it.
PARTS = "platform-parts-unestablished names, as {sources, keys}, at least two known pairs"
PLATFORM_PARTS_CASES = [
    case(_meeting_through_parts([SS_6]), PARTS, id="platform-parts-name-one-pair"),
    case(_meeting_through_parts([ESDE_CPS1, SS_6]), PARTS, id="platform-parts-out-of-pair-order"),
    case(_meeting_through_parts([SS_6, {"source": "esde", "key": "gb"}]), PARTS, id="platform-parts-name-an-unasked-pair"),
    # Zipped, the first two would name both pairs; the third source has no key, so the lists do not pair up.
    case(_meeting_through_parts(None, data={"sources": ["screenscraper", "esde", "esde"], "keys": ["6", "cps1"]}),
         PARTS, id="platform-parts-lists-of-two-lengths"),
    case(_meeting_through_parts(None, data={"sources": ["screenscraper", "esde"], "keys": ["6", "cps1"], "rows": []}),
         PARTS, id="platform-parts-carry-more-than-the-pairs"),
    case(_meeting_through_parts([SS_6, ESDE_CPS1], times=2),
         "is stated once, and only for pairs that agree on a system", id="platform-parts-stated-twice"),
    case(_meeting_through_parts([SS_6, ESDE_CPS1], conflict=True),
         "is stated once, and only for pairs that agree on a system", id="platform-parts-on-a-conflict"),
    case(_meeting_through_parts([SS_6, ESDE_CPS1], lifted=False),
         "states the translation's own caveat for every unknown pair and for pairs meeting through parts or overlaps",
         id="platform-parts-not-lifted"),
]


AGGREGATE_CASES = [
    case(_base_aggregate(answers={}), "expected.aggregate must be a list", id="aggregate-not-list"),
    case(_base_aggregate(answers=[{"installation": dict(INSTALLATION)}]),
         "each aggregate answer must be exactly the fields", id="aggregate-answer-missing-field"),
    case(_base_aggregate(answers=[]),
         "must answer for exactly the detected installations", id="aggregate-drops-an-installation"),
    case(
        # Each answer is held to the shape its own question has: a placement
        # where the catalogue question answers is not a near-miss, it is a
        # different answer type riding under the wrong label.
        _vector(
            {"aggregate": [{"installation": dict(INSTALLATION), "answer": _placement()}]},
            installed=True,
            aggregate_query={"question": "emulators_for", "system": SYSTEM},
        ),
        "expected.catalogue must be",
        id="aggregate-answer-held-to-its-questions-shape",
    ),
]

FIRMWARE_SHAPE_CASES = [
    case(_vector({"firmware": {**_firmware(), "stray": 1}}, installed=True,
                 firmware_query={"kind": "core", "core_so": CORE_SO}),
         "firmware must be exactly the fields", id="firmware-stray-field"),
    case(_base_firmware(root=""), "firmware.root must be null or a non-empty string", id="firmware-empty-root"),
    case(_base_firmware(hash_checked="no"), "firmware.hash_checked must be a boolean", id="firmware-hash-checked-type"),
    case(_base_firmware(cores={}), "firmware.cores and firmware.unclaimed must be lists", id="firmware-cores-not-list"),
    case(_base_firmware(unclaimed={}), "firmware.cores and firmware.unclaimed must be lists",
         id="firmware-unclaimed-not-list"),
    case(_base_firmware(root=None), "without a root there is nothing to resolve against",
         id="firmware-rootless-with-cores"),
    case(_base_firmware(cores=[_core(declaration="absent", requirements=[], requirements_met=None,
                                     caveats=[{"code": "firmware-declaration-unknown", "data": {}}])],
                        caveats=[]),
         "with no core declaration read, the answer must carry one of", id="firmware-nothing-read-unstated"),
    case(_base_firmware(caveats=[{"code": "system-unknown", "data": {}}]),
         "'system-unknown' means nothing covers the identifier", id="firmware-system-unknown-with-cores"),
    case(_base_firmware(cores=[], caveats=[{"code": "system-unknown", "data": {}},
                                           {"code": "info-path-unresolved", "data": {}}]),
         "which an answer that could not read the enumeration may never say",
         id="firmware-system-unknown-while-blind"),
]

FIRMWARE_CORE_CASES = [
    case(_base_firmware(cores=[{**_core(), "stray": 1}]),
         "each firmware core must be exactly the fields", id="core-stray-field"),
    case(_base_firmware(cores=[_core(core_so="")]),
         "firmware core core_so must be null or a non-empty string", id="core-empty-so"),
    case(_base_firmware(cores=[_core(emulator="")]),
         "firmware core emulator must be null or a non-empty string", id="core-empty-identity"),
    case(_base_firmware(cores=[_core(emulator=None)]),
         "the core a launch loads is what identifies it", id="core-identity-missing"),
    case(_base_firmware(cores=[_core(declared_index="0")]),
         "firmware core declared_index must be null or an integer >= 0", id="core-declared-index-type"),
    case(_base_firmware(cores=[_core(declared_index=-1)]),
         "firmware core declared_index must be null or an integer >= 0", id="core-declared-index-negative"),
    case(_base_firmware(cores=[_core(label="")]),
         "firmware core label must be null or a non-empty string", id="core-empty-label"),
    case(_base_firmware(cores=[_core(core_so=None, label=None, requirements=[])]),
         "an emulator with neither a core nor a catalogue label", id="core-unidentifiable"),
    case(_base_firmware(cores=[_core(declaration="nope")]),
         "firmware core declaration must be one of", id="core-declaration-unknown"),
    case(_base_firmware(cores=[_core(locating="by-vibes")]),
         "firmware core locating must be one of", id="core-locating-unknown"),
    # The one closed vocabulary on a core with no null in it: `unestablished`
    # is how "nobody read a source" is stated, so a null here would be a second
    # spelling of it that no answer produces.
    case(_base_firmware(cores=[_core(locating=None)]),
         "the field is never null", id="core-locating-null"),
    case(_base_firmware(cores=[_core(requirements={})]),
         "firmware core requirements must be a list", id="core-requirements-not-list"),
    case(_base_firmware(cores=[_core(declaration="absent", requirements_met=None)]),
         "a core atlas could not read declares nothing", id="core-unread-with-requirements"),
    case(_base_firmware(cores=[_core(declaration="absent", requirements=[], requirements_met=None)],
                        caveats=[{"code": "no-firmware-declaration", "data": {}}]),
         "an unexplained list reads as 'needs nothing'", id="core-unread-without-caveat"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(core_so="other.so")])]),
         "a requirement must name the core it is listed under", id="requirement-names-other-core"),
    case(_base_firmware(cores=[_core(requirements_met="no")]),
         "firmware core requirements_met must be true, false, or null", id="core-met-type"),
    case(_base_firmware(cores=[_core(requirements_met=True)]),
         "requirements_met must be", id="core-met-overclaims"),
    # The two the bound still holds on a block whose system term is dropped: a
    # required file demonstrably not in place answers false, and a required
    # file nobody judged may not answer true — neither a verdict the missing
    # term could overturn. The two cases under them are about the declaration
    # instead, where no term is missing at all: one that is never judged, and
    # the packaged one's empty list.
    case(_base_firmware(cores=[_two_system_core(requirements=[_requirement(system_source="override",
                                                                           need="optional"),
                                                              _gba_requirement()],
                                                requirements_met=None)]),
         "requirements_met must be False for this core", id="two-system-need-false-is-still-derived"),
    case(_base_firmware(cores=[_two_system_core(requirements=[_requirement(system_source="override",
                                                                           need="optional"),
                                                              _gba_requirement(found="file", present=True,
                                                                               identity=_identity(),
                                                                               checked="unchecked",
                                                                               satisfied=None)],
                                                requirements_met=True)]),
         "must be null or false for this core", id="two-system-need-never-true-out-of-ignorance"),
    case(_base_firmware(cores=[_core(declaration="absent", requirements=[], requirements_met=False,
                                     caveats=[{"code": "firmware-declaration-unknown", "data": {}}])]),
         "requirements_met must be None for this core", id="unjudged-declaration-with-a-verdict"),
    # A card with no requirement established nothing — an empty packaged list
    # is never the all-clear an empty read one is.
    case(_base_firmware(cores=[_core(declaration="packaged", requirements=[], requirements_met=True,
                                     caveats=[{"code": "firmware-packaged-declaration",
                                               "data": {"core_so": CORE_SO}}])]),
         "requirements_met must be None for this core", id="empty-packaged-list-is-not-an-all-clear"),
    # A packaged card whose own search ran to the end and kept nothing states
    # the system it searched for over an empty list, and that absence is a
    # demonstration: the verdicts beside it are false, never left unsaid.
    case(_base_firmware(cores=[_search_absence_core(requirements_met=None, system_firmware_met=False)]),
         "requirements_met must be False for this core", id="a-search-absence-folds-into-the-verdict"),
    case(_base_firmware(cores=[_search_absence_core(requirements_met=False, system_firmware_met=None)]),
         "system_firmware_met must be False for this core", id="a-search-absence-is-a-console-false"),
    # Every other declaration still has no system to state anything about
    # once its requirement list is empty.
    case(_base_firmware(cores=[_core(declaration="read", requirements=[], requirements_met=True,
                                     system_firmware="runs-without-firmware", system_firmware_met=True)]),
         "this core names none", id="a-stated-state-over-no-requirement-outside-a-card"),
    # The console-level verdict is derived the same way: null wherever the need
    # is not established, the system-level reading wherever it is, and on a
    # block whose reading cannot be recomputed still never a false the verdict
    # beside it does not fold in.
    case(_base_firmware(cores=[_core(system_firmware_met="no")]),
         "firmware core system_firmware_met must be true, false, or null", id="console-met-type"),
    case(_base_firmware(cores=[_core(system_firmware_met=False)]),
         "system_firmware_met must be None for this core", id="console-met-on-an-unrecorded-system"),
    case(_base_firmware(cores=[_core(system_firmware="open", system_firmware_met=True)]),
         "system_firmware_met must be None for this core", id="console-met-on-an-open-system"),
    case(_base_firmware(cores=[_core(system_firmware="cannot-run-without-firmware",
                                     requirements=[_requirement(need="optional")])]),
         "system_firmware_met must be False for this core", id="console-met-is-derived"),
    case(_base_firmware(hash_checked=True,
                        cores=[_two_system_core(
                            requirements=[_requirement(system_source="override", need="optional",
                                                       found="file", present=True, identity=_identity(),
                                                       checked="verified", satisfied=True),
                                          _gba_requirement(need="optional")],
                            requirements_met=True, system_firmware_met=False)]),
         "so requirements_met must be false", id="console-met-false-is-folded-in"),
    case(_base_firmware(cores=[_core(refused={})]), "firmware core refused must be a list", id="core-refused-not-list"),
    case(_base_firmware(cores=[_core(refused=[{"declared": "x", "need": "required"}])]),
         "each refused declaration must be exactly the fields", id="refused-missing-field"),
    case(_base_firmware(cores=[_core(refused=[{"declared": "", "need": "required",
                                               "reason": "firmware-root-unusable"}],
                                     caveats=[{"code": "firmware-root-unusable", "data": {}}])]),
         "a refused declaration must state what was declared", id="refused-empty-declared"),
    case(_base_firmware(cores=[_core(refused=[{"declared": "x", "need": "nope",
                                               "reason": "firmware-root-unusable"}],
                                     caveats=[{"code": "firmware-root-unusable", "data": {}}])]),
         "a refused declaration's need must be one of", id="refused-need-unknown"),
    case(_base_firmware(cores=[_core(refused=[{"declared": "x", "need": "required", "reason": "nope"}],
                                     caveats=[{"code": "firmware-root-unusable", "data": {}}])]),
         "a refusal must say which fact it rests on", id="refused-reason-unknown"),
    case(_base_firmware(cores=[_core(refused=[{"declared": "x", "need": "required",
                                               "reason": "firmware-root-unusable"}],
                                     caveats=[{"code": "no-core", "data": {}}])]),
         "a refusal's reason must be stated as a caveat on the same core", id="refused-reason-unstated"),
    # The same rule, reached with no caveats at all — and this is why a separate
    # emptiness rule ("a refused declaration must be stated, or the file
    # vanishes from the answer") cannot fire and was deleted: a non-empty
    # `refused` runs that loop at least once, and the loop demands a caveat
    # whose code IS the refusal's reason, so an empty caveat list is refused
    # here, one item in, every time.
    case(_base_firmware(cores=[_core(refused=[{"declared": "x", "need": "required",
                                               "reason": "firmware-root-unusable"}])]),
         "a refusal's reason must be stated as a caveat on the same core", id="refused-with-no-caveats-at-all"),
]

REQUIREMENT_CASES = [
    case(_base_firmware(cores=[_core(requirements=[{**_requirement(), "stray": 1}])]),
         "each firmware requirement must be exactly the fields", id="requirement-stray-field"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(system="")])]),
         "firmware requirement system must be a {source, key} object", id="requirement-empty-system"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(need="nope")], requirements_met=None)]),
         "firmware requirement need must be one of", id="requirement-need-unknown"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(system_source="nope")])]),
         "firmware requirement system_source must be one of", id="requirement-system-source-unknown"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(system_source="none")])]),
         "a requirement's system is '_unknown' exactly where nothing names it",
         id="requirement-none-source-named-system"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(path="/elsewhere/gb_bios.bin")])]),
         "must be the absolute destination under the root", id="requirement-path-outside-root"),
    # A link leading out of the root admits the one target its statement
    # names, and nothing beside it.
    case(_base_firmware(cores=[_core(
        requirements=[_requirement(path="/elsewhere/gb_bios.bin")],
        caveats=[{"code": "firmware-file-linked-outside-root",
                  "data": {"core_so": CORE_SO, "link": f"{BIOS}/gb_bios.bin", "target": "/store/gb_bios.bin"}}],
    )]), "must be the absolute destination under the root", id="requirement-path-outside-root-another-link"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(path=f"{BIOS}/../bios/gb_bios.bin")])]),
         "must be normalized", id="requirement-path-unnormalized"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(declared="sub/other.bin")])]),
         "file_name must be the name the core spelled", id="requirement-file-name-mismatch"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="nope")])]),
         "firmware requirement found must be one of", id="requirement-found-unknown"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(present=True)])]),
         "the requirement's present must be", id="requirement-present-contradicts-found"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(identity={"md5": "x"})])]),
         "must be exactly the fields", id="requirement-identity-shape"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(identity=_identity(md5=""))])]),
         "md5 must be a non-empty string", id="requirement-identity-empty-md5"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(identity=_identity(size=-1))])]),
         "size must be a non-negative integer", id="requirement-identity-negative-size"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(identity=_identity(kind="zip"))])]),
         "kind must be one of", id="requirement-identity-kind-unknown"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(satisfied="no")], requirements_met=None)]),
         "satisfied must be true, false, or null", id="requirement-satisfied-type"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(checked="verified")], requirements_met=None)]),
         "nothing is there to check, so checked must be null", id="requirement-absent-but-checked"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(satisfied=None)], requirements_met=None)]),
         "the requirement's satisfied must be", id="requirement-missing-satisfied-null"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="inaccessible", present=None,
                                                                satisfied=False)], requirements_met=False)]),
         "the requirement's satisfied must be", id="requirement-inaccessible-satisfied"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True, checked="nope",
                                                                satisfied=None)], requirements_met=None)]),
         "firmware requirement checked must be one of", id="requirement-checked-unknown"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="directory", present=True,
                                                                checked="verified", satisfied=True)],
                                     requirements_met=True)]),
         "a directory at the destination is checked='unknown'", id="requirement-directory-verdict"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(declared_kind="folder")])]),
         "declared_kind must be one of", id="requirement-declared-kind-unknown"),
    # A file where the core lists a folder reaches nothing, and that is
    # established — the all-clear a file with no packaged identity would
    # otherwise carry is exactly what this rule refuses.
    case(_base_firmware(cores=[_core(requirements=[_requirement(declared_kind="directory", found="file",
                                                                present=True, checked="unknown",
                                                                satisfied=True)],
                                     requirements_met=True)]),
         "a file where the core opens a folder", id="requirement-file-at-a-folder-declaration"),
    # A folder the core lists is satisfied only by an image the core's own
    # header check passed, and that check is a content read — so true without
    # a content check is a verdict the run could never have reached.
    case(_base_firmware(cores=[_core(requirements=[_requirement(declared_kind="directory", found="directory",
                                                                present=True, checked="unknown",
                                                                satisfied=True)],
                                     requirements_met=True)]),
         "without a content check nothing was read", id="requirement-folder-satisfied-without-hashing"),
    # A directory where the core reads a FILE is in the way and establishes
    # nothing either way; only a folder declaration's directory carries a verdict.
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="directory", present=True,
                                                                checked="unknown", satisfied=False)],
                                     requirements_met=False)]),
         "a directory where the core reads a file establishes nothing",
         id="requirement-obstructing-directory-with-a-verdict"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True, checked="unchecked",
                                                                satisfied=None)], requirements_met=None)]),
         "with no known identity, checked must be one of",
         id="requirement-no-identity-not-unknown"),
    # The other half of that rule: bytes nobody read cannot be the bytes the
    # emulator's table does not know.
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True,
                                                                checked="unrecognised", satisfied=None)],
                                     requirements_met=None)]),
         "says the bytes were asked for", id="requirement-unrecognised-without-hashing"),
    # Its sibling: bytes that did not come back were still asked for, which a
    # run without a content check never did.
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True,
                                                                checked="unread", satisfied=None)],
                                     requirements_met=None)]),
         "says the bytes were asked for", id="requirement-unread-without-hashing"),
    # The stat-cheap failure: it needs no hash check, and it may not carry an
    # identity, because nothing was ever looked up for it.
    case(_base_firmware(hash_checked=True,
                        cores=[_core(requirements=[_requirement(found="file", present=True,
                                                                identity=_identity(),
                                                                checked="refused", satisfied=False)],
                                     requirements_met=False)]),
         "'refused' carries no identity", id="requirement-refused-with-an-identity"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True, identity=_identity(),
                                                                checked="verified", satisfied=True)],
                                     requirements_met=True)]),
         "without hash checking a known identity can only be", id="requirement-verdict-without-hashing"),
    case(_base_firmware(hash_checked=True,
                        cores=[_core(requirements=[_requirement(found="file", present=True, identity=_identity(),
                                                                checked="mismatch", satisfied=True)],
                                     requirements_met=True)]),
         "a file whose bytes are known to be wrong is never satisfied", id="requirement-mismatch-satisfied"),
    case(_base_firmware(hash_checked=True,
                        cores=[_core(requirements=[_requirement(found="file", present=True, identity=_identity(),
                                                                checked="not-comparable", satisfied=None)],
                                     requirements_met=None)]),
         "only an archive identity can be 'not-comparable'", id="requirement-not-comparable-over-a-dump"),
    case(_base_firmware(hash_checked=True,
                        cores=[_core(requirements=[_requirement(found="file", present=True,
                                                                identity=_identity(kind="archive"),
                                                                checked="not-comparable", satisfied=True)],
                                     requirements_met=True)]),
         "'not-comparable' establishes nothing", id="requirement-not-comparable-satisfied"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True, checked="unknown",
                                                                satisfied=None)], requirements_met=None)]),
         "satisfied by being in place under the right name", id="requirement-unknown-verdict-wrong"),
    # The pair the read failure used to hide in: over a FILE it is refused
    # outright now, because `unread` carries that fact and a shape is not a file.
    case(_base_firmware(hash_checked=True,
                        cores=[_core(requirements=[_requirement(found="file", present=True,
                                                                identity=_identity(),
                                                                checked="unknown", satisfied=None)],
                                     requirements_met=None)]),
         "cannot be 'unknown'", id="requirement-unknown-beside-an-identity"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True, identity=_identity(),
                                                                checked="unchecked", satisfied=True)],
                                     requirements_met=True)]),
         "an identity that exists and was not verified is not an all-clear", id="requirement-unchecked-satisfied"),
    # 'unchecked' is the answer of a run that never asked for the bytes, so a
    # hash-checked run cannot carry it — whichever shape it stands on.
    case(_base_firmware(hash_checked=True,
                        cores=[_core(requirements=[_requirement(found="file", present=True, identity=_identity(),
                                                                checked="unchecked", satisfied=None)],
                                     requirements_met=None)]),
         "'unchecked' says nobody asked for the bytes",
         id="requirement-unchecked-with-identity-on-a-hash-checked-run"),
    case(_base_firmware(hash_checked=True,
                        cores=[_core(requirements=[_requirement(file_name="scph70004.bin",
                                                                path=f"{BIOS}/pcsx2/bios/scph70004.bin",
                                                                declared="pcsx2/bios", found="file", present=True,
                                                                checked="unchecked", satisfied=None)],
                                     requirements_met=None,
                                     caveats=[{"code": "firmware-image-configured",
                                               "data": {"core": "pcsx2", "key": "pcsx2_bios",
                                                        "name": "scph70004.bin",
                                                        "options_file": "/config/retroarch-core-options.cfg"}}])]),
         "'unchecked' says nobody asked for the bytes",
         id="requirement-named-inside-a-folder-unchecked-on-a-hash-checked-run"),
    case(_base_firmware(hash_checked=True,
                        cores=[_core(requirements=[_requirement(found="file", present=True, identity=_identity(),
                                                                checked="verified", satisfied=None)],
                                     requirements_met=None)]),
         "a verified file is satisfied", id="requirement-verified-not-satisfied"),
    # supplied_by — whose file is at the destination. It stands only over a
    # file, only for a distribution atlas has read a copy step for, and its
    # source is the shipped file on this host so the equality can be re-checked.
    case(_base_firmware(cores=[_core(requirements=[_requirement(supplied_by=_supplied())])]),
         "supplied_by says the FILE at the destination", id="supplied-over-a-missing-file"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True, checked="unknown",
                                                                satisfied=True,
                                                                supplied_by=_supplied(distribution="emudeck"))],
                                     requirements_met=True)]),
         "supplied_by distribution must be one of", id="supplied-by-an-unread-distribution"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True, checked="unknown",
                                                                satisfied=True,
                                                                supplied_by=_supplied(source="rd_extras/x.bin"))],
                                     requirements_met=True)]),
         "supplied_by source must be the shipped file", id="supplied-source-not-a-host-path"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True, checked="unknown",
                                                                satisfied=True,
                                                                supplied_by={"distribution": "retrodeck"})],
                                     requirements_met=True)]),
         "a supplied_by statement", id="supplied-by-missing-its-provenance"),
    case(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True, checked="unknown",
                                                                satisfied=True,
                                                                supplied_by=_supplied(label="Retrodeck"))],
                                     requirements_met=True)]),
         "supplied_by label for 'retrodeck' must be", id="supplied-by-a-mis-spelled-label"),
]


def _alternative(**overrides) -> Vector:
    """One alternatives option: a full requirement plus the regions it serves."""
    return {**_requirement(), "regions": ["ntsc-u"], **overrides}


def _renamed_alternative(**overrides) -> Vector:
    """An option answering under another spelling of the name its declaration states."""
    return _alternative(
        file_name="GB_BIOS.bin", path=f"{BIOS}/GB_BIOS.bin", **overrides
    )


def _unchecked_option_core(locating: str) -> Vector:
    """A core whose one group option is present, nobody hashed it, and no identity is pinned."""
    return _core(
        locating=locating,
        requirements=[{"alternatives": [_alternative(found="file", present=True, checked="unchecked",
                                                     satisfied=None)]}],
        requirements_met=None,
    )


SPELLINGS_CAVEAT = {
    "code": "firmware-name-spellings",
    "data": {
        "core_so": CORE_SO,
        "region": "ntsc-u",
        "sha1": "b0" * 20,
        "spellings": ["gb_bios.bin", "GB_BIOS.bin"],
    },
}


ALTERNATIVES_CASES = [
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": [_requirement()]}])]),
         "each firmware requirement must be exactly the fields",
         id="alternatives-option-without-regions"),
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": [_alternative()], "stray": 1}])]),
         "an alternatives entry must be exactly the fields", id="alternatives-stray-field"),
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": []}])]),
         "an alternatives entry must carry a non-empty list of options", id="alternatives-empty"),
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": [_alternative(regions=[])]}])]),
         "must state the regions whose launch it serves", id="alternatives-option-empty-regions"),
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": [_alternative(regions=["sécam"])]}])]),
         "option regions must be from", id="alternatives-unknown-region"),
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": [
             _alternative(regions=["ntsc-u", "ntsc-u"]),
         ]}])]),
         "must not repeat a region within its own list", id="alternatives-region-repeated-within-option"),
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": [
             _alternative(),
             _alternative(file_name="scph5500.bin", path=f"{BIOS}/scph5500.bin", declared="scph5500.bin",
                          regions=["ntsc-u", "ntsc-j"]),
         ]}])]),
         "claimed twice", id="alternatives-overlapping-regions"),
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": [_alternative(core_so="other_libretro.so")]}])]),
         "an alternatives option must name the core it is listed under", id="alternatives-foreign-core"),
    # A mixed group on a read declaration gates the summary: the region atlas
    # cannot read decides, so requirements_met may not claim False.
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": [
             _alternative(),
             _alternative(file_name="scph5502.bin", path=f"{BIOS}/scph5502.bin", declared="scph5502.bin",
                          regions=["pal"], found="file", present=True, checked="unknown", satisfied=True),
         ]}], requirements_met=False)]),
         "requirements_met must be None", id="alternatives-mixed-group-gates-the-summary"),
    # A core that tries several spellings of one image answers under the name
    # the machine holds while the declaration keeps its own — and the answer
    # has to say which names it tries, or the rename has nothing behind it.
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": [_renamed_alternative()]}])]),
         "file_name must be the name the core spelled", id="alternatives-renamed-with-no-spellings-stated"),
    # A route that opens names only pins an option's identity off its declared
    # name, so an unchecked option with none is a dropped lookup.
    case(_base_firmware(cores=[_unchecked_option_core("by-name")]),
         "with no known identity, checked must be one of",
         id="alternatives-unchecked-option-without-identity-on-a-by-name-route"),
    # A route nobody read a source for states no content door either.
    case(_base_firmware(cores=[_unchecked_option_core("unestablished")]),
         "with no known identity, checked must be one of",
         id="alternatives-unchecked-option-without-identity-on-an-unestablished-route"),
    # Even where it may stand with no identity, 'unchecked' is the answer of a
    # run that never asked for the bytes.
    case(_base_firmware(hash_checked=True, cores=[_unchecked_option_core("by-name-then-content")]),
         "'unchecked' says nobody asked for the bytes",
         id="alternatives-unchecked-option-on-a-hash-checked-run"),
]

def _content_firmware(group: dict[str, Any], **overrides: Any) -> Vector:
    """A firmware answer to a question that named content, its one requirement *group*."""
    return _vector(
        {"firmware": _firmware(cores=[_core(requirements=[group], **overrides)])},
        installed=True,
        firmware_query={"kind": "core", "core_so": CORE_SO, "content_path": A_DISC},
    )


DECIDED_ALTERNATIVES_CASES = [
    # Without content the group is the one key it always was.
    case(_base_firmware(cores=[_core(requirements=[{"alternatives": [_alternative()], "region": None,
                                                    "region_source": None}])]),
         "an alternatives entry must be exactly the fields", id="decided-group-without-content"),
    # With content both keys ride every group, null where nothing was decided.
    case(_content_firmware({"alternatives": [_alternative()]}),
         "an alternatives entry must be exactly the fields", id="decided-group-keys-missing"),
    case(_content_firmware({"alternatives": [_alternative()], "region": "ntsc-u", "region_source": None}),
         "null together or stated together", id="decided-group-half-stated"),
    case(_content_firmware({"alternatives": [_alternative()], "region": "sécam", "region_source": "license"}),
         "a group's region must be one of", id="decided-group-unknown-region"),
    case(_content_firmware({"alternatives": [_alternative()], "region": "ntsc-u", "region_source": "guess"}),
         "a group's region_source must be one of", id="decided-group-unknown-source"),
    # A decided region is the verdict's selector: its option failed, so the
    # summary may not stay open.
    case(_content_firmware({"alternatives": [_alternative()], "region": "ntsc-u", "region_source": "license"},
                           requirements_met=None),
         "requirements_met must be", id="decided-group-gates-the-summary-by-its-option"),
]

UNCLAIMED_CASES = [
    case(_base_firmware(unclaimed=[{"path": f"{BIOS}/x.bin", "identity": None}]),
         "each unclaimed file must be exactly the fields", id="unclaimed-missing-field"),
    case(_base_firmware(unclaimed=[_unclaimed(path="/elsewhere/x.bin")]),
         "an unclaimed file's path must be absolute under the root", id="unclaimed-outside-root"),
    case(_base_firmware(unclaimed=[_unclaimed(path="/elsewhere/x.bin")],
                        caveats=[{"code": "firmware-file-linked-outside-root",
                                  "data": {"link": f"{BIOS}/x.bin", "target": "/store/x.bin"}}]),
         "an unclaimed file's path must be absolute under the root", id="unclaimed-outside-root-another-link"),
    case(_base_firmware(unclaimed=[_unclaimed(known_as="")]),
         "unclaimed known_as must be a list", id="unclaimed-known-as-type"),
    case(_base_firmware(unclaimed=[_unclaimed(known_as=["gb_bios.bin"])]),
         "an unrecognised file is known as nothing", id="unclaimed-unidentified-but-named"),
    case(_base_firmware(hash_checked=True,
                        unclaimed=[_named(known_as=[])]),
         "recognised content is known under at least the name", id="unclaimed-identified-unnamed"),
    case(_base_firmware(unclaimed=[_named()]),
         "impossible without hash checking", id="unclaimed-identified-without-hashing"),
    case(_base_firmware(hash_checked=True, unclaimed=[_named(description=None)]),
         "identified content carries the table's own name", id="unclaimed-identified-undescribed"),
    case(_base_firmware(hash_checked=True, unclaimed=[_named(description=7)]),
         "as a non-empty string", id="unclaimed-description-not-a-string"),
    case(_base_firmware(unclaimed=[_unclaimed(console=_pair("psx"))]),
         "an unidentified file says nothing about itself", id="unclaimed-unidentified-with-a-console"),
    case(_base_firmware(unclaimed=[_unclaimed(concerns=[{"emulator": "x", "relation": "declares"}])]),
         "an unidentified file says nothing about itself", id="unclaimed-unidentified-with-a-concern"),
    case(_base_firmware(unclaimed=[_unclaimed(console="")]),
         "an unclaimed file's console must be a {source, key} object", id="unclaimed-empty-console"),
    case(_base_firmware(hash_checked=True,
                        unclaimed=[_named(concerns=[{"emulator": "x"}])]),
         "each unclaimed concern must be exactly the fields", id="unclaimed-concern-missing-field"),
    case(_base_firmware(hash_checked=True,
                        unclaimed=[_named(concerns=[{"emulator": "x", "relation": "knows"}])]),
         "a concern's relation must be one of", id="unclaimed-concern-unknown-relation"),
    case(_base_firmware(hash_checked=True,
                        unclaimed=[_named(concerns=[{"emulator": "", "relation": "declares"}])]),
         "a concern names the emulator it is about", id="unclaimed-concern-unnamed-emulator"),
    case(_base_firmware(hash_checked=True,
                        unclaimed=[_named(concerns=[{"emulator": "a", "relation": "declares"},
                                                    {"emulator": "a", "relation": "declares"}])]),
         "one emulator states one concern of a kind", id="unclaimed-concern-stated-twice"),
    case(_base_firmware(hash_checked=True,
                        unclaimed=[_named(concerns=[{"emulator": "b", "relation": "declares"},
                                                    {"emulator": "a", "relation": "declares"}])]),
         "unclaimed concerns are sorted", id="unclaimed-concerns-unsorted"),
]

IDENTIFICATION_CASES = [
    case(_vector({"identification": {**_identification(), "stray": 1}}, installed=True,
                 identify_query={"md5": "0" * 32}),
         "identification must be exactly the fields", id="identification-stray-field"),
    case(_base_identification(known_as="mgba"), "identification known_as must be a list", id="identification-known-as-type"),
    case(_base_identification(known_as=["gb_bios.bin"]),
         "unrecognised content has no names and satisfies nothing", id="identification-unidentified-but-named"),
    case(_base_identification(caveats=[]), "must say which kind of nothing it is", id="identification-silent-nothing"),
    case(_base_identification(identity=_identity(), known_as=[], caveats=[]),
         "recognised content is known under at least one name", id="identification-identified-unnamed"),
    case(_base_identification(identity={"md5": "x"}, known_as=["a"], caveats=[]),
         "must be exactly the fields", id="identification-identity-shape"),
    case(_base_identification(requirements=[{"nope": 1}], identity=_identity(), known_as=["a"], caveats=[]),
         "each identified requirement must carry its absolute destination path", id="identification-requirement-shape"),
    # The two halves of the split rule. A FILE declaration names the file, so
    # its entry carries the queried identity and nothing else; a FOLDER
    # declaration names none and carries null, so an identity on one is an
    # invention. The declared_kind is explicit on both, because which branch
    # each case exercises is the point of the pair.
    case(_base_identification(identity=_identity(), known_as=["a"], caveats=[],
                              requirements=[_requirement(path=f"{BIOS}/gb_bios.bin",
                                                         declared_kind="file")]),
         "returns only requirements that expect exactly this content", id="identification-foreign-requirement"),
    case(_base_identification(identity=_identity(), known_as=["a"], caveats=[],
                              requirements=[_requirement(path=f"{BIOS}/pcsx2/bios",
                                                         declared_kind="directory",
                                                         identity=_identity())]),
         "an identified folder destination carries identity null", id="identification-folder-with-identity"),
    case(_vector({"identification": _identification()}, installed=True, identify_query={"size": 256}),
         "names no content and must answer that it does not", id="identification-size-only-unstated"),
]


ALL_CASES = [
    *VECTOR_SHAPE_CASES,
    *INPUT_FILE_CASES,
    *INPUT_PATH_CASES,
    *INPUT_PS2_BIOS_HEADER_CASES,
    *INPUT_PS3_FILE_CASES,
    *INPUT_DOLPHIN_DISC_CASES,
    *INPUT_DISC_IDENTITY_CASES,
    *INPUT_ARCHIVE_TEXT_CASES,
    *INPUT_APPIMAGE_STAMP_CASES,
    *INPUT_CORE_CASES,
    *QUERY_CASES,
    *FIRMWARE_QUERY_CASES,
    *IDENTIFY_QUERY_CASES,
    *AGGREGATE_QUERY_CASES,
    *PAIRING_CASES,
    *INSTALLATION_CASES,
    *PLACEMENT_CASES,
    *TEXTURE_CASES,
    *MOD_CASES,
    *SOFT_PATCH_CASES,
    *SOFT_PATCH_CANDIDATE_CASES,
    *ENTRY_CASES,
    *CATALOGUE_CASES,
    *LAUNCHABLE_CASES,
    *RESOLUTION_CASES,
    *SYSTEMS_CASES,
    *ROM_LOCATIONS_CASES,
    *PLATFORM_SYSTEMS_CASES,
    *PLATFORM_CAUSE_CASES,
    *PLATFORM_PARTS_CASES,
    *AGGREGATE_CASES,
    *FIRMWARE_SHAPE_CASES,
    *FIRMWARE_CORE_CASES,
    *REQUIREMENT_CASES,
    *ALTERNATIVES_CASES,
    *DECIDED_ALTERNATIVES_CASES,
    *UNCLAIMED_CASES,
    *IDENTIFICATION_CASES,
]


@pytest.mark.parametrize("vector,message", ALL_CASES)
def test_the_validator_refuses(vector, message):
    """One invalid vector, and the rule that must be the one to catch it."""
    with pytest.raises(VectorError, match=re.escape(message)):
        validate_machines_vector(vector)


def test_pairs_that_meet_through_parts_and_say_so_pass():
    # #784 D40: the two known pairs named in pair order, inside the translation and lifted outside it.
    validate_machines_vector(_meeting_through_parts([SS_6, ESDE_CPS1]))


def test_a_group_whose_slots_are_not_established_passes():
    # null is "which slots read it is not established" (#577 D24), not a
    # malformed list.
    validate_machines_vector(
        _base_placement(file_set=_file_set(state="observed", files=["a.srm"], groups=[_group(slots=None, size_fixed=None)]))
    )


class TestTheFileLevelRules:
    """The rules that are about a vector FILE, not about one vector.

    They run through :func:`validate_file`, which is what the gate itself calls
    — the family header, the schema number, and the two uniqueness rules that
    keep one guarantee from silently shadowing another.
    """

    def _file(self, tmp_path, **overrides):
        document = {
            "family": "machines",
            "schema": validate_vectors.SCHEMA,
            "spec": "spec",
            "description": "description",
            "vectors": [_vector()],
            **overrides,
        }
        path = tmp_path / "cases.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return path

    def _validate(self, path, seen=None):
        # `seen` is the across-files input registry, and an empty one is
        # falsy — it has to be passed on as itself, or each file would be
        # checked against a fresh registry and the cross-file rule below
        # could never fire.
        return validate_vectors.validate_file(
            path, "machines", validate_machines_vector, {} if seen is None else seen
        )

    def test_a_wellformed_file_validates(self, tmp_path):
        assert self._validate(self._file(tmp_path)) == 1

    def test_a_file_that_is_not_json_is_refused(self, tmp_path):
        path = tmp_path / "cases.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(VectorError, match="not valid JSON"):
            self._validate(path)

    @pytest.mark.parametrize("key", ["family", "schema", "spec", "description", "vectors"])
    def test_a_missing_top_level_key_is_refused(self, tmp_path, key):
        document = json.loads(self._file(tmp_path).read_text())
        del document[key]
        path = tmp_path / "cases.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(VectorError, match=f"missing top-level key '{key}'"):
            self._validate(path)

    def test_a_foreign_family_is_refused(self, tmp_path):
        path = self._file(tmp_path, family="other")
        with pytest.raises(VectorError, match="family must be"):
            self._validate(path)

    def test_another_schema_is_refused(self, tmp_path):
        # The number is the contract's generation: a port built to schema 2
        # models no unlistable directory, so the corpus is not the same
        # promise and says so instead of failing one vector at a time.
        path = self._file(tmp_path, schema=2)
        with pytest.raises(VectorError, match="schema must be"):
            self._validate(path)

    def test_a_nameless_vector_is_refused(self, tmp_path):
        nameless = {**_vector(), "name": ""}
        path = self._file(tmp_path, vectors=[nameless])
        with pytest.raises(VectorError, match="missing or empty name"):
            self._validate(path)

    def test_a_duplicate_name_is_refused(self, tmp_path):
        twin = {**_vector(), "input": {"home": HOME, "files": {"/other": ""}}}
        path = self._file(tmp_path, vectors=[_vector(), twin])
        with pytest.raises(VectorError, match="duplicate name"):
            self._validate(path)

    def test_a_duplicate_input_is_refused(self, tmp_path):
        # Same machine, same question, two expectations: one of them would
        # never be the answer, and nothing would say which.
        twin = {**_vector(), "name": "other"}
        path = self._file(tmp_path, vectors=[_vector(), twin])
        with pytest.raises(VectorError, match="duplicate canonical input"):
            self._validate(path)

    def test_a_duplicate_input_across_files_is_refused(self, tmp_path):
        seen = {}
        self._validate(self._file(tmp_path), seen)
        other = tmp_path / "second.json"
        other.write_text(
            json.dumps(
                {
                    "family": "machines",
                    "schema": validate_vectors.SCHEMA,
                    "spec": "spec",
                    "description": "description",
                    "vectors": [{**_vector(), "name": "elsewhere"}],
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(VectorError, match="duplicate canonical input"):
            self._validate(other, seen)


# The other half of a gate: what it must ACCEPT. A validator that refused every
# vector would pass the whole table above, and each of these is a state the
# corpus is allowed to reach — several of them only reachable on real machines.
ACCEPTED_CASES = [
    pytest.param(_with(_base_launchable(), launchable_query={"system": ["esde", "gb"], "content_path": ROM}),
                 id="a-question-asked-by-one-pair"),
    pytest.param(_with(_base_launchable(), launchable_query={"system": [["libretro", "Nintendo - Game Boy", "1.0"],
                                                                        ["romm", "gb"]], "content_path": ROM}),
                 id="a-question-asked-by-several-pairs"),
    pytest.param(_unresolved("sfc", "snes"), id="pairs-naming-several-systems-list-them-as-candidates"),
    pytest.param(_base_platform_ids(system=None, status=None, tags_source=None, platforms=[],
                                    resolution={**_resolution(), "status": "conflict", "system": None,
                                                "relation": None},
                                    caveats=[{"code": "system-pairs-conflict", "data": {}}]),
                 id="platform-ids-for-pairs-naming-no-single-system"),
    pytest.param(_base_firmware(cores=[_core(requirements=[_requirement(system="_unknown", system_source="none")])]),
                 id="a-requirement-nothing-names-the-system-of"),
    pytest.param(_with(_base_placement(), savefile_query={"content_path": ROM, "cwd": "/home/deck/launch"}),
                 id="a-save-question-asked-with-a-working-folder"),
    pytest.param(_with(_base_entry(), entry_savefile_query={"system": SYSTEM, "cwd": "/home/deck/launch"}),
                 id="an-entry-save-question-asked-with-a-working-folder"),
    pytest.param(_with(_base_firmware(), firmware_query={"kind": "core", "core_so": CORE_SO,
                                                         "cwd": "/home/deck/launch"}),
                 id="a-firmware-question-asked-with-a-working-folder"),
    pytest.param(_with(_base_aggregate(), aggregate_query={"question": "savefile_location",
                                                           "cwd": "/home/deck/launch"}),
                 id="an-aggregate-save-question-asked-with-a-working-folder"),
    pytest.param(_with(_base_placement(), savefile_query={"content_path": ROM,
                                                          "appendconfig": "/home/deck/a.cfg|/home/deck/b.cfg"}),
                 id="a-save-question-asked-with-appended-files"),
    pytest.param(_with(_base_entry(), entry_savefile_query={"system": SYSTEM, "appendconfig": "/home/deck/a.cfg"}),
                 id="an-entry-save-question-asked-with-an-appended-file"),
    pytest.param(_with(_base_aggregate(), aggregate_query={"question": "savefile_location",
                                                           "appendconfig": "/home/deck/a.cfg"}),
                 id="an-aggregate-save-question-asked-with-an-appended-file"),
    pytest.param(_with(_vector(), files={"/a": {"status": "unreadable", "size": 12}}),
                 id="a-file-that-stats-but-cannot-be-read"),
    pytest.param(_with(_vector(), files={"/a": {"md5": "0" * 32, "size": 4}}),
                 id="a-binary-blob-with-a-declared-identity"),
    pytest.param(_with(_vector(), cores={"/a.so": None}), id="a-core-that-is-present-but-unloadable"),
    pytest.param(_with(_vector(), cores={"/a.so": {"library_name": "X", "options": {"k": {"default": None,
                                                                                          "values": ["a"]}}}}),
                 id="a-core-that-registers-options"),
    pytest.param(_with(_vector(), inaccessible=["/mnt/card"], unlistable=["/saves"]),
                 id="the-two-unreadable-lists-apart"),
    pytest.param(_base_entry({"unresolved": {"code": "standalone-unsupported",
                                             "data": {"label": "PPSSPP", "source": "esde", "key": "psp"}}}),
                 id="a-standalone-entry-answering-unresolved"),
    pytest.param(_base_placement(needs=["content_dir", "library_name", "save_id"],
                                 file_set=_file_set(state="declared", files=["<save_id>.bin"]),
                                 caveats=[{"code": "filenames-content-conditional",
                                           "data": {"files": ["<save_id>.bin"], "save_id": "the serial",
                                                    "save_id_spelling": "path-segment"}}]),
                 id="a-template-placement-naming-every-hole"),
    # Flycast's and SwanStation's per-game modes asked without content: the
    # hole rides in the caveat's names alone, and its fill beside it.
    pytest.param(_base_placement(needs=["content_dir"], caveats=[_save_id_caveat()]),
                 id="a-save-id-hole-named-only-in-the-caveat-that-fills-it"),
    # A GCI folder's save_id hole is a membership rule, named in no path.
    pytest.param(_base_placement(needs=["save_id"], caveats=[_membership_caveat()]),
                 id="a-save-id-hole-a-membership-rule-fills"),
    pytest.param(_base_placement(granularity=_granularity(value="per-game-files")),
                 id="a-granularity-with-alternatives"),
    pytest.param(_base_placement(redirects=[]), id="a-standalone-save-answer-with-no-redirect"),
    pytest.param(_base_placement(redirects=[_redirect(),
                                            _redirect(via="working-directory", name=None,
                                                      argument="<dir>/user/", moves=["savestates"])]),
                 id="a-standalone-save-answer-with-redirects"),
    pytest.param(_base_firmware(root=None, cores=[], unclaimed=[],
                                caveats=[{"code": "firmware-root-missing", "data": {}}]),
                 id="a-firmware-answer-with-no-root-at-all"),
    pytest.param(_base_firmware(cores=[_core(requirements=[_requirement(found="directory", present=True,
                                                                        checked="unknown", satisfied=None)],
                                             requirements_met=None)]),
                 id="a-declaration-that-names-a-folder"),
    pytest.param(_base_firmware(cores=[_core(requirements=[_requirement(declared_kind="directory",
                                                                        found="directory", present=True,
                                                                        checked="unknown", satisfied=None)],
                                             requirements_met=None)]),
                 id="a-folder-at-a-folder-declaration"),
    pytest.param(_base_firmware(cores=[_core(requirements=[_requirement(declared_kind="directory",
                                                                        found="file", present=True,
                                                                        checked="unknown", satisfied=False)],
                                             requirements_met=False)]),
                 id="a-file-where-the-core-opens-a-folder"),
    pytest.param(_base_firmware(hash_checked=True,
                                cores=[_core(requirements=[_requirement(declared_kind="directory",
                                                                        found="directory", present=True,
                                                                        checked="unknown", satisfied=True)],
                                             requirements_met=True)]),
                 id="a-folder-holding-a-recognised-image"),
    pytest.param(_base_firmware(cores=[_core(requirements=[_requirement(declared_kind="directory",
                                                                        found="directory", present=True,
                                                                        checked="unknown", satisfied=False)],
                                             requirements_met=False)]),
                 id="a-folder-holding-nothing-of-an-accepted-size"),
    pytest.param(_base_firmware(hash_checked=True,
                                cores=[_core(requirements=[_requirement(found="file", present=True,
                                                                        identity=_identity(),
                                                                        checked="verified", satisfied=True)],
                                             requirements_met=True)]),
                 id="a-verified-requirement-that-is-met"),
    pytest.param(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True,
                                                                        identity=_identity(),
                                                                        checked="unchecked", satisfied=None)],
                                             requirements_met=None)]),
                 id="a-present-file-nobody-hashed"),
    pytest.param(_base_firmware(cores=[_core(requirements=[_requirement(found="file", present=True,
                                                                        checked="unknown", satisfied=True,
                                                                        supplied_by=_supplied())],
                                             requirements_met=True)]),
                 id="a-file-the-distribution-placed-itself"),
    pytest.param(_base_firmware(cores=[_core(refused=[{"declared": "../escape.bin", "need": "required",
                                                       "reason": "firmware-path-escapes-root"}],
                                             requirements=[], requirements_met=None,
                                             caveats=[{"code": "firmware-path-escapes-root", "data": {}}])]),
                 id="a-refused-declaration-stated-as-a-caveat"),
    pytest.param(_base_firmware(hash_checked=True, unclaimed=[_named()]),
                 id="an-unclaimed-file-identified-by-content"),
    # A content-keyed emulator table names no file and pins no sha1, so the
    # entry it identifies carries a description and no name at all.
    pytest.param(_base_firmware(
        hash_checked=True,
        unclaimed=[_named(identity=_identity(sha1=None), known_as=[], console=_pair("psx"),
                          description="SCPH-1001, DTL-H1001 (v2.0 05-07-95 A)",
                          concerns=[{"emulator": "DUCKSTATION", "relation": "recognises"}])],
    ), id="an-unclaimed-file-a-content-keyed-table-identified"),
    pytest.param(_base_firmware(cores=[_core(declaration="unreadable", requirements=[], requirements_met=None,
                                             caveats=[{"code": "firmware-declaration-unread", "data": {}}])],
                                caveats=[{"code": "no-firmware-declaration", "data": {}}]),
                 id="a-core-whose-declaration-could-not-be-read"),
    # DuckStation's search ran to the end and kept nothing: no requirement, the
    # system its card searched for, and false at both levels.
    pytest.param(_base_firmware(cores=[_search_absence_core(requirements_met=False, system_firmware_met=False)]),
                 id="a-search-that-kept-nothing-is-a-demonstrated-absence"),
    # The Game Boy image is usable and the GBA one is missing, and the answer
    # is false: which of the two systems needs an image is what the block does
    # not carry, so the recomputation drops that term instead of insisting on
    # the answer a single-system reading would have derived (`true`).
    pytest.param(_base_firmware(hash_checked=True,
                                cores=[_two_system_core(
                                    requirements=[_requirement(system_source="override", need="optional",
                                                               found="file", present=True, identity=_identity(),
                                                               checked="verified", satisfied=True),
                                                  _gba_requirement(need="optional")],
                                    requirements_met=False)]),
                 id="a-two-system-need-the-block-cannot-recompute"),
    # And the same block answering `null`, the other value the dropped term
    # can produce.
    pytest.param(_base_firmware(hash_checked=True,
                                cores=[_two_system_core(
                                    requirements=[_requirement(system_source="override", need="optional",
                                                               found="file", present=True, identity=_identity(),
                                                               checked="verified", satisfied=True),
                                                  _gba_requirement(need="optional", found="inaccessible",
                                                                   present=None, satisfied=None)],
                                    requirements_met=None)]),
                 id="a-two-system-need-left-unsaid"),
    pytest.param(_base_identification(identity=_identity(), known_as=["gb_bios.bin"], caveats=[],
                                      requirements=[_requirement(identity=_identity(), found="missing",
                                                                 present=False, checked=None, satisfied=False)]),
                 id="identified-content-with-the-requirement-that-wants-it"),
    pytest.param(_base_catalogue(entries=[_emulator(kind="standalone", core_so=None, label="PPSSPP",
                                                    emulator="PPSSPP",
                                                    selection="gamelist.xml: alternativeEmulator")]),
                 id="a-standalone-catalogue-entry"),
    pytest.param(_base_catalogue(entries=[_emulator(kind="standalone", core_so=None, label="Citra",
                                                    emulator=None)]),
                 id="an-entry-whose-command-identifies-no-emulator"),
    pytest.param(_base_firmware(cores=[_core(declared_index=1)]),
                 id="a-firmware-core-built-from-a-catalogue-row"),
    pytest.param(_base_catalogue(entries=[], caveats=[{"code": "emulator-catalogue-unreadable", "data": {}}]),
                 id="an-empty-catalogue-that-says-why"),
    pytest.param(_base_catalogue(entries=[_emulator(declared_index=1,
                                                    selection='gamelist.xml: alternativeEmulator = "mGBA"'),
                                          _emulator(declared_index=0, label="Gambatte",
                                                    core_so="gambatte_libretro.so")]),
                 id="a-promoted-entry-keeps-the-position-it-was-declared-at"),
    pytest.param(_base_catalogue(entries=[_emulator(declared_index=None)], caveats=DERIVED_CAVEATS),
                 id="a-derived-entry-no-layer-declared-a-position-for"),
    pytest.param(_vector({"installations": [{**INSTALLATION, "health": [FINDING]}]}),
                 id="an-installation-with-a-health-finding"),
    pytest.param(_base_firmware(cores=[_core(requirements=[{"alternatives": [_renamed_alternative()]}],
                                             caveats=[SPELLINGS_CAVEAT])]),
                 id="an-option-under-another-spelling-the-answer-states"),
    # A route that recognises an image by its content names the bytes only
    # once they are read, so without a content check no identity is pinned.
    pytest.param(_base_firmware(cores=[_unchecked_option_core("by-name-then-content")]),
                 id="an-unchecked-option-without-identity-on-a-content-recognising-route"),
    pytest.param(_base_launchable(installers=[]), id="a-needs-installation-verdict-nothing-here-installs"),
    # Several named systems that answer alike: the shared answer, whose entries
    # name no system, beside the candidates (#784 D62, D65).
    pytest.param(_shared_catalogue(), id="a-shared-catalogue-answer-names-no-system-on-its-entries"),
    # The installers of a shared needs-installation verdict: their entries
    # name no system either. No packaged install-first record covers two
    # systems one pair names, so only this shape reaches the branch.
    pytest.param(
        _base_launchable(
            installers=[{"emulator": "RPCS3", "entry": _installer_entry(system=None)}],
            caveats=[{"code": "system-unanimous", "data": {}}],
            resolution=_shared_catalogue()["expected"]["catalogue"]["resolution"],
        ),
        id="a-shared-needs-installation-verdict-whose-installers-name-no-system",
    ),
    pytest.param(_base_launchable(verdict="unknown", installers=None), id="no-installers-off-their-verdict"),
    pytest.param(_launchable_boot(boots={"file": BOOT_FILE, "disc_root": "/roms/ps3/Game.ps3"}),
                 id="a-launchable-entry-boots-a-file-from-its-disc"),
    pytest.param(_base_launchable(verdict="entry-not-accepted", entry=_installer_entry(), installers=None,
                                  opens=[{**OPENED, "present": None}]),
                 id="a-refusing-entry-states-what-it-opened"),
    pytest.param(_launchable_boot(boots={"file": BOOT_FILE, "disc_root": None}),
                 id="a-launchable-entry-boots-a-file-without-a-disc"),
    pytest.param(_with(_vector(), files=A_PS3_FILES, ps3_files={A_PS3_FILE: {"magic": "\x00PSF", "category": "HG"}}),
                 id="a-param-sfo-states-its-category"),
    pytest.param(_with(_vector(), files=A_PS3_FILES,
                       ps3_files={A_PS3_FILE: {"magic": "", "iso": {"regions": 2, "watermark": "decrypted"}}}),
                 id="an-image-states-its-header"),
]


@pytest.mark.parametrize("vector", ACCEPTED_CASES)
def test_the_validator_accepts(vector):
    validate_machines_vector(vector)


def test_a_widened_aggregate_vocabulary_without_an_answer_shape_is_refused(monkeypatch):
    """The guard between the two halves of the aggregate rule.

    The question vocabulary and the answer shapes are separate maps, so a
    question added to one and not the other would have its answers validated as
    some other question's shape — or as nothing. This is the only rule in the
    file a vector alone cannot reach: it takes an edit to the validator itself.
    """
    monkeypatch.setitem(validate_vectors.AGGREGATE_QUESTION_FIELDS, "systems", ({"question"}, set()))
    vector = _vector(
        {"aggregate": [{"installation": dict(INSTALLATION), "answer": _placement()}]},
        installed=True,
        aggregate_query={"question": "systems"},
    )
    with pytest.raises(VectorError, match=re.escape("no answer shape is defined")):
        validate_machines_vector(vector)


# Every field of every registry entry, one case each: the family or aggregate
# question that takes it, and the field.
_FAMILY_FIELDS = [
    pytest.param(family, field, id=f"{family}-{field}")
    for family, fields in sorted(validate_vectors.QUERY_FAMILY_FIELDS.items())
    for field in sorted(fields)
]
_QUESTION_FIELDS = [
    pytest.param(question, field, id=f"{question}-{field}")
    for question, (required, optional) in sorted(validate_vectors.AGGREGATE_QUESTION_FIELDS.items())
    for field in sorted(required | optional)
]


class TestTheQueryRegistryIsWhatTheValidatorAccepts:
    """Every query validator accepts exactly what one registry lists.

    ``QUERY_FAMILY_FIELDS`` and ``AGGREGATE_QUESTION_FIELDS`` are what
    ``tests/test_vectors_readme.py`` holds to a description, so a validator
    that accepted a field the registry does not list would accept a field no
    description is held to. Three things are held, per family and per
    aggregate question: every field its entry lists passes; one field more is
    refused; and with one field taken out of the entry, a query carrying that
    field is refused. The last is what catches a validator that unions a field
    of its own onto the registry's set, or keeps a private copy of today's
    entry: either still accepts the field the registry no longer lists. Every
    refusal must come from the rule that names the family's fields, never from
    a rule about one value.
    """

    STRAY = "not_a_field"
    # A value each field accepts; every other field takes an absolute path,
    # which is a non-empty string as well.
    VALUES: dict[str, Any] = {
        "installation": "retrodeck",
        "kind": "core",
        "verify": True,
        "size": 1,
        "vocabulary": "igdb",
        "pairs": [["romm", "genesis"]],
        # The two entries a save-portability query compares are two labels,
        # and one entry named twice is refused on its own.
        "source": "Source",
        "target": "Target",
    }

    def _query(self, fields: Any) -> Vector:
        return {field: self.VALUES.get(field, ROM) for field in fields}

    def test_every_query_family_is_in_the_registry(self):
        queries = {key for key in validate_vectors.INPUT_FIELDS_OPTIONAL if key.endswith("_query")}
        registered = set(validate_vectors.QUERY_FAMILY_FIELDS) | {"aggregate_query"}
        assert sorted(queries ^ registered) == []

    @pytest.mark.parametrize("family", sorted(validate_vectors.QUERY_FAMILY_FIELDS))
    def test_a_family_accepts_every_field_its_entry_lists(self, family):
        _validate_input_queries("synthetic", {family: self._query(validate_vectors.QUERY_FAMILY_FIELDS[family])})

    @pytest.mark.parametrize("family", sorted(validate_vectors.QUERY_FAMILY_FIELDS))
    def test_a_family_refuses_a_field_its_entry_does_not_list(self, family):
        query = self._query(validate_vectors.QUERY_FAMILY_FIELDS[family] | {self.STRAY})
        # A trailing space, not a dot: the message about the family's fields,
        # never one about a single field's value.
        with pytest.raises(VectorError, match=re.escape(f"input.{family} ")):
            _validate_input_queries("synthetic", {family: query})

    @pytest.mark.parametrize(("family", "field"), _FAMILY_FIELDS)
    def test_a_family_refuses_a_field_taken_out_of_its_entry(self, monkeypatch, family, field):
        listed = validate_vectors.QUERY_FAMILY_FIELDS[family]
        monkeypatch.setitem(validate_vectors.QUERY_FAMILY_FIELDS, family, listed - {field})
        query = self._query(listed)
        with pytest.raises(VectorError, match=re.escape(f"input.{family} ")):
            _validate_input_queries("synthetic", {family: query})

    @pytest.mark.parametrize("question", sorted(validate_vectors.AGGREGATE_QUESTION_FIELDS))
    def test_an_aggregate_question_accepts_every_field_it_lists(self, question):
        required, optional = validate_vectors.AGGREGATE_QUESTION_FIELDS[question]
        query = {**self._query(required | optional), "question": question}
        _validate_input_queries("synthetic", {"aggregate_query": query})

    @pytest.mark.parametrize("question", sorted(validate_vectors.AGGREGATE_QUESTION_FIELDS))
    def test_an_aggregate_question_refuses_a_field_it_does_not_list(self, question):
        required, optional = validate_vectors.AGGREGATE_QUESTION_FIELDS[question]
        query = {**self._query(required | optional | {self.STRAY}), "question": question}
        with pytest.raises(VectorError, match=re.escape(f"is not asked by [{self.STRAY!r}]")):
            _validate_input_queries("synthetic", {"aggregate_query": query})

    @pytest.mark.parametrize(("question", "field"), _QUESTION_FIELDS)
    def test_an_aggregate_question_refuses_a_field_taken_out_of_its_entry(self, monkeypatch, question, field):
        # Out of both halves: a required field the entry stops listing is no
        # longer one the question is asked by, so carrying it is the stray rule's
        # case like any optional one. That the required half is required is
        # held by the aggregate-query-missing-key case above.
        required, optional = validate_vectors.AGGREGATE_QUESTION_FIELDS[question]
        monkeypatch.setitem(
            validate_vectors.AGGREGATE_QUESTION_FIELDS, question, (required - {field}, optional - {field})
        )
        query = {**self._query(required | optional), "question": question}
        with pytest.raises(VectorError, match=re.escape(f"is not asked by [{field!r}]")):
            _validate_input_queries("synthetic", {"aggregate_query": query})


class TestTheVocabularyIsOneVocabulary:
    """The validator mirrors atlas's closed sets by hand — so the mirror is checked.

    Being stdlib-only and standalone is the point of this script: a port author
    runs it without importing atlas at all. The price is that every vocabulary
    in it is hand-copied, and a hand-copied list drifts silently — a code the
    resolver started emitting would make the gate refuse a truthful vector, and
    a code atlas retired would keep passing one nobody can produce. Nothing here
    judges the lists; it checks that the two are the same list.
    """

    # Every family a code can belong to. `UNRESOLVED_` is not a caveat
    # vocabulary — it is the Unresolved namespace — but it is a code the same
    # way, so the package-wide walk below covers all three.
    FAMILIES = ("CAVEAT_", "HEALTH_ISSUE_", "UNRESOLVED_")

    def _exported(self, prefix: str) -> set[str]:
        return {
            value
            for name in atlas.__all__
            if name.startswith(prefix) and isinstance(value := getattr(atlas, name), str)
        }

    def _caveat_codes(self) -> set[str]:
        # Health findings ride in answer caveats under their own codes, so the
        # caveat vocabulary contains the health one by construction.
        return self._exported("CAVEAT_") | self._exported("HEALTH_ISSUE_")

    def _caveat_and_unresolved_codes(self) -> set[str]:
        return self._caveat_codes() | self._exported("UNRESOLVED_")

    def _codes_defined_anywhere_in_the_package(self) -> set[str]:
        """Every code constant in any atlas submodule, exported or not.

        The other guards all derive their "what codes exist" side from
        ``atlas.__all__``, so a constant a submodule defines and the export list
        forgets is invisible to every one of them at once — it would be a code
        the resolver can emit that no vector must cover and no validator must
        know. This is the one derivation that does not start from ``__all__``.
        """
        found: set[str] = set()
        for info in pkgutil.iter_modules(atlas.__path__):
            module = importlib.import_module(f"{atlas.__name__}.{info.name}")
            found |= {
                value
                for name, value in vars(module).items()
                if name.startswith(self.FAMILIES) and isinstance(value, str)
            }
        return found

    def test_no_code_is_defined_in_a_submodule_and_left_unexported(self):
        assert sorted(self._codes_defined_anywhere_in_the_package() - self._caveat_and_unresolved_codes()) == []

    def test_no_exported_code_is_missing_from_the_package(self):
        # The other direction is a typo guard: a code in `__all__` that no
        # module defines could only come from the export list itself.
        assert sorted(self._caveat_and_unresolved_codes() - self._codes_defined_anywhere_in_the_package()) == []

    def test_the_validator_knows_every_code_atlas_can_emit(self):
        assert sorted(self._caveat_codes() - validate_vectors.KNOWN_CAVEAT_CODES) == []

    def test_the_platform_mirrors_are_atlas_own(self):
        # The validator spells the folder vocabularies and the unknown-pair codes without importing atlas.
        assert validate_vectors.PLATFORM_FOLDER_SOURCES == atlas.FOLDER_SOURCES
        assert validate_vectors.PLATFORM_FOLDER_SOURCE == atlas.FOLDER_SOURCE
        assert validate_vectors.PLATFORM_UNKNOWN_PAIR_CODES == UNKNOWN_PAIR_CODES
        assert validate_vectors.PLATFORM_PARTS_UNESTABLISHED == atlas.CAVEAT_PLATFORM_PARTS_UNESTABLISHED
        assert validate_vectors.PLATFORM_LIFTED_CODES == LIFTED_CODES

    def test_the_system_mirrors_are_atlas_own(self):
        # A system as an answer names it, the resolution block, the tiers it may name a system in, the codes
        # one of which says why it named none, and the sentinel a requirement's system may hold (#784 D47, D49).
        resolution = SystemResolution("resolved", ("esde", "gb"), "exactMatch")
        assert validate_vectors.SYSTEM_PAIR_FIELDS == set(system_contract(("esde", "gb")))
        assert validate_vectors.RESOLUTION_FIELDS == set(resolution_contract(resolution) or {})
        assert validate_vectors.RESOLUTION_RELATIONS == set(SYSTEM_TIERS)
        assert set(validate_vectors.RESOLUTION_STATUS_REASONS) == set(atlas.SYSTEM_RESOLUTION_STATUSES)
        assert validate_vectors.KNOWN_PLATFORM_STATUSES == set(atlas.PLATFORM_SYSTEM_STATUSES)
        assert validate_vectors.UNRESOLVED_SYSTEM_CODES == {
            atlas.CAVEAT_SYSTEM_UNKNOWN,
            atlas.CAVEAT_SYSTEM_AMBIGUOUS,
            atlas.CAVEAT_SYSTEM_UNANIMOUS,
            atlas.CAVEAT_SYSTEM_PAIRS_CONFLICT,
        }
        assert validate_vectors.RESOLUTION_STATUS_REASONS[atlas.RESOLUTION_UNANIMOUS] == atlas.CAVEAT_SYSTEM_UNANIMOUS
        assert atlas.SYSTEM_SENTINELS == (validate_vectors.UNKNOWN_SYSTEM,)

    def test_the_validator_knows_no_code_atlas_cannot_emit(self):
        assert sorted(validate_vectors.KNOWN_CAVEAT_CODES - self._caveat_codes()) == []

    def test_the_health_vocabularies_match(self):
        assert validate_vectors.KNOWN_HEALTH_ISSUES == self._exported("HEALTH_ISSUE_")

    def test_the_unresolved_vocabularies_match(self):
        assert validate_vectors.KNOWN_UNRESOLVED_CODES == self._exported("UNRESOLVED_")

    def test_the_hole_vocabularies_match(self):
        holes = {
            value
            for name in atlas.__all__
            if name.startswith("HOLE_") and isinstance(value := getattr(atlas, name), str)
        }
        assert validate_vectors.KNOWN_HOLES == holes

    def test_the_granularity_vocabularies_match(self):
        assert validate_vectors.KNOWN_GRANULARITIES == set(atlas.GRANULARITIES)

    def test_the_redirect_vocabularies_match(self):
        # The scopes in order too: a route lists them in the order atlas does.
        assert validate_vectors.KNOWN_REDIRECT_VIAS == set(atlas.REDIRECT_VIAS)
        assert validate_vectors.KNOWN_REDIRECT_VIAS == self._exported("REDIRECT_VIA_")
        assert validate_vectors.KNOWN_REDIRECT_SCOPES == list(atlas.REDIRECT_SCOPES)
        assert set(validate_vectors.KNOWN_REDIRECT_SCOPES) == self._exported("REDIRECT_MOVES_")

    def test_the_declarable_core_states_match(self):
        # The fixture grammar's side of the probe vocabulary: every unanswered
        # status a machine file may declare. `binary-inaccessible` is the one
        # it may not — a path with nothing at it is stated by declaring no core
        # there — so the gate's list is the vocabulary minus exactly that word.
        assert validate_vectors.CORE_STATES == set(atlas.CORE_UNANSWERED_STATUSES) - {
            atlas.CORE_READ_BINARY_INACCESSIBLE
        }

    def test_the_role_vocabularies_match(self):
        assert validate_vectors.KNOWN_ROLES == set(atlas.ROLES)

    def test_the_save_portability_vocabularies_match(self):
        # The verdicts in order too: the summary is the most severe of the
        # parts, and severity is the position in this list.
        assert validate_vectors.KNOWN_PORTABILITY_VERDICTS == list(atlas.PORTABILITY_VERDICTS)
        assert validate_vectors.KNOWN_SAVE_MOVES == list(atlas.SAVE_MOVES)
        assert validate_vectors.KNOWN_SAVE_MEMORIES == set(atlas.SAVE_MEMORIES)

    def test_the_save_region_vocabulary_matches(self):
        assert validate_vectors.KNOWN_SAVE_REGIONS == set(atlas.SAVE_REGIONS)

    def test_the_role_vocabulary_itself_is_pinned(self):
        """A role is consumer surface, so growing the set is a deliberate edit.

        The tests around this one keep the three spellings of the vocabulary
        from drifting apart, which is a different guarantee: they would all
        agree just as happily about a fifth value nobody meant to add. A client
        branches on these strings, and one more of them is a thing it has never
        seen — so the list is written out here and a change to it has to be
        made twice, on purpose.

        The last value is the resolver's own and no card may declare it (see
        tests/test_oddities.py::TestACardMayNotDeclareTheResolversRole): every
        other value in the tuple is a statement a read produced, and ``unknown``
        is the statement that no read produced one.
        """
        assert atlas.ROLES == (
            "battery",
            "memory-card",
            "disk-diff",
            "high-score",
            "settings",
            "notes",
            "unknown",
        )

    def test_the_role_constants_are_the_role_tuple(self):
        assert self._exported("ROLE_") == set(atlas.ROLES)

    def test_the_granularity_constants_are_the_granularity_tuple(self):
        # Every other closed set here ships per-value names beside the tuple;
        # this is what keeps the two from drifting once both exist. One name
        # stands outside the tuple on purpose: GRANULARITY_NONE says no save
        # data is kept at all, which no file group may ever claim — it is a
        # granularity.value, never a group vocabulary member.
        assert self._exported("GRANULARITY_") == set(atlas.GRANULARITIES) | {atlas.GRANULARITY_NONE}
        assert atlas.GRANULARITY_NONE not in atlas.GRANULARITIES
        assert validate_vectors.GRANULARITY_VALUE_NONE == atlas.GRANULARITY_NONE

    def test_the_save_id_spelling_vocabularies_match(self):
        assert validate_vectors.KNOWN_SAVE_ID_SPELLINGS == set(atlas.SAVE_ID_SPELLINGS)

    def test_the_file_membership_limit_vocabularies_match(self):
        assert validate_vectors.KNOWN_FILE_MEMBERSHIP_LIMITS == set(atlas.FILE_MEMBERSHIP_LIMITS)
        assert validate_vectors.KNOWN_FILE_MEMBERSHIP_LIMITS == self._exported("MEMBERSHIP_LIMIT_")

    def test_the_root_kind_vocabularies_match(self):
        assert validate_vectors.KNOWN_ROOT_KINDS == set(atlas.ROOT_KINDS)

    def test_the_state_root_kind_vocabularies_match(self):
        # The savestate question's own vocabulary doubled with the standalone
        # cards (#225), so the validator's copy gets the same drift guard the
        # savefile one has.
        assert validate_vectors.KNOWN_STATE_ROOT_KINDS == set(atlas.STATE_ROOT_KINDS)

    def test_the_vocabularies_a_client_branches_on_are_all_tier_one(self):
        # The sets above are read off `atlas` on purpose: a client branches on
        # `needs`, `granularity.value` and `root_kind`, so their vocabularies
        # are consumer surface. Reading them from a submodule instead would let
        # one drop out of the export list without a test noticing.
        promoted = {
            "HOLE_CONTENT_DIR",
            "HOLE_LIBRARY_NAME",
            "HOLE_SAVE_ID",
            "GRANULARITIES",
            "GRANULARITY_SHARED_CARD",
            "GRANULARITY_PER_GAME_FILE",
            "GRANULARITY_PER_GAME_FILES",
            "ROOT_KINDS",
        }
        assert sorted(promoted - set(atlas.__all__)) == []

    def test_the_emulator_kind_vocabularies_match(self):
        # Against the exported tuple rather than a list spelled here: the
        # vocabulary grew a third word (#446), and a hand-written pair would
        # have had to be edited to keep agreeing instead of simply agreeing.
        assert validate_vectors.KNOWN_EMULATOR_KINDS == set(atlas.CATALOGUE_KINDS)

    def test_the_opened_how_vocabularies_match(self):
        assert validate_vectors.KNOWN_OPENED_HOWS == set(atlas.OPENED_HOWS)

    def test_the_path_kind_vocabularies_match(self):
        path_kinds = {atlas.KIND_FILE, atlas.KIND_DIRECTORY, atlas.KIND_MISSING, atlas.KIND_INACCESSIBLE}
        assert validate_vectors.KNOWN_PATH_KINDS == path_kinds

    def test_the_two_kind_families_account_for_every_exported_kind(self):
        # `KIND_` is the one prefix two vocabularies share, so neither of the
        # tests above can be a prefix walk — and without this, a third KIND_
        # constant could appear and belong to neither set unnoticed.
        both = validate_vectors.KNOWN_PATH_KINDS | validate_vectors.KNOWN_EMULATOR_KINDS
        assert self._exported("KIND_") == both

    def test_the_file_set_state_vocabularies_match(self):
        assert validate_vectors.KNOWN_FILE_SET_STATES == self._exported("FILE_SET_")

    def test_the_system_source_vocabularies_match(self):
        assert validate_vectors.KNOWN_SYSTEM_SOURCES == self._exported("SOURCE_")

    def test_the_declaration_state_vocabularies_match(self):
        assert validate_vectors.KNOWN_DECLARATION_STATES == self._exported("DECLARATION_")

    def test_the_two_halves_of_the_declaration_vocabulary_match(self):
        # The split `requirements_met` branches on, hand-copied like every
        # other list here. A state in neither half would be judged by the
        # validator and excused by the package, or the other way round, and
        # the vector it disagreed about would be the first to say so.
        from atlas.firmware import DECLARATIONS_JUDGED, DECLARATIONS_UNJUDGED

        judged = validate_vectors.JUDGED_DECLARATIONS
        unjudged = validate_vectors.UNJUDGED_DECLARATIONS
        assert judged & unjudged == set()
        assert judged | unjudged == validate_vectors.KNOWN_DECLARATION_STATES
        assert judged == set(DECLARATIONS_JUDGED)
        assert unjudged == set(DECLARATIONS_UNJUDGED)

    def test_the_firmware_need_vocabularies_match(self):
        assert validate_vectors.KNOWN_FIRMWARE_NEEDS == self._exported("NEED_")

    def test_the_firmware_checked_vocabularies_match(self):
        assert validate_vectors.KNOWN_FIRMWARE_CHECKED == self._exported("CHECKED_")

    def test_the_identity_kind_vocabularies_match(self):
        assert validate_vectors.KNOWN_IDENTITY_KINDS == self._exported("IDENTITY_")

    def test_every_checked_value_has_a_satisfied_rule(self):
        # Every value settles `satisfied` on its own, so the table is the whole
        # rule. A value arriving with no rule would be looked up in it and
        # crash mid-validation, so it is pinned to cover the vocabulary.
        assert set(validate_vectors.SATISFIED_BY_CHECKED) == validate_vectors.KNOWN_FIRMWARE_CHECKED

    def test_the_firmware_region_vocabulary_is_the_cards_own(self):
        # The region words come from the one emitting card's region_keys —
        # a card gaining a region without the validator learning it (or the
        # other way round) is the drift this pin exists to catch.
        from atlas.standalone_firmware import load_standalone_firmware

        regions = {
            region
            for card in load_standalone_firmware()
            if card.search is not None
            for region, _ in card.search.region_keys
        }
        assert validate_vectors.KNOWN_FIRMWARE_REGIONS == regions

    def test_the_installation_kind_vocabularies_match(self):
        kinds = {
            member.kind
            for name, member in vars(installations).items()
            if not name.startswith("_") and isinstance(member, type) and isinstance(vars(member).get("kind"), str)
        }
        assert validate_vectors.KNOWN_KINDS == kinds

    def test_the_distribution_spellings_match(self):
        # The validator renders no label itself, but it holds every vector's to
        # the packaged spelling — so its copy of the table is one more list that
        # can drift, and a drifted one would pass a corpus atlas cannot produce.
        from atlas.distribution_labels import load_distribution_labels

        packaged = {kind: record.label for kind, record in load_distribution_labels().items()}
        assert validate_vectors.KNOWN_DISTRIBUTION_LABELS == packaged


class TestTheExpectationTablesAgree:
    """The tables an expected block is checked against, held to each other.

    They used to be one long function, and the rule below was a habit inside it:
    whoever added a question wrote the allow-list entry, the pairing ``if`` and
    the dispatch ``if``, and nothing but care kept the three in step. Tables can
    be edited one at a time, so the habit is stated here — all three legs of it,
    because a guard holding two of them would read as though it held all three.

    The directions fail differently. A question in the allow-list with no
    pairing accepts an expectation beside a machine that never asked for it, and
    the corpus would carry an answer to an unasked question and call it
    verified. A question with no dispatch entry fails more quietly still: its
    block is never looked at, so anything at all passes for it. A pairing naming
    a query no input may carry can never fire, which reads as a rule and
    enforces nothing.
    """

    def _paired_expectations(self) -> set[str]:
        return {expectation for expectation, _ in validate_vectors._EXPECTATION_PAIRINGS}  # pyright: ignore[reportPrivateUsage]

    def _paired_queries(self) -> set[str]:
        return {query for _, query in validate_vectors._EXPECTATION_PAIRINGS}  # pyright: ignore[reportPrivateUsage]

    def _dispatched(self) -> set[str]:
        # The table itself, not a second copy of it: the checks are built per
        # vector, so the smallest vector that can be built reads their keys off.
        checks = validate_vectors._block_checks({"installations": []}, {})  # pyright: ignore[reportPrivateUsage]
        return {check.key for check in checks}

    def _optional_expectations(self) -> set[str]:
        # 'installations' is what a vector always states, not a question it
        # asks, so it is the one key no query pairs with.
        return validate_vectors._EXPECTED_KEYS - {"installations"}  # pyright: ignore[reportPrivateUsage]

    def test_every_paired_expectation_is_a_key_a_vector_may_state(self):
        assert sorted(self._paired_expectations() - self._optional_expectations()) == []

    def test_every_optional_key_a_vector_may_state_carries_a_pairing(self):
        assert sorted(self._optional_expectations() - self._paired_expectations()) == []

    def test_every_optional_key_a_vector_may_state_is_dispatched(self):
        # Equality, not a subset either way: a key with no check is a block
        # nothing reads, and a check with no key is one nothing can reach.
        assert sorted(self._optional_expectations() ^ self._dispatched()) == []

    def test_every_query_the_input_vocabulary_names_carries_a_pairing(self):
        queries = {key for key in validate_vectors.INPUT_FIELDS_OPTIONAL if key.endswith("_query")}
        assert sorted(queries - self._paired_queries()) == []

    def test_every_paired_query_is_one_an_input_may_carry(self):
        assert sorted(self._paired_queries() - validate_vectors.INPUT_FIELDS_OPTIONAL) == []

    def test_no_two_pairings_name_the_same_question(self):
        # A set comparison above would be blind to a repeat, and a repeated
        # expectation is two rules about one key with nothing saying which won.
        pairings = validate_vectors._EXPECTATION_PAIRINGS  # pyright: ignore[reportPrivateUsage]
        assert len(self._paired_expectations()) == len(pairings)
        assert len(self._paired_queries()) == len(pairings)


class TestACodesNameIsItsString:
    """``CAVEAT_SORTED_DIR_MISSING`` is ``"sorted-dir-missing"`` — one rule, one exception.

    The name and the string are two spellings of the same code, and when they
    drift apart the name stops being a way to find the code: a client greps the
    string, a maintainer greps the constant, and one of them comes up empty.

    The exception is deliberate and stays. ``UNRESOLVED_STANDALONE`` is
    ``"standalone-unsupported"``: the prefix marks the *Unresolved* namespace
    rather than being part of the code, and the string matches the firmware
    caveat of the same name exactly — one outcome, one spelling, whichever
    surface answers it. A naive rule flags it, which is why the rule below names
    it instead of being loosened for it.
    """

    EXCEPTIONS = {"UNRESOLVED_STANDALONE": "standalone-unsupported"}
    FAMILIES = ("CAVEAT_", "HEALTH_ISSUE_", "UNRESOLVED_")

    def _codes(self) -> dict[str, str]:
        return {
            name: value
            for name in atlas.__all__
            if name.startswith(self.FAMILIES) and isinstance(value := getattr(atlas, name), str)
        }

    def _expected_code(self, name: str) -> str:
        """The string a constant's name says it holds — family prefix off, kebab-cased.

        The prefix is the whole family (``HEALTH_ISSUE_``, not ``HEALTH_``):
        splitting at the first underscore instead would demand
        ``issue-marker-missing``, which is a rule about nothing.
        """
        family = next(prefix for prefix in self.FAMILIES if name.startswith(prefix))
        return name[len(family) :].lower().replace("_", "-")

    def test_every_code_is_named_after_itself(self):
        drifted = sorted(
            f"{name} = {value!r} (expected {self._expected_code(name)!r})"
            for name, value in self._codes().items()
            if name not in self.EXCEPTIONS and value != self._expected_code(name)
        )
        assert drifted == []

    def test_the_documented_exception_is_still_the_only_one(self):
        assert {n: v for n, v in self._codes().items() if n in self.EXCEPTIONS} == self.EXCEPTIONS

    def test_the_exception_matches_the_caveat_of_the_same_name(self):
        # What licenses the exception: the Unresolved outcome and the firmware
        # caveat are one fact, so they are one string.
        assert atlas.UNRESOLVED_STANDALONE == atlas.CAVEAT_STANDALONE_UNSUPPORTED


class TestTheLaunchAnswerIsValidated:
    """An entry's launch answer (#84): a known verdict, a launcher exactly when startable, one reason otherwise."""

    LAUNCHER = {
        "path": "/app/retrodeck/components/dolphin/component_launcher.sh",
        "replacement_command": None,
        "app_id": "net.retrodeck.retrodeck",
        "rule": "staticpath",
        "entry": "/app/retrodeck/components/dolphin/component_launcher.sh",
    }
    UNSUPPORTED = {"code": "launch-resolution-unsupported", "data": {}}

    def entry(self, **overrides: Any) -> dict[str, Any]:
        return {
            "system": _pair("gc"),
            "label": "Dolphin (Standalone)",
            "kind": "standalone",
            "core_so": None,
            "emulator": "DOLPHIN",
            "declared_index": 0,
            "selection": None,
            "availability": "startable",
            "launcher": self.LAUNCHER,
            "core_path": None,
            "caveats": [],
            **overrides,
        }

    def test_a_startable_entry_and_an_unestablished_one_with_its_reason_pass(self):
        _validate_emulator("v", self.entry())
        _validate_emulator(
            "v", self.entry(availability="unestablished", launcher=None, caveats=[self.UNSUPPORTED])
        )

    def test_an_unknown_verdict_is_refused(self):
        entry = self.entry(availability="needs-setup")
        with pytest.raises(validate_vectors.VectorError, match="availability must be one of"):
            _validate_emulator("v", entry)

    def test_a_launcher_beside_another_verdict_is_refused(self):
        entry = self.entry(availability="unestablished", caveats=[self.UNSUPPORTED])
        with pytest.raises(validate_vectors.VectorError, match="exactly when its availability is startable"):
            _validate_emulator("v", entry)

    def test_a_verdict_without_its_reason_is_refused(self):
        entry = self.entry(availability="unestablished", launcher=None)
        with pytest.raises(validate_vectors.VectorError, match="exactly one reason caveat"):
            _validate_emulator("v", entry)

    def test_a_reason_for_the_other_verdict_is_refused(self):
        entry = self.entry(availability="not-installed", launcher=None, caveats=[self.UNSUPPORTED])
        with pytest.raises(validate_vectors.VectorError, match="exactly one reason caveat"):
            _validate_emulator("v", entry)

    def test_two_reasons_are_refused_and_the_custom_layer_note_is_none(self):
        custom = {"code": "find-rules-unreadable", "data": {"layer": "custom"}}
        _validate_emulator("v", self.entry(caveats=[custom]))
        entry = self.entry(
            availability="unestablished",
            launcher=None,
            caveats=[self.UNSUPPORTED, {"code": "find-rules-unreadable", "data": {"layer": "bundled"}}],
        )
        with pytest.raises(validate_vectors.VectorError, match="exactly one reason caveat"):
            _validate_emulator("v", entry)

    def test_a_reason_beside_startable_is_refused(self):
        entry = self.entry(caveats=[self.UNSUPPORTED])
        with pytest.raises(validate_vectors.VectorError, match="startable emulator states the reason"):
            _validate_emulator("v", entry)

    def test_a_core_path_off_a_startable_libretro_entry_is_refused(self):
        entry = self.entry(core_path="/var/config/retroarch/cores/x.so")
        with pytest.raises(validate_vectors.VectorError, match="core_path stands only"):
            _validate_emulator("v", entry)

    def test_a_launcher_of_the_wrong_shape_is_refused(self):
        wrong_rule = self.entry(launcher={**self.LAUNCHER, "rule": "corepath"})
        with pytest.raises(validate_vectors.VectorError, match="launcher.rule must be one of"):
            _validate_emulator("v", wrong_rule)
        wrong_fields = self.entry(launcher={"path": "/x"})
        with pytest.raises(validate_vectors.VectorError, match="launcher must be exactly the fields"):
            _validate_emulator("v", wrong_fields)


def _portability_vector(name: str) -> dict[str, Any]:
    """One vector of the save-portability corpus, as a fresh copy to break."""
    path = Path(__file__).resolve().parents[1] / "vectors" / "machines" / "save-portability.json"
    vectors = json.loads(path.read_text(encoding="utf-8"))["vectors"]
    return json.loads(json.dumps(next(v for v in vectors if v["name"] == name)))


class TestTheSavePortabilityShape:
    LOST_CARD = "psx-a-second-card-the-target-keeps-none-of-does-not-carry-over"

    def test_the_corpus_vector_passes(self):
        validate_machines_vector(_portability_vector(self.LOST_CARD))

    def test_a_query_naming_one_entry_twice_is_refused(self):
        vector = _portability_vector(self.LOST_CARD)
        vector["input"]["save_portability_query"]["target"] = vector["input"]["save_portability_query"]["source"]
        with pytest.raises(VectorError, match="names one entry twice"):
            validate_machines_vector(vector)

    def test_a_summary_milder_than_a_part_is_refused(self):
        vector = _portability_vector(self.LOST_CARD)
        vector["expected"]["save_portability"]["verdict"] = "same-files"
        with pytest.raises(VectorError, match="milder than one of its parts"):
            validate_machines_vector(vector)

    def test_moves_on_a_part_that_is_not_same_data_are_refused(self):
        vector = _portability_vector(self.LOST_CARD)
        vector["expected"]["save_portability"]["parts"][0]["moves"] = ["name"]
        with pytest.raises(VectorError, match="moves stand exactly"):
            validate_machines_vector(vector)

    def test_a_part_region_outside_the_vocabulary_is_refused(self):
        vector = _portability_vector(self.LOST_CARD)
        vector["expected"]["save_portability"]["parts"][0]["region"] = "KOR"
        with pytest.raises(VectorError, match="region must be null or one of"):
            validate_machines_vector(vector)

    def test_a_not_readable_part_may_name_the_targets_group(self):
        # A part RetroArch loads as it lies into a layout of the target's own
        # is lost although the target keeps a file for it, which its group names.
        vector = _portability_vector(self.LOST_CARD)
        parts = vector["expected"]["save_portability"]["parts"]
        parts[1]["target_group"] = parts[0]["target_group"]
        validate_machines_vector(vector)
