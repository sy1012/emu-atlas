"""Hold the CLI to the vector corpus — its stdout is the contract, byte for byte.

The CLI promises no dialect of its own: what it prints for a question is the
same contract JSON the machines vectors pin. This runner proves it by driving
every vector through the CLI dispatch — argv built from the vector's query, a
fixture machine bound at the ``run()`` seam — and comparing the parsed stdout
against the vector's expected block with exact equality. A vector the library
runner asks and this runner cannot is an error, not a silent skip: the
library-only questions are named, so a question added tomorrow forces a CLI
decision instead of quietly never reaching the boundary.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import pytest

from atlas import CAVEAT_SYSTEM_PAIRS_CONFLICT, __version__
from atlas.cli import run
from atlas.installations import RETRODECK_JSON_SUFFIX
from atlas.machine import FixtureMachine
from tests.empty_home import assert_nothing_the_empty_home_holds_is_detected
from tests.platform_projection import with_projected_resolutions, with_projected_translation
from tests.test_machine_vectors import fixture_machine, load_vectors

# expected key → the input key carrying its query (the library runner's own
# pairing, mirrored — tests/test_machine_vectors.py).
_QUERY_KEY = {
    "catalogue": "catalogue_query",
    "systems": "systems_query",
    "systems_for_platform": "platform_systems_query",
    "systems_for_platforms": "platform_pairs_query",
    "platform_ids": "platform_ids_query",
    "roots": "roots_query",
    "launchable": "launchable_query",
    "rom_location": "rom_location_query",
    "rom_locations": "rom_locations_query",
    "aggregate": "aggregate_query",
    "savefile_location": "savefile_query",
    "savestate_location": "savestate_query",
    "screenshot_location": "screenshot_query",
    "firmware": "firmware_query",
    "identification": "identify_query",
    "texture_pack_location": "texture_query",
    "soft_patch_candidates": "soft_patch_query",
    "mod_location": "mod_query",
    "launch_command": "launch_command_query",
    "extra_content_folders": "extra_content_query",
    "package_install_command": "package_install_query",
    "save_portability": "save_portability_query",
}

# Questions the corpus asks that the CLI deliberately does not carry: the
# entry routes need a catalogue entry named on the command line, which is a
# design of its own (issue #196 scopes it out). Naming them here is the
# tripwire — an expected key in neither map fails the run below.
_LIBRARY_ONLY = {
    "entry_savefile_location",
    "entry_savestate_location",
    "entry_texture_pack_location",
    "entry_mod_location",
}


def _flag(name: str, value) -> list[str]:
    return [] if value is None else [name, str(value)]


def _pair_flag(pair: list[str]) -> str:
    """A vector's [source, key] or [source, key, version] as the CLI's SOURCE:KEY[@VERSION]."""
    return f"{pair[0]}:{pair[1]}" + (f"@{pair[2]}" if len(pair) == 3 else "")


def _system_argv(system, *, flag: bool = False) -> list[str]:
    """A vector's system as the CLI spells it (#784 D49): a bare name as SYSTEM (or ``--system``), pairs as ``--pair``."""
    if isinstance(system, str):
        return ["--system", system] if flag else [system]
    pairs = [system] if isinstance(system[0], str) else system
    return [part for pair in pairs for part in ("--pair", _pair_flag(pair))]


def _firmware_argv(query) -> list[str]:
    """The CLI spelling of the firmware question, whose kind names the command."""
    flags = (
        (["--verify"] if query.get("verify") else [])
        + _flag("--cwd", query.get("cwd"))
        + _flag("--content", query.get("content_path"))
    )
    kind = query["kind"]
    if kind == "core":
        return ["firmware-for-core", "--core", query["core_so"]] + flags
    if kind == "system":
        return ["firmware-for-system", *_system_argv(query["system"], flag=True)] + flags
    return ["firmware-inventory"] + flags


_PLACEMENT_QUESTIONS = (
    "savefile_location",
    "savestate_location",
    "screenshot_location",
    "texture_pack_location",
    "mod_location",
)


def _placement_argv(question: str, query) -> list[str]:
    """The CLI spelling of one placement question, selector not included."""
    return (
        [question.replace("_", "-")]
        + _flag("--content", query.get("content_path"))
        + _flag("--core", query.get("core_so"))
        + (_system_argv(query["system"], flag=True) if "system" in query else [])
        + _flag("--cwd", query.get("cwd"))
        + _flag("--appendconfig", query.get("appendconfig"))
    )


