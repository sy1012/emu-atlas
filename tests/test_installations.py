"""Tests for atlas.installations — handles, health, and the live resolver."""

from __future__ import annotations

import dataclasses
import json
import sys
import types
from collections import Counter
from pathlib import Path

import pytest

import atlas
from atlas._agreement import Agreement
from atlas.contract import catalogue_contract, launch_command_contract, launchable_contract
from atlas.distribution_downloads import lookup_distribution_downloads
from atlas.distribution_supplied import lookup_distribution_supplied
from atlas.firmware import resolve_links
from atlas.installations import _fill_rule_templates  # pyright: ignore[reportPrivateUsage]
from atlas.launch import PROBE_HIT, PROBE_MISS, PROBE_UNKNOWN
from atlas.machine import GLOB_INCOMPLETE, SYMLINK_HOPS, FixtureMachine, GlobResult
from atlas.oddities import SaveGroup, SaveMode
from atlas.platforms import systems_reached, translate
from atlas.save_formats import save_formats
from atlas.save_memory import SaveMemoryRecord, SystemMemory, load_save_memory
from tests.answers import placed, state_placed
from tests.test_machine_vectors import fixture_machine

HOME = "/home/deck"
RETRODECK_JSON = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retrodeck/retrodeck.json"
RETRODECK_CFG = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/retroarch.cfg"
RETRODECK_OVERRIDES = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/config"
ESDE_SETTINGS = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/ES-DE/settings/es_settings.xml"
EMUDECK_SETTINGS = f"{HOME}/.config/EmuDeck/settings.sh"
STANDALONE_CFG = f"{HOME}/.var/app/org.libretro.RetroArch/config/retroarch/retroarch.cfg"

RD_JSON = '{"paths": {"rd_home_path": "/mnt/sd/retrodeck", "saves_path": "/mnt/sd/retrodeck/saves"}}'
# The two folders health checks beside RD_JSON's saves root: the BIOS folder
# under its root, and the frontend's default ROM root where no ES-DE settings
# set one. A fixture modelling a working installation names them.
RD_BIOS = "/mnt/sd/retrodeck/bios"
RD_DEFAULT_ROMS = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/ROMs"
RD_DEPLOY_CORES = "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/cores"


def _retrodeck(files, **kwargs):
    machine = FixtureMachine(files, **kwargs)
    return atlas.RetroDeck(HOME, machine)


RD_OVERLAY = "/mnt/sd/retrodeck/ES-DE/custom_systems/es_systems.xml"
RD_BUNDLED_ESDE = (
    "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/retrodeck/"
    "components/es-de/share/es-de/resources/systems/linux/es_systems.xml"
)
GB_SYSTEM = (
    '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>gb</name>\n'
    "    <path>%ROMPATH%/gb</path>\n    <extension>.gb</extension>\n"
    '    <command label="Gambatte">retroarch -L /app/cores/gambatte_libretro.so %ROM%</command>\n'
    "  </system>\n</systemList>\n"
)


class TestABrokenCatalogueEmptiesTheFrontend:
    """Issue #100: a systems file ES-DE cannot load aborts its whole catalogue."""

    BASE = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n',
        RD_BUNDLED_ESDE: GB_SYSTEM,
    }

    def _rd(self, overlay):
        return _retrodeck(
            {**self.BASE, RD_OVERLAY: overlay}, dirs=["/mnt/sd/retrodeck/saves"]
        )

    def test_an_unparseable_overlay_kills_the_bundled_catalogue_too(self):
        rd = self._rd("<systemList><system><name>gb</name>")
        answer = rd.systems()
        assert answer.systems == ()
        stated = [c for c in answer.caveats if c.code == atlas.HEALTH_ISSUE_CATALOGUE_INVALID]
        assert stated
        assert stated[0].data == {"path": RD_OVERLAY, "problem": "parse-error"}

    def test_a_document_without_a_systemlist_is_the_same_refusal(self):
        # RetroDECK's real stub carries an EMPTY <systemList/>, which is fine;
        # a document with none at all is INVALID_FILE (SystemData.cpp:900-903).
        rd = self._rd('<?xml version="1.0"?>\n<!-- nothing else -->\n')
        answer = rd.systems()
        assert answer.systems == ()
        stated = [c for c in answer.caveats if c.code == atlas.HEALTH_ISSUE_CATALOGUE_INVALID]
        assert stated
        assert stated[0].data["problem"] == "missing-systemlist"

    def test_the_finding_is_installation_health(self):
        rd = self._rd("<systemList><system><name>gb</name>")
        assert atlas.HEALTH_ISSUE_CATALOGUE_INVALID in [c.code for c in rd.health().issues]

    def test_the_inventory_states_the_refusal_it_answers_empty_under(self):
        # The catalogue in force is EMPTY when ES-DE refuses a layer, so the
        # inventory names no standalone emulator — and the finding that says
        # why rides the answer, once and with no system in its data. Without it
        # the empty list reads as a frontend that declares none.
        rd = self._rd("<systemList><system><name>gb</name>")
        answer = rd.firmware_inventory()
        stated = [c for c in answer.caveats if c.code == atlas.HEALTH_ISSUE_CATALOGUE_INVALID]
        assert len(stated) == 1
        assert stated[0].data == {"path": RD_OVERLAY, "problem": "parse-error"}

    def test_an_empty_systemlist_stays_healthy(self):
        # The healthy stub shape: parses, declares nothing, ES-DE moves on.
        rd = self._rd('<?xml version="1.0"?>\n<systemList>\n<!-- stub -->\n</systemList>\n')
        answer = rd.systems()
        assert answer.systems == (("esde", "gb"),)
        assert not any(
            c.code == atlas.HEALTH_ISSUE_CATALOGUE_INVALID for c in answer.caveats
        )


class TestAnUnwiredContentTreeIsAFinding:
    """Issue #104: a hub tree without its emulator-side link loses what is filed there.

    The exemplar pair is the Citra texture row (hub
    ``texture_packs/retroarch-core/Citra/textures``, emulator side
    ``<xdg-config>/retroarch/saves/Citra/load/textures``); the wired contrast
    is the PPSSPP mods row. Every gate is exercised as its own case, because
    each one failing open would alarm a machine the table knows nothing about.
    """

    VERSIONED_JSON = (
        '{"version": "0.10.9b", '
        '"paths": {"rd_home_path": "/mnt/sd/retrodeck", "saves_path": "/mnt/sd/retrodeck/saves"}}'
    )
    HUB_TREE = "/mnt/sd/retrodeck/texture_packs/retroarch-core/Citra/textures"
    EMULATOR_SIDE = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/saves/Citra/load/textures"

    def _rd(self, *, marker=VERSIONED_JSON, dirs=(), symlinks=None, inaccessible=()):
        machine = FixtureMachine(
            {RETRODECK_JSON: marker, RETRODECK_CFG: 'libretro_directory = "/app/cores"\n'},
            dirs=["/mnt/sd/retrodeck/saves", *dirs],
            symlinks=symlinks or {},
            inaccessible=list(inaccessible),
        )
        return atlas.RetroDeck(HOME, machine)

    def _findings(self, rd):
        return [c for c in rd.health().issues if c.code == atlas.HEALTH_ISSUE_CONTENT_TREE_UNWIRED]

    def test_a_plain_directory_in_place_of_the_link_fires(self):
        rd = self._rd(dirs=[self.HUB_TREE, self.EMULATOR_SIDE])
        findings = self._findings(rd)
        assert [f.data for f in findings] == [
            {
                "family": "texture_packs",
                "hub": self.HUB_TREE,
                "path": self.EMULATOR_SIDE,
                "problem": "not-a-link",
            }
        ]

    def test_a_missing_emulator_side_fires_its_own_problem(self):
        rd = self._rd(dirs=[self.HUB_TREE])
        findings = self._findings(rd)
        assert [f.data["problem"] for f in findings] == ["missing"]

    def test_a_link_settling_outside_the_hub_names_where_it_went(self):
        rd = self._rd(
            dirs=[self.HUB_TREE, "/mnt/other/textures"],
            symlinks={self.EMULATOR_SIDE: "/mnt/other/textures"},
        )
        findings = self._findings(rd)
        assert [f.data for f in findings] == [
            {
                "family": "texture_packs",
                "hub": self.HUB_TREE,
                "path": self.EMULATOR_SIDE,
                "problem": "diverted",
                "target": "/mnt/other/textures",
            }
        ]

    def test_a_wired_pair_is_silent(self):
        rd = self._rd(dirs=[self.HUB_TREE], symlinks={self.EMULATOR_SIDE: self.HUB_TREE})
        assert self._findings(rd) == []

    def test_a_dead_link_into_the_hub_is_still_wired(self):
        # Creating the hub side brings the link to life — the routing stands,
        # so the pair supports no finding (the per-answer dead-symlink caveat
        # is the place that state is told).
        rd = self._rd(
            dirs=[self.HUB_TREE],
            symlinks={self.EMULATOR_SIDE: "/mnt/sd/retrodeck/texture_packs/somewhere/else"},
        )
        assert self._findings(rd) == []

    def test_a_link_into_an_older_hub_layout_is_still_wired(self):
        # RetroDECK 0.7-era upgrades linked Dolphin's whole hub directory, not
        # today's Textures tree below it. That link is hub wiring; the weak
        # criterion is what keeps a legitimately upgraded machine quiet.
        dolphin_side = f"{HOME}/.var/app/net.retrodeck.retrodeck/data/dolphin-emu/Load/Textures"
        rd = self._rd(
            dirs=["/mnt/sd/retrodeck/texture_packs/Dolphin/Textures"],
            symlinks={dolphin_side: "/mnt/sd/retrodeck/texture_packs/Dolphin"},
        )
        assert self._findings(rd) == []

    def test_an_absent_hub_tree_checks_nothing(self):
        rd = self._rd(dirs=[self.EMULATOR_SIDE])
        assert self._findings(rd) == []

    def test_a_version_the_table_never_read_checks_nothing(self):
        other = self.VERSIONED_JSON.replace("0.10.9b", "0.11.0b")
        rd = self._rd(marker=other, dirs=[self.HUB_TREE, self.EMULATOR_SIDE])
        assert self._findings(rd) == []

    def test_a_marker_without_a_version_checks_nothing(self):
        rd = self._rd(marker=RD_JSON, dirs=[self.HUB_TREE, self.EMULATOR_SIDE])
        assert self._findings(rd) == []

    def test_a_non_string_version_checks_nothing(self):
        marker = self.VERSIONED_JSON.replace('"0.10.9b"', '["0.10.9b"]')
        rd = self._rd(marker=marker, dirs=[self.HUB_TREE, self.EMULATOR_SIDE])
        assert self._findings(rd) == []

    # The pair 0.10.10b added: the RetroArch PPSSPP core's plugin tree.
    PLUGINS_HUB = "/mnt/sd/retrodeck/mods/retroarch-core/PPSSPP/PLUGINS"
    PLUGINS_SIDE = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/saves/PPSSPP/PSP/PLUGINS"

    def test_each_version_is_measured_against_its_own_row_set(self):
        later = self.VERSIONED_JSON.replace("0.10.9b", "0.10.10b")
        rd = self._rd(marker=later, dirs=[self.PLUGINS_HUB, self.PLUGINS_SIDE])
        assert [f.data for f in self._findings(rd)] == [
            {
                "family": "mods",
                "hub": self.PLUGINS_HUB,
                "path": self.PLUGINS_SIDE,
                "problem": "not-a-link",
            }
        ]

    def test_a_pair_a_version_never_promised_is_not_held_against_it(self):
        rd = self._rd(dirs=[self.PLUGINS_HUB, self.PLUGINS_SIDE])
        assert self._findings(rd) == []

    def test_the_later_version_still_checks_the_pairs_it_carried_over(self):
        later = self.VERSIONED_JSON.replace("0.10.9b", "0.10.10b")
        rd = self._rd(marker=later, dirs=[self.HUB_TREE, self.EMULATOR_SIDE])
        assert [f.data["hub"] for f in self._findings(rd)] == [self.HUB_TREE]

    def test_an_unstatable_emulator_side_supports_no_claim(self):
        rd = self._rd(dirs=[self.HUB_TREE], inaccessible=[self.EMULATOR_SIDE])
        assert self._findings(rd) == []


def _installers(answer: atlas.LaunchabilityAnswer) -> list[tuple[str, str | None]]:
    """Each installer as (emulator, its entry's label or None) — the pair a client reads."""
    assert answer.installers is not None
    return [
        (installer.emulator, None if installer.entry is None else installer.entry.label)
        for installer in answer.installers
    ]


class TestTheInstallersTravelWithTheirVerdictAlone:
    """``None`` and ``()`` are two statements, and only needs-installation makes either (#717)."""

    def test_installers_beside_another_verdict_are_refused(self):
        with pytest.raises(ValueError, match="exactly where the verdict is needs-installation"):
            atlas.LaunchabilityAnswer(verdict=atlas.VERDICT_LAUNCHABLE, extension=".iso", installers=())

    def test_needs_installation_without_installers_is_refused(self):
        with pytest.raises(ValueError, match="exactly where the verdict is needs-installation"):
            atlas.LaunchabilityAnswer(verdict=atlas.VERDICT_NEEDS_INSTALLATION, extension=".pkg")

    def test_an_empty_tuple_is_needs_installations_statement(self):
        answer = atlas.LaunchabilityAnswer(
            verdict=atlas.VERDICT_NEEDS_INSTALLATION, extension=".pkg", installers=()
        )
        assert answer.installers == ()


class TestTheBootTravelsWithALaunchableEntryAlone:
    """What an entry boots is a statement about a launch that happens (#618)."""

    BOOT = atlas.Boot("/roms/ps3/Game.ps3/PS3_GAME/USRDIR/EBOOT.BIN", "/roms/ps3/Game.ps3")

    def test_a_boot_beside_another_verdict_is_refused(self):
        with pytest.raises(ValueError, match="boots stand only on a launchable or unestablished verdict about an entry"):
            atlas.LaunchabilityAnswer(verdict=atlas.VERDICT_ENTRY_NOT_ACCEPTED, extension=".ps3", boots=self.BOOT)

    def test_a_boot_without_an_entry_is_refused(self):
        with pytest.raises(ValueError, match="boots stand only on a launchable or unestablished verdict about an entry"):
            atlas.LaunchabilityAnswer(verdict=atlas.VERDICT_LAUNCHABLE, extension=".ps3", boots=self.BOOT)

    def test_an_unestablished_reading_keeps_the_boot_it_established(self):
        # A boot reading that stops short still states what it boots (#776 D9).
        rd = TestLaunchable()._rd()  # pyright: ignore[reportPrivateUsage] - the class's own machine
        entry = rd.launchable("dreamcast", "/roms/dreamcast/Game.chd").entry
        answer = atlas.LaunchabilityAnswer(
            verdict=atlas.VERDICT_UNESTABLISHED, extension=".ps3", entry=entry, boots=self.BOOT
        )
        assert answer.boots == self.BOOT

    def test_no_boot_is_every_verdicts_default(self):
        assert atlas.LaunchabilityAnswer(verdict=atlas.VERDICT_LAUNCHABLE, extension=".iso").boots is None


class TestTheOpensTravelWithAnEntryAlone:
    """What an emulator opens is a statement about an entry, a refusal included (#716)."""

    OPENS = (atlas.Opened("/roms/psx/Game (Track 1).bin", atlas.HOW_NAMED, "/roms/psx/Game.cue", True),)

    def test_opens_beside_a_verdict_that_names_no_entry_are_refused(self):
        with pytest.raises(ValueError, match="opens stand only on a verdict about an entry"):
            atlas.LaunchabilityAnswer(verdict=atlas.VERDICT_UNKNOWN, extension=".cue", opens=self.OPENS)

    def test_opens_without_an_entry_are_refused(self):
        with pytest.raises(ValueError, match="opens stand only on a verdict about an entry"):
            atlas.LaunchabilityAnswer(verdict=atlas.VERDICT_LAUNCHABLE, extension=".cue", opens=self.OPENS)

    def test_no_opens_is_every_verdicts_default(self):
        assert atlas.LaunchabilityAnswer(verdict=atlas.VERDICT_LAUNCHABLE, extension=".cue").opens is None


class TestLaunchable:
    """Issues #36 and #776: whether a file launches as a system's content — and why not, when not.

    The verdict is the emulator's (#776 D1): the entry that would run is judged
    on what it is handed. Whether ES-DE's scan lists the file — its token from
    the last dot, case preserved, compared exactly against the declared tokens
    (FileSystemUtil.cpp:630-645, SystemData.cpp:669 @ v3.4.1) — rides beside
    the verdict as ``frontend-name-unscanned`` (D2).
    """

    DREAMCAST = (
        '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>dreamcast</name>\n'
        "    <path>%ROMPATH%/dreamcast</path>\n    <extension>.chd .cue .gdi</extension>\n"
        '    <command label="Flycast">retroarch -L /app/cores/flycast_libretro.so %ROM%</command>\n'
        "  </system>\n  <system>\n    <name>ps3</name>\n"
        "    <path>%ROMPATH%/ps3</path>\n    <extension>.iso .ps3 .ps3dir</extension>\n"
        '    <command label="RPCS3">%EMULATOR_RPCS3% %ROM%</command>\n'
        "  </system>\n</systemList>\n"
    )
    FILES = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\nlibretro_directory = "/app/cores"\n',
        RD_BUNDLED_ESDE: DREAMCAST,
        "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/metadata": "[Context]\nfilesystems=host;\n",
    }
    # Flycast's claims, as its core answers them: a track's .bin is one.
    FLYCAST = {"library_name": "Flycast", "valid_extensions": "chd|cdi|iso|elf|cue|gdi|lst|bin|dat|zip|7z|m3u"}

    def _rd(self, files=None):
        return _retrodeck(
            {**self.FILES, **(files or {})},
            dirs=["/mnt/sd/retrodeck/saves"],
            cores={f"{RD_DEPLOY_CORES}/flycast_libretro.so": self.FLYCAST},
        )

    def test_an_accepted_extension_is_launchable_with_its_entry(self):
        answer = self._rd().launchable("dreamcast", "/roms/dreamcast/Game.chd")
        assert answer.verdict == atlas.VERDICT_LAUNCHABLE
        assert answer.extension == ".chd"
        assert answer.accepted == (".chd", ".cue", ".gdi")
        assert answer.entry is not None
        assert answer.entry.label == "Flycast"

    def test_the_scan_is_case_sensitive_and_the_emulator_is_not(self):
        # ES-DE never lowercases: a .CHD file with only .chd declared never
        # appears in its menu. RetroArch folds case against the core's claims,
        # so the verdict is the emulator's take, and the scan rides beside it.
        answer = self._rd().launchable("dreamcast", "/roms/dreamcast/Game.CHD")
        assert answer.verdict == atlas.VERDICT_LAUNCHABLE
        assert answer.extension == ".CHD"
        assert [dict(c.data) for c in answer.caveats if c.code == atlas.CAVEAT_FRONTEND_NAME_UNSCANNED] == [
            {
                "source": "esde",
                "key": "dreamcast",
                "kind": atlas.SCANNED_KIND_FILE,
                "extension": ".CHD",
                "names": (".chd", ".cue", ".gdi"),
                "reason": atlas.UNSCANNED_TOKEN_NOT_LISTED,
            }
        ]

    def test_a_track_file_is_the_cores_claim_and_the_scan_leaves_it_out(self):
        # The GDI-rip case: the accept-list deliberately excludes track files,
        # which ES-DE therefore never lists — the core claims .bin all the
        # same, so the verdict is its, and the name the frontend expects is
        # stated beside it.
        answer = self._rd().launchable("dreamcast", "/roms/dreamcast/Game (Track 1).bin")
        assert answer.verdict == atlas.VERDICT_LAUNCHABLE
        assert [c.data["reason"] for c in answer.caveats if c.code == atlas.CAVEAT_FRONTEND_NAME_UNSCANNED] == [
            atlas.UNSCANNED_TOKEN_NOT_LISTED
        ]

    def test_a_psn_package_needs_installation_first(self):
        answer = self._rd().launchable("ps3", "/roms/ps3/Game.pkg")
        assert answer.verdict == atlas.VERDICT_NEEDS_INSTALLATION
        assert answer.extension == ".pkg"
        assert answer.entry is None

    def test_a_psn_package_names_its_installer_with_the_entry_that_runs_it(self):
        # Issue #717: RPCS3 is data, joined to the system's declared entry on
        # the token both spell it with.
        answer = self._rd().launchable("ps3", "/roms/ps3/Game.pkg")
        assert _installers(answer) == [("RPCS3", "RPCS3")]

    PS3_TWO_ENTRIES = (
        '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>ps3</name>\n'
        "    <path>%ROMPATH%/ps3</path>\n    <extension>.iso .ps3</extension>\n"
        '    <command label="RPCS3 Directory">%EMULATOR_RPCS3% --no-gui %ROM%</command>\n'
        '    <command label="RPCS3 ISO">%EMULATOR_RPCS3% --no-gui %ROM%</command>\n'
        "  </system>\n</systemList>\n"
    )
    PS3_GAMELIST = "/mnt/sd/retrodeck/ES-DE/gamelists/ps3/gamelist.xml"
    PS3_PACKAGE = "/mnt/sd/retrodeck/roms/ps3/Game.pkg"

    def test_of_several_entries_the_installer_takes_the_one_the_frontend_ranks_first(self):
        # Two entries run RPCS3: without a choice the first declared answers,
        # and a per-game choice of the second moves it first — the selection
        # hierarchy the launch command uses, not a second ranking.
        files = {
            RD_BUNDLED_ESDE: self.PS3_TWO_ENTRIES,
            self.PS3_PACKAGE: "",
            ESDE_SETTINGS: '<string name="ROMDirectory" value="/mnt/sd/retrodeck/roms" />\n',
        }
        plain = self._rd(files).launchable("ps3", self.PS3_PACKAGE)
        assert _installers(plain) == [("RPCS3", "RPCS3 Directory")]
        chosen = self._rd(
            {
                **files,
                self.PS3_GAMELIST: (
                    "<gameList><game><path>./Game.pkg</path>"
                    "<altemulator>RPCS3 ISO</altemulator></game></gameList>"
                ),
            }
        ).launchable("ps3", self.PS3_PACKAGE)
        assert _installers(chosen) == [("RPCS3", "RPCS3 ISO")]

    def test_a_ps4_package_needs_installation_with_no_installer(self):
        # Issue #717 (D3): the right file, and nothing here installs it — an
        # empty list, which is not the None every other verdict carries.
        ps4 = self.DREAMCAST.replace("<name>ps3</name>", "<name>ps4</name>").replace(
            "<extension>.iso .ps3 .ps3dir</extension>", "<extension>.bin .desktop .ps4</extension>"
        ).replace("%EMULATOR_RPCS3%", "%EMULATOR_SHADPS4%")
        answer = self._rd({RD_BUNDLED_ESDE: ps4}).launchable("ps4", "/roms/ps4/Game.pkg")
        assert answer.verdict == atlas.VERDICT_NEEDS_INSTALLATION
        assert answer.installers == ()

    @pytest.mark.parametrize(
        ("system", "name", "verdict"),
        [
            ("dreamcast", "Game.chd", atlas.VERDICT_LAUNCHABLE),
            ("dreamcast", "Game (Track 1).bin", atlas.VERDICT_LAUNCHABLE),
            ("wonderswan", "Game.ws", atlas.VERDICT_UNKNOWN),
        ],
    )
    def test_every_other_verdict_carries_no_installers(self, system, name, verdict):
        answer = self._rd().launchable(system, f"/roms/{system}/{name}")
        assert answer.verdict == verdict
        assert answer.installers is None

    def test_an_undeclared_system_is_unknown_not_refused_as_content(self):
        answer = self._rd().launchable("wonderswan", "/roms/wonderswan/Game.ws")
        assert answer.verdict == atlas.VERDICT_UNKNOWN
        assert atlas.CAVEAT_SYSTEM_UNKNOWN in [c.code for c in answer.caveats]

    def test_a_system_esde_would_skip_is_unknown(self):
        # A declared system without a <command> never loads (loadConfig skips
        # it, SystemData.cpp:1109-1119) — its accept-list judges nothing.
        broken = self.DREAMCAST.replace(
            '<command label="Flycast">retroarch -L /app/cores/flycast_libretro.so %ROM%</command>\n',
            "",
        )
        answer = self._rd({RD_BUNDLED_ESDE: broken}).launchable(
            "dreamcast", "/roms/dreamcast/Game.chd"
        )
        assert answer.verdict == atlas.VERDICT_UNKNOWN
        assert atlas.CAVEAT_SYSTEM_UNKNOWN in [c.code for c in answer.caveats]

    def test_a_system_whose_commands_are_all_blank_names_the_blank_command(self):
        # ES-DE keeps a blank <command> and loads the system (SystemData.cpp:
        # 1067-1070): it is held, no entry is judged, and the answer says the
        # command is blank rather than calling the system unknown (#784 D60).
        blank = self.DREAMCAST.replace(
            "retroarch -L /app/cores/flycast_libretro.so %ROM%</command>", "  </command>"
        )
        assert blank != self.DREAMCAST
        answer = self._rd({RD_BUNDLED_ESDE: blank}).launchable("dreamcast", "/roms/dreamcast/Game.chd")
        assert answer.verdict == atlas.VERDICT_UNKNOWN
        assert answer.resolution is not None
        assert answer.resolution.status == atlas.RESOLUTION_RESOLVED
        assert atlas.CAVEAT_SYSTEM_UNKNOWN not in [c.code for c in answer.caveats]
        [unsupported] = [c for c in answer.caveats if c.code == atlas.CAVEAT_LAUNCH_RESOLUTION_UNSUPPORTED]
        assert unsupported.data == {}
        assert "keeps is blank" in unsupported.message

    N3DS = (
        '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>n3ds</name>\n'
        "    <path>%ROMPATH%/n3ds</path>\n    <extension>.3ds .zip .7z</extension>\n"
        '    <command label="Azahar">%EMULATOR_AZAHAR% %ROM%</command>\n'
        '    <command label="Citra">retroarch -L /app/cores/citra_libretro.so %ROM%</command>\n'
        "  </system>\n</systemList>\n"
    )
    DEPLOY_CORES = "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/cores"
    CFG_WITH_CORES = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\nlibretro_directory = "/app/cores"\n'
    )

    def _n3ds(self, cores=None):
        return _retrodeck(
            {
                **self.FILES,
                RETRODECK_CFG: self.CFG_WITH_CORES,
                RD_BUNDLED_ESDE: self.N3DS,
            },
            dirs=["/mnt/sd/retrodeck/saves", RD_BIOS],
            cores=cores or {},
        )

    def test_a_recorded_standalone_refusal_flips_the_verdict(self):
        # Issue #66's founding case: the union says yes, the default entry is
        # a standalone recorded as opening no archive, and the alternative
        # that would take the container is named.
        citra = {
            f"{self.DEPLOY_CORES}/citra_libretro.so": {
                "library_name": "Citra",
                "valid_extensions": "3ds|3dsx|cia|elf",
                "block_extract": False,
            }
        }
        answer = self._n3ds(citra).launchable("n3ds", "/roms/n3ds/Game.zip")
        assert answer.verdict == atlas.VERDICT_ENTRY_NOT_ACCEPTED
        assert answer.entry is not None
        assert answer.entry.label == "Azahar"
        assert answer.alternatives == ("Citra",)

    def test_a_block_extract_core_handed_an_unclaimed_archive_refuses(self):
        # The one libretro refusal this can establish: block_extract means the
        # archive goes to the core raw (task_content.c:742, :1735), and the
        # core never claimed to read one.
        core = {
            f"{self.DEPLOY_CORES}/citra_libretro.so": {
                "library_name": "Citra",
                "valid_extensions": "3ds|3dsx",
                "block_extract": True,
            }
        }
        catalogue = self.N3DS.replace(
            '    <command label="Azahar">%EMULATOR_AZAHAR% %ROM%</command>\n', ""
        )
        rd = _retrodeck(
            {**self.FILES, RETRODECK_CFG: self.CFG_WITH_CORES, RD_BUNDLED_ESDE: catalogue},
            dirs=["/mnt/sd/retrodeck/saves"],
            cores=core,
        )
        answer = rd.launchable("n3ds", "/roms/n3ds/Game.zip")
        assert answer.verdict == atlas.VERDICT_ENTRY_NOT_ACCEPTED
        assert answer.alternatives == ()

    def test_an_archive_for_an_extracting_core_is_launchable_with_the_boundary(self):
        core = {
            f"{self.DEPLOY_CORES}/citra_libretro.so": {
                "library_name": "Citra",
                "valid_extensions": "3ds|3dsx",
                "block_extract": False,
            }
        }
        catalogue = self.N3DS.replace(
            '    <command label="Azahar">%EMULATOR_AZAHAR% %ROM%</command>\n', ""
        )
        rd = _retrodeck(
            {**self.FILES, RETRODECK_CFG: self.CFG_WITH_CORES, RD_BUNDLED_ESDE: catalogue},
            dirs=["/mnt/sd/retrodeck/saves"],
            cores=core,
        )
        answer = rd.launchable("n3ds", "/roms/n3ds/Game.zip")
        assert answer.verdict == atlas.VERDICT_LAUNCHABLE
        assert atlas.CAVEAT_ARCHIVE_CONTENTS_UNREAD in [c.code for c in answer.caveats]

    def test_a_direct_file_outside_the_claims_is_attempted_with_a_statement(self):
        core = {
            f"{self.DEPLOY_CORES}/citra_libretro.so": {
                "library_name": "Citra",
                "valid_extensions": "3dsx|cia",
                "block_extract": False,
            }
        }
        catalogue = self.N3DS.replace(
            '    <command label="Azahar">%EMULATOR_AZAHAR% %ROM%</command>\n', ""
        )
        rd = _retrodeck(
            {**self.FILES, RETRODECK_CFG: self.CFG_WITH_CORES, RD_BUNDLED_ESDE: catalogue},
            dirs=["/mnt/sd/retrodeck/saves"],
            cores=core,
        )
        answer = rd.launchable("n3ds", "/roms/n3ds/Game.3ds")
        # Attempted, never refused — and whether the core reads it is not
        # established (#776 D10).
        assert answer.verdict == atlas.VERDICT_UNESTABLISHED
        assert atlas.CAVEAT_ENTRY_FORMAT_UNCLAIMED in [c.code for c in answer.caveats]

    def test_a_standalone_without_a_card_is_unestablished_never_refuses(self):
        # Azahar HAS a card and takes .3ds — the uncarded standalone is the
        # discriminating entry here.
        rpcs3 = self.N3DS.replace("AZAHAR", "RPCS3").replace(
            '<command label="Azahar">%EMULATOR_RPCS3% %ROM%</command>',
            '<command label="RPCS3">%EMULATOR_RPCS3% %ROM%</command>',
        )
        rd = _retrodeck(
            {**self.FILES, RETRODECK_CFG: self.CFG_WITH_CORES, RD_BUNDLED_ESDE: rpcs3},
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        answer = rd.launchable("n3ds", "/roms/n3ds/Game.3ds")
        assert answer.verdict == atlas.VERDICT_UNESTABLISHED
        assert atlas.CAVEAT_ENTRY_FORMAT_UNESTABLISHED in [c.code for c in answer.caveats]

    def test_a_3ds_archive_names_both_installers_and_only_the_declared_one_has_an_entry(self):
        # AzaharPlus installs a .cia as Azahar does, but this catalogue does
        # not declare it: named, with no entry.
        answer = self._n3ds().launchable("n3ds", "/roms/n3ds/Game.cia")
        assert answer.verdict == atlas.VERDICT_NEEDS_INSTALLATION
        assert _installers(answer) == [("AZAHAR", "Azahar"), ("AZAHARPLUS", None)]

    def test_a_label_leaves_the_installers_as_they_are(self):
        # The remedy is to install the file, whichever entry the caller would
        # start it through — Citra, a libretro entry, installs nothing.
        rd = self._n3ds()
        named = rd.launchable("n3ds", "/roms/n3ds/Game.cia", label="Citra")
        assert named.verdict == atlas.VERDICT_NEEDS_INSTALLATION
        assert _installers(named) == [("AZAHAR", "Azahar"), ("AZAHARPLUS", None)]

    def test_a_list_that_accepts_a_3ds_archive_still_needs_installation(self):
        # Issue #717 (D4): booting a .cia only offers to install it. The
        # install-first record is about the platform's format, so it answers
        # before any entry is asked, whatever the catalogue lists (#776).
        catalogue = self.N3DS.replace(
            "<extension>.3ds .zip .7z</extension>", "<extension>.3ds .cia</extension>"
        )
        rd = _retrodeck(
            {**self.FILES, RETRODECK_CFG: self.CFG_WITH_CORES, RD_BUNDLED_ESDE: catalogue},
            dirs=["/mnt/sd/retrodeck/saves", RD_BIOS],
        )
        answer = rd.launchable("n3ds", "/roms/n3ds/Game.cia")
        assert answer.verdict == atlas.VERDICT_NEEDS_INSTALLATION
        assert answer.entry is None
        assert answer.installers is not None

    def test_an_entry_not_accepted_verdict_carries_no_installers(self):
        answer = self._n3ds().launchable("n3ds", "/roms/n3ds/Game.zip")
        assert answer.verdict == atlas.VERDICT_ENTRY_NOT_ACCEPTED
        assert answer.installers is None

    def test_the_recorded_azahar_card_confirms_its_own_formats(self):
        answer = self._n3ds().launchable("n3ds", "/roms/n3ds/Game.3ds")
        assert answer.verdict == atlas.VERDICT_LAUNCHABLE
        assert answer.entry is not None
        assert answer.entry.label == "Azahar"
        assert [c.code for c in answer.caveats] == []

    def test_the_loader_archive_quirk_is_upstreams(self):
        # path_is_compressed_file folds zip/zst/apk per character and the 7z
        # only at its digit — a '.7Z' is not compressed to that loader, so it
        # is a plain unclaimed format here where '.7z' is an opened container.
        core = {
            f"{self.DEPLOY_CORES}/citra_libretro.so": {
                "library_name": "Citra",
                "valid_extensions": "3ds|3dsx",
                "block_extract": False,
            }
        }
        catalogue = self.N3DS.replace(
            '    <command label="Azahar">%EMULATOR_AZAHAR% %ROM%</command>\n', ""
        ).replace("<extension>.3ds .zip .7z</extension>", "<extension>.3ds .7z .7Z</extension>")
        rd = _retrodeck(
            {**self.FILES, RETRODECK_CFG: self.CFG_WITH_CORES, RD_BUNDLED_ESDE: catalogue},
            dirs=["/mnt/sd/retrodeck/saves"],
            cores=core,
        )
        lower = rd.launchable("n3ds", "/roms/n3ds/Game.7z")
        upper = rd.launchable("n3ds", "/roms/n3ds/Game.7Z")
        assert atlas.CAVEAT_ARCHIVE_CONTENTS_UNREAD in [c.code for c in lower.caveats]
        assert atlas.CAVEAT_ENTRY_FORMAT_UNCLAIMED in [c.code for c in upper.caveats]

    CITRA_EXTRACTING = {
        f"{DEPLOY_CORES}/citra_libretro.so": {
            "library_name": "Citra",
            "valid_extensions": "3ds|3dsx|cia|elf",
            "block_extract": False,
        }
    }

    def test_a_label_judges_the_entry_it_names(self):
        # Issue #715: without the label the default Azahar refuses the zip
        # (test_a_recorded_standalone_refusal_flips_the_verdict); a caller
        # that starts the game through Citra asks about Citra, which RetroArch
        # opens the container for.
        answer = self._n3ds(self.CITRA_EXTRACTING).launchable(
            "n3ds", "/roms/n3ds/Game.zip", label="Citra"
        )
        assert answer.verdict == atlas.VERDICT_LAUNCHABLE
        assert answer.entry is not None
        assert answer.entry.label == "Citra"
        assert answer.alternatives == ()

    def test_a_label_naming_a_refusing_entry_offers_the_default_as_an_alternative(self):
        # The default (Citra, declared first) takes the zip and the named
        # Azahar does not: the verdict is about Azahar, and the alternatives
        # are the other entries — the one that would run among them.
        citra_first = self.N3DS.replace(
            '    <command label="Azahar">%EMULATOR_AZAHAR% %ROM%</command>\n', ""
        ).replace(
            "  </system>",
            '    <command label="Azahar">%EMULATOR_AZAHAR% %ROM%</command>\n  </system>',
        )
        rd = _retrodeck(
            {**self.FILES, RETRODECK_CFG: self.CFG_WITH_CORES, RD_BUNDLED_ESDE: citra_first},
            dirs=["/mnt/sd/retrodeck/saves", RD_BIOS],
            cores=self.CITRA_EXTRACTING,
        )
        assert rd.launchable("n3ds", "/roms/n3ds/Game.zip").verdict == atlas.VERDICT_LAUNCHABLE
        answer = rd.launchable("n3ds", "/roms/n3ds/Game.zip", label="Azahar")
        assert answer.verdict == atlas.VERDICT_ENTRY_NOT_ACCEPTED
        assert answer.entry is not None
        assert answer.entry.label == "Azahar"
        assert answer.alternatives == ("Citra",)

    @pytest.mark.parametrize("name", ["Game.3ds", "Game.cia"])
    def test_an_unknown_label_is_refused_whatever_the_file(self, name):
        # Accepted or not, the file is judged by no entry: the caller named one
        # the system does not carry, and the refusal is the launch command's.
        answer = self._n3ds().launchable("n3ds", f"/roms/n3ds/{name}", label="Citra (Standalone)")
        assert answer.verdict == atlas.VERDICT_UNKNOWN
        assert answer.entry is None
        assert answer.alternatives == ()
        assert answer.accepted == (".3ds", ".zip", ".7z")
        assert [(c.code, c.data) for c in answer.caveats] == [
            (
                atlas.CAVEAT_LAUNCH_COMMAND_LABEL_UNKNOWN,
                {"source": "esde", "key": "n3ds", "label": "Citra (Standalone)"},
            )
        ]

    def test_a_label_on_an_undeclared_system_is_the_systems_unknown(self):
        # No entries at all: the launch command's helper has nothing to look
        # the label up in, and the system's own refusal is the answer.
        answer = self._rd().launchable("wonderswan", "/roms/wonderswan/Game.ws", label="Mednafen")
        assert answer.verdict == atlas.VERDICT_UNKNOWN
        codes = [c.code for c in answer.caveats]
        assert atlas.CAVEAT_SYSTEM_UNKNOWN in codes
        assert atlas.CAVEAT_LAUNCH_COMMAND_LABEL_UNKNOWN not in codes

    def test_a_catalogue_less_arrangement_answers_unknown(self):
        machine = FixtureMachine(
            {f"{HOME}/.config/retroarch/retroarch.cfg": 'savefile_directory = "~/saves"\n'}
        )
        answer = atlas.BareRetroArchNative(HOME, machine).launchable(
            "dreamcast", "/roms/dreamcast/Game.chd"
        )
        assert answer.verdict == atlas.VERDICT_UNKNOWN
        assert answer.accepted == ()

    def test_a_sealed_catalogue_keeps_an_undeclared_system_unclaimed(self):
        # EmuDeck's bundled layer is sealed: the system may be declared in the
        # part atlas cannot open, so unknown rides the sealed statement alone —
        # never system-unknown, which would claim a complete read.
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\n',
                STANDALONE_CFG: 'savefile_directory = "~/saves"\n',
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": (
                    '<?xml version="1.0"?><systemList></systemList>'
                ),
            }
        )
        answer = atlas.EmuDeck(HOME, machine).launchable("dreamcast", "/roms/dreamcast/Game.chd")
        assert answer.verdict == atlas.VERDICT_UNKNOWN
        codes = [c.code for c in answer.caveats]
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED in codes
        assert atlas.CAVEAT_SYSTEM_UNKNOWN not in codes

    SKIPPED_DREAMCAST = (
        '<?xml version="1.0"?>\n<loadExclusive/>\n<systemList><system><name>dreamcast</name>'
        "<path>%ROMPATH%/dreamcast</path></system></systemList>"
    )

    def test_a_system_es_de_skips_is_named_with_the_tag_it_lacks_on_emudeck(self):
        # The skipped declaration is no declared one (#784 D61), yet the held
        # check names the tag it lacks rather than calling it undeclared,
        # because it consults the skipped systems before the declared ones
        # (#784 D58).
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\n',
                STANDALONE_CFG: 'savefile_directory = "~/saves"\n',
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.SKIPPED_DREAMCAST,
            }
        )
        answer = atlas.EmuDeck(HOME, machine).emulators_for("dreamcast")
        [unknown] = [c for c in answer.caveats if c.code == atlas.CAVEAT_SYSTEM_UNKNOWN]
        assert "without an <extension> list that names an extension" in unknown.message

    def test_a_system_es_de_skips_is_named_with_the_tag_it_lacks_on_retrodeck(self):
        skipped = self.DREAMCAST.replace("    <extension>.chd .cue .gdi</extension>\n", "")
        assert skipped != self.DREAMCAST
        answer = self._rd({RD_BUNDLED_ESDE: skipped}).emulators_for("dreamcast")
        [unknown] = [c for c in answer.caveats if c.code == atlas.CAVEAT_SYSTEM_UNKNOWN]
        assert "without an <extension> list that names an extension" in unknown.message


class TestTheArgumentsACommandHandsItsEmulator:
    """Issue #618: a loader card answers for the arguments it was read for, whatever only sets up the run."""

    @pytest.mark.parametrize(
        "command",
        [
            "%EMULATOR_DOLPHIN% -b -e %ROM%",
            # RetroDECK's catalogue: the environment, then the emulator.
            "env QT_QPA_PLATFORM=xcb %EMULATOR_DOLPHIN% -b -e %ROM%",
            # ES-DE's own: a per-game prefix file's text, placed where the word stood.
            "%INJECT%=%BASENAME%.esprefix %EMULATOR_DOLPHIN% -b -e %ROM%",
            "%RUNINBACKGROUND% env A=1 B=2 %EMULATOR_DOLPHIN% -b -e %ROM%",
        ],
    )
    def test_what_only_sets_up_the_run_leaves_the_arguments(self, command):
        from atlas.installations import (
            _emulator_arguments,  # pyright: ignore[reportPrivateUsage] - the reading of the command is the unit under test
        )

        assert _emulator_arguments(command) == ("-b", "-e", "%ROM%")

    @pytest.mark.parametrize(
        "command",
        [
            # Something else runs first, with arguments of its own.
            "gamemoderun %EMULATOR_DOLPHIN% -b -e %ROM%",
            "env -i %EMULATOR_DOLPHIN% -b -e %ROM%",
            "env QT_QPA_PLATFORM=xcb nice %EMULATOR_DOLPHIN% -b -e %ROM%",
            # A name outside a shell variable's is not passed over: nothing is stated.
            "env NAMÉ=1 %EMULATOR_DOLPHIN% -b -e %ROM%",
            # The token is not a word of its own.
            '"%EMULATOR_DOLPHIN%" -b -e %ROM%',
            "/usr/bin/dolphin-emu -b -e %ROM%",
        ],
    )
    def test_anything_else_in_front_leaves_them_untold(self, command):
        from atlas.installations import (
            _emulator_arguments,  # pyright: ignore[reportPrivateUsage] - the reading of the command is the unit under test
        )

        assert _emulator_arguments(command) is None


class TestADerivedEmulatorList:
    """Issue #133: a catalogue-less arrangement's emulator list, from the cores' own .info."""

    CFG_PATH = f"{HOME}/.var/app/org.libretro.RetroArch/config/retroarch/retroarch.cfg"
    CORES_DIR = f"{HOME}/.var/app/org.libretro.RetroArch/config/retroarch/cores"
    CFG = (
        'savefile_directory = "~/saves"\n'
        f'libretro_directory = "{CORES_DIR}"\nlibretro_info_path = "{CORES_DIR}"\n'
        'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
    )
    MGBA_INFO = (
        'corename = "mGBA"\nsystemname = "Game Boy Advance"\ndatabase = "Nintendo - Game Boy Advance"\n'
        'firmware_count = "0"\n'
    )
    # A bare RetroArch names a system by the libretro database name its cores declare (#784 D10, D46).
    GBA = "Nintendo - Game Boy Advance"

    def _bare(self):
        machine = FixtureMachine(
            {
                self.CFG_PATH: self.CFG,
                f"{self.CORES_DIR}/mgba_libretro.info": self.MGBA_INFO,
            },
            cores={f"{self.CORES_DIR}/mgba_libretro.so": {"library_name": "mGBA"}},
            dirs=[f"{HOME}/saves"],
        )
        return atlas.BareRetroArchFlatpak(HOME, machine)

    def test_the_entries_are_the_cores_with_their_own_names(self):
        answer = self._bare().emulators_for(self.GBA)
        assert [(e.label, e.core_so, e.kind) for e in answer.entries] == [
            ("mGBA", "mgba_libretro.so", atlas.KIND_LIBRETRO)
        ]
        # No catalogue declares a command — empty is the honest statement.
        assert answer.entries[0].command == ""
        # And no layer declared a position, so there is none to state: a number
        # here would read as the shipped order of a catalogue that does not exist.
        assert answer.entries[0].declared_index is None
        codes = [c.code for c in answer.caveats]
        assert atlas.CAVEAT_EMULATOR_LIST_DERIVED in codes
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_UNAVAILABLE in codes

    def test_a_derived_entry_answers_the_save_question(self):
        # The client gain: the entry route works, because a derived entry is a
        # core and the core question has always been answerable here.
        entry = self._bare().emulators_for(self.GBA).entries[0]
        placement = placed(entry.savefile_location(content_path="/roms/gba/Game.gba"))
        assert placement.dir == f"{HOME}/saves"

    def test_the_systems_list_is_what_the_cores_file_under(self):
        answer = self._bare().systems()
        assert answer.systems == (("libretro", self.GBA),)
        assert atlas.CAVEAT_EMULATOR_LIST_DERIVED in [c.code for c in answer.caveats]

    def test_a_system_no_core_files_under_is_empty_and_derived(self):
        answer = self._bare().emulators_for("Nintendo - Nintendo 64")
        assert answer.entries == ()
        assert atlas.CAVEAT_EMULATOR_LIST_DERIVED in [c.code for c in answer.caveats]

    def test_a_label_no_derived_entry_carries_is_refused_beside_the_absence(self):
        # Issue #715: the launch command looks a label up among the derived
        # entries, so launchability refuses the same label the same way; the
        # verdict stays the catalogue absence's unknown either way.
        bare = self._bare()
        plain = bare.launchable(self.GBA, "/roms/gba/Game.gba")
        refused = bare.launchable(self.GBA, "/roms/gba/Game.gba", label="VBA-M")
        assert refused.verdict == plain.verdict == atlas.VERDICT_UNKNOWN
        unknown = atlas.Caveat(
            atlas.CAVEAT_LAUNCH_COMMAND_LABEL_UNKNOWN,
            f"no catalogue entry of system {self.GBA!r} (libretro) is labelled 'VBA-M'",
            {"source": "libretro", "key": self.GBA, "label": "VBA-M"},
        )
        assert [c for c in refused.caveats if c != unknown] == list(plain.caveats)
        assert unknown in refused.caveats
        assert unknown in bare.launch_command(self.GBA, "/roms/gba/Game.gba", label="VBA-M").caveats

    def test_a_label_a_derived_entry_carries_leaves_the_answer_as_it_was(self):
        bare = self._bare()
        assert bare.launchable(self.GBA, "/roms/gba/Game.gba", label="mGBA") == bare.launchable(
            self.GBA, "/roms/gba/Game.gba"
        )

    def test_the_catalogue_less_default_refuses_an_unknown_label_too(self):
        # Every handle overrides the default launchability answer today; it is
        # asked here directly, over the derived entries, so the refusal it
        # shares with the launch command's default is executed rather than
        # assumed.
        default = atlas.installations._CatalogueQueries._launchable_answer  # pyright: ignore[reportPrivateUsage]
        answer, _ = default(self._bare(), ("libretro", self.GBA), "/roms/gba/Game.gba", "VBA-M")
        assert answer.verdict == atlas.VERDICT_UNKNOWN
        assert answer.caveats[-1].code == atlas.CAVEAT_LAUNCH_COMMAND_LABEL_UNKNOWN
        answer, _ = default(self._bare(), ("libretro", self.GBA), "/roms/gba/Game.gba", "mGBA")
        assert atlas.CAVEAT_LAUNCH_COMMAND_LABEL_UNKNOWN not in [c.code for c in answer.caveats]

    def test_emudeck_derives_where_the_readable_layers_are_silent(self):
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: 'savesPath="$HOME/Emulation/saves"\n',
                STANDALONE_CFG: self.CFG,
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": (
                    '<?xml version="1.0"?><systemList></systemList>'
                ),
                f"{self.CORES_DIR}/mgba_libretro.info": self.MGBA_INFO,
            },
            cores={f"{self.CORES_DIR}/mgba_libretro.so": {"library_name": "mGBA"}},
        )
        answer = atlas.EmuDeck(HOME, machine).emulators_for("gba")
        assert [e.label for e in answer.entries] == ["mGBA"]
        codes = [c.code for c in answer.caveats]
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED in codes
        assert atlas.CAVEAT_EMULATOR_LIST_DERIVED in codes

    def _sealed_emudeck(self):
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: 'savesPath="$HOME/Emulation/saves"\n',
                STANDALONE_CFG: self.CFG,
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": (
                    '<?xml version="1.0"?><systemList></systemList>'
                ),
                f"{self.CORES_DIR}/mgba_libretro.info": self.MGBA_INFO,
            },
            cores={f"{self.CORES_DIR}/mgba_libretro.so": {"library_name": "mGBA"}},
        )
        return atlas.EmuDeck(HOME, machine)

    def test_a_sealed_emudeck_refuses_a_label_no_derived_entry_carries(self):
        # Issue #715: a system only the installed cores declare, while the
        # bundled layer is sealed, is answered by the launch command from the
        # derived entries — so launchability looks the label up there too.
        emudeck = self._sealed_emudeck()
        plain = emudeck.launchable("gba", "/roms/gba/Game.gba")
        refused = emudeck.launchable("gba", "/roms/gba/Game.gba", label="VBA-M")
        assert refused.verdict == plain.verdict == atlas.VERDICT_UNKNOWN
        unknown = atlas.Caveat(
            atlas.CAVEAT_LAUNCH_COMMAND_LABEL_UNKNOWN,
            "no catalogue entry of system 'gba' (esde) is labelled 'VBA-M'",
            {"source": "esde", "key": "gba", "label": "VBA-M"},
        )
        assert [c for c in refused.caveats if c != unknown] == list(plain.caveats)
        assert unknown in refused.caveats
        assert unknown in emudeck.launch_command("gba", "/roms/gba/Game.gba", label="VBA-M").caveats

    def test_a_sealed_emudeck_leaves_the_answer_as_it_was_for_a_derived_label(self):
        emudeck = self._sealed_emudeck()
        assert emudeck.launchable("gba", "/roms/gba/Game.gba", label="mGBA") == emudeck.launchable(
            "gba", "/roms/gba/Game.gba"
        )

    def test_emudecks_systems_list_joins_the_derived_ones_while_sealed(self):
        overlay = (
            '<?xml version="1.0"?><systemList><system><name>atarijaguar</name>'
            "<path>%ROMPATH%/atarijaguar</path><extension>.j64</extension>"
            '<command label="Virtual Jaguar">%EMULATOR_RETROARCH% -L '
            "%CORE_RETROARCH%/virtualjaguar_libretro.so %ROM%</command>"
            "</system></systemList>"
        )
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: 'savesPath="$HOME/Emulation/saves"\n',
                STANDALONE_CFG: self.CFG,
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": overlay,
                f"{self.CORES_DIR}/mgba_libretro.info": self.MGBA_INFO,
            },
            cores={f"{self.CORES_DIR}/mgba_libretro.so": {"library_name": "mGBA"}},
        )
        answer = atlas.EmuDeck(HOME, machine).systems()
        assert answer.systems == (("esde", "atarijaguar"), ("esde", "gba"))
        assert atlas.CAVEAT_EMULATOR_LIST_DERIVED in [c.code for c in answer.caveats]

    def test_emudeck_keeps_the_catalogue_where_the_overlay_declares(self):
        # A declared system stays the frontend's own answer — the derivation
        # never overrides a read.
        overlay = (
            '<?xml version="1.0"?><systemList><system><name>gba</name>'
            "<path>%ROMPATH%/gba</path><extension>.gba</extension>"
            '<command label="mGBA (Standalone)">%EMULATOR_MGBA% %ROM%</command>'
            "</system></systemList>"
        )
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: 'savesPath="$HOME/Emulation/saves"\n',
                STANDALONE_CFG: self.CFG,
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": overlay,
                f"{self.CORES_DIR}/mgba_libretro.info": self.MGBA_INFO,
            },
            cores={f"{self.CORES_DIR}/mgba_libretro.so": {"library_name": "mGBA"}},
        )
        answer = atlas.EmuDeck(HOME, machine).emulators_for("gba")
        assert [e.label for e in answer.entries] == ["mGBA (Standalone)"]
        assert atlas.CAVEAT_EMULATOR_LIST_DERIVED not in [c.code for c in answer.caveats]


class TestABlankDatabaseEntryNamesNoSystem:
    """A ``database`` entry of whitespace alone is no database name: the core's questions answer without it."""

    @pytest.mark.parametrize(
        ("database", "named"),
        [(" ", ()), ("Foo| ", (("libretro", "Foo"),))],
        ids=["blank-alone", "blank-beside-a-name"],
    )
    def test_every_question_about_the_core_answers(self, database, named):
        cores = TestADerivedEmulatorList.CORES_DIR
        info = (
            f'corename = "X"\nsystemname = "Unmapped Thing"\ndatabase = "{database}"\nfirmware_count = "1"\n'
            'firmware0_desc = "bios.bin"\nfirmware0_path = "bios.bin"\nfirmware0_opt = "false"\n'
        )
        machine = FixtureMachine(
            {TestADerivedEmulatorList.CFG_PATH: TestADerivedEmulatorList.CFG, f"{cores}/x_libretro.info": info},
            cores={f"{cores}/x_libretro.so": {"library_name": "X"}},
            dirs=[f"{HOME}/saves"],
        )
        install = atlas.BareRetroArchFlatpak(HOME, machine)
        assert install.systems().systems == named
        assert [core.core_so for core in install.firmware_for_core("x_libretro.so").cores] == ["x_libretro.so"]
        assert [core.core_so for core in install.firmware_inventory().cores] == ["x_libretro.so"]


class TestARevokedSaveRootIsStated:
    """Issue #103: an override can take filesystem access away, and the answer says so.

    Differential on purpose: the caveat fires exactly when visibility flips
    from the app's own metadata grants to the effective (override-merged)
    table — a root the metadata never granted is not *revoked*.
    """

    METADATA = "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/metadata"
    DEPLOY = "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files"
    USER_APP = f"{HOME}/.local/share/flatpak/overrides/net.retrodeck.retrodeck"
    CORE = f"{DEPLOY}/cores/mgba_libretro.so"
    ROM = "/run/media/mmcblk0p1/retrodeck/roms/gba/Game.gba"
    CFG = (
        'savefile_directory = "/run/media/mmcblk0p1/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n'
        'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
    )

    def _placement(self, override=None, metadata='[Context]\nfilesystems=host;\n'):
        files = {
            RETRODECK_JSON: RD_JSON,
            RETRODECK_CFG: self.CFG,
            self.METADATA: metadata,
            self.ROM: "",
        }
        if override is not None:
            files[self.USER_APP] = override
        machine = FixtureMachine(
            files,
            cores={self.CORE: {"library_name": "mGBA"}},
            dirs=["/run/media/mmcblk0p1/retrodeck/saves", self.DEPLOY],
        )
        rd = atlas.RetroDeck(HOME, machine)
        return placed(rd.savefile_location(content_path=self.ROM, core_so="mgba_libretro.so"))

    def _revoked(self, placement):
        return [c for c in placement.caveats if c.code == atlas.CAVEAT_SAVE_ROOT_REVOKED]

    def test_a_revoking_entry_over_the_save_root_is_stated(self):
        placement = self._placement(
            override="[Context]\nfilesystems=!/run/media/mmcblk0p1;\n"
        )
        stated = self._revoked(placement)
        assert [c.data for c in stated] == [
            {
                "path": "/run/media/mmcblk0p1/retrodeck/saves",
                "entry": "!/run/media/mmcblk0p1",
                "options_file": self.USER_APP,
            }
        ]
        # The answer stands — the config really names this directory.
        assert placement.dir == "/run/media/mmcblk0p1/retrodeck/saves"

    def test_a_more_specific_grant_restores_the_tree(self):
        # flatpak's application: the longest covering entry wins
        # (path_is_mapped, flatpak-exports.c:340-378) — a grant below the
        # revoked tree brings the save root back.
        placement = self._placement(
            override=(
                "[Context]\nfilesystems=!/run/media/mmcblk0p1;"
                "/run/media/mmcblk0p1/retrodeck;\n"
            )
        )
        assert self._revoked(placement) == []

    def test_a_dropped_special_grant_is_stated_with_its_entry(self):
        placement = self._placement(override="[Context]\nfilesystems=!host;\n")
        stated = self._revoked(placement)
        assert len(stated) == 1
        assert stated[0].data["entry"] == "!host"

    def test_a_root_the_metadata_never_granted_is_not_revoked(self):
        # Visibility did not flip: nothing was taken away, and "the app never
        # had access" is a statement nobody asked this question for.
        placement = self._placement(
            override="[Context]\nfilesystems=!/run/media/mmcblk0p1;\n",
            metadata="[Context]\nfilesystems=xdg-music;\n",
        )
        assert self._revoked(placement) == []

    def test_without_overrides_nothing_fires(self):
        assert self._revoked(self._placement()) == []

    def test_a_hide_colliding_with_hosts_own_export_is_powerless(self):
        # 'host' exports /run/media itself (flatpak-context.c:2884-2888), and
        # two entries on the SAME path collapse with the higher mode winning
        # (do_export_path, flatpak-exports.c:760-798) — so '!/run/media'
        # beside a host grant hides nothing, and neither does the answer
        # claim it would. Verified live before this test pinned it.
        placement = self._placement(override="[Context]\nfilesystems=!/run/media;\n")
        assert self._revoked(placement) == []

    def test_host_reset_drops_the_grant_base(self):
        # '!host-reset' clears everything merged so far and implies '!host'
        # (flatpak-context.c:1086-1090, :1046-1051); with no rebuilt grant
        # covering the root, the revocation stands.
        placement = self._placement(override="[Context]\nfilesystems=!host:reset;\n")
        assert len(self._revoked(placement)) == 1


class TestAHostRootLinkShowsItsTargetInTheSandbox:
    """#641 D4: under the ``host`` grant flatpak exposes each entry of the host's root by its link target.

    flatpak skips the names of ``dont_mount_in_root`` (flatpak-context.c:2765-2786,
    :2854-2866 @ 1.16.6) and exposes a link's target in its place
    (flatpak-exports.c:1013-1050), unless the target is one it refuses to
    export (:973-1011). The vectors hold the ostree ``/mnt -> var/mnt`` case;
    these hold the edges, through a save folder RetroArch tests in the sandbox.
    """

    METADATA = "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/metadata"
    DEPLOY = "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files"
    CORE = f"{DEPLOY}/cores/mgba_libretro.so"
    ROM = "/run/media/mmcblk0p1/retrodeck/roms/gba/Game.gba"

    def _placement(self, saves, *, symlinks=None, dirs=(), unlistable=()):
        machine = FixtureMachine(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    f'savefile_directory = "{saves}"\nlibretro_directory = "/app/cores"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                self.METADATA: "[Context]\nfilesystems=host;\n",
                self.ROM: "",
            },
            cores={self.CORE: {"library_name": "mGBA"}},
            dirs=[self.DEPLOY, *dirs],
            symlinks=symlinks or {},
            unlistable=list(unlistable),
        )
        rd = atlas.RetroDeck(HOME, machine)
        return placed(rd.savefile_location(content_path=self.ROM, core_so="mgba_libretro.so"))

    @staticmethod
    def _refused(placement):
        return [c.data["configured"] for c in placement.caveats if c.code == atlas.CAVEAT_INVALID_SAVE_DIRECTORY]

    def test_a_link_whose_target_lies_deeper_shows_the_way_to_it(self):
        # /srv -> var/lib/srv: the target is bound at its own path, and the
        # directories leading to it are created to hold it.
        placement = self._placement("/srv/saves", symlinks={"/srv": "var/lib/srv"}, dirs=["/var/lib/srv/saves"])
        assert self._refused(placement) == []
        assert placement.dir == "/srv/saves"

    def test_a_link_to_a_target_flatpak_refuses_shows_nothing(self):
        # /run/flatpak is flatpak's own (dont_export_in): the link's target is
        # not exported, so the host's /run stays unbound beneath it.
        placement = self._placement(
            "/srv/saves", symlinks={"/srv": "run/flatpak/srv"}, dirs=["/run/flatpak/srv/saves"]
        )
        assert self._refused(placement) == ["/srv/saves"]

    def test_a_link_flatpak_skips_by_name_shows_nothing(self):
        # /boot is in dont_mount_in_root: the loop never looks at it, so its
        # target is not exposed either.
        placement = self._placement(
            "/var/boot/saves", symlinks={"/boot": "var/boot"}, dirs=["/var/boot/saves"]
        )
        assert self._refused(placement) == ["/var/boot/saves"]

    def test_an_unlistable_root_leaves_the_unbound_roots_unestablished(self):
        # Which links the root holds cannot be read, so whether one reaches
        # /var/lib/saves cannot be told: not a miss, the note instead.
        placement = self._placement("/var/lib/saves", dirs=["/var/lib/saves"], unlistable=["/"])
        assert self._refused(placement) == []
        assert atlas.CAVEAT_SAVE_DIRECTORY_VISIBILITY_UNESTABLISHED in [c.code for c in placement.caveats]



class TestRetroDeckPaths:
    def test_roots_from_json(self):
        rd = _retrodeck({RETRODECK_JSON: RD_JSON})
        assert rd.root() == "/mnt/sd/retrodeck"
        assert rd.saves_root() == "/mnt/sd/retrodeck/saves"

    def test_fallback_roots_when_json_lacks_paths(self):
        rd = _retrodeck({RETRODECK_JSON: "{}"})
        assert rd.root() == f"{HOME}/retrodeck"
        assert rd.bios_dir() == f"{HOME}/retrodeck/bios"


class TestMarkerPathValuesMustBeStrings:
    """A marker with a non-string path is present and broken, not usable.

    ``retrodeck.json`` is editable and drives every read that follows. Handing
    a non-string on unchecked made ``health()`` raise ``AttributeError`` on the
    fixture seam and ``TypeError`` from ``os.stat`` on the real one — and
    ``os.stat(123)`` reads an *int* as a file descriptor, so it can even answer
    for something that is not a path at all.
    """

    FALLBACK_DIRS = [f"{HOME}/retrodeck", f"{HOME}/retrodeck/saves", f"{HOME}/retrodeck/bios", RD_DEFAULT_ROMS]

    def test_non_string_path_value_makes_the_marker_invalid(self):
        rd = _retrodeck(
            {RETRODECK_JSON: '{"paths": {"rd_home_path": 123}}', RETRODECK_CFG: ""}, dirs=self.FALLBACK_DIRS
        )
        assert rd.health().codes == (atlas.HEALTH_ISSUE_MARKER_INVALID,)

    def test_the_offending_key_is_named(self):
        rd = _retrodeck({RETRODECK_JSON: '{"paths": {"rd_home_path": "/mnt/sd/rd", "saves_path": {"a": 1}}}'})
        issue = rd.health().issues[0]
        assert issue.code == atlas.HEALTH_ISSUE_MARKER_INVALID
        assert issue.data["key"] == "paths.saves_path"

    def test_health_does_not_raise_and_roots_stay_strings(self):
        rd = _retrodeck({RETRODECK_JSON: '{"paths": {"rd_home_path": 123, "saves_path": {"a": 1}}}'})
        assert rd.health().codes[0] == atlas.HEALTH_ISSUE_MARKER_INVALID
        for value in (rd.root(), rd.saves_root(), rd.bios_dir()):
            assert isinstance(value, str)
        assert rd.root() == f"{HOME}/retrodeck"
        # roms_dir() is not in that list any more: it answers off ES-DE's
        # settings, which a broken marker says nothing about, and None is a
        # refusal it is allowed to give. Here nothing refuses — no settings
        # file means the frontend's own default applies.
        assert rd.roms_dir() == f"{HOME}/.var/app/net.retrodeck.retrodeck/config/ROMs"

    def test_a_paths_section_of_the_wrong_type_is_invalid_too(self):
        rd = _retrodeck({RETRODECK_JSON: '{"paths": ["/mnt/sd/retrodeck"]}'})
        issue = rd.health().issues[0]
        assert issue.code == atlas.HEALTH_ISSUE_MARKER_INVALID
        assert issue.data["key"] == "paths"

    def test_a_null_path_value_is_invalid(self):
        # JSON null is not "unset" here: RetroDECK writes the key or omits it.
        rd = _retrodeck(
            {RETRODECK_JSON: '{"paths": {"saves_path": null}}', RETRODECK_CFG: ""}, dirs=self.FALLBACK_DIRS
        )
        assert rd.health().codes == (atlas.HEALTH_ISSUE_MARKER_INVALID,)

    def test_a_marker_without_a_paths_section_is_not_invalid(self):
        rd = _retrodeck(
            {RETRODECK_JSON: '{"version": "0.10.9b"}', RETRODECK_CFG: ""},
            dirs=[f"{HOME}/retrodeck", f"{HOME}/retrodeck/bios", RD_DEFAULT_ROMS],
        )
        assert rd.health().codes == (atlas.HEALTH_ISSUE_SAVES_ROOT_MISSING,)

    def test_a_null_paths_section_is_invalid_not_absent(self):
        # Omitting the section and writing null in it are different states: the
        # second is a section no key can be read from, and null is not an object.
        rd = _retrodeck({RETRODECK_JSON: '{"paths": null}'}, dirs=self.FALLBACK_DIRS)
        issue = rd.health().issues[0]
        assert issue.code == atlas.HEALTH_ISSUE_MARKER_INVALID
        assert issue.data["key"] == "paths"

    def test_every_path_key_atlas_reads_is_checked(self):
        # Keeps the checked set honest against the read set: root(), saves_root()
        # and bios_dir() are the reads through _config_path, so those three are
        # validated. roms_path left the set when the ROM root moved to ES-DE's
        # own ROMDirectory — nothing reads it now, and the test below holds that
        # other half.
        for key in ("rd_home_path", "saves_path", "bios_path"):
            rd = _retrodeck(
                {RETRODECK_JSON: json.dumps({"paths": {key: 5}}), RETRODECK_CFG: ""}, dirs=self.FALLBACK_DIRS
            )
            assert rd.health().codes == (atlas.HEALTH_ISSUE_MARKER_INVALID,), key

    def test_a_key_atlas_does_not_read_is_none_of_its_business(self):
        # atlas reports on what it reads. A value under a key no read touches
        # says nothing about this installation, and calling the marker broken
        # over it would be a claim about who wrote the file — the day RetroDECK
        # nests something new under paths, a healthy install must stay healthy.
        rd = _retrodeck(
            {
                RETRODECK_JSON: (
                    '{"paths": {"rd_home_path": "/mnt/sd/retrodeck", '
                    '"saves_path": "/mnt/sd/retrodeck/saves", "videos_path": {"nested": 1}}}'
                ),
                RETRODECK_CFG: "",
            },
            dirs=["/mnt/sd/retrodeck/saves", RD_BIOS, RD_DEFAULT_ROMS],
        )
        assert rd.health() == atlas.Health()
        assert rd.root() == "/mnt/sd/retrodeck"

    def test_roms_path_is_now_such_a_key(self):
        # The scoping rule applied to the key that just left the read set: the
        # ROM root comes off ES-DE's ROMDirectory now, so a roms_path atlas
        # never opens cannot make this installation unhealthy.
        rd = _retrodeck(
            {
                RETRODECK_JSON: (
                    '{"paths": {"rd_home_path": "/mnt/sd/retrodeck", '
                    '"saves_path": "/mnt/sd/retrodeck/saves", "roms_path": 5}}'
                ),
                RETRODECK_CFG: "",
            },
            dirs=["/mnt/sd/retrodeck/saves", RD_BIOS, RD_DEFAULT_ROMS],
        )
        assert rd.health() == atlas.Health()

    def test_placement_carries_the_marker_issue_instead_of_crashing(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: '{"paths": {"saves_path": 7}}',
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/saves/.keep": "",
            },
            dirs=self.FALLBACK_DIRS,
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"))
        assert p.dir == "/mnt/sd/retrodeck/saves"
        # The finding rides in the placement under its own code, carrying the
        # key it is about — not wrapped in a category with the condition nested.
        issue = next(c for c in p.caveats if c.code == atlas.HEALTH_ISSUE_MARKER_INVALID)
        assert issue.data["key"] == "paths.saves_path"


class TestAMarkerThatIsGoneIsStatedNotDetected:
    """``marker-missing`` is the one health code no vector can reach.

    Detection triggers on the marker, so a machine without one has no
    installation to ask — or, for RetroDECK, one found by its deploy, whose
    missing marker is ``not-set-up`` instead. The code exists for the caller
    who kept a handle (or built one) across the marker being moved, renamed,
    or unmounted, and that is a direct-handle question by construction. Hence
    a test rather than a fixture machine: the corpus would have to state an
    installation that ``detect()`` cannot find.
    """

    def test_a_retrodeck_handle_whose_marker_is_gone_says_so(self):
        rd = _retrodeck({})
        assert rd.health().codes[0] == atlas.HEALTH_ISSUE_MARKER_MISSING

    def test_the_finding_names_the_marker_it_looked_for(self):
        issue = _retrodeck({}).health().issues[0]
        assert issue.data["path"] == RETRODECK_JSON

    def test_detection_finds_nothing_there(self):
        # The other half of the reason this is not a vector: the same machine
        # detects no installation at all, so no vector could ask it anything.
        assert atlas.detect(HOME, FixtureMachine({})) == []

    def test_a_bare_retroarch_handle_whose_cfg_is_gone_says_so(self):
        # The bare arrangements have no marker but their cfg, so "missing
        # marker" and "unreadable config" are two findings there, not one.
        bare = atlas.BareRetroArchNative(HOME, FixtureMachine({}))
        assert bare.health().codes == (atlas.HEALTH_ISSUE_MARKER_MISSING,)


RD_SYSTEM_DEPLOY = "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active"
RD_USER_DEPLOY = f"{HOME}/.local/share/flatpak/app/net.retrodeck.retrodeck/current/active"


class TestARetroDeckWithoutItsMarkerAnswersNothingElse:
    """Issue #579: a deployed RetroDECK without its marker is ``not-set-up``.

    RetroDECK writes ``retrodeck.json`` at the start of its first launch, and
    its first-run setup deletes it when left at the storage step, so a deploy
    without one has not been started for this home, or left that setup at the
    storage step. Detection finds it by the deploy; its health is the one
    finding, and every other question refuses with it — even where the deploy
    ships a catalogue that declares the system asked about, because what
    RetroDECK's setup writes decides the answers and setup has not run.
    """

    # The deploy's own catalogue declares gb, so an answer naming nothing is a
    # refusal rather than an empty read.
    FILES = {RD_BUNDLED_ESDE: GB_SYSTEM}
    FINDING_DATA = {"path": RETRODECK_JSON, "app_id": "net.retrodeck.retrodeck"}
    GB_SPEC_COMMAND = "retroarch -L /app/cores/gambatte_libretro.so %ROM%"

    def _handle(self, files=None, **kwargs):
        installs = atlas.detect(HOME, FixtureMachine(self.FILES if files is None else files, **kwargs))
        assert [i.kind for i in installs] == ["retrodeck"]
        rd = installs[0]
        assert isinstance(rd, atlas.RetroDeck)
        return rd

    def _assert_the_finding(self, caveats):
        assert [(c.code, dict(c.data)) for c in caveats] == [
            (atlas.HEALTH_ISSUE_NOT_SET_UP, self.FINDING_DATA)
        ]

    def _assert_refused(self, outcome):
        assert isinstance(outcome, atlas.Unresolved)
        assert outcome.code == atlas.UNRESOLVED_NOT_SET_UP
        assert dict(outcome.data) == self.FINDING_DATA

    def test_health_is_the_finding_alone(self):
        # No root-missing or saves-root-missing beside it: those roots are
        # paths setup has not created yet.
        self._assert_the_finding(self._handle().health().issues)

    def test_a_catalogue_the_frontend_would_refuse_adds_no_finding(self):
        # Neither health nor the system's firmware answer reads the deploy's
        # catalogue: a file ES-DE would refuse its whole load on is no finding
        # on an installation that is not set up.
        rd = self._handle({RD_BUNDLED_ESDE: "<systemList>"})
        self._assert_the_finding(rd.health().issues)
        self._assert_the_finding(rd.firmware_for_system("gb").caveats)

    def test_a_user_deploy_is_found_the_same_way(self):
        rd = self._handle({}, dirs=[RD_USER_DEPLOY])
        self._assert_the_finding(rd.health().issues)

    def test_the_root_is_retrodecks_shipped_default(self):
        rd = self._handle()
        assert (rd.root(), rd.saves_root(), rd.bios_dir()) == (
            f"{HOME}/retrodeck",
            f"{HOME}/retrodeck/saves",
            f"{HOME}/retrodeck/bios",
        )

    def test_the_catalogue_questions_refuse(self):
        rd = self._handle()
        systems = rd.systems()
        assert systems.systems == ()
        self._assert_the_finding(systems.caveats)
        catalogue = rd.emulators_for("gb")
        assert catalogue.entries == ()
        self._assert_the_finding(catalogue.caveats)
        rom = rd.rom_location("gb")
        assert (rom.dir, rom.extensions) == (None, ())
        self._assert_the_finding(rom.caveats)
        assert rd.roms_dir() is None
        launch = rd.launchable("gb", f"{HOME}/retrodeck/roms/gb/Game.gb")
        assert (launch.verdict, launch.entry, launch.accepted) == (atlas.VERDICT_UNKNOWN, None, ())
        self._assert_the_finding(launch.caveats)

    def test_the_platform_questions_read_no_catalogue(self):
        rd = self._handle()
        ids = rd.platform_ids("gb")
        assert ids.status == atlas.PLATFORM_STATUS_ABSENT
        self._assert_the_finding(ids.caveats)
        matches = rd.systems_for_platform("igdb", "33").matches
        assert {m.status for m in matches} == {atlas.PLATFORM_STATUS_ABSENT}

    def test_the_gamelist_is_not_read(self):
        gamelist = f"{HOME}/retrodeck/ES-DE/gamelists/gb/gamelist.xml"
        rd = self._handle(
            {
                **self.FILES,
                gamelist: "<alternativeEmulator><label>Gambatte</label></alternativeEmulator>\n<gameList/>\n",
            }
        )
        selections = rd.gamelist_selections("gb")
        assert (selections.system_label, dict(selections.per_game)) == (None, {})

    def test_a_gamelist_question_naming_no_single_system_refuses(self):
        # Its answer has no caveat list, so a system the pairs do not name is
        # refused with the reason rather than answered as "no gamelist".
        rd = self._handle()
        with pytest.raises(ValueError, match="names no single system.*share no system"):
            rd.gamelist_selections([("esde", "gb"), ("romm", "psx")])

    def test_the_placement_questions_refuse(self):
        rd = self._handle()
        content = f"{HOME}/retrodeck/roms/gb/Game.gb"
        core = "gambatte_libretro.so"
        self._assert_refused(rd.savefile_location(content_path=content, core_so=core))
        self._assert_refused(rd.savestate_location(content_path=content, core_so=core))
        self._assert_refused(rd.screenshot_location(content_path=content, core_so=core))
        self._assert_refused(rd.texture_pack_location(content_path=content, core_so=core))
        self._assert_refused(rd.mod_location(content_path=content, core_so=core))
        self._assert_refused(rd.soft_patch_candidates(content, core_so=core))

    def test_the_entry_routes_refuse(self):
        from atlas.esde import KIND_LIBRETRO, EmulatorSpec

        spec = EmulatorSpec(
            system="gb",
            label="Gambatte",
            kind=KIND_LIBRETRO,
            core_so="gambatte_libretro.so",
            command=self.GB_SPEC_COMMAND,
            provenance="es_systems.xml (bundled)",
        )
        rd = self._handle()
        content = f"{HOME}/retrodeck/roms/gb/Game.gb"
        self._assert_refused(rd.entry_savefile_location(spec, content_path=content))
        self._assert_refused(rd.entry_savestate_location(spec, content_path=content))
        self._assert_refused(rd.entry_texture_pack_location(spec, content_path=content))
        self._assert_refused(rd.entry_mod_location(spec, content_path=content))

    def test_the_firmware_questions_refuse(self):
        rd = self._handle()
        for answer in (
            rd.firmware_for_core("gambatte_libretro.so"),
            rd.firmware_for_system("gb"),
            rd.firmware_inventory(),
        ):
            assert (answer.root, answer.cores, answer.unclaimed) == (None, (), ())
            self._assert_the_finding(answer.caveats)

    def test_identification_keeps_the_packaged_identity_and_names_no_destination(self):
        identification = self._handle().identify_firmware(md5="a860e8c0b6d573d191e4ec7db1b1e4f6")
        assert identification.known_as == ("gba_bios.bin",)
        assert identification.requirements == ()
        self._assert_the_finding(identification.caveats)

    def test_a_marker_beside_the_deploy_changes_nothing(self):
        # Detected by the marker: the deploy adds no second handle and no finding.
        rd = self._handle(
            {**self.FILES, RETRODECK_JSON: RD_JSON, RETRODECK_CFG: "", "/mnt/sd/retrodeck/saves/.keep": ""},
            dirs=[RD_BIOS, RD_DEFAULT_ROMS],
        )
        assert rd.health() == atlas.Health()
        assert [e.label for e in rd.emulators_for("gb").entries] == ["Gambatte"]

    def test_the_handle_reads_the_marker_once_retrodeck_has_written_it(self):
        # The handle is live: detected by the deploy, it answers normally once
        # the first launch has written the marker.
        machine = FixtureMachine(
            {**self.FILES, RETRODECK_JSON: RD_JSON, RETRODECK_CFG: "", "/mnt/sd/retrodeck/saves/.keep": ""},
            dirs=[RD_BIOS, RD_DEFAULT_ROMS],
        )
        rd = atlas.RetroDeck(HOME, machine, detected_by_deploy=True)
        assert rd.health() == atlas.Health()
        assert rd.root() == "/mnt/sd/retrodeck"


class TestTheMarkerVersionIsAKeyAtlasReads:
    """The marker's version drives a comparison, so its type is checked too.

    Marker validation covers exactly the keys atlas reads, and the version is
    one: it is what the arrangement's verified pin is compared against. What a
    bad value must *not* do is take the snapshot down with it — the roots come
    from ``paths`` and are readable whatever stands under ``version``, so the
    defect costs the comparison and nothing else.
    """

    PATHS = {"rd_home_path": "/mnt/sd/retrodeck", "saves_path": "/mnt/sd/retrodeck/saves"}
    DIRS = ["/mnt/sd/retrodeck", "/mnt/sd/retrodeck/saves", RD_BIOS, RD_DEFAULT_ROMS]
    CFG = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
    )

    def _rd(self, marker: dict[str, object]):
        files = {RETRODECK_JSON: json.dumps({"paths": self.PATHS, **marker}), RETRODECK_CFG: self.CFG}
        return _retrodeck(files, dirs=self.DIRS)

    def test_a_non_string_version_is_a_stated_finding(self):
        issue = self._rd({"version": 11}).health().issues[0]
        assert issue.code == atlas.HEALTH_ISSUE_MARKER_INVALID
        assert issue.data["key"] == "version"

    def test_a_null_version_is_a_finding_too(self):
        # Absent and null are different states here for the same reason they
        # are under paths: null is a value somebody wrote, and it is not one.
        assert self._rd({"version": None}).health().codes == (atlas.HEALTH_ISSUE_MARKER_INVALID,)

    def test_the_roots_survive_it(self):
        rd = self._rd({"version": 11})
        assert rd.root() == "/mnt/sd/retrodeck"
        assert rd.saves_root() == "/mnt/sd/retrodeck/saves"

    def test_the_placement_states_the_finding_and_still_resolves(self):
        placement = placed(
            self._rd({"version": 11}).savefile_location(
                content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"
            )
        )
        assert placement.dir == "/mnt/sd/retrodeck/saves"
        assert atlas.HEALTH_ISSUE_MARKER_INVALID in [c.code for c in placement.caveats]

    def test_no_drift_is_claimed_from_a_version_that_is_not_one(self):
        # Nothing was compared, so nothing is stated — a value atlas refused to
        # read must not come back out as the version this machine runs.
        placement = placed(
            self._rd({"version": 11}).savefile_location(
                content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"
            )
        )
        assert atlas.CAVEAT_ARRANGEMENT_VERSION_DRIFTED not in [c.code for c in placement.caveats]

    def test_a_marker_that_names_no_version_is_healthy(self):
        assert self._rd({}).health() == atlas.Health()

    def test_an_empty_version_is_not_a_defect(self):
        # RetroDECK's shipped default config carries "version": "" and the
        # first run fills it in, so a machine can genuinely present it.
        assert self._rd({"version": ""}).health() == atlas.Health()


class TestRetroDeckSavefileLocation:
    def test_cfg_is_the_truth_not_json(self):
        # The cfg is what RetroArch reads; a user-edited cfg wins over retrodeck.json.
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/elsewhere/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                "/elsewhere/saves/.keep": "",
                "/mnt/sd/retrodeck/roms/gba/Game.zip": "",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"))
        assert p.dir == "/elsewhere/saves"

    def test_missing_cfg_uses_platform_default(self):
        # Platform defaults are initialized before config load
        # (platform_unix.c:2133-2134); upstream compile defaults sort by core.
        rd = _retrodeck(
            {RETRODECK_JSON: RD_JSON, "/mnt/sd/retrodeck/roms/gba/Game.zip": ""}
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"))
        assert p.dir == f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/saves/<library_name>"
        assert p.root_kind == atlas.ROOT_SAVEFILE_DIRECTORY
        assert p.needs == ("library_name",)

    def test_core_override_applied(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
                    'libretro_directory = "/app/cores"\n'
                ),
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'sort_savefiles_by_content_enable = "false"',
                "/mnt/sd/retrodeck/saves/.keep": "",
                "/mnt/sd/retrodeck/roms/psp/Game.iso": "",
            },
            cores={f"{RD_DEPLOY_CORES}/ppsspp_libretro.so": {"library_name": "PPSSPP"}},
        )
        p = placed(
            rd.savefile_location(
                content_path="/mnt/sd/retrodeck/roms/psp/Game.iso", core_so="ppsspp_libretro.so"
            )
        )
        assert p.dir == "/mnt/sd/retrodeck/saves"
        assert any("override wins" in s for s in p.sources)

    def test_library_name_from_binary_not_filename(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\n'
                    'sort_savefiles_enable = "true"\n'
                    'libretro_directory = "/app/cores"\n'
                ),
                "/mnt/sd/retrodeck/saves/.keep": "",
                "/mnt/sd/retrodeck/roms/gba/Game.zip": "",
            },
            cores={f"{RD_DEPLOY_CORES}/mgba_libretro.so": {"library_name": "mGBA"}},
        )
        p = placed(
            rd.savefile_location(
                content_path="/mnt/sd/retrodeck/roms/gba/Game.zip", core_so="mgba_libretro.so"
            )
        )
        assert p.dir == "/mnt/sd/retrodeck/saves/mGBA"

    def test_unqueryable_core_leaves_hole_and_caveat(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\n'
                    'sort_savefiles_enable = "true"\n'
                    'libretro_directory = "/app/cores"\n'
                ),
                "/mnt/sd/retrodeck/saves/.keep": "",
                "/mnt/sd/retrodeck/roms/apple2/game.dsk": "",
            },
            cores={f"{RD_DEPLOY_CORES}/applewin_libretro.so": None},
        )
        p = placed(
            rd.savefile_location(
                content_path="/mnt/sd/retrodeck/roms/apple2/game.dsk", core_so="applewin_libretro.so"
            )
        )
        assert p.dir == "/mnt/sd/retrodeck/saves/<library_name>"
        assert p.needs == ("library_name",)
        assert any(c.code == atlas.CAVEAT_CORE_UNQUERYABLE for c in p.caveats)

    def test_observed_file_set(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/roms/n64/Paper Mario (USA).zip": "",
                "/mnt/sd/retrodeck/saves/n64/Paper Mario (USA).srm": "sram",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/n64/Paper Mario (USA).zip"))
        assert p.file_set.state == "observed"
        assert p.file_set.files == ("Paper Mario (USA).srm",)

    def test_an_observation_no_declaration_covers_states_the_role_as_unknown(self):
        """Nothing declares this core's files, so the answer says exactly that.

        The file is real and its role is not known, and those are two different
        facts. Left ungrouped they read as one — a client filtering on ``role``
        would take the file for ordinary progress, which is the reading that
        cost a consumer a settings file. The grouping is what a walk over
        ``groups`` can rely on; the word is what the walk finds there.
        """
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/roms/n64/Paper Mario (USA).zip": "",
                "/mnt/sd/retrodeck/saves/n64/Paper Mario (USA).srm": "sram",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/n64/Paper Mario (USA).zip"))
        assert [(g.dir, g.files, g.granularity, g.role) for g in p.file_set.groups] == [
            (
                "/mnt/sd/retrodeck/saves/n64",
                ("Paper Mario (USA).srm",),
                atlas.GRANULARITY_PER_GAME_FILE,
                atlas.ROLE_UNKNOWN,
            )
        ]

    def test_several_files_no_declaration_covers_are_one_unknown_group(self):
        # The granularity is read off the names the observation matched: they
        # carry the content's own stem, so they are this game's files, and
        # there are several of them in a directory other games share.
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/roms/gb/Tetris (World).zip": "",
                "/mnt/sd/retrodeck/saves/Tetris (World).srm": "s",
                "/mnt/sd/retrodeck/saves/Tetris (World).rtc": "r",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gb/Tetris (World).zip"))
        assert [(g.files, g.granularity, g.role) for g in p.file_set.groups] == [
            (
                ("Tetris (World).rtc", "Tetris (World).srm"),
                atlas.GRANULARITY_PER_GAME_FILES,
                atlas.ROLE_UNKNOWN,
            )
        ]

    def test_no_files_is_unknown_not_guessed(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/saves/.keep": "",
                "/mnt/sd/retrodeck/roms/gba/Game.zip": "",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"))
        assert p.file_set.state == "unknown"
        assert p.file_set.files == ()

    def test_health_caveat_on_missing_root(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: '{"paths": {"rd_home_path": "/run/media/gone/retrodeck"}}',
            }
        )
        p = placed(rd.savefile_location())
        issue = next(c for c in p.caveats if c.code == atlas.HEALTH_ISSUE_ROOT_MISSING)
        assert issue.data["path"] == "/run/media/gone/retrodeck"

    def test_the_placement_carries_the_health_findings_unchanged(self):
        # Equality, deliberately not identity: handles are live, so health()
        # and savefile_location() each read their own snapshot and build their own
        # Caveat objects — `is` would be false by design, not by defect. What
        # equality pins is everything a re-wrap would disturb, message
        # included: the retired envelope carried a different code, a nested
        # data["issue"], and an "installation health: " prefix, so any of the
        # three coming back fails this.
        # The ROM root is there: its finding is health()'s own and rides no
        # answer, so a missing one would be the one finding not carried here.
        rd = _retrodeck(
            {RETRODECK_JSON: '{"paths": {"rd_home_path": "/run/media/gone/retrodeck"}}'},
            dirs=[RD_DEFAULT_ROMS],
        )
        findings = rd.health().issues
        assert [c for c in placed(rd.savefile_location()).caveats if c in findings] == list(findings)

    def test_a_finding_reaches_the_placement_with_its_own_message(self):
        # The prefix the envelope added is the cheapest tell that something
        # rebuilt the finding on the way.
        rd = _retrodeck({RETRODECK_JSON: '{"paths": {"rd_home_path": "/run/media/gone/retrodeck"}}'})
        finding = rd.health().issues[0]
        carried = next(c for c in placed(rd.savefile_location()).caveats if c.code == finding.code)
        assert carried.message == finding.message

    def test_observation_is_literal_for_glob_metacharacters(self):
        # '[USA]' in a ROM name must match itself, never act as a class (M2).
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/roms/gba/Game [USA].zip": "",
                "/mnt/sd/retrodeck/saves/Game [USA].srm": "s",
                "/mnt/sd/retrodeck/saves/Game U.srm": "decoy",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gba/Game [USA].zip"))
        assert p.file_set.files == ("Game [USA].srm",)

    def test_disk_index_companion_is_filtered(self):
        # <stem>.ldci is RetroArch's disk-control index, not save data
        # (disk_index_file.c:201-249, file_path_special.h:83).
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/roms/psx/Game.chd": "",
                "/mnt/sd/retrodeck/saves/Game.srm": "s",
                "/mnt/sd/retrodeck/saves/Game.ldci": "{}",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/psx/Game.chd"))
        assert p.file_set.files == ("Game.srm",)

    def test_observed_never_claims_completeness(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/roms/gba/Game.zip": "",
                "/mnt/sd/retrodeck/saves/Game.srm": "s",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"))
        assert p.file_set.state == "observed"
        assert p.file_set.complete is False

    def test_rom_stem_truncates_at_last_dot(self):
        # runloop.c:8710 — truncate at the last dot, but not a leading one.
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/roms/gb/Tetris (World) (Rev 1).zip": "",
                "/mnt/sd/retrodeck/saves/Tetris (World) (Rev 1).srm": "s",
                "/mnt/sd/retrodeck/saves/Tetris (World) (Rev 1).rtc": "r",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gb/Tetris (World) (Rev 1).zip"))
        assert p.file_set.files == ("Tetris (World) (Rev 1).rtc", "Tetris (World) (Rev 1).srm")


class TestArchiveContentResolves:
    """The consequences of the stem: the observed set and the per-game override."""

    ARCHIVE = "/mnt/sd/retrodeck/roms/gba/Pack.zip"
    ENTRY = f"{ARCHIVE}#Golden Sun (USA).gba"
    CFG = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
        'libretro_directory = "/app/cores"\n'
    )

    def _machine(self, extra=None):
        files = {
            RETRODECK_JSON: RD_JSON,
            RETRODECK_CFG: self.CFG,
            self.ARCHIVE: "",
            "/mnt/sd/retrodeck/saves/gba/Golden Sun (USA).srm": "sram",
            **(extra or {}),
        }
        return _retrodeck(files, cores={f"{RD_DEPLOY_CORES}/mgba_libretro.so": {"library_name": "mGBA"}})

    def test_the_entry_names_the_save(self):
        rd = self._machine()
        p = placed(rd.savefile_location(content_path=self.ENTRY, core_so="mgba_libretro.so"))
        assert p.dir == "/mnt/sd/retrodeck/saves/gba"
        assert p.file_set.files == ("Golden Sun (USA).srm",)

    def test_the_game_override_is_found_under_the_entry_name(self):
        rd = self._machine(
            {
                f"{RETRODECK_OVERRIDES}/mGBA/Golden Sun (USA).cfg": (
                    'sort_savefiles_by_content_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/saves/Golden Sun (USA).srm": "sram",
            }
        )
        p = placed(rd.savefile_location(content_path=self.ENTRY, core_so="mgba_libretro.so"))
        assert p.dir == "/mnt/sd/retrodeck/saves"

    def test_the_archive_itself_is_not_a_save(self):
        # In content-dir mode the archive lies where the save does and carries
        # the same stem when it is named after its entry.
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefiles_in_content_dir = "true"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/roms/gba/Golden Sun (USA).zip": "",
                "/mnt/sd/retrodeck/roms/gba/Golden Sun (USA).srm": "sram",
            }
        )
        p = placed(
            rd.savefile_location(
                content_path="/mnt/sd/retrodeck/roms/gba/Golden Sun (USA).zip#Golden Sun (USA).gba"
            )
        )
        assert p.file_set.files == ("Golden Sun (USA).srm",)


class TestContentDirObservation:
    """M10: an observation in the ROM's own directory says what it is."""

    CFG = (
        'savefiles_in_content_dir = "true"\n'
        'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
    )
    CUE = "/mnt/sd/retrodeck/roms/psx/Game.cue"

    def _machine(self):
        return _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: self.CFG,
                self.CUE: "FILE \"Game.bin\" BINARY\n",
                "/mnt/sd/retrodeck/roms/psx/Game.bin": "track",
                "/mnt/sd/retrodeck/roms/psx/Game.png": "cover",
                "/mnt/sd/retrodeck/roms/psx/Game.srm": "sram",
            }
        )

    def test_the_content_siblings_are_stated_not_hidden(self):
        p = placed(self._machine().savefile_location(content_path=self.CUE))
        assert p.file_set.state == "observed"
        assert p.file_set.files == ("Game.bin", "Game.png", "Game.srm")
        assert p.file_set.complete is False

    def test_the_observation_carries_the_caveat_that_says_so(self):
        p = placed(self._machine().savefile_location(content_path=self.CUE))
        caveat = next(c for c in p.caveats if c.code == atlas.CAVEAT_CONTENT_DIR_OBSERVATION)
        assert caveat.data == {"dir": "/mnt/sd/retrodeck/roms/psx"}

    def test_a_trailing_slash_still_filters_the_content_file(self):
        # The ROM is filtered by the name it has on disk, and that name has to
        # survive the trailing slash the rest of the math already normalizes
        # away — otherwise the content file reads as save data.
        with_slash = placed(self._machine().savefile_location(content_path=f"{self.CUE}/"))
        without = placed(self._machine().savefile_location(content_path=self.CUE))
        assert with_slash.file_set.files == without.file_set.files
        assert "Game.cue" not in with_slash.file_set.files

    def test_a_save_directory_of_its_own_carries_no_such_caveat(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                self.CUE: "",
                "/mnt/sd/retrodeck/saves/Game.srm": "sram",
            }
        )
        p = placed(rd.savefile_location(content_path=self.CUE))
        assert p.file_set.files == ("Game.srm",)
        assert not any(c.code == atlas.CAVEAT_CONTENT_DIR_OBSERVATION for c in p.caveats)


class TestUnnamedContentPath:
    """L11: a content path RetroArch derives no name from is refused, loudly."""

    CFG = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
    )

    def _machine(self):
        return _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: self.CFG,
                "/mnt/sd/retrodeck/roms/psx/Game/disc.bin": "",
                "/mnt/sd/retrodeck/saves/psx/.hidden": "not a save",
            }
        )

    def test_no_dotfile_is_reported_as_a_save(self):
        p = placed(self._machine().savefile_location(content_path="/mnt/sd/retrodeck/roms/psx/Game/"))
        assert p.file_set.state == "unknown"
        assert p.file_set.files == ()

    def test_the_refusal_is_stated(self):
        p = placed(self._machine().savefile_location(content_path="/mnt/sd/retrodeck/roms/psx/Game/"))
        caveat = next(c for c in p.caveats if c.code == atlas.CAVEAT_CONTENT_PATH_UNNAMED)
        assert caveat.data == {"content_path": "/mnt/sd/retrodeck/roms/psx/Game/"}

    def test_the_directory_is_still_answered(self):
        # The name is missing, not the layout: the sort component is the
        # directory of the last component (file_path.c:493-534).
        p = placed(self._machine().savefile_location(content_path="/mnt/sd/retrodeck/roms/psx/Game/"))
        assert p.dir == "/mnt/sd/retrodeck/saves/psx"

    def test_an_empty_content_path_is_answered_not_raised(self):
        # An empty string fills no coordinate at all, so every hole stays a
        # hole — and the answer says why it was not filled. Domain states never
        # raise, and a content-directory root would otherwise build an empty
        # dir (which SavefilePlacement refuses).
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefiles_in_content_dir = "true"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/saves/.keep": "",
            }
        )
        p = placed(rd.savefile_location(content_path=""))
        assert p.dir == "<content_dir>"
        assert p.needs == ("content_dir",)
        assert p.file_set.state == "unknown"
        assert any(c.code == atlas.CAVEAT_CONTENT_PATH_UNNAMED for c in p.caveats)


class TestConditionalPlacement:
    """H5: an absent sorted directory is a conditional result, not a fact."""

    CFG_SORT_CONTENT = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
    )

    def test_existing_sorted_dir_is_unconditional(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: self.CFG_SORT_CONTENT,
                "/mnt/sd/retrodeck/roms/gba/Game.zip": "",
                "/mnt/sd/retrodeck/saves/gba/Game.srm": "s",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"))
        assert p.fallback_dir is None
        assert not any(c.code == atlas.CAVEAT_SORTED_DIR_MISSING for c in p.caveats)

    def test_missing_sorted_dir_carries_structural_fallback(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: self.CFG_SORT_CONTENT,
                "/mnt/sd/retrodeck/roms/gba/Game.zip": "",
                "/mnt/sd/retrodeck/saves/.keep": "",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"))
        assert p.dir == "/mnt/sd/retrodeck/saves/gba"
        assert p.fallback_dir == "/mnt/sd/retrodeck/saves"
        assert any(c.code == atlas.CAVEAT_SORTED_DIR_MISSING for c in p.caveats)

    def test_file_blocking_sorted_dir_makes_fallback_the_answer(self):
        # A file where the sorted dir should be: mkdir MUST fail, so the
        # fallback is not conditional — it is the known outcome.
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: self.CFG_SORT_CONTENT,
                "/mnt/sd/retrodeck/roms/gba/Game.zip": "",
                "/mnt/sd/retrodeck/saves/gba": "i am a file, not a directory",
            }
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"))
        assert p.dir == "/mnt/sd/retrodeck/saves"
        assert p.fallback_dir is None
        assert any(c.code == atlas.CAVEAT_SORTED_DIR_UNCREATABLE for c in p.caveats)

    def test_content_dir_root_with_sorting_gets_fallback_too(self):
        # H6 established that sorting applies after content-root selection;
        # the conditional-creation rule applies there just the same.
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefiles_in_content_dir = "true"\n'
                    'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/roms/gba/Game.zip": "",
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        p = placed(rd.savefile_location(content_path="/mnt/sd/retrodeck/roms/gba/Game.zip"))
        assert p.dir == "/mnt/sd/retrodeck/roms/gba/gba"
        assert p.fallback_dir == "/mnt/sd/retrodeck/roms/gba"
        assert any(c.code == atlas.CAVEAT_SORTED_DIR_MISSING for c in p.caveats)


class TestLinkView:
    """M7: the emulator-side path and the physical path are both answers."""

    FLAT_CFG = (
        'savefile_directory = "/home/deck/links/saves"\n'
        'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
    )

    def test_symlinked_save_dir_reports_physical_dir(self):
        machine = FixtureMachine(
            {
                f"{HOME}/.config/retroarch/retroarch.cfg": self.FLAT_CFG,
                "/data/real-saves/Game.srm": "s",
                f"{HOME}/roms/gba/Game.zip": "",
            },
            symlinks={f"{HOME}/links/saves": "/data/real-saves"},
        )
        p = placed(atlas.BareRetroArchNative(HOME, machine).savefile_location(content_path=f"{HOME}/roms/gba/Game.zip"))
        assert p.dir == f"{HOME}/links/saves"
        assert p.physical_dir == "/data/real-saves"

    def test_dead_link_in_card_directory_is_stated(self):
        # The LRPS2 dir_prep case: the memcards link points into an unmounted
        # volume — the emulator-side path is dead and the answer says so.
        machine = FixtureMachine(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'system_directory = "/mnt/sd/retrodeck/bios"\n'
                    'libretro_directory = "/app/cores"\nsort_savefiles_enable = "false"\n'
                ),
                "/mnt/sd/retrodeck/roms/ps2/Game.iso": "",
                "/mnt/sd/retrodeck/saves/.keep": "",
            },
            symlinks={"/mnt/sd/retrodeck/bios/pcsx2/memcards": "/run/media/gone/saves/ps2/memcards"},
            cores={f"{RD_DEPLOY_CORES}/pcsx2_libretro.so": {"library_name": "LRPS2"}},
        )
        p = placed(
            atlas.RetroDeck(HOME, machine).savefile_location(
                content_path="/mnt/sd/retrodeck/roms/ps2/Game.iso", core_so="pcsx2_libretro.so"
            )
        )
        assert p.dir == "/mnt/sd/retrodeck/bios/pcsx2/memcards"
        assert p.physical_dir is None
        dead = [c for c in p.caveats if c.code == atlas.CAVEAT_DEAD_SYMLINK]
        assert dead
        assert dead[0].data["link"] == "/mnt/sd/retrodeck/bios/pcsx2/memcards"

    def test_rejected_save_root_through_dead_link_says_why(self):
        machine = FixtureMachine(
            {
                f"{HOME}/.config/retroarch/retroarch.cfg": self.FLAT_CFG,
                f"{HOME}/roms/gba/Game.zip": "",
            },
            symlinks={f"{HOME}/links/saves": "/run/media/gone/saves"},
        )
        p = placed(atlas.BareRetroArchNative(HOME, machine).savefile_location(content_path=f"{HOME}/roms/gba/Game.zip"))
        assert p.dir == f"{HOME}/.config/retroarch/saves"
        codes = [c.code for c in p.caveats]
        assert atlas.CAVEAT_INVALID_SAVE_DIRECTORY in codes
        assert atlas.CAVEAT_DEAD_SYMLINK in codes

    def test_rejected_save_root_through_a_symlink_loop_says_why(self):
        """A chain that never settles is stated, not half-followed.

        The kernel answers ELOOP for the whole resolution — there is no path it
        got partway to. A resolver that handed back where it stopped would name
        a directory nothing can open as the physical one, and say nothing about
        it: the caller would read an ordinary answer. It is its own code because
        a dead link points at a name somebody can create, while a loop is a
        cycle somebody has to break.
        """
        machine = FixtureMachine(
            {
                f"{HOME}/.config/retroarch/retroarch.cfg": self.FLAT_CFG,
                f"{HOME}/roms/gba/Game.zip": "",
            },
            symlinks={f"{HOME}/links/saves": "/data/a", "/data/a": "/data/b", "/data/b": "/data/a"},
        )
        p = placed(atlas.BareRetroArchNative(HOME, machine).savefile_location(content_path=f"{HOME}/roms/gba/Game.zip"))
        assert p.dir == f"{HOME}/.config/retroarch/saves"
        looping = [c for c in p.caveats if c.code == atlas.CAVEAT_SYMLINK_LOOP]
        assert looping
        assert looping[0].data["link"] == f"{HOME}/links/saves"
        assert atlas.CAVEAT_DEAD_SYMLINK not in [c.code for c in p.caveats]

    @pytest.mark.parametrize("length, settles", [(SYMLINK_HOPS, True), (SYMLINK_HOPS + 1, False)])
    def test_the_link_view_gives_up_on_the_hop_the_kernel_does(self, length, settles):
        """The resolver behind ``physical_dir`` stops where the seam's does.

        A chain of exactly ``SYMLINK_HOPS`` links resolves on a real filesystem
        and one link more answers ELOOP, so this reads the same constant the
        seam does rather than a second copy of the number — a chain that
        resolved in the seam and not here would report *no physical directory*
        for a place the emulator writes to perfectly well.
        """
        chain = {f"{HOME}/links/saves": "/c/l1", f"/c/l{length - 1}": "/data/real-saves"}
        chain.update({f"/c/l{i}": f"/c/l{i + 1}" for i in range(1, length - 1)})
        machine = FixtureMachine(
            {
                f"{HOME}/.config/retroarch/retroarch.cfg": self.FLAT_CFG,
                "/data/real-saves/Game.srm": "s",
                f"{HOME}/roms/gba/Game.zip": "",
            },
            symlinks=chain,
        )
        p = placed(atlas.BareRetroArchNative(HOME, machine).savefile_location(content_path=f"{HOME}/roms/gba/Game.zip"))
        assert (p.physical_dir == "/data/real-saves") is settles
        assert (atlas.CAVEAT_SYMLINK_LOOP in [c.code for c in p.caveats]) is not settles


class TestSystemDirectoryRoot:
    """M6: a card rooted in the system directory answers the root the core is handed.

    ``RETRO_ENVIRONMENT_GET_SYSTEM_DIRECTORY`` (runloop.c:1958-1999) is not a
    read of ``system_directory``: the flag, and an emptied key, send the core to
    the content's own directory, and an absent key resolves to RetroArch's
    platform default. None of those is a hole — ``needs`` only ever carries what
    the caller fills from the content.
    """

    CONTENT = "/mnt/sd/retrodeck/roms/dreamcast/Game (Europe).gdi"
    SYSTEM_DIR_CFG = 'system_directory = "/mnt/sd/retrodeck/bios"\n'
    BASE_CFG = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
        'global_core_options = "true"\nlibretro_directory = "/app/cores"\n'
    )
    VMU = "vmu_save_A1.bin"

    def _flycast(self, cfg, files=None, **kwargs):
        return _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: self.BASE_CFG + cfg,
                f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/retroarch-core-options.cfg": (
                    'reicast_per_content_vmus = "disabled"\n'
                ),
                self.CONTENT: "",
                "/mnt/sd/retrodeck/saves/.keep": "",
                **(files or {}),
            },
            cores={f"{RD_DEPLOY_CORES}/flycast_libretro.so": {"library_name": "Flycast"}},
            **kwargs,
        )

    def _placement(self, cfg, files=None, content: str | None = CONTENT, **kwargs):
        return placed(
            self._flycast(cfg, files, **kwargs).savefile_location(
                content_path=content, core_so="flycast_libretro.so"
            )
        )

    def test_the_configured_directory_is_the_root_when_nothing_moves_it(self):
        p = self._placement(self.SYSTEM_DIR_CFG, {f"/mnt/sd/retrodeck/bios/dc/{self.VMU}": "v"})
        assert p.dir == "/mnt/sd/retrodeck/bios/dc"
        assert p.root_kind == atlas.ROOT_SYSTEM_DIRECTORY
        assert p.file_set.files == (self.VMU,)

    def test_system_files_in_the_content_dir_move_the_root_to_the_content(self):
        p = self._placement(
            self.SYSTEM_DIR_CFG + 'systemfiles_in_content_dir = "true"\n',
            {f"/mnt/sd/retrodeck/roms/dreamcast/dc/{self.VMU}": "v"},
        )
        assert p.dir == "/mnt/sd/retrodeck/roms/dreamcast/dc"
        assert p.root_kind == atlas.ROOT_CONTENT_DIRECTORY
        assert p.file_set.state == "observed"

    def test_without_content_the_content_root_is_a_hole_the_caller_can_fill(self):
        p = self._placement(
            self.SYSTEM_DIR_CFG + 'systemfiles_in_content_dir = "true"\n', content=None
        )
        assert p.dir == "<content_dir>/dc"
        assert p.needs == ("content_dir",)
        assert p.file_set.state == "declared"

    def test_an_override_can_set_the_flag_too(self):
        # The flag is read through the merged config like every other key —
        # not from the global cfg alone.
        p = self._placement(
            self.SYSTEM_DIR_CFG,
            {
                f"{RETRODECK_OVERRIDES}/Flycast/Flycast.cfg": 'systemfiles_in_content_dir = "true"\n',
                f"/mnt/sd/retrodeck/roms/dreamcast/dc/{self.VMU}": "v",
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/roms/dreamcast/dc"

    def test_a_blank_system_directory_hands_the_core_the_content_dir(self):
        # config_get_path copies an empty value through (config_file.c:1202-1216)
        # because system_directory passes handle_setting=true — the opposite of
        # savefile_directory, where blank keeps the standing root.
        p = self._placement(
            'system_directory = ""\n', {f"/mnt/sd/retrodeck/roms/dreamcast/dc/{self.VMU}": "v"}
        )
        assert p.dir == "/mnt/sd/retrodeck/roms/dreamcast/dc"
        assert p.root_kind == atlas.ROOT_CONTENT_DIRECTORY

    def test_a_cleared_key_without_content_leaves_the_content_hole_too(self):
        # Upstream's own no-content fallback (runloop.c:1986-1987) hands back the
        # empty value — nothing a save can be placed in. The template is.
        p = self._placement('system_directory = ""\n', content=None)
        assert p.dir == "<content_dir>/dc"
        assert p.needs == ("content_dir",)

    def test_the_literal_default_clears_it_the_same_way(self):
        p = self._placement(
            'system_directory = "default"\n', {f"/mnt/sd/retrodeck/roms/dreamcast/dc/{self.VMU}": "v"}
        )
        assert p.dir == "/mnt/sd/retrodeck/roms/dreamcast/dc"

    def test_an_unset_key_resolves_to_the_platform_default(self):
        # config_set_defaults put 'system' under the config tree there before
        # any cfg was read (configuration.c:5746-5749, platform_unix.c:2142-2143).
        config_tree = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch"
        p = self._placement("", {f"{config_tree}/system/dc/{self.VMU}": "v"})
        assert p.dir == f"{config_tree}/system/dc"
        assert p.root_kind == atlas.ROOT_SYSTEM_DIRECTORY
        assert p.file_set.state == "observed"
        assert p.needs == ()
        # Nothing to refuse: an absent key resolves, so neither route states a
        # refusal for it — the cleared key is the one that still does.
        assert atlas.CAVEAT_SYSTEM_DIRECTORY_CLEARED not in [c.code for c in p.caveats]

    def test_a_dropped_system_directory_line_is_stated(self):
        # The line sets nothing, so the platform default stands — silently,
        # unless the answer says the file tried to say otherwise.
        p = self._placement('system_directory "/mnt/sd/retrodeck/bios"\n')
        dropped = next(c for c in p.caveats if c.code == atlas.CAVEAT_CFG_LINE_DROPPED)
        assert dropped.data["key"] == "system_directory"
        assert p.dir.endswith("/config/retroarch/system/dc")

    def test_a_rejected_flag_value_is_stated_and_changes_nothing(self):
        p = self._placement(
            self.SYSTEM_DIR_CFG + 'systemfiles_in_content_dir = "yes"\n',
            {f"/mnt/sd/retrodeck/bios/dc/{self.VMU}": "v"},
        )
        assert p.dir == "/mnt/sd/retrodeck/bios/dc"
        rejected = next(c for c in p.caveats if c.code == atlas.CAVEAT_CFG_VALUE_REJECTED)
        assert rejected.data["key"] == "systemfiles_in_content_dir"

    def test_a_sandbox_only_directory_is_stated_as_configured_and_not_observed(self):
        # The emulator writes there; atlas cannot look. Naming the spelling the
        # emulator uses is the answer — a hole would ask the caller for a value
        # no caller has.
        p = self._placement('system_directory = "/var/db/bios"\n')
        assert p.dir == "/var/db/bios/dc"
        assert p.needs == ()
        assert p.file_set.state == "declared"
        caveat = next(c for c in p.caveats if c.code == atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED)
        assert caveat.data == {"key": "system_directory", "path": "/var/db/bios"}

    def test_an_application_relative_directory_is_stated_unexpanded(self):
        p = self._placement('system_directory = ":/system"\n')
        assert p.dir == ":/system/dc"
        assert p.needs == ()
        assert any(c.code == atlas.CAVEAT_APP_RELATIVE_PATH_UNEXPANDED for c in p.caveats)

    def test_the_cross_root_parts_follow_the_resolved_system_root(self):
        # 'VMU A1' moves port A1 to the save directory and leaves the rest on
        # the shared card — which the flag has just moved to the content's own
        # directory. The caveat names the directory as this machine resolves
        # it; a consumer following the cfg key back would look where this core
        # no longer writes.
        def spanning(flag):
            rd = self._flycast(
                self.SYSTEM_DIR_CFG + flag,
                {
                    f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/"
                    "retroarch-core-options.cfg": 'reicast_per_content_vmus = "VMU A1"\n'
                },
            )
            p = placed(rd.savefile_location(content_path=self.CONTENT, core_so="flycast_libretro.so"))
            return next(c for c in p.caveats if c.code == atlas.CAVEAT_FILE_SET_SPANS_ROOTS)

        assert spanning("").data["dir"] == "/mnt/sd/retrodeck/bios/dc"
        content_dir = spanning('systemfiles_in_content_dir = "true"\n').data["dir"]
        assert content_dir == self.CONTENT.rsplit("/", 1)[0] + "/dc"

    def test_no_configured_directory_is_ever_a_hole(self):
        for cfg in ("", 'system_directory = ""\n', 'system_directory = "/var/db/bios"\n'):
            p = self._placement(cfg)
            assert "system_directory" not in p.needs, cfg


class TestScreenshotLocation:
    """The screenshot family's own two rules the vectors do not carry."""

    CFG = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n'
    )
    ROM = "/mnt/sd/retrodeck/roms/n64/Game (Europe).z64"

    def _handle(self, cfg_extra, dirs=()):
        machine = FixtureMachine(
            {
                f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retrodeck/retrodeck.json": (
                    '{"paths": {"rd_home_path": "/mnt/sd/retrodeck", '
                    '"saves_path": "/mnt/sd/retrodeck/saves"}}'
                ),
                f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/retroarch.cfg": (
                    self.CFG + cfg_extra
                ),
                self.ROM: "",
            },
            dirs=["/mnt/sd/retrodeck/saves", *dirs],
        )
        return atlas.RetroDeck(HOME, machine)

    def test_the_in_content_flag_outranks_a_configured_directory(self):
        p = self._handle(
            'screenshot_directory = "/mnt/sd/retrodeck/screenshots"\n'
            'screenshots_in_content_dir = "true"\n',
            dirs=("/mnt/sd/retrodeck/screenshots",),
        ).screenshot_location(content_path=self.ROM)
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == "content_directory"
        assert p.dir == "/mnt/sd/retrodeck/roms/n64"

    def test_the_default_literal_counts_as_unset(self):
        p = self._handle('screenshot_directory = "default"\n').screenshot_location(
            content_path=self.ROM
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == "content_directory"
        assert not any(
            c.code == atlas.CAVEAT_INVALID_SCREENSHOT_DIRECTORY for c in p.caveats
        )

    def test_sorting_without_content_keeps_the_hole(self):
        p = self._handle(
            'screenshot_directory = "/mnt/sd/retrodeck/screenshots"\n'
            'sort_screenshots_by_content_enable = "true"\n',
            dirs=("/mnt/sd/retrodeck/screenshots",),
        ).screenshot_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/retrodeck/screenshots/<content_dir_name>"
        assert p.needs == ("content_dir_name",)


DOLPHIN_INI_PATH = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/dolphin-emu/Dolphin.ini"
DOLPHIN_ESDE = (
    "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/retrodeck/"
    "components/es-de/share/es-de/resources/systems/linux/es_systems.xml"
)
DOLPHIN_SYSTEMS = (
    '<?xml version="1.0"?><systemList>'
    "<system><name>gc</name><path>%ROMPATH%/gc</path><extension>.rvz</extension>"
    '<command label="Dolphin (Standalone)">%EMULATOR_DOLPHIN% -b -e %ROM%</command></system>'
    "<system><name>wii</name><path>%ROMPATH%/wii</path><extension>.rvz</extension>"
    '<command label="Dolphin (Standalone)">%EMULATOR_DOLPHIN% -b -e %ROM%</command></system>'
    "</systemList>"
)
DOLPHIN_GC_USER = f"{HOME}/.var/app/net.retrodeck.retrodeck/data/dolphin-emu/GC"


class TestDolphinStandaloneSaves:
    """The corners of the Dolphin card the vector family does not carry."""

    BASE = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n',
        DOLPHIN_ESDE: DOLPHIN_SYSTEMS,
    }

    def _answer(self, ini, system="gc"):
        files = dict(self.BASE)
        if ini is not None:
            files[DOLPHIN_INI_PATH] = ini
        rd = _retrodeck(files, dirs=["/mnt/sd/retrodeck/saves"])
        entry = rd.emulators_for(system).entries[0]
        return entry.savefile_location()

    def test_a_missing_ini_answers_from_the_registered_defaults(self):
        # SlotA defaults to the GCI folder and SlotB to nothing
        # (MainSettings.cpp:133-136) — a fresh Dolphin answers, it does not refuse.
        p = self._answer(None)
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == atlas.ROOT_EMULATOR_DIRECTORY
        assert p.needs == (atlas.HOLE_REGION, atlas.HOLE_SAVE_ID)
        assert p.granularity is not None
        assert p.granularity.mode == "folder+none"

    def test_no_card_in_either_slot_keeps_no_save(self):
        p = self._answer("[Core]\nSlotA = 255\nSlotB = 255\n")
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.files == ()
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_WRITES_DISCARDED]
        assert stated
        assert stated[0].data["mode"] == "none+none"

    def test_an_uninterpreted_slot_device_is_refused_not_guessed(self):
        # Nothing else keeps a save, so the device the card cannot read is
        # all the answer would rest on: it refuses rather than say nothing is kept.
        p = self._answer("[Core]\nSlotA = 7\nSlotB = 255\n")
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_SLOT_DEVICE_UNINTERPRETED
        assert p.data == {
            "token": "DOLPHIN",
            "slot": "A",
            "value": "7",
            "config": DOLPHIN_INI_PATH,
        }

    @pytest.mark.parametrize(
        ("configured", "stem"),
        [
            ("/gba/Game.gba", "/gba/Game"),
            ("/gba/Game.v1.gba", "/gba/Game.v1"),
            # A dot in a directory name is not an extension.
            ("/gba.d/Game", "/gba.d/Game"),
            # The last '.' sits right after the last '/': the filename is
            # empty and the directory is what stays — not os.path.splitext's
            # reading, which keeps a leading-dot name whole.
            ("/gba/.gba", "/gba/"),
            ("Game.gba", "Game"),
            ("", ""),
        ],
    )
    def test_a_cartridge_path_is_cut_the_way_splitpath_cuts_it(self, configured, stem):
        from atlas.installations import (
            _dolphin_split_path_stem,  # pyright: ignore[reportPrivateUsage] - the port of SplitPath is the unit under test
        )

        assert _dolphin_split_path_stem(configured) == stem

    def test_a_cartridge_save_that_is_a_directory_keeps_nothing(self):
        # The write-back opens the .sav "wb", which a directory refuses, so
        # nothing is ever written there.
        files = dict(self.BASE)
        files[DOLPHIN_INI_PATH] = "[Core]\nSlotA = 9\nSlotB = 255\nAgpCartAPath = /mnt/gba/Game.gba\n"
        rd = _retrodeck(files, dirs=["/mnt/sd/retrodeck/saves", "/mnt/gba/Game.sav"])
        p = rd.emulators_for("gc").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.granularity is not None
        assert p.granularity.value == atlas.GRANULARITY_NONE
        assert atlas.CAVEAT_SAVE_WRITES_DISCARDED in [c.code for c in p.caveats]

    def test_every_build_a_card_cites_states_whether_it_writes_an_unset_cartridge(self):
        # Whether an unset cartridge key still writes a .sav is the build's,
        # and the reading raises for a build with no row, so every build a
        # Dolphin-family card cites — its own and each installation's — has one.
        from atlas.installations import (
            _DOLPHIN_AGP_WRITES_UNSET_CARTRIDGE,  # pyright: ignore[reportPrivateUsage] - the pairing is the unit under test
        )
        from atlas.standalone_saves import lookup_standalone_save_card

        builds: set[str] = set()
        for token in ("DOLPHIN", "PRIMEHACK"):
            card = lookup_standalone_save_card(token)
            assert card is not None
            builds.add(card.cite("build", flatpak=None))
            builds.update(card.cite("build", flatpak=app) for app in card.citation_installations)
        assert builds - set(_DOLPHIN_AGP_WRITES_UNSET_CARTRIDGE) == set()

    def test_a_build_the_cartridge_table_does_not_state_fails_loudly(self):
        from atlas.installations import (
            _dolphin_agp_writes_unset_cartridge,  # pyright: ignore[reportPrivateUsage] - the drift guard is the unit under test
        )

        with pytest.raises(ValueError, match="shipped out of step"):
            _dolphin_agp_writes_unset_cartridge(lambda slot: "dolphin 0000")

    def test_a_configured_card_path_is_a_region_template(self):
        # The emulator replaces the region code in a configured filename
        # (GetMemcardPath, MainSettings.cpp:777-819) — so does the answer.
        p = self._answer(
            "[Core]\nSlotA = 1\nSlotB = 255\nMemcardAPath = /mnt/sd/cards/mine.USA.raw\n"
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.files == ("mine.USA.raw", "mine.EUR.raw", "mine.JAP.raw")
        assert p.file_set.groups[0].dir == "/mnt/sd/cards"

    def test_a_readings_sentence_quotes_the_files_own_spelling(self):
        # The matched value is already the emulator's (#295); the sentence
        # quotes the key as the file writes it, the canonical key beside it —
        # the same convention as the DuckStation/PCSX2 readings and the
        # NANDRootPath site.
        p = self._answer(
            "[core]\nslota = 1\nslotb = 255\nmemcardapath = /mnt/sd/cards/mine.USA.raw\n"
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.granularity is not None
        by_key = {r.key: r for r in p.granularity.readings}
        assert by_key["SlotA"].provenance == 'Dolphin.ini: [Core] slota = "1"'
        assert by_key["MemcardAPath"].provenance == (
            'Dolphin.ini: [Core] memcardapath = "/mnt/sd/cards/mine.USA.raw"'
        )

    def test_a_second_slot_adds_its_own_groups(self):
        p = self._answer("[Core]\nSlotA = 8\nSlotB = 1\n")
        assert not isinstance(p, atlas.Unresolved)
        assert p.granularity is not None
        assert p.granularity.mode == "folder+card"
        dirs = {g.dir for g in p.file_set.groups if g.files is not None}
        assert dirs == {DOLPHIN_GC_USER}
        assert len([g for g in p.file_set.groups if g.files is None]) == 3

    # #615: a GCI folder's files are one game's by the game code in their
    # header, so an answer holding a folder holds that code as a hole and
    # states, per folder directory, the rule a caller fills it by.
    def _members(self, p) -> list[atlas.Caveat]:
        return [c for c in p.caveats if c.code == atlas.CAVEAT_FILE_MEMBERSHIP_BY_HEADER]

    def test_a_gci_folder_holds_the_game_code_as_a_hole(self):
        p = self._answer("[Core]\nSlotA = 8\nSlotB = 255\n")
        assert not isinstance(p, atlas.Unresolved)
        assert p.needs == (atlas.HOLE_REGION, atlas.HOLE_SAVE_ID)
        members = self._members(p)
        assert [c.data["dir"] for c in members] == [g.dir for g in p.file_set.groups]
        assert {key: value for key, value in members[0].data.items() if key != "dir"} == {
            "token": "DOLPHIN",
            "pattern": "*.gci",
            "offset": "0",
            "length": "4",
            "save_id": (
                "the disc's game code: the first four characters of its game id, as the disc "
                "header states it"
            ),
            "save_id_spelling": atlas.SAVE_ID_SPELLING_GAME_CODE,
            "limits": (
                atlas.MEMBERSHIP_LIMIT_OTHER_GAMES_LOADED,
                atlas.MEMBERSHIP_LIMIT_MAKER_CODE_NOT_COMPARED,
            ),
            "citation": (
                "GCMemcardDirectory.cpp:192, FileSearch.h:32-36, FileSearch.cpp:34-55, "
                "GCMemcardDirectory.cpp:209, GCMemcard.h:245-246, EXI_DeviceMemoryCard.cpp:173-181 "
                "at dolphin 2609"
            ),
        }

    def test_the_hole_names_no_directory(self):
        # The folder stays the region's: the code picks files inside it, it
        # is never a path segment.
        p = self._answer("[Core]\nSlotA = 8\nSlotB = 255\n")
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == f"{DOLPHIN_GC_USER}/<region>/Card A"
        assert all("<save_id>" not in g.dir for g in p.file_set.groups)
        assert all(g.files is None for g in p.file_set.groups)

    def test_the_names_stay_unstated_beside_the_rule(self):
        p = self._answer("[Core]\nSlotA = 8\nSlotB = 255\n")
        assert not isinstance(p, atlas.Unresolved)
        unnamed = [c for c in p.caveats if c.code == atlas.CAVEAT_FILE_NAMES_UNESTABLISHED]
        assert [c.data["dir"] for c in unnamed] == [c.data["dir"] for c in self._members(p)]
        assert all("save_id" not in c.data for c in unnamed)

    def test_a_raw_card_holds_no_game_code(self):
        p = self._answer("[Core]\nSlotA = 1\nSlotB = 255\n")
        assert not isinstance(p, atlas.Unresolved)
        assert p.needs == ()
        assert self._members(p) == []

    def test_a_folder_beside_a_card_holds_the_hole_for_its_own_directories(self):
        p = self._answer("[Core]\nSlotA = 1\nSlotB = 8\n")
        assert not isinstance(p, atlas.Unresolved)
        assert p.needs == (atlas.HOLE_REGION, atlas.HOLE_SAVE_ID)
        folders = [g.dir for g in p.file_set.groups if g.files is None]
        assert len(folders) == 3
        assert all(d.endswith("/Card B") for d in folders)
        assert [c.data["dir"] for c in self._members(p)] == folders

    def test_a_folder_this_host_cannot_locate_holds_no_game_code(self):
        # No directory to list, so no rule to state and nothing to fill.
        p = self._answer("[Core]\nSlotA = 8\nSlotB = 255\nGCIFolderAPath = /var/db/cards/Card A\n")
        assert not isinstance(p, atlas.Unresolved)
        assert atlas.HOLE_SAVE_ID not in p.needs
        assert self._members(p) == []

    def _flip(self, ini):
        # The one alternative the card offers, as the pair a client reads:
        # the mode it names and the groupings that mode has.
        p = self._answer(ini)
        assert not isinstance(p, atlas.Unresolved)
        assert p.granularity is not None
        assert len(p.granularity.alternatives) == 1
        offered = p.granularity.alternatives[0]
        return offered.mode, offered.values

    # #518: the mode an alternative names is both slots, so its values is both
    # slots' groupings with the flipped slot's first. A literal for slot A
    # alone understated card+folder the way a single value understated a mixed
    # mode before #128, and slot B's share is read off the groups slot B
    # already carries rather than off its mode name.
    def test_the_folder_flip_beside_a_folder_states_one_grouping(self):
        assert self._flip("[Core]\nSlotA = 1\nSlotB = 8\n") == (
            "folder+folder",
            ("per-game-files",),
        )

    def test_the_card_flip_beside_a_folder_states_both_groupings(self):
        assert self._flip("[Core]\nSlotA = 8\nSlotB = 8\n") == (
            "card+folder",
            ("shared-file", "per-game-files"),
        )

    def test_the_folder_flip_beside_a_card_names_the_flipped_slot_first(self):
        assert self._flip("[Core]\nSlotA = 1\nSlotB = 1\n") == (
            "folder+card",
            ("per-game-files", "shared-file"),
        )

    def test_the_card_flip_beside_a_card_folds_the_repeated_grouping(self):
        assert self._flip("[Core]\nSlotA = 8\nSlotB = 1\n") == ("card+card", ("shared-file",))

    def test_a_slot_b_holding_no_device_contributes_no_grouping(self):
        assert self._flip("[Core]\nSlotA = 8\nSlotB = 255\n") == ("card+none", ("shared-file",))

    # The flipped slot is resolved rather than assumed, so a path this host
    # cannot reach groups nothing the alternative can state — the literal used
    # to promise the grouping whether or not the file could be located.
    def test_a_card_path_this_host_cannot_locate_contributes_no_grouping(self):
        assert self._flip(
            "[Core]\nSlotA = 8\nSlotB = 8\nMemcardAPath = /var/db/cards/mine.USA.raw\n"
        ) == ("card+folder", ("per-game-files",))

    def test_a_folder_path_this_host_cannot_locate_contributes_no_grouping(self):
        assert self._flip(
            "[Core]\nSlotA = 1\nSlotB = 1\nGCIFolderAPath = /var/db/cards/Card A\n"
        ) == ("folder+card", ("shared-file",))

    def test_a_mode_whose_only_card_cannot_be_located_promises_that_cards_grouping(self):
        # Neither slot would carry a group, but the emulator writes to the folder
        # at a path this host cannot locate, so the alternative promises the
        # folder's own grouping — the word the reached answer states as its
        # granularity value.
        assert self._flip(
            "[Core]\nSlotA = 1\nSlotB = 255\nGCIFolderAPath = /var/db/cards/Card A\n"
        ) == ("folder+none", (atlas.GRANULARITY_PER_GAME_FILES,))

    def _ungrouped(self, ini):
        # An answer carrying no group, as the facts a client reads off it: the
        # grouping it states, the mode, whether it says saves are discarded,
        # and the keys its untranslated-path caveats name.
        p = self._answer(ini)
        assert not isinstance(p, atlas.Unresolved)
        assert p.granularity is not None
        assert p.file_set.groups == ()
        codes = [c.code for c in p.caveats]
        return (
            p.granularity.value,
            p.granularity.mode,
            atlas.CAVEAT_SAVE_WRITES_DISCARDED in codes,
            [c.data["key"] for c in p.caveats if c.code == atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED],
        )

    def test_a_card_slot_b_cannot_locate_is_not_discarded_beside_an_empty_slot_a(self):
        assert self._ungrouped(
            "[Core]\nSlotA = 255\nSlotB = 1\nMemcardBPath = /var/db/cards/mine.USA.raw\n"
        ) == (atlas.GRANULARITY_SHARED_FILE, "none+card", False, ["MemcardBPath"])

    def test_two_cards_this_host_cannot_locate_state_the_first_slots_grouping(self):
        # Slot A's grouping, the way groups[0] decides an answer that carries
        # groups; both paths ride their own caveat.
        assert self._ungrouped(
            "[Core]\nSlotA = 8\nSlotB = 1\nGCIFolderAPath = /var/db/cards/Card A\n"
            "MemcardBPath = /var/db/cards/mine.USA.raw\n"
        ) == (
            atlas.GRANULARITY_PER_GAME_FILES,
            "folder+card",
            False,
            ["GCIFolderAPath", "MemcardBPath"],
        )

    def test_a_session_override_says_the_cards_live_elsewhere_while_it_runs(self):
        p = self._answer(
            "[Core]\nSlotA = 8\nSlotB = 255\nGCIFolderAPathOverride = /tmp/movie\n"
        )
        assert not isinstance(p, atlas.Unresolved)
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_CORE_MODE_UNESTABLISHED]
        assert stated
        assert stated[0].data["reason"] == atlas.REASON_SESSION_OVERRIDE_SET
        assert stated[0].data["key"] == "GCIFolderAPathOverride"

    def test_the_savestate_question_answers_the_compiled_tree(self):
        # The refusal this asserted outlived its reason (#225): the states
        # tree is a compiled join below the emulator's own data tree
        # (FileUtil.cpp:852 at 2603a), so the card answers it with the naming
        # pattern in the caveat that says why no file can be listed.
        files = dict(self.BASE)
        rd = _retrodeck(files, dirs=["/mnt/sd/retrodeck/saves"])
        entry = rd.emulators_for("gc").entries[0]
        p = entry.savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == f"{HOME}/.var/app/net.retrodeck.retrodeck/data/dolphin-emu/StateSaves"
        assert p.root_kind == "emulator_directory"
        assert p.file_set.state == "unknown"
        named = next(c for c in p.caveats if c.code == atlas.CAVEAT_FILE_NAMES_UNESTABLISHED)
        assert named.data["pattern"] == "<game_id>.s<slot>"
        assert named.data["citation"] == "State.cpp:304-308"


DOLPHIN_GAME_SETTINGS = (
    f"{HOME}/.var/app/net.retrodeck.retrodeck/data/dolphin-emu/GameSettings"
)
PRIMEHACK_GAME_SETTINGS = (
    f"{HOME}/.var/app/net.retrodeck.retrodeck/data/primehack/GameSettings"
)
DOLPHIN_PRIMEHACK_SYSTEMS = (
    '<?xml version="1.0"?><systemList>'
    "<system><name>gc</name><path>%ROMPATH%/gc</path><extension>.rvz</extension>"
    '<command label="Dolphin (Standalone)">%EMULATOR_DOLPHIN% -b -e %ROM%</command>'
    '<command label="PrimeHack (Standalone)">%EMULATOR_PRIMEHACK% -b -e %ROM%</command>'
    "</system>"
    "<system><name>wii</name><path>%ROMPATH%/wii</path><extension>.rvz</extension>"
    '<command label="Dolphin (Standalone)">%EMULATOR_DOLPHIN% -b -e %ROM%</command>'
    "</system>"
    "</systemList>"
)


class TestDolphinPerGameSettingsLayer:
    """#301: the two per-game ini layers, stated beside every answer they reach.

    Dolphin loads ``<user>/GameSettings/<id>.ini`` (LocalGame) *and*
    ``<build Sys>/GameSettings/<id>.ini`` (GlobalGame) over the whole
    configuration while a game runs, both above ``Dolphin.ini``. The first is a
    directory atlas lists; the second lives at a compile-time path written
    nowhere on the machine, so it is stated and never counted — and the two
    are different codes precisely so a client can tell a check that failed
    from a check that was never possible.
    """

    BASE = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n',
        DOLPHIN_ESDE: DOLPHIN_PRIMEHACK_SYSTEMS,
    }

    def _machine(self, files=None, **kwargs):
        merged = dict(self.BASE)
        merged.update(files or {})
        dirs = ["/mnt/sd/retrodeck/saves", *kwargs.pop("dirs", [])]
        return _retrodeck(merged, dirs=dirs, **kwargs)

    def _entry(self, rd, system="gc", label="Dolphin (Standalone)"):
        return next(e for e in rd.emulators_for(system).entries if e.label == label)

    def _caveat(self, answer, code):
        return next(c for c in answer.caveats if c.code == code)

    def _codes(self, answer):
        return [c.code for c in answer.caveats]

    # -- the user directory: counted, exactly as PCSX2's is -------------------

    def test_files_in_the_user_directory_are_counted_with_their_directory(self):
        rd = self._machine(
            {
                f"{DOLPHIN_GAME_SETTINGS}/GALE01.ini": "[Core]\nMemcardAPath = /tmp/melee.raw\n",
                f"{DOLPHIN_GAME_SETTINGS}/GZ2E01.ini": "[Core]\nMMU = True\n",
            },
            dirs=[DOLPHIN_GAME_SETTINGS],
        )
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["count"] == "2"

    def test_the_counted_caveat_names_the_directory_it_listed(self):
        rd = self._machine(
            {f"{DOLPHIN_GAME_SETTINGS}/GALE01.ini": "[Core]\nMMU = True\n"},
            dirs=[DOLPHIN_GAME_SETTINGS],
        )
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["dir"] == DOLPHIN_GAME_SETTINGS

    def test_an_empty_user_directory_states_nothing_about_files_that_are_not_there(self):
        rd = self._machine(dirs=[DOLPHIN_GAME_SETTINGS])
        codes = self._codes(self._entry(rd).savefile_location())
        assert atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT not in codes

    def test_an_empty_user_directory_is_not_an_unread_one(self):
        rd = self._machine(dirs=[DOLPHIN_GAME_SETTINGS])
        codes = self._codes(self._entry(rd).savefile_location())
        assert atlas.CAVEAT_PER_GAME_LAYER_UNREAD not in codes

    def test_a_user_directory_that_cannot_be_listed_says_the_check_did_not_happen(self):
        # Silence would mean "no game overrides this", which a failed listing
        # never established — the PCSX2 distinction, unchanged.
        rd = self._machine(dirs=[DOLPHIN_GAME_SETTINGS], unlistable=[DOLPHIN_GAME_SETTINGS])
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_LAYER_UNREAD
        )
        assert stated.data["dir"] == DOLPHIN_GAME_SETTINGS

    def test_a_failed_listing_never_asserts_that_per_game_files_exist(self):
        # The sibling code asserts they are there; a listing that failed saw
        # nothing, so it must not borrow that claim.
        rd = self._machine(dirs=[DOLPHIN_GAME_SETTINGS], unlistable=[DOLPHIN_GAME_SETTINGS])
        codes = self._codes(self._entry(rd).savefile_location())
        assert atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT not in codes

    def test_the_frontend_and_emulator_statements_ride_one_answer_as_two_codes(self):
        # #311: the catalogue's fact (some games launch a different emulator)
        # and the emulator's fact (some games layer a settings file over this
        # answer) can ride the same answer at once, and a client switches on
        # the code alone — never on the shape of ``data``.
        rd = self._machine(
            {
                f"{DOLPHIN_GAME_SETTINGS}/GALE01.ini": "[Core]\nMMU = True\n",
                "/mnt/sd/retrodeck/ES-DE/gamelists/gc/gamelist.xml": (
                    "<gameList><game><path>./Melee.rvz</path>"
                    "<altemulator>PrimeHack (Standalone)</altemulator></game></gameList>"
                ),
            },
            dirs=[DOLPHIN_GAME_SETTINGS],
        )
        answer = self._entry(rd).savefile_location()
        frontend = self._caveat(answer, atlas.CAVEAT_PER_GAME_ALTERNATIVE_EMULATOR)
        emulator = self._caveat(answer, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT)
        assert frontend.data == {
            "count": "1",
            "emulators": {"PrimeHack (Standalone)": "1"},
        }
        assert emulator.data["dir"] == DOLPHIN_GAME_SETTINGS
        assert "emulators" not in emulator.data

    # -- the build directory: stated, never counted ---------------------------

    def test_the_build_layer_is_stated_even_where_the_user_has_no_file(self):
        # The build ships its own GameSettings tree and reads it regardless, so
        # silence here would claim this answer holds for every game.
        rd = self._machine()
        codes = self._codes(self._entry(rd).savefile_location())
        assert atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD in codes

    def test_the_build_layer_carries_no_directory_because_none_was_read(self):
        # GetSysDirectory() is the compile-time DATA_DIR "sys/" — spelling a
        # directory here would be a path atlas never established.
        rd = self._machine()
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD
        )
        assert "dir" not in stated.data

    def test_the_build_layer_names_which_layer_it_is(self):
        rd = self._machine()
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD
        )
        assert stated.data["layer"] == "GlobalGame"

    def test_the_build_layer_still_speaks_beside_a_counted_user_directory(self):
        rd = self._machine(
            {f"{DOLPHIN_GAME_SETTINGS}/GALE01.ini": "[Core]\nMMU = True\n"},
            dirs=[DOLPHIN_GAME_SETTINGS],
        )
        codes = self._codes(self._entry(rd).savefile_location())
        assert codes.count(atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD) == 1

    # -- the keys each answer depends on --------------------------------------

    def test_the_gamecube_answer_names_the_memory_card_keys(self):
        rd = self._machine()
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD
        )
        assert stated.data["key"] == (
            "[Core] MemcardAPath",
            "[Core] MemcardBPath",
            "[Core] GCIFolderAPath",
            "[Core] GCIFolderBPath",
            "[Core] AgpCartAPath",
            "[Core] AgpCartBPath",
        )

    def test_the_wii_answer_names_the_nand_root_key(self):
        # NANDRootPath is reached only through the free-form <System>.<Section>
        # parse, and the name that parse resolves for System::Main is "Dolphin"
        # — [Main.General] is dropped with a warning, so the section matters.
        rd = self._machine()
        stated = self._caveat(
            self._entry(rd, system="wii").savefile_location(),
            atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD,
        )
        assert stated.data["key"] == ("[Dolphin.General] NANDRootPath",)

    def test_the_texture_answer_names_the_load_path_key(self):
        rd = self._machine()
        stated = self._caveat(
            self._entry(rd).texture_pack_location(),
            atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD,
        )
        assert stated.data["key"] == ("[Dolphin.General] LoadPath",)

    def test_the_mod_answer_names_the_same_load_path_key(self):
        # One key re-points D_LOAD_IDX and the rebuild moves the hires-texture
        # and graphics-mod trees together (FileUtil.cpp:967-972).
        rd = self._machine()
        stated = self._caveat(
            self._entry(rd).mod_location(), atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD
        )
        assert stated.data["key"] == ("[Dolphin.General] LoadPath",)

    # -- what stays silent ----------------------------------------------------

    def test_the_savestate_answer_says_nothing_about_a_layer_that_cannot_reach_it(self):
        # D_STATESAVES_IDX is a compiled join off D_USER_IDX, which no config
        # key sets — a caveat here would manufacture doubt.
        rd = self._machine(
            {f"{DOLPHIN_GAME_SETTINGS}/GALE01.ini": "[Core]\nMMU = True\n"},
            dirs=[DOLPHIN_GAME_SETTINGS],
        )
        codes = self._codes(self._entry(rd).savestate_location())
        assert not [c for c in codes if c.startswith("per-game")]

    # -- the citation belongs to the build ------------------------------------

    def test_dolphins_statement_cites_the_dolphin_release_it_reads(self):
        rd = self._machine()
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD
        )
        assert "dolphin 2609" in stated.message

    def test_primehacks_statement_cites_the_fork_revision_instead(self):
        # A shared reading with one hard-coded citation would state Dolphin's
        # evidence for the fork's answer; the fork's own lines differ.
        rd = self._machine()
        stated = self._caveat(
            self._entry(rd, label="PrimeHack (Standalone)").savefile_location(),
            atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD,
        )
        assert "shiiion/dolphin 81bfb96" in stated.message

    def test_dolphins_build_layer_names_both_places_2609_looks(self):
        # From 2609 GetSysDirectory takes a Sys directory beside the
        # executable where one exists before the compiled one, so a statement
        # calling the place compiled in would be false for this build.
        rd = self._machine()
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD
        )
        assert (
            "(a Sys directory beside the executable where one exists, else the one compiled in, "
            "FileUtil.cpp:760-793 at dolphin 2609)" in stated.message
        )

    def test_primehacks_build_layer_stays_compiled_in(self):
        # Both PrimeHack pins predate that lookup: the place is compiled in,
        # and the fork's statement must not borrow 2609's.
        rd = self._machine()
        stated = self._caveat(
            self._entry(rd, label="PrimeHack (Standalone)").savefile_location(),
            atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD,
        )
        assert "(compiled in, FileUtil.cpp:758-791 at shiiion/dolphin 81bfb96)" in stated.message
        assert "beside the executable" not in stated.message

    def test_primehack_lists_its_own_user_directory_not_dolphins(self):
        rd = self._machine(
            {f"{PRIMEHACK_GAME_SETTINGS}/R3ME01.ini": "[Core]\nMMU = True\n"},
            dirs=[PRIMEHACK_GAME_SETTINGS],
        )
        stated = self._caveat(
            self._entry(rd, label="PrimeHack (Standalone)").savefile_location(),
            atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT,
        )
        assert stated.data["dir"] == PRIMEHACK_GAME_SETTINGS

    # -- the table and the shipped cards cannot drift apart -------------------

    @pytest.mark.parametrize("token", ["DOLPHIN", "PRIMEHACK"])
    def test_every_dolphin_family_build_has_a_row(self, token):
        # The lookup is exact by (token, app id) on purpose: falling back to
        # another build's row would state that build's line numbers for this
        # one. So an id a resolver can reach and the table has no row for is
        # data/code drift, and the resolver raises for it — this is what keeps
        # that raise unreachable for anything actually shipped. Both sources of
        # an app id are covered: the install the settings table states, and
        # every installation override its directory names.
        from atlas import emulator_settings
        from atlas.installations import (
            _DOLPHIN_GAME_LAYERS,  # pyright: ignore[reportPrivateUsage] - the pairing is the unit under test
        )

        candidates = {None, emulator_settings.installed_flatpak(token)}
        candidates.update(emulator_settings.emulator_directory(token).installations)
        missing = [
            app_id for app_id in candidates if (token, app_id) not in _DOLPHIN_GAME_LAYERS
        ]
        assert missing == []

    def test_a_build_with_no_row_fails_loudly_rather_than_going_silent(self):
        # The branch the drift test above keeps unreachable. It must raise
        # rather than return nothing: a silently dropped statement is the
        # wrongly-silent answer this whole feature exists to remove, and
        # borrowing another build's row would cite the wrong line numbers.
        from atlas.installations import (
            _XdgHomes,  # pyright: ignore[reportPrivateUsage] - the drift guard is the unit under test
            _dolphin_game_settings_caveats,  # pyright: ignore[reportPrivateUsage] - the drift guard is the unit under test
        )

        homes = _XdgHomes(
            data=f"{HOME}/.local/share",
            config=f"{HOME}/.config",
            flatpak="org.example.NotAKnownBuild",
        )
        machine = FixtureMachine({})
        with pytest.raises(ValueError, match="shipped out of step"):
            _dolphin_game_settings_caveats(
                machine,
                token="DOLPHIN",
                homes=homes,
                keys=("[Core] MemcardAPath",),
                governs="where the cards live",
            )

    # -- and nobody else grows a caveat ---------------------------------------

    def test_an_emulator_with_no_such_layer_established_stays_silent(self):
        # The table is keyed by token: PCSX2 has its own per-game helper and
        # PPSSPP none at all, so neither grows Dolphin's statement.
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n',
                DOLPHIN_ESDE: (
                    '<?xml version="1.0"?><systemList>'
                    "<system><name>psp</name><path>%ROMPATH%/psp</path><extension>.iso</extension>"
                    '<command label="PPSSPP (Standalone)">%EMULATOR_PPSSPP% %ROM%</command>'
                    "</system></systemList>"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        codes = self._codes(self._entry(rd, system="psp", label="PPSSPP (Standalone)").texture_pack_location())
        assert atlas.CAVEAT_PER_GAME_BUILD_LAYER_UNREAD not in codes


class TestTheStatedNoIsAnAnswer:
    """#284: an absence card answers the states question — not a refusal.

    The vector family pins the contract blocks; what lives here is the split
    a vector cannot show as sharply: no path-derived caveat ever rides the
    stated no (the absence names no path to qualify), while everything that
    qualifies the CLAIM does ride — the card's own build statement, and the
    arrangement's evidence caveats, because the no is world knowledge pinned
    to a verified arrangement's build.
    """

    CEMU_ESDE = (
        '<?xml version="1.0"?><systemList>'
        "<system><name>wiiu</name><path>%ROMPATH%/wiiu</path><extension>.wua</extension>"
        '<command label="Cemu (Standalone)">%EMULATOR_CEMU% -g %ROM%</command></system>'
        "</systemList>"
    )

    def _entry(self, marker=RD_JSON):
        files = {
            RETRODECK_JSON: marker,
            RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
            'libretro_directory = "/app/cores"\n',
            DOLPHIN_ESDE: self.CEMU_ESDE,
        }
        rd = _retrodeck(files, dirs=["/mnt/sd/retrodeck/saves"])
        return rd.emulators_for("wiiu").entries[0]

    def test_the_absence_answers_with_its_citation(self):
        outcome = self._entry().savestate_location()
        assert isinstance(outcome, atlas.SavestateAbsence)
        assert outcome.token == "CEMU"
        assert "feature_report.yaml:18" in outcome.citation
        assert outcome.caveats == ()

    def test_no_path_caveat_rides_a_statement_about_the_emulator(self):
        # A broken marker degrades every placement this installation
        # resolves; the stated no names no path those findings could qualify,
        # so it reads identically on a healthy and a broken arrangement.
        broken = self._entry(marker="{not json").savestate_location()
        healthy = self._entry().savestate_location()
        assert broken == healthy

    def test_a_drifted_arrangement_version_qualifies_the_claim(self):
        # The no is pinned to the build the verified arrangement ships; a
        # machine stating another version carries the same evidence caveat
        # every placement carries (arrangement_caveats, atlas/evidence.py).
        marker = (
            '{"version": "9.9.9", "paths": {"rd_home_path": "/mnt/sd/retrodeck", '
            '"saves_path": "/mnt/sd/retrodeck/saves"}}'
        )
        outcome = self._entry(marker=marker).savestate_location()
        assert isinstance(outcome, atlas.SavestateAbsence)
        drifted = [c for c in outcome.caveats if c.code == "arrangement-version-drifted"]
        assert drifted
        assert drifted[0].data["observed"] == "9.9.9"

    def test_the_verified_arrangement_version_rides_nothing(self):
        marker = (
            '{"version": "0.10.9b", "paths": {"rd_home_path": "/mnt/sd/retrodeck", '
            '"saves_path": "/mnt/sd/retrodeck/saves"}}'
        )
        outcome = self._entry(marker=marker).savestate_location()
        assert isinstance(outcome, atlas.SavestateAbsence)
        assert outcome.caveats == ()

    GAMELIST = "/mnt/sd/retrodeck/ES-DE/gamelists/wiiu/gamelist.xml"
    CONTENT = "/mnt/sd/retrodeck/roms/wiiu/Game.wua"

    def _entry_with_gamelist(self, gamelist):
        files = {
            RETRODECK_JSON: RD_JSON,
            RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
            'libretro_directory = "/app/cores"\n',
            DOLPHIN_ESDE: self.CEMU_ESDE,
            ESDE_SETTINGS: (
                '<?xml version="1.0"?>\n'
                '<string name="ROMDirectory" value="/mnt/sd/retrodeck/roms" />\n'
            ),
            self.CONTENT: "",
        }
        if gamelist is not None:
            files[self.GAMELIST] = gamelist
        rd = _retrodeck(files, dirs=["/mnt/sd/retrodeck/saves"])
        return rd.emulators_for("wiiu").entries[0]

    def test_a_per_game_override_rides_the_stated_no(self):
        # A gamelist that would launch a different emulator for this game is
        # a statement about emulator IDENTITY, not about a path: "Cemu has no
        # savestates" needs the rider that Cemu may not be what runs — the
        # exact caveat the save twin carries for the same entry and game.
        gamelist = (
            '<?xml version="1.0"?>\n<gameList>\n\t<game>\n\t\t<path>./Game.wua</path>\n'
            "\t\t<altemulator>Cemu (Proton)</altemulator>\n\t</game>\n</gameList>\n"
        )
        entry = self._entry_with_gamelist(gamelist)
        states = entry.savestate_location(content_path=self.CONTENT)
        assert isinstance(states, atlas.SavestateAbsence)
        codes = [c.code for c in states.caveats]
        assert atlas.CAVEAT_PER_GAME_OVERRIDE in codes

    def test_without_an_override_the_stated_no_stays_clean(self):
        gamelist = (
            '<?xml version="1.0"?>\n<gameList>\n\t<game>\n\t\t<path>./Game.wua</path>\n'
            "\t</game>\n</gameList>\n"
        )
        states = self._entry_with_gamelist(gamelist).savestate_location(
            content_path=self.CONTENT
        )
        assert isinstance(states, atlas.SavestateAbsence)
        assert atlas.CAVEAT_PER_GAME_OVERRIDE not in [c.code for c in states.caveats]

    def test_the_save_question_still_walks_its_own_route(self):
        # The two questions about one entry stay independent: the save answer
        # resolves Cemu's MLC tree while the states answer is the stated no.
        entry = self._entry()
        save = entry.savefile_location()
        assert isinstance(save, atlas.SavefilePlacement)
        assert isinstance(entry.savestate_location(), atlas.SavestateAbsence)


class TestMameReadingPrimitives:
    """The MAME grammar mirrors, tested against the upstream rules they cite."""

    def test_ini_values_follow_mames_grammar(self):
        from atlas.installations import _mame_ini_values  # pyright: ignore[reportPrivateUsage]

        text = (
            "#\n# COMMENT\n#\n"
            "state_directory           /mnt/states   # trailing comment\n"
            'snapname                  "%g/%i"\n'
            "invalidlinewithoutvalue\n"
            'quoted_hash               "a#b"\n'
            "state_directory           /mnt/wins\n"
        )
        values = _mame_ini_values(text)
        # spaces trimmed, comment cut outside quotes, quotes trimmed once,
        # a '#' inside quotes kept, the LAST duplicate winning (options.cpp:270)
        assert values["state_directory"] == "/mnt/wins"
        assert values["snapname"] == "%g/%i"
        assert values["quoted_hash"] == "a#b"
        assert "invalidlinewithoutvalue" not in values

    def test_env_substitution_mirrors_osd_subst_env(self):
        from atlas.installations import _mame_subst_env  # pyright: ignore[reportPrivateUsage]

        env = {"HOME": "/home/deck", "XDG_CONFIG_HOME": "/home/deck/.var/app/x/config"}
        assert _mame_subst_env("~/.mame", env) == ("/home/deck/.mame", None)
        assert _mame_subst_env("$XDG_CONFIG_HOME/mame", env) == (
            "/home/deck/.var/app/x/config/mame",
            None,
        )
        assert _mame_subst_env("${HOME}/.mame", env) == ("/home/deck/.mame", None)
        # a ~ not followed by a separator stays literal (posixdir.cpp:248-252)
        assert _mame_subst_env("~backup", env) == ("~backup", None)
        # a variable outside the pinned set refuses instead of guessing
        assert _mame_subst_env("$rd_home_states_path/mame-sa", env) == (
            None,
            "rd_home_states_path",
        )

    def test_the_command_yields_inipath_startdir_and_machine(self):
        from atlas.installations import _mame_launch_reading  # pyright: ignore[reportPrivateUsage]

        launch = _mame_launch_reading(
            "%STARTDIR%=~/.mame %EMULATOR_MAME% -inipath /var/config/mame/ini "
            "-rompath %GAMEDIR%\\;%ROMPATH%/adam adam -flop1 %ROM%"
        )
        assert launch.inipath == "/var/config/mame/ini"
        assert launch.startdir == "~/.mame"
        assert launch.machine_name == "adam"
        assert not launch.machine_is_content

    def test_the_arcade_machine_is_the_roms_own_basename(self):
        from atlas.installations import _mame_launch_reading  # pyright: ignore[reportPrivateUsage]

        launch = _mame_launch_reading(
            "%EMULATOR_MAME% -inipath /var/config/mame/ini -rompath %ROMPATH%/arcade %BASENAME%"
        )
        assert launch.machine_is_content
        assert launch.machine_name is None

    def test_a_flag_value_is_never_mistaken_for_the_machine(self):
        from atlas.installations import _mame_launch_reading  # pyright: ignore[reportPrivateUsage]

        # astrocde: the machine comes before -cart %BASENAME%, whose value a
        # pairwise scan must consume rather than surface.
        launch = _mame_launch_reading(
            "%EMULATOR_MAME% -rompath %ROMPATH%/astrocde astrocde -cart %BASENAME%"
        )
        assert launch.machine_name == "astrocde"
        assert not launch.machine_is_content

    def test_an_untokenizable_command_states_nothing(self):
        from atlas.installations import _mame_launch_reading  # pyright: ignore[reportPrivateUsage]

        launch = _mame_launch_reading('%EMULATOR_MAME% -autoboot_command "unclosed')
        assert launch == type(launch)(None, None, None, False)


class TestMameTemplatedDirIsNeverLinkWalked:
    """A <rom_stem> hole is a shape, not a path — walking it invents dead links."""

    ARCADE = (
        '<?xml version="1.0"?><systemList>'
        "<system><name>arcade</name><path>%ROMPATH%/arcade</path><extension>.zip</extension>"
        '<command label="MAME (Standalone)">%EMULATOR_MAME% -inipath /var/config/mame/ini '
        "-rompath %ROMPATH%/arcade %BASENAME%</command></system>"
        "</systemList>"
    )
    INI = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/mame/ini/mame.ini"

    def _entry(self):
        files = {
            RETRODECK_JSON: RD_JSON,
            RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
            'libretro_directory = "/app/cores"\n',
            DOLPHIN_ESDE: self.ARCADE,
            self.INI: "state_directory           /mnt/sd/retrodeck/states/mame-sa\n",
        }
        rd = _retrodeck(
            files,
            dirs=[
                "/mnt/sd/retrodeck/saves",
                "/mnt/sd/backing/mame-states",
                "/mnt/sd/backing/mame-states/sfiii3",
            ],
            symlinks={"/mnt/sd/retrodeck/states/mame-sa": "/mnt/sd/backing/mame-states"},
        )
        return rd.emulators_for("arcade").entries[0]

    def test_the_templated_dir_carries_no_link_caveats(self):
        p = self._entry().savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir.endswith("/mame-sa/<rom_stem>")
        assert p.physical_dir is None
        assert atlas.CAVEAT_DEAD_SYMLINK not in [c.code for c in p.caveats]

    def test_a_concrete_dir_still_walks_the_arrangements_link(self):
        p = self._entry().savestate_location(content_path="/mnt/sd/roms/arcade/sfiii3.zip")
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir.endswith("/mame-sa/sfiii3")
        assert p.physical_dir == "/mnt/sd/backing/mame-states/sfiii3"


class TestMameEdgeBranches:
    """Witnesses for the reading's corner branches — every caveat site pinned."""

    INI = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/mame/ini/mame.ini"

    def _entry(self, ini, command_tail="vectrex -cart %ROM%", startdir="%STARTDIR%=~/.mame "):
        esde = (
            '<?xml version="1.0"?><systemList>'
            "<system><name>vectrex</name><path>%ROMPATH%/vectrex</path><extension>.vec</extension>"
            f'<command label="MAME (Standalone)">{startdir}%EMULATOR_MAME% '
            f"-inipath /var/config/mame/ini {command_tail}</command></system>"
            "</systemList>"
        )
        files = {
            RETRODECK_JSON: RD_JSON,
            RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
            'libretro_directory = "/app/cores"\n',
            DOLPHIN_ESDE: esde,
        }
        if isinstance(ini, dict):
            files.update(ini)
        elif ini is not None:
            files[self.INI] = ini
        rd = _retrodeck(files, dirs=["/mnt/sd/retrodeck/saves"])
        return rd.emulators_for("vectrex").entries[0]

    def test_an_explicitly_empty_value_is_kept_not_defaulted(self):
        # MAME keeps a present-empty option (options.cpp:1041 via :262-278):
        # the searchpath is "" and the states land at <cwd>/<machine>, with
        # no 'sta' segment — the compiled default does NOT come back. The cwd
        # is %STARTDIR%=~/.mame under the frontend's --home.
        p = self._entry('state_directory ""\n').savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == f"{HOME}/.var/app/net.retrodeck.retrodeck/config/.mame/vectrex"

    def test_a_variable_in_the_startdir_is_a_literal_folder_name(self):
        # ES-DE expands only the ~ and getEscapedPath backslashes a $ before
        # the shell's cd reads it — MAME's own environment expansion never
        # sees the folder, however well the sandbox pins the variable.
        p = self._entry('state_directory ""\n', startdir="%STARTDIR%=/mnt/sd/$XDG_CONFIG_HOME ").savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == "/mnt/sd/$XDG_CONFIG_HOME/vectrex"

    def test_an_empty_statename_reverts_to_the_machine_default(self):
        # get_statename assigns "%g" for a null OR empty option
        # (machine.cpp:477-478) — a present-empty statename is not an empty
        # literal subdirectory, and the machine word governs.
        p = self._entry(
            'state_directory           /mnt/sd/states\nstatename                 ""\n'
        ).savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == "/mnt/sd/states/vectrex"
        assert p.file_set.state == "declared"

    def test_a_statename_template_refuses_the_subdirectory(self):
        p = self._entry(
            "state_directory           /mnt/sd/states\nstatename                 %d_cart/%g\n"
        ).savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == "/mnt/sd/states"
        assert p.file_set.state == "unknown"
        codes = [c.code for c in p.caveats]
        assert atlas.CAVEAT_UNKNOWN_OPTION_VALUE in codes
        named = next(c for c in p.caveats if c.code == atlas.CAVEAT_FILE_NAMES_UNESTABLISHED)
        assert "template" in named.message

    def test_a_literal_statename_strips_its_extension_like_the_emulator(self):
        # get_statename strips after the last '.' (machine.cpp:482-485).
        p = self._entry(
            "state_directory           /mnt/sd/states\nstatename                 myruns.bak\n"
        ).savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == "/mnt/sd/states/myruns"

    def test_a_launch_naming_no_system_leaves_the_subdirectory_open(self):
        # Bare MAME opens its own system picker; which machine's subdirectory
        # this run writes is that pick, so the root is stated and the names
        # caveat says why the entries are refused.
        p = self._entry(
            "state_directory           /mnt/sd/states\n", command_tail=""
        ).savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == "/mnt/sd/states"
        assert p.file_set.state == "unknown"
        named = next(c for c in p.caveats if c.code == atlas.CAVEAT_FILE_NAMES_UNESTABLISHED)
        assert "names no system" in named.message

    def test_a_populated_source_directory_is_flagged_not_skipped(self):
        # parse_standard_inis also reads source/<sourcefile>.ini one
        # directory down (mameopts.cpp:85-87) — a populated source/ tree is
        # part of the unread layer and must be named, not silently missed.
        p = self._entry(
            {
                self.INI: "state_directory           /mnt/sd/states\n",
                f"{HOME}/.var/app/net.retrodeck.retrodeck/config/mame/ini/source/vectrex.ini": (
                    "state_directory           /mnt/sd/elsewhere\n"
                ),
            }
        ).savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        layer = next(c for c in p.caveats if c.code == atlas.CAVEAT_PER_GAME_LAYER_UNREAD)
        assert any(f.endswith("source/vectrex.ini") for f in layer.data["files"])


class TestMameStartFolderBesideAPortableTxt:
    """EmuDeck with a portable.txt beside ES-DE's AppImage: the start folder's ``~`` is the user's home (#630)."""

    CATALOGUE = "/home/deck/ES-DE/custom_systems/es_systems.xml"
    PORTABLE = "/home/deck/Applications/portable.txt"

    @classmethod
    def _entry(cls, startdir=None, *, portable=True):
        path = Path(__file__).resolve().parents[1] / "vectors" / "machines" / "standalone-savestates.json"
        vector = next(
            v
            for v in json.loads(path.read_text())["vectors"]
            if v["name"] == "emudeck-a-portable-txt-leaves-mames-startdir-in-the-users-home"
        )
        inp = vector["input"]
        assert cls.PORTABLE in inp["files"]
        if not portable:
            del inp["files"][cls.PORTABLE]
        if startdir is not None:
            catalogue = inp["files"][cls.CATALOGUE]
            assert "%STARTDIR%=~/.mame " in catalogue
            inp["files"][cls.CATALOGUE] = catalogue.replace("%STARTDIR%=~/.mame ", f"%STARTDIR%={startdir} ")
        emudeck = atlas.detect(inp["home"], fixture_machine(inp))[0]
        return emudeck.emulators_for(inp["entry_savestate_query"]["system"]).entries[0]

    def test_the_tilde_expands_against_the_users_home(self):
        p = self._entry().savestate_location(content_path="/home/deck/ROMs/atarijaguar/Game.j64")
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == "/home/deck/.mame/sta/jaguar"
        assert p.root_kind == "emulator_directory"

    def test_an_absolute_startdir_needs_no_home(self):
        # Only a ~ is the frontend's home to expand: a start folder spelled
        # absolute names that folder as written.
        p = self._entry(startdir="/home/deck/mame-run").savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == "/home/deck/mame-run/sta/jaguar"
        assert p.root_kind == "emulator_directory"

    def test_the_file_changes_no_answer(self):
        # Content path or none, ~ or absolute: the answer is the one the same
        # machine gives without the file, because ES-DE never reads it there.
        from atlas.contract import savestate_answer_contract

        for startdir in (None, "/home/deck/mame-run"):
            for content_path in (None, "/home/deck/ROMs/atarijaguar/Game.j64"):
                with_file = self._entry(startdir).savestate_location(content_path=content_path)
                without = self._entry(startdir, portable=False).savestate_location(content_path=content_path)
                assert savestate_answer_contract(with_file) == savestate_answer_contract(without)


class TestMameSecondIniParse:
    """mame.ini is parsed twice so the first pass can move the ini path.

    mameopts.cpp:39-42: without a CLI -inipath, an inipath line in the found
    mame.ini relocates the search path and the SAME basename is parsed again
    from there, its lines overriding at equal priority (options.cpp:270).
    """

    ESDE = (
        '<?xml version="1.0"?><systemList>'
        "<system><name>vectrex</name><path>%ROMPATH%/vectrex</path><extension>.vec</extension>"
        '<command label="MAME (Standalone)">%STARTDIR%=~/.mame %EMULATOR_MAME% '
        "-rompath %ROMPATH%/vectrex vectrex -cart %ROM%</command></system>"
        "</systemList>"
    )

    def _entry(self, files):
        base = {
            RETRODECK_JSON: RD_JSON,
            RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
            'libretro_directory = "/app/cores"\n',
            DOLPHIN_ESDE: self.ESDE,
        }
        base.update(files)
        rd = _retrodeck(base, dirs=["/mnt/sd/retrodeck/saves"])
        return rd.emulators_for("vectrex").entries[0]

    def test_a_moved_ini_path_reparses_the_same_basename(self):
        p = self._entry(
            {
                f"{HOME}/.mame/mame.ini": (
                    "inipath                   /mnt/sd/inis\n"
                    "state_directory           /mnt/sd/first\n"
                ),
                "/mnt/sd/inis/mame.ini": "state_directory           /mnt/sd/second\n",
            }
        ).savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == "/mnt/sd/second/vectrex"

    def test_a_move_to_nowhere_keeps_the_first_files_values(self):
        p = self._entry(
            {
                f"{HOME}/.mame/mame.ini": (
                    "inipath                   /mnt/sd/inis\n"
                    "state_directory           /mnt/sd/first\n"
                ),
            }
        ).savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == "/mnt/sd/first/vectrex"


class TestMameDriverIniIsRead:
    """Issue #304: ``<system>.ini`` is the one layer member atlas can name.

    ``parse_standard_inis`` picks it by ``cursystem->name``
    (mameopts.cpp:96) — the word the launch already states — and parses it at
    OPTION_PRIORITY_DRIVER_INI, the highest of the standard set
    (mameopts.h:31-39). So this reading opens it instead of announcing it,
    and its lines override mame.ini's (options.cpp:270).
    """

    INI_DIR = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/mame/ini"
    MAIN = f"{INI_DIR}/mame.ini"

    def _entry(
        self,
        files,
        *,
        system="vectrex",
        command_tail="vectrex -cart %ROM%",
        inipath="/var/config/mame/ini",
    ):
        flag = f"-inipath {inipath} " if inipath else ""
        esde = (
            '<?xml version="1.0"?><systemList>'
            f"<system><name>{system}</name><path>%ROMPATH%/{system}</path>"
            "<extension>.vec</extension>"
            '<command label="MAME (Standalone)">%STARTDIR%=~/.mame %EMULATOR_MAME% '
            f"{flag}{command_tail}</command></system>"
            "</systemList>"
        )
        base = {
            RETRODECK_JSON: RD_JSON,
            RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
            'libretro_directory = "/app/cores"\n',
            DOLPHIN_ESDE: esde,
        }
        base.update(files)
        rd = _retrodeck(base, dirs=["/mnt/sd/retrodeck/saves"])
        return rd.emulators_for(system).entries[0]

    def _placement(self, files, **kwargs):
        content = kwargs.pop("content_path", None)
        p = self._entry(files, **kwargs).savestate_location(content_path=content)
        assert isinstance(p, atlas.SavestatePlacement)
        return p

    LAYERED = {
        MAIN: "state_directory           /mnt/sd/from-mame-ini\n",
        f"{INI_DIR}/vectrex.ini": "state_directory           /mnt/sd/from-driver-ini\n",
    }

    def test_the_driver_inis_value_governs_over_mame_inis(self):
        assert self._placement(self.LAYERED).dir == "/mnt/sd/from-driver-ini/vectrex"

    def test_the_reading_names_the_file_the_value_came_from(self):
        assert any("vectrex.ini: state_directory" in s for s in self._placement(self.LAYERED).sources)

    def test_the_provenance_names_the_layered_driver_ini(self):
        sources = self._placement(self.LAYERED).sources
        assert any(f"driver ini {self.INI_DIR}/vectrex.ini layered over it" in s for s in sources)

    def test_a_read_driver_ini_is_no_unread_layer(self):
        codes = [c.code for c in self._placement(self.LAYERED).caveats]
        assert atlas.CAVEAT_PER_GAME_LAYER_UNREAD not in codes

    def test_a_driver_ini_alone_still_moves_the_root(self):
        # No mame.ini at all: the compiled default 'sta' would govern, and the
        # driver ini overrides it just the same.
        p = self._placement(
            {f"{self.INI_DIR}/vectrex.ini": "state_directory           /mnt/sd/only-driver\n"}
        )
        assert p.dir == "/mnt/sd/only-driver/vectrex"

    def test_a_driver_ini_statename_names_the_subdirectory(self):
        p = self._placement(
            {
                self.MAIN: "state_directory           /mnt/sd/states\n",
                f"{self.INI_DIR}/vectrex.ini": "statename                 myruns\n",
            }
        )
        assert p.dir == "/mnt/sd/states/myruns"

    def test_an_unreadable_driver_ini_refuses_the_answer(self):
        # The emulator would have parsed it; guessing past it would invent an
        # answer the machine contradicts.
        p = self._entry(
            {
                self.MAIN: "state_directory           /mnt/sd/states\n",
                f"{self.INI_DIR}/vectrex.ini": {"status": "unreadable"},
            }
        ).savestate_location()
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE

    def test_the_arcade_shape_reads_the_roms_own_driver_ini(self):
        p = self._placement(
            {
                self.MAIN: "state_directory           /mnt/sd/states\n",
                f"{self.INI_DIR}/sfiii3.ini": "state_directory           /mnt/sd/sf\n",
            },
            system="arcade",
            command_tail="%BASENAME%",
            content_path="/mnt/sd/roms/arcade/sfiii3.zip",
        )
        assert p.dir == "/mnt/sd/sf/sfiii3"

    def test_the_arcade_shape_without_content_reads_no_driver_ini(self):
        # No ROM, no system word, no file name to compose — the answer says so
        # rather than guessing which machine's ini to open.
        p = self._placement(
            {
                self.MAIN: "state_directory           /mnt/sd/states\n",
                f"{self.INI_DIR}/sfiii3.ini": "state_directory           /mnt/sd/sf\n",
            },
            system="arcade",
            command_tail="%BASENAME%",
        )
        assert p.dir == "/mnt/sd/states/<rom_stem>"

    def test_that_unread_arcade_layer_names_the_missing_identity(self):
        layer = next(
            c
            for c in self._placement(
                {
                    self.MAIN: "state_directory           /mnt/sd/states\n",
                    f"{self.INI_DIR}/sfiii3.ini": "state_directory           /mnt/sd/sf\n",
                },
                system="arcade",
                command_tail="%BASENAME%",
            ).caveats
            if c.code == atlas.CAVEAT_PER_GAME_LAYER_UNREAD
        )
        assert "names no system this reading can turn into a driver ini file name" in layer.message

    def test_the_driver_ini_is_searched_on_the_path_mame_ini_moved_to(self):
        # parse_one_ini re-reads options.ini_path() at every call
        # (mameopts.cpp:123), so an inipath line in mame.ini moves the layer.
        p = self._placement(
            {
                f"{HOME}/.mame/mame.ini": (
                    "inipath                   /mnt/sd/inis\n"
                    "state_directory           /mnt/sd/first\n"
                ),
                "/mnt/sd/inis/vectrex.ini": "state_directory           /mnt/sd/moved\n",
            },
            inipath=None,
        )
        assert p.dir == "/mnt/sd/moved/vectrex"

    def _leftover(self):
        return next(
            c
            for c in self._placement(
                {
                    **self.LAYERED,
                    f"{self.INI_DIR}/vertical.ini": "state_directory  /mnt/sd/elsewhere\n",
                }
            ).caveats
            if c.code == atlas.CAVEAT_PER_GAME_LAYER_UNREAD
        )

    def test_a_leftover_layer_records_the_member_that_was_read(self):
        assert self._leftover().data["read"] == f"{self.INI_DIR}/vectrex.ini"

    def test_a_leftover_layer_names_only_the_files_it_did_not_read(self):
        assert self._leftover().data["files"] == (f"{self.INI_DIR}/vertical.ini",)

    def test_a_leftover_layer_says_it_cannot_overturn_the_driver_ini(self):
        assert "governs only where the driver ini states none" in self._leftover().message

    def test_a_case_variant_driver_ini_stays_a_named_suspect(self):
        # driver_list::find matches case-insensitively (drivenum.cpp:50) but
        # parse_one_ini opens cursystem->name (mameopts.cpp:96), so a file
        # spelled otherwise is one this reading did NOT open — and the
        # leftover check names it rather than passing it off as read.
        layer = next(
            c
            for c in self._placement(
                {
                    self.MAIN: "state_directory           /mnt/sd/states\n",
                    f"{self.INI_DIR}/VECTREX.ini": "state_directory  /mnt/sd/other\n",
                }
            ).caveats
            if c.code == atlas.CAVEAT_PER_GAME_LAYER_UNREAD
        )
        assert layer.data["files"] == (f"{self.INI_DIR}/VECTREX.ini",)

    def test_an_absent_driver_ini_is_stated_by_name(self):
        layer = next(
            c
            for c in self._placement(
                {
                    self.MAIN: "state_directory           /mnt/sd/states\n",
                    f"{self.INI_DIR}/vertical.ini": "state_directory  /mnt/sd/elsewhere\n",
                }
            ).caveats
            if c.code == atlas.CAVEAT_PER_GAME_LAYER_UNREAD
        )
        assert "no vectrex.ini" in layer.message

    def test_a_shadowed_driver_ini_further_down_the_path_is_no_unread_layer(self):
        # emu_file stops at the first element holding the name
        # (fileio.cpp:374-384), so the second adam.ini is never parsed and
        # naming it as an unread layer would invent a doubt.
        p = self._placement(
            {
                f"{self.INI_DIR}/vectrex.ini": "state_directory  /mnt/sd/first\n",
                "/mnt/sd/second-inis/vectrex.ini": "state_directory  /mnt/sd/second\n",
            },
            inipath="/var/config/mame/ini;/mnt/sd/second-inis",
        )
        assert p.dir == "/mnt/sd/first/vectrex"

    def test_a_shadowed_driver_ini_is_not_named_as_a_leftover(self):
        p = self._placement(
            {
                f"{self.INI_DIR}/vectrex.ini": "state_directory  /mnt/sd/first\n",
                "/mnt/sd/second-inis/vectrex.ini": "state_directory  /mnt/sd/second\n",
            },
            inipath="/var/config/mame/ini;/mnt/sd/second-inis",
        )
        assert atlas.CAVEAT_PER_GAME_LAYER_UNREAD not in [c.code for c in p.caveats]

    def test_an_absent_driver_ini_records_no_read_file(self):
        layer = next(
            c
            for c in self._placement(
                {
                    self.MAIN: "state_directory           /mnt/sd/states\n",
                    f"{self.INI_DIR}/vertical.ini": "state_directory  /mnt/sd/elsewhere\n",
                }
            ).caveats
            if c.code == atlas.CAVEAT_PER_GAME_LAYER_UNREAD
        )
        assert "read" not in layer.data


class TestMameAnswersThatSayNothingAboutTheLayer:
    """Issue #304's silent half: every MAME answer that is not the states one.

    Each refuses or answers something the ini layer never reaches, so a
    statement about ``<system>.ini`` would qualify a claim atlas does not
    make. Checked here rather than assumed, so a later round that gives MAME
    a save, texture or mod card is forced to revisit the layer with it.
    """

    ESDE = (
        '<?xml version="1.0"?><systemList>'
        "<system><name>vectrex</name><path>%ROMPATH%/vectrex</path><extension>.vec</extension>"
        '<command label="MAME (Standalone)">%STARTDIR%=~/.mame %EMULATOR_MAME% '
        "-inipath /var/config/mame/ini vectrex -cart %ROM%</command></system>"
        "</systemList>"
    )
    INI_DIR = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/mame/ini"

    def _entry(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                'libretro_directory = "/app/cores"\n',
                DOLPHIN_ESDE: self.ESDE,
                f"{self.INI_DIR}/mame.ini": (
                    "state_directory           /mnt/sd/states\n"
                    "nvram_directory           /mnt/sd/nvram\n"
                ),
                f"{self.INI_DIR}/vectrex.ini": (
                    "nvram_directory           /mnt/sd/driver-nvram\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/nvram"],
        )
        return rd.emulators_for("vectrex").entries[0]

    def test_the_save_answer_refuses_before_any_directory(self):
        answer = self._entry().savefile_location(content_path="/mnt/sd/roms/vectrex/a.vec")
        assert isinstance(answer, atlas.Unresolved)
        assert answer.code == atlas.UNRESOLVED_STANDALONE

    def test_the_texture_answer_refuses_before_any_directory(self):
        answer = self._entry().texture_pack_location(content_path="/mnt/sd/roms/vectrex/a.vec")
        assert isinstance(answer, atlas.Unresolved)
        assert answer.code == atlas.UNRESOLVED_STANDALONE

    def test_the_mod_answer_refuses_before_any_directory(self):
        answer = self._entry().mod_location(content_path="/mnt/sd/roms/vectrex/a.vec")
        assert isinstance(answer, atlas.Unresolved)
        assert answer.code == atlas.UNRESOLVED_STANDALONE

    def test_the_states_answer_is_the_one_that_reads_the_layer(self):
        p = self._entry().savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == "/mnt/sd/states/vectrex"


TRIO_ESDE = (
    '<?xml version="1.0"?><systemList>'
    "<system><name>psp</name><path>%ROMPATH%/psp</path><extension>.iso</extension>"
    '<command label="PPSSPP (Standalone)">%EMULATOR_PPSSPP% %ROM%</command></system>'
    "<system><name>xbox</name><path>%ROMPATH%/xbox</path><extension>.iso</extension>"
    '<command label="xemu (Standalone)">%EMULATOR_XEMU% %ROM%</command></system>'
    "<system><name>wiiu</name><path>%ROMPATH%/wiiu</path><extension>.wua</extension>"
    '<command label="Cemu (Standalone)">%EMULATOR_CEMU% --mlc /tmp/other %ROM%</command></system>'
    "<system><name>n3ds</name><path>%ROMPATH%/n3ds</path><extension>.3ds</extension>"
    '<command label="Azahar (Standalone)">%EMULATOR_AZAHAR% %ROM%</command></system>'
    "<system><name>psx</name><path>%ROMPATH%/psx</path><extension>.chd</extension>"
    '<command label="DuckStation (Legacy) (Standalone)">%EMULATOR_DUCKSTATION% -batch %ROM%</command></system>'
    "<system><name>ps2</name><path>%ROMPATH%/ps2</path><extension>.chd</extension>"
    '<command label="PCSX2 (Standalone)">%EMULATOR_PCSX2% -batch %ROM%</command></system>'
    "<system><name>nds</name><path>%ROMPATH%/nds</path><extension>.nds .zip</extension>"
    '<command label="melonDS (Standalone)">%EMULATOR_MELONDS% %ROM%</command></system>'
    "</systemList>"
)
# xemu opens its configuration under the data home; a config-tree copy is the
# arrangement's own arrangement, reached only through the link it makes.
XEMU_TOML_PATH = f"{HOME}/.var/app/net.retrodeck.retrodeck/data/xemu/xemu/xemu.toml"
XEMU_CONFIG_TREE_TOML = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/xemu/xemu.toml"
CEMU_XML_PATH = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/Cemu/settings.xml"
AZAHAR_INI_PATH = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/azahar-emu/qt-config.ini"
DUCKSTATION_CONFIG_INI = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/duckstation/settings.ini"
PCSX2_INI_PATH = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/PCSX2/inis/PCSX2.ini"
MELONDS_TOML_PATH = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/melonDS/melonDS.toml"
MELONDS_INI_PATH = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/melonDS/melonDS.ini"


DUCKSTATION_DATA_ROOT = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/duckstation"
DUCKSTATION_GAME_SETTINGS = f"{DUCKSTATION_DATA_ROOT}/gamesettings"


class TestDuckstationPerGameSettingsLayer:
    """#302: the per-game layer, stated beside the answers it can really reach.

    A running game installs ``gamesettings/<serial>.ini`` as the top layer of
    the settings interface (UpdateGameSettingsLayer, system.cpp:1407-1441 at
    1f6de046b), so every key read through that interface can be answered
    differently for one game. Two families of keys are: the memory-card ones
    (Settings::Load, settings.cpp:392-402) and the three BIOS image names
    (BIOS::GetBIOSImage on Host::GetStringSettingValue, bios.cpp:321-338 with
    host.cpp:124-128). The ``[Folders]`` keys are not — EmuFolders::LoadConfig
    is handed the base layer at every call site — which is why the savestate,
    texture and cheat answers stay silent.
    """

    BASE = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n',
        DOLPHIN_ESDE: TRIO_ESDE,
    }
    SETTINGS = (
        "[MemoryCards]\nCard1Type = PerGameTitle\nCard2Type = None\n"
        "Directory = /mnt/sd/memcards\n"
    )
    ONE_OVERRIDE = {f"{DUCKSTATION_GAME_SETTINGS}/SLUS-00594.ini": "[MemoryCards]\n"}

    def _machine(self, files=None, settings=None, **kwargs):
        merged = {**self.BASE, DUCKSTATION_CONFIG_INI: settings or self.SETTINGS}
        merged.update(files or {})
        dirs = ["/mnt/sd/retrodeck/saves", *kwargs.pop("dirs", [])]
        return _retrodeck(merged, dirs=dirs, **kwargs)

    def _entry(self, rd):
        return rd.emulators_for("psx").entries[0]

    def _caveat(self, answer, code):
        return next(c for c in answer.caveats if c.code == code)

    def _codes(self, answer):
        return [c.code for c in answer.caveats]

    # -- the save answer speaks ----------------------------------------------

    def test_the_save_answer_counts_the_files_in_the_gamesettings_directory(self):
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["count"] == "1"

    def test_the_save_answer_names_the_directory_it_listed(self):
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["dir"] == DUCKSTATION_GAME_SETTINGS

    def test_the_save_answer_names_all_five_memory_card_keys(self):
        # All five unconditionally: a game ini can change the slot MODES, so
        # even a machine whose slots are both None can be answered differently.
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["key"] == (
            "[MemoryCards] Card1Type",
            "[MemoryCards] Card2Type",
            "[MemoryCards] Card1Path",
            "[MemoryCards] Card2Path",
            "[MemoryCards] UsePlaylistTitle",
        )

    def test_the_save_answer_says_an_absolute_card_path_leaves_the_directory(self):
        # The strongest half of the statement: GetSharedMemoryCardPath takes an
        # absolute value verbatim (settings.cpp:1788-1800), so the card need
        # not be in the directory this answer names.
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert "used verbatim" in stated.message

    def test_the_save_answer_says_the_memory_card_directory_itself_cannot_move(self):
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert "no per-game file moves it" in stated.message

    def test_an_empty_gamesettings_directory_states_nothing(self):
        rd = self._machine(dirs=[DUCKSTATION_GAME_SETTINGS])
        codes = self._codes(self._entry(rd).savefile_location())
        assert atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT not in codes

    def test_an_empty_gamesettings_directory_is_not_an_unread_one(self):
        rd = self._machine(dirs=[DUCKSTATION_GAME_SETTINGS])
        codes = self._codes(self._entry(rd).savefile_location())
        assert atlas.CAVEAT_PER_GAME_LAYER_UNREAD not in codes

    def test_a_directory_that_cannot_be_listed_says_the_check_did_not_happen(self):
        rd = self._machine(
            dirs=[DUCKSTATION_GAME_SETTINGS], unlistable=[DUCKSTATION_GAME_SETTINGS]
        )
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_LAYER_UNREAD
        )
        assert stated.data["dir"] == DUCKSTATION_GAME_SETTINGS

    # -- the directory is a configured value like every other ----------------

    def test_a_relative_folders_key_moves_the_directory_that_is_listed(self):
        rd = self._machine(
            {f"{DUCKSTATION_DATA_ROOT}/per-game/SLUS-00594.ini": "[MemoryCards]\n"},
            settings=self.SETTINGS + "[Folders]\nGameSettings = per-game\n",
            dirs=[f"{DUCKSTATION_DATA_ROOT}/per-game"],
        )
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["dir"] == f"{DUCKSTATION_DATA_ROOT}/per-game"

    def test_an_absolute_folders_key_is_listed_where_it_points(self):
        rd = self._machine(
            {"/mnt/sd/per-game/SLUS-00594.ini": "[MemoryCards]\n"},
            settings=self.SETTINGS + "[Folders]\nGameSettings = /mnt/sd/per-game\n",
            dirs=["/mnt/sd/per-game"],
        )
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["dir"] == "/mnt/sd/per-game"

    def test_a_sandbox_only_directory_is_unread_rather_than_silent(self):
        # No host spelling means the listing cannot be made from here, and
        # silence would say no game overrides this answer.
        rd = self._machine(
            settings=self.SETTINGS + "[Folders]\nGameSettings = /app/gamesettings\n"
        )
        stated = self._caveat(
            self._entry(rd).savefile_location(), atlas.CAVEAT_PER_GAME_LAYER_UNREAD
        )
        assert stated.data["dir"] == "/app/gamesettings"

    def test_a_sandbox_only_directory_states_the_untranslated_path_beside_it(self):
        rd = self._machine(
            settings=self.SETTINGS + "[Folders]\nGameSettings = /app/gamesettings\n"
        )
        codes = self._codes(self._entry(rd).savefile_location())
        assert atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED in codes

    # -- the switch that loads the layer gates every statement ---------------

    def test_the_switch_switched_off_silences_the_save_answer(self):
        rd = self._machine(
            self.ONE_OVERRIDE,
            settings="[Main]\nApplyGameSettings = false\n" + self.SETTINGS,
            dirs=[DUCKSTATION_GAME_SETTINGS],
        )
        codes = self._codes(self._entry(rd).savefile_location())
        assert not [c for c in codes if c.startswith("per-game")]

    def test_the_switch_switched_off_silences_the_firmware_answer_too(self):
        # One gate, not five: the switch decides whether the layer is loaded
        # at all, so every answer this round added falls silent together.
        rd = self._machine(
            self.ONE_OVERRIDE,
            settings="[Main]\nApplyGameSettings = false\n" + self.SETTINGS,
            dirs=[DUCKSTATION_GAME_SETTINGS],
        )
        core = rd.firmware_for_system("psx").cores[0]
        assert not [c for c in core.caveats if c.code.startswith("per-game")]

    # -- the firmware answer speaks, in its own keys -------------------------

    def test_the_firmware_answer_names_the_three_region_image_keys(self):
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        core = rd.firmware_for_system("psx").cores[0]
        stated = next(
            c for c in core.caveats if c.code == atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["key"] == (
            "[BIOS] PathNTSCU",
            "[BIOS] PathNTSCJ",
            "[BIOS] PathPAL",
        )

    def test_the_firmware_answer_says_the_search_directory_cannot_move(self):
        # SearchDirectory goes through EmuFolders::LoadConfig, which is handed
        # the base layer — the asymmetry is the useful part of the statement.
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        core = rd.firmware_for_system("psx").cores[0]
        stated = next(
            c for c in core.caveats if c.code == atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert "no per-game file moves it" in stated.message

    def test_the_firmware_answer_counts_the_same_directory_the_save_answer_did(self):
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        core = rd.firmware_for_system("psx").cores[0]
        stated = next(
            c for c in core.caveats if c.code == atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["dir"] == DUCKSTATION_GAME_SETTINGS

    def test_the_firmware_answer_lists_a_relative_folders_key_where_it_points(self):
        # The firmware route resolves the directory in its own idiom (its
        # sandbox seam differs from the entry route's), so the resolution needs
        # its own cover rather than borrowing the save answer's.
        rd = self._machine(
            {f"{DUCKSTATION_DATA_ROOT}/per-game/SLUS-00594.ini": "[MemoryCards]\n"},
            settings=self.SETTINGS + "[Folders]\nGameSettings = per-game\n",
            dirs=[f"{DUCKSTATION_DATA_ROOT}/per-game"],
        )
        core = rd.firmware_for_system("psx").cores[0]
        stated = next(
            c for c in core.caveats if c.code == atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["dir"] == f"{DUCKSTATION_DATA_ROOT}/per-game"

    def test_a_sandbox_only_directory_leaves_the_firmware_answer_unread_too(self):
        rd = self._machine(
            settings=self.SETTINGS + "[Folders]\nGameSettings = /app/gamesettings\n"
        )
        core = rd.firmware_for_system("psx").cores[0]
        stated = next(
            c for c in core.caveats if c.code == atlas.CAVEAT_PER_GAME_LAYER_UNREAD
        )
        assert stated.data["dir"] == "/app/gamesettings"

    def test_the_firmware_answer_names_the_untranslatable_path_beside_it(self):
        rd = self._machine(
            settings=self.SETTINGS + "[Folders]\nGameSettings = /app/gamesettings\n"
        )
        core = rd.firmware_for_system("psx").cores[0]
        codes = [c.code for c in core.caveats]
        assert atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED in codes

    # -- what stays silent, and why ------------------------------------------

    def test_the_savestate_answer_says_nothing_about_a_layer_it_cannot_reach(self):
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        codes = self._codes(self._entry(rd).savestate_location())
        assert not [c for c in codes if c.startswith("per-game")]

    def test_the_texture_answer_says_nothing_either(self):
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        codes = self._codes(self._entry(rd).texture_pack_location())
        assert not [c for c in codes if c.startswith("per-game")]

    def test_the_cheat_answer_says_nothing_either(self):
        rd = self._machine(self.ONE_OVERRIDE, dirs=[DUCKSTATION_GAME_SETTINGS])
        codes = self._codes(self._entry(rd).mod_location())
        assert not [c for c in codes if c.startswith("per-game")]


class TestMoreStandaloneSaves:
    """The ppsspp/xemu/cemu corners the vector family does not carry."""

    BASE = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n',
        DOLPHIN_ESDE: TRIO_ESDE,
    }

    def _answer(self, system, files=None, **kwargs):
        rd = _retrodeck({**self.BASE, **(files or {})}, dirs=["/mnt/sd/retrodeck/saves"], **kwargs)
        return rd.emulators_for(system).entries[0].savefile_location()

    def test_ppsspp_answers_from_the_build_alone(self):
        # No config governs the memstick on Linux — the answer needs no file.
        p = self._answer("psp")
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir.endswith("/config/ppsspp/PSP/SAVEDATA")
        assert p.granularity is not None
        assert p.granularity.readings == ()

    def test_xemu_without_a_toml_states_the_missing_disk(self):
        # An absent file is missing, not unreadable (#611 D4): the defaults
        # name no disk, so the refusal says which file is not there.
        p = self._answer("xbox")
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_MISSING

    def test_xemu_with_a_disk_carries_the_inside_image_layout(self):
        p = self._answer(
            "xbox",
            files={XEMU_TOML_PATH: "[sys.files]\nhdd_path = '/mnt/sd/hdd.qcow2'\n"},
        )
        assert not isinstance(p, atlas.Unresolved)
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_INSIDE_IMAGE]
        assert stated
        assert stated[0].data["image"] == "/mnt/sd/hdd.qcow2"
        assert stated[0].data["layout"] == "UDATA/<title id>"

    def test_xemu_without_an_hdd_path_refuses_to_invent_a_disk(self):
        p = self._answer(
            "xbox",
            files={
                XEMU_TOML_PATH: "[sys.files]\neeprom_path = '/mnt/sd/eeprom.bin'\n"
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_CORE_MODE_UNESTABLISHED]
        assert stated
        assert stated[0].data["reason"] == atlas.REASON_HDD_PATH_UNSET
        assert "hdd_path" in stated[0].message

    def test_xemu_does_not_read_a_config_tree_copy_no_link_reaches(self):
        # The file sits where a distribution likes to keep it and nothing links
        # it to where xemu opens it, so this launch has no configuration at all.
        p = self._answer(
            "xbox",
            files={XEMU_CONFIG_TREE_TOML: "[sys.files]\nhdd_path = '/mnt/sd/hdd.qcow2'\n"},
        )
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_MISSING

    def test_xemu_with_unparseable_toml_refuses(self):
        p = self._answer("xbox", files={XEMU_TOML_PATH: "[sys.files\nnot toml"})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE

    def test_xemu_relative_disk_anchors_at_the_launchs_working_directory(self):
        # A relative [sys.files] value is opened by the process verbatim
        # (fopen/access resolve it against the cwd; xemu never chdirs) — the
        # answer is the <cwd> template with the hole, never a bare relative
        # path stated as if it were somewhere.
        p = self._answer(
            "xbox",
            files={XEMU_TOML_PATH: "[sys.files]\nhdd_path = 'images/xbox_hdd.qcow2'\n"},
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == "working_directory"
        assert p.dir == "<cwd>/images"
        assert p.needs == ("cwd",)
        assert p.physical_dir is None
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_DIR_LAUNCH_DEPENDENT]
        assert stated
        assert stated[0].data["key"] == "hdd_path"
        assert stated[0].data["path"] == "images/xbox_hdd.qcow2"
        inside = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_INSIDE_IMAGE]
        assert inside
        assert inside[0].data["image"] == "<cwd>/images/xbox_hdd.qcow2"

    def test_xemu_bare_relative_disk_is_the_working_directory_itself(self):
        p = self._answer(
            "xbox",
            files={XEMU_TOML_PATH: "[sys.files]\nhdd_path = 'xbox_hdd.qcow2'\n"},
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "<cwd>"
        assert p.file_set.files == ("xbox_hdd.qcow2",)

    def test_xemu_relative_eeprom_beside_an_absolute_disk_keeps_the_disk_root(self):
        # The answer anchors at the disk (groups[0]); the EEPROM's group keeps
        # its own <cwd> template, and the hole rides in needs because needs is
        # the answer's holes, not the primary directory's alone.
        p = self._answer(
            "xbox",
            files={
                XEMU_TOML_PATH: (
                    "[sys.files]\nhdd_path = '/mnt/sd/hdd.qcow2'\n"
                    "eeprom_path = 'eeprom.bin'\n"
                )
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == "emulator_directory"
        assert p.dir == "/mnt/sd"
        assert p.needs == ("cwd",)
        assert p.file_set.groups is not None
        eeprom = [g for g in p.file_set.groups if g.role == "settings"]
        assert eeprom
        assert eeprom[0].dir == "<cwd>"
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_DIR_LAUNCH_DEPENDENT]
        assert stated
        assert stated[0].data["key"] == "eeprom_path"

    def test_xemu_relative_disk_snapshots_are_a_cwd_template_too(self):
        # The savestate answer keys off the same hdd_path — the identical
        # anchor fact, stated with the state family's own root kind.
        rd = _retrodeck(
            {
                **self.BASE,
                XEMU_TOML_PATH: "[sys.files]\nhdd_path = 'images/xbox_hdd.qcow2'\n",
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        p = rd.emulators_for("xbox").entries[0].savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.root_kind == "working_directory"
        assert p.dir == "<cwd>/images"
        assert p.needs == ("cwd",)
        assert p.physical_dir is None
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_DIR_LAUNCH_DEPENDENT]
        assert stated
        inside = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVESTATE_INSIDE_IMAGE]
        assert inside
        assert inside[0].data["image"] == "<cwd>/images/xbox_hdd.qcow2"

    def test_cemu_without_a_settings_xml_answers_the_default_mlc(self):
        # The catalogue command carries --mlc, which outranks the config — the
        # answer still stands, with the caveat saying so.
        p = self._answer("wiiu")
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir.endswith("/data/Cemu/mlc01/usr/save/<save_id>")
        assert p.needs == ("save_id",)
        assert p.granularity is not None
        assert p.granularity.value == atlas.GRANULARITY_PER_GAME_DIRECTORY
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_CORE_MODE_UNESTABLISHED]
        assert stated
        assert stated[0].data["reason"] == atlas.REASON_MLC_LAUNCH_FLAG_OUTRANKS_CONFIG
        assert "--mlc" in stated[0].message

    def test_cemu_with_unparseable_xml_refuses(self):
        p = self._answer("wiiu", files={CEMU_XML_PATH: "<content><mlc_path>"})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE

    def test_xemu_relative_firmware_value_is_a_stated_launch_dependence(self):
        # The firmware grammar has no root kind to change: a requirement's
        # path is contractually the absolute observed destination, so the
        # relative boot ROM stays out of the list and the caveat carries the
        # anchor as data — the <cwd>-templated path the launcher completes.
        # The absolute keys answer exactly as before.
        rd = _retrodeck(
            {
                **self.BASE,
                XEMU_TOML_PATH: (
                    "[sys.files]\nbootrom_path = 'mcpx_1.0.bin'\n"
                    "flashrom_path = '/mnt/sd/bios/Complex.bin'\n"
                    "hdd_path = '/mnt/sd/hdd.qcow2'\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        answer = rd.firmware_for_system("xbox")
        core = next(c for c in answer.cores if c.label == "xemu (Standalone)")
        assert [
            r.path for r in core.requirements if isinstance(r, atlas.FirmwareRequirement)
        ] == [
            "/mnt/sd/bios/Complex.bin",
            "/mnt/sd/hdd.qcow2",
        ]
        assert len(core.requirements) == 2
        stated = [
            c for c in core.caveats if c.code == atlas.CAVEAT_FIRMWARE_PATH_LAUNCH_DEPENDENT
        ]
        assert len(stated) == 1
        assert stated[0].data["key"] == "sys.files/bootrom_path"
        assert stated[0].data["declared"] == "mcpx_1.0.bin"
        assert stated[0].data["path"] == "<cwd>/mcpx_1.0.bin"
        assert stated[0].data["need"] == "required"

    def test_azahar_a_default_marked_directory_is_read_as_the_default(self):
        # `<key>\default=true` makes the compiled default win over any stored
        # value (ReadSetting, config.cpp:1442-1450) — a stored path with the
        # marker set must NOT govern.
        p = self._answer(
            "n3ds",
            files={
                AZAHAR_INI_PATH: (
                    "[Data%20Storage]\nuse_custom_storage=true\n"
                    "use_custom_storage\\default=true\n"
                    "sdmc_directory=/mnt/elsewhere/sdmc/\nsdmc_directory\\default=false\n"
                )
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert "/data/azahar-emu/sdmc/" in p.dir
        assert p.dir.endswith("/title/<save_id>/data/00000001")
        assert p.needs == ("save_id",)

    def test_azahar_custom_storage_with_an_empty_path_leaves_the_default(self):
        # UpdateUserPath returns on an empty path — custom switched on with
        # nothing configured changes nothing.
        p = self._answer(
            "n3ds",
            files={
                AZAHAR_INI_PATH: (
                    "[Data%20Storage]\nuse_custom_storage=true\n"
                    "use_custom_storage\\default=false\n"
                )
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert "/data/azahar-emu/sdmc/" in p.dir

    def test_azahar_with_the_virtual_sd_off_says_so(self):
        p = self._answer(
            "n3ds",
            files={
                AZAHAR_INI_PATH: (
                    "[Data%20Storage]\nuse_virtual_sd=false\nuse_virtual_sd\\default=false\n"
                )
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_CORE_MODE_UNESTABLISHED]
        assert stated
        assert stated[0].data["reason"] == atlas.REASON_VIRTUAL_SD_DISABLED
        assert "use_virtual_sd" in stated[0].message

    def test_azahar_with_an_unreadable_ini_refuses(self):
        p = self._answer("n3ds", files={AZAHAR_INI_PATH: {"status": "unreadable"}})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE

    def test_azahar_the_extdata_tree_rides_as_its_own_group(self):
        p = self._answer("n3ds")
        assert not isinstance(p, atlas.Unresolved)
        extdata = [g for g in p.file_set.groups if g.dir.endswith("/extdata")]
        assert len(extdata) == 1
        assert extdata[0].files is None

    def test_duckstation_the_config_side_ini_outranks_the_data_side(self):
        # Both DataRoot candidates carry a settings.ini — the probe reads the
        # config side first, the order the launch environment implies
        # (qthost.cpp:562-582), and the readings say which file answered.
        p = self._answer(
            "psx",
            files={
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = PerGame\nCard2Type = None\n"
                    "Directory = /mnt/sd/config-side\n"
                ),
                f"{HOME}/.var/app/net.retrodeck.retrodeck/data/duckstation/settings.ini": (
                    "[MemoryCards]\nCard1Type = Shared\nCard2Type = None\n"
                    "Directory = /mnt/sd/data-side\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/config-side"
        assert p.file_set.files == ("<save_id>_1.mcd",)

    def test_duckstation_a_shared_slot_takes_its_configured_absolute_path(self):
        p = self._answer(
            "psx",
            files={
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = Shared\nCard2Type = None\n"
                    "Card1Path = /mnt/sd/cards/everyone.mcd\n"
                    "Directory = /mnt/sd/memcards\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/cards"
        assert p.file_set.files == ("everyone.mcd",)
        assert p.granularity is not None
        assert p.granularity.value == atlas.GRANULARITY_SHARED_CARD

    def test_duckstation_a_relative_shared_path_joins_the_memcard_directory(self):
        p = self._answer(
            "psx",
            files={
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = Shared\nCard2Type = None\n"
                    "Card1Path = my_card.mcd\nDirectory = /mnt/sd/memcards\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/memcards"
        assert p.file_set.files == ("my_card.mcd",)

    def test_duckstation_two_empty_slots_state_the_discarded_writes(self):
        p = self._answer(
            "psx",
            files={
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = None\nCard2Type = NonPersistent\n"
                    "Directory = /mnt/sd/memcards\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.groups == ()
        assert p.granularity is not None
        assert p.granularity.value == atlas.GRANULARITY_NONE
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_WRITES_DISCARDED]
        assert len(stated) == 2  # the NonPersistent slot's own, and the answer's

    def test_duckstation_an_unknown_type_falls_to_the_compiled_default(self):
        # ParseMemoryCardTypeName -> .value_or(default) (settings.cpp:392-399):
        # an unparseable value is the default, stated in the reading.
        p = self._answer(
            "psx",
            files={
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = SomethingNew\nCard2Type = None\n"
                    "Directory = /mnt/sd/memcards\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.files == ("<save_id>_1.mcd",)
        assert p.granularity is not None
        assert p.granularity.mode == "PerGameTitle+None"

    def test_duckstation_with_an_unreadable_ini_refuses(self):
        p = self._answer("psx", files={DUCKSTATION_CONFIG_INI: {"status": "unreadable"}})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE

    @pytest.mark.parametrize(
        "card1,card2,files",
        [
            ("PerGameTitle", "PerGameTitle", ("<save_id>_1.mcd", "<save_id>_2.mcd")),
            ("Shared", "Shared", ("shared_card_1.mcd", "shared_card_2.mcd")),
            ("PerGameTitle", "Shared", ("<save_id>_1.mcd", "shared_card_2.mcd")),
            ("Shared", "PerGameTitle", ("shared_card_1.mcd", "<save_id>_2.mcd")),
            ("PerGame", "PerGameFileTitle", ("<save_id>_1.mcd", "<rom_stem>_2.mcd")),
        ],
    )
    def test_duckstation_both_slots_occupied_name_both_cards(self, card1, card2, files):
        # Two cards in one directory is the console's own shape, and the
        # answer's flat `files` is every name lying in `dir` — the FileSet
        # invariant. Naming only slot 1 raised instead of answering.
        p = self._answer(
            "psx",
            files={
                DUCKSTATION_CONFIG_INI: (
                    f"[MemoryCards]\nCard1Type = {card1}\nCard2Type = {card2}\n"
                    "Directory = /mnt/sd/memcards\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/memcards"
        assert p.file_set.files == files
        assert tuple(g.files for g in p.file_set.groups) == tuple((f,) for f in files)
        assert p.granularity is not None
        assert p.granularity.mode == f"{card1}+{card2}"

    def test_duckstation_a_second_card_elsewhere_stays_out_of_the_flat_list(self):
        # `files` is the names in the answer's own directory; the slot whose
        # configured path leads somewhere else is reachable through `groups`.
        p = self._answer(
            "psx",
            files={
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = Shared\nCard2Type = Shared\n"
                    "Card2Path = /mnt/sd/elsewhere/second.mcd\n"
                    "Directory = /mnt/sd/memcards\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/memcards"
        assert p.file_set.files == ("shared_card_1.mcd",)
        assert [(g.dir, g.files) for g in p.file_set.groups] == [
            ("/mnt/sd/memcards", ("shared_card_1.mcd",)),
            ("/mnt/sd/elsewhere", ("second.mcd",)),
        ]

    def test_duckstation_a_dead_link_on_the_answers_own_directory_is_stated(self):
        # The link caveats used to be computed on the memory-card directory,
        # which is not where the answer points once a slot names an absolute
        # path of its own — a dead link there produced no caveat at all.
        rd = _retrodeck(
            {
                **self.BASE,
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = Shared\nCard2Type = None\n"
                    "Card1Path = /mnt/sd/cards/everyone.mcd\n"
                    "Directory = /mnt/sd/memcards\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/memcards"],
            symlinks={"/mnt/sd/cards": "/mnt/sd/gone"},
        )
        p = rd.emulators_for("psx").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/cards"
        assert [c.code for c in p.caveats if c.code == atlas.CAVEAT_DEAD_SYMLINK]

    def test_pcsx2_a_dead_link_on_the_answers_own_directory_is_stated(self):
        # The dead link sits on [Folders] MemoryCards, which is the only route
        # by which this answer's `dir` leaves the DataRoot at all. It used to
        # sit on an absolute Slot1_Filename — a route #312 retired, because
        # PCSX2 joins a filename BELOW the memory-card directory rather than
        # letting it replace one (:func:`atlas.qt_ini.path_combine`). The fact under
        # test is unchanged and so is the assertion; only the way the fixture
        # reaches a linked `dir` moved onto a route that still exists.
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: (
                    "[Folders]\nMemoryCards = /mnt/sd/cards\n"
                    "[MemoryCards]\nSlot1_Enable = true\n"
                    "Slot2_Enable = false\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves"],
            symlinks={"/mnt/sd/cards": "/mnt/sd/gone"},
        )
        p = rd.emulators_for("ps2").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/cards"
        assert [c.code for c in p.caveats if c.code == atlas.CAVEAT_DEAD_SYMLINK]

    def test_pcsx2_an_absolute_slot_filename_joins_below_the_card_directory(self):
        # #312's headline: the value the retired route treated as a full path.
        # PCSX2 composes it with Path::Combine, which swallows the leading
        # separator (FileSystem.cpp:847-862, :98-139 at v2.6.3), so the card
        # lands under the memory-card directory and `dir` never leaves it.
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: (
                    "[MemoryCards]\nSlot1_Enable = true\n"
                    "Slot1_Filename = /mnt/sd/cards/Mcd001.ps2\n"
                    "Slot2_Enable = false\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves"],
            symlinks={"/mnt/sd/cards": "/mnt/sd/gone"},
        )
        p = rd.emulators_for("ps2").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == f"{HOME}/.var/app/net.retrodeck.retrodeck/config/PCSX2/memcards/mnt/sd/cards"
        assert p.file_set.files == ("Mcd001.ps2",)
        # The dead link the old reading would have walked into is not this
        # answer's directory at all any more, so nothing is said about it.
        assert not [c.code for c in p.caveats if c.code == atlas.CAVEAT_DEAD_SYMLINK]
        assert not [
            c.code for c in p.caveats if c.code == atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED
        ]

    def test_duckstation_a_linked_answer_directory_states_its_physical_one(self):
        rd = _retrodeck(
            {
                **self.BASE,
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = Shared\nCard2Type = None\n"
                    "Card1Path = /mnt/sd/cards/everyone.mcd\n"
                    "Directory = /mnt/sd/memcards\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/memcards", "/mnt/sd/real-cards"],
            symlinks={"/mnt/sd/cards": "/mnt/sd/real-cards"},
        )
        p = rd.emulators_for("psx").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/cards"
        assert p.physical_dir == "/mnt/sd/real-cards"

    @pytest.mark.parametrize("word", ["1", "yes", "on", "enabled", "TRUE", "t"])
    def test_pcsx2_reads_every_spelling_of_on_the_emulator_reads(self, word):
        # A hand-edited `Slot2_Enable = 1` is on for PCSX2, and atlas used to
        # answer that the slot was empty.
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: (
                    f"[MemoryCards]\nSlot1_Enable = false\nSlot2_Enable = {word}\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        p = rd.emulators_for("ps2").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.files == ("Mcd002.ps2",)
        assert p.granularity is not None
        assert p.granularity.mode == "off+file"

    def test_pcsx2_a_value_neither_true_nor_false_leaves_the_default(self):
        # GetBoolValue returns false without writing the caller's variable, so
        # the compiled default governs — and the reading says which and why.
        rd = _retrodeck(
            {**self.BASE, PCSX2_INI_PATH: "[MemoryCards]\nSlot1_Enable = maybe\n"},
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        p = rd.emulators_for("ps2").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert "Mcd001.ps2" in p.file_set.files  # the slot's default is on
        assert p.granularity is not None
        stated = next(r for r in p.granularity.readings if r.key == "Slot1_Enable")
        assert "neither true nor false" in stated.provenance

    def test_pcsx2_the_texture_switch_reads_the_same_spellings(self):
        rd = _retrodeck(
            {**self.BASE, PCSX2_INI_PATH: "[EmuCore/GS]\nLoadTextureReplacements = 1\n"},
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        answer = rd.emulators_for("ps2").entries[0].texture_pack_location()
        assert not isinstance(answer, atlas.Unresolved)
        assert answer.enabled is True

    def test_pcsx2_a_per_game_settings_file_is_stated_beside_the_switch(self):
        # PCSX2 installs <DataRoot>/gamesettings/<serial>_<crc>.ini as a layer over
        # the global configuration while that game runs, and every core key is
        # read through it — so "replacement is off" is the answer for games
        # that have no such file, and the answer has to say so.
        gamesettings = (
            f"{HOME}/.var/app/net.retrodeck.retrodeck/config/PCSX2/gamesettings"
        )
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: "[EmuCore/GS]\nLoadTextureReplacements = false\n",
                f"{gamesettings}/SLES-12345_A1B2C3D4.ini": (
                    "[EmuCore/GS]\nLoadTextureReplacements = true\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves", gamesettings],
        )
        answer = rd.emulators_for("ps2").entries[0].texture_pack_location()
        assert not isinstance(answer, atlas.Unresolved)
        assert answer.enabled is False
        stated = [
            c for c in answer.caveats if c.code == atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        ]
        assert stated
        assert stated[0].data["count"] == "1"
        assert stated[0].data["dir"] == gamesettings

    def test_pcsx2_says_nothing_about_a_per_game_layer_that_is_not_there(self):
        rd = _retrodeck(
            {**self.BASE, PCSX2_INI_PATH: "[EmuCore/GS]\nLoadTextureReplacements = false\n"},
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        answer = rd.emulators_for("ps2").entries[0].texture_pack_location()
        assert not isinstance(answer, atlas.Unresolved)
        assert atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT not in [
            c.code for c in answer.caveats
        ]
        assert atlas.CAVEAT_PER_GAME_LAYER_UNREAD not in [c.code for c in answer.caveats]

    def test_pcsx2_a_per_game_layer_that_cannot_be_read_is_not_an_absent_one(self):
        # Silence here means "this answer holds for every game", so answering
        # an unreadable directory the way an empty one is answered claims
        # exactly what the failed listing never established.
        gamesettings = (
            f"{HOME}/.var/app/net.retrodeck.retrodeck/config/PCSX2/gamesettings"
        )
        rd = _retrodeck(
            {**self.BASE, PCSX2_INI_PATH: "[EmuCore/GS]\nLoadTextureReplacements = false\n"},
            dirs=["/mnt/sd/retrodeck/saves", gamesettings],
            unlistable=[gamesettings],
        )
        answer = rd.emulators_for("ps2").entries[0].texture_pack_location()
        assert not isinstance(answer, atlas.Unresolved)
        stated = [c for c in answer.caveats if c.code == atlas.CAVEAT_PER_GAME_LAYER_UNREAD]
        assert stated
        assert stated[0].data["dir"] == gamesettings
        # Section-qualified, because the section is what decides whether the
        # layer reaches the key at all: [EmuCore/GS] is read through
        # Pcsx2Config::LoadSave on the layered interface, while every [Folders]
        # key goes through EmuFolders::LoadConfig on the base layer alone.
        assert stated[0].data["key"] == ("[EmuCore/GS] LoadTextureReplacements",)
        # Not the sibling that asserts they exist, and not silence.
        assert atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT not in [
            c.code for c in answer.caveats
        ]

    @pytest.mark.parametrize("value", ["maybe", "truthy", "2", "sure"])
    def test_pcsx2_a_switch_value_the_emulator_rejects_is_stated(self, value):
        # GetBoolValue leaves the caller's variable untouched, so the compiled
        # default keeps governing — the setting does not become false, and the
        # save route says so in a reading this answer has no room for.
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: f"[EmuCore/GS]\nLoadTextureReplacements = {value}\n",
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        answer = rd.emulators_for("ps2").entries[0].texture_pack_location()
        assert not isinstance(answer, atlas.Unresolved)
        stated = [c for c in answer.caveats if c.code == atlas.CAVEAT_CFG_VALUE_REJECTED]
        assert stated
        assert stated[0].data["value"] == value
        assert stated[0].data["key"] == "EmuCore/GS/LoadTextureReplacements"
        # The compiled default is false, and that is what governs — the caveat
        # is what keeps it from reading as a key nobody wrote.
        assert answer.enabled is False

    @pytest.mark.parametrize("value", ["1", "true", "off", "disabled"])
    def test_pcsx2_a_switch_value_the_emulator_reads_is_not_stated_as_rejected(self, value):
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: f"[EmuCore/GS]\nLoadTextureReplacements = {value}\n",
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        answer = rd.emulators_for("ps2").entries[0].texture_pack_location()
        assert not isinstance(answer, atlas.Unresolved)
        assert atlas.CAVEAT_CFG_VALUE_REJECTED not in [c.code for c in answer.caveats]

    def test_pcsx2_an_unset_switch_is_not_stated_as_rejected(self):
        # An absent key is not a rejected value: nothing was written there.
        rd = _retrodeck(
            {**self.BASE, PCSX2_INI_PATH: "[Folders]\nTextures = /mnt/sd/tex\n"},
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        answer = rd.emulators_for("ps2").entries[0].texture_pack_location()
        assert not isinstance(answer, atlas.Unresolved)
        assert atlas.CAVEAT_CFG_VALUE_REJECTED not in [c.code for c in answer.caveats]

    @pytest.mark.parametrize(
        "stem,expected",
        [
            ("Rock*Star", "Rock_Star_1.mcd"),
            ("Vol: Two", "Vol: Two_1.mcd"),
            ("A<B>C", "A<B>C_1.mcd"),
        ],
    )
    def test_duckstation_sanitizes_a_file_title_the_linux_way(self, stem, expected):
        # The Linux arm of FileSystemCharacterIsSane rejects '/' and '*' only;
        # ':' is macOS and the angle brackets are Windows.
        rd = _retrodeck(
            {
                **self.BASE,
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = PerGameFileTitle\nCard2Type = None\n"
                    "Directory = /mnt/sd/memcards\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/memcards"],
        )
        p = rd.emulators_for("psx").entries[0].savefile_location(
            content_path=f"/mnt/sd/roms/psx/{stem}.chd"
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.files == (expected,)

    def test_duckstation_two_per_game_slots_state_both_holes_once(self):
        p = self._answer(
            "psx",
            files={
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = PerGameTitle\n"
                    "Card2Type = PerGameFileTitle\nDirectory = /mnt/sd/memcards\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.needs == ("save_id", "rom_stem")

    def test_pcsx2_defaults_without_an_ini_answer_the_dataroot_memcards(self):
        # One DataRoot spelling on Linux — the config side either way
        # (Pcsx2Config.cpp:2197-2217) — so no ini still answers one tree.
        p = self._answer("ps2")
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir.endswith("/config/PCSX2/memcards")
        assert p.file_set.files == ("Mcd001.ps2", "Mcd002.ps2")
        assert p.granularity is not None
        assert p.granularity.mode == "file+file"

    # A multitap slot needs BOTH switches (#315): its own [MemoryCards] enable
    # and the [Pad] switch for its port. The three tests below are the three
    # arrangements of those two — both on, the tap missing, the slot missing.
    _MULTITAP_BASE = (
        "[Folders]\nMemoryCards = /mnt/sd/memcards\n"
        "[MemoryCards]\nSlot1_Enable = true\nSlot1_Filename = Mcd001.ps2\n"
        "Slot2_Enable = false\n"
    )

    def test_pcsx2_an_enabled_multitap_slot_joins_the_answer(self):
        # The input gained the [Pad] line this fixture always needed to mean
        # what its name says: before #315 the slot joined on its own enable
        # alone, which is the card the emulator would not have opened.
        p = self._answer(
            "ps2",
            files={
                PCSX2_INI_PATH: (
                    f"{self._MULTITAP_BASE}Multitap1_Slot2_Enable = true\n"
                    "[Pad]\nMultitapPort1 = true\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.files == ("Mcd001.ps2", "Mcd-Multitap1-Slot02.ps2")
        assert p.granularity is not None
        assert p.granularity.mode == "file+off+file"

    def test_pcsx2_a_multitap_slot_without_its_tap_holds_no_card(self):
        # FileMemoryCard::Open skips it (MemoryCardFile.cpp:271-277) and the
        # game cannot address it at all — MultitapProtocol::Select refuses to
        # move off slot 0 with the tap absent (MultitapProtocol.cpp:41-60).
        p = self._answer(
            "ps2",
            files={PCSX2_INI_PATH: f"{self._MULTITAP_BASE}Multitap1_Slot2_Enable = true\n"},
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.files == ("Mcd001.ps2",)
        assert p.granularity is not None
        assert p.granularity.mode == "file+off"
        # Not listed — and told apart from a slot nobody configured, because
        # both switches that decided it travel as readings.
        keys = [r.key for r in p.granularity.readings]
        assert "Multitap1_Slot2_Enable" in keys
        assert "MultitapPort1" in keys
        assert "MultitapPort2" not in keys  # port 2 had no say; it stays silent

    def test_pcsx2_a_tap_without_an_enabled_slot_adds_nothing(self):
        # The other direction: the tap is on and no multitap slot is enabled,
        # so there is no card to list and nothing for the pad switch to decide.
        p = self._answer(
            "ps2",
            files={PCSX2_INI_PATH: f"{self._MULTITAP_BASE}[Pad]\nMultitapPort1 = true\n"},
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.files == ("Mcd001.ps2",)
        assert p.granularity is not None
        assert p.granularity.mode == "file+off"
        assert [r.key for r in p.granularity.readings if r.key.startswith("MultitapPort")] == []

    def test_pcsx2_an_empty_filename_empties_the_slot(self):
        p = self._answer(
            "ps2",
            files={
                PCSX2_INI_PATH: (
                    "[Folders]\nMemoryCards = /mnt/sd/memcards\n"
                    "[MemoryCards]\nSlot1_Enable = true\nSlot1_Filename =\n"
                    "Slot2_Enable = false\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.groups == ()
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_WRITES_DISCARDED]
        assert stated
        assert p.granularity is not None
        assert p.granularity.mode == "empty+off"

    def test_pcsx2_with_an_unreadable_ini_refuses(self):
        p = self._answer("ps2", files={PCSX2_INI_PATH: {"status": "unreadable"}})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE

    def _melonds(self, files=None, content_path=None):
        rd = _retrodeck({**self.BASE, **(files or {})}, dirs=["/mnt/sd/retrodeck/saves"])
        entry = rd.emulators_for("nds").entries[0]
        return entry.savefile_location(content_path=content_path)

    def test_melonds_answers_the_configured_save_directory(self):
        p = self._melonds(
            {MELONDS_TOML_PATH: '[Instance0]\nSaveFilePath = "/mnt/sd/retrodeck/saves/nds/melonds"\n'}
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/retrodeck/saves/nds/melonds"
        assert p.file_set.files == ("<rom_stem>.sav",)
        assert p.needs == ("rom_stem",)
        assert p.granularity is not None
        assert p.granularity.value == atlas.GRANULARITY_PER_GAME_FILE
        assert p.granularity.mode == "save-file-path"

    def test_melonds_fills_the_stem_when_content_is_named(self):
        p = self._melonds(
            {MELONDS_TOML_PATH: '[Instance0]\nSaveFilePath = "/mnt/sd/retrodeck/saves/nds/melonds/"\n'},
            content_path="/mnt/sd/retrodeck/roms/nds/Some Game.nds",
        )
        assert not isinstance(p, atlas.Unresolved)
        # The trailing separator comes off the way getAssetPath trims it.
        assert p.dir == "/mnt/sd/retrodeck/saves/nds/melonds"
        assert p.file_set.files == ("Some Game.sav",)
        assert p.needs == ()

    def test_melonds_archive_content_keeps_the_hole_open(self):
        # The save is named after the file INSIDE the archive
        # (EmuInstance.cpp:1846-1848) — the zip's own stem must not be stated.
        p = self._melonds(
            {MELONDS_TOML_PATH: '[Instance0]\nSaveFilePath = "/mnt/sd/retrodeck/saves/nds/melonds"\n'},
            content_path="/mnt/sd/retrodeck/roms/nds/Some Game.zip",
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.files == ("<rom_stem>.sav",)
        assert p.needs == ("rom_stem",)
        stated = [
            c for c in p.caveats if c.code == atlas.CAVEAT_FILENAMES_CONTENT_CONDITIONAL
        ]
        assert stated
        assert "archive" in stated[0].message

    def test_melonds_empty_save_path_lands_beside_the_rom(self):
        p = self._melonds({MELONDS_TOML_PATH: '[Instance0]\nSaveFilePath = ""\n'})
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == "content_directory"
        assert p.dir == "<content_dir>"
        assert p.needs == ("content_dir", "rom_stem")

    def test_melonds_empty_save_path_with_content_names_the_roms_directory(self):
        p = self._melonds(
            {MELONDS_TOML_PATH: '[Instance0]\nSaveFilePath = ""\n'},
            content_path="/mnt/sd/retrodeck/roms/nds/Some Game.nds",
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == "content_directory"
        assert p.dir == "/mnt/sd/retrodeck/roms/nds"
        assert p.file_set.files == ("Some Game.sav",)
        assert p.needs == ()

    def test_melonds_unparseable_toml_is_factory_defaults_not_the_legacy_file(self):
        # melonDS catches the syntax error and keeps an empty table
        # (Config.cpp:796-803) — it never steps to melonDS.ini, so a legacy
        # value beside a broken TOML must NOT govern.
        p = self._melonds(
            {
                MELONDS_TOML_PATH: "[Instance0\nnot toml",
                MELONDS_INI_PATH: "SaveFilePath=/mnt/sd/elsewhere\n",
            }
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == "content_directory"
        assert p.granularity is not None
        assert "factory defaults" in p.granularity.readings[0].provenance

    def test_melonds_missing_toml_reads_the_legacy_ini(self):
        # The built-in migration: 1.1 reads the pre-1.0 file line by line
        # while no TOML exists (Config.cpp:785-795).
        p = self._melonds({MELONDS_INI_PATH: "SaveFilePath=/mnt/sd/legacy/saves\n"})
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/legacy/saves"
        assert p.granularity is not None
        assert p.granularity.readings[0].options_file == MELONDS_INI_PATH

    def test_melonds_with_neither_config_lands_beside_the_rom(self):
        p = self._melonds()
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == "content_directory"
        assert p.granularity is not None
        assert p.granularity.readings[0].options_file is None

    def test_melonds_relative_save_path_is_the_launchs_working_directory(self):
        # getAssetPath composes the value verbatim and the process opens it —
        # a relative value anchors at the launch's cwd, not anywhere atlas
        # could read.
        p = self._melonds({MELONDS_TOML_PATH: '[Instance0]\nSaveFilePath = "saves"\n'})
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == "working_directory"
        assert p.dir == "<cwd>/saves"
        assert p.needs == ("cwd", "rom_stem")
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_DIR_LAUNCH_DEPENDENT]
        assert stated

    @pytest.mark.parametrize(
        "name,expected",
        [
            ("Some Game.nds", "Some Game.sav"),
            ("Some.Game.v1.nds", "Some.Game.v1.sav"),
            ("noextension", "noextension.sav"),
            # All extension and no base: getAssetPath writes "firmware" where
            # the stem would go (EmuInstance.cpp:473-476), which this mirrors
            # rather than repairs.
            (".nds", "firmware.sav"),
        ],
    )
    def test_melonds_names_the_save_after_the_loaded_files_stem(self, name, expected):
        p = self._melonds(
            {MELONDS_TOML_PATH: '[Instance0]\nSaveFilePath = "/mnt/sd/saves"\n'},
            content_path=f"/mnt/sd/retrodeck/roms/nds/{name}",
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.files == (expected,)

    def test_melonds_with_an_unreadable_toml_refuses(self):
        p = self._melonds({MELONDS_TOML_PATH: {"status": "unreadable"}})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE


PER_USER_ESDE = (
    '<?xml version="1.0"?><systemList>'
    "<system><name>psvita</name><path>%ROMPATH%/psvita</path><extension>.psvita</extension>"
    '<command label="Vita3K (Standalone)">%EMULATOR_VITA3K% -r %INJECT%=%BASENAME%.psvita'
    "</command></system>"
    "<system><name>ps3</name><path>%ROMPATH%/ps3</path><extension>.ps3</extension>"
    '<command label="RPCS3 (Standalone)">%EMULATOR_RPCS3% %ROM%</command></system>'
    "</systemList>"
)
VITA3K_CONFIG_YML = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/Vita3K/config.yml"
# The release a RetroDECK deploy names beside the Vita3K binary, which decides
# which build's rule picks the user (vita3k/component_recipe.json writes it).
VITA3K_COMPONENT_VERSION = (
    "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/retrodeck/"
    "components/vita3k/component_version"
)
RPCS3_VFS_YML = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/rpcs3/vfs.yml"
# Where the compiled default drive puts the first user's saves: $(EmulatorDir)
# is empty, which means the emulator's own config directory (get_emu_dir,
# system_utils.cpp:148-152, called at System.cpp:450 and passed at :537 into
# vfs_config.cpp:52 at build d5213de6; the default itself vfs_config.h:13).
RPCS3_DEFAULT_SAVEDATA = (
    f"{HOME}/.var/app/net.retrodeck.retrodeck/config/rpcs3/dev_hdd0/home/00000001/savedata"
)
# The file GetUserAccounts asks for below each user home (user_account.cpp:57-60
# at build d5213de6); an RPCS3 that has run writes it itself (System.cpp:671).
RPCS3_HOME = "/mnt/sd/hdd/home"
RPCS3_LOCALUSERNAME = f"{RPCS3_HOME}/00000001/localusername"
RPCS3_USER_UNRECORDED = atlas.REASON_ACTIVE_USER_UNRECORDED
# The two shapes _rpcs3_listing_claim gives the sentence: the whole account
# list where every entry found was decided, and the narrower claim where one
# was not.
RPCS3_WHOLE_LIST_CLAIM = "every user account RPCS3 itself would list is stated"
RPCS3_PART_LIST_CLAIM = (
    "the user accounts stated are the ones established here rather than every "
    "account RPCS3 itself would list"
)
IDLESS_USER_XML = '<?xml version="1.0"?>\n<user/>\n'
VITA3K_NOT_SET_UP = atlas.REASON_CONFIGURED_USER_NOT_SET_UP
VITA3K_TREE_NAMED = atlas.REASON_CONFIGURED_USER_TREE_NAMED
VITA3K_REACH_UNESTABLISHED = atlas.REASON_CONFIGURED_USER_REACH_UNESTABLISHED
VITA3K_UNSET_ID_LISTED = atlas.REASON_UNSET_USER_ID_IS_LISTED
VITA3K_NO_PRESELECTION = atlas.REASON_NO_USER_PRESELECTED
# The tree the user keyed by the empty id writes to: that id composes no
# segment of its own, so the user root itself carries the savedata directory.
VITA3K_EMPTY_ID_SAVEDATA = "/mnt/sd/vita/ux0/user/savedata"
# The tree the user keyed by the id a null-node user-id states writes to: that
# id is four letters like any other, so it is a segment of the path.
VITA3K_NULL_ID_SAVEDATA = "/mnt/sd/vita/ux0/user/null/savedata"
# The id yaml-cpp hands the emulator for a user-id stated as a null node, and
# the config.yml that states it with nothing after the colon.
VITA3K_NULL_ID = "null"
VITA3K_VALUELESS_ID_CONFIG = "pref-path: /mnt/sd/vita\nuser-id:\n"
# Every spelling of that node, each as a config.yml states it: the five plain
# scalars IsNullString folds (null.cpp:13-16 at external/yaml-cpp@2f86d137),
# which reach one id because the string conversion answers them all alike.
VITA3K_NULL_NODE_CONFIGS = {
    "nothing-after-the-colon": VITA3K_VALUELESS_ID_CONFIG,
    "a-tilde": "pref-path: /mnt/sd/vita\nuser-id: ~\n",
    "the-word-null": "pref-path: /mnt/sd/vita\nuser-id: null\n",
    "the-word-Null": "pref-path: /mnt/sd/vita\nuser-id: Null\n",
    "the-word-NULL": "pref-path: /mnt/sd/vita\nuser-id: NULL\n",
}
VITA3K_EMPTY_VALUE_ID_CONFIG = 'pref-path: /mnt/sd/vita\nuser-id: ""\n'
# The sentence an unset user-id used to earn whatever the tree held under the
# empty id, kept here as the thing the new states must NOT say.
VITA3K_NOTHING_PRESELECTS = "nothing preselects a user"
VITA3K_HIDDEN_SAVEDATA = "/mnt/sd/vita/ux0/user/.hidden/savedata"
VITA3K_USER_00_XML = "/mnt/sd/vita/ux0/user/00/user.xml"
NO_LISTED_USER = atlas.REASON_NO_LISTED_USER_ACCOUNT


class _HalfBlind(FixtureMachine):
    """The hidden-name glob comes back short, the wildcard one does not.

    A listing of one root — which is what ``_per_user_listing`` makes — cannot
    carry matches and an unreadable place at once in a fixture, which is why
    this is a class: a root in ``unlistable`` or in ``inaccessible`` answers
    incomplete with no matches at all, and an inaccessible entry below a
    listable root leaves the listing complete. The resolver reaches the shape
    anyway, by the two routes ``_per_user_savedata_placement`` sets out, so a
    machine that shortens one of the two globs is what states it here.
    """

    def glob(self, pattern: str) -> GlobResult:
        result = super().glob(pattern)
        if pattern.endswith("/.*"):
            return GlobResult(GLOB_INCOMPLETE, result.matches, (pattern[:-3],))
        return result


class TestTheUserAPerUserTreeWouldOpen:
    """Which user account answers, and what each configuration actually says.

    The two emulators reach the same shape — one group per user directory the
    survey keeps — from opposite facts. RPCS3 records the running user nowhere
    and lists an account by its name and a localusername file; Vita3K records
    it as ``user-id``, states every directory, and leaves only *whether a
    launch honours the record* to the launch. The answer used to tell RPCS3's
    story for both, and to list neither the way the emulators do.
    """

    BASE = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n',
        DOLPHIN_ESDE: PER_USER_ESDE,
        # Build 3996, whose rule every test in this class was written against.
        VITA3K_COMPONENT_VERSION: "3996\n",
    }

    def _answer(self, system, files=None, dirs=(), **kwargs):
        rd = _retrodeck(
            {**self.BASE, **(files or {})},
            dirs=["/mnt/sd/retrodeck/saves", *dirs],
            **kwargs,
        )
        return rd.emulators_for(system).entries[0].savefile_location()

    def _user_caveat(self, placement):
        stated = [c for c in placement.caveats if c.code == atlas.CAVEAT_CORE_MODE_UNESTABLISHED]
        assert stated
        return stated[0]

    def _names_caveat(self, placement):
        # The caveat that carries the tree the answer names in its data, so a
        # test can hold the two against each other.
        stated = [c for c in placement.caveats if c.code == atlas.CAVEAT_FILE_NAMES_UNESTABLISHED]
        assert stated
        return stated[0]

    def _readings(self, placement):
        assert placement.granularity is not None
        return {r.key: r.value for r in placement.granularity.readings}

    def _provenance(self, placement):
        assert placement.granularity is not None
        return {r.key: r.provenance for r in placement.granularity.readings}

    # A file the scalar reader refuses whole, one per refusal code it answers
    # with. Both per-user emulators read their configuration through that
    # reader, so each refusal reaches a client as this code's ``reason``.
    _WHOLE_FILE_REFUSALS = {
        "second-document": "pref-path: /mnt/sd/vita\n---\npref-path: /elsewhere\n",
        "anchor-or-alias": "pref-path: &here /mnt/sd/vita\n",
        "tag": "pref-path: !!str /mnt/sd/vita\n",
        "not-a-flat-mapping": "pref-path: /mnt/sd/vita\n  stray\n",
        "substitution-unknown": "pref-path: $(NoSuchName)/vita\n",
    }

    @pytest.mark.parametrize("refusal", sorted(_WHOLE_FILE_REFUSALS))
    def test_a_construct_the_reader_refuses_names_itself_in_the_reason(self, refusal):
        """The refusal code IS the reason — a client learns which construct stopped it.

        Asserted through the answer rather than through the reader, because
        the reader's vocabulary and this code's ``data["reason"]`` are the same
        vocabulary and nothing else holds them together.
        """
        outcome = self._answer("psvita", files={VITA3K_CONFIG_YML: self._WHOLE_FILE_REFUSALS[refusal]})
        assert isinstance(outcome, atlas.Unresolved)
        assert outcome.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE
        assert outcome.data["reason"] == refusal
        assert outcome.data["config"] == VITA3K_CONFIG_YML

    def test_a_substitution_that_never_settles_is_the_cycle_refusal(self):
        # RPCS3 is the emulator whose file substitutes, so the cycle bound is
        # reachable only there ($(EmulatorDir) is its own token).
        outcome = self._answer(
            # The lookup key is the whole token, the way RPCS3 spells
            # $(EmulatorDir) as a key of its own — so a cycle is two keys
            # naming each other.
            "ps3",
            files={RPCS3_VFS_YML: "/dev_hdd0/: $(A)\n$(A): $(B)\n$(B): $(A)\n"},
        )
        assert isinstance(outcome, atlas.Unresolved)
        assert outcome.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE
        assert outcome.data["reason"] == "substitution-cycle"

    def test_a_short_listing_does_not_let_the_recorded_user_take_the_headline(self):
        """A home a failed listing handed back is not a home found here.

        Two routes reach that state, both set out at
        ``_per_user_savedata_placement``: the user root is read once per glob
        pattern and a real machine reads it once per call, and ``Machine`` is
        a protocol whose ``GlobResult`` permits the shape outright. No fixture
        machine in the vector family states a one-root listing in that shape,
        so this test is what pins it.

        What must hold: the survey still lists every home the short listing did
        hand back — losing them would answer a narrower tree than was seen —
        while ``dir`` stays on the compiled stand-in, because the sentence
        beside it says the tree named is the one the emulator starts with and
        an answer must not contradict its own message.
        """
        root = "/mnt/sd/vita/ux0/user"
        machine = _HalfBlind(
            {
                **self.BASE,
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 05\n",
                f"{root}/00/user.xml": self._user_xml("00"),
                f"{root}/05/user.xml": self._user_xml("05"),
            },
            dirs=[
                "/mnt/sd/retrodeck/saves",
                f"{root}/00",
                f"{root}/00/savedata",
                f"{root}/05",
                f"{root}/05/savedata",
            ],
        )
        rd = atlas.detect(HOME, machine)[0]
        p = rd.emulators_for("psvita").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == f"{root}/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_USER_LISTING_UNESTABLISHED
        # Both homes still reach the caller, as trees and in the survey.
        assert caveat.data["users"] == ("00", "05")
        assert caveat.data["configured_user"] == "05"
        assert [g.dir for g in p.file_set.groups] == [
            f"{root}/00/savedata",
            f"{root}/05/savedata",
        ]
        assert any(c.code == atlas.CAVEAT_SAVE_DIR_UNLISTABLE for c in p.caveats)
        assert "the tree named is the one the emulator starts with" in caveat.message
        # And the sentence must not deny the homes the data beside it lists.
        assert "or none beyond those handed back is unknown here" in caveat.message

    def test_vita3k_a_short_listing_names_the_start_tree_over_the_listed_one(self):
        """Issue #382: the tree named and the sentence beside it say one thing.

        The machine above cannot tell the two apart — its first listed home is
        also Vita3K's stand-in, user 00 — so this one lists 05 alone. The
        sentence a short listing carries says the tree named is the one the
        emulator starts with, so ``dir`` is 00's tree, a directory this
        machine does not have; 05 was seen and stays a group of its own, and
        the caveat states the listing as unestablished.
        """
        root = "/mnt/sd/vita/ux0/user"
        machine = _HalfBlind(
            {
                **self.BASE,
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 05\n",
                f"{root}/05/user.xml": self._user_xml("05"),
            },
            dirs=["/mnt/sd/retrodeck/saves", f"{root}/05", f"{root}/05/savedata"],
        )
        rd = atlas.detect(HOME, machine)[0]
        p = rd.emulators_for("psvita").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == f"{root}/00/savedata"
        assert [g.dir for g in p.file_set.groups] == [f"{root}/05/savedata"]
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_USER_LISTING_UNESTABLISHED
        assert caveat.data["users"] == ("05",)
        # The record names a listed user — the shape that takes the headline
        # when the listing completes; a short listing establishes no user, so
        # it does not.
        assert caveat.data["configured_user"] == "05"
        assert "the tree named is the one the emulator starts with" in caveat.message
        assert self._names_caveat(p).data["dir"] == p.dir
        unlistable = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_DIR_UNLISTABLE]
        assert [c.data["path"] for c in unlistable] == [root]

    def test_rpcs3_a_short_listing_names_the_start_tree_over_the_listed_one(self):
        """Issue #382: the same rule, on the emulator that records no user.

        RPCS3 never sets a headline of its own, so a short listing carrying
        one home used to name that home while the sentence beside it claimed
        the tree named is the one the emulator starts with. The home listed
        here is 12345678, and the tree named is 00000001's.
        """
        machine = _HalfBlind(
            {
                **self.BASE,
                RPCS3_VFS_YML: "/dev_hdd0/: /mnt/sd/hdd/\n",
                f"{RPCS3_HOME}/12345678/localusername": "User",
            },
            dirs=["/mnt/sd/retrodeck/saves", f"{RPCS3_HOME}/12345678/savedata"],
        )
        rd = atlas.detect(HOME, machine)[0]
        p = rd.emulators_for("ps3").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == f"{RPCS3_HOME}/00000001/savedata"
        # The home the short listing did reach stays a group; the virtual
        # memory cards follow the user groups, as they always do.
        assert [g.dir for g in p.file_set.groups][0] == f"{RPCS3_HOME}/12345678/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_USER_LISTING_UNESTABLISHED
        assert caveat.data["users"] == ("12345678",)
        assert "the tree named is the one the emulator starts with" in caveat.message
        assert self._names_caveat(p).data["dir"] == p.dir
        unlistable = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_DIR_UNLISTABLE]
        assert [c.data["path"] for c in unlistable] == [RPCS3_HOME]

    def test_every_refusal_the_reader_answers_with_is_reachable_as_a_reason(self):
        # The pair above covers the vocabulary between them; this holds the
        # claim mechanical, so a refusal added to the reader cannot be added
        # unwitnessed. The two key reasons are not refusals of the reader's —
        # they say the file parsed and one key still settled nothing — and each
        # is reached by a test of its own. Nor is ``unparseable``: it is the
        # melonDS TOML's reason, a file no YAML read ever opens, and its own
        # vectors reach it.
        covered = {*self._WHOLE_FILE_REFUSALS, "substitution-cycle"}
        other_reasons = {atlas.REASON_KEY_UNREAD, atlas.REASON_KEY_REPEATED, atlas.REASON_UNPARSEABLE}
        assert covered == set(atlas.EMULATOR_CONFIG_UNREADABLE_REASONS) - other_reasons

    @staticmethod
    def _user_xml(user):
        return f'<?xml version="1.0" encoding="utf-8"?>\n<user id="{user}" name="deck"/>\n'

    def test_vita3k_states_the_user_its_config_records(self):
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
                "/mnt/sd/vita/ux0/user/00/user.xml": self._user_xml("00"),
                "/mnt/sd/vita/ux0/user/01/user.xml": self._user_xml("01"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert self._readings(p)["user-id"] == "01"
        assert self._user_caveat(p).data["configured_user"] == "01"
        # Every tree still answers: which user a launch opens is the launch's
        # business, and the caveat names the recorded one beside them.
        assert [g.dir for g in p.file_set.groups] == [
            "/mnt/sd/vita/ux0/user/00/savedata",
            "/mnt/sd/vita/ux0/user/01/savedata",
        ]

    def test_vita3k_headline_follows_the_recorded_users_tree(self):
        # A frontend launch names an app on the command line, and init_home
        # then reopens exactly the recorded user — so where the emulator's own
        # listing holds it (a directory whose user.xml answers to that id),
        # the headline is its tree, not the alphabetically first one. No
        # user-auto-connect required: the follow rides on the launch, which is
        # how both frontends launch.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
                "/mnt/sd/vita/ux0/user/00/user.xml": self._user_xml("00"),
                "/mnt/sd/vita/ux0/user/01/user.xml": self._user_xml("01"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/01/savedata"
        assert p.physical_dir is None
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_CONFIGURED_USER_TREE_NAMED
        assert caveat.data["configured_user"] == "01"
        # And the sentence opens with how the file states that id: a value is
        # recorded here, which is not what a key stated with no value does.
        assert caveat.message.startswith('config.yml records user-id "01" ')
        # The groups stay every tree found, in order — the headline moved, the
        # survey did not.
        assert [g.dir for g in p.file_set.groups] == [
            "/mnt/sd/vita/ux0/user/00/savedata",
            "/mnt/sd/vita/ux0/user/01/savedata",
        ]
        # The names caveat talks about the headline tree.
        names = [c for c in p.caveats if c.code == atlas.CAVEAT_FILE_NAMES_UNESTABLISHED]
        assert names[0].data["dir"] == "/mnt/sd/vita/ux0/user/01/savedata"

    def test_vita3k_the_identity_outranks_the_directory_name(self):
        # get_users_list keys a user by its user.xml's id attribute, the
        # directory name only standing in where the file carries none — and
        # io.user_id becomes that key, so the savedata path composes from the
        # identity. A directory 00 answering to id 01 means the launch opens
        # 01 and writes ux0/user/01/savedata, a tree the first save creates.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
                "/mnt/sd/vita/ux0/user/00/user.xml": self._user_xml("01"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/01/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_CONFIGURED_USER_TREE_NAMED
        # The survey still states what is on disk: 00's tree, nothing else.
        assert [g.dir for g in p.file_set.groups] == ["/mnt/sd/vita/ux0/user/00/savedata"]

    def test_vita3k_a_directory_without_user_xml_is_not_a_set_up_user(self):
        # The directory exists and holds saves, but get_users_list skips a
        # directory whose user.xml does not load — it is no user the emulator
        # lists, so it is stated as skipped and not as a group. Nothing else is
        # listed, so the reason is the survey's, the tree named is the
        # stand-in — which spells the same path as the skipped directory
        # here — and the sentence still says the recorded user is not set up.
        p = self._answer(
            "psvita",
            files={VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 00\n"},
            dirs=["/mnt/sd/vita/ux0/user/00/savedata"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == NO_LISTED_USER
        assert caveat.data["configured_user"] == "00"
        assert caveat.data["skipped"] == ("00",)
        assert "has no user.xml" in caveat.message
        assert "stated as that rather than as a user found here" in caveat.message
        assert [g.dir for g in p.file_set.groups] == ["/mnt/sd/vita/ux0/user/00/savedata"]

    def test_vita3k_an_unreadable_user_xml_leaves_the_listing_unestablished(self):
        # Vita3K skips a user.xml that fails to load, but a file atlas cannot
        # read is not known to fail for the emulator — whether the directory
        # is a user it lists is unknowable, so it is neither a group nor
        # skipped: unestablished names it, and with a listed sibling the
        # reason is the recorded user's.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
                "/mnt/sd/vita/ux0/user/00/user.xml": {"status": "unreadable"},
                "/mnt/sd/vita/ux0/user/02/user.xml": self._user_xml("02"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/02"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/02/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_CONFIGURED_USER_SETUP_UNESTABLISHED
        assert caveat.data["configured_user"] == "01"
        assert caveat.data["users"] == ("02",)
        assert caveat.data["unestablished"] == ("00",)
        assert "skipped" not in caveat.data
        assert "could not be read" in caveat.message

    def test_vita3k_an_unreadable_user_xml_alone_leaves_the_survey_open(self):
        # The same file with no listed sibling: nothing is listed, so the
        # reason is the survey's own — not "no user directory was found",
        # which would be false, and not the emulator's skip, which is not
        # known.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
                "/mnt/sd/vita/ux0/user/00/user.xml": {"status": "unreadable"},
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_LISTED_USER_ACCOUNT_UNESTABLISHED
        assert caveat.data["unestablished"] == ("00",)
        # The opening clause must not assert the negative its own reason
        # marks unestablished — "no directory here is a user" would be false
        # of exactly the directory the tail goes on to name as unsettled.
        assert (
            "whether any directory here is a user Vita3K would list is not established"
            in caveat.message
        )
        assert "no directory here is a user Vita3K would list;" not in caveat.message

    def test_vita3k_a_mix_of_skipped_and_unestablished_directories_says_which_is_unsettled(self):
        # One directory is the emulator's own skip, the other is atlas's own
        # unestablished — neither is listed, and the opening clause has to
        # speak to the unsettled one rather than claim the whole tree empty.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                "/mnt/sd/vita/ux0/user/01/user.xml": {"status": "unreadable"},
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_LISTED_USER_ACCOUNT_UNESTABLISHED
        assert caveat.data["skipped"] == ("00",)
        assert caveat.data["unestablished"] == ("01",)
        assert (
            "whether any directory here is a user Vita3K would list is not established"
            in caveat.message
        )

    def test_vita3k_an_unprovisioned_directory_of_the_recorded_name_does_not_attract_the_headline(
        self,
    ):
        # The witness the single-user fixtures cannot be: with a listed user
        # and the recorded one not set up, follow-vs-stay is observable — a
        # resolver that follows the directory name alone names 01's tree here,
        # and only the user.xml check keeps the headline at the first listed.
        # The unprovisioned directory is skipped, not a group.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00/savedata", "/mnt/sd/vita/ux0/user/01/savedata"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_NOT_SET_UP
        assert caveat.data["configured_user"] == "01"
        assert caveat.data["users"] == ("00",)
        assert caveat.data["skipped"] == ("01",)

    def test_vita3k_the_identity_fallback_is_the_directory_stem(self):
        # An id-less user.xml keys the user by the directory's stem, not its
        # whole name — upstream takes path.stem() (get_users_list,
        # user_management.cpp:97), so a directory 01.bak answers to 01 and the
        # recorded 01 is listed, its tree composed from the identity.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
                "/mnt/sd/vita/ux0/user/01.bak/user.xml": '<?xml version="1.0"?>\n<user/>\n',
            },
            dirs=["/mnt/sd/vita/ux0/user/01.bak"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/01/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_CONFIGURED_USER_TREE_NAMED
        assert [g.dir for g in p.file_set.groups] == ["/mnt/sd/vita/ux0/user/01.bak/savedata"]

    def test_vita3k_the_stem_cuts_at_the_rightmost_period_like_the_filesystem(self):
        # The stem is boost::filesystem's path::stem — fs is boost
        # (util/fs.h:20,30) — and both of boost's stems cut at the rightmost
        # period where that period does not lead the name (stem_v3,
        # path.cpp:824-834; stem_v4, :836-846), so a directory ..bak answers
        # to "." under either. A reader that skips the whole leading run of
        # periods would say ..bak, and with ..bak recorded would headline its
        # tree as the recorded user's. The survey reaches the name the way the
        # emulator's directory_iterator does, so the mirror is pinned where it
        # acts.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: ..bak\n",
                "/mnt/sd/vita/ux0/user/..bak/user.xml": IDLESS_USER_XML,
            },
            dirs=["/mnt/sd/vita/ux0/user/..bak"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_NOT_SET_UP
        assert 'answers to id "." instead' in caveat.message
        assert [g.dir for g in p.file_set.groups] == ["/mnt/sd/vita/ux0/user/..bak/savedata"]

    def test_vita3k_a_leading_period_stem_keeps_the_period(self):
        # .hidden.bak stems to .hidden under either of boost's stems, because
        # the cut falls at a period that does not lead the name: stem_v3 erases
        # from the rightmost period (path.cpp:824-834) and stem_v4 erases from
        # the same one, guarding only a period at position 0 (:836-846). So the
        # recorded .hidden is listed here whichever the emulator compiles, and
        # the headline composes from the id. The name where they part is
        # .hidden, which the test below holds.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: .hidden\n",
                "/mnt/sd/vita/ux0/user/.hidden.bak/user.xml": IDLESS_USER_XML,
            },
            dirs=["/mnt/sd/vita/ux0/user/.hidden.bak"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == VITA3K_HIDDEN_SAVEDATA
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_TREE_NAMED
        assert [g.dir for g in p.file_set.groups] == ["/mnt/sd/vita/ux0/user/.hidden.bak/savedata"]

    def test_vita3k_a_leading_period_user_directory_is_listed_under_the_empty_id(self):
        # directory_iterator returns .hidden like any other name (get_users_list,
        # user_management.cpp:87), and an id-less user.xml keys it by its stem
        # (:97) — which for this one shape, a leading period with no later one,
        # is the empty string: the build compiles stem_v3, which erases from
        # the rightmost period wherever it falls (path.cpp:824-834). The
        # directory is listed all the same, under that key — gui.users is a
        # std::map<std::string, User> (state.h:304) and :100 takes the empty
        # string like any other — so it stays a group of its own. What it is
        # not is a user answering to ".hidden": init_home asks
        # gui.users.contains(cfg.user_id) (gui.cpp:689), and no key spells
        # that, so the record moves nothing and the user manager opens.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: .hidden\n",
                "/mnt/sd/vita/ux0/user/.hidden/user.xml": IDLESS_USER_XML,
                "/mnt/sd/vita/ux0/user/00/user.xml": self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/.hidden", "/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        # The first listed tree, which is what a headline-less answer names —
        # not the recorded user's, which is what it named while the mirror was
        # stem_v4 and the same directory answered to ".hidden".
        assert p.dir == VITA3K_HIDDEN_SAVEDATA
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_NOT_SET_UP
        assert "it answers to the empty id instead" in caveat.message
        assert caveat.data["users"] == (".hidden", "00")

    def test_vita3k_an_id_attribute_stated_empty_is_a_key_and_not_a_missing_one(self):
        # The second road to the empty id, and the one that did not wait for
        # stem_v3: pugixml's attribute test asks whether the attribute exists,
        # not whether it says anything (user_management.cpp:94-95), so
        # <user id=""/> keys the empty string and the directory is listed under
        # it. A record naming the directory misses it exactly as above.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 00\n",
                VITA3K_USER_00_XML: '<?xml version="1.0"?>\n<user id=""/>\n',
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_NOT_SET_UP
        assert "it answers to the empty id instead" in caveat.message
        assert caveat.data["users"] == ("00",)

    # The two roads a directory takes to the empty id, each with the key
    # absent: an id attribute stated empty (user_management.cpp:94-95) and a
    # name stem_v3 cuts away whole (:97). What follows is the same either way,
    # because gui.users holds one key for both.
    _EMPTY_ID_ROADS = {
        "an-id-attribute-stated-empty": ("00", '<?xml version="1.0"?>\n<user id=""/>\n'),
        "a-name-the-stem-cuts-away": (".hidden", IDLESS_USER_XML),
    }

    @pytest.mark.parametrize("road", sorted(_EMPTY_ID_ROADS))
    def test_vita3k_an_unset_user_id_is_the_empty_id_a_directory_is_listed_under(self, road):
        # cfg.user_id is an empty std::string when config.yml records nothing
        # (config.h:189), and init_home asks gui.users.contains(cfg.user_id)
        # (gui.cpp:689) — so a directory listed under the empty id IS the user
        # a command-line launch reopens, and the user manager does not open.
        directory, user_xml = self._EMPTY_ID_ROADS[road]
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                f"/mnt/sd/vita/ux0/user/{directory}/user.xml": user_xml,
            },
            dirs=[f"/mnt/sd/vita/ux0/user/{directory}"],
        )
        assert not isinstance(p, atlas.Unresolved)
        # The tree is the user root itself: io.user_id becomes the gui.users
        # key (user_management.cpp:227) and boost appends an empty component by
        # appending nothing, separator included, so the id contributes no
        # segment to the path init_savedata_app_path composes (io.cpp:136-143).
        assert p.dir == VITA3K_EMPTY_ID_SAVEDATA
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_UNSET_ID_LISTED
        assert caveat.data["users"] == (directory,)
        # And the state it replaces is not also stated: the sentence that said
        # the user manager opens is the defect this branch exists to remove.
        assert VITA3K_NOTHING_PRESELECTS not in caveat.message
        # And the sentence names the same tree the answer does, rather than
        # leaving a client to infer it from the directory that was listed.
        assert f"land in {VITA3K_EMPTY_ID_SAVEDATA}" in caveat.message

    def test_vita3k_a_user_id_stated_as_an_empty_value_names_the_id_it_states(self):
        # The record's own spelling of the empty id: `user-id: ""` is a value
        # and it is empty, which is the id the emulator starts from
        # (config.h:189) — so it reaches the state an unset key reaches, and
        # the reading says the file states it rather than calling a stated key
        # unset. The key stated with NO value is a different id and is below.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: VITA3K_EMPTY_VALUE_ID_CONFIG,
                VITA3K_USER_00_XML: '<?xml version="1.0"?>\n<user id=""/>\n',
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == VITA3K_EMPTY_ID_SAVEDATA
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_UNSET_ID_LISTED
        assert caveat.data["configured_user"] == ""
        assert self._readings(p)["user-id"] == ""
        assert 'states user-id as the empty value ""' in caveat.message
        # And the reading's own provenance names the value the file states
        # instead of calling a stated key unset, which is what it said before.
        assert self._provenance(p)["user-id"] == (
            'config.yml states user-id as the empty value "" — the id the emulator starts '
            "from is that same empty one (config.h:189)"
        )

    # The two roads a directory takes to the id "null", which is the id a
    # user-id stated with no value hands init_home: a user.xml stating it
    # (user_management.cpp:94-95) and a directory of that name with no id to
    # state, whose stem is the key (:97). What follows is the same either way,
    # because gui.users holds one key for both.
    _NULL_ID_ROADS = {
        "a-directory-named-null": (VITA3K_NULL_ID, IDLESS_USER_XML),
        "an-id-attribute-stating-null": ("00", '<?xml version="1.0"?>\n<user id="null"/>\n'),
    }

    @pytest.mark.parametrize("spelling", sorted(VITA3K_NULL_NODE_CONFIGS))
    @pytest.mark.parametrize("road", sorted(_NULL_ID_ROADS))
    def test_vita3k_a_user_id_stated_as_a_null_node_is_the_id_null(self, road, spelling):
        # yaml-cpp converts a null node to a std::string as the literal "null"
        # (as_if<std::string, void>, impl.h:145-146 at external/yaml-cpp@2f86d137),
        # and user-id is a std::string (config.h:189) — so init_home asks
        # gui.users.contains("null") and a directory listed under that id is
        # the user a command-line launch reopens. Both roads to that key, the
        # id attribute and the directory name's stem, are here, and so is
        # every spelling of the node: only the valueless one folded before, so
        # ~, Null and NULL reached ids the emulator never looks up, and the
        # word null reached the right one as the text it is rather than as the
        # node it states.
        directory, user_xml = self._NULL_ID_ROADS[road]
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: VITA3K_NULL_NODE_CONFIGS[spelling],
                f"/mnt/sd/vita/ux0/user/{directory}/user.xml": user_xml,
            },
            dirs=[f"/mnt/sd/vita/ux0/user/{directory}"],
        )
        assert not isinstance(p, atlas.Unresolved)
        # The tree composes from the identity, not from the directory the file
        # sits in (io.user_id is the gui.users key, user_management.cpp:227).
        assert p.dir == VITA3K_NULL_ID_SAVEDATA
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_TREE_NAMED
        assert caveat.data["configured_user"] == VITA3K_NULL_ID
        assert self._readings(p)["user-id"] == VITA3K_NULL_ID
        assert "states user-id as a null node" in caveat.message
        # Not the empty id's road: the state that answer used to reach said the
        # tree is the user root itself, which is the defect this corrects.
        assert caveat.data["reason"] != VITA3K_UNSET_ID_LISTED
        assert self._provenance(p)["user-id"] == (
            "config.yml states user-id as a null node (nothing after the colon, or one of "
            '~, null, Null, NULL), which yaml-cpp reads as the id "null" (impl.h:145-146, '
            "read and run at external/yaml-cpp@2f86d137)"
        )

    def test_vita3k_the_id_null_with_no_directory_of_that_name_has_no_tree(self):
        # The same record over a tree that answers to no such id: gui.users
        # holds "00" alone, contains("null") is false, and the user manager
        # opens (gui.cpp:688-696). The state a recorded id without a tree has
        # always reached, reached here by a key stated with no value.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: VITA3K_VALUELESS_ID_CONFIG,
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_CONFIGURED_USER_HAS_NO_TREE
        assert caveat.data["configured_user"] == VITA3K_NULL_ID
        assert "no directory of that name exists" in caveat.message

    def test_vita3k_the_id_null_beside_an_entry_that_can_end_the_walk_settles_nothing(self):
        # The id a valueless key states is reached by the same walk as any
        # other, so the same doubt applies: 02's own stat failed, that entry
        # can end the listing (get_users_list, user_management.cpp:87-89), and
        # whether the walk reaches the null-named directory first is the
        # directory's own order. The headline drops to the first listed tree.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: VITA3K_VALUELESS_ID_CONFIG,
                "/mnt/sd/vita/ux0/user/null/user.xml": IDLESS_USER_XML,
            },
            dirs=["/mnt/sd/vita/ux0/user/null"],
            inaccessible=["/mnt/sd/vita/ux0/user/02"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_REACH_UNESTABLISHED
        assert caveat.data["configured_user"] == VITA3K_NULL_ID
        # And the sentence opens with how the file states that id, which is
        # what a state reached through an id rather than a value must say.
        assert caveat.message.startswith("config.yml states user-id as a null node")

    def test_vita3k_a_null_named_directory_listed_as_another_user_is_not_set_up(self):
        # The directory is there under that name and the emulator lists it as
        # somebody else, so nothing answers to the recorded id — the user
        # manager opens and the sentence says which user the directory is.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: VITA3K_VALUELESS_ID_CONFIG,
                "/mnt/sd/vita/ux0/user/null/user.xml": self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/null"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_NOT_SET_UP
        assert 'it answers to id "00" instead' in caveat.message
        assert caveat.data["configured_user"] == VITA3K_NULL_ID

    def test_vita3k_a_user_id_stated_twice_is_the_first_statement(self):
        # yaml-cpp keeps every pair of a repeated key and a lookup answers with
        # the first one it finds (node_data::get's std::find_if,
        # detail/impl.h:118-138 at external/yaml-cpp@2f86d137, reached by the
        # const lookup update_members makes, config.cpp:41-44) — so the id
        # init_home is handed is 00 and
        # the second statement is one the emulator never reads. Reading the
        # last statement named the user 01's tree, a directory the launch does
        # not open.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 00\nuser-id: 01\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
                "/mnt/sd/vita/ux0/user/01/user.xml": self._user_xml("01"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["configured_user"] == "00"
        assert self._readings(p)["user-id"] == "00"
        # And the reading says the file states the key twice, because a reader
        # who opens config.yml sees two statements and one answer.
        assert self._provenance(p)["user-id"] == (
            'config.yml: user-id: "00"; config.yml states the key more than once and the '
            "emulator reads the first statement (node_data::get, detail/impl.h:118-138 at "
            "external/yaml-cpp@2f86d137)"
        )

    def test_vita3k_an_auto_connect_stated_twice_says_so_in_its_own_reading(self):
        # The clause is the shared grammar's, not the id key's: the switch
        # earns it the same way, on top of whichever sentence its own state
        # earned.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: (
                    "pref-path: /mnt/sd/vita\nuser-id: 00\n"
                    "user-auto-connect: true\nuser-auto-connect: false\n"
                ),
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert self._readings(p)["user-auto-connect"] == "true"
        assert self._provenance(p)["user-auto-connect"].endswith(
            "; config.yml states the key more than once and the emulator reads the first "
            "statement (node_data::get, detail/impl.h:118-138 at external/yaml-cpp@2f86d137)"
        )
        # The key stated once keeps the sentence it always had.
        assert "more than once" not in self._provenance(p)["user-id"]

    def test_vita3k_a_pref_path_stated_twice_answers_from_the_first_statement(self):
        # The tree itself: the answer is exact without a word about the
        # repetition, because the statement atlas read is the statement the
        # emulator reads.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\npref-path: /mnt/sd/elsewhere\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        assert self._readings(p)["pref-path"] == "/mnt/sd/vita"

    def test_vita3k_a_user_id_stated_empty_with_nothing_listed_under_it_says_so(self):
        # The same record over a tree that answers to no empty id: the user
        # manager does open, which is the state an unset key has always
        # reached — and the sentence still names the empty value the file
        # states, because "records no user-id" would describe another file.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: VITA3K_EMPTY_VALUE_ID_CONFIG,
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_NO_PRESELECTION
        assert 'states user-id as the empty value ""' in caveat.message
        assert "nothing here answers to it" in caveat.message

    def test_vita3k_a_user_id_stated_empty_over_an_empty_tree_names_no_recorded_user(self):
        # The empty tree writes its own sentence, and it used to be written for
        # a recorded user with a name: an id stated empty would have reached it
        # as "the recorded user  included", a blank where the id goes and a
        # claim that a user the record does not name is among the missing
        # trees. What the emptiness settles for the empty id is the other half
        # of init_home's test — gui.users is empty, so nothing is listed under
        # it and the user manager opens whatever the record says.
        p = self._answer(
            "psvita",
            files={VITA3K_CONFIG_YML: VITA3K_EMPTY_VALUE_ID_CONFIG},
            dirs=["/mnt/sd/vita/ux0/user"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_NO_USER_DIRECTORY
        assert caveat.data["configured_user"] == ""
        assert "the recorded user" not in caveat.message
        assert "the empty user-id config.yml states is listed by nothing here" in caveat.message
        # And a named record still says its tree is one of the missing ones.
        named = self._answer(
            "psvita",
            files={VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n"},
            dirs=["/mnt/sd/vita/ux0/user"],
        )
        assert not isinstance(named, atlas.Unresolved)
        assert 'the recorded user "01" included' in self._user_caveat(named).message

    def test_vita3k_an_absent_user_id_over_a_tree_without_the_empty_id_is_unchanged(self):
        # The other side of that branch, and the one the new states must not
        # reach: nothing is recorded and nothing is listed under the empty id,
        # so the answer is the one it always gave.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_NO_PRESELECTION
        assert "configured_user" not in caveat.data
        assert f"config.yml records no user-id, so {VITA3K_NOTHING_PRESELECTS}" in caveat.message

    def test_vita3k_the_empty_id_beside_an_entry_that_can_end_the_walk_settles_nothing(self):
        # The empty id is reached by the same walk as any other, so the same
        # doubt applies: 01's own stat failed, that entry can end the listing
        # (get_users_list, user_management.cpp:87-89), and whether the walk
        # reaches .hidden first is the directory's own order. The headline
        # drops to the first listed tree and the reason says what is open.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                "/mnt/sd/vita/ux0/user/.hidden/user.xml": IDLESS_USER_XML,
            },
            dirs=["/mnt/sd/vita/ux0/user/.hidden"],
            inaccessible=["/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == VITA3K_HIDDEN_SAVEDATA
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_REACH_UNESTABLISHED
        assert caveat.data["unestablished"] == ("01",)
        assert "Vita3K's own listing can end at 01" in caveat.message

    def test_vita3k_the_empty_id_beside_an_unreadable_user_xml_is_still_reopened(self):
        # The separating case, and the one an answer keyed on "is anything
        # undecided?" would get wrong: 01's user.xml could not be read, which
        # leaves 01 undecided and ends nothing — load_file decides that one
        # directory and the walk goes on (user_management.cpp:89) — so the
        # empty id is still the user a launch reopens.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                "/mnt/sd/vita/ux0/user/.hidden/user.xml": IDLESS_USER_XML,
                "/mnt/sd/vita/ux0/user/01/user.xml": {"status": "unreadable"},
            },
            dirs=["/mnt/sd/vita/ux0/user/.hidden", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == VITA3K_EMPTY_ID_SAVEDATA
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_UNSET_ID_LISTED
        assert caveat.data["unestablished"] == ("01",)
        assert "listing can end at" not in caveat.message

    def test_vita3k_a_leading_period_directory_without_user_xml_is_not_set_up(self):
        # Reached, and then skipped by the emulator's own rule — the same
        # fate the undotted directory earns, now for a name the old glob
        # never matched: not a group, named under skipped, and the recorded
        # user it is reads as not set up.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: .hidden\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/.hidden/savedata", "/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_NOT_SET_UP
        assert "has no user.xml" in caveat.message
        assert caveat.data["users"] == ("00",)
        assert caveat.data["skipped"] == (".hidden",)

    def test_vita3k_a_user_xml_that_does_not_parse_is_the_emulators_own_skip(self):
        # load_file fails on a malformed user.xml exactly as on a missing one
        # (get_users_list, user_management.cpp:89) — the directory is not a
        # user Vita3K lists, so it is skipped, and the sentence names the
        # parse failure rather than a generic absence.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 00\n",
                "/mnt/sd/vita/ux0/user/00/user.xml": '<user id="00">',
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == NO_LISTED_USER
        assert caveat.data["skipped"] == ("00",)
        assert "does not parse" in caveat.message

    def test_vita3k_two_passed_over_directories_each_keep_their_own_clause(self):
        # A missing user.xml and one that does not parse are two different
        # reasons in one sentence — each directory keeps its own, joined
        # rather than spliced into the other's.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                "/mnt/sd/vita/ux0/user/01/user.xml": '<user id="01">',
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["skipped"] == ("00", "01")
        assert (
            "00, which has no user.xml, and 01, whose user.xml does not parse"
            in caveat.message
        )
        assert "those entries are not stated as users" in caveat.message

    def test_vita3k_a_directory_answering_to_another_id_is_not_the_recorded_user(self):
        # The recorded directory exists and its user.xml loads — but it
        # answers to a different id, and nothing else answers to the recorded
        # one, so the launch has no user 01 to reopen and the sentence names
        # the id the directory does answer to.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
                "/mnt/sd/vita/ux0/user/00/user.xml": self._user_xml("00"),
                "/mnt/sd/vita/ux0/user/01/user.xml": self._user_xml("07"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_CONFIGURED_USER_NOT_SET_UP
        assert 'answers to id "07" instead' in caveat.message

    def test_vita3k_a_recorded_user_without_a_tree_keeps_the_first_found(self):
        # The recorded id names no directory here, so a launch has nothing to
        # reopen and the player picks: the launch's user is genuinely
        # unknowable, the headline stays the first tree found, and the caveat
        # says why in data a client can branch on.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 02\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
                "/mnt/sd/vita/ux0/user/01/user.xml": self._user_xml("01"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_CONFIGURED_USER_HAS_NO_TREE
        assert caveat.data["configured_user"] == "02"
        assert caveat.data["users"] == ("00", "01")
        assert "no directory of that name" in caveat.message

    def test_vita3k_a_recorded_user_over_an_empty_tree_stays_the_default(self):
        # An empty tree answers as an empty tree — the compiled default stands
        # in, never as a directory found — and the recorded user is simply one
        # more tree that is not there, which the emptiness sentence now says.
        p = self._answer(
            "psvita",
            files={VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n"},
            dirs=["/mnt/sd/vita/ux0/user"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_NO_USER_DIRECTORY
        assert caveat.data["configured_user"] == "01"
        assert 'the recorded user "01" included' in caveat.message

    def test_vita3k_an_unlistable_tree_does_not_follow_the_recorded_user(self):
        # Whether the recorded user's tree exists is itself not established
        # when the tree could not be listed — the headline makes no new claim.
        p = self._unlistable_tree(
            "psvita", {VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n"}
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_USER_LISTING_UNESTABLISHED
        assert caveat.data["configured_user"] == "01"

    def test_vita3k_without_a_user_id_preselects_nobody(self):
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert "configured_user" not in caveat.data
        assert caveat.data["reason"] == atlas.REASON_NO_USER_PRESELECTED
        assert self._readings(p)["user-id"] is None

    def test_vita3k_reads_the_auto_connect_switch_beside_it(self):
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 00\nuser-auto-connect: true\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert self._readings(p)["user-auto-connect"] == "true"

    @pytest.mark.parametrize(
        "spelling",
        [
            "user-auto-connect:\n",
            "user-auto-connect: ~\n",
            "user-auto-connect: null\n",
            "user-auto-connect: Null\n",
            "user-auto-connect: NULL\n",
            'user-auto-connect: ""\n',
        ],
    )
    def test_vita3k_an_auto_connect_stated_empty_is_not_an_unset_one(self, spelling):
        # The scalar reader hands back the empty string for a key stated as a
        # null node — any of its five spellings — and for an empty quoted
        # scalar alike (tests/test_yaml_scalars.py), and the emulator's own
        # reader converts none of them to a bool: the load throws at that key
        # and stops there, so the switch is never assigned and keeps the
        # initializer it was declared with. An absent key ends at that same
        # false by being assigned it — one value, two roads — so the reading
        # says which of the two the file holds instead of calling a stated key
        # unset.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: f"pref-path: /mnt/sd/vita\nuser-id: 00\n{spelling}",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert self._readings(p)["user-auto-connect"] == ""
        assert self._provenance(p)["user-auto-connect"] == (
            "config.yml states user-auto-connect with nothing in it — as a null node "
            "(nothing after the colon, or one of ~, null, Null, NULL) or as an empty quoted "
            "scalar — which is no boolean "
            "yaml-cpp converts (convert.cpp:42-43, :57-72 and impl.h:131-133 at "
            "external/yaml-cpp@2f86d137) — the load throws there and applies no key declared "
            "after it, so the default false governs all the same (config.cpp:182-187, "
            "config.h:190)"
        )
        # And the key declared before it is applied all the same: the load
        # follows the declaration order and user-id comes first (config.h:189,
        # :190), so the user-id reading is the file's own value.
        assert self._readings(p)["user-id"] == "00"

    def test_vita3k_an_absent_auto_connect_is_unset(self):
        # The other end of the same branch, held so that the sentence above
        # cannot quietly become the sentence for both: a key the file does not
        # carry is assigned its declared default by the load rather than left
        # at it by a throw.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 00\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert self._readings(p)["user-auto-connect"] is None
        assert self._provenance(p)["user-auto-connect"] == (
            "user-auto-connect is unset — the default false governs (config.h:190)"
        )

    def test_vita3k_an_unread_user_id_is_not_an_absent_one(self):
        # A list under the key is a construct the scalar reader passes over.
        # Reading that as "no user is preselected" states something the file
        # contradicts.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: [01]\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert "configured_user" not in caveat.data
        assert caveat.data["reason"] == atlas.REASON_CONFIGURED_USER_ID_UNREAD
        assert "does not read" in caveat.message

    def test_an_empty_user_tree_does_not_claim_a_user_was_found(self):
        # The compiled default is what the emulator would create, not a home
        # anyone saw. The answer used to say every user home found here is
        # stated while naming one that was not found at all.
        p = self._answer("ps3", files={RPCS3_VFS_YML: "/dev_hdd0/: /mnt/sd/hdd/\n"})
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_NO_USER_DIRECTORY
        assert "no user home exists" in caveat.message
        assert "creates at startup" in caveat.message

    def _unlistable_tree(self, system, files):
        rd = _retrodeck(
            {**self.BASE, **files},
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/hdd/home", "/mnt/sd/vita/ux0/user"],
            unlistable=["/mnt/sd/hdd/home", "/mnt/sd/vita/ux0/user"],
        )
        return rd.emulators_for(system).entries[0].savefile_location()

    def test_an_unlistable_user_tree_is_a_structured_caveat(self):
        # "the tree could not be listed in full" used to be a clause glued onto
        # another caveat's prose, which no client can branch on.
        p = self._unlistable_tree("ps3", {RPCS3_VFS_YML: "/dev_hdd0/: /mnt/sd/hdd/\n"})
        assert not isinstance(p, atlas.Unresolved)
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_SAVE_DIR_UNLISTABLE]
        assert stated
        # `path` is the key the code's other emitter uses and the guide
        # documents; a second shape for one code is a client reading nothing.
        assert stated[0].data["path"] == "/mnt/sd/hdd/home"
        assert stated[0].data["token"] == "RPCS3"

    @pytest.mark.parametrize(
        "system,files",
        [
            ("ps3", {RPCS3_VFS_YML: "/dev_hdd0/: /mnt/sd/hdd/\n"}),
            ("psvita", {VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n"}),
        ],
    )
    def test_a_tree_that_could_not_be_listed_does_not_say_it_is_empty(self, system, files):
        # A failed listing establishes neither "these users exist" nor "none
        # does". Answering it with the empty tree's sentence — "nothing has
        # saved here yet" — is a claim about contents the listing never
        # reached, beside a second caveat saying it was never read.
        p = self._unlistable_tree(system, files)
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_USER_LISTING_UNESTABLISHED
        assert "nothing has saved here yet" not in caveat.message
        assert "could not be listed" in caveat.message
        # And the two states it is not: neither existence sentence.
        assert "every user" not in caveat.message
        assert [c.code for c in p.caveats].count(atlas.CAVEAT_SAVE_DIR_UNLISTABLE) == 1

    def test_rpcs3_virtual_memory_cards_are_a_directory_group_not_an_image(self):
        # `save-inside-image` means the answer names a FILE and nothing inside
        # it is addressable. The vmc path is a directory, so a client following
        # that code would have copied a directory "as a file".
        p = self._answer(
            "ps3",
            files={RPCS3_VFS_YML: "/dev_hdd0/: /mnt/sd/hdd/\n", RPCS3_LOCALUSERNAME: "User"},
            dirs=["/mnt/sd/hdd/home/00000001"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert atlas.CAVEAT_SAVE_INSIDE_IMAGE not in [c.code for c in p.caveats]
        vmc = [g for g in p.file_set.groups if g.dir.endswith("/savedata/vmc")]
        assert len(vmc) == 1
        assert vmc[0].files is None
        assert vmc[0].role == atlas.ROLE_MEMORY_CARD
        spans = [c for c in p.caveats if c.code == atlas.CAVEAT_FILE_SET_SPANS_ROOTS]
        assert spans
        assert spans[0].data["dir"] == vmc[0].dir

    def test_vita3k_an_unread_pref_path_refuses_for_the_right_reason(self):
        p = self._answer("psvita", files={VITA3K_CONFIG_YML: "pref-path:\n  - /mnt/sd/vita\n"})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE
        assert p.data["reason"] == atlas.REASON_KEY_UNREAD
        assert p.data["key"] == "pref-path"

    def test_rpcs3_an_unread_drive_refuses_instead_of_the_compiled_default(self):
        # The key IS set; atlas did not read it. Answering the compiled default
        # and calling it "the compiled default governs" was a claim about a key
        # the file states.
        p = self._answer("ps3", files={RPCS3_VFS_YML: "/dev_hdd0/:\n  - /mnt/sd/hdd\n"})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE
        assert p.data["reason"] == atlas.REASON_KEY_UNREAD
        assert p.data["key"] == "/dev_hdd0/"

    @pytest.mark.parametrize("vfs", ["/dev_hdd0/: ~\n", "/dev_hdd0/: # c\n"])
    def test_rpcs3_a_drive_stated_as_a_null_node_is_the_compiled_default(self, vfs):
        # A null node is a statement RPCS3's own reader passes over: cfg::decode
        # takes a value only where convert<std::string>::decode accepts it
        # (Utilities/Config.cpp:648-658 at build d5213de6) and a null node is no
        # scalar for it to accept (convert.h:73-75 at the yaml-cpp fork
        # 51a5d623), so the node keeps its declared default and the drive is
        # the compiled one. Both spellings here are that node — a tilde, and a
        # value that is nothing but a comment — and reading either as text made
        # the drive a relative directory named for what was written.
        p = self._answer("ps3", files={RPCS3_VFS_YML: vfs})
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == RPCS3_DEFAULT_SAVEDATA
        assert self._readings(p)["/dev_hdd0/"] == ""
        assert self._provenance(p)["/dev_hdd0/"] == (
            "/dev_hdd0/ is stated as a null node, which RPCS3's reader passes over — a "
            "cfg::string takes a value only where convert<std::string>::decode accepts it "
            "(Utilities/Config.cpp:648-658 at build d5213de6) and a null node is no scalar "
            "for it to accept (convert.h:73-75 at the yaml-cpp fork 51a5d623, the submodule "
            "that build pins) — so the compiled default $(EmulatorDir)dev_hdd0/ governs "
            "(vfs_config.h:13), with $(EmulatorDir) the config directory an unset, empty or "
            "null one means (get_emu_dir, system_utils.cpp:148-152, called at "
            "System.cpp:450 and passed at :537 into vfs_config.cpp:52 at build d5213de6)"
        )

    # A drive left to the compiled default, once per way vfs.yml can leave it:
    # the key unset, stated empty, and stated as a null node.
    _RPCS3_DEFAULT_DRIVES = {
        "unset": "",
        "empty": '/dev_hdd0/: ""\n',
        "null-node": "/dev_hdd0/: ~\n",
    }

    @pytest.mark.parametrize("drive", sorted(_RPCS3_DEFAULT_DRIVES))
    @pytest.mark.parametrize(
        "emulator_dir,savedata",
        [
            ("/mnt/sd/rpcs3/", "/mnt/sd/rpcs3/dev_hdd0/home/00000001/savedata"),
            ("/mnt/sd/rpcs3", "/mnt/sd/rpcs3dev_hdd0/home/00000001/savedata"),
        ],
    )
    def test_rpcs3_the_compiled_default_composes_off_the_stated_emulator_dir(
        self, drive, emulator_dir, savedata
    ):
        # Substituted as written: no separator joins a value that lacks one.
        vfs = f"$(EmulatorDir): {emulator_dir}\n{self._RPCS3_DEFAULT_DRIVES[drive]}"
        p = self._answer("ps3", files={RPCS3_VFS_YML: vfs})
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == savedata
        assert self._provenance(p)["/dev_hdd0/"].endswith(
            f', with $(EmulatorDir) the "{emulator_dir}" vfs.yml states, substituted as '
            "written (get_emu_dir, system_utils.cpp:148-152, called at System.cpp:450 and "
            "passed at :537 into vfs_config.cpp:52 at build d5213de6)"
        )

    @pytest.mark.parametrize("drive", sorted(_RPCS3_DEFAULT_DRIVES))
    @pytest.mark.parametrize(
        "emulator_dir", ["", "$(EmulatorDir): \"\"\n", "$(EmulatorDir):\n", "$(EmulatorDir): ~\n"]
    )
    def test_rpcs3_the_compiled_default_without_an_emulator_dir_is_the_config_directory(
        self, drive, emulator_dir
    ):
        vfs = f"{emulator_dir}{self._RPCS3_DEFAULT_DRIVES[drive]}"
        p = self._answer("ps3", files={RPCS3_VFS_YML: vfs})
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == RPCS3_DEFAULT_SAVEDATA
        assert self._provenance(p)["/dev_hdd0/"].endswith(
            ", with $(EmulatorDir) the config directory an unset, empty or null one means "
            "(get_emu_dir, system_utils.cpp:148-152, called at System.cpp:450 and passed at "
            ":537 into vfs_config.cpp:52 at build d5213de6)"
        )

    def test_rpcs3_a_drive_stated_empty_says_so_rather_than_unset(self):
        p = self._answer("ps3", files={RPCS3_VFS_YML: self._RPCS3_DEFAULT_DRIVES["empty"]})
        assert not isinstance(p, atlas.Unresolved)
        assert self._readings(p)["/dev_hdd0/"] == ""
        assert self._provenance(p)["/dev_hdd0/"].startswith(
            "/dev_hdd0/ is stated empty, and cfg_vfs::get falls to the default for an empty path "
            "(vfs_config.cpp:18-28 at build d5213de6) — so the compiled default "
            "$(EmulatorDir)dev_hdd0/ governs (vfs_config.h:13)"
        )

    @pytest.mark.parametrize("drive", sorted(_RPCS3_DEFAULT_DRIVES))
    @pytest.mark.parametrize(
        "emulator_dir",
        [
            "$(EmulatorDir):\n  Path: /mnt/sd/x/\n",
            "$(EmulatorDir):\n  - /mnt/sd/x/\n",
            "$(EmulatorDir): |\n  /mnt/sd/x/\n",
        ],
    )
    def test_rpcs3_an_unread_emulator_dir_under_the_default_drive_refuses(
        self, drive, emulator_dir
    ):
        vfs = f"{emulator_dir}{self._RPCS3_DEFAULT_DRIVES[drive]}"
        p = self._answer("ps3", files={RPCS3_VFS_YML: vfs})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE
        assert p.data["reason"] == atlas.REASON_KEY_UNREAD
        assert p.data["key"] == "$(EmulatorDir)"

    @pytest.mark.parametrize("drive", sorted(_RPCS3_DEFAULT_DRIVES))
    @pytest.mark.parametrize("emulator_dir", ["/run/user/1000/rpcs3/", "/app/rpcs3/"])
    def test_rpcs3_a_default_drive_composed_off_a_sandbox_path_is_untranslatable(
        self, drive, emulator_dir
    ):
        vfs = f"$(EmulatorDir): {emulator_dir}\n{self._RPCS3_DEFAULT_DRIVES[drive]}"
        p = self._answer("ps3", files={RPCS3_VFS_YML: vfs})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_PATH_UNTRANSLATABLE
        assert p.data == {
            "token": "RPCS3",
            "config": RPCS3_VFS_YML,
            "path": f"{emulator_dir}dev_hdd0/",
        }
        assert p.message.startswith(
            "the compiled default $(EmulatorDir)dev_hdd0/, composed off the $(EmulatorDir) "
            f"vfs.yml states ({emulator_dir!r}) into '{emulator_dir}dev_hdd0/', has no "
            "spelling on this host"
        )

    def test_rpcs3_an_untranslatable_stated_drive_is_the_drive_the_file_names(self):
        p = self._answer("ps3", files={RPCS3_VFS_YML: "/dev_hdd0/: /run/user/1000/hdd/\n"})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_PATH_UNTRANSLATABLE
        assert p.data["path"] == "/run/user/1000/hdd/"
        assert p.message.startswith(
            "the drive RPCS3's VFS configuration names ('/run/user/1000/hdd/') has no spelling"
        )

    def test_rpcs3_an_unread_emulator_dir_beside_a_drive_without_the_token_leaves_the_answer(
        self,
    ):
        # The drive names no $(EmulatorDir), so nothing in it hangs on the
        # value the reader passed over. A drive that does name the token is
        # not this case (see _rpcs3_vfs_refusal).
        p = self._answer(
            "ps3",
            files={RPCS3_VFS_YML: "$(EmulatorDir):\n  - /mnt/sd/x/\n/dev_hdd0/: /mnt/sd/hdd/\n"},
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == f"{RPCS3_HOME}/00000001/savedata"

    # The two keys the drive hangs on, each stated twice: the drive itself and
    # the variable every device path is composed off. The third shape is the
    # variable under a drive that states nothing of its own, where what the
    # emulator composes off the variable is the compiled default.
    _RPCS3_REPEATED_KEYS = {
        "the-drive-itself": (
            "/dev_hdd0/",
            "/dev_hdd0/: /mnt/sd/a/\n/dev_hdd0/: /mnt/sd/b/\n",
        ),
        "the-variable-a-stated-drive-names": (
            "$(EmulatorDir)",
            "$(EmulatorDir): /mnt/sd/a/\n$(EmulatorDir): /mnt/sd/b/\n"
            "/dev_hdd0/: $(EmulatorDir)dev_hdd0/\n",
        ),
        "the-variable-under-a-drive-stated-as-a-null-node": (
            "$(EmulatorDir)",
            "$(EmulatorDir): /mnt/sd/a/\n$(EmulatorDir): /mnt/sd/b/\n/dev_hdd0/: ~\n",
        ),
    }

    @pytest.mark.parametrize("shape", sorted(_RPCS3_REPEATED_KEYS))
    def test_rpcs3_a_drive_key_stated_twice_is_unknowable_here(self, shape):
        # A shape where the two readers of one file disagree: cfg::decode walks
        # every pair in file order and takes each one it can
        # (Utilities/Config.cpp:480-508 at build d5213de6), so the last scalar
        # statement is the one that stands; the scalar reader holds the first,
        # the way a yaml-cpp lookup answers. Neither answer can be published as
        # the emulator's, so the question refuses and names the key.
        key, vfs = self._RPCS3_REPEATED_KEYS[shape]
        p = self._answer("ps3", files={RPCS3_VFS_YML: vfs})
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE
        assert p.data["reason"] == atlas.REASON_KEY_REPEATED
        assert p.data["key"] == key
        assert "keeps the last it reads as a scalar" in p.message

    def test_rpcs3_another_key_stated_twice_leaves_the_answer_exact(self):
        # /dev_usb***/ is a key this reader passes over and no answer hangs on
        # it, so a repetition of it settles nothing about the drive — refusing
        # here would withhold an answer the file states plainly.
        p = self._answer(
            "ps3",
            files={
                RPCS3_VFS_YML: (
                    "/dev_hdd0/: /mnt/sd/hdd/\n"
                    "/dev_usb***/:\n  Path: /mnt/sd/usb0/\n"
                    "/dev_usb***/:\n  Path: /mnt/sd/usb1/\n"
                ),
                RPCS3_LOCALUSERNAME: "User",
            },
            dirs=[f"{RPCS3_HOME}/00000001"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == f"{RPCS3_HOME}/00000001/savedata"

    def test_rpcs3_still_says_nothing_records_its_user(self):
        # The fix is Vita3K's alone: RPCS3 really does record no user.
        p = self._answer(
            "ps3",
            files={RPCS3_VFS_YML: "/dev_hdd0/: /mnt/sd/hdd/\n", RPCS3_LOCALUSERNAME: "User"},
            dirs=["/mnt/sd/hdd/home/00000001"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == RPCS3_USER_UNRECORDED
        assert "configured_user" not in caveat.data

    @pytest.mark.parametrize(
        "name,key",
        [
            ("12345678", 12345678),
            ("1234abcd", 1234),
            ("00001234", 1234),
            ("00000000", 0),
            (".1234567", 0),
            ("abcdefgh", 0),
            ("1234567", 0),
            ("123456789", 0),
            # size() counts bytes: seven characters that are eight bytes pass,
            # eight characters that are nine bytes do not.
            ("123456é", 123456),
            ("1234567é", 0),
        ],
    )
    def test_rpcs3_check_user_is_the_code_not_the_comment(self, name, key):
        # id = 0; if (user.size() == 8) std::from_chars(user.data(),
        # user.data() + user.size(), id); return id; (check_user,
        # system_utils.cpp:61-71 at d5213de6) — the leading digits read, the
        # result code ignored.
        from atlas.installations import (
            _rpcs3_check_user,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )

        assert _rpcs3_check_user(name) == key

    def _rpcs3(self, files=None, dirs=(), **kwargs):
        rd = _retrodeck(
            {**self.BASE, RPCS3_VFS_YML: "/dev_hdd0/: /mnt/sd/hdd/\n", **(files or {})},
            dirs=["/mnt/sd/retrodeck/saves", *dirs],
            **kwargs,
        )
        return rd.emulators_for("ps3").entries[0].savefile_location()

    def test_rpcs3_a_home_without_localusername_is_passed_over_not_listed(self):
        # GetUserAccounts asks fs::is_file of <home>/localusername before
        # listing an account (user_account.cpp:57-60). The directory is stated
        # as skipped — reached and passed over — never as a user.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[f"{RPCS3_HOME}/00000001", f"{RPCS3_HOME}/12345678/savedata"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == RPCS3_USER_UNRECORDED
        assert caveat.data["users"] == ("00000001",)
        assert caveat.data["skipped"] == ("12345678",)
        assert "12345678, which holds no localusername file" in caveat.message
        assert f"{RPCS3_HOME}/12345678/savedata" not in [g.dir for g in p.file_set.groups]

    def test_rpcs3_a_leading_period_home_is_reached_and_rejected_by_name(self):
        # readdir hands .hidden back (fs::dir, File.cpp:2091-2108) and
        # check_user rejects it before the localusername it holds is asked
        # about. A "*" glob never saw the directory at all.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User", f"{RPCS3_HOME}/.hidden/localusername": "User"},
            dirs=[f"{RPCS3_HOME}/00000001", f"{RPCS3_HOME}/.hidden/savedata"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00000001",)
        assert caveat.data["skipped"] == (".hidden",)
        assert (
            ".hidden, which is not named by eight bytes opening with a non-zero number"
            in caveat.message
        )

    def test_rpcs3_two_passed_over_homes_each_keep_their_own_clause(self):
        # Two skip reasons in one sentence: each directory's name and reason
        # stay a clause of their own, joined rather than spliced into one.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[
                f"{RPCS3_HOME}/00000001",
                f"{RPCS3_HOME}/00000000/savedata",
                f"{RPCS3_HOME}/12345678/savedata",
            ],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["skipped"] == ("00000000", "12345678")
        assert (
            "00000000, which is not named by eight bytes opening with a non-zero number "
            "(check_user, system_utils.cpp:61-71 at build d5213de6), and 12345678, which "
            "holds no localusername file (GetUserAccounts, user_account.cpp:57-60 at "
            "build d5213de6), so those entries are not stated as users" in caveat.message
        )
        # The full name-and-localusername pair already stands in user_sentence
        # — the aside cites the one call each entry actually turns on instead.
        assert caveat.message.count("GetUserAccounts, user_account.cpp:35-66") == 1

    def test_rpcs3_a_localusername_that_is_a_directory_is_no_file(self):
        # fs::is_file answers false for a directory (File.cpp:1072-1076) —
        # the emulator's own skip, stated as the missing file is.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[f"{RPCS3_HOME}/00000001", f"{RPCS3_HOME}/12345678/localusername"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["skipped"] == ("12345678",)

    def test_rpcs3_a_localusername_that_cannot_be_looked_at_is_unestablished(self):
        # The stat failed here; the emulator's own stat is not known to. So
        # the directory is neither listed nor skipped, and the data says which.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[f"{RPCS3_HOME}/00000001", f"{RPCS3_HOME}/12345678/savedata"],
            inaccessible=[f"{RPCS3_HOME}/12345678/localusername"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == RPCS3_USER_UNRECORDED
        assert caveat.data["users"] == ("00000001",)
        assert caveat.data["unestablished"] == ("12345678",)
        assert "skipped" not in caveat.data
        assert "whether RPCS3 lists 12345678 is not established" in caveat.message

    def test_rpcs3_a_tree_of_only_passed_over_homes_does_not_say_it_is_empty(self):
        # A directory was found; "no user directory was found" would be false
        # of it, and so would stating it as a user. The reason names the
        # third fact, and the tree named is the starting user's, as such.
        p = self._rpcs3(dirs=[f"{RPCS3_HOME}/12345678/savedata"])
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_NO_LISTED_USER_ACCOUNT
        assert caveat.data["users"] == ("00000001",)
        assert caveat.data["skipped"] == ("12345678",)
        assert "no user home exists" not in caveat.message
        assert "no user account RPCS3 would list exists" in caveat.message

    def test_rpcs3_only_unestablished_homes_leave_the_survey_open(self):
        p = self._rpcs3(
            dirs=[f"{RPCS3_HOME}/12345678/savedata"],
            inaccessible=[f"{RPCS3_HOME}/12345678/localusername"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_LISTED_USER_ACCOUNT_UNESTABLISHED
        assert caveat.data["unestablished"] == ("12345678",)
        # The opening clause must not assert the negative its own reason
        # marks unestablished — "no user account exists" would be false of
        # exactly the directory the tail goes on to name as unsettled.
        assert (
            "whether any user account RPCS3 would list exists below" in caveat.message
        )
        assert "no user account RPCS3 would list exists below" not in caveat.message

    def test_rpcs3_a_mix_of_skipped_and_unestablished_homes_says_which_is_unsettled(self):
        # One home is the emulator's own skip (an all-zero name check_user
        # rejects), the other is atlas's own unestablished — neither is
        # listed, and the opening clause has to speak to the unsettled one
        # rather than claim the whole tree empty of accounts.
        p = self._rpcs3(
            dirs=[f"{RPCS3_HOME}/00000000/savedata", f"{RPCS3_HOME}/12345678/savedata"],
            inaccessible=[f"{RPCS3_HOME}/12345678/localusername"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_LISTED_USER_ACCOUNT_UNESTABLISHED
        assert caveat.data["skipped"] == ("00000000",)
        assert caveat.data["unestablished"] == ("12345678",)
        assert (
            "whether any user account RPCS3 would list exists below" in caveat.message
        )

    def test_rpcs3_unestablished_homes_are_listed_as_a_plain_series(self):
        # Bare names, so the clause is a series — one, "A and B", "A, B, and
        # C" — and the unread sentence takes the count: "its" for one home,
        # "their" for several.
        one = self._rpcs3(
            dirs=[f"{RPCS3_HOME}/12345678/savedata"],
            inaccessible=[f"{RPCS3_HOME}/12345678/localusername"],
        )
        assert not isinstance(one, atlas.Unresolved)
        message = self._user_caveat(one).message
        assert "whether RPCS3 lists 12345678 is not established — its localusername" in message
        three = self._rpcs3(
            dirs=[f"{RPCS3_HOME}/{n}/savedata" for n in ("12345678", "23456789", "34567890")],
            inaccessible=[f"{RPCS3_HOME}/{n}/localusername" for n in ("12345678", "23456789", "34567890")],
        )
        assert not isinstance(three, atlas.Unresolved)
        message = self._user_caveat(three).message
        assert "lists 12345678, 23456789, and 34567890 is not established — their localusername" in message
        assert self._user_caveat(three).data["unestablished"] == ("12345678", "23456789", "34567890")

    def test_rpcs3_a_home_whose_own_stat_fails_is_stated_not_dropped(self):
        # The defect this pins: such an entry used to leave the survey without
        # a word — no group, no skip, no unestablished. It cannot be a group
        # (nothing says it is a directory) and it cannot be a skip (the walk
        # that would reach it stats every entry, File.cpp:2091-2105, with a
        # stat that is not known to fail where atlas's did), so it is stated
        # as the one thing that is true of it.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[f"{RPCS3_HOME}/00000001"],
            inaccessible=[f"{RPCS3_HOME}/12345678"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00000001",)
        assert caveat.data["unestablished"] == ("12345678",)
        assert "skipped" not in caveat.data
        assert (
            "whether RPCS3 lists 12345678 is not established — nothing about it could be "
            "looked at, not even whether it is a directory, and the walk that would reach "
            "it stats every entry (unix_dir::read, File.cpp:2391-2405 at build d5213de6)"
            in caveat.message
        )
        # No group names its savedata: a tree below a name that was never
        # established to be a directory is a path nothing was shown to write.
        assert f"{RPCS3_HOME}/12345678/savedata" not in [g.dir for g in p.file_set.groups]

    def test_rpcs3_an_unstatable_name_check_user_rejects_is_the_emulators_own_skip(self):
        # check_user reads nothing but the name (system_utils.cpp:59-69,
        # applied at user_account.cpp:49-54), so a name it rejects is passed
        # over whichever way the emulator's own walk went — the entry never
        # reaching the loop, or reaching it as something that is no directory
        # (dropped at user_account.cpp:43-46, before the name is read), or
        # reaching it as a directory the name then rejects. Established as a
        # skip without any stat — only an accepted name is left undecided.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[f"{RPCS3_HOME}/00000001"],
            inaccessible=[
                f"{RPCS3_HOME}/notauser",
                f"{RPCS3_HOME}/00000000",
                f"{RPCS3_HOME}/12345678",
            ],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00000001",)
        assert caveat.data["skipped"] == ("00000000", "notauser")
        assert caveat.data["unestablished"] == ("12345678",)
        assert (
            "00000000, which is not named by eight bytes opening with a non-zero number"
            in caveat.message
        )
        assert (
            "notauser, which is not named by eight bytes opening with a non-zero number"
            in caveat.message
        )
        assert "whether RPCS3 lists 12345678 is not established" in caveat.message

    def test_rpcs3_a_plain_file_beside_the_homes_is_no_user_and_says_nothing(self):
        # The other half of the split the listing makes. A file is not a
        # directory and both emulators agree about it, so it drops out
        # silently — it is neither a group nor an entry the survey states.
        # A resolver that folded every non-directory into the unstatable set
        # would state it, which is what this pins.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User", f"{RPCS3_HOME}/12345678": "not a home"},
            dirs=[f"{RPCS3_HOME}/00000001"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00000001",)
        assert "unestablished" not in caveat.data
        assert "skipped" not in caveat.data
        assert "12345678" not in caveat.message
        assert f"{RPCS3_HOME}/12345678/savedata" not in [g.dir for g in p.file_set.groups]

    def test_rpcs3_a_dead_link_beside_the_homes_is_no_user_and_says_nothing(self):
        # A dead link is a name the listing shows and a stat that answers
        # missing, not inaccessible — the emulator's own walk drops it for the
        # same reason it drops any entry whose fstatat fails, and there is
        # nothing left to state about it.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[f"{RPCS3_HOME}/00000001"],
            symlinks={f"{RPCS3_HOME}/12345678": "/nowhere"},
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00000001",)
        assert "unestablished" not in caveat.data
        assert "12345678" not in caveat.message

    def test_vita3k_a_plain_file_beside_the_users_is_no_user_and_says_nothing(self):
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
                "/mnt/sd/vita/ux0/user/01": "not a user directory",
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00",)
        assert "unestablished" not in caveat.data
        assert "skipped" not in caveat.data
        assert "/mnt/sd/vita/ux0/user/01/savedata" not in [g.dir for g in p.file_set.groups]

    def test_vita3k_a_dead_link_beside_the_users_is_no_user_and_says_nothing(self):
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
            symlinks={"/mnt/sd/vita/ux0/user/01": "/nowhere"},
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00",)
        assert "unestablished" not in caveat.data

    def test_rpcs3_an_inaccessible_entry_leaves_the_listing_complete(self):
        # An inaccessible entry below a listable root is not an unlistable
        # root: the glob still reached every name. So the answer must not
        # carry the caveat that says which users exist here is unknown for
        # want of a listing — the survey states the one entry instead.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[f"{RPCS3_HOME}/00000001"],
            inaccessible=[f"{RPCS3_HOME}/12345678"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert atlas.CAVEAT_SAVE_DIR_UNLISTABLE not in [c.code for c in p.caveats]

    def test_rpcs3_the_two_undecided_reasons_each_keep_their_own_clause(self):
        # A localusername that could not be looked at and an entry whose own
        # stat failed are undecided about different things, so they are two
        # clauses rather than one list under whichever reason came first.
        p = self._rpcs3(
            dirs=[f"{RPCS3_HOME}/12345678/savedata"],
            inaccessible=[f"{RPCS3_HOME}/12345678/localusername", f"{RPCS3_HOME}/23456789"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_LISTED_USER_ACCOUNT_UNESTABLISHED
        assert caveat.data["unestablished"] == ("12345678", "23456789")
        assert "whether RPCS3 lists 12345678 is not established — its localusername" in caveat.message
        assert (
            "whether RPCS3 lists 23456789 is not established — nothing about it could be "
            "looked at" in caveat.message
        )

    def test_rpcs3_a_survey_that_decided_every_entry_states_the_whole_account_list(self):
        # Nothing found here was left undecided, so the accounts stated are
        # GetUserAccounts' own list and the sentence says so — the claim this
        # answer used to make in every state.
        p = self._rpcs3(
            files={
                RPCS3_LOCALUSERNAME: "User",
                f"{RPCS3_HOME}/00000002/localusername": "User",
            },
            dirs=[f"{RPCS3_HOME}/00000001", f"{RPCS3_HOME}/00000002"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00000001", "00000002")
        assert RPCS3_WHOLE_LIST_CLAIM in caveat.message
        assert RPCS3_PART_LIST_CLAIM not in caveat.message

    def test_rpcs3_a_listed_account_beside_an_unstatable_entry_claims_no_whole_list(self):
        # 12345678's own stat failed, so it may be a home GetUserAccounts
        # keeps: claiming every account the emulator would list is stated
        # would claim of that entry exactly what is unsettled. And no clause
        # says the listing could stop there — the walk skips an entry whose
        # fstatat fails and reads on into the next (unix_dir::read,
        # File.cpp:2391-2405 at build d5213de6), so nothing after it is lost.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[f"{RPCS3_HOME}/00000001"],
            inaccessible=[f"{RPCS3_HOME}/12345678"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00000001",)
        assert RPCS3_WHOLE_LIST_CLAIM not in caveat.message
        assert RPCS3_PART_LIST_CLAIM in caveat.message
        assert "listing can end" not in caveat.message
        # The aside names the entry; the claim carries no names, so it is
        # named once rather than twice.
        assert caveat.message.count("12345678") == 1

    def test_rpcs3_a_listed_account_beside_an_unread_localusername_claims_no_whole_list(self):
        # The survey's other undecided fate: the entry is a directory and its
        # localusername is what could not be looked at. Different reading,
        # same thing left open, so the sentence loses the same claim.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[f"{RPCS3_HOME}/00000001", f"{RPCS3_HOME}/12345678/savedata"],
            inaccessible=[f"{RPCS3_HOME}/12345678/localusername"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["unestablished"] == ("12345678",)
        assert RPCS3_WHOLE_LIST_CLAIM not in caveat.message
        assert RPCS3_PART_LIST_CLAIM in caveat.message
        assert caveat.message.count("12345678") == 1

    def test_rpcs3_a_passed_over_entry_leaves_the_whole_list_claim_standing(self):
        # What separates "every entry found was decided" from "every entry
        # found is listed": 00000000 and notauser are names check_user
        # rejects, which the emulator passes over itself, so the accounts
        # stated still are its whole list. A condition reading "any entry not
        # listed" would drop the claim here and this is where it shows.
        p = self._rpcs3(
            files={RPCS3_LOCALUSERNAME: "User"},
            dirs=[f"{RPCS3_HOME}/00000001", f"{RPCS3_HOME}/00000000/savedata"],
            inaccessible=[f"{RPCS3_HOME}/notauser"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["skipped"] == ("00000000", "notauser")
        assert "unestablished" not in caveat.data
        assert RPCS3_WHOLE_LIST_CLAIM in caveat.message

    def test_vita3k_a_user_root_entry_whose_stat_fails_is_stated_not_dropped(self):
        # Vita3K reaches such an entry through boost's directory_entry, which
        # answers is_directory from the kind readdir handed the walk and only
        # stats where that kind is absent — so the entry passes the directory
        # test and stands or falls on its user.xml, is skipped, or throws out
        # of the listing, by a d_type atlas does not read. Not established, and
        # stated as that.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
            inaccessible=["/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00",)
        assert caveat.data["unestablished"] == ("01",)
        assert "skipped" not in caveat.data
        assert (
            "whether Vita3K lists 01 is not established — nothing about it could be looked "
            "at, not even whether it is a directory, and what the emulator's own listing "
            "makes of such an entry depends on the kind its walk was handed rather than on "
            "a stat" in caveat.message
        )
        assert "/mnt/sd/vita/ux0/user/01/savedata" not in [g.dir for g in p.file_set.groups]
        assert atlas.CAVEAT_SAVE_DIR_UNLISTABLE not in [c.code for c in p.caveats]

    def test_vita3k_an_inaccessible_entry_alone_leaves_the_survey_open(self):
        # The only entry is one nothing could be told about: "no user
        # directory exists below ux0/user — nothing has saved here yet" would
        # be false of it, and so would stating it as a user.
        p = self._answer(
            "psvita",
            files={VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n"},
            dirs=["/mnt/sd/vita/ux0/user"],
            inaccessible=["/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_LISTED_USER_ACCOUNT_UNESTABLISHED
        assert caveat.data["unestablished"] == ("01",)
        assert "no user directory exists below" not in caveat.message
        assert (
            "whether any directory here is a user Vita3K would list is not established"
            in caveat.message
        )

    def test_vita3k_the_recorded_user_sentence_does_not_claim_a_user_xml_was_unread(self):
        # The sentence that answers a recorded user against an undecided
        # survey used to say "the user.xml under 01 could not be read" for
        # every unestablished entry. That is false of an entry whose own stat
        # failed — no user.xml was reached to be read — so the sentence stays
        # reason-neutral and the aside carries each entry's own reason.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
            inaccessible=["/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == atlas.REASON_CONFIGURED_USER_SETUP_UNESTABLISHED
        assert caveat.data["configured_user"] == "01"
        assert caveat.data["unestablished"] == ("01",)
        assert "the user.xml under 01 could not be read" not in caveat.message
        assert "what 01 holds could not be established here" in caveat.message

    def test_vita3k_the_two_undecided_reasons_each_keep_their_own_clause(self):
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_USER_00_XML: {"status": "unreadable"},
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
            inaccessible=["/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["unestablished"] == ("00", "01")
        assert "whether Vita3K lists 00 is not established — its user.xml" in caveat.message
        assert (
            "whether Vita3K lists 01 is not established — nothing about it could be looked at"
            in caveat.message
        )

    def test_vita3k_a_listed_user_beside_an_entry_that_can_end_the_walk_says_where(self):
        # 00 is listed and stated, and the claim beside it is no longer "every
        # user Vita3K itself would list": 01 is an entry whose own stat failed,
        # which the walk may hand back as DT_UNKNOWN or DT_LNK, and that road's
        # deferred stat throws out of gui::init with gui.users cleared already
        # (operations.cpp:571-581; gui.cpp:914) — so the emulator's own list is
        # whatever prefix its walk had reached, and 00 standing in this answer
        # says nothing about 00 standing in that one.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
            inaccessible=["/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00",)
        assert (
            "the users stated are the ones established here, since Vita3K's own listing can "
            "end at 01, leaving whatever its walk had not reached by then unlisted"
            in caveat.message
        )
        assert "every user Vita3K itself would list is stated" not in caveat.message

    def test_vita3k_a_listed_user_beside_an_unreadable_user_xml_claims_no_full_list(self):
        # The other way to be unestablished ends nothing: load_file decides that
        # one directory and the walk goes on (user_management.cpp:89). So the
        # claim drops the universal — 01 may well be a user the emulator lists,
        # which is exactly what is unsettled — without naming an early end the
        # evidence does not support.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
                "/mnt/sd/vita/ux0/user/01/user.xml": {"status": "unreadable"},
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00",)
        assert caveat.data["unestablished"] == ("01",)
        assert (
            "the users stated are the ones established here rather than every user Vita3K "
            "itself would list" in caveat.message
        )
        assert "listing can end at" not in caveat.message

    def test_vita3k_a_survey_that_decided_every_entry_states_the_whole_list(self):
        # The universal is this answer's to make where it holds: 01 has no
        # user.xml, which is the emulator's own skip rather than something left
        # open, so every entry found was decided and the users stated are the
        # emulator's own list.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["users"] == ("00",)
        assert caveat.data["skipped"] == ("01",)
        assert "unestablished" not in caveat.data
        assert "every user Vita3K itself would list is stated" in caveat.message

    def test_vita3k_the_recorded_users_own_sentence_drops_the_full_list_claim_too(self):
        # The claim rides the sentence that answers a recorded user the listing
        # holds as well, because that sentence made it too: naming 00's tree
        # rests on 00 being listed, and says nothing about the entry the walk
        # may have stopped at before reaching anything else.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 00\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
            inaccessible=["/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_REACH_UNESTABLISHED
        assert "Vita3K's own listing can end at 01" in caveat.message
        assert "every user Vita3K itself would list is stated" not in caveat.message
        # The head of that sentence says what was found and no more: a walk
        # that throws at 01 before reaching 00 leaves gui.users without 00 and
        # opens the user manager (gui.cpp:689), so the sentence may not say the
        # emulator's own list holds this user, nor that a launch reopens it.
        assert "among the ones listed here" in caveat.message
        assert "among the ones Vita3K itself would list" not in caveat.message
        assert "reopens exactly that user" not in caveat.message

    def test_vita3k_a_recorded_user_the_walk_may_not_reach_does_not_take_the_headline(self):
        # The same reading with two users listed, which is what makes the
        # headline visible: 01 is recorded and listed, so the answer used to
        # name 01's tree — while 02, an entry whose own stat failed, can end
        # the walk before it reaches either, and the order that walk takes is
        # the directory's own. So the headline does not follow the record; the
        # tree named is the first user listed, the way every state that
        # settles nothing names it while a user IS listed — where none is, the
        # same ending names the compiled stand-in instead.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
                "/mnt/sd/vita/ux0/user/01/user.xml": self._user_xml("01"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
            inaccessible=["/mnt/sd/vita/ux0/user/02"],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/vita/ux0/user/00/savedata"
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_REACH_UNESTABLISHED
        assert caveat.data["configured_user"] == "01"
        assert caveat.data["unestablished"] == ("02",)
        assert "the tree named is the first user listed" in caveat.message
        assert "the order that walk takes is the directory's own" in caveat.message

    def test_vita3k_the_recorded_users_sentence_keeps_its_head_where_nothing_truncates(self):
        # The same state with every entry decided: nothing can end the walk
        # early, so the head is the unhedged one and the full-list claim stands.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 00\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_TREE_NAMED
        assert caveat.data["skipped"] == ("01",)
        assert "among the ones Vita3K itself would list" in caveat.message
        assert "reopens exactly that user" in caveat.message
        assert "every user Vita3K itself would list is stated" in caveat.message
        assert "listing can end at" not in caveat.message

    def test_vita3k_an_undecided_entry_that_cannot_end_the_walk_leaves_the_head_alone(self):
        # The case that separates the two conditions, and the one an answer
        # keyed on "is anything undecided?" would get wrong. 01's user.xml
        # could not be read, so the survey leaves 01 undecided and the stated
        # users are not claimed to be the whole list — but load_file failing on
        # 01 ends nothing (user_management.cpp:89), so the walk still reaches
        # 00, gui.users holds it, and the head keeps both of its claims.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 00\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
                "/mnt/sd/vita/ux0/user/01/user.xml": {"status": "unreadable"},
            },
            dirs=["/mnt/sd/vita/ux0/user/00", "/mnt/sd/vita/ux0/user/01"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["reason"] == VITA3K_TREE_NAMED
        assert caveat.data["unestablished"] == ("01",)
        assert "among the ones Vita3K itself would list" in caveat.message
        assert "reopens exactly that user" in caveat.message
        # The claim beside that head is still the short one: 01 may be a user
        # the emulator lists, so the stated users are not its whole list.
        assert (
            "the users stated are the ones established here rather than every user Vita3K "
            "itself would list" in caveat.message
        )
        assert "every user Vita3K itself would list is stated" not in caveat.message
        assert "listing can end at" not in caveat.message

    def test_vita3k_two_entries_that_can_end_the_walk_are_one_ending_not_two(self):
        # The walk ends at whichever such entry it reaches first and throws on,
        # which is one ending however many entries could be it — so the clause
        # says "any of" rather than naming a series of endings.
        p = self._answer(
            "psvita",
            files={
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_USER_00_XML: self._user_xml("00"),
            },
            dirs=["/mnt/sd/vita/ux0/user/00"],
            inaccessible=["/mnt/sd/vita/ux0/user/01", "/mnt/sd/vita/ux0/user/02"],
        )
        assert not isinstance(p, atlas.Unresolved)
        caveat = self._user_caveat(p)
        assert caveat.data["unestablished"] == ("01", "02")
        assert "Vita3K's own listing can end at any of 01 and 02" in caveat.message

    def test_the_listing_is_complete_only_when_both_globs_are(self):
        # The two globs share one walk on both machines, so nothing in the
        # tree can fail one and not the other — the merge rule is pinned with
        # a machine that answers the hidden-name glob short.
        from atlas.installations import (
            _per_user_listing,  # pyright: ignore[reportPrivateUsage] - the merge is the unit under test
        )

        machine = _HalfBlind({}, dirs=[f"{RPCS3_HOME}/00000001"])
        found = _per_user_listing(machine, RPCS3_HOME)
        assert found.listing.status == GLOB_INCOMPLETE
        assert found.listing.unreadable == (RPCS3_HOME,)
        assert found.users == ("00000001",)
        assert found.unstatable == ()


class TestTheVita3kBuildPicksTheRule:
    """Which build runs decides which rule picks the user, and the two halves stay paired.

    The machine-level behaviour of each build is in the vector family; these
    hold the joints the vectors cannot reach — the card and the code agreeing
    about which builds there are, and the reads at the edges of the build
    file and the map order.
    """

    BASE = TestTheUserAPerUserTreeWouldOpen.BASE
    USERS = {
        VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\nuser-id: 01\n",
        "/mnt/sd/vita/ux0/user/00/user.xml": '<?xml version="1.0"?>\n<user id="00"/>\n',
        "/mnt/sd/vita/ux0/user/01/user.xml": '<?xml version="1.0"?>\n<user id="01"/>\n',
    }
    DIRS = ("/mnt/sd/vita/ux0/user/00/savedata", "/mnt/sd/vita/ux0/user/01/savedata")

    def _caveat(self, files):
        rd = _retrodeck(
            {**self.BASE, **self.USERS, **files}, dirs=["/mnt/sd/retrodeck/saves", *self.DIRS]
        )
        p = placed(rd.emulators_for("psvita").entries[0].savefile_location())
        stated = [c for c in p.caveats if c.code == atlas.CAVEAT_CORE_MODE_UNESTABLISHED]
        assert len(stated) == 1
        return p, stated[0]

    def test_the_card_and_the_code_know_the_same_builds(self):
        from atlas.installations import (
            _VITA3K_BUILD_SELECTIONS,  # pyright: ignore[reportPrivateUsage] - the pairing is the unit under test
            _VITA3K_BUILD_SOURCES,  # pyright: ignore[reportPrivateUsage] - the pairing is the unit under test
        )
        from atlas.standalone_saves import lookup_standalone_save_card

        card = lookup_standalone_save_card("VITA3K")
        assert card is not None
        releases = {build.release for build in card.builds}
        assert releases == set(_VITA3K_BUILD_SELECTIONS) == set(_VITA3K_BUILD_SOURCES)

    def test_a_pinned_build_without_a_rule_fails_loudly(self, monkeypatch):
        from atlas import installations

        monkeypatch.delitem(installations._VITA3K_BUILD_SOURCES, "4103")  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(ValueError, match="shipped out of step"):
            self._caveat({VITA3K_COMPONENT_VERSION: "4103\n"})

    def test_each_pinned_build_answers_by_its_own_rule(self):
        # The same machine under the two builds: 3996 names the recorded user
        # for a frontend launch, 4103 for every start — the same reason here,
        # told apart by the build each states and the sources each carries.
        for release, revision in (("3996", "cb1f592c"), ("4103", "e6ac4272")):
            p, caveat = self._caveat({VITA3K_COMPONENT_VERSION: f"{release}\n"})
            assert caveat.data["build"] == release
            assert caveat.data["reason"] == atlas.REASON_CONFIGURED_USER_TREE_NAMED
            assert f"commit is {revision}" in p.sources[0]

    def test_an_unreadable_build_file_states_no_build(self):
        _, caveat = self._caveat({VITA3K_COMPONENT_VERSION: {"status": "unreadable"}})
        assert caveat.data["reason"] == atlas.REASON_EMULATOR_BUILD_UNESTABLISHED
        assert "build" not in caveat.data
        assert "could not be read" in caveat.message

    def test_an_empty_build_file_is_the_empty_value_read(self):
        # Something was read, and it names no build atlas reads: the value is
        # stated as read rather than dropped as if nothing had been.
        _, caveat = self._caveat({VITA3K_COMPONENT_VERSION: "\n"})
        assert caveat.data["reason"] == atlas.REASON_EMULATOR_BUILD_UNESTABLISHED
        assert caveat.data["build"] == ""

    def test_an_unread_build_outranks_a_short_listing(self):
        # Neither build's rule applies, so the reason says the build is not
        # established even where the user root could not be listed — and the
        # listing's own failure is still stated, by the caveat that names it.
        rd = _retrodeck(
            {**self.BASE, **self.USERS, VITA3K_COMPONENT_VERSION: "5000\n"},
            dirs=["/mnt/sd/retrodeck/saves", *self.DIRS],
            unlistable=["/mnt/sd/vita/ux0/user"],
        )
        p = placed(rd.emulators_for("psvita").entries[0].savefile_location())
        codes = [c.code for c in p.caveats]
        assert atlas.CAVEAT_SAVE_DIR_UNLISTABLE in codes
        caveat = next(c for c in p.caveats if c.code == atlas.CAVEAT_CORE_MODE_UNESTABLISHED)
        assert caveat.data["reason"] == atlas.REASON_EMULATOR_BUILD_UNESTABLISHED
        assert caveat.data["build"] == "5000"
        assert "could not be listed either" in caveat.message

    @pytest.mark.parametrize(
        ("release", "said"),
        [
            ("3996", "the tree named is the one the emulator starts with"),
            ("4103", "the emulator does not start from such a root"),
        ],
    )
    def test_an_unlistable_user_root_is_told_by_the_build(self, release, said):
        # At 4103 load_users' fs::is_empty throws on a root it cannot open and
        # nothing catches it, so the stand-in is not a tree the emulator starts
        # with; 3996 keeps the sentence the shared assembly states.
        rd = _retrodeck(
            {**self.BASE, **self.USERS, VITA3K_COMPONENT_VERSION: f"{release}\n"},
            dirs=["/mnt/sd/retrodeck/saves", *self.DIRS],
            unlistable=["/mnt/sd/vita/ux0/user"],
        )
        p = placed(rd.emulators_for("psvita").entries[0].savefile_location())
        caveat = next(c for c in p.caveats if c.code == atlas.CAVEAT_CORE_MODE_UNESTABLISHED)
        assert caveat.data["reason"] == atlas.REASON_USER_LISTING_UNESTABLISHED
        assert said in caveat.message

    def test_an_entry_that_can_end_the_walk_is_named_where_no_user_is_listed(self):
        # Nothing listed and one entry whose stat failed: the third outcome
        # beside "a user opens" and "user 00 is created" is the throw that
        # ends the emulator, and the sentence names it.
        rd = _retrodeck(
            {
                **self.BASE,
                VITA3K_CONFIG_YML: "pref-path: /mnt/sd/vita\n",
                VITA3K_COMPONENT_VERSION: "4103\n",
            },
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/vita/ux0/user"],
            inaccessible=["/mnt/sd/vita/ux0/user/02"],
        )
        p = placed(rd.emulators_for("psvita").entries[0].savefile_location())
        caveat = next(c for c in p.caveats if c.code == atlas.CAVEAT_CORE_MODE_UNESTABLISHED)
        assert caveat.data["reason"] == atlas.REASON_LISTED_USER_ACCOUNT_UNESTABLISHED
        assert "where its walk ends at 02, the emulator ends with it" in caveat.message

    # One config.yml per refusal the resolver can give before any rule picks a
    # user, each with the data key it adds beside token and config.
    REFUSALS = {
        "config-unreadable": ({"status": "unreadable"}, None),
        "construct-refused": ("pref-path: &here /mnt/sd/vita\n", "reason"),
        "pref-path-unread": ("pref-path:\n  - /mnt/sd/vita\n", "key"),
        "pref-path-unset": ("user-id: 01\n", None),
        "pref-path-untranslatable": ("pref-path: /app/nowhere/vita\n", "path"),
    }

    @pytest.mark.parametrize("refusal", sorted(REFUSALS))
    @pytest.mark.parametrize("release", ["3996\n", "4103\n", "5000\n", None])
    def test_a_refusal_names_the_build_it_was_read_under(self, refusal, release):
        # The same rule as the per-user caveat: the release read wherever one
        # was read, a pinned one or not, and no key where nothing was read.
        config, added = self.REFUSALS[refusal]
        files = {**self.BASE, VITA3K_CONFIG_YML: config}
        if release is None:
            del files[VITA3K_COMPONENT_VERSION]
        else:
            files[VITA3K_COMPONENT_VERSION] = release
        outcome = _retrodeck(files, dirs=["/mnt/sd/retrodeck/saves"]).emulators_for(
            "psvita"
        ).entries[0].savefile_location()
        assert isinstance(outcome, atlas.Unresolved)
        assert outcome.data["token"] == "VITA3K"
        if added is not None:
            assert added in outcome.data
        if release is None:
            assert "build" not in outcome.data
        else:
            assert outcome.data["build"] == release.strip()

    def test_the_first_listed_id_is_the_smallest_by_bytes(self):
        from atlas.installations import (
            _vita3k_first_listed,  # pyright: ignore[reportPrivateUsage] - the map order is the unit under test
        )

        # std::string compares bytes, so an upper-case letter sorts before a
        # lower-case one and a multi-byte character after every ASCII one.
        assert _vita3k_first_listed(("a", "B")) == "B"
        assert _vita3k_first_listed(("é", "z")) == "z"
        assert _vita3k_first_listed(("00", "", "01")) == ""
        # A name read off the disk that is not UTF-8 sorts by the bytes it has.
        assert _vita3k_first_listed(("\udcff", "z")) == "z"


class TestEmuDeckStandaloneLaunchers:
    """The launcher route's refusal corners the vector family does not carry."""

    OVERLAY = (
        '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>wiiu</name>\n'
        "    <path>%ROMPATH%/wiiu/roms</path>\n    <extension>.rpx</extension>\n"
        '    <command label="Cemu (Native)">/bin/bash /home/deck/Emulation/tools/launchers/cemu.sh'
        " -f -g %ROM%</command>\n"
        "  </system>\n  <system>\n    <name>atarijaguar</name>\n"
        "    <path>%ROMPATH%/atarijaguar</path>\n    <extension>.j64</extension>\n"
        '    <command label="BigPEmu (Proton)">/bin/bash /home/deck/Emulation/tools/launchers/bigpemu.sh'
        " %ROM%</command>\n"
        "  </system>\n  <system>\n    <name>n64</name>\n"
        "    <path>%ROMPATH%/n64</path>\n    <extension>.z64</extension>\n"
        '    <command label="Somewhere Else">/usr/bin/some-emulator %ROM%</command>\n'
        "  </system>\n  <system>\n    <name>n3ds</name>\n"
        "    <path>%ROMPATH%/n3ds</path>\n    <extension>.3ds</extension>\n"
        '    <command label="Azahar (Standalone)">%EMULATOR_AZAHAR% %ROM%</command>\n'
        "  </system>\n</systemList>\n"
    )
    BASE = {
        EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\nsavesPath="$HOME/Emulation/saves"\n',
        f"{HOME}/ES-DE/custom_systems/es_systems.xml": OVERLAY,
        f"{HOME}/.config/Cemu/settings.xml": (
            "<content><mlc_path>/home/deck/Emulation/roms/wiiu/mlc01</mlc_path></content>"
        ),
    }

    def _answer(self, system, files=None, **kwargs):
        machine = FixtureMachine({**self.BASE, **(files or {})}, **kwargs)
        ed = atlas.EmuDeck(HOME, machine)
        return ed.emulators_for(system).entries[0].savefile_location()

    def test_an_unallowlisted_launcher_stays_unsupported(self):
        # bigpemu.sh is a real EmuDeck launcher, and nobody has established
        # its wiring — the allowlist is per emulator, never the directory.
        p = self._answer("atarijaguar")
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_STANDALONE

    def test_a_command_naming_no_launcher_stays_unsupported(self):
        p = self._answer("n64")
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_STANDALONE

    def test_with_nothing_installed_the_launcher_falls_to_proton(self):
        # cemu.sh probes the AppImage, then the flatpak, and otherwise runs
        # the Windows build — an empty machine ends there.
        p = self._answer("wiiu", dirs=[f"{HOME}/Applications"])
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_STANDALONE_VARIANT_UNESTABLISHED
        assert p.data["variant"] == "proton"

    def test_a_user_installed_flatpak_is_found_by_the_second_probe(self):
        p = self._answer(
            "wiiu",
            dirs=[
                f"{HOME}/Applications",
                f"{HOME}/.local/share/flatpak/app/info.cemu.Cemu",
            ],
        )
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_STANDALONE_VARIANT_UNESTABLISHED
        assert p.data["variant"] == "flatpak"

    def _entry(self, system, files=None, **kwargs):
        machine = FixtureMachine({**self.BASE, **(files or {})}, **kwargs)
        return atlas.EmuDeck(HOME, machine).emulators_for(system).entries[0]

    @pytest.mark.parametrize("question", ["texture_pack_location", "mod_location"])
    def test_the_other_questions_refuse_at_the_same_gate_the_save_route_does(self, question):
        # The gate is shared by all four questions since #255; only the save
        # route's refusals had a test, so the texture and mod ones could have
        # answered from a tree their binary never reads and nothing would say.
        entry = self._entry(
            "wiiu",
            dirs=[
                f"{HOME}/Applications",
                f"{HOME}/.local/share/flatpak/app/info.cemu.Cemu",
            ],
        )
        outcome = getattr(entry, question)()
        assert isinstance(outcome, atlas.Unresolved)
        assert outcome.code == atlas.UNRESOLVED_STANDALONE_VARIANT_UNESTABLISHED
        assert outcome.data["variant"] == "flatpak"

    @pytest.mark.parametrize("question", ["texture_pack_location", "mod_location"])
    def test_the_other_questions_refuse_a_proton_launch_too(self, question):
        entry = self._entry("wiiu", dirs=[f"{HOME}/Applications"])
        outcome = getattr(entry, question)()
        assert isinstance(outcome, atlas.Unresolved)
        assert outcome.code == atlas.UNRESOLVED_STANDALONE_VARIANT_UNESTABLISHED
        assert outcome.data["variant"] == "proton"

    def test_an_unlistable_applications_directory_is_not_a_no(self):
        # The launcher would still look there — an unreadable directory makes
        # the pick unestablished, never "no AppImage, so Proton".
        p = self._answer("wiiu", unlistable=[f"{HOME}/Applications"])
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_STANDALONE_VARIANT_UNESTABLISHED
        assert p.data["variant"] == "unestablished"

    def test_the_appimage_match_is_case_insensitive_like_the_launchers_find(self):
        # find -iname "Cemu*.AppImage" (cemu.sh:42) — a lowercase file still counts.
        p = self._answer("wiiu", files={f"{HOME}/Applications/cemu-2.6.appimage": ""})
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir.endswith("/mlc01/usr/save/<save_id>")

    def test_a_token_entry_goes_through_the_same_variant_gate(self):
        # EmuDeck overlays also name emulators by %EMULATOR_...% token — the
        # binary is still picked at run time (ES-DE's find rules), so the
        # same AppImage-first gate applies.
        p = self._answer(
            "n3ds",
            files={
                f"{HOME}/Applications/azahar.AppImage": "",
                f"{HOME}/.config/azahar-emu/qt-config.ini": (
                    "[Data%20Storage]\nuse_custom_storage=true\n"
                    "use_custom_storage\\default=false\n"
                    "sdmc_directory=/home/deck/Emulation/storage/azahar/sdmc/\n"
                    "sdmc_directory\\default=false\n"
                ),
            },
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir.startswith("/home/deck/Emulation/storage/azahar/sdmc/")
        assert p.dir.endswith("/title/<save_id>/data/00000001")

    def test_a_token_entry_with_only_a_flatpak_refuses_the_variant(self):
        p = self._answer(
            "n3ds",
            dirs=[
                f"{HOME}/Applications",
                "/var/lib/flatpak/app/io.github.azahar.Azahar",
            ],
        )
        assert isinstance(p, atlas.Unresolved)
        assert p.code == atlas.UNRESOLVED_STANDALONE_VARIANT_UNESTABLISHED
        assert p.data["variant"] == "flatpak"

    MELONDS_OVERLAY = (
        '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>nds</name>\n'
        "    <path>%ROMPATH%/nds</path>\n    <extension>.nds</extension>\n"
        '    <command label="melonDS (Standalone)">/bin/bash '
        "/home/deck/Emulation/tools/launchers/melonds.sh %ROM%</command>\n"
        '    <command label="melonDS (Token)">%EMULATOR_MELONDS% -f %ROM%</command>\n'
        "  </system>\n</systemList>\n"
    )
    MELONDS_APP_INI = f"{HOME}/.var/app/net.kuribo64.melonDS/config/melonDS/melonDS.ini"

    def _melonds(self, files=None, **kwargs):
        merged = {
            **self.BASE,
            f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.MELONDS_OVERLAY,
            **(files or {}),
        }
        return atlas.EmuDeck(HOME, FixtureMachine(merged, **kwargs))

    def test_melonds_launcher_pins_the_flatpak_over_any_appimage(self):
        # melonds.sh performs no probe — it runs the installed flatpak
        # outright (melonds.sh:4) — so an AppImage under ~/Applications must
        # NOT reroute the answer to the host tree: the app's own INI governs.
        ed = self._melonds(
            {
                f"{HOME}/Applications/melonDS.AppImage": "",
                f"{HOME}/.config/melonDS/melonDS.ini": "SaveFilePath=/wrong/host/tree\n",
                self.MELONDS_APP_INI: "SaveFilePath=/home/deck/Emulation/saves/melonds/saves\n",
            }
        )
        p = ed.emulators_for("nds").entries[0].savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/home/deck/Emulation/saves/melonds/saves"
        assert p.file_set.files == ("<rom_stem>.sav",)

    def test_melonds_token_route_answers_from_the_flatpaks_own_homes(self):
        # The token goes through the probe: no AppImage, the installed
        # flatpak matches — and the card names its app id, so the variant
        # answers from ~/.var/app instead of refusing.
        ed = self._melonds(
            {self.MELONDS_APP_INI: "SaveFilePath=/home/deck/Emulation/saves/melonds/saves\n"},
            dirs=[
                f"{HOME}/Applications",
                "/var/lib/flatpak/app/net.kuribo64.melonDS",
            ],
        )
        entry = next(e for e in ed.emulators_for("nds").entries if e.label == "melonDS (Token)")
        p = entry.savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/home/deck/Emulation/saves/melonds/saves"

    def test_melonds_flatpak_without_any_config_lands_beside_the_rom(self):
        ed = self._melonds(
            dirs=[
                f"{HOME}/Applications",
                "/var/lib/flatpak/app/net.kuribo64.melonDS",
            ],
        )
        entry = next(e for e in ed.emulators_for("nds").entries if e.label == "melonDS (Token)")
        p = entry.savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.root_kind == "content_directory"

    def test_melonds_firmware_token_follows_the_same_gate(self):
        ed = self._melonds(
            dirs=[
                f"{HOME}/Applications",
                "/var/lib/flatpak/app/net.kuribo64.melonDS",
            ],
        )
        assert ed.standalone_firmware_token("%EMULATOR_MELONDS% -f %ROM%") == "MELONDS"

    def test_an_unpacked_binary_is_a_variant_of_its_own(self):
        # EmuDeck unpacks some emulators out of their AppImage and keeps the
        # executable at ~/Applications/<Name>/<Name> (emuDeckVita3K.sh:21-24),
        # which is where ES-DE's own find rule looks right after the AppImage
        # patterns. The directory alone is not enough — the executable inside
        # it is what the probe answers on.
        machine = FixtureMachine(
            {**self.BASE, f"{HOME}/Applications/Vita3K/Vita3K": ""},
        )
        ed = atlas.EmuDeck(HOME, machine)
        assert ed.standalone_firmware_token("%EMULATOR_VITA3K% %ROM%") == "VITA3K"

    def test_a_directory_without_the_executable_is_not_the_binary_variant(self):
        machine = FixtureMachine(
            self.BASE, dirs=[f"{HOME}/Applications/Vita3K"]
        )
        ed = atlas.EmuDeck(HOME, machine)
        assert ed.standalone_firmware_token("%EMULATOR_VITA3K% %ROM%") is None

    def test_a_flatpak_the_table_names_no_id_for_still_refuses_the_firmware_token(self):
        # The settings table states that EmuDeck installs Azahar as an
        # AppImage, so no app id is established for it — a flatpak-only launch
        # stays ungated for firmware exactly as it does for saves.
        ed = self._melonds(
            dirs=[
                f"{HOME}/Applications",
                "/var/lib/flatpak/app/io.github.azahar.Azahar",
            ],
        )
        assert ed.standalone_firmware_token("%EMULATOR_AZAHAR% %ROM%") is None

    def test_an_emulator_with_no_row_refuses_the_firmware_token_as_before(self):
        # A token the table carries no row for reaches the same reading and
        # gets no app id from it — the answer stays "nothing established",
        # never a raise and never a guessed tree.
        ed = self._melonds(
            dirs=[
                f"{HOME}/Applications",
                "/var/lib/flatpak/app/uk.org.6809.xroar",
            ],
        )
        assert ed.standalone_firmware_token("%EMULATOR_XROAR% %ROM%") is None

    def test_an_emulator_with_no_save_card_is_gated_on_its_own_install(self):
        # MAME has no save card at all, which is what used to make its trees
        # unreachable however much else was established (#288).
        ed = self._melonds(
            dirs=[
                f"{HOME}/Applications",
                "/var/lib/flatpak/app/org.mamedev.MAME",
            ],
        )
        assert ed.standalone_firmware_token("%EMULATOR_MAME% %ROM%") == "MAME"


class TestEmuDeck:
    def test_settings_parse_and_roots(self):
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\nsavesPath="$HOME/Emulation/saves"\n',
                f"{HOME}/Emulation/saves/.keep": "",
                f"{HOME}/Emulation/bios/.keep": "",
            }
        )
        ed = atlas.EmuDeck(HOME, machine)
        assert ed.root() == f"{HOME}/Emulation"
        assert ed.saves_root() == f"{HOME}/Emulation/saves"
        # No standalone RetroArch cfg in this fixture: the companion issue is
        # the only one — roots are fine.
        assert ed.health().codes == (atlas.HEALTH_ISSUE_COMPANION_CONFIG_MISSING,)

    def test_partially_quoted_marker_paths_read_the_way_source_reads_them(self):
        # What the app-driven installer actually writes: every path key quotes
        # only its jq-read prefix (jsonToBashVars.sh:116-123 @ 863ab69), and
        # bash concatenates the segments into one word. The parse must too, or
        # every marker-derived root is a path that exists nowhere and health
        # false-alarms root-missing on a healthy machine.
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: (
                    'romsPath="/run/media/deck/Emulation"/Emulation/roms\n'
                    'savesPath="/run/media/deck/Emulation"/Emulation/saves\n'
                    'biosPath="/run/media/deck/Emulation"/Emulation/bios\n'
                ),
                STANDALONE_CFG: (
                    'savefile_directory = "/run/media/deck/Emulation/Emulation/saves/retroarch/saves"\n'
                ),
                "/run/media/deck/Emulation/Emulation/saves/retroarch/saves/.keep": "",
                "/run/media/deck/Emulation/Emulation/bios/.keep": "",
            }
        )
        ed = atlas.EmuDeck(HOME, machine)
        assert ed.root() == "/run/media/deck/Emulation/Emulation"
        assert ed.saves_root() == "/run/media/deck/Emulation/Emulation/saves"
        assert ed.bios_dir() == "/run/media/deck/Emulation/Emulation/bios"
        assert ed.health().codes == ()

    def test_single_quoted_and_bare_marker_values_dequote_alike(self):
        # The other shapes a real marker carries: a whole-single-quoted value
        # and a bare one read the same as the double-quoted stock shape.
        for marker in (
            "romsPath='/x/Emulation/roms'\n",
            "romsPath=/x/Emulation/roms\n",
            'romsPath="/x"/Emulation/roms\n',
        ):
            ed = atlas.EmuDeck(HOME, FixtureMachine({EMUDECK_SETTINGS: marker}))
            assert ed.root() == "/x/Emulation", marker

    def test_home_expands_after_the_quotes_come_off(self):
        # A $HOME inside a quoted segment concatenated with a bare one: the
        # dequoting yields the word bash would, and the expansion runs on it.
        machine = FixtureMachine({EMUDECK_SETTINGS: 'romsPath="$HOME"/Emulation/roms\n'})
        assert atlas.EmuDeck(HOME, machine).root() == f"{HOME}/Emulation"

    def test_unterminated_quote_stays_verbatim(self):
        # The discriminating direction: bash refuses a line whose quote never
        # closes, and atlas does not emulate a shell — the value stays
        # verbatim, so the derived root is visibly not a real path and health
        # states root-missing instead of a silently invented dequoting.
        machine = FixtureMachine({EMUDECK_SETTINGS: 'romsPath="/x/Emulation/roms\n'})
        ed = atlas.EmuDeck(HOME, machine)
        assert ed.root() == '"/x/Emulation'
        assert atlas.HEALTH_ISSUE_ROOT_MISSING in ed.health().codes

    def test_savefile_location_reads_standalone_cfg(self):
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: 'savesPath="$HOME/Emulation/saves"\nromsPath="$HOME/Emulation/roms"\n',
                STANDALONE_CFG: (
                    'savefile_directory = "/home/deck/Emulation/saves/retroarch/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\n'
                    'sort_savefiles_enable = "false"\n'
                ),
                f"{HOME}/Emulation/roms/gba/Game.zip": "",
                f"{HOME}/Emulation/saves/retroarch/saves/.keep": "",
            }
        )
        ed = atlas.EmuDeck(HOME, machine)
        p = placed(ed.savefile_location(content_path=f"{HOME}/Emulation/roms/gba/Game.zip"))
        assert p.dir == "/home/deck/Emulation/saves/retroarch/saves"
        assert p.root_kind == atlas.ROOT_SAVEFILE_DIRECTORY


class TestEmuDeckEsdeCatalogue:
    """The edges of the ES-DE side the vectors do not pin: presence decisions,
    the marker cross-check's silence, the per-branch refusals of the ROM
    resolution in the sealed state, and the roms_dir root question. The stock
    shapes live in the vectors."""

    OVERLAY = (
        '<?xml version="1.0"?><systemList><system><name>atarijaguar</name>'
        "<path>%ROMPATH%/atarijaguar</path><extension>.j64 .J64</extension>"
        '<command label="Virtual Jaguar">%EMULATOR_RETROARCH% -L %CORE_RETROARCH%/virtualjaguar_libretro.so %ROM%</command>'
        "</system></systemList>"
    )
    MARKER = 'romsPath="$HOME/Emulation/roms"\nsavesPath="$HOME/Emulation/saves"\n'
    APPIMAGE = f"{HOME}/Applications/ES-DE.AppImage"

    def _emudeck(self, files, **kwargs):
        base = {
            EMUDECK_SETTINGS: self.MARKER,
            STANDALONE_CFG: 'savefile_directory = "/home/deck/Emulation/saves"\n',
            f"{HOME}/Emulation/saves/.keep": "",
        }
        base.update(files)
        return atlas.EmuDeck(HOME, FixtureMachine(base, **kwargs))

    def _codes(self, answer):
        return [c.code for c in answer.caveats]

    EXCLUSIVE_OVERLAY = (
        '<?xml version="1.0"?><loadExclusive/>'
        "<systemList><system><name>atarijaguar</name>"
        "<path>%ROMPATH%/atarijaguar</path><extension>.j64</extension>"
        '<command label="Virtual Jaguar">%EMULATOR_RETROARCH% -L %CORE_RETROARCH%/virtualjaguar_libretro.so %ROM%</command>'
        "</system></systemList>"
    )
    VENDORED = "_vendor.backports.zstd"

    @pytest.fixture(autouse=True)
    def _registry_left_empty(self):
        """The zstd registry is process-global: no test in this class may hand a provider to the next."""
        yield
        atlas.register_zstd_provider(None)

    def _host_provider(self):
        return types.SimpleNamespace(decompress=lambda data: data, __name__=self.VENDORED)

    def test_the_catalogue_provenance_names_the_zstd_provider(self):
        # Whether the sealed layer can be opened at all is the runtime's
        # capability, so the provenance says which provider it holds — here
        # one the host handed over under its own vendored name.
        atlas.register_zstd_provider(self._host_provider())
        ed = self._emudeck({f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY})
        named = f"zstd images go through the host's registered provider {self.VENDORED}"
        assert any(named in source for source in ed.emulators_for("atarijaguar").sources)

    def test_the_provenance_names_no_provider_where_the_runtime_has_none(self, monkeypatch):
        # Nothing registered and neither name importable: the sentence stays
        # exactly what it was, with no hole left showing.
        monkeypatch.setitem(sys.modules, "compression.zstd", None)
        monkeypatch.setitem(sys.modules, "backports.zstd", None)
        ed = self._emudeck({f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY})
        source = ed.emulators_for("atarijaguar").sources[0]
        assert source.endswith("where the runtime can open it)")
        assert "{" not in source

    def test_the_provenance_names_the_module_the_probe_imported(self, monkeypatch):
        # The phrasing a runtime that imports the codec itself produces — CI's
        # 3.14 leg and the release bundle among them — with nothing registered.
        monkeypatch.setitem(
            sys.modules, "compression.zstd", types.SimpleNamespace(decompress=lambda data: data)
        )
        ed = self._emudeck({f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY})
        source = ed.emulators_for("atarijaguar").sources[0]
        assert source.endswith("zstd images go through compression.zstd)")

    def test_an_exclusive_catalogue_names_no_provider_at_all(self):
        # <loadExclusive/> means the overlay is the whole catalogue and the
        # image is opened by nobody — naming a codec there would describe a
        # read that never happens.
        atlas.register_zstd_provider(self._host_provider())
        ed = self._emudeck(
            {f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.EXCLUSIVE_OVERLAY}
        )
        sources = ed.emulators_for("atarijaguar").sources
        assert any("loadExclusive" in source for source in sources)
        assert not any(self.VENDORED in source for source in sources)

    def test_the_appdata_tree_alone_is_presence(self):
        # An AppImage moved away from a configuration that still runs: the
        # ~/ES-DE tree decides presence on its own.
        ed = self._emudeck({f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY})
        answer = ed.emulators_for("atarijaguar")
        assert [e.label for e in answer.entries] == ["Virtual Jaguar"]
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED in self._codes(answer)

    def test_the_appimage_alone_is_presence(self):
        # The reverse: EmuDeck's own installed-test (the AppImage stat) with no
        # appdata tree yet — sealed and empty, never the unestablished refusal.
        ed = self._emudeck({self.APPIMAGE: {"status": "invalid-text"}})
        codes = self._codes(ed.emulators_for("atarijaguar"))
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED in codes
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_UNESTABLISHED not in codes

    def test_a_quoted_marker_value_is_the_same_statement(self):
        # setSetting writes bare values; a hand-edited quoted one parses the
        # same (the parser quote-strips), so agreement stays silent.
        ed = self._emudeck(
            {
                EMUDECK_SETTINGS: self.MARKER + 'doInstallESDE="true"\n',
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
            }
        )
        assert atlas.CAVEAT_FRONTEND_MARKER_MISMATCH not in self._codes(ed.emulators_for("atarijaguar"))

    def test_a_marker_that_states_neither_true_nor_false_stays_silent(self):
        # No doInstallESDE key: nothing is stated, so no disagreement can be
        # manufactured — in either presence state.
        with_esde = self._emudeck({f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY})
        without = self._emudeck({})
        assert atlas.CAVEAT_FRONTEND_MARKER_MISMATCH not in self._codes(with_esde.emulators_for("gb"))
        assert atlas.CAVEAT_FRONTEND_MARKER_MISMATCH not in self._codes(without.emulators_for("gb"))

    def test_a_marker_value_that_is_neither_true_nor_false_stays_silent(self):
        # The value case, not only the absent key: jq emits `null` for a
        # missing installFrontends key (jsonToBashVars.sh:71), so
        # doInstallESDE=null is a real marker state — and it states nothing.
        # With ES-DE present, treating "not true" as "stated false" would
        # manufacture a disagreement out of silence; these pin that it cannot.
        for value in ("null", "yes"):
            ed = self._emudeck(
                {
                    EMUDECK_SETTINGS: self.MARKER + f"doInstallESDE={value}\n",
                    f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                }
            )
            assert atlas.CAVEAT_FRONTEND_MARKER_MISMATCH not in self._codes(
                ed.emulators_for("atarijaguar")
            ), value

    def test_unreadable_settings_refuse_the_rom_directory(self):
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/ES-DE/settings/es_settings.xml": {"status": "unreadable"},
            }
        )
        placement = ed.rom_location("atarijaguar")
        assert placement.dir is None
        assert placement.extensions == (".j64", ".J64")
        codes = self._codes(placement)
        assert atlas.CAVEAT_FRONTEND_SETTINGS_UNREADABLE in codes
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED in codes

    def test_a_relative_rom_directory_is_refused_not_guessed(self):
        # Relative resolves against the ES-DE process's working directory,
        # which atlas has not established — unlike ~, which the frontend
        # expands against a home this handle knows.
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/ES-DE/settings/es_settings.xml": '<string name="ROMDirectory" value="Emulation/roms" />',
            }
        )
        placement = ed.rom_location("atarijaguar")
        assert placement.dir is None
        assert atlas.CAVEAT_ROM_PATH_UNRESOLVED in self._codes(placement)

    def test_a_refusal_names_the_raw_text_even_when_a_tilde_expanded(self):
        # Emulation/~/roms expands and is still relative: the refusal must
        # carry the setting's own text — the value whose remedy is an edit —
        # never the half-expanded string.
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/ES-DE/settings/es_settings.xml": '<string name="ROMDirectory" value="Emulation/~/roms" />',
            }
        )
        placement = ed.rom_location("atarijaguar")
        assert placement.dir is None
        caveat = next(c for c in placement.caveats if c.code == atlas.CAVEAT_ROM_PATH_UNRESOLVED)
        assert caveat.data["configured"] == "Emulation/~/roms"

    def test_a_tilde_rom_directory_expands_against_the_users_home(self):
        # ES-DE expands every ~ in the setting (FileData.cpp:289 via
        # expandHomePath), and this ES-DE's home is the user's own — the
        # launcher passes no --home.
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/ES-DE/settings/es_settings.xml": '<string name="ROMDirectory" value="~/Emulation/roms" />',
            }
        )
        placement = ed.rom_location("atarijaguar")
        assert placement.dir == f"{HOME}/Emulation/roms/atarijaguar"
        assert atlas.CAVEAT_ROM_PATH_UNRESOLVED not in self._codes(placement)

    def test_an_unset_rom_directory_resolves_the_upstream_default(self):
        # No es_settings.xml at all: ES-DE's own <home>/ROMs default applies —
        # against the user's real home, because EmuDeck launches with no --home.
        ed = self._emudeck({f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY})
        assert ed.rom_location("atarijaguar").dir == f"{HOME}/ROMs/atarijaguar"

    def test_an_unreadable_overlay_answers_empty_and_sealed(self):
        # The overlay is skipped like any malformed layer; with the bundled
        # layer sealed the enumeration is then empty — and says sealed, never
        # unreadable (the shadow is the only file whose failure means that).
        ed = self._emudeck(
            {f"{HOME}/ES-DE/custom_systems/es_systems.xml": {"status": "unreadable"}}
        )
        answer = ed.emulators_for("atarijaguar")
        assert answer.entries == ()
        codes = self._codes(answer)
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED in codes
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_UNREADABLE not in codes

    def test_the_firmware_route_reads_the_broken_shadow_as_unreadable(self):
        # The bundled layer on disk that cannot be read is the unreadable
        # catalogue on the firmware route too — never sealed, never the
        # machine-shaped unavailable — and the marker cross-check joins that
        # statement.
        ed = self._emudeck(
            {
                EMUDECK_SETTINGS: self.MARKER + "doInstallESDE=false\n",
                f"{HOME}/ES-DE/resources/systems/linux/es_systems.xml": {"status": "unreadable"},
            }
        )
        codes = self._codes(ed.firmware_for_system("gb"))
        status = codes.index(atlas.CAVEAT_EMULATOR_CATALOGUE_UNREADABLE)
        assert codes[status + 1] == atlas.CAVEAT_FRONTEND_MARKER_MISMATCH
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED not in codes
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_UNAVAILABLE not in codes

    def test_the_inventory_states_the_sealed_layer_once(self):
        # The inventory is about no single system, so the hole rides it once
        # with no system in its data — and it is the reason this answer may
        # name no standalone emulator without that being a fact about the
        # machine: a card the sealed layer alone declares was never reached.
        ed = self._emudeck({f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY})
        answer = ed.firmware_inventory()
        sealed = [c for c in answer.caveats if c.code == atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED]
        assert len(sealed) == 1
        assert sealed[0].data == {}
        assert atlas.CAVEAT_NO_FIRMWARE_DECLARATION not in self._codes(answer)

    def test_the_inventory_reads_the_broken_shadow_as_unreadable(self):
        # The same reading the per-system route makes of the same file: the
        # bundled layer on disk that cannot be read is the unreadable
        # catalogue, never the sealed one.
        ed = self._emudeck(
            {f"{HOME}/ES-DE/resources/systems/linux/es_systems.xml": {"status": "unreadable"}}
        )
        codes = self._codes(ed.firmware_inventory())
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_UNREADABLE in codes
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED not in codes
        assert atlas.CAVEAT_NO_FIRMWARE_DECLARATION not in codes

    def test_the_inventory_carries_the_cross_check_in_the_order_it_is_pinned(self):
        # The per-system route's order, on the answer about no single system:
        # the catalogue's own status leads, then the marker cross-check. One
        # builder states it for both routes, so a reordering there has to
        # fail here too.
        ed = self._emudeck(
            {
                EMUDECK_SETTINGS: self.MARKER + "doInstallESDE=false\n",
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
            }
        )
        codes = self._codes(ed.firmware_inventory())
        sealed = codes.index(atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED)
        assert codes[sealed + 1] == atlas.CAVEAT_FRONTEND_MARKER_MISMATCH

    def test_the_firmware_route_reads_the_readable_shadow_as_the_whole_catalogue(self):
        # A readable resource shadow IS the bundled layer, on disk: nothing is
        # sealed away, and a system it does not declare is genuinely not the
        # frontend's — with no catalogue-status statement to sit behind, the
        # cross-check LEADS the resolver's own caveats instead of following one.
        ed = self._emudeck(
            {
                EMUDECK_SETTINGS: self.MARKER + "doInstallESDE=false\n",
                f"{HOME}/ES-DE/resources/systems/linux/es_systems.xml": self.OVERLAY,
            }
        )
        codes = self._codes(ed.firmware_for_system("gb"))
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED not in codes
        assert codes.index(atlas.CAVEAT_FRONTEND_MARKER_MISMATCH) + 1 == codes.index(
            atlas.CAVEAT_SYSTEM_UNKNOWN
        )

    def test_a_cited_pair_firmware_answer_is_not_catalogue_informed(self):
        # A system no catalogue source of the installation names is answered
        # from the cores on every arrangement (#784 D50) — the catalogue is
        # never consulted, so neither its sealed statement nor the cross-check
        # has anything to qualify. The TI-83 is held here because a core it is
        # cited for, Numero, is installed (#784 D53).
        cores = TestADerivedEmulatorList.CORES_DIR
        ed = self._emudeck(
            {
                EMUDECK_SETTINGS: self.MARKER + "doInstallESDE=false\n",
                STANDALONE_CFG: TestADerivedEmulatorList.CFG,
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{cores}/numero_libretro.info": 'corename = "Numero"\nsystemname = "TI83"\nfirmware_count = "0"\n',
            },
            cores={f"{cores}/numero_libretro.so": {"library_name": "Numero"}},
        )
        codes = self._codes(ed.firmware_for_system(("romm", "ti-83")))
        assert atlas.CAVEAT_EMULATOR_LIST_DERIVED in codes
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED not in codes
        assert atlas.CAVEAT_FRONTEND_MARKER_MISMATCH not in codes

    def test_a_cleared_system_directory_refuses_before_the_catalogue(self):
        # root None: the resolver refused before consulting the catalogue, so
        # the answer carries neither the sealed statement nor the cross-check
        # — the same empty answer the route gave before the catalogue wiring.
        ed = self._emudeck(
            {
                EMUDECK_SETTINGS: self.MARKER + "doInstallESDE=false\n",
                STANDALONE_CFG: 'system_directory = ""\n',
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
            }
        )
        answer = ed.firmware_for_system("atarijaguar")
        assert answer.root is None
        codes = self._codes(answer)
        assert atlas.CAVEAT_SYSTEM_DIRECTORY_CLEARED in codes
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED not in codes
        assert atlas.CAVEAT_FRONTEND_MARKER_MISMATCH not in codes

    def test_roms_dir_answers_the_root_es_de_substitutes(self):
        # The root, not a system's directory — no <path> is applied to it.
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/ES-DE/settings/es_settings.xml": '<string name="ROMDirectory" value="/r" />',
            }
        )
        assert ed.roms_dir() == "/r"

    def test_roms_dir_does_not_follow_the_markers_roms_path(self):
        # settings.sh's romsPath is EmuDeck's bookkeeping; ES-DE's ROMDirectory
        # is what the frontend substitutes — the same cfg-over-marker rule as
        # RetroDECK's roms_dir, over this arrangement's files.
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/ES-DE/settings/es_settings.xml": (
                    '<string name="ROMDirectory" value="/mnt/sd/es-de-roms" />'
                ),
            }
        )
        assert ed.roms_dir() == "/mnt/sd/es-de-roms"

    def test_roms_dir_resolves_the_upstream_default_when_unset(self):
        # No es_settings.xml at all: ES-DE's own <home>/ROMs default applies —
        # the user's real home, because EmuDeck launches with no --home.
        ed = self._emudeck({f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY})
        assert ed.roms_dir() == f"{HOME}/ROMs"

    def test_roms_dir_refuses_without_es_de_on_disk(self):
        # No AppImage, no ~/ES-DE tree: there is no frontend whose %ROMPATH%
        # substitution this could be, so the default must not resolve either.
        assert self._emudeck({}).roms_dir() is None

    def test_roms_dir_refuses_rather_than_inventing_a_root(self):
        # A bare string cannot carry which way it refused, so it answers None
        # and the caveated route is rom_location(system).
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/ES-DE/settings/es_settings.xml": {"status": "unreadable"},
            }
        )
        assert ed.roms_dir() is None

    def test_roms_dir_resolves_the_default_beside_a_portable_txt(self):
        # An AppImage ES-DE never reads a portable.txt beside the image, so
        # the <home>/ROMs default derives from the user's home all the same...
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/Applications/portable.txt": "",
            }
        )
        assert ed.roms_dir() == f"{HOME}/ROMs"

    def test_roms_dir_answers_a_configured_root_beside_a_portable_txt(self):
        # ...and a configured absolute value is answered as it is without one.
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/Applications/portable.txt": "",
                f"{HOME}/ES-DE/settings/es_settings.xml": '<string name="ROMDirectory" value="/r" />',
            }
        )
        assert ed.roms_dir() == "/r"

    def test_roms_dir_refuses_a_relative_setting(self):
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/ES-DE/settings/es_settings.xml": (
                    '<string name="ROMDirectory" value="Emulation/roms" />'
                ),
            }
        )
        assert ed.roms_dir() is None

    def test_roms_dir_expands_a_tilde_setting_against_the_users_home(self):
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/ES-DE/settings/es_settings.xml": (
                    '<string name="ROMDirectory" value="~/Emulation/roms" />'
                ),
            }
        )
        assert ed.roms_dir() == f"{HOME}/Emulation/roms"

    def test_roms_dir_expands_a_tilde_setting_beside_a_portable_txt(self):
        # The ~ expands against the same home the unset default derives from,
        # which the file beside the AppImage does not move.
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/Applications/portable.txt": "",
                f"{HOME}/ES-DE/settings/es_settings.xml": (
                    '<string name="ROMDirectory" value="~/Emulation/roms" />'
                ),
            }
        )
        assert ed.roms_dir() == f"{HOME}/Emulation/roms"

    def test_roms_dir_does_not_need_the_catalogue(self):
        # A broken resource shadow refuses every catalogue-shaped answer, but
        # the root question reads es_settings.xml, not es_systems.xml — the
        # same split as RetroDECK, whose roms_dir answers under an unreadable
        # bundled layer.
        ed = self._emudeck(
            {
                f"{HOME}/ES-DE/resources/systems/linux/es_systems.xml": {"status": "unreadable"},
                f"{HOME}/ES-DE/settings/es_settings.xml": '<string name="ROMDirectory" value="/r" />',
            }
        )
        assert ed.roms_dir() == "/r"

    def test_the_entry_route_states_absence_when_esde_vanished(self):
        # A live handle re-reads per query: an entry answered while ES-DE was
        # present can be asked again after it is gone, and the per-game check
        # then states the refusal instead of silently skipping.
        present = self._emudeck(
            {
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.OVERLAY,
                f"{HOME}/Emulation/roms/atarijaguar/Game.j64": "",
            }
        )
        entry = present.emulators_for("atarijaguar").entries[0]
        vanished = self._emudeck({f"{HOME}/Emulation/roms/atarijaguar/Game.j64": ""})
        placement = vanished.entry_savefile_location(
            entry._spec,  # pyright: ignore[reportPrivateUsage] - the spec survives the machine change
            content_path=f"{HOME}/Emulation/roms/atarijaguar/Game.j64",
        )
        assert atlas.CAVEAT_EMULATOR_CATALOGUE_UNESTABLISHED in self._codes(placement)


class TestFlatpakSandboxPaths:
    """A Flatpak app writes its config from inside its sandbox, so the paths in
    it are sandbox paths: the live RetroDECK cfg spells its override directory
    ``/var/config/retroarch/config``, which Flatpak binds to
    ``~/.var/app/<app id>/config/retroarch/config`` on the host."""

    SANDBOX_CFG_DIR = "/var/config/retroarch"
    SORTED_CFG = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
        'libretro_directory = "/app/cores"\n'
    )

    def _psp_query(self, cfg_lines, files=None):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: cfg_lines,
                "/mnt/sd/retrodeck/saves/.keep": "",
                "/mnt/sd/retrodeck/roms/psp/Game.iso": "",
                **(files or {}),
            },
            cores={f"{RD_DEPLOY_CORES}/ppsspp_libretro.so": {"library_name": "PPSSPP"}},
        )
        return placed(
            rd.savefile_location(
                content_path="/mnt/sd/retrodeck/roms/psp/Game.iso", core_so="ppsspp_libretro.so"
            )
        )

    def test_override_dir_in_sandbox_spelling_reaches_the_host_override(self):
        # The stock RetroDECK override config/PPSSPP/PPSSPP.cfg flips the layout
        # flat; reached only if the sandbox spelling is translated.
        p = self._psp_query(
            self.SORTED_CFG + f'rgui_config_directory = "{self.SANDBOX_CFG_DIR}/config"\n',
            files={f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'sort_savefiles_by_content_enable = "false"'},
        )
        assert p.dir == "/mnt/sd/retrodeck/saves"

    def test_translation_names_both_spellings_in_the_sources(self):
        p = self._psp_query(self.SORTED_CFG + f'rgui_config_directory = "{self.SANDBOX_CFG_DIR}/config"\n')
        assert any(
            f'rgui_config_directory = "{self.SANDBOX_CFG_DIR}/config"' in s and RETRODECK_OVERRIDES in s
            for s in p.sources
        )

    def test_untranslatable_override_dir_is_stated_not_silent(self):
        # /var/db is the runtime's own filesystem inside the sandbox — no host
        # location exists, so the overrides there cannot be read from here.
        p = self._psp_query(self.SORTED_CFG + 'rgui_config_directory = "/var/db/retroarch/config"\n')
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED] == [
            {"key": "rgui_config_directory", "path": "/var/db/retroarch/config"}
        ]

    def test_save_directory_in_sandbox_spelling_is_translated(self):
        p = self._psp_query(
            'savefile_directory = "/var/data/saves"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n',
            files={f"{HOME}/.var/app/net.retrodeck.retrodeck/data/saves/.keep": ""},
        )
        assert p.dir == f"{HOME}/.var/app/net.retrodeck.retrodeck/data/saves"

    def test_the_sandboxs_own_tmp_is_the_apps_cache_tmp_for_any_flatpak(self):
        # Flatpak binds ~/.var/app/<app id>/cache/tmp at /var/tmp (#641 D3): the
        # bind is flatpak's, not RetroDECK's, so a bare RetroArch Flatpak's cfg
        # spelling reaches the same per-app directory.
        machine = FixtureMachine(
            {
                STANDALONE_CFG: 'savefile_directory = "/var/tmp/saves"\n'
                'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
            },
            dirs=[f"{HOME}/.var/app/org.libretro.RetroArch/cache/tmp/saves"],
        )
        p = placed(atlas.BareRetroArchFlatpak(HOME, machine).savefile_location())
        assert p.dir == f"{HOME}/.var/app/org.libretro.RetroArch/cache/tmp/saves"

    def test_a_var_path_that_only_begins_like_tmp_is_no_bind(self):
        # The bind is /var/tmp and what lies under it; /var/tmpfs is another
        # directory of the runtime's own /var, with no host location.
        machine = FixtureMachine(
            {
                STANDALONE_CFG: 'savefile_directory = "/var/tmpfs/saves"\n'
                'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
            },
            dirs=[f"{HOME}/.var/app/org.libretro.RetroArch/cache/tmpfs/saves"],
        )
        p = placed(atlas.BareRetroArchFlatpak(HOME, machine).savefile_location())
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED] == [
            {"key": "savefile_directory", "path": "/var/tmpfs/saves"}
        ]

    def test_untranslatable_save_directory_keeps_the_emulators_own_path(self):
        # RetroArch's "not an existing directory" test happens inside the
        # sandbox; atlas cannot reproduce it, so it must not report its outcome.
        p = self._psp_query(
            'savefile_directory = "/run/user/1000/saves"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
            'libretro_directory = "/app/cores"\n'
        )
        assert p.dir == "/run/user/1000/saves"
        codes = [c.code for c in p.caveats]
        assert atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED in codes
        assert atlas.CAVEAT_INVALID_SAVE_DIRECTORY not in codes

    def test_rejected_sandbox_save_directory_names_where_atlas_looked(self):
        # The cfg line to edit is the sandbox spelling, but the directory atlas
        # found missing is the host one — the message states both, so "missing"
        # can be checked where the check was made (carried over from item 9).
        p = self._psp_query(
            'savefile_directory = "/var/data/gone"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
        )
        rejected = [c for c in p.caveats if c.code == atlas.CAVEAT_INVALID_SAVE_DIRECTORY]
        assert rejected
        assert rejected[0].data["configured"] == "/var/data/gone"
        assert f"{HOME}/.var/app/net.retrodeck.retrodeck/data/gone" in rejected[0].message

    def test_a_host_side_rejection_does_not_repeat_the_same_path(self):
        p = self._psp_query(
            'savefile_directory = "/mnt/sd/gone"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
        )
        rejected = [c for c in p.caveats if c.code == atlas.CAVEAT_INVALID_SAVE_DIRECTORY]
        assert rejected
        assert "host spelling" not in rejected[0].message

    def test_host_shared_paths_pass_through_untranslated(self):
        # /run/media is the same directory inside and outside the sandbox.
        p = self._psp_query(
            'savefile_directory = "/run/media/deck/card/saves"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n',
            files={"/run/media/deck/card/saves/.keep": ""},
        )
        assert p.dir == "/run/media/deck/card/saves"

    def test_options_path_in_sandbox_spelling_governs_the_option(self):
        # The card's option is read from the file core_options_path names —
        # here in the sandbox's spelling of the app's own config directory.
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                    'libretro_directory = "/app/cores"\nglobal_core_options = "true"\n'
                    f'core_options_path = "{self.SANDBOX_CFG_DIR}/opts.cfg"\n'
                ),
                f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/opts.cfg": (
                    'opera_nvram_storage = "shared"\nopera_nvram_version = "3"\n'
                ),
                "/mnt/sd/retrodeck/saves/.keep": "",
                "/mnt/sd/retrodeck/roms/3do/Game.chd": "",
            },
            cores={f"{RD_DEPLOY_CORES}/opera_libretro.so": {"library_name": "Opera"}},
        )
        p = placed(
            rd.savefile_location(
                content_path="/mnt/sd/retrodeck/roms/3do/Game.chd", core_so="opera_libretro.so"
            )
        )
        assert p.granularity is not None
        # Both switches the rule reads come out of the translated file.
        assert p.granularity.mode == "shared-3"

    def test_unreachable_root_is_not_observed_at_all(self):
        # The sorted directory, its fallback and the link view all come from
        # reads that cannot apply to a path atlas just declared unreadable.
        p = self._psp_query(
            'savefile_directory = "/run/user/1000/saves"\n'
            'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
            'libretro_directory = "/app/cores"\n'
        )
        assert p.dir == "/run/user/1000/saves/psp"  # RetroArch's path math still applies
        assert (p.fallback_dir, p.physical_dir, p.file_set.state) == (None, None, "unknown")
        assert atlas.CAVEAT_SORTED_DIR_MISSING not in [c.code for c in p.caveats]

    def test_untranslatable_options_path_is_silent_for_a_core_that_reads_none(self):
        # A core without a rule card consults no options file, so an
        # unreachable core_options_path is not a degradation of its answer.
        p = self._psp_query(
            'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
            'libretro_directory = "/app/cores"\ncore_options_path = "/var/db/opts.cfg"\n'
        )
        assert atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED not in [c.code for c in p.caveats]

    def test_native_install_cfg_is_not_translated(self):
        # BareRetroArchNative writes its cfg outside any sandbox: /var/config there
        # is a real host path, and substituting one would answer with a
        # directory this RetroArch never touches.
        machine = FixtureMachine(
            {
                f"{HOME}/.config/retroarch/retroarch.cfg": (
                    'savefile_directory = "/var/config/saves"\n'
                    'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
                ),
                "/var/config/saves/.keep": "",
                f"{HOME}/roms/gba/Game.zip": "",
            }
        )
        p = placed(atlas.BareRetroArchNative(HOME, machine).savefile_location(content_path=f"{HOME}/roms/gba/Game.zip"))
        assert p.dir == "/var/config/saves"


class TestCfgFidelity:
    """A config atlas reads more permissively than RetroArch would attest paths
    the emulator never uses — so the resolver drops what the parser drops, keeps
    the previous value where the getter refuses one, and says so."""

    SORTED_CFG = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
        'libretro_directory = "/app/cores"\n'
    )

    def _psp_query(self, cfg_lines, files=None):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: cfg_lines,
                "/mnt/sd/retrodeck/saves/.keep": "",
                "/mnt/sd/retrodeck/roms/psp/Game.iso": "",
                **(files or {}),
            },
            cores={f"{RD_DEPLOY_CORES}/ppsspp_libretro.so": {"library_name": "PPSSPP"}},
        )
        return placed(
            rd.savefile_location(
                content_path="/mnt/sd/retrodeck/roms/psp/Game.iso", core_so="ppsspp_libretro.so"
            )
        )

    def test_dropped_save_dir_line_falls_back_and_is_stated(self):
        # RetroArch drops 'savefile_directory="…"' (no space before the '='), so
        # the platform default governs — and the answer says which line was lost.
        p = self._psp_query(
            'savefile_directory="/mnt/sd/retrodeck/saves"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
            'libretro_directory = "/app/cores"\n'
        )
        assert p.dir == f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/saves"
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_CFG_LINE_DROPPED] == [
            {"key": "savefile_directory", "line": 'savefile_directory="/mnt/sd/retrodeck/saves"'}
        ]

    def test_rejected_override_value_keeps_the_global_layout_and_is_stated(self):
        p = self._psp_query(
            self.SORTED_CFG,
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'sort_savefiles_by_content_enable = "yes"'
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/saves/psp"  # the global "true" still governs
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_CFG_VALUE_REJECTED] == [
            {"key": "sort_savefiles_by_content_enable", "value": "yes"}
        ]

    def test_rejected_gate_value_keeps_the_gates_default(self):
        # auto_overrides_enable defaults true; "no" is not a boolean, so the
        # override below still applies — it is not silently switched off.
        p = self._psp_query(
            self.SORTED_CFG + 'auto_overrides_enable = "no"\n',
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'sort_savefiles_by_content_enable = "false"'
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/saves"
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_CFG_VALUE_REJECTED] == [
            {"key": "auto_overrides_enable", "value": "no"}
        ]

    def test_cleared_rgui_dir_puts_overrides_beside_retroarch_cfg(self):
        # rgui_config_directory = "default" clears the setting
        # (configuration.c:6825), and the override directory then falls back to
        # the directory of retroarch.cfg itself (file_path_special.c:196-207) —
        # one level above the platform-default 'config' subdirectory.
        beside = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch"
        p = self._psp_query(
            self.SORTED_CFG + 'rgui_config_directory = "default"\n',
            files={
                f"{beside}/PPSSPP/PPSSPP.cfg": 'sort_savefiles_by_content_enable = "false"',
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'savefile_directory = "/mnt/sd/wrong"',
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/saves"

    def test_absent_rgui_dir_keeps_the_config_subdirectory(self):
        p = self._psp_query(
            self.SORTED_CFG,
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'sort_savefiles_by_content_enable = "false"'
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/saves"

    def test_app_relative_save_dir_is_stated_unexpanded(self):
        # ':' resolves against the running RetroArch executable's own directory
        # (file_path.c:1066-1101) — unknowable from disk, so atlas states the
        # value as configured instead of testing a host path it invented.
        p = self._psp_query(
            'savefile_directory = ":/saves"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
            'libretro_directory = "/app/cores"\n'
        )
        assert p.dir == ":/saves"
        codes = [c.code for c in p.caveats]
        assert atlas.CAVEAT_APP_RELATIVE_PATH_UNEXPANDED in codes
        assert atlas.CAVEAT_INVALID_SAVE_DIRECTORY not in codes
        assert p.file_set.state == "unknown"

    def test_app_relative_override_dir_reads_no_overrides(self):
        p = self._psp_query(
            self.SORTED_CFG + 'rgui_config_directory = ":/config"\n',
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'sort_savefiles_by_content_enable = "false"'
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/saves/psp"  # the unreachable override did not apply
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_APP_RELATIVE_PATH_UNEXPANDED] == [
            {"key": "rgui_config_directory", "path": ":/config"}
        ]


class TestOverrideChainSemantics:
    """What an override can and cannot change, read the way RetroArch reads it.

    The overrides are merged into the global cfg and re-read in one pass
    (configuration.c:7161-7243), so a value the merged config refuses leaves the
    global cfg's own value standing — not the platform default, and not a layer
    in between.
    """

    PLATFORM_DEFAULT = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/saves"
    GLOBAL_CFG = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
        'libretro_directory = "/app/cores"\n'
    )

    def _psp_query(self, cfg_lines, files=None):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: cfg_lines,
                "/mnt/sd/retrodeck/saves/.keep": "",
                "/mnt/sd/retrodeck/roms/psp/Game.iso": "",
                **(files or {}),
            },
            cores={f"{RD_DEPLOY_CORES}/ppsspp_libretro.so": {"library_name": "PPSSPP"}},
        )
        return placed(
            rd.savefile_location(
                content_path="/mnt/sd/retrodeck/roms/psp/Game.iso", core_so="ppsspp_libretro.so"
            )
        )

    def test_unusable_override_root_keeps_the_global_root(self):
        # The per-core override points at an unmounted card. path_is_directory
        # fails, so that read sets nothing and the global cfg's root — which the
        # boot load already accepted — is where RetroArch writes.
        p = self._psp_query(
            self.GLOBAL_CFG,
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'savefile_directory = "/run/media/gone/saves"'
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/saves"
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_INVALID_SAVE_DIRECTORY] == [
            {
                "layer": atlas.CFG_LAYER_CORE_OVERRIDE,
                "file": "config/PPSSPP/PPSSPP.cfg",
                "configured": "/run/media/gone/saves",
                "effective": "/mnt/sd/retrodeck/saves",
            }
        ]

    def test_unusable_global_root_still_falls_to_the_platform_default(self):
        # The single-layer case is unchanged: nothing stood before the boot load
        # but the platform default under the config tree.
        p = self._psp_query(
            'savefile_directory = "/run/media/gone/saves"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
            'libretro_directory = "/app/cores"\n'
        )
        assert p.dir == self.PLATFORM_DEFAULT
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_INVALID_SAVE_DIRECTORY] == [
            {
                "layer": atlas.CFG_LAYER_GLOBAL,
                "file": "retroarch.cfg",
                "configured": "/run/media/gone/saves",
                "effective": self.PLATFORM_DEFAULT,
            }
        ]

    def test_a_usable_override_root_still_wins(self):
        p = self._psp_query(
            self.GLOBAL_CFG,
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'savefile_directory = "/mnt/sd/elsewhere"',
                "/mnt/sd/elsewhere/.keep": "",
            },
        )
        assert p.dir == "/mnt/sd/elsewhere"
        assert not [c for c in p.caveats if c.code == atlas.CAVEAT_INVALID_SAVE_DIRECTORY]

    def test_an_override_cannot_switch_overrides_off(self):
        # auto_overrides_enable is copied into a local BEFORE config_load_override
        # runs (runloop.c:4941 vs :5002-5003), so a file that only exists because
        # overrides are on cannot turn them off — the sort flip below still lands.
        p = self._psp_query(
            self.GLOBAL_CFG,
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": (
                    'auto_overrides_enable = "false"\nsort_savefiles_by_content_enable = "true"\n'
                ),
                "/mnt/sd/retrodeck/saves/psp/.keep": "",
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/saves/psp"

    def test_dropped_rgui_line_moves_the_override_tree_and_is_stated(self):
        # The line sets nothing, so the override tree stays at the platform
        # default and the override below is never read — invisible in the answer
        # without the caveat.
        p = self._psp_query(
            self.GLOBAL_CFG + 'rgui_config_directory="/mnt/sd/retrodeck/rgui"\n',
            files={
                "/mnt/sd/retrodeck/rgui/PPSSPP/PPSSPP.cfg": 'sort_savefiles_by_content_enable = "true"',
                "/mnt/sd/retrodeck/saves/psp/.keep": "",
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/saves"
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_CFG_LINE_DROPPED] == [
            {
                "key": "rgui_config_directory",
                "line": 'rgui_config_directory="/mnt/sd/retrodeck/rgui"',
            }
        ]

    def test_dropped_auto_overrides_line_leaves_overrides_on_and_is_stated(self):
        p = self._psp_query(
            self.GLOBAL_CFG + 'auto_overrides_enable="false"\n',
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'sort_savefiles_by_content_enable = "true"',
                "/mnt/sd/retrodeck/saves/psp/.keep": "",
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/saves/psp"  # the overrides did apply
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_CFG_LINE_DROPPED] == [
            {"key": "auto_overrides_enable", "line": 'auto_overrides_enable="false"'}
        ]

    def test_a_dropped_line_for_an_ungoverning_key_is_still_silent(self):
        p = self._psp_query(self.GLOBAL_CFG + 'video_driver="gl"\n')
        assert not [c for c in p.caveats if c.code == atlas.CAVEAT_CFG_LINE_DROPPED]

    # The two directory keys read a blank value in opposite directions, and the
    # pair below is the reason: rgui_config_directory is a handled path setting
    # (configuration.c:1736) that the generic loop writes untested (:6536-6537),
    # savefile_directory is not (:1709, skipped at :6534-6535) and reaches only
    # the block that demands path_is_directory (:6914-6933). Neither is a bug —
    # asserting them side by side is what keeps a later reader from ruling that
    # one of them is.

    def test_blank_rgui_config_directory_clears_it_and_moves_the_tree(self):
        beside = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch"
        p = self._psp_query(
            self.GLOBAL_CFG + 'rgui_config_directory = ""\n',
            files={
                f"{beside}/PPSSPP/PPSSPP.cfg": 'sort_savefiles_by_content_enable = "true"',
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'savefile_directory = "/mnt/sd/wrong"',
                "/mnt/sd/retrodeck/saves/psp/.keep": "",
            },
        )
        # The tree moved: the override beside retroarch.cfg is the one read.
        assert p.dir == "/mnt/sd/retrodeck/saves/psp"

    def test_blank_savefile_directory_in_an_override_changes_nothing(self):
        p = self._psp_query(
            self.GLOBAL_CFG,
            files={f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'savefile_directory = ""'},
        )
        assert p.dir == "/mnt/sd/retrodeck/saves"  # not the platform default
        assert [c.data for c in p.caveats if c.code == atlas.CAVEAT_INVALID_SAVE_DIRECTORY] == [
            {
                "layer": atlas.CFG_LAYER_CORE_OVERRIDE,
                "file": "config/PPSSPP/PPSSPP.cfg",
                "configured": "",
                "effective": "/mnt/sd/retrodeck/saves",
            }
        ]

    def test_a_refused_global_root_can_be_rescued_by_an_override(self):
        # The one direction where the standing root is set AFTER the refusal:
        # the global cfg is refused, the override then supplies a usable root.
        # The message must not claim that root predates the rejected file.
        p = self._psp_query(
            'savefile_directory = "/run/media/gone/saves"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
            'libretro_directory = "/app/cores"\n',
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'savefile_directory = "/mnt/sd/other"',
                "/mnt/sd/other/.keep": "",
            },
        )
        assert p.dir == "/mnt/sd/other"
        invalid = [c for c in p.caveats if c.code == atlas.CAVEAT_INVALID_SAVE_DIRECTORY]
        assert [c.data for c in invalid] == [
            {
                "layer": atlas.CFG_LAYER_GLOBAL,
                "file": "retroarch.cfg",
                "configured": "/run/media/gone/saves",
                "effective": "/mnt/sd/other",
            }
        ]
        assert "a later file in the chain set" in invalid[0].message
        assert "stood before this file" not in invalid[0].message

    def test_a_refusal_the_chain_never_got_past_names_the_earlier_root(self):
        p = self._psp_query(
            self.GLOBAL_CFG,
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'savefile_directory = "/run/media/gone/saves"'
            },
        )
        invalid = [c for c in p.caveats if c.code == atlas.CAVEAT_INVALID_SAVE_DIRECTORY]
        assert "stood before this file" in invalid[0].message
        assert "a later file in the chain set" not in invalid[0].message

    def test_a_shadowed_override_is_not_the_fallback_for_an_unusable_one(self):
        # The merged config holds the GAME override's root; the core override's
        # was overwritten before any getter saw it, so the refusal falls back to
        # the global cfg's root, not to /mnt/sd/other.
        p = self._psp_query(
            self.GLOBAL_CFG,
            files={
                f"{RETRODECK_OVERRIDES}/PPSSPP/PPSSPP.cfg": 'savefile_directory = "/mnt/sd/other"',
                f"{RETRODECK_OVERRIDES}/PPSSPP/Game.cfg": 'savefile_directory = "/run/media/gone/saves"',
                "/mnt/sd/other/.keep": "",
            },
        )
        assert p.dir == "/mnt/sd/retrodeck/saves"


class TestOstreeHomeIsHostSide:
    """Fedora Silverblue and Bazzite — both ship RetroDECK — make ``/home`` a
    symlink to ``/var/home``, so real home directories live under ``/var``.
    Nothing scopes atlas to SteamOS: ``home`` is whatever the caller passes."""

    HOME = "/var/home/deck"
    CFG = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/retroarch.cfg"
    JSON = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retrodeck/retrodeck.json"
    MARKER = '{"paths": {"rd_home_path": "/var/home/deck/retrodeck", "saves_path": "/var/home/deck/retrodeck/saves"}}'

    def _retrodeck_at(self, home, cfg_body, files=None, cores=None):
        machine = FixtureMachine(
            {
                self.JSON: self.MARKER,
                self.CFG: cfg_body,
                f"{self.HOME}/retrodeck/saves/.keep": "",
                f"{self.HOME}/retrodeck/roms/gba/Game.zip": "",
                **(files or {}),
            },
            cores=cores,
        )
        return atlas.RetroDeck(home, machine)

    def test_configured_directories_under_var_home_are_not_sandbox_paths(self):
        rd = self._retrodeck_at(
            self.HOME,
            f'savefile_directory = "{self.HOME}/retrodeck/saves"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n',
        )
        p = placed(rd.savefile_location(content_path=f"{self.HOME}/retrodeck/roms/gba/Game.zip"))
        assert p.dir == f"{self.HOME}/retrodeck/saves"
        assert atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED not in [c.code for c in p.caveats]

    def test_firmware_root_under_var_home_still_resolves(self):
        rd = self._retrodeck_at(
            self.HOME,
            f'system_directory = "{self.HOME}/retrodeck/bios"\n',
            files={f"{self.HOME}/retrodeck/bios/panafz1.bin": "rom"},
        )
        assert rd.firmware_inventory().root == f"{self.HOME}/retrodeck/bios"

    def test_var_home_is_host_side_even_when_home_is_spelled_the_other_way(self):
        # RetroArch resolves /home -> /var/home when it writes the cfg, while
        # the caller may still pass the symlink spelling as `home` — so the
        # configured path matches neither `home` nor a sandbox bind.
        machine = FixtureMachine(
            {
                RETRODECK_JSON: self.MARKER,
                RETRODECK_CFG: f'system_directory = "{self.HOME}/retrodeck/bios"\n',
                f"{self.HOME}/retrodeck/bios/panafz1.bin": "rom",
                f"{self.HOME}/retrodeck/saves/.keep": "",
            }
        )
        rd = atlas.RetroDeck(HOME, machine)
        assert rd.firmware_inventory().root == f"{self.HOME}/retrodeck/bios"

    def test_the_apps_own_config_dir_still_translates_into_that_home(self):
        # /var/config is still a bind of the app's config directory — which on
        # this host lives under /var/home. Both halves have to hold at once.
        overrides = f"{self.HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/config"
        rd = self._retrodeck_at(
            self.HOME,
            f'savefile_directory = "{self.HOME}/retrodeck/saves"\n'
            'sort_savefiles_by_content_enable = "true"\nsort_savefiles_enable = "false"\n'
            'libretro_directory = "/app/cores"\n'
            'rgui_config_directory = "/var/config/retroarch/config"\n',
            files={f"{overrides}/mGBA/mGBA.cfg": 'sort_savefiles_by_content_enable = "false"'},
            cores={f"{RD_DEPLOY_CORES}/mgba_libretro.so": {"library_name": "mGBA"}},
        )
        p = placed(
            rd.savefile_location(
                content_path=f"{self.HOME}/retrodeck/roms/gba/Game.zip", core_so="mgba_libretro.so"
            )
        )
        assert p.dir == f"{self.HOME}/retrodeck/saves"


class TestSandboxPathsInFirmware:
    CORE_INFO = 'display_name = "Opera"\nfirmware_count = "1"\nfirmware0_path = "panafz1.bin"\n'

    def test_info_path_in_sandbox_spelling_resolves_on_the_host(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'system_directory = "/mnt/sd/retrodeck/bios"\n'
                    'libretro_info_path = "/var/config/retroarch/cores"\n'
                ),
                f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/cores/opera_libretro.info": (
                    self.CORE_INFO
                ),
                "/mnt/sd/retrodeck/bios/panafz1.bin": "rom",
            }
        )
        assert [c.core_so for c in rd.firmware_inventory().cores] == ["opera_libretro.so"]

    def test_untranslatable_system_directory_is_stated_not_reported_missing(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: 'system_directory = "/var/db/bios"\n',
            }
        )
        answer = rd.firmware_inventory()
        assert answer.root is None
        assert [c.data for c in answer.caveats if c.code == atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED] == [
            {"key": "system_directory", "path": "/var/db/bios"}
        ]


class _CountingMachine:
    """A machine that records every ``read_text``, so a query's reads can be counted.

    Only ``read_text`` is counted: it is the operation that turns a file's
    *content* into an answer, so it is what "every governing source is read
    exactly once" (DESIGN, consistency model) is about. ``path_kind`` and
    ``glob`` are repeatable probes that carry no revision of a file with them.

    Reads are keyed on the **file**, not on the spelling that reached it:
    ``resolve_links`` follows the seam's own ``readlink`` the way the
    resolver does. Two spellings of one file are one source — the deployed
    ``es_systems.xml`` really is reached through ``current/active``, a symlink
    — so a counter keyed on the spelling would guard "one spelling per source"
    and let a second read through a second spelling walk past it.
    """

    def __init__(self, files, **kwargs):
        self._inner = FixtureMachine(files, **kwargs)
        self.reads: Counter[str] = Counter()

    @classmethod
    def wrapping(cls, inner):
        """A counter over an already-built machine (a vector's, say)."""
        machine = cls.__new__(cls)
        machine._inner = inner
        machine.reads = Counter()
        return machine

    def read_text(self, path):
        # An unresolvable chain (ELOOP) has no file to key on; the spelling is
        # then the most specific thing there is.
        self.reads[resolve_links(self._inner, path) or path] += 1
        return self._inner.read_text(path)

    def read_appimage_text(self, path, inner_path):
        return self._inner.read_appimage_text(path, inner_path)

    def read_appimage_stamp(self, path, inner_path, pattern):
        return self._inner.read_appimage_stamp(path, inner_path, pattern)

    def read_ps2_bios_header(self, path):
        return self._inner.read_ps2_bios_header(path)

    def read_ps3_file(self, path):
        return self._inner.read_ps3_file(path)

    def read_dolphin_disc(self, path):
        return self._inner.read_dolphin_disc(path)

    def read_switch_package(self, path):
        return self._inner.read_switch_package(path)

    def read_eden_profiles(self, path):
        return self._inner.read_eden_profiles(path)

    def read_psp_disc(self, path):
        return self._inner.read_psp_disc(path)

    def read_ps2_disc(self, path):
        return self._inner.read_ps2_disc(path)

    def read_pcsx2_superblock(self, path):
        return self._inner.read_pcsx2_superblock(path)

    def read_psp_param_sfo(self, path):
        return self._inner.read_psp_param_sfo(path)

    def read_n3ds_rom(self, path):
        return self._inner.read_n3ds_rom(path)

    def read_wua_titles(self, path):
        return self._inner.read_wua_titles(path)

    def read_ps3_title(self, path):
        return self._inner.read_ps3_title(path)

    def read_disc_identity(self, path, *, extracted=None):
        return self._inner.read_disc_identity(path, extracted=extracted)

    def list_archive(self, path):
        return self._inner.list_archive(path)

    def list_disc_archive(self, path):
        return self._inner.list_disc_archive(path)

    def read_archive_text(self, archive, entry, limit):
        return self._inner.read_archive_text(archive, entry, limit)

    def read_whdload_slave(self, path):
        return self._inner.read_whdload_slave(path)

    def glob(self, pattern):
        return self._inner.glob(pattern)

    def path_kind(self, path):
        return self._inner.path_kind(path)

    def readlink(self, path):
        return self._inner.readlink(path)

    def query_core(self, so_path):
        return self._inner.query_core(so_path)

    def read_core(self, so_path):
        return self._inner.read_core(so_path)

    def file_size(self, path):
        return self._inner.file_size(path)

    def file_digest(self, path, algorithm, *, first_bytes=None):
        return self._inner.file_digest(path, algorithm, first_bytes=first_bytes)

    def repeats(self) -> dict[str, int]:
        return {path: count for path, count in self.reads.items() if count > 1}


class TestOneReadPerSourcePerQuery:
    """DESIGN's consistency model, enforced: one read per source per query.

    A source read twice inside one answer can be edited between the two reads,
    and the answer then mixes two revisions of the machine — the whole reason
    the handles hold no state. ``firmware_for_system`` did exactly that: it
    read ``retrodeck.json`` and both ``es_systems.xml`` layers, then called
    ``emulators_for``, which read all three again.
    """

    DEPLOY_ESDE = (
        "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/retrodeck/components"
        "/es-de/share/es-de/resources/systems/linux/es_systems.xml"
    )
    ES_SYSTEMS = (
        '<?xml version="1.0"?>\n<systemList>\n  <system><name>n64</name>\n'
        # A real catalogue always declares <path>; without one there is no ROM
        # directory for a gamelist entry to hang off, so the anchor never
        # resolves and this fixture would never reach the settings read it is
        # here to count.
        "    <path>%ROMPATH%/n64</path>\n    <extension>.z64 .Z64</extension>\n"
        '    <command label="Mupen64Plus-Next">retroarch -L '
        "/app/cores/mupen64plus_next_libretro.so %ROM%</command>\n"
        '    <command label="ParaLLEl N64">retroarch -L '
        "/app/cores/parallel_n64_libretro.so %ROM%</command>\n"
        "  </system>\n</systemList>\n"
    )
    GAMELIST = (
        '<?xml version="1.0"?>\n<gameList>\n\t<game>\n\t\t<path>./Game.z64</path>\n'
        "\t\t<altemulator>ParaLLEl N64</altemulator>\n\t</game>\n</gameList>\n"
    )
    FILES = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: (
            'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
            'system_directory = "/mnt/sd/retrodeck/bios"\n'
            'libretro_info_path = "/app/cores"\nlibretro_directory = "/app/cores"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
        ),
        DEPLOY_ESDE: ES_SYSTEMS,
        "/mnt/sd/retrodeck/ES-DE/custom_systems/es_systems.xml": '<?xml version="1.0"?>\n<systemList />\n',
        "/mnt/sd/retrodeck/ES-DE/gamelists/n64/gamelist.xml": GAMELIST,
        f"{RD_DEPLOY_CORES}/mupen64plus_next_libretro.info": (
            'display_name = "Mupen64Plus-Next"\nsystemname = "Nintendo 64"\n'
        ),
        f"{RD_DEPLOY_CORES}/parallel_n64_libretro.info": (
            'display_name = "ParaLLEl N64"\nsystemname = "Nintendo 64"\n'
            'firmware_count = "1"\nfirmware0_path = "pifdata.bin"\n'
        ),
        "/mnt/sd/retrodeck/bios/pifdata.bin": "rom",
        "/mnt/sd/retrodeck/saves/.keep": "",
        "/mnt/sd/retrodeck/roms/n64/Game.z64": "",
        ESDE_SETTINGS: (
            '<?xml version="1.0"?>\n<string name="ROMDirectory" value="/mnt/sd/retrodeck/roms" />\n'
        ),
    }
    CORES = {
        f"{RD_DEPLOY_CORES}/mupen64plus_next_libretro.so": {"library_name": "Mupen64Plus-Next"},
        f"{RD_DEPLOY_CORES}/parallel_n64_libretro.so": {"library_name": "ParaLLEl N64"},
    }
    CONTENT = "/mnt/sd/retrodeck/roms/n64/Game.z64"

    INFO = f"{RD_DEPLOY_CORES}/parallel_n64_libretro.info"

    def _query(self, ask):
        machine = _CountingMachine(self.FILES, cores=self.CORES)
        ask(atlas.RetroDeck(HOME, machine))
        # An empty read log would make every assertion below vacuously true.
        assert machine.reads
        return machine

    def test_savefile_location_reads_each_source_once(self):
        machine = self._query(
            lambda rd: placed(rd.savefile_location(content_path=self.CONTENT, core_so="parallel_n64_libretro.so"))
        )
        assert machine.repeats() == {}

    def test_emulators_for_reads_each_source_once(self):
        machine = self._query(lambda rd: rd.emulators_for("n64", content_path=self.CONTENT))
        assert machine.repeats() == {}
        # The anchor's own source, read once like the rest — naming content is
        # what makes this query resolve where ES-DE would launch from.
        assert ESDE_SETTINGS in machine.reads

    def test_emulators_for_without_content_never_opens_the_settings(self):
        # Nothing to anchor, so nothing to anchor against: the query that
        # cannot match a per-game entry does not pay for the directory it
        # would have matched in.
        machine = self._query(lambda rd: rd.emulators_for("n64"))
        assert machine.repeats() == {}
        assert ESDE_SETTINGS not in machine.reads

    def test_firmware_for_system_never_opens_the_settings(self):
        # This route names no content either, and gaining a read it cannot use
        # is exactly the cost the anchor rework had to avoid.
        machine = self._query(lambda rd: rd.firmware_for_system(system="n64"))
        assert ESDE_SETTINGS not in machine.reads

    def test_entry_savefile_location_reads_each_source_once(self):
        # The catalogue ask that produced the entry is its own query; the
        # invariant is per query, so only the entry's own reads are counted.
        machine = _CountingMachine(self.FILES, cores=self.CORES)
        entry = atlas.RetroDeck(HOME, machine).emulators_for("n64").entries[0]
        machine.reads.clear()
        placed(entry.savefile_location(content_path=self.CONTENT))
        assert machine.repeats() == {}
        # This route gained the catalogue and the settings when the anchor
        # moved off the marker: the per-game check needs the system's <path>,
        # and only the catalogue declares one. Once each, like everything else.
        assert self.DEPLOY_ESDE in machine.reads
        assert ESDE_SETTINGS in machine.reads

    def test_savestate_location_reads_each_source_once(self):
        machine = self._query(
            lambda rd: state_placed(rd.savestate_location(content_path=self.CONTENT, core_so="parallel_n64_libretro.so"))
        )
        assert machine.repeats() == {}
        # The support declaration is a real read, and the only source this
        # question has that its savefile twin does not.
        assert self.INFO in machine.reads

    def test_entry_savestate_location_reads_each_source_once(self):
        # Same shape as the entry save route: the catalogue ask that produced
        # the entry is its own query, so only the entry's own reads count.
        machine = _CountingMachine(self.FILES, cores=self.CORES)
        entry = atlas.RetroDeck(HOME, machine).emulators_for("n64").entries[0]
        machine.reads.clear()
        state_placed(entry.savestate_location(content_path=self.CONTENT))
        assert machine.repeats() == {}
        assert self.DEPLOY_ESDE in machine.reads
        assert ESDE_SETTINGS in machine.reads

    def test_firmware_for_core_reads_each_source_once(self):
        machine = self._query(lambda rd: rd.firmware_for_core(core_so="parallel_n64_libretro.so"))
        assert machine.repeats() == {}
        assert self.INFO in machine.reads  # the declarations were really read

    def test_firmware_for_system_reads_each_source_once(self):
        machine = self._query(lambda rd: rd.firmware_for_system(system="n64"))
        assert machine.repeats() == {}
        # The sources the two halves of this query share, actually read.
        assert RETRODECK_JSON in machine.reads
        assert self.DEPLOY_ESDE in machine.reads

    def test_firmware_inventory_reads_each_source_once(self):
        machine = self._query(lambda rd: rd.firmware_inventory())
        assert machine.repeats() == {}
        assert self.INFO in machine.reads

    def test_identify_firmware_reads_each_source_once(self):
        machine = self._query(lambda rd: rd.identify_firmware(md5="0" * 32))
        assert machine.repeats() == {}
        assert self.INFO in machine.reads

    def test_rom_location_reads_each_source_once(self):
        # This one reaches furthest: the marker, both catalogue layers, and
        # ES-DE's settings.
        machine = self._query(lambda rd: rd.rom_location("n64"))
        assert machine.repeats() == {}
        assert self.DEPLOY_ESDE in machine.reads

    def test_systems_reads_each_source_once(self):
        # The listing reads the marker for its root and again, in effect, for
        # the health findings it carries — one read has to serve both.
        machine = self._query(lambda rd: rd.systems())
        assert machine.repeats() == {}
        assert RETRODECK_JSON in machine.reads

    def test_an_emudeck_query_reads_each_source_once(self):
        # The other handle family, where the companion cfg is what two things
        # want: the context reads its text, the health finding its status.
        machine = _CountingMachine(
            {
                EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\nsavesPath="$HOME/Emulation/saves"\n',
                STANDALONE_CFG: 'system_directory = "/home/deck/Emulation/bios"\n',
            }
        )
        atlas.EmuDeck(HOME, machine).firmware_inventory()
        assert machine.reads
        assert machine.repeats() == {}
        assert STANDALONE_CFG in machine.reads

    def test_an_emudeck_catalogue_query_reads_each_source_once(self):
        machine = _CountingMachine(
            {EMUDECK_SETTINGS: 'savesPath="$HOME/Emulation/saves"\n', STANDALONE_CFG: ""}
        )
        atlas.EmuDeck(HOME, machine).systems()
        assert machine.reads
        assert machine.repeats() == {}

    def test_roots_reads_each_source_once(self):
        # Four roots off two files: the marker serves three of them and the
        # health findings beside them, ES-DE's settings the fourth.
        machine = self._query(lambda rd: rd.roots())
        assert machine.repeats() == {}
        assert RETRODECK_JSON in machine.reads
        assert ESDE_SETTINGS in machine.reads

    def test_an_emudeck_roots_query_reads_each_source_once(self):
        es_settings = f"{HOME}/ES-DE/settings/es_settings.xml"
        machine = _CountingMachine(
            {
                EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\nsavesPath="$HOME/Emulation/saves"\n',
                STANDALONE_CFG: "",
                es_settings: '<?xml version="1.0"?>\n<string name="ROMDirectory" value="/r" />\n',
            }
        )
        atlas.EmuDeck(HOME, machine).roots()
        assert machine.repeats() == {}
        assert EMUDECK_SETTINGS in machine.reads
        assert es_settings in machine.reads

    def test_the_counter_would_see_a_repeat(self):
        # The guard above proves nothing unless a second read is visible.
        machine = self._query(lambda rd: (rd.root(), rd.saves_root()))
        assert machine.repeats() == {RETRODECK_JSON: 2}

    def test_the_counter_sees_one_file_under_two_spellings(self):
        # …and nothing unless it counts the file rather than the spelling: the
        # deployed catalogue is reached through `current/active`, a symlink, so
        # a second read spelled the other way must not read as a first read.
        deployed = "/var/lib/flatpak/app/x/1.0/files/es_systems.xml"
        machine = _CountingMachine(
            {deployed: "<systemList />"},
            symlinks={"/var/lib/flatpak/app/x/current": "/var/lib/flatpak/app/x/1.0"},
        )
        machine.read_text(deployed)
        machine.read_text("/var/lib/flatpak/app/x/current/files/es_systems.xml")
        assert machine.repeats() == {deployed: 2}

    def test_firmware_for_system_answers_what_the_catalogue_answers(self):
        # Threading the snapshot must not change the enumeration it produces.
        machine = FixtureMachine(self.FILES, cores=self.CORES)
        rd = atlas.RetroDeck(HOME, machine)
        answer = rd.firmware_for_system(system="n64")
        assert [c.core_so for c in answer.cores] == [
            e.core_so for e in rd.emulators_for("n64").entries
        ]

    # The four Flatpak overrides files, in the order _override_files composes
    # them for a system-deployed app — flatpak's own merge order: the global
    # file before the per-app one within an installation, the system
    # installation before the user one (flatpak-dir.c:1518-1567).
    OVERRIDE_FILES = (
        "/var/lib/flatpak/overrides/global",
        "/var/lib/flatpak/overrides/net.retrodeck.retrodeck",
        f"{HOME}/.local/share/flatpak/overrides/global",
        f"{HOME}/.local/share/flatpak/overrides/net.retrodeck.retrodeck",
    )

    def test_the_cfg_reading_questions_read_the_overrides_files_once(self):
        # Since the XDG pin made the config home unmovable, the override
        # files decide exactly one thing on this handle: what a ~ in a cfg
        # value expands against (the sandbox's HOME). So the questions that
        # read retroarch.cfg compose them — once each per query, which is
        # what repeats() == {} adds on top of the membership check. This
        # fixture deploys the app in the system installation, so all four
        # files apply.
        content, core = self.CONTENT, "parallel_n64_libretro.so"
        questions = {
            "savefile_location": lambda rd: placed(rd.savefile_location(content_path=content, core_so=core)),
            "savestate_location": lambda rd: state_placed(rd.savestate_location(content_path=content, core_so=core)),
            "firmware_for_core": lambda rd: rd.firmware_for_core(core_so=core),
            "firmware_for_system": lambda rd: rd.firmware_for_system(system="n64"),
            "firmware_inventory": lambda rd: rd.firmware_inventory(),
            "identify_firmware": lambda rd: rd.identify_firmware(md5="0" * 32),
            # The catalogue entries' launch answer (#84) is the other reader:
            # an override can assign the PATH ES-DE's systempath search runs
            # over, and one that sets filesystems at all moves what the
            # frontend's sandbox can see — so the entries compose the files
            # too, once per answer however many entries there are.
            "emulators_for": lambda rd: rd.emulators_for("n64"),
            "emulators_for_content": lambda rd: rd.emulators_for("n64", content_path=content),
        }
        for question, ask in questions.items():
            machine = self._query(ask)
            assert machine.repeats() == {}, question
            for path in self.OVERRIDE_FILES:
                assert path in machine.reads, f"{question} did not read {path}"

    @pytest.mark.parametrize("question", ["rom_location", "launchable", "savefile_location"])
    @pytest.mark.parametrize(
        ("system", "core_so"),
        [(("libretro", "Nintendo - Game Boy"), "gambatte_libretro.so"), (("romm", "ti-83"), "numero_libretro.so")],
        ids=["own-pair", "held-cited-pair"],
    )
    def test_a_bare_retroarch_reads_its_cfg_once(self, question, system, core_so):
        # The cfg is a bare RetroArch's marker and its configuration at once:
        # health reads its status and the derived context its text, and a
        # cited pair's held check reaches that context too — one read serves
        # them all.
        cores = TestADerivedEmulatorList.CORES_DIR
        machine = _CountingMachine(
            {
                TestADerivedEmulatorList.CFG_PATH: TestADerivedEmulatorList.CFG,
                f"{cores}/gambatte_libretro.info": (
                    'corename = "Gambatte"\nsystemname = "Game Boy/Game Boy Color"\n'
                    'database = "Nintendo - Game Boy|Nintendo - Game Boy Color"\nfirmware_count = "0"\n'
                ),
                f"{cores}/numero_libretro.info": 'corename = "Numero"\nsystemname = "TI83"\nfirmware_count = "0"\n',
            },
            cores={
                f"{cores}/gambatte_libretro.so": {"library_name": "Gambatte"},
                f"{cores}/numero_libretro.so": {"library_name": "Numero"},
            },
            dirs=[f"{HOME}/saves"],
        )
        handle = atlas.BareRetroArchFlatpak(HOME, machine)
        content = f"{HOME}/roms/game.zip"
        if question == "rom_location":
            handle.rom_location(system)
        elif question == "launchable":
            handle.launchable(system, content)
        else:
            handle.savefile_location(content_path=content, core_so=core_so, system=system)
        assert TestADerivedEmulatorList.CFG_PATH in machine.reads
        assert machine.repeats() == {}

    @pytest.mark.parametrize("question", ["launch_command", "launchable"])
    def test_the_start_probe_reads_the_overrides_files_once(self, question):
        # The launch answers probe the library path the emulator starts with,
        # which composes the app's overrides files over the runtime; the
        # catalogue entries compose the same files, so the probe must read
        # them through the per-question memo, not a second time.
        name = "launch-command-an-override-outranks-the-runtimes-library-path"
        path = Path(__file__).parent.parent / "vectors" / "machines" / "launch-command.json"
        inp = next(v for v in json.loads(path.read_text())["vectors"] if v["name"] == name)["input"]
        query = inp["launch_command_query"]
        machine = _CountingMachine.wrapping(fixture_machine(inp))
        handle = atlas.RetroDeck(inp["home"], machine)
        machine.reads.clear()
        getattr(handle, question)(query["system"], query["content_path"])
        assert f"{HOME}/.local/share/flatpak/overrides/net.retrodeck.retrodeck" in machine.reads
        assert machine.repeats() == {}

    @pytest.mark.parametrize(
        "system",
        ["n64", "dreamcast", ("libretro", "Nintendo - Nintendo 64")],
        ids=["declared", "undeclared", "routed"],
    )
    def test_a_save_question_asked_by_system_reads_each_source_once(self, system):
        # A save question that names a system reads the catalogue behind its
        # resolution (#784 D53) beside the cfg and the override files its
        # placement composes; the portability question also composes those
        # files for its entries' launch answer: every one of them once.
        content, core = self.CONTENT, "parallel_n64_libretro.so"
        questions = {
            "savefile_location": lambda rd: placed(
                rd.savefile_location(content_path=content, core_so=core, system=system)
            ),
            "save_portability": lambda rd: rd.save_portability(
                system, source="Mupen64Plus-Next", target="ParaLLEl N64", content_path=content
            ),
        }
        for question, ask in questions.items():
            machine = self._query(ask)
            assert machine.repeats() == {}, question
            # A portability question about a system the catalogue does not
            # declare has no entries, so it never reaches a placement.
            if question == "save_portability" and system == "dreamcast":
                continue
            for path in self.OVERRIDE_FILES:
                assert path in machine.reads, f"{question} did not read {path}"

    def test_the_catalogue_questions_do_not_read_the_overrides_files(self):
        # The other half of the same fact: ES-DE's --home is the pinned
        # XDG_CONFIG_HOME, no cfg is read, and an environment that cannot
        # move anything these answers rest on is not a source of theirs.
        # The entries' launch answer is the exception (above); these three
        # carry no entries.
        questions = {
            "systems": lambda rd: rd.systems(),
            "rom_location": lambda rd: rd.rom_location("n64"),
            "roms_dir": lambda rd: rd.roms_dir(),
        }
        for question, ask in questions.items():
            machine = self._query(ask)
            assert machine.repeats() == {}, question
            for path in self.OVERRIDE_FILES:
                assert path not in machine.reads, f"{question} read {path}"

    def test_the_entry_routes_read_the_overrides_files_once(self):
        # The composed path: the entry's placement query reads the cfg, so it
        # composes the override files — once, however many resolutions the
        # answer assembles.
        for ask in (
            lambda entry: placed(entry.savefile_location(content_path=self.CONTENT)),
            lambda entry: state_placed(entry.savestate_location(content_path=self.CONTENT)),
        ):
            machine = _CountingMachine(self.FILES, cores=self.CORES)
            entry = atlas.RetroDeck(HOME, machine).emulators_for("n64").entries[0]
            machine.reads.clear()
            ask(entry)
            assert machine.repeats() == {}
            for path in self.OVERRIDE_FILES:
                assert path in machine.reads, f"the entry route did not read {path}"


class TestACitedSystemIsHeldWhereItsCoreIsInstalled:
    """A system atlas names by a cited pair is held only where a core it is cited for is installed (#784 D53)."""

    @pytest.mark.parametrize(
        "ask",
        [
            lambda handle: handle.firmware_for_system(("romm", "bk")),
            lambda handle: handle.emulators_for(("romm", "bk")),
            lambda handle: handle.rom_location(("romm", "bk")),
            lambda handle: handle.launchable(("romm", "bk"), "/mnt/sd/retrodeck/roms/bk/Game.bin"),
            lambda handle: handle.launch_command(("romm", "bk"), "/mnt/sd/retrodeck/roms/bk/Game.bin"),
        ],
        ids=["firmware", "emulators_for", "rom_location", "launchable", "launch_command"],
    )
    def test_a_cited_system_question_reads_each_source_once(self, ask):
        # Telling whether the cited BK is held reads the installed cores, and
        # the firmware answer reads them too: one revision, read once.
        name = "romm-bk-reaches-libretros-cited-bk-on-retrodeck"
        path = Path(__file__).parent.parent / "vectors" / "machines" / "system-pairs.json"
        inp = next(v for v in json.loads(path.read_text())["vectors"] if v["name"] == name)["input"]
        machine = _CountingMachine.wrapping(fixture_machine(inp))
        handle = next(i for i in atlas.detect(inp["home"], machine) if i.kind == "retrodeck")
        machine.reads.clear()
        assert ask(handle).resolution.status == "resolved"
        assert machine.reads
        assert machine.repeats() == {}

    def test_a_core_filed_under_a_cited_board_by_its_systemname_holds_it(self):
        # On a bare RetroArch a core whose systemname the map files under a
        # cited system holds that system, whatever database names it declares.
        cores = TestADerivedEmulatorList.CORES_DIR
        info = 'corename = "FBNeo"\nsystemname = "Arcade (various)"\ndatabase = "FBNeo - Arcade Games"\n'

        def bare(installed: bool):
            files = {TestADerivedEmulatorList.CFG_PATH: TestADerivedEmulatorList.CFG}
            if installed:
                files[f"{cores}/fbneo_libretro.info"] = info
            machine = FixtureMachine(
                files,
                cores={f"{cores}/fbneo_libretro.so": {"library_name": "FBNeo"}} if installed else {},
                dirs=[f"{HOME}/saves", cores],
            )
            return atlas.BareRetroArchFlatpak(HOME, machine)

        def status(installed: bool) -> str:
            resolution = bare(installed).emulators_for(("esde", "arcade")).resolution
            assert resolution is not None
            return resolution.status

        assert status(True) == "resolved"
        assert status(False) == "unknown"


class TestRetroDeckAnswersACitedSystemFromItsCores:
    """RetroDECK's catalogue questions for a held cited system answer from the installed cores (#784 D57)."""

    SYSTEM = ("romm", "bk")
    CONTENT = "/mnt/sd/retrodeck/roms/bk/Game.bin"

    def _handle(self, *, catalogue_unreadable: bool = False):
        name = "romm-bk-reaches-libretros-cited-bk-on-retrodeck"
        path = Path(__file__).parent.parent / "vectors" / "machines" / "system-pairs.json"
        inp = next(v for v in json.loads(path.read_text())["vectors"] if v["name"] == name)["input"]
        if catalogue_unreadable:
            inp = {
                **inp,
                "files": {
                    file: {"status": "unreadable"} if file.endswith("es_systems.xml") else text
                    for file, text in inp["files"].items()
                },
            }
        return next(i for i in atlas.detect(inp["home"], fixture_machine(inp)) if i.kind == "retrodeck")

    def test_a_label_a_derived_entry_carries_chooses_it(self):
        handle = self._handle()
        command = handle.launch_command(self.SYSTEM, self.CONTENT, label="bk")
        launchable = handle.launchable(self.SYSTEM, self.CONTENT, label="bk")
        assert command.entry is not None
        assert command.entry.core_so == "bk_libretro.so"
        assert command.command is None
        assert launchable.verdict == "unknown"
        # Both answers rest on the core enumeration and name what it read.
        assert launchable.sources
        assert launchable.sources == command.sources
        for answer in (command, launchable):
            assert [c.code for c in answer.caveats] == ["emulator-list-derived"]

    def test_a_label_no_derived_entry_carries_is_refused(self):
        handle = self._handle()
        command = handle.launch_command(self.SYSTEM, self.CONTENT, label="Other")
        launchable = handle.launchable(self.SYSTEM, self.CONTENT, label="Other")
        assert command.entry is None
        for answer in (command, launchable):
            assert [c.code for c in answer.caveats] == ["emulator-list-derived", "launch-command-label-unknown"]

    @pytest.mark.parametrize(
        "ask",
        [
            lambda handle, system, content: catalogue_contract(handle.emulators_for(system)),
            lambda handle, system, content: launch_command_contract(handle.launch_command(system, content)),
            lambda handle, system, content: launchable_contract(handle.launchable(system, content)),
        ],
        ids=["emulators_for", "launch_command", "launchable"],
    )
    def test_the_catalogue_is_not_consulted(self, ask):
        # As on the firmware route: the catalogue can neither enumerate nor
        # deny the entries of a system it never declares, so one that could
        # not be read changes nothing here.
        readable = ask(self._handle(), self.SYSTEM, self.CONTENT)
        assert readable["caveats"][0]["code"] == "emulator-list-derived"
        assert ask(self._handle(catalogue_unreadable=True), self.SYSTEM, self.CONTENT) == readable


class TestEmuDeckAnswersACitedSystemFromItsCores:
    """An EmuDeck with ES-DE answers its catalogue questions for a held cited system from the cores (#784 D57)."""

    SYSTEM = ("romm", "ti-83")
    CONTENT = "/home/deck/Emulation/roms/ti83/Game.8xp"
    HELD = "an-emudeck-catalogue-read-in-full-answers-a-cited-system-from-its-cores"
    SEALED = "an-undeclared-name-states-no-system-unknown-on-a-sealed-emudeck-catalogue"
    CORES = "/home/deck/.var/app/org.libretro.RetroArch/config/retroarch/cores"
    SHADOW = "/home/deck/ES-DE/resources/systems/linux/es_systems.xml"
    QUESTIONS = (
        lambda handle, system, content: catalogue_contract(handle.emulators_for(system)),
        lambda handle, system, content: launch_command_contract(handle.launch_command(system, content)),
        lambda handle, system, content: launchable_contract(handle.launchable(system, content)),
    )
    IDS = ["emulators_for", "launch_command", "launchable"]

    def _input(self, name: str):
        path = Path(__file__).parent.parent / "vectors" / "machines" / "system-pairs.json"
        return next(v for v in json.loads(path.read_text())["vectors"] if v["name"] == name)["input"]

    def _sealed_with_the_core(self, *, files=None):
        # The sealed machine with the held machine's Numero and its cfg lines.
        held, inp = self._input(self.HELD), self._input(self.SEALED)
        cfg = next(path for path in inp["files"] if path.endswith("retroarch.cfg"))
        moved = {path: text for path, text in held["files"].items() if path.startswith(self.CORES)}
        return {
            **inp,
            "files": {**inp["files"], cfg: held["files"][cfg], **moved, **(files or {})},
            "cores": held["cores"],
        }

    def _handle(self, inp, machine=None):
        found = atlas.detect(inp["home"], machine or fixture_machine(inp))
        return next(i for i in found if i.kind == "emudeck")

    @pytest.mark.parametrize("ask", QUESTIONS, ids=IDS)
    def test_the_catalogue_status_does_not_ride(self, ask):
        # The catalogue can neither enumerate nor deny the entries of a system
        # it never declares, so whether it was read in full, sealed or broken
        # changes nothing here — as on the firmware route and on RetroDECK.
        held = ask(self._handle(self._input(self.HELD)), self.SYSTEM, self.CONTENT)
        assert held["caveats"][0]["code"] == "emulator-list-derived"
        sealed = ask(self._handle(self._sealed_with_the_core()), self.SYSTEM, self.CONTENT)
        broken = self._sealed_with_the_core(files={self.SHADOW: {"status": "unreadable"}})
        assert [sealed, ask(self._handle(broken), self.SYSTEM, self.CONTENT)] == [held, held]

    @pytest.mark.parametrize("ask", QUESTIONS, ids=IDS)
    def test_without_es_de_the_catalogue_questions_still_refuse(self, ask):
        # D57 is about ES-DE's catalogue: with no ES-DE on the disk the
        # catalogue is unestablished, a cited system's included.
        inp = self._sealed_with_the_core()
        inp = {**inp, "files": {path: text for path, text in inp["files"].items() if "ES-DE" not in path}}
        codes = [caveat["code"] for caveat in ask(self._handle(inp), self.SYSTEM, self.CONTENT)["caveats"]]
        assert "emulator-catalogue-unestablished" in codes
        assert "emulator-list-derived" not in codes

    @pytest.mark.parametrize("ask", QUESTIONS, ids=IDS)
    @pytest.mark.parametrize("arrangement", ["complete", "sealed"])
    def test_a_cited_system_question_reads_each_source_once(self, arrangement, ask):
        inp = self._input(self.HELD) if arrangement == "complete" else self._sealed_with_the_core()
        machine = _CountingMachine.wrapping(fixture_machine(inp))
        handle = self._handle(inp, machine)
        machine.reads.clear()
        ask(handle, self.SYSTEM, self.CONTENT)
        # An empty read log would make the assertion vacuously true.
        assert machine.reads
        assert machine.repeats() == {}


class TestOneReadPerSourceOnEmuDeck:
    """EmuDeck's system questions read each source once, the D53 catalogue reading included.

    Stating ``system-unknown`` (#784 D53) takes a second look at the catalogue
    beside the answer's own; both have to see one revision of the marker, the
    companion cfg, the backend checkout's HEAD and the Flatpak override files.
    """

    QUESTIONS = (
        lambda handle, system: handle.emulators_for(system),
        lambda handle, system: handle.rom_location(system),
        lambda handle, system: handle.firmware_for_system(system),
        lambda handle, system: handle.launchable(system, "/home/deck/Emulation/roms/x/Game.bin"),
        lambda handle, system: handle.launch_command(system, "/home/deck/Emulation/roms/x/Game.bin"),
    )

    @pytest.mark.parametrize(
        "name",
        [
            "an-undeclared-name-states-system-unknown-on-a-complete-emudeck-catalogue",
            "an-undeclared-name-states-no-system-unknown-on-a-sealed-emudeck-catalogue",
        ],
        ids=["complete", "sealed"],
    )
    @pytest.mark.parametrize(
        "ask", QUESTIONS, ids=["emulators_for", "rom_location", "firmware", "launchable", "launch_command"]
    )
    def test_an_own_name_question_reads_each_source_once(self, name, ask):
        path = Path(__file__).parent.parent / "vectors" / "machines" / "system-pairs.json"
        inp = next(v for v in json.loads(path.read_text())["vectors"] if v["name"] == name)["input"]
        machine = _CountingMachine.wrapping(fixture_machine(inp))
        handle = next(i for i in atlas.detect(inp["home"], machine) if i.kind == "emudeck")
        machine.reads.clear()
        ask(handle, inp["catalogue_query"]["system"])
        # An empty read log would make the assertion vacuously true.
        assert machine.reads
        assert machine.repeats() == {}


class TestTheGamelistQuestionTakesPairs:
    """A gamelist is filed under the system the asked pairs resolve to (#784 D44)."""

    def _handle(self):
        return _retrodeck(TestOneReadPerSourcePerQuery.FILES, cores=TestOneReadPerSourcePerQuery.CORES)

    def test_a_pair_the_table_routes_reads_the_resolved_systems_gamelist(self):
        # libretro's key differs from the gamelist folder's name, so only the
        # resolved system finds the file.
        rd = self._handle()
        by_name = rd.gamelist_selections("n64")
        assert dict(by_name.per_game), "an empty gamelist would make the comparison vacuous"
        assert rd.gamelist_selections(("libretro", "Nintendo - Nintendo 64")) == by_name
        assert rd.gamelist_selections(("esde", "n64")) == by_name

    def test_a_name_the_catalogue_does_not_declare_refuses(self):
        # The answer has no caveat list to carry system-unknown in (#784 D53),
        # so an undeclared name is refused rather than answered as a system
        # with no gamelist.
        rd = self._handle()
        with pytest.raises(ValueError, match="names no single system.*declares no system 'dreamcast'"):
            rd.gamelist_selections("dreamcast")

    def test_a_system_es_de_skips_refuses(self):
        # Declared without an <extension> list, so ES-DE skips it wholesale
        # and the installation does not hold it (#784 D58): refused, as an
        # undeclared name is, rather than answered from its gamelist.
        files = dict(TestOneReadPerSourcePerQuery.FILES)
        bundled = TestOneReadPerSourcePerQuery.DEPLOY_ESDE
        files[bundled] = files[bundled].replace("    <extension>.z64 .Z64</extension>\n", "")
        assert "<extension>" not in files[bundled]
        rd = _retrodeck(files, cores=TestOneReadPerSourcePerQuery.CORES)
        with pytest.raises(ValueError, match=r"names no single system.*'n64' \(esde\) without an <extension> list that names an extension"):
            rd.gamelist_selections("n64")

    def test_a_resolved_systems_other_statements_are_not_carried(self):
        # A version on a pair read live is not applied; the answer cannot say
        # so and answers for the system as resolved.
        rd = self._handle()
        assert rd.gamelist_selections(("esde", "n64", "1.0")) == rd.gamelist_selections("n64")


class TestCfgDirectorySpelling:
    """A cfg names its directories however whoever wrote the line spelled them.

    ``some/dir`` and ``some/dir/`` are one directory to the machine, and the
    keys travel straight from the cfg into ``path_kind`` (``_cfg_directory``),
    so an answer that depended on the trailing slash would report an unresolved
    core catalogue for an installation that is entirely fine.
    """

    INFO = f"{RD_DEPLOY_CORES}/pcsx2_libretro.info"

    def _machine(self, slash):
        return FixtureMachine(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    f'system_directory = "/mnt/sd/retrodeck/bios{slash}"\n'
                    f'libretro_info_path = "/app/cores{slash}"\n'
                    f'libretro_directory = "/app/cores{slash}"\n'
                    f'savefile_directory = "/mnt/sd/retrodeck/saves{slash}"\n'
                ),
                self.INFO: 'display_name = "LRPS2"\nfirmware_count = "1"\nfirmware0_path = "ps2/bios/rom1.bin"\n',
                "/mnt/sd/retrodeck/bios/ps2/bios/rom1.bin": "rom",
                "/mnt/sd/retrodeck/saves/.keep": "",
            },
            cores={f"{RD_DEPLOY_CORES}/pcsx2_libretro.so": {"library_name": "LRPS2"}},
        )

    def test_a_trailing_slash_on_a_cfg_directory_changes_no_answer(self):
        plain = atlas.RetroDeck(HOME, self._machine("")).firmware_inventory()
        slashed = atlas.RetroDeck(HOME, self._machine("/")).firmware_inventory()
        assert [c.core_so for c in slashed.cores] == [c.core_so for c in plain.cores]
        assert [c.core_so for c in plain.cores] == ["pcsx2_libretro.so"]
        assert [c.code for c in slashed.caveats] == [c.code for c in plain.caveats]
        assert [r.found for r in slashed.requirements] == ["file"]


class TestBareRetroArch:
    def test_native_upstream_default_sorts_by_core(self):
        # config.def.h:982 — upstream defaults to sort-by-core.
        machine = FixtureMachine(
            {
                f"{HOME}/.config/retroarch/retroarch.cfg": 'savefile_directory = "~/saves"\n',
                f"{HOME}/saves/.keep": "",
                f"{HOME}/roms/gba/Game.zip": "",
            }
        )
        inst = atlas.BareRetroArchNative(HOME, machine)
        p = placed(inst.savefile_location(content_path=f"{HOME}/roms/gba/Game.zip"))
        assert p.dir == f"{HOME}/saves/<library_name>"
        assert p.needs == ("library_name",)


class TestEveryHandleAnswersTheCatalogueQuestion:
    """The question is about an arrangement, so no handle may decline to answer it.

    Before, only RetroDECK had the method and a consumer had to narrow with
    ``isinstance`` — which meant deciding, without help, what the other
    arrangements would have said. They say it themselves now, and the two
    reasons for having nothing to say are different claims that must not
    collapse: one is a fact about the machine, the other is about atlas.
    """

    RA_FILES = {
        f"{HOME}/.config/retroarch/retroarch.cfg": 'savefile_directory = "~/saves"\n',
        f"{HOME}/saves/.keep": "",
    }
    EMUDECK_FILES = {
        EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\nsavesPath="$HOME/Emulation/saves"\n',
        STANDALONE_CFG: 'savefile_directory = "~/Emulation/saves"\n',
    }
    DEPLOY_ESDE = (
        "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/retrodeck/components"
        "/es-de/share/es-de/resources/systems/linux/es_systems.xml"
    )

    def _only(self, files, **kwargs):
        return atlas.detect(HOME, FixtureMachine(files, **kwargs))[0]

    def test_a_bare_retroarch_states_the_arrangement_has_none(self):
        # A settled fact: RetroArch ships no frontend catalogue, and no
        # evidence work would change that. The evidence caveat beside it is a
        # different claim — no bare install has been observed live — and every
        # answer from an unverified arrangement carries it (atlas.evidence).
        answer = self._only(self.RA_FILES).emulators_for("Nintendo - Nintendo 64")
        assert answer.entries == ()
        assert [c.code for c in answer.caveats] == [
            atlas.CAVEAT_EMULATOR_CATALOGUE_UNAVAILABLE,
            atlas.CAVEAT_SYSTEM_UNKNOWN,
            atlas.CAVEAT_ARRANGEMENT_UNVERIFIED,
        ]

    def test_an_emudeck_arrangement_states_that_atlas_has_not_established_it(self):
        # EmuDeck installs a frontend; which one, and where it keeps its
        # catalogue, is what nobody has established. Saying "none" here would
        # be atlas reporting its own gap as a property of the machine.
        dirs = [f"{HOME}/Emulation/saves", f"{HOME}/Emulation/bios"]
        answer = self._only(self.EMUDECK_FILES, dirs=dirs).emulators_for("n64")
        assert answer.entries == ()
        assert [c.code for c in answer.caveats] == [
            atlas.CAVEAT_EMULATOR_CATALOGUE_UNESTABLISHED,
        ]

    def test_the_two_refusals_are_different_codes(self):
        # The whole point of two: a client rendering "no emulators" may act on
        # the first and must not act on the second.
        bare = self._only(self.RA_FILES).emulators_for("n64")
        emudeck = self._only(self.EMUDECK_FILES, dirs=[f"{HOME}/Emulation/saves"]).emulators_for("n64")
        assert bare.caveats[0].code != emudeck.caveats[0].code

    def test_the_systems_question_answers_the_same_way(self):
        answer = self._only(self.RA_FILES).systems()
        assert answer.systems == ()
        assert [c.code for c in answer.caveats] == [
            atlas.CAVEAT_EMULATOR_CATALOGUE_UNAVAILABLE,
            atlas.CAVEAT_ARRANGEMENT_UNVERIFIED,
        ]

    def test_an_unreadable_retrodeck_catalogue_is_not_an_empty_one(self):
        """The defect this answer object exists for, on the handle that has a catalogue.

        The read flag was computed and thrown away, so an ``es_systems.xml``
        that could not be read produced the same empty tuple as a catalogue
        that was read and declares nothing — and the caller could not tell that
        atlas had never looked.
        """
        machine = FixtureMachine(
            {RETRODECK_JSON: RD_JSON, self.DEPLOY_ESDE: {"status": "unreadable"}},
            dirs=["/mnt/sd/retrodeck/saves", RD_BIOS],
        )
        rd = atlas.RetroDeck(HOME, machine)
        for answer in (rd.emulators_for("n64"), rd.systems()):
            assert [c.code for c in answer.caveats] == [atlas.CAVEAT_EMULATOR_CATALOGUE_UNREADABLE]
        assert rd.emulators_for("n64").entries == ()
        assert rd.systems().systems == ()

    def test_a_read_catalogue_that_does_not_declare_the_system_states_it_unknown_on_a_healthy_installation(self):
        # The one empty answer a client may act on: read, and the frontend
        # declares no such system, which system-unknown states (#784 D53).
        # That it is the only caveat is this fixture's health talking too —
        # on a broken installation the findings sit beside it, which is why
        # the client's test is the codes rather than the list's length.
        machine = FixtureMachine(
            {
                RETRODECK_JSON: RD_JSON,
                self.DEPLOY_ESDE: '<?xml version="1.0"?>\n<systemList>\n  <system><name>n64</name>'
                '<path>%ROMPATH%/n64</path>\n    <command label="Mupen64Plus-Next">'
                "%EMULATOR_RETROARCH% -L %CORE_RETROARCH%/mupen64plus_next_libretro.so %ROM%"
                "</command>\n  </system>\n</systemList>\n",
            },
            dirs=["/mnt/sd/retrodeck/saves", RD_BIOS],
        )
        answer = atlas.RetroDeck(HOME, machine).emulators_for("dreamcast")
        assert answer.entries == ()
        assert [(c.code, dict(c.data)) for c in answer.caveats] == [
            (atlas.CAVEAT_SYSTEM_UNKNOWN, {"source": "esde", "key": "dreamcast"})
        ]

    def test_a_system_only_inside_an_xml_comment_is_unknown_and_says_why(self):
        # A commented-out block is text the frontend does not load, so the
        # system is not here; the message names the comment, so a reader who
        # sees the block in the file learns why it does not count (#784 D53).
        machine = FixtureMachine(
            {
                RETRODECK_JSON: RD_JSON,
                self.DEPLOY_ESDE: '<?xml version="1.0"?>\n<systemList>\n  <system><name>n64</name>'
                "<path>%ROMPATH%/n64</path>\n    <command label=\"Mupen64Plus-Next\">"
                "%EMULATOR_RETROARCH% -L %CORE_RETROARCH%/mupen64plus_next_libretro.so %ROM%"
                "</command>\n  </system>\n  <!-- <system><name>dreamcast</name>"
                "<path>%ROMPATH%/dreamcast</path></system> -->\n</systemList>\n",
            },
            dirs=["/mnt/sd/retrodeck/saves", RD_BIOS],
        )
        (caveat,) = atlas.RetroDeck(HOME, machine).emulators_for("dreamcast").caveats
        assert caveat.code == atlas.CAVEAT_SYSTEM_UNKNOWN
        assert "only inside an XML comment" in caveat.message


class TestTheRomDirectorySettingIsReadOrRefused:
    """Which empty an ``es_settings.xml`` is decides whether the default may apply.

    ES-DE falls back on its own ``<home>/ROMs`` only where the setting is not
    set. A file that exists and could not be read says nothing about the
    setting, so answering the default there would state a directory belonging
    to a configuration nobody established — the collapse this suite guards.
    """

    DEPLOY_ESDE = (
        "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/retrodeck/components"
        "/es-de/share/es-de/resources/systems/linux/es_systems.xml"
    )
    ES_SYSTEMS = (
        '<?xml version="1.0"?>\n<systemList>\n  <system><name>n64</name>\n'
        "    <path>%ROMPATH%/n64</path>\n    <extension>.z64 .Z64</extension>\n"
        '    <command label="Mupen64Plus-Next">retroarch -L '
        "/app/cores/mupen64plus_next_libretro.so %ROM%</command>\n  </system>\n</systemList>\n"
    )
    SETTINGS = ESDE_SETTINGS
    CONFIG_HOME = f"{HOME}/.var/app/net.retrodeck.retrodeck/config"
    DEFAULT_DIR = f"{CONFIG_HOME}/ROMs/n64"
    UNREADABLE = {"status": "unreadable"}
    NOT_ABSOLUTE = "Emulation/roms"
    NOT_ABSOLUTE_SETTINGS = f'<string name="ROMDirectory" value="{NOT_ABSOLUTE}" />'
    TILDE_SETTINGS = '<string name="ROMDirectory" value="~/Emulation/roms" />'

    def _placement(self, settings=None, system="n64"):
        files = {RETRODECK_JSON: RD_JSON, self.DEPLOY_ESDE: self.ES_SYSTEMS}
        if settings is not None:
            files[self.SETTINGS] = settings
        machine = FixtureMachine(files, dirs=["/mnt/sd/retrodeck/saves", RD_BIOS])
        return atlas.RetroDeck(HOME, machine).rom_location(system)

    @staticmethod
    def _cites_the_settings(placement) -> bool:
        """Whether the answer claims to have read ES-DE's settings file."""
        return any("es_settings.xml" in source for source in placement.sources)

    def test_no_settings_file_at_all_resolves_the_frontends_own_default(self):
        # Missing is a reading: there is no file, so there is no configured
        # value, and the frontend's home-relative default is what applies.
        placement = self._placement()
        assert placement.dir == self.DEFAULT_DIR
        assert placement.caveats == ()

    def test_a_file_that_sets_the_key_empty_resolves_the_default_too(self):
        placement = self._placement('<string name="ROMDirectory" value="" />')
        assert placement.dir == self.DEFAULT_DIR
        assert placement.caveats == ()

    def test_a_file_that_names_no_such_key_resolves_the_default_too(self):
        placement = self._placement('<string name="MediaDirectory" value="/media" />')
        assert placement.dir == self.DEFAULT_DIR
        assert placement.caveats == ()

    def test_settings_that_cannot_be_read_state_no_directory(self):
        placement = self._placement(self.UNREADABLE)
        assert placement.dir is None
        assert [c.code for c in placement.caveats] == [atlas.CAVEAT_FRONTEND_SETTINGS_UNREADABLE]

    def test_the_unreadable_caveat_names_the_file_and_the_read_status(self):
        caveat = self._placement(self.UNREADABLE).caveats[0]
        assert caveat.data == {"source": "esde", "key": "n64", "path": self.SETTINGS, "status": "unreadable"}

    def test_settings_whose_bytes_are_not_text_state_no_directory(self):
        placement = self._placement({"status": "invalid-text"})
        assert [c.code for c in placement.caveats] == [atlas.CAVEAT_FRONTEND_SETTINGS_UNREADABLE]
        assert placement.caveats[0].data["status"] == "invalid-text"

    def test_settings_that_do_not_parse_state_no_directory(self):
        placement = self._placement("this is not xml <<<")
        assert [c.code for c in placement.caveats] == [atlas.CAVEAT_FRONTEND_SETTINGS_UNREADABLE]
        assert placement.caveats[0].data["status"] == "unparseable"

    def test_an_unreadable_file_is_not_the_default_case(self):
        # The collapse itself: the two must not answer the same directory.
        assert self._placement(self.UNREADABLE).dir != self._placement().dir

    def test_the_extensions_survive_settings_nobody_could_read(self):
        # Which files launch is declared in the same element and does not
        # depend on where they sit.
        assert self._placement(self.UNREADABLE).extensions == (".z64", ".Z64")

    def test_a_resolving_answer_cites_the_settings_it_read(self):
        # The counterpart the two assertions below would be vacuous without.
        assert self._cites_the_settings(self._placement('<string name="ROMDirectory" value="/r" />'))

    def test_an_unreadable_settings_file_is_not_cited_as_a_source(self):
        # A source names a reading the answer rests on, and this one rests on
        # the failure — which the caveat states instead.
        assert not self._cites_the_settings(self._placement(self.UNREADABLE))

    def test_a_relative_setting_is_refused_rather_than_guessed(self):
        # Relative resolves against the ES-DE process's working directory,
        # which atlas has not established. ~ is not this case: the frontend
        # expands it against a home this handle reads (below).
        placement = self._placement(self.NOT_ABSOLUTE_SETTINGS)
        assert placement.dir is None
        assert [c.code for c in placement.caveats] == [atlas.CAVEAT_ROM_PATH_UNRESOLVED]

    def test_a_tilde_setting_expands_against_the_frontends_own_home(self):
        # ES-DE expands every ~ in the setting (FileData.cpp:289 via
        # expandHomePath), and this frontend's home is the launcher's
        # --home "${XDG_CONFIG_HOME}" — the per-app config home, not the
        # user's: the same home the empty-setting default derives from.
        placement = self._placement(self.TILDE_SETTINGS)
        assert placement.dir == f"{self.CONFIG_HOME}/Emulation/roms/n64"
        assert placement.caveats == ()

    def test_the_expansion_home_is_not_the_users(self):
        # The discriminating direction: a naive expansion against $HOME names
        # a real directory ES-DE never launches from.
        assert self._placement(self.TILDE_SETTINGS).dir != f"{HOME}/Emulation/roms/n64"

    def test_a_tilde_anywhere_is_replaced_as_text(self):
        # Not a shell's tilde grammar: expandHomePath is a plain replace of
        # every ~, so ~roms is the home with "roms" glued on — and that
        # directory, odd or not, is the one the frontend launches from.
        placement = self._placement('<string name="ROMDirectory" value="~roms" />')
        assert placement.dir == f"{self.CONFIG_HOME}roms/n64"

    def test_a_refusal_names_the_raw_text_even_when_a_tilde_expanded(self):
        # Emulation/~/roms expands and is still relative: the refusal must
        # carry the setting's own text — the value whose remedy is an edit —
        # never the half-expanded string.
        placement = self._placement('<string name="ROMDirectory" value="Emulation/~/roms" />')
        assert placement.dir is None
        caveat = placement.caveats[0]
        assert caveat.code == atlas.CAVEAT_ROM_PATH_UNRESOLVED
        assert caveat.data["configured"] == "Emulation/~/roms"

    def test_a_tilde_setting_expands_the_same_under_an_xdg_override(self):
        # A Flatpak override redefining XDG_CONFIG_HOME never reaches the
        # app: flatpak force-pins the XDG_*_HOME variables to the per-app
        # directories after applying every override (flatpak-context.c:
        # 3158-3187 via flatpak-run.c:3574, at 1.16.6), so the frontend's
        # --home — and with it both the unset default and this expansion —
        # stays exactly where atlas read it.
        machine = FixtureMachine(
            {
                RETRODECK_JSON: RD_JSON,
                self.DEPLOY_ESDE: self.ES_SYSTEMS,
                self.SETTINGS: self.TILDE_SETTINGS,
                f"{HOME}/.local/share/flatpak/overrides/net.retrodeck.retrodeck": (
                    "[Environment]\nXDG_CONFIG_HOME=/mnt/elsewhere/config\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves", RD_BIOS],
        )
        placement = atlas.RetroDeck(HOME, machine).rom_location("n64")
        assert placement.dir == f"{self.CONFIG_HOME}/Emulation/roms/n64"
        assert placement.caveats == ()

    def test_the_refusal_names_the_declaration_and_the_configured_value(self):
        caveat = self._placement(self.NOT_ABSOLUTE_SETTINGS).caveats[0]
        assert caveat.data == {
            "source": "esde",
            "key": "n64",
            "declared": "%ROMPATH%/n64",
            "configured": self.NOT_ABSOLUTE,
        }

    def test_the_refusal_says_which_value_it_would_not_resolve_against(self):
        # The message is prose and non-contractual, but a reason that never
        # names the offending value leaves nothing to act on.
        caveat = self._placement(self.NOT_ABSOLUTE_SETTINGS).caveats[0]
        assert self.NOT_ABSOLUTE in caveat.message
        assert "not an absolute path" in caveat.message

    def test_roms_dir_answers_the_root_es_de_substitutes(self):
        # The root, not a system's directory — no <path> is applied to it.
        machine = FixtureMachine(
            {RETRODECK_JSON: RD_JSON, ESDE_SETTINGS: '<string name="ROMDirectory" value="/r" />'},
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        assert atlas.RetroDeck(HOME, machine).roms_dir() == "/r"

    def test_roms_dir_no_longer_follows_the_markers_roms_path(self):
        machine = FixtureMachine(
            {
                RETRODECK_JSON: (
                    '{"paths": {"rd_home_path": "/mnt/sd/retrodeck", '
                    '"saves_path": "/mnt/sd/retrodeck/saves", "roms_path": "/mnt/sd/games"}}'
                ),
                ESDE_SETTINGS: '<string name="ROMDirectory" value="/mnt/sd/es-de-roms" />',
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        assert atlas.RetroDeck(HOME, machine).roms_dir() == "/mnt/sd/es-de-roms"

    def test_roms_dir_refuses_rather_than_inventing_a_root(self):
        # A bare string cannot carry which of the three ways it refused, so it
        # answers None and the caveated route is rom_location(system).
        machine = FixtureMachine(
            {RETRODECK_JSON: RD_JSON, ESDE_SETTINGS: {"status": "unreadable"}},
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        assert atlas.RetroDeck(HOME, machine).roms_dir() is None

    def test_the_undeclared_branch_never_opens_the_settings_file(self):
        # Fixed with the sources: this answer returns before reading them, so
        # citing ROMDirectory would claim a reading that did not happen.
        placement = self._placement(system="dreamcast")
        assert [c.code for c in placement.caveats] == [atlas.CAVEAT_SYSTEM_UNKNOWN]
        assert not self._cites_the_settings(placement)


class TestEveryAnswerStatesTheInstallationsHealth:
    """A broken installation says so on every answer, not only on placements.

    The rule is blanket on purpose: a finding is a true statement about the
    installation whatever was asked, while a map of which finding affects which
    answer would have to be maintained and could rot silently. What broke is in
    the ``data``; judging relevance is the client's.

    The findings come from the reads each route already makes — never from a
    second ``health()`` call inside a query — so the one-read-per-source
    invariant above covers this wiring too. That is what bounds the blanket:
    the marker, root, saves root and BIOS folder findings ride every answer
    here, while a finding with a read of its own (the catalogue, the ROM root,
    the content trees, RetroArch's own cfg) rides only where that read is made.
    """

    ESDE = (
        "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/retrodeck/components"
        "/es-de/share/es-de/resources/systems/linux/es_systems.xml"
    )
    ES_SYSTEMS = (
        '<?xml version="1.0"?>\n<systemList>\n  <system><name>n64</name>\n'
        "    <extension>.z64 .Z64</extension>\n"
        '    <command label="Mupen64Plus-Next">retroarch -L '
        "/app/cores/mupen64plus_next_libretro.so %ROM%</command>\n  </system>\n</systemList>\n"
    )
    # A marker whose `saves_path` is not a string: present, parseable, and
    # unusable — so the roots fall back to defaults that do not exist either.
    # The frontend's default ROM root is there: its finding is health()'s own
    # and rides no answer, which the comparisons below are not about.
    BROKEN = {
        RETRODECK_JSON: '{"paths": {"rd_home_path": "/mnt/sd/retrodeck", "saves_path": 7}}',
        RETRODECK_CFG: "",
        f"{RD_DEFAULT_ROMS}/systeminfo.txt": "",
    }
    HEALTHY = {RETRODECK_JSON: RD_JSON, RETRODECK_CFG: "", "/mnt/sd/retrodeck/roms/systeminfo.txt": ""}
    HEALTHY_DIRS = ["/mnt/sd/retrodeck/saves", RD_BIOS, RD_DEFAULT_ROMS]
    CORE_SO = "mgba_libretro.so"

    def _answers(self, rd) -> dict[str, tuple[atlas.Caveat, ...]]:
        return {
            "savefile_location": placed(rd.savefile_location(core_so=self.CORE_SO)).caveats,
            "systems": rd.systems().caveats,
            "emulators_for": rd.emulators_for("n64").caveats,
            "firmware_for_core": rd.firmware_for_core(core_so=self.CORE_SO).caveats,
            "firmware_for_system": rd.firmware_for_system(system="n64").caveats,
            "firmware_inventory": rd.firmware_inventory().caveats,
            "identify_firmware": rd.identify_firmware(md5="deadbeef").caveats,
        }

    def test_the_fixture_is_broken_in_four_ways(self):
        assert _retrodeck(self.BROKEN).health().codes == (
            atlas.HEALTH_ISSUE_MARKER_INVALID,
            atlas.HEALTH_ISSUE_ROOT_MISSING,
            atlas.HEALTH_ISSUE_SAVES_ROOT_MISSING,
            atlas.HEALTH_ISSUE_BIOS_ROOT_MISSING,
        )

    def test_every_answer_leads_with_the_findings(self):
        rd = _retrodeck(self.BROKEN)
        findings = list(rd.health().issues)
        led = {q: list(c[: len(findings)]) for q, c in self._answers(rd).items()}
        assert led == {question: findings for question in led}

    def test_each_finding_arrives_exactly_once(self):
        rd = _retrodeck(self.BROKEN)
        codes = rd.health().codes
        repeated = {
            question: sorted(c for c in codes if [x.code for x in caveats].count(c) != 1)
            for question, caveats in self._answers(rd).items()
        }
        assert {q: r for q, r in repeated.items() if r} == {}

    def test_a_finding_keeps_its_own_message(self):
        # The re-wrap tell: a category prefix or a rebuilt message shows here.
        rd = _retrodeck(self.BROKEN)
        finding = rd.health().issues[0]
        carried = rd.firmware_inventory().caveats[0]
        assert (carried.code, carried.message, dict(carried.data)) == (
            finding.code,
            finding.message,
            dict(finding.data),
        )

    def test_a_healthy_installation_adds_nothing(self):
        rd = _retrodeck(self.HEALTHY, dirs=self.HEALTHY_DIRS)
        assert rd.health() == atlas.Health()
        health_codes = {
            atlas.HEALTH_ISSUE_MARKER_INVALID,
            atlas.HEALTH_ISSUE_ROOT_MISSING,
            atlas.HEALTH_ISSUE_SAVES_ROOT_MISSING,
            atlas.HEALTH_ISSUE_BIOS_ROOT_MISSING,
        }
        stated = {
            question: [c.code for c in caveats if c.code in health_codes]
            for question, caveats in self._answers(rd).items()
        }
        assert {q: codes for q, codes in stated.items() if codes} == {}

    def test_the_entry_route_carries_them_too(self):
        # The composed path — a catalogue entry answering for its own core —
        # goes through the placement seam, so it should come free. Checked.
        rd = _retrodeck({**self.BROKEN, self.ESDE: self.ES_SYSTEMS})
        entry = rd.emulators_for("n64").entries[0]
        placement = placed(entry.savefile_location())
        assert not isinstance(placement, atlas.Unresolved)
        carried = [c.code for c in placement.caveats]
        assert carried[: len(rd.health().codes)] == list(rd.health().codes)


class TestTheFolderFindingsRideWhereTheirReadsDo:
    """The BIOS folder rides every answer; the ROM root rides ``health()`` alone (issue #599).

    The BIOS check is a stat on a marker value every question has read, the
    way the saves root is. The ROM check reads ES-DE's settings, which most
    questions never open, so by the one-read model only the health question
    states it.
    """

    CORE_SO = "mgba_libretro.so"
    MARKER = '{"paths": {"rd_home_path": "/mnt/sd/retrodeck", "saves_path": "/mnt/sd/retrodeck/saves"}}'

    def _rd(self, dirs):
        return _retrodeck({RETRODECK_JSON: self.MARKER, RETRODECK_CFG: ""}, dirs=dirs)

    def _answer_codes(self, rd) -> dict[str, list[str]]:
        return {
            "savefile_location": [c.code for c in placed(rd.savefile_location(core_so=self.CORE_SO)).caveats],
            "systems": [c.code for c in rd.systems().caveats],
            "firmware_inventory": [c.code for c in rd.firmware_inventory().caveats],
        }

    def test_a_missing_bios_folder_rides_every_answer(self):
        rd = self._rd(["/mnt/sd/retrodeck/saves", RD_DEFAULT_ROMS])
        assert rd.health().codes == (atlas.HEALTH_ISSUE_BIOS_ROOT_MISSING,)
        missing = {q: atlas.HEALTH_ISSUE_BIOS_ROOT_MISSING in codes for q, codes in self._answer_codes(rd).items()}
        assert missing == {q: True for q in missing}

    def test_a_missing_rom_root_rides_health_alone(self):
        rd = self._rd(["/mnt/sd/retrodeck/saves", RD_BIOS])
        assert rd.health().codes == (atlas.HEALTH_ISSUE_ROMS_ROOT_MISSING,)
        stated = {q: atlas.HEALTH_ISSUE_ROMS_ROOT_MISSING in codes for q, codes in self._answer_codes(rd).items()}
        assert stated == {q: False for q in stated}

    def test_the_rom_root_checked_is_the_one_roms_dir_answers(self):
        rd = _retrodeck(
            {
                RETRODECK_JSON: self.MARKER,
                RETRODECK_CFG: "",
                ESDE_SETTINGS: '<string name="ROMDirectory" value="/mnt/usb/roms/" />',
            },
            dirs=["/mnt/sd/retrodeck/saves", RD_BIOS, RD_DEFAULT_ROMS],
        )
        assert [dict(c.data) for c in rd.health().issues] == [{"path": rd.roms_dir()}]


class TestAPortableTxtBesideEsdesAppImageIsIgnored:
    """A ``portable.txt`` beside EmuDeck's ES-DE AppImage changes no answer at all (#630).

    ES-DE looks for the file in ``getExePath()`` (main.cpp:148-149 at
    v3.4.1), the directory of the canonical ``/proc/self/exe``
    (FileSystemUtil.cpp:383-404) — inside the AppImage's own mount, never the
    folder the image file sits in. So the home every ``~`` resolves against
    is the user's whether or not the file is there, and every answer, sources
    and all, is the one the machine without it gives.
    """

    PORTABLE = f"{HOME}/Applications/portable.txt"
    SETTINGS = f"{HOME}/ES-DE/settings/es_settings.xml"
    CONTENT = f"{HOME}/ROMs/gba/Game.gba"
    FILES = {
        EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\nsavesPath="$HOME/Emulation/saves"\n',
        STANDALONE_CFG: "",
        f"{HOME}/ES-DE/custom_systems/es_systems.xml": (
            '<?xml version="1.0"?><systemList><system><name>gba</name><path>%ROMPATH%/gba</path>'
            '<extension>.gba</extension><command label="mGBA">%EMULATOR_RETROARCH% -L '
            "%CORE_RETROARCH%/mgba_libretro.so %ROM%</command></system></systemList>"
        ),
        CONTENT: "",
    }
    DIRS = [f"{HOME}/Emulation/saves", f"{HOME}/Emulation/bios"]
    # ROMDirectory unset, ~-relative and absolute: the two home-derived
    # spellings the file was once taken to unsettle, and the one it never did.
    ROM_DIRECTORIES = (
        None,
        '<string name="ROMDirectory" value="~/ROMs" />',
        '<string name="ROMDirectory" value="/mnt/usb/roms" />',
    )

    def _ed(self, settings, *, portable):
        files = {**self.FILES}
        if settings is not None:
            files[self.SETTINGS] = settings
        if portable:
            files[self.PORTABLE] = ""
        return atlas.EmuDeck(HOME, FixtureMachine(files, dirs=self.DIRS))

    def _answers(self, ed):
        """Contract serializations plus sources — entry objects hold their handle, so raw equality cannot compare two handles' answers."""
        from atlas.contract import (
            catalogue_contract,
            firmware_contract,
            health_contract,
            rom_placement_contract,
            roots_contract,
            savefile_answer_contract,
            systems_contract,
        )

        entry = ed.emulators_for("gba").entries[0]
        answers = {
            "roots": (roots_contract(ed.roots()), ed.roots().sources),
            "health": (health_contract(ed.health()), ()),
            "roms_dir": (ed.roms_dir(), ()),
            "systems": (systems_contract(ed.systems()), ed.systems().sources),
            "rom_location": (rom_placement_contract(ed.rom_location("gba")), ed.rom_location("gba").sources),
            "emulators_for": (catalogue_contract(ed.emulators_for("gba")), ed.emulators_for("gba").sources),
            "emulators_for_content": (
                catalogue_contract(ed.emulators_for("gba", content_path=self.CONTENT)),
                ed.emulators_for("gba", content_path=self.CONTENT).sources,
            ),
            "entry_savefile_location": (
                savefile_answer_contract(entry.savefile_location(content_path=self.CONTENT)),
                (),
            ),
            "firmware_for_system": (firmware_contract(ed.firmware_for_system("gba")), ()),
            "firmware_inventory": (firmware_contract(ed.firmware_inventory()), ()),
        }
        return answers

    def test_the_file_changes_no_answer(self):
        for settings in self.ROM_DIRECTORIES:
            assert self._answers(self._ed(settings, portable=True)) == self._answers(
                self._ed(settings, portable=False)
            ), settings

    def test_the_unset_default_resolves_against_the_users_home(self):
        assert self._ed(None, portable=True).roms_dir() == f"{HOME}/ROMs"


class TestAFlatpakOverrideCannotMoveTheConfigHome:
    """An XDG override is inert: the config home a RetroDECK answer reads is the one in force.

    flatpak force-pins the ``XDG_*_HOME`` variables to the per-app
    directories AFTER applying every override and ``--env``
    (flatpak-context.c:3158-3187 applied via flatpak-run.c:3574, against the
    override env applied at :3352, both with overwrite; flatpak 1.16.6;
    flatpak-run(1) documents the pin, flatpak/flatpak#4529 closed the request
    to lift it). So an ``[Environment]`` override naming ``XDG_CONFIG_HOME``
    never reaches the app, the tree atlas reads is exactly the tree the
    frontend and its emulators use, and no answer carries doubt about it —
    the old relocation refusals and riders were stating doubt the pinned
    source refutes.
    """

    DEPLOY_ESDE = (
        "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/retrodeck/components"
        "/es-de/share/es-de/resources/systems/linux/es_systems.xml"
    )
    ES_SYSTEMS = (
        '<?xml version="1.0"?>\n<systemList>\n  <system><name>n64</name>\n'
        "    <path>%ROMPATH%/n64</path>\n    <extension>.z64 .Z64</extension>\n"
        '    <command label="Mupen64Plus-Next">retroarch -L '
        "/app/cores/mupen64plus_next_libretro.so %ROM%</command>\n  </system>\n</systemList>\n"
    )
    FILES = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: (
            'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
            'system_directory = "/mnt/sd/retrodeck/bios"\n'
            'libretro_info_path = "/app/cores"\nlibretro_directory = "/app/cores"\n'
            'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
        ),
        DEPLOY_ESDE: ES_SYSTEMS,
        f"{RD_DEPLOY_CORES}/mupen64plus_next_libretro.info": 'display_name = "Mupen64Plus-Next"\n',
        "/mnt/sd/retrodeck/saves/.keep": "",
        "/mnt/sd/retrodeck/bios/.keep": "",
        "/mnt/sd/retrodeck/roms/n64/Game.z64": "",
        ESDE_SETTINGS: '<string name="ROMDirectory" value="/mnt/sd/retrodeck/roms" />',
    }
    CORES = {f"{RD_DEPLOY_CORES}/mupen64plus_next_libretro.so": {"library_name": "Mupen64Plus-Next"}}
    CORE = "mupen64plus_next_libretro.so"
    CONTENT = "/mnt/sd/retrodeck/roms/n64/Game.z64"
    OVERRIDE = f"{HOME}/.local/share/flatpak/overrides/net.retrodeck.retrodeck"
    MOVED = "[Context]\nfilesystems=host;\n\n[Environment]\nXDG_CONFIG_HOME=/mnt/elsewhere/config\n"
    # The settings file with ROMDirectory unset: the state the home-derived
    # default applies to, which is the state the ROM refusal guards.
    UNSET_SETTINGS = '<string name="ROMDirectory" value="" />'

    # The pinned default config home — where the XDG pin keeps every read.
    CONFIG_HOME = f"{HOME}/.var/app/net.retrodeck.retrodeck/config"

    def _rd(self, extra=None):
        return _retrodeck({**self.FILES, **(extra or {})}, cores=self.CORES)

    def _relocated(self, extra=None):
        return self._rd({self.OVERRIDE: self.MOVED, **(extra or {})})

    def _questions(self, rd):
        return {
            "savefile_location": placed(rd.savefile_location(content_path=self.CONTENT, core_so=self.CORE)),
            "savestate_location": state_placed(rd.savestate_location(content_path=self.CONTENT, core_so=self.CORE)),
            "systems": rd.systems(),
            "emulators_for": rd.emulators_for("n64"),
            "emulators_for_content": rd.emulators_for("n64", content_path=self.CONTENT),
            "rom_location": rd.rom_location("n64"),
            "firmware_for_core": rd.firmware_for_core(core_so=self.CORE),
            "firmware_for_system": rd.firmware_for_system(system="n64"),
            "firmware_inventory": rd.firmware_inventory(),
            "identify_firmware": rd.identify_firmware(md5="0" * 32),
        }

    def _answers(self, rd):
        """Contract serializations plus the placements' sources — entry objects hold their handle, so raw equality cannot compare two handles' answers."""
        from atlas.contract import (
            catalogue_contract,
            firmware_contract,
            identification_contract,
            rom_placement_contract,
            savefile_placement_contract,
            savestate_placement_contract,
            systems_contract,
        )

        serializers = {
            "savefile_location": savefile_placement_contract,
            "savestate_location": savestate_placement_contract,
            "systems": systems_contract,
            "emulators_for": catalogue_contract,
            "emulators_for_content": catalogue_contract,
            "rom_location": rom_placement_contract,
            "firmware_for_core": firmware_contract,
            "firmware_for_system": firmware_contract,
            "firmware_inventory": firmware_contract,
            "identify_firmware": identification_contract,
        }
        return {
            question: (serializers[question](answer), answer.sources)
            for question, answer in self._questions(rd).items()
        }

    def test_an_xdg_override_changes_no_answer_at_all(self):
        # Not merely "no caveat": every answer, sources and all, is the one
        # the unrelocated machine gives — the override never reaches the app,
        # so nothing about the machine's behavior differs.
        assert self._answers(self._relocated()) == self._answers(self._rd())

    def test_an_xdg_unset_changes_no_answer_either(self):
        # unset-environment=XDG_CONFIG_HOME is applied and then overwritten by
        # the same pin (flatpak_run_apply_env_vars runs before
        # flatpak_context_apply_env_appid) — inert the same way.
        unset = "[Context]\nunset-environment=XDG_CONFIG_HOME;\n"
        assert self._answers(self._rd({self.OVERRIDE: unset})) == self._answers(self._rd())

    def test_the_unset_default_resolves_under_an_override(self):
        # ROMDirectory unset used to be the refusal branch: the default
        # derives from ES-DE's --home "${XDG_CONFIG_HOME}", which the pin
        # keeps exactly where atlas resolves it.
        placement = self._relocated({ESDE_SETTINGS: self.UNSET_SETTINGS}).rom_location("n64")
        assert placement.dir == f"{self.CONFIG_HOME}/ROMs/n64"
        assert placement.caveats == ()

    def test_roms_dir_resolves_the_default_under_an_override(self):
        assert self._relocated({ESDE_SETTINGS: self.UNSET_SETTINGS}).roms_dir() == f"{self.CONFIG_HOME}/ROMs"
        assert self._relocated().roms_dir() == "/mnt/sd/retrodeck/roms"

    def test_health_is_untouched(self):
        assert self._relocated().health().ok


class TestAHomeOverrideMovesOnlyTheCfgTildeBase:
    """The one consequence a Flatpak override still has: what a cfg ``~`` expands against.

    ``HOME`` does reach the app — the host value passes into the sandbox and
    an override lands on top of it with nothing reapplied after
    (flatpak-run.c:3055, :3352) — and the only file this handle reads that
    resolves anything against it is ``retroarch.cfg``: RetroArch substitutes
    ``getenv("HOME")`` for a leading ``~`` (file_path.c:1066-1101,
    :1457-1468 @ a79435a). Everything else is keyed off the pinned
    ``XDG_CONFIG_HOME`` (``all_vars.sh:4``, ``component_functions.sh:3``,
    ``component_launcher.sh:10``), ES-DE's own ``~`` expansion included. The
    override value is literal — flatpak expands no ``$`` — and a value that
    leaves the expansion non-absolute or sandbox-only earns exactly the
    statements those shapes always earned.
    """

    DEPLOY_ESDE = TestAFlatpakOverrideCannotMoveTheConfigHome.DEPLOY_ESDE
    ES_SYSTEMS = TestAFlatpakOverrideCannotMoveTheConfigHome.ES_SYSTEMS
    CORES = TestAFlatpakOverrideCannotMoveTheConfigHome.CORES
    CORE = TestAFlatpakOverrideCannotMoveTheConfigHome.CORE
    CONTENT = TestAFlatpakOverrideCannotMoveTheConfigHome.CONTENT
    USER_APP = f"{HOME}/.local/share/flatpak/overrides/net.retrodeck.retrodeck"
    USER_GLOBAL = f"{HOME}/.local/share/flatpak/overrides/global"
    SYSTEM_GLOBAL = "/var/lib/flatpak/overrides/global"
    PLATFORM_DEFAULT = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/retroarch/saves"
    TILDE_CFG = (
        'savefile_directory = "~/saves"\n'
        'system_directory = "/mnt/sd/retrodeck/bios"\n'
        'libretro_info_path = "/app/cores"\nlibretro_directory = "/app/cores"\n'
        'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
    )

    def _files(self, overrides=None):
        base = dict(TestAFlatpakOverrideCannotMoveTheConfigHome.FILES)
        base[RETRODECK_CFG] = self.TILDE_CFG
        base.update(overrides or {})
        return base

    def _savefile(self, overrides=None, dirs=None):
        machine = FixtureMachine(self._files(overrides), cores=self.CORES, dirs=dirs)
        return placed(
            atlas.RetroDeck(HOME, machine).savefile_location(
                content_path=self.CONTENT, core_so=self.CORE
            )
        )

    HOME_DIRS = ["/mnt/elsewhere/saves", f"{HOME}/saves"]

    def test_an_absolute_home_override_moves_the_expansion(self):
        placement = self._savefile(
            {self.USER_APP: "[Environment]\nHOME=/mnt/elsewhere\n"}, dirs=self.HOME_DIRS
        )
        assert placement.dir == "/mnt/elsewhere/saves"
        assert any("Flatpak overrides read live" in source for source in placement.sources)

    def test_without_an_override_the_tilde_expands_against_the_machine_home(self):
        # The discriminating direction of the test above.
        placement = self._savefile(dirs=self.HOME_DIRS)
        assert placement.dir == f"{HOME}/saves"
        assert not any("Flatpak overrides read live" in source for source in placement.sources)

    def test_the_last_applicable_file_wins_per_key(self):
        # flatpak's merge order: system-global → system-app → user-global →
        # user-app, later files overwriting per key (flatpak-dir.c:1518-1567).
        placement = self._savefile(
            {
                self.SYSTEM_GLOBAL: "[Environment]\nHOME=/mnt/sysglobal\n",
                self.USER_GLOBAL: "[Environment]\nHOME=/mnt/userglobal\n",
                self.USER_APP: "[Environment]\nHOME=/mnt/elsewhere\n",
            },
            dirs=["/mnt/sysglobal/saves", "/mnt/userglobal/saves", *self.HOME_DIRS],
        )
        assert placement.dir == "/mnt/elsewhere/saves"

    def test_an_unset_home_leaves_the_tilde_verbatim(self):
        # getenv("HOME") NULL: fill_pathname_home_dir leaves the buffer empty
        # and the substitution block is skipped — the value stays "~/saves",
        # a relative path the launch's working directory completes (#647 D1).
        placement = self._savefile(
            {self.USER_APP: "[Context]\nunset-environment=HOME;\n"}, dirs=self.HOME_DIRS
        )
        assert (placement.dir, placement.needs) == ("<cwd>/~/saves", (atlas.HOLE_CWD,))
        codes = [c.code for c in placement.caveats]
        assert atlas.CAVEAT_SAVE_DIR_LAUNCH_DEPENDENT in codes
        assert atlas.CAVEAT_INVALID_SAVE_DIRECTORY not in codes

    def test_an_empty_home_behaves_like_an_unset_one(self):
        # HOME= (the empty string) is set-but-empty; fill_pathname_home_dir
        # copies it and the substitution block is skipped just the same.
        placement = self._savefile(
            {self.USER_APP: "[Environment]\nHOME=\n"}, dirs=self.HOME_DIRS
        )
        assert (placement.dir, placement.needs) == ("<cwd>/~/saves", (atlas.HOLE_CWD,))

    def test_a_dollar_carrying_home_is_literal_and_hangs_off_the_working_directory(self):
        # flatpak expands no $VAR — the value is the literal string, the
        # expansion is not absolute, and the launch's working directory
        # completes it like any other relative folder (#647 D1).
        placement = self._savefile(
            {self.USER_APP: "[Environment]\nHOME=$HOME/elsewhere\n"}, dirs=self.HOME_DIRS
        )
        assert (placement.dir, placement.needs) == ("<cwd>/$HOME/elsewhere/saves", (atlas.HOLE_CWD,))
        codes = [c.code for c in placement.caveats]
        assert atlas.CAVEAT_SAVE_DIR_LAUNCH_DEPENDENT in codes
        assert atlas.CAVEAT_INVALID_SAVE_DIRECTORY not in codes

    def test_a_sandbox_only_home_earns_the_untranslated_statement(self):
        # /var/elsewhere exists only inside the sandbox; the expansion is
        # where the emulator writes, in the only namespace that names it, and
        # the caveat states that atlas cannot follow it there — the way that
        # shape is always stated.
        placement = self._savefile(
            {self.USER_APP: "[Environment]\nHOME=/var/elsewhere\n"}, dirs=self.HOME_DIRS
        )
        assert placement.dir == "/var/elsewhere/saves"
        assert atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED in [c.code for c in placement.caveats]

    def test_esdes_own_tilde_is_not_moved(self):
        # ES-DE expands against its --home "${XDG_CONFIG_HOME}" — pinned —
        # not against the sandbox's HOME, so the same override that moves the
        # cfg tilde moves nothing here.
        files = self._files({self.USER_APP: "[Environment]\nHOME=/mnt/elsewhere\n"})
        files[ESDE_SETTINGS] = '<string name="ROMDirectory" value="~/Emulation/roms" />'
        machine = FixtureMachine(files, cores=self.CORES, dirs=self.HOME_DIRS)
        placement = atlas.RetroDeck(HOME, machine).rom_location("n64")
        config_home = TestAFlatpakOverrideCannotMoveTheConfigHome.CONFIG_HOME
        assert placement.dir == f"{config_home}/Emulation/roms/n64"

    def test_a_system_file_does_not_speak_for_a_user_deployed_app(self):
        # The deploy search finds the user installation first
        # (flatpak-dir-utils.c:300-316), and system overrides load only for a
        # system deploy (flatpak-dir.c:3053-3059) — so the same file that
        # moves the expansion on a system deploy moves nothing here.
        user_deploy = self.DEPLOY_ESDE.replace(
            "/var/lib/flatpak/app", f"{HOME}/.local/share/flatpak/app"
        )
        files = {
            key: value for key, value in self._files().items() if key != self.DEPLOY_ESDE
        }
        files[user_deploy] = self.ES_SYSTEMS
        files[self.SYSTEM_GLOBAL] = "[Environment]\nHOME=/mnt/elsewhere\n"
        # Both installations carry the app — FILES leaves the core's .info in
        # the system tree — which is the machine this scoping is about: with no
        # system deploy at all the system files would fall away for the wrong
        # reason. The core itself is deployed in the user tree alone, because
        # that is the tree the running deploy's own "/app" reads come out of
        # (the fixture used to hold it in both while that was unsettled).
        cores = {
            so.replace("/var/lib/flatpak/app", f"{HOME}/.local/share/flatpak/app"): answer
            for so, answer in self.CORES.items()
        }
        machine = FixtureMachine(files, cores=cores, dirs=self.HOME_DIRS)
        placement = placed(
            atlas.RetroDeck(HOME, machine).savefile_location(
                content_path=self.CONTENT, core_so=self.CORE
            )
        )
        assert placement.dir == f"{HOME}/saves"

    def test_the_same_file_speaks_for_the_system_deployed_app(self):
        # The counterpart that keeps the scoping test honest.
        placement = self._savefile(
            {self.SYSTEM_GLOBAL: "[Environment]\nHOME=/mnt/elsewhere\n"}, dirs=self.HOME_DIRS
        )
        assert placement.dir == "/mnt/elsewhere/saves"


class TestTheBareFlatpaksOverridesAreReadTheSameWay:
    """Issue #101: the ``org.libretro.RetroArch`` overrides speak for the bare app and for EmuDeck's.

    The composition is the one RetroDECK's handle already reads its own files
    with — user files always, system files only for a system-deployed app —
    so these tests pin the *wiring*, not the merge machinery: which handle
    reads which app's files, and that a native install reads none at all.
    """

    TILDE_CFG = (
        'savefile_directory = "~/saves"\n'
        'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
    )
    USER_APP = f"{HOME}/.local/share/flatpak/overrides/org.libretro.RetroArch"
    SYSTEM_APP = "/var/lib/flatpak/overrides/org.libretro.RetroArch"
    SYSTEM_DEPLOY = "/var/lib/flatpak/app/org.libretro.RetroArch/current/active"
    USER_DEPLOY = f"{HOME}/.local/share/flatpak/app/org.libretro.RetroArch/current/active"
    HOME_DIRS = ["/mnt/elsewhere/saves", f"{HOME}/saves"]
    MOVED = "[Environment]\nHOME=/mnt/elsewhere\n"

    def _bare(self, files=None, dirs=()):
        machine = FixtureMachine(
            {STANDALONE_CFG: self.TILDE_CFG, **(files or {})}, dirs=[*self.HOME_DIRS, *dirs]
        )
        return placed(atlas.BareRetroArchFlatpak(HOME, machine).savefile_location())

    def test_a_user_override_moves_the_bare_flatpaks_tilde_base(self):
        placement = self._bare({self.USER_APP: self.MOVED})
        assert placement.dir == "/mnt/elsewhere/saves"
        assert any("Flatpak overrides read live" in source for source in placement.sources)

    def test_without_an_override_the_tilde_expands_against_the_machine_home(self):
        placement = self._bare()
        assert placement.dir == f"{HOME}/saves"
        assert not any("Flatpak overrides read live" in source for source in placement.sources)

    def test_a_system_override_needs_a_system_deploy_to_speak(self):
        # No deploy anywhere: only the always-loaded user files are read
        # (flatpak-dir.c:3053-3083), so the system file says nothing.
        placement = self._bare({self.SYSTEM_APP: self.MOVED})
        assert placement.dir == f"{HOME}/saves"

    def test_a_system_override_speaks_for_the_system_deployed_app(self):
        placement = self._bare({self.SYSTEM_APP: self.MOVED}, dirs=[self.SYSTEM_DEPLOY])
        assert placement.dir == "/mnt/elsewhere/saves"

    def test_a_user_deploy_silences_the_system_file(self):
        # Both installations carry the app; the user one runs (the #93
        # resolution), and flatpak loads system overrides only for an app the
        # system installation runs.
        placement = self._bare(
            {self.SYSTEM_APP: self.MOVED}, dirs=[self.SYSTEM_DEPLOY, self.USER_DEPLOY]
        )
        assert placement.dir == f"{HOME}/saves"

    def test_emudecks_retroarch_reads_the_same_apps_files(self):
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: 'savesPath="$HOME/Emulation/saves"\n',
                STANDALONE_CFG: self.TILDE_CFG,
                self.USER_APP: self.MOVED,
            },
            dirs=self.HOME_DIRS,
        )
        placement = placed(atlas.EmuDeck(HOME, machine).savefile_location())
        assert placement.dir == "/mnt/elsewhere/saves"
        assert any("Flatpak overrides read live" in source for source in placement.sources)

    def test_a_native_install_reads_no_override_files(self):
        # Nothing sandboxes a native RetroArch, so nothing can hand it another
        # HOME — the file is another app's business.
        machine = FixtureMachine(
            {
                f"{HOME}/.config/retroarch/retroarch.cfg": self.TILDE_CFG,
                self.USER_APP: self.MOVED,
                f"{HOME}/.local/share/flatpak/overrides/global": self.MOVED,
            },
            dirs=self.HOME_DIRS,
        )
        placement = placed(atlas.BareRetroArchNative(HOME, machine).savefile_location())
        assert placement.dir == f"{HOME}/saves"
        assert not any("Flatpak overrides read live" in source for source in placement.sources)


class TestTheRunningDeployIsTheOneFlatpakWouldStart:
    """Both installations can carry the same app; the reads come from the one that runs.

    Flatpak resolves the deploy by searching the installations with the user
    one inserted at the front of the list and stopping at the first that has
    the app (``flatpak_find_deploy_for_ref``, flatpak-dir-utils.c:300-316 @
    1.16.6, the loop at :278-285). So on a machine deploying RetroDECK both
    ways, every ``/app/...`` a cfg or a handle names is a file in the *user*
    tree, and the system tree's copy of it is one nothing here opens — the
    same resolution that decides whose overrides files speak for the app.
    """

    SYSTEM_DEPLOY = "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files"
    USER_DEPLOY = f"{HOME}/.local/share/flatpak/app/net.retrodeck.retrodeck/current/active/files"
    ESDE_SUFFIX = "retrodeck/components/es-de/share/es-de/resources/systems/linux/es_systems.xml"
    CFG = (
        'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n'
        'sort_savefiles_by_content_enable = "false"\nsort_savefiles_enable = "false"\n'
    )
    CONTENT = "/mnt/sd/retrodeck/roms/n64/Game.z64"
    CORE = "mupen64plus_next_libretro.so"
    OTHER_CORE = "mgba_libretro.so"

    def _catalogue(self, system):
        return (
            f'<?xml version="1.0"?>\n<systemList>\n  <system><name>{system}</name>\n'
            f"    <path>%ROMPATH%/{system}</path>\n    <extension>.z64 .Z64</extension>\n"
            '    <command label="Libretro">retroarch -L '
            f"/app/cores/{self.CORE} %ROM%</command>\n  </system>\n</systemList>\n"
        )

    def _rd(self, files=None, cores=None):
        base = {
            RETRODECK_JSON: RD_JSON,
            RETRODECK_CFG: self.CFG,
            "/mnt/sd/retrodeck/saves/.keep": "",
            self.CONTENT: "",
        }
        base.update(files or {})
        return _retrodeck(base, cores=cores)

    def _cores(self, *deploys):
        return {f"{deploy}/cores/{self.CORE}": {"library_name": "Mupen64Plus-Next"} for deploy in deploys}

    def test_the_user_deploys_catalogue_is_the_one_read(self):
        # Both trees ship an es_systems.xml and they declare different
        # systems, so the answer names which tree was read.
        rd = self._rd(
            {
                f"{self.SYSTEM_DEPLOY}/{self.ESDE_SUFFIX}": self._catalogue("psx"),
                f"{self.USER_DEPLOY}/{self.ESDE_SUFFIX}": self._catalogue("n64"),
            }
        )
        assert rd.systems().systems == (("esde", "n64"),)

    def test_a_system_only_deploy_is_still_the_one_read(self):
        # The direction that keeps the rule falsifiable: with no user deploy
        # the search reaches the system installation, and that tree answers.
        rd = self._rd({f"{self.SYSTEM_DEPLOY}/{self.ESDE_SUFFIX}": self._catalogue("psx")})
        assert rd.systems().systems == (("esde", "psx"),)

    def test_the_running_deploy_does_not_borrow_the_other_trees_core(self):
        # The cfg names "/app/cores"; the user deploy runs, so its cores
        # directory is the one that decides. It holds another core — absence
        # established — and the system tree's copy of the asked-for one is not
        # what a run of this app would load.
        rd = self._rd(
            {f"{self.USER_DEPLOY}/{self.ESDE_SUFFIX}": self._catalogue("n64")},
            cores={
                **self._cores(self.SYSTEM_DEPLOY),
                f"{self.USER_DEPLOY}/cores/{self.OTHER_CORE}": {"library_name": "mGBA"},
            },
        )
        outcome = rd.savefile_location(content_path=self.CONTENT, core_so=self.CORE)
        assert isinstance(outcome, atlas.Unresolved)
        assert outcome.code == atlas.UNRESOLVED_CORE_NOT_INSTALLED

    def test_the_same_machine_resolves_when_the_running_deploy_carries_the_core(self):
        # The counterpart: only the tree the core sits in differs, and the
        # placement comes back.
        rd = self._rd(
            {f"{self.USER_DEPLOY}/{self.ESDE_SUFFIX}": self._catalogue("n64")},
            cores=self._cores(self.USER_DEPLOY),
        )
        placement = placed(rd.savefile_location(content_path=self.CONTENT, core_so=self.CORE))
        assert placement.dir == "/mnt/sd/retrodeck/saves"

    def test_a_system_only_deploy_resolves_its_own_core(self):
        # And the system tree keeps answering where it is the only deploy —
        # the machine every other fixture describes.
        rd = self._rd(
            {f"{self.SYSTEM_DEPLOY}/{self.ESDE_SUFFIX}": self._catalogue("n64")},
            cores=self._cores(self.SYSTEM_DEPLOY),
        )
        placement = placed(rd.savefile_location(content_path=self.CONTENT, core_so=self.CORE))
        assert placement.dir == "/mnt/sd/retrodeck/saves"


class TestTheOverridesFileReadsTheWayGKeyFileDoes:
    """The parser's value semantics are g_key_file_get_string's, because flatpak's are."""

    def _env(self, text):
        from atlas.installations import (
            _environment_overrides,  # pyright: ignore[reportPrivateUsage] - the parser is the unit under test
        )

        return _environment_overrides(text)

    def test_escapes_decode(self):
        env = self._env("[Environment]\nHOME=/with\\sspace\\ttab\\\\slash\n")
        assert env == {"HOME": "/with space\ttab\\slash"}

    def test_an_invalid_escape_is_an_unset(self):
        # flatpak reads the value with a NULL GError and hands NULL on, and a
        # NULL value unsets (flatpak-context.c:1944-1946, flatpak-run.c:752-755).
        assert self._env("[Environment]\nHOME=/bad\\qescape\n") == {"HOME": None}

    def test_a_trailing_backslash_is_an_unset_too(self):
        assert self._env("[Environment]\nHOME=/bad\\\n") == {"HOME": None}

    def test_unset_environment_beats_the_environment_group_in_one_file(self):
        env = self._env("[Environment]\nHOME=/kept\n\n[Context]\nunset-environment=HOME;\n")
        assert env == {"HOME": None}

    def test_the_unset_list_splits_on_semicolons_and_drops_the_trailing_one(self):
        env = self._env("[Context]\nunset-environment=HOME;XDG_DATA_HOME;\n")
        assert env == {"HOME": None, "XDG_DATA_HOME": None}

    def test_group_names_match_exactly(self):
        # GKeyFile does not trim inside the brackets: "[ Environment ]" names
        # a different group, and flatpak reads nothing out of it.
        assert self._env("[ Environment ]\nHOME=/elsewhere\n") == {}

    def test_value_leading_whitespace_is_skipped_and_trailing_kept(self):
        assert self._env("[Environment]\nHOME=  /padded  \n") == {"HOME": "/padded  "}


class TestFirmwareResolvesTheSystemDirectoryLikeTheCardRoute:
    """Item 14's rule, on the other route: absent resolves, cleared refuses.

    The firmware route used to refuse both spellings with one code, so a
    machine whose config simply never names ``system_directory`` — the ordinary
    case for a stock RetroArch — was told there was no root to check against,
    while the card route had already resolved that same machine to RetroArch's
    own default.
    """

    CFG = f"{HOME}/.config/retroarch/retroarch.cfg"
    CONFIG_TREE = f"{HOME}/.config/retroarch"
    CORES = f"{HOME}/.config/retroarch/cores"
    INFO = 'display_name = "mGBA"\nsystemname = "GBA"\n'
    DIRS = 'libretro_info_path = "~/.config/retroarch/cores"\n'

    def _inventory(self, cfg: str, **kwargs):
        machine = FixtureMachine(
            {
                self.CFG: cfg,
                f"{self.CORES}/mgba_libretro.info": self.INFO,
                **kwargs.pop("files", {}),
            },
            **kwargs,
        )
        return atlas.BareRetroArchNative(HOME, machine).firmware_inventory()

    def test_an_absent_key_resolves_to_the_platform_default(self):
        answer = self._inventory(self.DIRS, dirs=[f"{self.CONFIG_TREE}/system"])
        assert answer.root == f"{self.CONFIG_TREE}/system"

    def test_an_absent_key_refuses_nothing(self):
        answer = self._inventory(self.DIRS, dirs=[f"{self.CONFIG_TREE}/system"])
        assert atlas.CAVEAT_SYSTEM_DIRECTORY_CLEARED not in [c.code for c in answer.caveats]

    def test_a_resolved_default_that_is_not_there_is_stated_like_any_root(self):
        # Resolving is not asserting: the default directory may not exist, and
        # that is the same fact a configured missing root states.
        answer = self._inventory(self.DIRS)
        assert atlas.CAVEAT_FIRMWARE_ROOT_MISSING in [c.code for c in answer.caveats]

    def test_a_cleared_key_refuses_with_its_own_code(self):
        answer = self._inventory(f'system_directory = ""\n{self.DIRS}')
        assert answer.root is None
        assert atlas.CAVEAT_SYSTEM_DIRECTORY_CLEARED in [c.code for c in answer.caveats]

    def test_the_cleared_refusal_carries_the_value(self):
        answer = self._inventory(f'system_directory = "default"\n{self.DIRS}')
        cleared = next(c for c in answer.caveats if c.code == atlas.CAVEAT_SYSTEM_DIRECTORY_CLEARED)
        assert cleared.data == {"value": "default"}

    def test_a_configured_key_is_unchanged(self):
        answer = self._inventory(
            f'system_directory = "/bios"\n{self.DIRS}', dirs=["/bios"]
        )
        assert answer.root == "/bios"
        assert atlas.CAVEAT_SYSTEM_DIRECTORY_CLEARED not in [c.code for c in answer.caveats]

    def test_both_routes_resolve_an_absent_key_to_the_same_directory(self):
        # The point of sharing the helper: one directory, two routes.
        #
        # Every extra line of this fixture is load-bearing, and none of it is
        # scenery to be tidied away. The card route reaches the system directory
        # only when a card applies, and since #81 a card applies only to a core
        # that answered — so the core has to be deployed, it has to register the
        # option that confirms its generation, and `libretro_directory` has to
        # name the directory it sits in, or nothing resolves the .so at all.
        # Take any of the three away and the query lands on the standard save
        # root instead. The fixture used to declare no cores whatsoever, which
        # was green only because an unread core still got its card.
        machine = FixtureMachine(
            {
                self.CFG: f'libretro_directory = "{self.CORES}"\n{self.DIRS}',
                f"{self.CORES}/mgba_libretro.info": self.INFO,
            },
            dirs=[f"{self.CONFIG_TREE}/system"],
            cores={
                f"{self.CORES}/flycast_libretro.so": {
                    "library_name": "Flycast",
                    "options": {
                        "reicast_per_content_vmus": {
                            "default": "disabled",
                            "values": ["disabled", "VMU A1", "All VMUs"],
                        }
                    },
                }
            },
        )
        handle = atlas.BareRetroArchNative(HOME, machine)
        placement = placed(handle.savefile_location(core_so="flycast_libretro.so"))
        assert handle.firmware_inventory().root == f"{self.CONFIG_TREE}/system"
        assert placement.dir.startswith(f"{self.CONFIG_TREE}/system")

    def test_a_dropped_line_is_stated_beside_the_resolved_default(self):
        # The silence this split would otherwise create: the key ends up absent
        # because RetroArch refused the line, so the answer resolves — and says
        # which line set nothing, or the configured path vanishes without trace.
        answer = self._inventory(
            f'system_directory "/bios"\n{self.DIRS}', dirs=[f"{self.CONFIG_TREE}/system"]
        )
        assert answer.root == f"{self.CONFIG_TREE}/system"
        dropped = next(c for c in answer.caveats if c.code == atlas.CAVEAT_CFG_LINE_DROPPED)
        assert dropped.data == {"key": "system_directory", "line": 'system_directory "/bios"'}

    def test_a_dropped_line_for_another_key_is_not_this_routes_business(self):
        # Only the key this route resolves is stated here; the save-layout keys
        # are the card route's to report, and stating them twice would double
        # every dropped line on a machine that asks both questions.
        answer = self._inventory(
            f'savefile_directory "/saves"\n{self.DIRS}', dirs=[f"{self.CONFIG_TREE}/system"]
        )
        assert atlas.CAVEAT_CFG_LINE_DROPPED not in [c.code for c in answer.caveats]


class TestSimpleIniKeyMatching:
    """The mirror of SimpleIni's comparator is the unit under test (#225)."""

    def test_a_section_spelled_in_another_case_still_matches(self):
        from atlas.installations import (
            _simpleini_value,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )

        assert _simpleini_value({("folders", "savestates"): "/x"}, "Folders", "Savestates") == (
            "/x",
            "savestates",
        )

    def test_duplicate_case_spellings_collapse_with_the_last_occurrence_winning(self):
        # AddEntry assigns into the found (case-equal) key, so the last line in
        # file order speaks (SimpleIni.h:2042-2150 at PCSX2 v2.6.3).
        from atlas.installations import (
            _simpleini_value,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )

        values = {("Folders", "Savestates"): "/a", ("Folders", "SaveStates"): "/b"}
        assert _simpleini_value(values, "Folders", "Savestates") == ("/b", "SaveStates")

    def test_a_present_but_empty_value_is_not_an_absent_key(self):
        from atlas.installations import (
            _simpleini_value,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )

        assert _simpleini_value({("Folders", "Savestates"): ""}, "Folders", "Savestates") == (
            "",
            "Savestates",
        )
        assert _simpleini_value({}, "Folders", "Savestates") == (None, "Savestates")

    def test_the_folding_is_ascii_only_never_pythons(self):
        # SI_GenericNoCase lowers A-Z and nothing else (SimpleIni.h:2916-2931).
        # str.lower() and str.casefold() both fold 'İ' to 'i̇' and casefold
        # folds 'ß' to 'ss' — a mirror built on either would match keys the
        # emulator keeps apart.
        from atlas.installations import (
            _simpleini_value,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )
        from atlas.qt_ini import ascii_locase

        assert ascii_locase("SaveStates") == "savestates"
        assert ascii_locase("İß") == "İß"
        assert _simpleini_value({("S", "İd"): "/x"}, "S", "i̇d") == (None, "i̇d")
        assert _simpleini_value({("S", "Straße"): "/x"}, "S", "STRASSE") == (None, "STRASSE")


class TestDolphinIniParse:
    """Dolphin.ini parsed flat, spellings kept — matching is the lookup's job (#295).

    The emulator's own chain: sections found case-insensitively with
    case-variant headers merged (IniFile.cpp:130-146, :289 at dolphin 2603a),
    keys in a CaseInsensitiveLess map where a duplicate's last value wins
    (IniFile.h:64, insert_or_assign IniFile.cpp:47-49), and the config layer
    keyed by strcasecmp on section and key (ConfigInfo.cpp:18-29).
    """

    def test_the_parse_keeps_the_files_own_spellings(self):
        from atlas.installations import (
            _parse_sectioned_ini,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )

        assert _parse_sectioned_ini("[core]\nslota = 8\n") == {("core", "slota"): "8"}

    def test_an_exact_duplicate_collapses_to_the_last_value_at_parse(self):
        from atlas.installations import (
            _parse_sectioned_ini,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )

        text = "[Core]\nSlotA = 8\nSlotA = 1\n"
        assert _parse_sectioned_ini(text) == {("Core", "SlotA"): "1"}

    def test_a_case_variant_duplicate_stays_and_the_lookup_takes_the_last(self):
        from atlas.installations import (
            _parse_sectioned_ini,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
            _simpleini_value,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )

        parsed = _parse_sectioned_ini("[Core]\nSlotA = 8\n[core]\nslota = 1\n")
        assert _simpleini_value(parsed, "Core", "SlotA") == ("1", "slota")

    def test_a_quoted_value_is_stored_without_its_quotes(self):
        from atlas.installations import (
            _parse_sectioned_ini,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )

        parsed = _parse_sectioned_ini('[Core]\nMemcardAPath = "/mnt/cards/a.raw"\nSlotA = " 9"\n')
        assert parsed == {("Core", "MemcardAPath"): "/mnt/cards/a.raw", ("Core", "SlotA"): " 9"}


# StripQuotes (StringUtil.cpp:219-225 at dolphin 2603a): one pair, both ends
# or neither, and nothing inside the pair is touched.
_DOLPHIN_QUOTE_CASES = (
    ('"/a"', "/a"),
    ('""', ""),
    ('"', ""),
    ('" a "', " a "),
    ('""a""', '"a"'),
    ('"a', '"a'),
    ('a"', 'a"'),
    ("'a'", "'a'"),
    ("a", "a"),
    ("", ""),
)

# TryParse<int> over strtoll in base 0 (StringUtil.h:63-100 at dolphin 2603a),
# with the binary prefix of the C23 strtoll the deployed builds import.
_DOLPHIN_INT_CASES = (
    ("9", 9),
    ("0x9", 9),
    ("0X9", 9),
    ("0xa", 10),
    ("0XA", 10),
    ("011", 9),
    ("0b1001", 9),
    ("0B1001", 9),
    ("0", 0),
    ("00", 0),
    ("", 0),
    ("+9", 9),
    ("-1", -1),
    ("-0x9", -9),
    (" 9", 9),
    ("\t9", 9),
    ("\v9", 9),
    ("2147483647", 2147483647),
    ("-2147483648", -2147483648),
    ("0x7fffffff", 2147483647),
    ("abc", None),
    ("9 ", None),
    ("08", None),
    ("0x", None),
    ("0xg", None),
    ("0b", None),
    ("0b2", None),
    ("+", None),
    ("-", None),
    ("- 9", None),
    (" ", None),
    ("1_0", None),
    ("٩", None),
    ("2147483648", None),
    ("-2147483649", None),
    ("0x80000000", None),
    ("4294967305", None),
    ("99999999999999999999", None),
    # Longer than CPython's int-string limit, which refuses to convert it.
    ("9" * 4301, None),
)


class TestDolphinReadsAValueTheWayItsParseDoes:
    """Quotes the way ``StripQuotes`` strips them, numbers the way ``TryParse`` reads them (#540)."""

    @pytest.mark.parametrize(("value", "stripped"), _DOLPHIN_QUOTE_CASES)
    def test_one_pair_of_surrounding_quotes_is_stripped(self, value, stripped):
        from atlas.installations import (
            _dolphin_strip_quotes,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )

        assert _dolphin_strip_quotes(value) == stripped

    @pytest.mark.parametrize(("raw", "parsed"), _DOLPHIN_INT_CASES)
    def test_a_slot_value_parses_the_way_tryparse_parses_it(self, raw, parsed):
        from atlas.installations import (
            _dolphin_try_parse_int,  # pyright: ignore[reportPrivateUsage] - the mirror is the unit under test
        )

        assert _dolphin_try_parse_int(raw) == parsed

    def test_the_cases_agree_with_the_c23_strtoll_itself(self):
        # The table above is a claim about glibc; this asks glibc. The whole
        # TryParse is spelled out over the real function — whole string,
        # ERANGE, then the int limits — and every case must agree. Skipped
        # where the C library has no C23 strtoll to ask.
        import ctypes
        import ctypes.util

        libc_name = ctypes.util.find_library("c")
        if libc_name is None:
            pytest.skip("no C library to ask")
        libc = ctypes.CDLL(libc_name, use_errno=True)
        strtoll = getattr(libc, "__isoc23_strtoll", None)
        if strtoll is None:
            pytest.skip("this C library has no __isoc23_strtoll")
        strtoll.restype = ctypes.c_longlong
        strtoll.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_char_p), ctypes.c_int]

        def try_parse(raw: str) -> int | None:
            buffer = ctypes.create_string_buffer(raw.encode("utf-8"))
            end = ctypes.c_char_p()
            ctypes.set_errno(0)
            value = strtoll(buffer, ctypes.byref(end), 0)
            errno = ctypes.get_errno()
            consumed = ctypes.cast(end, ctypes.c_void_p).value
            if consumed != ctypes.addressof(buffer) + len(raw.encode("utf-8")):
                return None
            if errno == 34:  # ERANGE
                return None
            return value if -(2**31) <= value <= 2**31 - 1 else None

        assert [(raw, try_parse(raw)) for raw, _ in _DOLPHIN_INT_CASES] == list(_DOLPHIN_INT_CASES)


class TestPcsx2EmptyFolderKeys:
    """A present-but-empty [Folders] line moves the directory to the DataRoot.

    GetStringValue falls to the compiled default only when the lookup fails
    (SettingsInterface.h:83-89 at v2.6.3); the empty value survives, and
    Path::Combine(DataRoot, "") is the DataRoot itself (FileSystem.cpp:847-862)
    — one fact, pinned once per question that reads a [Folders] directory.
    """

    DATA_ROOT = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/PCSX2"
    BASE = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n',
        DOLPHIN_ESDE: TRIO_ESDE,
    }

    def _entry(self, ini):
        rd = _retrodeck(
            {**self.BASE, PCSX2_INI_PATH: ini}, dirs=["/mnt/sd/retrodeck/saves"]
        )
        return rd.emulators_for("ps2").entries[0]

    def test_an_empty_savestates_line_lands_the_states_on_the_dataroot(self):
        p = self._entry("[Folders]\nSaveStates =\n").savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == self.DATA_ROOT

    def test_an_absent_savestates_key_keeps_the_compiled_default(self):
        p = self._entry("[Folders]\nMemoryCards = /mnt/sd/cards\n").savestate_location()
        assert isinstance(p, atlas.SavestatePlacement)
        assert p.dir == f"{self.DATA_ROOT}/sstates"

    def test_an_empty_memorycards_line_lands_the_cards_on_the_dataroot(self):
        p = self._entry(
            "[Folders]\nMemoryCards =\n[MemoryCards]\nSlot1_Enable = true\nSlot2_Enable = false\n"
        ).savefile_location()
        assert not isinstance(p, atlas.Unresolved)
        assert p.file_set.groups[0].dir == self.DATA_ROOT
        assert p.granularity is not None
        reading = next(r for r in p.granularity.readings if r.key == "MemoryCards")
        # The reading's value is the empty string the file carries — not the
        # None of an absent key.
        assert reading.value == ""

    def test_an_empty_textures_line_roots_the_packs_on_the_dataroot(self):
        answer = self._entry("[Folders]\nTextures =\n").texture_pack_location()
        assert not isinstance(answer, atlas.Unresolved)
        assert answer.dir == f"{self.DATA_ROOT}/<save_id>/replacements"

    def test_an_empty_gamesettings_line_globs_the_dataroot_for_the_layer(self):
        # The fourth [Folders] reader: the per-game settings layer's directory
        # is read through the same LoadPathFromSettings (Pcsx2Config.cpp:2290),
        # so an empty line puts the layer at the DataRoot — the caveat's
        # contractual dir must say so, not the compiled gamesettings.
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: (
                    "[Folders]\nGameSettings =\n"
                    "[EmuCore/GS]\nLoadTextureReplacements = false\n"
                ),
                f"{self.DATA_ROOT}/Game.ini": "",
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        answer = rd.emulators_for("ps2").entries[0].texture_pack_location()
        assert not isinstance(answer, atlas.Unresolved)
        stated = next(
            c for c in answer.caveats if c.code == atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT
        )
        assert stated.data["dir"] == self.DATA_ROOT
        assert stated.data["count"] == "1"


class TestPcsx2PerGameLayerPrecision:
    """What PCSX2's per-game layer moves — and, key by key, what it cannot (#303).

    The layer sits over every key ``Pcsx2Config::LoadSave`` reads
    (VMManager.cpp:932-997 at v2.6.3), and over none of the ``[Folders]`` keys:
    ``EmuFolders::LoadConfig`` is their only reader and is handed the base layer
    at both of its call sites (Pcsx2Config.cpp:2280-2316; VMManager.cpp:552,
    :835). So the memory-card *file name* moves per game and the memory-card
    *directory* cannot, and an answer that said only "overrides may be present"
    would invite a caller to distrust a directory nothing can touch.
    """

    DATA_ROOT = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/PCSX2"
    BASE = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n',
        DOLPHIN_ESDE: TRIO_ESDE,
    }
    INI = (
        "[Folders]\nMemoryCards = /mnt/sd/memcards\n"
        "[MemoryCards]\nSlot1_Enable = true\nSlot1_Filename = Mcd001.ps2\n"
        "Slot2_Enable = false\n"
    )

    def _save(self, files=None, dirs=(), **kwargs):
        rd = _retrodeck(
            {**self.BASE, PCSX2_INI_PATH: self.INI, **(files or {})},
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/memcards", *dirs],
            **kwargs,
        )
        return rd.emulators_for("ps2").entries[0].savefile_location()

    def _stated(self, placement, code):
        assert not isinstance(placement, atlas.Unresolved)
        return [c for c in placement.caveats if c.code == code]

    # ---- the counted half -------------------------------------------------

    def test_a_per_game_file_is_counted_beside_the_card_answer(self):
        layer = f"{self.DATA_ROOT}/gamesettings"
        p = self._save(
            files={f"{layer}/SLES-12345_A1B2C3D4.ini": "[MemoryCards]\nSlot1_Filename = own.ps2\n"},
            dirs=[layer],
        )
        assert self._stated(p, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT)[0].data["count"] == "1"

    def test_the_counted_statement_names_the_directory_it_listed(self):
        layer = f"{self.DATA_ROOT}/gamesettings"
        p = self._save(
            files={f"{layer}/SLES-12345_A1B2C3D4.ini": "[MemoryCards]\nSlot1_Filename = own.ps2\n"},
            dirs=[layer],
        )
        assert self._stated(p, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT)[0].data["dir"] == layer

    def test_the_answers_own_directory_is_not_moved_by_the_statement(self):
        # The whole point: the caveat qualifies the file names, never `dir`.
        layer = f"{self.DATA_ROOT}/gamesettings"
        p = self._save(
            files={f"{layer}/SLES-12345_A1B2C3D4.ini": "[MemoryCards]\nSlot1_Filename = own.ps2\n"},
            dirs=[layer],
        )
        assert not isinstance(p, atlas.Unresolved)
        assert p.dir == "/mnt/sd/memcards"

    # ---- which keys it names ---------------------------------------------

    def test_the_statement_names_every_slot_key_the_answer_reads(self):
        # All sixteen memory-card keys, including the six multitap pairs: a
        # per-game file can turn on a slot this machine keeps off, so naming
        # only the console ports would understate the layer's reach. The two
        # [Pad] keys close the list as of #315 — the slot listing depends on
        # them too, and they come through the same layered read
        # (Pcsx2Config::LoadSave is LoadSaveCore AND Pad.LoadSave, :2028-2033),
        # so a per-game file can turn a whole multitap on or off as well.
        layer = f"{self.DATA_ROOT}/gamesettings"
        p = self._save(
            files={f"{layer}/SLES-12345_A1B2C3D4.ini": "[MemoryCards]\nSlot1_Filename = own.ps2\n"},
            dirs=[layer],
        )
        stated = self._stated(p, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT)[0]
        assert list(stated.data["key"]) == [
            "[MemoryCards] Slot1_Enable",
            "[MemoryCards] Slot1_Filename",
            "[MemoryCards] Slot2_Enable",
            "[MemoryCards] Slot2_Filename",
            "[MemoryCards] Multitap1_Slot2_Enable",
            "[MemoryCards] Multitap1_Slot2_Filename",
            "[MemoryCards] Multitap1_Slot3_Enable",
            "[MemoryCards] Multitap1_Slot3_Filename",
            "[MemoryCards] Multitap1_Slot4_Enable",
            "[MemoryCards] Multitap1_Slot4_Filename",
            "[MemoryCards] Multitap2_Slot2_Enable",
            "[MemoryCards] Multitap2_Slot2_Filename",
            "[MemoryCards] Multitap2_Slot3_Enable",
            "[MemoryCards] Multitap2_Slot3_Filename",
            "[MemoryCards] Multitap2_Slot4_Enable",
            "[MemoryCards] Multitap2_Slot4_Filename",
            "[Pad] MultitapPort1",
            "[Pad] MultitapPort2",
        ]

    def test_every_named_save_key_carries_its_section(self):
        # The section is the discriminator this round turns on: [MemoryCards]
        # and [Pad] are read through the layered interface, [Folders] is not —
        # so every key here carries the section that says which side it is on,
        # and the two sections are exactly the two the answer reads.
        layer = f"{self.DATA_ROOT}/gamesettings"
        p = self._save(
            files={f"{layer}/SLES-12345_A1B2C3D4.ini": "[MemoryCards]\nSlot1_Filename = own.ps2\n"},
            dirs=[layer],
        )
        stated = self._stated(p, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT)[0]
        keys = list(stated.data["key"])
        assert all(k.startswith(("[MemoryCards] ", "[Pad] ")) for k in keys)
        assert not any(k.startswith("[Folders] ") for k in keys)

    def test_the_texture_key_is_the_section_the_card_states(self):
        # Derived from the card rather than written twice, so a card that
        # renamed the switch cannot leave this statement describing the old one.
        from atlas.textures import lookup_standalone_texture_card

        layer = f"{self.DATA_ROOT}/gamesettings"
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: self.INI,
                f"{layer}/SLES-12345_A1B2C3D4.ini": "[EmuCore/GS]\nLoadTextureReplacements = true\n",
            },
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/memcards", layer],
        )
        answer = rd.emulators_for("ps2").entries[0].texture_pack_location()
        card = lookup_standalone_texture_card("PCSX2")
        assert card is not None
        assert card.switch is not None
        assert self._stated(answer, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT)[0].data["key"] == (
            f"[{card.switch.section}] {card.switch.key}",
        )

    # ---- what the statement says the layer cannot do ----------------------

    def test_the_save_statement_says_the_memory_card_directory_cannot_move(self):
        layer = f"{self.DATA_ROOT}/gamesettings"
        p = self._save(
            files={f"{layer}/SLES-12345_A1B2C3D4.ini": "[MemoryCards]\nSlot1_Filename = own.ps2\n"},
            dirs=[layer],
        )
        stated = self._stated(p, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT)[0]
        assert "It cannot move the directory those names are read in" in stated.message

    def test_the_save_statement_says_an_absolute_name_does_not_escape(self):
        # Path::Combine appends one separator and PathAppendString then swallows
        # the leading separator of what follows (FileSystem.cpp:98-139, :847-862).
        layer = f"{self.DATA_ROOT}/gamesettings"
        p = self._save(
            files={f"{layer}/SLES-12345_A1B2C3D4.ini": "[MemoryCards]\nSlot1_Filename = own.ps2\n"},
            dirs=[layer],
        )
        stated = self._stated(p, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT)[0]
        assert "even an absolute name lands below that directory" in stated.message

    def test_the_texture_statement_says_the_texture_directory_cannot_move(self):
        layer = f"{self.DATA_ROOT}/gamesettings"
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: self.INI,
                f"{layer}/SLES-12345_A1B2C3D4.ini": "[EmuCore/GS]\nLoadTextureReplacements = true\n",
            },
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/memcards", layer],
        )
        answer = rd.emulators_for("ps2").entries[0].texture_pack_location()
        stated = self._stated(answer, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT)[0]
        assert "[Folders] Textures is a folder setting" in stated.message

    # ---- the three states a listing can be in -----------------------------

    def test_no_per_game_file_leaves_the_card_answer_silent(self):
        # Silence means this answer holds for every game, and that is the
        # shipped state on both real arrangements.
        p = self._save(dirs=[f"{self.DATA_ROOT}/gamesettings"])
        assert self._stated(p, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT) == []

    def test_an_absent_layer_directory_is_not_an_unread_one(self):
        p = self._save()
        assert self._stated(p, atlas.CAVEAT_PER_GAME_LAYER_UNREAD) == []

    def test_a_directory_that_cannot_be_listed_says_the_check_did_not_happen(self):
        layer = f"{self.DATA_ROOT}/gamesettings"
        p = self._save(dirs=[layer], unlistable=[layer])
        assert self._stated(p, atlas.CAVEAT_PER_GAME_LAYER_UNREAD)[0].data["dir"] == layer

    def test_a_failed_listing_never_asserts_that_per_game_files_exist(self):
        # The two codes are different instructions to a client: retry the
        # listing, versus this answer holds for every game.
        layer = f"{self.DATA_ROOT}/gamesettings"
        p = self._save(dirs=[layer], unlistable=[layer])
        assert self._stated(p, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT) == []

    def test_a_sandbox_only_layer_directory_states_the_sandbox_spelling(self):
        p = self._save(
            files={
                PCSX2_INI_PATH: (
                    "[Folders]\nMemoryCards = /mnt/sd/memcards\nGameSettings = /var/lib/layer\n"
                    "[MemoryCards]\nSlot1_Enable = true\nSlot1_Filename = Mcd001.ps2\n"
                    "Slot2_Enable = false\n"
                )
            }
        )
        assert self._stated(p, atlas.CAVEAT_PER_GAME_LAYER_UNREAD)[0].data["dir"] == "/var/lib/layer"

    def test_a_sandbox_only_layer_directory_says_why_it_went_unread(self):
        p = self._save(
            files={
                PCSX2_INI_PATH: (
                    "[Folders]\nMemoryCards = /mnt/sd/memcards\nGameSettings = /var/lib/layer\n"
                    "[MemoryCards]\nSlot1_Enable = true\nSlot1_Filename = Mcd001.ps2\n"
                    "Slot2_Enable = false\n"
                )
            }
        )
        assert self._stated(p, atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED) != []

    # ---- the answers the layer cannot reach, which stay silent ------------

    def test_the_savestate_answer_says_nothing_about_a_per_game_layer(self):
        # [Folders] Savestates is base-layer only, and the file name is
        # composed from serial and CRC with no setting in it
        # (GetSaveStateFileName, VMManager.cpp:1790-1806).
        layer = f"{self.DATA_ROOT}/gamesettings"
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: self.INI,
                f"{layer}/SLES-12345_A1B2C3D4.ini": "[Folders]\nSavestates = /mnt/sd/elsewhere\n",
            },
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/memcards", layer],
        )
        answer = rd.emulators_for("ps2").entries[0].savestate_location()
        assert self._stated(answer, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT) == []

    def test_the_mod_answer_says_nothing_about_a_per_game_layer(self):
        # [Folders] Patches is base-layer only, and the switch this answer
        # would have to qualify is one it never states (enabled is None).
        layer = f"{self.DATA_ROOT}/gamesettings"
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: self.INI,
                f"{layer}/SLES-12345_A1B2C3D4.ini": "[EmuCore]\nEnablePatches = false\n",
            },
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/memcards", layer],
        )
        answer = rd.emulators_for("ps2").entries[0].mod_location()
        assert self._stated(answer, atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT) == []

    def test_the_firmware_answer_says_nothing_about_a_per_game_layer(self):
        # A tripwire, and honest about being one. [Filenames] BIOS IS a layered
        # key; what keeps this answer silent is that its only consumer runs
        # before the layer exists — LoadBIOS at VMManager.cpp:1398, before
        # UpdateDiscDetails(true) at :1427 installs the layer at :1108. This
        # test cannot prove that ordering; only the pin can, and the reason is
        # recorded at the route (atlas/firmware.py, `_pcsx2_standalone_core`).
        # What it does do is fail loudly if a later round wires the statement in
        # here, so that round has to re-read the ordering first.
        layer = f"{self.DATA_ROOT}/gamesettings"
        rd = _retrodeck(
            {
                **self.BASE,
                PCSX2_INI_PATH: self.INI,
                f"{layer}/SLES-12345_A1B2C3D4.ini": "[Filenames]\nBIOS = other.bin\n",
            },
            dirs=["/mnt/sd/retrodeck/saves", "/mnt/sd/memcards", layer],
        )
        answer = rd.firmware_for_system("ps2")
        codes = [c.code for core in answer.cores for c in core.caveats] + [
            c.code for c in answer.caveats
        ]
        assert atlas.CAVEAT_PER_GAME_OVERRIDES_PRESENT not in codes

    def test_an_unreadable_configuration_still_refuses_the_save_answer(self):
        # The route's existing refusal outranks the statement: nothing is read,
        # so nothing — including the layer — can be stated about it.
        p = self._save(files={PCSX2_INI_PATH: {"status": "unreadable"}})
        assert isinstance(p, atlas.Unresolved)


class TestPcsx2ModAnswerReadsItsConfiguredDirectory:
    """PCSX2's patch tree is ``[Folders] Patches``, not a fixed join (#314).

    Upstream reads the key through ``LoadPathFromSettings`` with the compiled
    default ``patches`` (Pcsx2Config.cpp:2288 with :2272-2278) — the same
    helper the memory-card, texture, savestates and gamesettings directories
    go through. The answer used to compose ``<DataRoot>/patches`` outright,
    which was true only for as long as nobody set the key.

    What a vector cannot pin and these do: that the three non-absolute
    outcomes are told apart the way the emulator tells them, that an
    untranslatable absolute value refuses rather than guesses, and that the
    unread switch is still named.
    """

    DATA_ROOT = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/PCSX2"
    BASE = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n',
        DOLPHIN_ESDE: TRIO_ESDE,
    }

    def _mods(self, ini, dirs=(), **kwargs):
        rd = _retrodeck(
            {**self.BASE, **({} if ini is None else {PCSX2_INI_PATH: ini})},
            dirs=["/mnt/sd/retrodeck/saves", *dirs],
            **kwargs,
        )
        return rd.emulators_for("ps2").entries[0].mod_location()

    def test_a_configured_relative_value_hangs_off_the_data_root(self):
        answer = self._mods("[Folders]\nPatches = my-patches\n")
        assert not isinstance(answer, atlas.Unresolved)
        assert [t.dir for t in answer.trees] == [f"{self.DATA_ROOT}/my-patches"]

    def test_a_configured_absolute_value_wins_outright(self):
        # LoadPathFromSettings tests IsAbsolute (Pcsx2Config.cpp:2275) — a
        # folder setting is exactly where PCSX2 lets an absolute value win,
        # which is the asymmetry #312 turns on at the other end.
        answer = self._mods(
            "[Folders]\nPatches = /mnt/sd/patches\n", dirs=["/mnt/sd/patches"]
        )
        assert not isinstance(answer, atlas.Unresolved)
        assert [t.dir for t in answer.trees] == ["/mnt/sd/patches"]

    def test_an_absent_key_is_the_compiled_default_below_the_data_root(self):
        answer = self._mods("[Folders]\nMemoryCards = /mnt/sd/memcards\n")
        assert not isinstance(answer, atlas.Unresolved)
        assert [t.dir for t in answer.trees] == [f"{self.DATA_ROOT}/patches"]

    def test_a_missing_configuration_is_the_compiled_default_too(self):
        # READ_MISSING is not a refusal: no file means no key, and no key means
        # the emulator's own default — the same answer the row gave before #314.
        answer = self._mods(None)
        assert not isinstance(answer, atlas.Unresolved)
        assert [t.dir for t in answer.trees] == [f"{self.DATA_ROOT}/patches"]

    def test_a_present_but_empty_key_is_the_data_root_itself(self):
        # GetStringValue defaults only when the lookup FAILS
        # (SettingsInterface.h:83-89), and Path::Combine(DataRoot, "") strips
        # the separator it just appended (FileSystem.cpp:847-862).
        answer = self._mods("[Folders]\nPatches =\n")
        assert not isinstance(answer, atlas.Unresolved)
        assert [t.dir for t in answer.trees] == [self.DATA_ROOT]

    def test_a_case_variant_spelling_of_the_key_governs(self):
        # CSimpleIniA matches ASCII case-insensitively (#295), so the file's
        # spelling governs here as it does in the running emulator.
        answer = self._mods("[folders]\npatches = my-patches\n")
        assert not isinstance(answer, atlas.Unresolved)
        assert [t.dir for t in answer.trees] == [f"{self.DATA_ROOT}/my-patches"]

    def test_an_unreadable_configuration_refuses_rather_than_defaults(self):
        # The directory is now a read rather than an assumption, so a file that
        # exists and cannot be read is a refusal — falling back to 'patches'
        # would state a directory nobody established.
        answer = self._mods({"status": "unreadable"})
        assert isinstance(answer, atlas.Unresolved)
        assert answer.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE

    def test_the_unread_switch_is_still_named(self):
        # enabled stays unanswered and emulator-config-unread says where the
        # switch would live — the statement the fixed-join row also made, kept
        # rather than lost when the directory became a read.
        answer = self._mods("[Folders]\nPatches = my-patches\n")
        assert not isinstance(answer, atlas.Unresolved)
        assert answer.enabled is None
        unread = [c for c in answer.caveats if c.code == atlas.CAVEAT_EMULATOR_CONFIG_UNREAD]
        assert [c.data["config"] for c in unread] == [PCSX2_INI_PATH]

    def test_the_keying_survives_the_move_to_a_configured_directory(self):
        # The patches directory is flat and the SERIAL keys the file inside it;
        # that fact belongs to the card and must not have been dropped with the
        # subdir it used to sit beside.
        answer = self._mods("[Folders]\nPatches = my-patches\n")
        assert not isinstance(answer, atlas.Unresolved)
        assert [t.keying for t in answer.trees] == ["serial"]


class TestAnUntranslatableConfigPathIsItsOwnRefusal:
    """A config that reads fine but states a sandbox-only absolute path (#274).

    The refusal is ``emulator-config-path-untranslatable`` with the stated
    value in ``data["path"]`` — never ``emulator-config-unreadable``, which
    claims a read the machine refused. One witness per emitter that translates
    a configured absolute path through the launch's sandbox.
    """

    SANDBOX_ONLY = "/var/lib/inside-sandbox"
    BASE = {
        RETRODECK_JSON: RD_JSON,
        RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
        'libretro_directory = "/app/cores"\n',
        DOLPHIN_ESDE: TRIO_ESDE,
    }

    def _entry(self, system, files, esde=TRIO_ESDE):
        rd = _retrodeck(
            {**self.BASE, DOLPHIN_ESDE: esde, **files}, dirs=["/mnt/sd/retrodeck/saves"]
        )
        return rd.emulators_for(system).entries[0]

    def _refused(self, outcome, path=SANDBOX_ONLY):
        assert isinstance(outcome, atlas.Unresolved)
        assert outcome.code == atlas.UNRESOLVED_EMULATOR_CONFIG_PATH_UNTRANSLATABLE
        assert outcome.data["path"] == path
        assert outcome.data["token"]
        assert "config" in outcome.data
        return outcome

    def test_duckstation_memory_card_directory(self):
        entry = self._entry(
            "psx",
            {
                DUCKSTATION_CONFIG_INI: (
                    "[MemoryCards]\nCard1Type = PerGameTitle\nCard2Type = None\n"
                    f"Directory = {self.SANDBOX_ONLY}\n"
                )
            },
        )
        self._refused(entry.savefile_location())

    def test_duckstation_states_directory(self):
        entry = self._entry(
            "psx",
            {DUCKSTATION_CONFIG_INI: f"[Folders]\nSaveStates = {self.SANDBOX_ONLY}\n"},
        )
        self._refused(entry.savestate_location())

    def test_pcsx2_memory_card_directory(self):
        entry = self._entry(
            "ps2",
            {
                PCSX2_INI_PATH: (
                    f"[Folders]\nMemoryCards = {self.SANDBOX_ONLY}\n"
                    "[MemoryCards]\nSlot1_Enable = true\nSlot2_Enable = false\n"
                )
            },
        )
        self._refused(entry.savefile_location())

    def test_pcsx2_states_directory(self):
        entry = self._entry(
            "ps2", {PCSX2_INI_PATH: f"[Folders]\nSavestates = {self.SANDBOX_ONLY}\n"}
        )
        self._refused(entry.savestate_location())

    def test_pcsx2_patches_directory(self):
        # New emitter as of #314: the mod tree is a configured directory now,
        # so it translates an absolute value like its sibling folder keys and
        # refuses on the same terms rather than composing a default.
        entry = self._entry(
            "ps2", {PCSX2_INI_PATH: f"[Folders]\nPatches = {self.SANDBOX_ONLY}\n"}
        )
        self._refused(entry.mod_location())

    def test_azahar_sdmc_directory(self):
        entry = self._entry(
            "n3ds",
            {
                AZAHAR_INI_PATH: (
                    "[Data%20Storage]\nuse_custom_storage=true\n"
                    "use_custom_storage\\default=false\n"
                    f"sdmc_directory={self.SANDBOX_ONLY}\nsdmc_directory\\default=false\n"
                )
            },
        )
        self._refused(entry.savefile_location())

    def test_melonds_save_file_path(self):
        entry = self._entry(
            "nds",
            {MELONDS_TOML_PATH: f'[Instance0]\nSaveFilePath = "{self.SANDBOX_ONLY}"\n'},
        )
        self._refused(entry.savefile_location())

    def test_cemu_mlc_path(self):
        entry = self._entry(
            "wiiu",
            {CEMU_XML_PATH: f"<content><mlc_path>{self.SANDBOX_ONLY}</mlc_path></content>"},
        )
        self._refused(entry.savefile_location())

    def test_xemu_save_files(self):
        # The aggregate branch: everything the toml names is sandbox-only, so
        # the refusal carries the first stated path rather than dropping it.
        entry = self._entry(
            "xbox",
            {XEMU_TOML_PATH: f"[sys.files]\nhdd_path = '{self.SANDBOX_ONLY}'\n"},
        )
        outcome = self._refused(entry.savefile_location())
        # One named file needs no list — the scalar shape is the whole story.
        assert "paths" not in outcome.data

    def test_xemu_every_untranslated_path_reaches_the_data(self):
        # Both named files are sandbox-only: `path` stays the primary (the
        # hard-disk image, where the saves live) and `paths` lists every
        # stated value, the disk image first and then the EEPROM — none
        # survives only in prose.
        hdd = f"{self.SANDBOX_ONLY}/hdd.qcow2"
        eeprom = f"{self.SANDBOX_ONLY}/eeprom.bin"
        entry = self._entry(
            "xbox",
            {
                XEMU_TOML_PATH: (
                    f"[sys.files]\nhdd_path = '{hdd}'\neeprom_path = '{eeprom}'\n"
                )
            },
        )
        outcome = self._refused(entry.savefile_location(), path=hdd)
        assert outcome.data["paths"] == (hdd, eeprom)

    def test_xemu_snapshot_disk_image(self):
        entry = self._entry(
            "xbox",
            {XEMU_TOML_PATH: f"[sys.files]\nhdd_path = '{self.SANDBOX_ONLY}'\n"},
        )
        self._refused(entry.savestate_location())

    def test_xemu_nothing_named_keeps_the_config_refusal(self):
        # The other empty: a toml naming no file at all still refuses with the
        # established code — no path exists for the new one to carry.
        entry = self._entry("xbox", {XEMU_TOML_PATH: "[general]\n"})
        outcome = entry.savefile_location()
        assert isinstance(outcome, atlas.Unresolved)
        assert outcome.code == atlas.UNRESOLVED_EMULATOR_CONFIG_UNREADABLE

    def test_vita3k_pref_path(self):
        entry = self._entry(
            "psvita",
            {VITA3K_CONFIG_YML: f"pref-path: {self.SANDBOX_ONLY}\nuser-id: 00\n"},
            esde=PER_USER_ESDE,
        )
        self._refused(entry.savefile_location())

    def test_rpcs3_hdd0_drive(self):
        entry = self._entry(
            "ps3",
            {RPCS3_VFS_YML: f"/dev_hdd0/: {self.SANDBOX_ONLY}/\n"},
            esde=PER_USER_ESDE,
        )
        self._refused(entry.savefile_location(), path=f"{self.SANDBOX_ONLY}/")

    def test_mame_state_directory(self):
        esde = (
            '<?xml version="1.0"?><systemList>'
            "<system><name>vectrex</name><path>%ROMPATH%/vectrex</path><extension>.vec</extension>"
            '<command label="MAME (Standalone)">%STARTDIR%=~/.mame %EMULATOR_MAME% '
            "-inipath /var/config/mame/ini vectrex -cart %ROM%</command></system>"
            "</systemList>"
        )
        ini = f"{HOME}/.var/app/net.retrodeck.retrodeck/config/mame/ini/mame.ini"
        entry = self._entry(
            "vectrex",
            {ini: f"state_directory {self.SANDBOX_ONLY}\n"},
            esde=esde,
        )
        self._refused(entry.savestate_location())


class TestTheTemplatesACardsOwnRuleFills:
    """The rule-filled templates are substituted once, before anything reads the mode.

    A caller never sees one of these tokens: where the read behind it fails the
    rule selects a mode that states no such name. So the tests here are about
    the substitution itself and about the two ways a card and its rule can ship
    out of step, which fail loudly rather than reaching an answer.
    """

    GROUP = SaveGroup(
        subdir="WHDSaves/<whdload_name>", files=None, granularity="per-game-directory",
        role="battery", unnamed="the program names its own files",
    )
    FILES = SaveGroup(
        subdir=None, files=("<archive_member_stem>_save.adf", "<archive_member_stem>_save.adf.gz"),
        granularity="per-game-files", role="disk-diff",
    )

    def _mode(self, group):
        return SaveMode(root="savefile_directory", groups=(group,))

    def test_a_subdir_segment_takes_the_one_value_the_rule_filled(self):
        filled = _fill_rule_templates(
            "puae", "whdload-files", self._mode(self.GROUP), {"<whdload_name>": ("Alien Breed",)}
        )

        assert filled.subdir == "WHDSaves/Alien Breed"

    def test_a_file_name_expands_in_place_once_per_value(self):
        filled = _fill_rule_templates(
            "puae",
            "archived-floppy-redirected",
            self._mode(self.FILES),
            {"<archive_member_stem>": ("Disk1", "Disk2")},
        )

        assert filled.files == (
            "Disk1_save.adf",
            "Disk2_save.adf",
            "Disk1_save.adf.gz",
            "Disk2_save.adf.gz",
        )

    def test_a_mode_with_no_template_is_handed_back_unchanged(self):
        plain = self._mode(
            SaveGroup(subdir=None, files=("<rom_stem>.nvr",), granularity="per-game-file", role="battery")
        )

        assert _fill_rule_templates("puae", "cd-per-game", plain, {}) is plain

    def test_a_subdir_the_rule_filled_with_two_values_fails_loudly(self):
        mode = self._mode(self.GROUP)

        with pytest.raises(ValueError, match="one directory"):
            _fill_rule_templates("puae", "whdload-files", mode, {"<whdload_name>": ("a", "b")})

    def test_a_file_template_the_rule_filled_with_nothing_fails_loudly(self):
        mode = self._mode(self.FILES)

        with pytest.raises(ValueError, match="filled it with nothing"):
            _fill_rule_templates("puae", "archived-floppy-redirected", mode, {})


class TestEveryEntryCarriesTheIdentityItsCommandSpells:
    """The identity field, per arrangement and per launch spelling (#444).

    The catalogue answer and the firmware answer both carry it, and a client
    joins the two on it — never on the label, which is where an arrangement
    puts whatever reads well.
    """

    RD_SYSTEMS = (
        '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>psp</name>\n'
        "    <path>%ROMPATH%/psp</path>\n    <extension>.iso</extension>\n"
        '    <command label="PPSSPP (Standalone)">%EMULATOR_PPSSPP% %ROM%</command>\n'
        '    <command label="PPSSPP">%EMULATOR_RETROARCH% -L %CORE_RETROARCH%/ppsspp_libretro.so'
        " %ROM%</command>\n  </system>\n</systemList>\n"
    )

    # Six rows in the shapes EmuDeck's own overlays use: two launcher rows for
    # one emulator (the Proton one adds cemu.sh's -w), a third launcher row for
    # another, a libretro row, a RetroArch launch naming a Windows .dll, and a
    # token row. EmuDeck's own n3ds overlay declares two of those .dll rows
    # (Citra and Citra 2018) where this fixture keeps one: they differ only in
    # which .dll they name, and one is what the identity rule needs
    # (configs/emulationstation/custom_systems/es_systems.xml:85-86 @ 863ab69).
    ED_SYSTEMS = (
        '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>wiiu</name>\n'
        "    <path>%ROMPATH%/wiiu/roms</path>\n    <extension>.rpx</extension>\n"
        '    <command label="Cemu (Native)">/bin/bash '
        "/home/deck/Emulation/tools/launchers/cemu.sh -f -g %ROM%</command>\n"
        '    <command label="Cemu (Proton)">/bin/bash '
        "/home/deck/Emulation/tools/launchers/cemu.sh -w -f -g z:%ROM%</command>\n"
        "  </system>\n  <system>\n    <name>atarijaguar</name>\n"
        "    <path>%ROMPATH%/atarijaguar</path>\n    <extension>.j64</extension>\n"
        '    <command label="BigPEmu (Proton)">/bin/bash '
        "/home/deck/Emulation/tools/launchers/bigpemu.sh %ROM%</command>\n"
        '    <command label="Virtual Jaguar">%EMULATOR_RETROARCH% -L '
        "%CORE_RETROARCH%/virtualjaguar_libretro.so %ROM%</command>\n"
        "  </system>\n  <system>\n    <name>n3ds</name>\n"
        "    <path>%ROMPATH%/n3ds</path>\n    <extension>.3ds</extension>\n"
        '    <command label="Citra">%EMULATOR_RETROARCH% -L '
        "%CORE_RETROARCH%\\citra_libretro.dll %ROM%</command>\n"
        '    <command label="Azahar (Standalone)">%EMULATOR_AZAHAR% %ROM%</command>\n'
        "  </system>\n</systemList>\n"
    )

    def _retrodeck(self):
        return _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n',
                RD_BUNDLED_ESDE: self.RD_SYSTEMS,
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )

    # The cores as RetroDECK's own configuration spells them: the value is a
    # /app path inside the flatpak, which the handle resolves to the deploy.
    RD_CORES_APP = "/app/retrodeck/components/retroarch/rd_extras/cores"
    RD_CORES = (
        "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files/retrodeck"
        "/components/retroarch/rd_extras/cores"
    )

    def _retrodeck_with_the_core(self):
        """The same machine with the psp core installed and a firmware root, so all three routes answer."""
        return _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: (
                    'savefile_directory = "/mnt/sd/retrodeck/saves"\n'
                    'system_directory = "/mnt/sd/retrodeck/bios"\n'
                    f'libretro_directory = "{self.RD_CORES_APP}"\n'
                    f'libretro_info_path = "{self.RD_CORES_APP}"\n'
                ),
                RD_BUNDLED_ESDE: self.RD_SYSTEMS,
                f"{self.RD_CORES}/ppsspp_libretro.info": (
                    'corename = "PPSSPP"\nsystemname = "PlayStation Portable"\n'
                ),
                "/mnt/sd/retrodeck/bios/.keep": "",
            },
            cores={f"{self.RD_CORES}/ppsspp_libretro.so": {"library_name": "PPSSPP"}},
            dirs=["/mnt/sd/retrodeck/saves"],
        )

    def _emudeck(self, **kwargs):
        files = {
            EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\nsavesPath="$HOME/Emulation/saves"\n',
            STANDALONE_CFG: 'savefile_directory = "/home/deck/Emulation/saves"\n',
            f"{HOME}/Emulation/saves/.keep": "",
            f"{HOME}/ES-DE/custom_systems/es_systems.xml": self.ED_SYSTEMS,
        }
        return atlas.EmuDeck(HOME, FixtureMachine(files, **kwargs))

    def _identities(self, install, system):
        return {e.label: e.emulator for e in install.emulators_for(system).entries}

    def test_a_retrodeck_token_entry_is_identified_by_its_token(self):
        # RetroDECK spells every standalone launch with ES-DE's own token, so
        # the token IS the identity — and the libretro row beside it carries
        # the core file, the same string its core_so carries.
        entries = self._retrodeck().emulators_for("psp").entries
        assert [(e.label, e.emulator) for e in entries] == [
            ("PPSSPP (Standalone)", "PPSSPP"),
            ("PPSSPP", "ppsspp_libretro.so"),
        ]
        assert entries[1].emulator == entries[1].core_so

    def test_an_emudeck_launcher_entry_is_identified_by_its_script(self):
        assert self._identities(self._emudeck(), "atarijaguar") == {
            "BigPEmu (Proton)": "bigpemu",
            "Virtual Jaguar": "virtualjaguar_libretro.so",
        }

    def test_the_windows_build_row_is_identified_like_its_native_sibling(self):
        # cemu.sh -w runs the Windows build under Proton, which is why the
        # firmware token refuses it: no configuration tree atlas reads. The
        # identity is not that question — both rows launch Cemu and both say
        # so, which is what lets a client group them.
        assert self._identities(self._emudeck(), "wiiu") == {
            "Cemu (Native)": "cemu",
            "Cemu (Proton)": "cemu",
        }

    def test_the_identity_stands_where_the_firmware_token_refuses(self):
        # The same command, read by both seams: the gated one answers nothing
        # because no AppImage is installed and the launch falls to Proton, the
        # identity answers all the same.
        ed = self._emudeck()
        command = "/bin/bash /home/deck/Emulation/tools/launchers/cemu.sh -w -f -g z:%ROM%"
        assert ed.standalone_firmware_token(command) is None
        assert self._identities(ed, "wiiu")["Cemu (Proton)"] == "cemu"

    def test_a_retroarch_launch_naming_no_core_identifies_nothing(self):
        # atlas could not identify the emulator, and says so rather than
        # naming RETROARCH, which is the runner and not an emulator.
        assert self._identities(self._emudeck(), "n3ds") == {
            "Citra": None,
            "Azahar (Standalone)": "AZAHAR",
        }

    def test_a_derived_entry_is_identified_by_the_core_it_was_derived_from(self):
        # No catalogue, no command — and still an identity, because the core
        # enumeration is where the entry came from (#133).
        cores_dir = TestADerivedEmulatorList.CORES_DIR
        machine = FixtureMachine(
            {
                TestADerivedEmulatorList.CFG_PATH: TestADerivedEmulatorList.CFG,
                f"{cores_dir}/mgba_libretro.info": TestADerivedEmulatorList.MGBA_INFO,
            },
            cores={f"{cores_dir}/mgba_libretro.so": {"library_name": "mGBA"}},
            dirs=[f"{HOME}/saves"],
        )
        entry = atlas.BareRetroArchFlatpak(HOME, machine).emulators_for(TestADerivedEmulatorList.GBA).entries[0]
        assert entry.command == ""
        assert entry.emulator == entry.core_so == "mgba_libretro.so"

    def test_only_a_catalogue_row_hands_over_a_position(self):
        # The two routes the published docstring names as null: the inventory
        # and a core asked for by name were built from no catalogue row, so
        # they have no position to state — while the same machine's
        # per-system answer, which IS built from rows, carries theirs. The
        # field defaults to None, so this is what would notice a position
        # threaded into a route that has no row behind it.
        rd = self._retrodeck_with_the_core()
        by_system = {c.label: c.declared_index for c in rd.firmware_for_system(system="psp").cores}
        assert by_system == {"PPSSPP (Standalone)": 0, "PPSSPP": 1}

        inventory = rd.firmware_inventory().cores
        assert [c.core_so for c in inventory] == ["ppsspp_libretro.so"]
        assert [c.declared_index for c in inventory] == [None]

        by_name = rd.firmware_for_core(core_so="ppsspp_libretro.so").cores
        assert [c.core_so for c in by_name] == ["ppsspp_libretro.so"]
        assert [c.declared_index for c in by_name] == [None]

    def test_the_firmware_answer_carries_the_entrys_identity(self):
        # The join the field exists for: the same emulator, named the same way
        # in both answers, including where it is null.
        ed = self._emudeck()
        catalogue = self._identities(ed, "n3ds")
        firmware = {c.label: c.emulator for c in ed.firmware_for_system(system="n3ds").cores}
        assert firmware == catalogue == {"Citra": None, "Azahar (Standalone)": "AZAHAR"}


class TestTheFirmwareRouteReadsOneLaunchsOwnSandbox:
    """Issue #350: a carded standalone entry's paths read through its own app.

    The placement routes have resolved a standalone emulator's configured
    paths against the app its launch really runs since #317; the firmware
    route read one sandbox for the whole arrangement, which on EmuDeck knows
    the arrangement's app and never the emulator's. So one launch answered an
    `/app` value two ways depending on which question was asked. The sandbox
    now rides on the catalogue entry, built from the very homes that entry
    states, and these hold the answer to the launch rather than to the
    arrangement.
    """

    LABEL = "xemu (Standalone)"
    SYSTEM = "xbox"
    BIOS_ROOT = f"{HOME}/Emulation/bios"
    BOOTROM = "/app/share/xemu/mcpx_1.0.bin"
    FLASHROM = "/var/config/xemu/Complex.bin"
    HDD = f"{HOME}/Emulation/storage/xemu/xbox_hdd.qcow2"
    XEMU_APP = "app.xemu.xemu"
    XEMU_DEPLOY = f"/var/lib/flatpak/app/{XEMU_APP}/current/active/files"
    DEPLOYED_BOOTROM = f"{XEMU_DEPLOY}/share/xemu/mcpx_1.0.bin"
    XEMU_FLATPAK_TOML = f"{HOME}/.var/app/{XEMU_APP}/data/xemu/xemu/xemu.toml"
    XEMU_HOST_TOML = f"{HOME}/.local/share/xemu/xemu/xemu.toml"
    XEMU_TOML = (
        f"[sys.files]\nbootrom_path = '{BOOTROM}'\n"
        f"flashrom_path = '{FLASHROM}'\nhdd_path = '{HDD}'\n"
    )
    MELONDS_APP = "net.kuribo64.melonDS"
    MELONDS_BIOS9 = "/app/share/melonDS/bios9.bin"
    MELONDS_DEPLOYED_BIOS9 = (
        f"/var/lib/flatpak/app/{MELONDS_APP}/current/active/files/share/melonDS/bios9.bin"
    )

    XBOX_SYSTEMS = (
        '<?xml version="1.0"?><systemList>'
        "<system><name>xbox</name><path>%ROMPATH%/xbox</path><extension>.iso</extension>"
        f'<command label="{LABEL}">%EMULATOR_XEMU% %ROM%</command></system>'
        "</systemList>"
    )

    def _emudeck(self, systems, files, dirs=()):
        machine = FixtureMachine(
            {
                EMUDECK_SETTINGS: (
                    'romsPath="$HOME/Emulation/roms"\nsavesPath="$HOME/Emulation/saves"\n'
                    'biosPath="$HOME/Emulation/bios"\n'
                ),
                STANDALONE_CFG: f'system_directory = "{self.BIOS_ROOT}"\n',
                f"{HOME}/ES-DE/custom_systems/es_systems.xml": systems,
                self.HDD: "an emulated disk",
                **files,
            },
            dirs=[self.BIOS_ROOT, *dirs],
        )
        return atlas.EmuDeck(HOME, machine)

    def _xemu_flatpak_launch(self):
        # EmuDeck installs xemu as its own flatpak, so the probe finds it among
        # the installed apps and the launch reads that app's trees.
        return self._emudeck(
            self.XBOX_SYSTEMS,
            {
                self.XEMU_FLATPAK_TOML: self.XEMU_TOML,
                self.DEPLOYED_BOOTROM: "a boot ROM",
                f"{HOME}/.var/app/{self.XEMU_APP}/config/xemu/Complex.bin": "a BIOS image",
            },
            dirs=[f"/var/lib/flatpak/app/{self.XEMU_APP}"],
        )

    def _xemu_appimage_launch(self):
        # The same configuration on the launch that establishes no app: the
        # AppImage under ~/Applications, which the settings table names no id
        # for. The deploy tree is here too, so what decides is the launch.
        return self._emudeck(
            self.XBOX_SYSTEMS,
            {
                self.XEMU_HOST_TOML: self.XEMU_TOML,
                f"{HOME}/Applications/xemu.AppImage": "the unpacked emulator",
                self.DEPLOYED_BOOTROM: "a boot ROM",
            },
        )

    def _core(self, installation, system, label):
        return next(c for c in installation.firmware_for_system(system).cores if c.label == label)

    @staticmethod
    def _destinations(core):
        return {r.declared: (r.path, r.found) for r in core.requirements}

    @staticmethod
    def _untranslated(core):
        return [c for c in core.caveats if c.code == atlas.CAVEAT_SANDBOX_PATH_UNTRANSLATED]

    def test_a_package_value_resolves_through_the_deploy_that_runs(self):
        core = self._core(self._xemu_flatpak_launch(), self.SYSTEM, self.LABEL)
        assert self._destinations(core)[self.BOOTROM] == (self.DEPLOYED_BOOTROM, "file")
        assert self._untranslated(core) == []

    def test_the_apps_own_config_spelling_lands_in_the_apps_own_tree(self):
        core = self._core(self._xemu_flatpak_launch(), self.SYSTEM, self.LABEL)
        assert self._destinations(core)[self.FLASHROM] == (
            f"{HOME}/.var/app/{self.XEMU_APP}/config/xemu/Complex.bin",
            "file",
        )

    def test_an_id_less_launch_refuses_the_package_value_instead_of_probing_it(self):
        # The refusal shape the firmware route has always used for this: the
        # answer stands, and the caveat says which value nothing was read at.
        core = self._core(self._xemu_appimage_launch(), self.SYSTEM, self.LABEL)
        assert self.BOOTROM not in self._destinations(core)
        stated = self._untranslated(core)
        assert len(stated) == 1
        assert stated[0].data == {
            "label": self.LABEL,
            "token": "XEMU",
            "key": "sys.files/bootrom_path",
            "path": self.BOOTROM,
        }

    def test_an_id_less_launch_leaves_every_other_spelling_host_native(self):
        # Nothing sandboxes this launch, so /var/config is the (unusual) host
        # path it names — looked for at that host path and answered missing,
        # never rerouted into an app's tree no launch here opens.
        core = self._core(self._xemu_appimage_launch(), self.SYSTEM, self.LABEL)
        assert self._destinations(core)[self.FLASHROM] == (self.FLASHROM, "missing")

    def test_retrodeck_still_reads_the_same_value_through_its_own_deploy(self):
        # The arrangement whose emulators are components inside one flatpak:
        # its entries establish no homes of their own, so the sandbox the
        # context carries governs exactly as it did before.
        deploy = "/var/lib/flatpak/app/net.retrodeck.retrodeck/current/active/files"
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n',
                DOLPHIN_ESDE: TRIO_ESDE,
                XEMU_TOML_PATH: self.XEMU_TOML,
                f"{deploy}/share/xemu/mcpx_1.0.bin": "a boot ROM",
                f"{HOME}/.var/app/net.retrodeck.retrodeck/config/xemu/Complex.bin": "a BIOS",
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        core = self._core(rd, self.SYSTEM, self.LABEL)
        assert self._destinations(core)[self.BOOTROM] == (
            f"{deploy}/share/xemu/mcpx_1.0.bin",
            "file",
        )
        assert self._untranslated(core) == []

    def test_a_launch_the_table_names_no_app_id_for_reaches_no_card_at_all(self):
        # DuckStation runs as a flatpak here and the settings table names no id
        # for it, so no trees are established — and the host's own XDG copy,
        # readable and tempting, is not what the answer falls back to.
        label = "DuckStation (Standalone)"
        installation = self._emudeck(
            '<?xml version="1.0"?><systemList>'
            "<system><name>psx</name><path>%ROMPATH%/psx</path><extension>.chd</extension>"
            f'<command label="{label}">%EMULATOR_DUCKSTATION% -batch %ROM%</command></system>'
            "</systemList>",
            {
                f"{HOME}/.config/duckstation/settings.ini": (
                    f"[BIOS]\nSearchDirectory = {self.BIOS_ROOT}\n"
                )
            },
            dirs=["/var/lib/flatpak/app/org.duckstation.DuckStation"],
        )
        core = self._core(installation, "psx", label)
        assert core.declaration == "unsupported"
        assert core.requirements == ()
        assert [c.code for c in core.caveats] == [atlas.CAVEAT_STANDALONE_UNSUPPORTED]

    def _melonds_two_launches(self):
        """One machine where melonDS is launched both ways.

        The ``%EMULATOR_…%`` token goes through the binary probe and finds the
        AppImage, while melonds.sh runs the installed flatpak outright. One
        token, two launches, two apps — which is why what the route reads
        rides on the entry and not on the token.
        """
        config = (
            f'[Emu]\nExternalBIOSEnable = true\n[DS]\nBIOS9Path = "{self.MELONDS_BIOS9}"\n'
            f'BIOS7Path = "{self.BIOS_ROOT}/bios7.bin"\n'
            f'FirmwarePath = "{self.BIOS_ROOT}/firmware.bin"\n'
        )
        return self._emudeck(
            '<?xml version="1.0"?><systemList>'
            "<system><name>nds</name><path>%ROMPATH%/nds</path><extension>.nds</extension>"
            '<command label="melonDS (Standalone)">%EMULATOR_MELONDS% %ROM%</command>'
            '<command label="melonDS (Launcher)">/bin/bash '
            f"{HOME}/.config/EmuDeck/tools/launchers/melonds.sh %ROM%</command></system>"
            "</systemList>",
            {
                f"{HOME}/Applications/melonDS.AppImage": "the unpacked emulator",
                f"{HOME}/.config/melonDS/melonDS.toml": config,
                f"{HOME}/.var/app/{self.MELONDS_APP}/config/melonDS/melonDS.toml": config,
                self.MELONDS_DEPLOYED_BIOS9: "a BIOS",
            },
            dirs=[f"/var/lib/flatpak/app/{self.MELONDS_APP}"],
        )

    def test_two_spellings_of_one_token_each_answer_their_own_launch(self):
        installation = self._melonds_two_launches()
        probed = self._core(installation, "nds", "melonDS (Standalone)")
        pinned = self._core(installation, "nds", "melonDS (Launcher)")
        assert self.MELONDS_BIOS9 not in self._destinations(probed)
        assert [c.data["path"] for c in self._untranslated(probed)] == [self.MELONDS_BIOS9]
        assert self._destinations(pinned)[self.MELONDS_BIOS9] == (
            self.MELONDS_DEPLOYED_BIOS9,
            "file",
        )
        assert self._untranslated(pinned) == []

    def test_each_launch_states_its_own_pinning_beside_its_other_four_facts(self):
        # The fifth fact off the same homes (#492). melonDS again, because it
        # is the one token two launches reach: the AppImage runs unsandboxed
        # off the host's tree, the launcher runs the installed flatpak whose
        # XDG bases are pinned — and the arrangement, which is neither, states
        # what governs an entry that establishes nothing.
        from atlas.installations import (
            _NO_GAMELIST_SELECTIONS,  # pyright: ignore[reportPrivateUsage]
            _firmware_catalogue_entries,  # pyright: ignore[reportPrivateUsage]
        )

        installation = self._melonds_two_launches()
        by_system = installation._read_esde_catalogue()[0]  # pyright: ignore[reportPrivateUsage]
        entries = _firmware_catalogue_entries(
            installation, by_system, ("esde", "nds"), _NO_GAMELIST_SELECTIONS
        )
        stated = {entry.label: entry.standalone_xdg_pinned for entry in entries}
        assert stated == {"melonDS (Standalone)": False, "melonDS (Launcher)": True}
        context = installation._read_firmware_context()  # pyright: ignore[reportPrivateUsage]
        assert context.standalone_xdg_pinned is False

    def test_retrodeck_keeps_reading_the_side_its_pinned_bases_leave_reachable(self):
        # The entry states no pinning there, so the arrangement's governs — and
        # RetroDECK's emulators run inside its flatpak, where XDG_CONFIG_HOME
        # is force-set. The settings file below the data home is a file no
        # launch of this arrangement opens, and the answer reads past it to
        # the emulator's compiled default below the config-side DataRoot.
        data_side = f"{HOME}/.var/app/net.retrodeck.retrodeck/data/duckstation/settings.ini"
        unread = "/mnt/sd/bios-no-launch-here-reads"
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n',
                DOLPHIN_ESDE: TRIO_ESDE,
                data_side: f"[BIOS]\nSearchDirectory = {unread}\n",
            },
            dirs=["/mnt/sd/retrodeck/saves", unread],
        )
        core = self._core(rd, "psx", "DuckStation (Legacy) (Standalone)")
        (stated,) = [c for c in core.caveats if c.code == atlas.CAVEAT_FIRMWARE_PATH_NAMES_NO_FILE]
        assert stated.data["dir"] == (
            f"{HOME}/.var/app/net.retrodeck.retrodeck/config/duckstation/bios"
        )

    def test_an_arrangement_of_one_app_hands_out_no_per_entry_sandbox(self):
        # The hook's default: a handle whose emulators all run inside one app
        # (RetroDECK) states no per-entry homes, and asked for a sandbox over
        # any homes at all it still answers none, so the context's own
        # sandbox governs every entry rather than one built per launch.
        from atlas.installations import _XdgHomes  # pyright: ignore[reportPrivateUsage]

        rd = _retrodeck(
            {RETRODECK_JSON: RD_JSON, RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n'},
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        homes = _XdgHomes(
            data=f"{HOME}/.local/share", config=f"{HOME}/.config", flatpak=self.XEMU_APP
        )
        assert rd.standalone_firmware_homes("%EMULATOR_XEMU% %ROM%") is None
        assert rd.standalone_firmware_sandbox(homes) is None


class TestTheDistributionWordEmuDeckStatesAboutItself:
    """Issue #354: EmuDeck names itself in the firmware context, and one card answers.

    The word is the key both distribution tables are keyed by. It reaches the
    copy list and finds nothing, which is why this is asserted rather than
    assumed: the provenance route must go on answering ``None`` for every
    EmuDeck destination *because no card is keyed under the word*, not because
    nobody passed the word. What it does reach is the download list, whose
    statement is about a directory under the root this context already
    resolved — so the sandbox that rides beside the word on RetroDECK, which
    is how a distribution's own bundled tree reads from this host, is not
    passed here and nothing asks for it.
    """

    def _context(self):
        installation = atlas.EmuDeck(
            HOME,
            FixtureMachine(
                {
                    EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\n',
                    STANDALONE_CFG: f'system_directory = "{HOME}/Emulation/bios"\n',
                },
                dirs=[f"{HOME}/Emulation/bios"],
            ),
        )
        return installation._read_firmware_context()  # pyright: ignore[reportPrivateUsage]

    def test_the_context_states_the_arrangement_kind(self):
        assert self._context().distribution == "emudeck"

    def test_the_word_reaches_no_copy_list_so_the_provenance_stays_unanswerable(self):
        context = self._context()
        assert lookup_distribution_supplied(context.distribution) is None
        assert context.distribution_sandbox is None

    def test_the_word_reaches_the_download_list(self):
        card = lookup_distribution_downloads(self._context().distribution)
        assert card is not None
        assert card.distribution == "emudeck"


class TestARowNamingACoreFileOfAnotherHost:
    """Issue #446: EmuDeck's n3ds rows launch RetroArch with a Windows `.dll`.

    Every route this row reaches must answer the fact the command states, and
    none of them may fall into the standalone dispatch — a card looked up under
    the launch's only `%EMULATOR_…%` token would answer with RetroArch's own
    trees, and the refusal where none is found names an emulator that is not
    installed here at all.
    """

    ROM = f"{HOME}/Emulation/roms/n3ds/Game.3ds"
    FOREIGN_ROW = (
        '    <command label="Citra">%EMULATOR_RETROARCH% -L '
        "%CORE_RETROARCH%\\citra_libretro.dll %ROM%</command>\n"
    )
    AZAHAR_ROW = '    <command label="Azahar (Standalone)">%EMULATOR_AZAHAR% %ROM%</command>\n'

    def _emudeck(self, rows: str, gamelist: str | None = None):
        files = {
            EMUDECK_SETTINGS: 'romsPath="$HOME/Emulation/roms"\nsavesPath="$HOME/Emulation/saves"\n',
            STANDALONE_CFG: 'savefile_directory = "/home/deck/Emulation/saves"\n',
            f"{HOME}/Emulation/saves/.keep": "",
            f"{HOME}/Emulation/bios/.keep": "",
            self.ROM: "",
            f"{HOME}/ES-DE/custom_systems/es_systems.xml": (
                '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>n3ds</name>\n'
                "    <path>%ROMPATH%/n3ds</path>\n    <extension>.3ds</extension>\n"
                f"{rows}  </system>\n</systemList>\n"
            ),
        }
        if gamelist is not None:
            files[f"{HOME}/ES-DE/gamelists/n3ds/gamelist.xml"] = gamelist
        return atlas.EmuDeck(HOME, FixtureMachine(files))

    def _entry(self, rows: str = FOREIGN_ROW):
        return self._emudeck(rows).emulators_for("n3ds").entries[0]

    @staticmethod
    def _no_card_may_be_looked_up(monkeypatch):
        """Every packaged-card door, nailed shut — a route that opens one fails the test.

        The fixture proves the claim the issue is about: not that the answers
        read well, but that the standalone dispatch is never entered.
        """

        def refuse(*args: object, **kwargs: object):
            raise AssertionError("a row that launches no emulator reached a standalone card")

        for module, name in (
            (atlas.installations, "lookup_standalone_save_card"),
            (atlas.installations, "lookup_standalone_savestate_card"),
            (atlas.installations, "lookup_standalone_texture_card"),
            (atlas.installations, "lookup_standalone_mod_card"),
            (atlas.installations, "lookup_standalone_launch"),
            (atlas.firmware, "lookup_standalone_firmware_card"),
        ):
            monkeypatch.setattr(module, name, refuse)

    def test_the_catalogue_entry_states_the_kind_and_the_file(self):
        entry = self._entry()
        assert entry.kind == atlas.KIND_RETROARCH_FOREIGN_CORE
        assert entry.core_so is None
        assert [c.code for c in entry.caveats] == [
            atlas.CAVEAT_CORE_FILE_FOREIGN,
            atlas.CAVEAT_LAUNCH_RESOLUTION_UNSUPPORTED,
        ]
        assert entry.caveats[0].data == {
            "core_file": "citra_libretro.dll",
            "label": "Citra",
            "source": "esde",
            "key": "n3ds",
        }

    def test_the_sibling_standalone_row_is_untouched(self):
        entries = self._emudeck(self.FOREIGN_ROW + self.AZAHAR_ROW).emulators_for("n3ds").entries
        assert [(e.label, e.kind, [c.code for c in e.caveats]) for e in entries] == [
            (
                "Citra",
                atlas.KIND_RETROARCH_FOREIGN_CORE,
                [atlas.CAVEAT_CORE_FILE_FOREIGN, atlas.CAVEAT_LAUNCH_RESOLUTION_UNSUPPORTED],
            ),
            ("Azahar (Standalone)", atlas.KIND_STANDALONE, [atlas.CAVEAT_FIND_RULES_UNREADABLE]),
        ]

    def test_all_four_placement_routes_refuse_without_reaching_a_card(self, monkeypatch):
        self._no_card_may_be_looked_up(monkeypatch)
        entry = self._entry()
        answers = [
            entry.savefile_location(content_path=self.ROM),
            entry.savestate_location(content_path=self.ROM),
            entry.texture_pack_location(content_path=self.ROM),
            entry.mod_location(content_path=self.ROM),
        ]
        assert [a.code for a in answers] == [atlas.UNRESOLVED_CORE_FILE_FOREIGN] * 4
        assert [a.data for a in answers] == [
            {"core_file": "citra_libretro.dll", "label": "Citra", "source": "esde", "key": "n3ds"}
        ] * 4

    def test_the_firmware_answer_is_absent_rather_than_an_emulator_nobody_read(self, monkeypatch):
        self._no_card_may_be_looked_up(monkeypatch)
        cores = self._emudeck(self.FOREIGN_ROW).firmware_for_system(system="n3ds").cores
        assert [(c.label, c.declaration, c.core_so) for c in cores] == [("Citra", "absent", None)]
        assert [c.code for c in cores[0].caveats] == [atlas.CAVEAT_CORE_FILE_FOREIGN]
        assert cores[0].caveats[0].data == {
            "core_file": "citra_libretro.dll",
            "label": "Citra",
            "source": "esde",
            "key": "n3ds",
        }

    def test_the_inventory_leaves_no_trace_of_such_a_row(self, monkeypatch):
        # The inventory carries installed cores and carded standalone
        # emulators; this row is neither, exactly as an un-carded standalone
        # row is neither. Stating it there would add a line per system it is
        # declared under and say nothing. The code is checked too, because
        # "no row" and "no mention" are two claims and the guide makes both.
        self._no_card_may_be_looked_up(monkeypatch)
        inventory = self._emudeck(self.FOREIGN_ROW).firmware_inventory()
        assert [c.label for c in inventory.cores] == []
        assert atlas.CAVEAT_CORE_FILE_FOREIGN not in [c.code for c in inventory.caveats]

    def test_the_entrys_own_caveat_stands_beside_the_assemblys(self):
        # The caveat rides the entry, and the entry may already carry one: a
        # gamelist that selects another emulator for some game puts its own
        # caveat on every entry of the system when no content is named.
        gamelist = (
            '<?xml version="1.0"?>\n<gameList>\n  <game>\n'
            "    <path>./Game.3ds</path>\n    <altemulator>Azahar (Standalone)</altemulator>\n"
            "  </game>\n</gameList>\n"
        )
        install = self._emudeck(self.FOREIGN_ROW + self.AZAHAR_ROW, gamelist=gamelist)
        entry = install.emulators_for("n3ds").entries[0]
        assert [c.code for c in entry.caveats] == [
            atlas.CAVEAT_PER_GAME_ALTERNATIVE_EMULATOR,
            atlas.CAVEAT_CORE_FILE_FOREIGN,
            atlas.CAVEAT_LAUNCH_RESOLUTION_UNSUPPORTED,
        ]

    def test_the_launchability_verdict_is_the_split_the_accept_list_cannot_see(self, monkeypatch):
        # The system's list declares .3ds on account of every entry, and the
        # entry that would run takes no file at all — the exact split
        # `entry-not-accepted` exists for. The refusal is established from the
        # command rather than from a loader, so no format word is stated: the
        # reason is the row's own code, at answer level because it is this
        # answer's reason, and on the entry because it is the entry's fact.
        self._no_card_may_be_looked_up(monkeypatch)
        answer = self._emudeck(self.FOREIGN_ROW).launchable(system="n3ds", content_path=self.ROM)
        assert answer.verdict == "entry-not-accepted"
        assert [c.code for c in answer.caveats] == [
            atlas.CAVEAT_EMULATOR_CATALOGUE_SEALED,
            atlas.CAVEAT_CORE_FILE_FOREIGN,
        ]
        assert answer.entry is not None
        assert [c.code for c in answer.entry.caveats] == [
            atlas.CAVEAT_CORE_FILE_FOREIGN,
            atlas.CAVEAT_LAUNCH_RESOLUTION_UNSUPPORTED,
        ]
        assert answer.entry.label == "Citra"

    def test_a_sibling_that_takes_the_file_is_named_as_the_alternative(self, monkeypatch):
        # What the refusal unlocks: `entry-not-accepted` carries the remedy,
        # and the remedy is the row beside it that was established to read the
        # file. Only an established `accepts` counts, which is why the card
        # this sibling has is the thing that makes it nameable.
        answer = self._emudeck(self.FOREIGN_ROW + self.AZAHAR_ROW).launchable(
            system="n3ds", content_path=self.ROM
        )
        assert answer.verdict == "entry-not-accepted"
        assert list(answer.alternatives) == ["Azahar (Standalone)"]

    def test_a_label_judges_the_sibling_it_names(self):
        # Issue #715 on EmuDeck: the caller starts the game through the
        # standalone row, so the verdict is about that row, which reads the
        # file — and the foreign row that would run is no alternative.
        answer = self._emudeck(self.FOREIGN_ROW + self.AZAHAR_ROW).launchable(
            system="n3ds", content_path=self.ROM, label="Azahar (Standalone)"
        )
        assert answer.verdict == atlas.VERDICT_LAUNCHABLE
        assert answer.entry is not None
        assert answer.entry.label == "Azahar (Standalone)"
        assert answer.alternatives == ()

    def _retrodeck(self, rows: str):
        """The same row on RetroDECK, whose overlay ES-DE reads exactly as EmuDeck's.

        The routes are four separate methods per handle, so an assertion made
        on one arrangement says nothing about another's — and RetroDECK's four
        would have gone unexecuted.
        """
        return _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n',
                RD_BUNDLED_ESDE: GB_SYSTEM,
                RD_OVERLAY: (
                    '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>n3ds</name>\n'
                    "    <path>%ROMPATH%/n3ds</path>\n    <extension>.3ds</extension>\n"
                    f"{rows}  </system>\n</systemList>\n"
                ),
                "/mnt/sd/retrodeck/roms/n3ds/Game.3ds": "",
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )

    def test_retrodecks_four_routes_refuse_the_same_way(self, monkeypatch):
        self._no_card_may_be_looked_up(monkeypatch)
        entry = self._retrodeck(self.FOREIGN_ROW).emulators_for("n3ds").entries[0]
        assert entry.kind == atlas.KIND_RETROARCH_FOREIGN_CORE
        rom = "/mnt/sd/retrodeck/roms/n3ds/Game.3ds"
        answers = [
            entry.savefile_location(content_path=rom),
            entry.savestate_location(content_path=rom),
            entry.texture_pack_location(content_path=rom),
            entry.mod_location(content_path=rom),
        ]
        assert [a.code for a in answers] == [atlas.UNRESOLVED_CORE_FILE_FOREIGN] * 4
        assert [a.data for a in answers] == [
            {"core_file": "citra_libretro.dll", "label": "Citra", "source": "esde", "key": "n3ds"}
        ] * 4

    def test_a_catalogue_that_spells_its_rows_the_way_retrodeck_does_declares_no_such_row(self):
        # RetroDECK spells its libretro rows with this host's `.so` and its
        # standalone rows with ES-DE's own tokens, so the third word is one no
        # row of that shape can carry.
        rd = _retrodeck(
            {
                RETRODECK_JSON: RD_JSON,
                RETRODECK_CFG: 'savefile_directory = "/mnt/sd/retrodeck/saves"\n',
                RD_BUNDLED_ESDE: (
                    '<?xml version="1.0"?>\n<systemList>\n  <system>\n    <name>n3ds</name>\n'
                    "    <path>%ROMPATH%/n3ds</path>\n    <extension>.3ds</extension>\n"
                    '    <command label="Azahar (Standalone)">%EMULATOR_AZAHAR% %ROM%</command>\n'
                    '    <command label="Citra">%EMULATOR_RETROARCH% -L '
                    "%CORE_RETROARCH%/citra_libretro.so %ROM%</command>\n"
                    "  </system>\n</systemList>\n"
                ),
            },
            dirs=["/mnt/sd/retrodeck/saves"],
        )
        kinds = {e.kind for e in rd.emulators_for("n3ds").entries}
        assert kinds == {atlas.KIND_STANDALONE, atlas.KIND_LIBRETRO}


class TestTheSandboxPathPrefixRule:
    """``_under``, the prefix test the sandbox view and flatpak's refusal rule stand on."""

    def test_every_absolute_path_lies_beneath_the_root(self):
        from atlas.installations import _under  # pyright: ignore[reportPrivateUsage] - the helper under test

        assert _under("/", "/")
        assert _under("/run/host", "/")
        assert not _under("relative", "/")
        assert _under("/a/b", "/a")
        assert not _under("/ab", "/a")

    def test_a_grant_of_the_root_is_refused(self):
        from atlas.installations import _flatpak_refuses  # pyright: ignore[reportPrivateUsage] - the rule under test

        # flatpak refuses an export that is a parent of a reserved path
        # (flatpak-exports.c:991-997), and / is the parent of all of them.
        assert _flatpak_refuses("/")
        assert _flatpak_refuses("/run")
        assert not _flatpak_refuses("/opt/emus")


class TestThePlaceNotReadCodes:
    """``PLACE_NOT_READ_CODES``, the published set of codes a place-not-read-from-the-settings rides on."""

    def _exported_codes(self) -> set[str]:
        families = ("CAVEAT_", "HEALTH_ISSUE_", "UNRESOLVED_")
        return {
            value
            for name in atlas.__all__
            if name.startswith(families) and isinstance(value := getattr(atlas, name), str)
        }

    def test_every_member_is_a_code_atlas_exports(self):
        assert sorted(set(atlas.PLACE_NOT_READ_CODES) - self._exported_codes()) == []

    def test_no_member_is_listed_twice(self):
        assert len(set(atlas.PLACE_NOT_READ_CODES)) == len(atlas.PLACE_NOT_READ_CODES)

    def test_the_missing_settings_file_is_one_spelling_on_every_route(self):
        # One fact, one code: the caveat, the refusal and RetroDECK's health
        # finding are the same string, and the tuple carries it once.
        assert (
            atlas.CAVEAT_EMULATOR_CONFIG_MISSING
            == atlas.UNRESOLVED_EMULATOR_CONFIG_MISSING
            == atlas.HEALTH_ISSUE_EMULATOR_CONFIG_MISSING
            == "emulator-config-missing"
        )
        assert atlas.CAVEAT_EMULATOR_CONFIG_MISSING in atlas.PLACE_NOT_READ_CODES


class TestRomLocations:
    """Every system's ROM folder in one question (issue #670): the per-system answers, unchanged."""

    @staticmethod
    def _rom_locations_vectors():
        path = Path(__file__).resolve().parents[1] / "vectors" / "machines" / "named-cases.json"
        return [v for v in json.loads(path.read_text())["vectors"] if "rom_locations_query" in v["input"]]

    def _handles(self):
        for vector in self._rom_locations_vectors():
            inp = vector["input"]
            installs = atlas.detect(inp["home"], fixture_machine(inp))
            kind = inp["rom_locations_query"].get("installation")
            yield vector["name"], next(i for i in installs if kind is None or i.kind == kind)

    def test_the_vectors_ask_it_of_every_handle_kind_that_answers_it(self):
        assert {handle.kind for _, handle in self._handles()} == {
            "retrodeck",
            "emudeck",
            "bare_retroarch_flatpak",
        }

    def test_every_entry_is_the_answer_rom_location_gives(self):
        for name, handle in self._handles():
            entries = [(entry.system, entry.placement) for entry in handle.rom_locations().placements]
            assert entries == [(system, handle.rom_location(system)) for system in handle.systems().systems], name

    def test_the_answer_states_the_catalogue_as_the_systems_answer_does(self):
        for name, handle in self._handles():
            answer, listed = handle.rom_locations(), handle.systems()
            assert (answer.sources, answer.caveats) == (listed.sources, listed.caveats), name


class TestRoots:
    """The roots question (issue #612): the four paths, where each came from, and what decides it."""

    @staticmethod
    def _roots_vectors():
        path = Path(__file__).resolve().parents[1] / "vectors" / "machines" / "roots.json"
        return json.loads(path.read_text())["vectors"]

    def test_every_entry_answers_the_path_its_own_question_answers(self):
        # No existing answer changes, and roots() states the same four paths:
        # one chain per root, so the two can never disagree.
        vectors = self._roots_vectors()
        assert vectors
        for vector in vectors:
            inp = vector["input"]
            handle = next(
                i
                for i in atlas.detect(inp["home"], fixture_machine(inp))
                if i.kind == inp["roots_query"]["installation"]
            )
            assert isinstance(handle, (atlas.RetroDeck, atlas.EmuDeck))
            paths = [entry.path for entry in handle.roots().roots]
            assert paths == [handle.root(), handle.roms_dir(), handle.bios_dir(), handle.saves_root()], vector["name"]

    def test_the_roots_come_in_the_published_order(self):
        machine = FixtureMachine({RETRODECK_JSON: RD_JSON})
        answer = atlas.RetroDeck(HOME, machine).roots()
        assert tuple(entry.root for entry in answer.roots) == atlas.INSTALLATION_ROOTS

    def test_the_published_tuples_hold_the_value_constants_in_order(self):
        assert atlas.ROOT_PROVENANCES == (
            atlas.PROVENANCE_READ,
            atlas.PROVENANCE_FRONTEND_DEFAULT,
            atlas.PROVENANCE_ASSUMED,
        )
        assert atlas.INSTALLATION_ROOTS == (
            atlas.ROOT_NAME_INSTALLATION,
            atlas.ROOT_NAME_ROMS,
            atlas.ROOT_NAME_BIOS,
            atlas.ROOT_NAME_SAVES,
        )

    def test_a_provenance_without_a_path_is_refused(self):
        with pytest.raises(ValueError, match="provenance travels with a path"):
            atlas.InstallationRoot(atlas.ROOT_NAME_ROMS, None, atlas.PROVENANCE_READ, None)

    def test_a_path_without_a_provenance_is_refused(self):
        with pytest.raises(ValueError, match="provenance travels with a path"):
            atlas.InstallationRoot(atlas.ROOT_NAME_ROMS, "/roms", None, None)

    def test_an_entry_without_a_path_must_say_why(self):
        with pytest.raises(ValueError, match="states why"):
            atlas.InstallationRoot(atlas.ROOT_NAME_ROMS, None, None, None)

    def test_an_entry_with_a_path_carries_no_reason(self):
        reason = atlas.Caveat(atlas.HEALTH_ISSUE_ROMS_ROOT_NOT_ABSOLUTE, "relative", {"value": "roms"})
        with pytest.raises(ValueError, match="states why"):
            atlas.InstallationRoot(atlas.ROOT_NAME_ROMS, "/roms", atlas.PROVENANCE_READ, None, (reason,))


class TestTheSandboxOpensWhatBashOpens:
    """The sandbox view's ``regular_file`` (D12 of #84) and its working directory (D16): read inside the sandbox."""

    @staticmethod
    def sandbox():
        vectors = json.loads((Path(__file__).parent.parent / "vectors/machines/launch.json").read_text())
        name = "launch-a-retrodeck-command-without-a-token-is-searched-in-the-sandbox"
        inp = next(v for v in vectors["vectors"] if v["name"] == name)["input"]
        handle = atlas.RetroDeck(inp["home"], fixture_machine(inp))
        return handle._lookup()[1]  # pyright: ignore[reportPrivateUsage] - the view the handle builds

    def test_a_file_through_the_sandbox_s_own_links_is_present(self):
        assert self.sandbox().regular_file("/bin/bash") == PROBE_HIT

    def test_nothing_and_a_directory_are_missing_and_a_relative_path_cannot_be_told(self):
        view = self.sandbox()
        assert [view.regular_file(p) for p in ("/app/bin/none", "/usr/bin", "bash")] == [
            PROBE_MISS,
            PROBE_MISS,
            PROBE_UNKNOWN,
        ]
        assert view.executable("/bin/bash") == view.regular_file("/bin/bash")

    def test_its_working_directory_is_written_nowhere(self):
        assert self.sandbox().working_directory is None


class TestASaveQuestionKeysItsRecordByTheSystemAsked:
    """A save question's system keys a core's recorded file set by its ES-DE name (#784 D44).

    A system in ES-DE's or RetroDECK's source keys a record by its own key,
    and so does an asked pair in one of those sources; a system in any other
    source by the ES-DE names the table reaches from it, where the entries the
    record holds for them state them alike, the ones it does not hold named
    beside the answer (#784 D50). On a bare RetroArch the system is read in
    libretro's names, and libretro's Game Boy is ES-DE's gb and sgb.
    """

    GAMBATTE_INFO = (
        'corename = "Gambatte"\nsystemname = "Game Boy/Game Boy Color"\n'
        'database = "Nintendo - Game Boy|Nintendo - Game Boy Color"\nfirmware_count = "0"\n'
    )

    def _gambatte(self):
        cores = TestADerivedEmulatorList.CORES_DIR
        machine = FixtureMachine(
            {
                TestADerivedEmulatorList.CFG_PATH: TestADerivedEmulatorList.CFG,
                f"{cores}/gambatte_libretro.info": self.GAMBATTE_INFO,
            },
            cores={f"{cores}/gambatte_libretro.so": {"library_name": "Gambatte", "library_version": "v0.5.0 6924c76"}},
            dirs=[f"{HOME}/saves"],
        )
        return atlas.BareRetroArchFlatpak(HOME, machine)

    def test_a_name_the_record_does_not_hold_is_named_beside_the_files_it_answers(self):
        # Gambatte's record holds gb but not sgb: the entry route names the
        # files it states for gb, and save-record-partial names sgb.
        (entry,) = self._gambatte().emulators_for("Nintendo - Game Boy").entries
        placement = placed(entry.savefile_location(content_path="/roms/gb/Game.gb"))
        assert placement.file_set.files == ("Game.srm", "Game.rtc")
        partial = [c for c in placement.caveats if c.code == atlas.CAVEAT_SAVE_RECORD_PARTIAL]
        assert [dict(c.data) for c in partial] == [{"core": "gambatte", "sources": ("esde",), "keys": ("sgb",)}]

    def test_two_entries_the_record_holds_that_differ_key_no_record(self, monkeypatch):
        # No shipped record states two of one system's ES-DE names apart, so a
        # record that does is written here: gb and sgb filled differently.
        gambatte = SaveMemoryRecord(
            key="gambatte",
            library_names=("Gambatte",),
            systems={
                "gb": SystemMemory(memory_types=("save_ram", "rtc"), verified_core="v", citation="c"),
                "sgb": SystemMemory(memory_types=("save_ram",), verified_core="v", citation="c"),
            },
            provenance="p",
        )
        monkeypatch.setattr("atlas.installations.lookup_save_memory", lambda **_: gambatte)
        placement = placed(
            self._gambatte().savefile_location(
                content_path="/roms/gb/Game.gb", core_so="gambatte_libretro.so", system="Nintendo - Game Boy"
            )
        )
        assert placement.file_set.files == ()
        (ambiguous,) = [c for c in placement.caveats if c.code == atlas.CAVEAT_SAVE_RECORD_AMBIGUOUS]
        assert dict(ambiguous.data) == {"core": "gambatte", "sources": ("esde", "esde"), "keys": ("gb", "sgb")}
        assert "different files" in ambiguous.message
        assert "among others" not in ambiguous.message
        assert atlas.CAVEAT_SAVE_RECORD_PARTIAL not in [c.code for c in placement.caveats]
        # Where the system stands for a name the record holds no entry for as
        # well, the message says the held ones are not all of it.
        wider = atlas.installations._record_ambiguous(  # pyright: ignore[reportPrivateUsage]
            gambatte, Agreement(None, ("gb", "sgb"), ("gbh",))
        )
        assert "gb, sgb, among others" in wider.message

    def test_record_keys_come_only_from_an_asked_system(self, monkeypatch):
        # The keys a save question carries are an asked system's; keys with
        # nothing asked would fall to the files every recorded system agrees on.
        asked = []
        monkeypatch.setattr(
            "atlas.installations._retroarch_savefile_location", lambda _machine, query: asked.append(query)
        )
        self._gambatte().savefile_location(
            content_path="/roms/gb/Game.gb", core_so="gambatte_libretro.so", system="Nintendo - Game Boy"
        )
        (query,) = asked
        assert (query.record_keys, query.system_asked, query.system) == (("gb", "sgb"), True, None)
        assert query.asked == (("libretro", "Nintendo - Game Boy"),)
        assert dataclasses.replace(query, record_keys=("gb",)).system == "gb"
        with pytest.raises(ValueError, match="record keys come from an asked system"):
            dataclasses.replace(query, system_asked=False)
        # The pairs an unkeyed answer names come from an asked system too.
        with pytest.raises(ValueError, match="record keys come from an asked system"):
            dataclasses.replace(query, record_keys=(), system_asked=False)
        # And keys never come without the pairs that asked for them.
        with pytest.raises(ValueError, match="record keys come with the pairs that asked for them"):
            dataclasses.replace(query, asked=())

    # mGBA declares the Game Boy beside the Game Boy Advance, so a bare
    # RetroArch with it installed holds both (#784 D53).
    MGBA_INFO = (
        'corename = "mGBA"\nsystemname = "Game Boy Advance"\n'
        'database = "Nintendo - Game Boy Advance|Nintendo - Game Boy"\nfirmware_count = "0"\n'
    )

    def _bare(self):
        cores = TestADerivedEmulatorList.CORES_DIR
        machine = FixtureMachine(
            {
                TestADerivedEmulatorList.CFG_PATH: TestADerivedEmulatorList.CFG,
                f"{cores}/mgba_libretro.info": self.MGBA_INFO,
            },
            cores={f"{cores}/mgba_libretro.so": {"library_name": "mGBA"}},
            dirs=[f"{HOME}/saves"],
        )
        return atlas.BareRetroArchFlatpak(HOME, machine)

    def _files(self, system) -> tuple[str, tuple[str, ...]]:
        placement = placed(
            self._bare().savefile_location(content_path="/roms/gb/Game.gb", core_so="mgba_libretro.so", system=system)
        )
        return placement.file_set.state, placement.file_set.files

    def test_esde_s_pair_keys_the_game_boy_record(self):
        assert self._files(("esde", "gb")) == ("declared", ("Game.srm", "Game.rtc"))

    def test_the_installation_s_own_name_keys_the_record_it_names_alone(self):
        assert self._files("Nintendo - Game Boy Advance") == ("declared", ("Game.srm",))

    def test_a_name_standing_for_several_es_de_systems_keys_the_record_they_agree_on(self):
        # libretro's Game Boy is ES-DE's gb and sgb, and mGBA's record states
        # the same memory for both (#784 D50).
        assert self._files("Nintendo - Game Boy") == ("declared", ("Game.srm", "Game.rtc"))

    def test_an_entry_asked_through_a_routed_pair_names_that_pair_where_it_holds_no_record(self):
        # The portability question hands its entries the pairs it was asked
        # by: Gambatte's record holds no entry for sgb, which libretro's Game
        # Boy reaches on this catalogue, so the placement names the asked
        # pair, not the entry's own system (#784 D55).
        name = "an-entry-reached-through-a-routed-pair-names-the-asked-pair-it-holds-no-record-for"
        path = Path(__file__).parent.parent / "vectors" / "machines" / "system-pairs.json"
        inp = next(v for v in json.loads(path.read_text())["vectors"] if v["name"] == name)["input"]
        handle = next(i for i in atlas.detect(inp["home"], fixture_machine(inp)) if i.kind == "emudeck")
        asked = (("libretro", "Nintendo - Game Boy", None),)
        (entry,) = [e for e in handle.emulators_for(asked).entries if e.label == "Gambatte"]
        placement = entry._keyed_savefile_location(  # pyright: ignore[reportPrivateUsage]
            asked, content_path=inp["save_portability_query"]["content_path"], cwd=None, appendconfig=()
        )
        (unrecorded,) = [c for c in placed(placement).caveats if c.code == atlas.CAVEAT_SAVE_RECORD_UNRECORDED]
        assert dict(unrecorded.data) == {"core": "gambatte", "source": "libretro", "key": "Nintendo - Game Boy"}

    def test_es_de_s_and_retrodeck_s_names_key_a_record_as_they_stand(self):
        # RetroDECK's own primehack keys a record filed under primehack, not
        # the wii the table reaches from it, and a name added to a catalogue by
        # hand keys only itself.
        keys = atlas.RetroDeck._record_keys  # pyright: ignore[reportPrivateUsage]
        assert keys(("retrodeck", "primehack")) == ("primehack",)
        assert keys(("esde", "gbh")) == ("gbh",)

    def test_another_source_keys_the_es_de_names_the_table_reaches(self):
        keys = atlas.RetroDeck._record_keys  # pyright: ignore[reportPrivateUsage]
        assert keys(("libretro", "Nintendo - Game Boy Advance")) == ("gba",)
        assert keys(("libretro", "Nintendo - Game Boy")) == ("gb", "sgb")  # each a narrowMatch
        assert keys(("romm", "ti-83")) == ()

    def test_an_asked_es_de_pair_keys_its_own_name(self):
        # Asked on a bare RetroArch, ES-DE's gb resolves to libretro's Game Boy,
        # whose ES-DE names are gb and sgb; the asked pair keys gb alone.
        keys = atlas.RetroDeck._record_keys  # pyright: ignore[reportPrivateUsage]
        assert keys(("libretro", "Nintendo - Game Boy"), (("esde", "gb", None),)) == ("gb",)