def _entry_content_argv(question: str, query) -> list[str]:
    """The CLI spelling of a question about one entry and, where it names one, a content path."""
    return (
        [question.replace("_", "-"), *_system_argv(query["system"])]
        + _flag("--content", query.get("content_path"))
        + _flag("--label", query.get("label"))
    )


def _question_argv(question: str, query) -> list[str]:
    """The CLI spelling of one question, selector not included."""
    if question in _PLACEMENT_QUESTIONS:
        return _placement_argv(question, query)
    if question == "soft_patch_candidates":
        return ["soft-patch-candidates", query["content_path"]] + _flag("--core", query.get("core_so"))
    if question in ("systems", "roots", "rom_locations"):
        return [question.replace("_", "-")]
    if question == "systems_for_platform":
        return ["systems-for-platform", query["vocabulary"], query["value"]]
    if question == "systems_for_platforms":
        return ["systems-for-platforms"] + [part for pair in query["pairs"] for part in ("--pair", _pair_flag(pair))]
    if question == "platform_ids":
        return ["platform-ids", *_system_argv(query["system"])]
    # "catalogue" is the expected block's name for the question, "emulators_for"
    # the aggregate query's — one spelling answers both.
    if question in ("emulators_for", "catalogue"):
        return ["emulators-for", *_system_argv(query["system"])] + _flag("--content", query.get("content_path"))
    if question == "rom_location":
        return ["rom-location", *_system_argv(query["system"])]
    if question == "launchable":
        return ["launchable", *_system_argv(query["system"]), query["content_path"]] + _flag("--label", query.get("label"))
    if question == "launch_command":
        return ["launch-command", *_system_argv(query["system"], flag=True), "--content", query["content_path"]] + _flag(
            "--label", query.get("label")
        )
    if question in ("extra_content_folders", "package_install_command"):
        return _entry_content_argv(question, query)
    if question == "save_portability":
        return (
            ["save-portability", *_system_argv(query["system"]), "--source", query["source"], "--target", query["target"]]
            + _flag("--content", query.get("content_path"))
            + _flag("--cwd", query.get("cwd"))
            + _flag("--appendconfig", query.get("appendconfig"))
        )
    if question == "firmware":
        return _firmware_argv(query)
    if question == "identification":
        return (
            ["identify-firmware"]
            + _flag("--md5", query.get("md5"))
            + _flag("--sha1", query.get("sha1"))
            + _flag("--size", query.get("size"))
        )
    raise AssertionError(f"no CLI spelling for question {question!r}")


def _argv_for(key: str, query, expected, name: str) -> list[str]:
    """argv asking what the vector's expected block asks, selector included.

    The library runner's selector semantics carry over exactly: an explicit
    ``installation`` picks the first handle of that kind, no selector means
    the first detected handle — whose kind names the same handle, so the CLI's
    ``--installation`` reaches it. The ``aggregate`` family is the flagless
    form and stays without a selector.
    """
    if key == "aggregate":
        return _question_argv(query["question"], query)
    selector = query.get("installation")
    if selector is None:
        installations = expected["installations"]
        assert installations, f"{name}: expected.{key} needs a detected installation to answer"
        selector = installations[0]["kind"]
    return _question_argv(key, query) + ["--installation", selector]


# The platform answers carry a translation, and every answer to a question that
# names a system its resolution's, which the vectors assert in their projection
# (vectors/README.md); the CLI prints the full contract.
_PROJECTED = frozenset({"systems_for_platform", "systems_for_platforms", "platform_ids"})


@pytest.mark.parametrize("vector", list(load_vectors()))
def test_the_cli_answers_every_vector_byte_for_byte(vector, capsys):
    inp = vector["input"]
    expected = vector["expected"]
    name = vector["name"]
    rationale = vector.get("rationale", name)
    machine = fixture_machine(inp)

    exit_code = run(["detect"], home=inp["home"], machine=machine)
    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == expected["installations"], rationale

    for key, expectation in expected.items():
        if key == "installations" or key in _LIBRARY_ONLY:
            continue
        assert key in _QUERY_KEY, (
            f"{name}: the CLI conformance runner cannot ask expected.{key} — "
            f"give it a CLI spelling or name it library-only"
        )
        argv = _argv_for(key, inp[_QUERY_KEY[key]], expected, name)
        exit_code = run(argv, home=inp["home"], machine=machine)
        out = capsys.readouterr().out
        assert exit_code == 0, f"{name}: {argv} exited {exit_code}"
        answer = with_projected_resolutions(json.loads(out))
        if key in _PROJECTED:
            answer = with_projected_translation(answer)
        assert answer == expectation, rationale


class TestTheExitCodeSeparatesAnsweringFromAsking:
    """0 is an answer — unresolved and empty included; 2 is an unaskable question."""

    def test_an_empty_machine_still_answers(self, capsys):
        exit_code = run(["systems"], home="/home/deck", machine=FixtureMachine({}))
        assert exit_code == 0
        assert json.loads(capsys.readouterr().out) == []

    def test_a_kind_this_machine_does_not_have_cannot_be_asked(self, capsys):
        exit_code = run(
            ["systems", "--installation", "retrodeck"],
            home="/home/deck",
            machine=FixtureMachine({}),
        )
        captured = capsys.readouterr()
        assert exit_code == 2
        assert captured.out == ""
        assert "retrodeck" in captured.err

    def test_roots_is_asked_of_a_named_installation_only(self):
        # Not on the protocol, so never put to every installation: without a
        # selector there is no question to answer.
        machine = FixtureMachine({})
        with pytest.raises(SystemExit) as excinfo:
            run(["roots"], home="/home/deck", machine=machine)
        assert excinfo.value.code == 2

    def test_roots_of_a_kind_that_does_not_answer_it_is_a_usage_error(self, capsys):
        argv = ["roots", "--installation", "bare_retroarch_flatpak"]
        machine = FixtureMachine({})
        with pytest.raises(SystemExit) as excinfo:
            run(argv, home="/home/deck", machine=machine)
        assert excinfo.value.code == 2
        assert "bare_retroarch_flatpak" in capsys.readouterr().err

    def test_roots_of_a_kind_this_machine_does_not_have_cannot_be_asked(self, capsys):
        exit_code = run(
            ["roots", "--installation", "emudeck"], home="/home/deck", machine=FixtureMachine({})
        )
        captured = capsys.readouterr()
        assert exit_code == 2
        assert captured.out == ""
        assert "emudeck" in captured.err

    def test_an_unknown_question_is_a_usage_error(self):
        machine = FixtureMachine({})
        with pytest.raises(SystemExit) as excinfo:
            run(["no-such-question"], home="/home/deck", machine=machine)
        assert excinfo.value.code == 2

    @pytest.mark.parametrize("value", ["launch", ""])
    @pytest.mark.parametrize(
        "question",
        [
            ["savefile-location"],
            ["savestate-location"],
            ["firmware-for-core", "--core", "mgba_libretro.so"],
            ["firmware-for-system", "--system", "xbox"],
            ["firmware-inventory"],
        ],
    )
    def test_a_working_folder_that_is_not_absolute_is_a_usage_error(self, question, value, capsys):
        machine = FixtureMachine({})
        with pytest.raises(SystemExit) as excinfo:
            run([*question, "--cwd", value], home="/home/deck", machine=machine)
        assert excinfo.value.code == 2
        assert f"cwd must be an absolute path, got {value!r}" in capsys.readouterr().err

    def test_the_home_flag_wins_over_the_binding(self, capsys):
        marker = {f"/elsewhere/{RETRODECK_JSON_SUFFIX}": "{}"}
        exit_code = run(
            ["detect", "--home", "/elsewhere"],
            home="/home/deck",
            machine=FixtureMachine(marker),
        )
        assert exit_code == 0
        detected = json.loads(capsys.readouterr().out)
        assert [installation["kind"] for installation in detected] == ["retrodeck"]


def test_the_version_flag_answers_the_package_version(capsys):
    """``--version`` is an answer: the bare version string on stdout, exit 0."""
    machine = FixtureMachine({})
    with pytest.raises(SystemExit) as excinfo:
        run(["--version"], home="/home/deck", machine=machine)
    assert excinfo.value.code == 0
    assert capsys.readouterr().out.strip() == __version__


def test_python_dash_m_atlas_speaks_from_a_real_machine(tmp_path):
    """The ``python -m atlas`` wiring, end to end: real machine, empty home, nothing it holds detected."""
    completed = subprocess.run(
        [sys.executable, "-m", "atlas", "detect", "--home", str(tmp_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0
    assert_nothing_the_empty_home_holds_is_detected(json.loads(completed.stdout), str(tmp_path))


def _system_pairs_vector(name: str) -> dict[str, Any]:
    """One vector of vectors/machines/system-pairs.json, by name."""
    return next(v for v in load_vectors() if v.values[0]["name"] == name).values[0]  # type: ignore[index]


class TestASystemIsANameOrPairs:
    """``SYSTEM`` for a bare name, ``--pair SOURCE:KEY[@VERSION]`` for pairs, repeatable; never both (#784 D49)."""

    VECTOR = "a-pair-in-another-source-goes-through-the-table"

    def _ask(self, argv: list[str], capsys) -> dict[str, Any]:
        vector = _system_pairs_vector(self.VECTOR)
        exit_code = run([*argv, "--installation", "retrodeck"], home=vector["input"]["home"],
                        machine=fixture_machine(vector["input"]))
        assert exit_code == 0
        return json.loads(capsys.readouterr().out)

    def test_a_pair_names_the_system_through_the_table(self, capsys):
        answer = self._ask(["emulators-for", "--pair", "libretro:Nintendo - Game Boy Advance"], capsys)
        assert answer["resolution"]["system"] == {"source": "esde", "key": "gba"}
        assert [entry["label"] for entry in answer["entries"]] == ["mGBA"]

    def test_repeated_pairs_are_asked_together(self, capsys):
        answer = self._ask(
            ["emulators-for", "--pair", "libretro:Nintendo - Game Boy Advance", "--pair", "romm:psx"], capsys
        )
        assert answer["resolution"]["system"] is None
        assert [c["code"] for c in answer["caveats"]] == [CAVEAT_SYSTEM_PAIRS_CONFLICT]

    def test_a_bare_name_is_the_installations_own(self, capsys):
        answer = self._ask(["emulators-for", "gba"], capsys)
        assert answer["resolution"] == {
            "status": "resolved",
            "system": {"source": "esde", "key": "gba"},
            "relation": "exactMatch",
            "candidates": [],
            "translation": None,
        }

    @pytest.mark.parametrize(
        "argv",
        [
            ["emulators-for", "gba", "--pair", "romm:gba"],
            ["platform-ids", "gba", "--pair", "romm:gba"],
            ["rom-location", "gba", "--pair", "romm:gba"],
            ["launchable", "gba", "/roms/gba/Game.gba", "--pair", "romm:gba"],
            ["launch-command", "--system", "gba", "--pair", "romm:gba", "--content", "/roms/gba/Game.gba"],
            ["save-portability", "gba", "--pair", "romm:gba", "--source", "A", "--target", "B"],
            ["firmware-for-system", "--system", "gba", "--pair", "romm:gba"],
            ["savefile-location", "--system", "gba", "--pair", "romm:gba", "--core", "mgba_libretro.so"],
        ],
        ids=lambda argv: argv[0],
    )
    def test_a_name_and_a_pair_together_is_a_usage_error(self, argv, capsys):
        with pytest.raises(SystemExit) as excinfo:
            run(argv, home="/home/deck", machine=FixtureMachine({}))
        assert excinfo.value.code == 2
        assert "name the system once" in capsys.readouterr().err

    @pytest.mark.parametrize("argv", [["emulators-for"], ["firmware-for-system"]], ids=lambda argv: argv[0])
    def test_no_system_is_a_usage_error(self, argv, capsys):
        with pytest.raises(SystemExit) as excinfo:
            run(argv, home="/home/deck", machine=FixtureMachine({}))
        assert excinfo.value.code == 2
        assert "needs a system" in capsys.readouterr().err

    @pytest.mark.parametrize("pair", ["romm", "romm:", ":gba", "romm:gba@"])
    def test_a_pair_that_is_not_source_key_is_a_usage_error(self, pair):
        with pytest.raises(SystemExit) as excinfo:
            run(["emulators-for", "--pair", pair], home="/home/deck", machine=FixtureMachine({}))
        assert excinfo.value.code == 2
