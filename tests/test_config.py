"""A deployment as a YAML file (``docs/kernel.md``, CONFIG-1 to CONFIG-13)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from kernel_plugins import EVENTS, Desk, DeskPlugin, Kind, Store, StoreConfig, StorePlugin, Wide, WideConfig

from firebox import GRACE, BadEntry, Entry, GroupOf, Kernel, Unmet, laid_over, load, member, patched, plugins, read, resolve
import yaml

from firebox.__main__ import kernel_of, main, written_back

ROOT = """
# A list of entries: an id, the name of the plugin, and its settings.
- id: store
  name: kernel_plugins:StorePlugin
  config:
    path: data/store.db
    cache: {size: 10, ttl: 60}
    tags: [a, b]
- id: desk
  name: kernel_plugins:DeskPlugin
"""


def written(folder: Path, name: str, text: str) -> Path:
    path = folder / name
    path.write_text(text)
    return path


def test_config_1_a_deployment_is_a_list_of_entries(tmp_path: Path) -> None:
    entries = read(written(tmp_path, "firebox.yml", ROOT))
    assert entries == [
        Entry(id="store", name="kernel_plugins:StorePlugin", config={"path": "data/store.db", "cache": {"size": 10, "ttl": 60}, "tags": ["a", "b"]}),
        Entry(id="desk", name="kernel_plugins:DeskPlugin"),
    ]
    # A file with nothing in it, or an empty list, has no entry.
    assert read(written(tmp_path, "empty.yml", "# nothing\n")) == [] and read(written(tmp_path, "list.yml", "[]\n")) == []
    for text, said in (
        ("store: {}\n", "is not a list of entries"),
        ("- name: x\n", "id"),
        ("- id: a\n  plugin: x\n", "plugin"),
        ("- id: a\n- id: a\n", "has the id 'a' twice"),
        ("- id: ''\n", "id"),
    ):
        with pytest.raises(BadEntry, match=said):
            read(written(tmp_path, "bad.yml", text))


def test_config_2_a_patch_changes_an_entry_by_its_id_and_adds_one_with_a_new_id(tmp_path: Path) -> None:
    root = read(written(tmp_path, "firebox.yml", ROOT))
    patch = read(
        written(
            tmp_path,
            "machine.yml",
            """
- id: store
  config:
    path: /var/store.db
    cache: {size: 99}
    tags: [c]
- id: bell
  name: kernel_plugins:DeskPlugin
  disabled: true
""",
        )
    )
    after = patched(root, patch)
    assert [entry.id for entry in after] == ["store", "desk", "bell"]
    # The name stays, an object is laid over member by member, and a list takes the place of the list.
    assert after[0] == Entry(id="store", name="kernel_plugins:StorePlugin", config={"path": "/var/store.db", "cache": {"size": 99, "ttl": 60}, "tags": ["c"]})
    assert after[1] == root[1] and after[2].disabled is True
    assert laid_over({"a": {"b": 1, "c": 2}, "d": [1]}, {"a": {"b": 3}, "d": [2], "e": None}) == {"a": {"b": 3, "c": 2}, "d": [2], "e": None}
    # A patch can name another plugin for an id, and can disable an entry.
    again = patched(after, [Entry(id="desk", name="kernel_plugins:StorePlugin"), Entry(id="store", disabled=True)])
    assert again[1].name == "kernel_plugins:StorePlugin" and again[0].disabled is True and again[0].config == after[0].config
    # The settings stay under a patch that gives another name: a member of the plugin before is enough to refuse the entry.
    swapped = patched(root, [Entry(id="store", name="kernel_plugins:DeskPlugin")])
    assert swapped[0].config == root[0].config
    with pytest.raises(BadEntry, match="the settings of 'store' .* do not fit"):
        plugins(swapped)
    # What a deployment does instead: the entry is disabled, and another id has the other plugin.
    instead = plugins(patched(root, [Entry(id="store", disabled=True), Entry(id="till", name="kernel_plugins:DeskPlugin")]))
    assert list(instead) == ["desk", "till"]


def test_config_3_the_patch_beside_the_root_is_laid_over_it_and_then_each_patch_that_is_named(tmp_path: Path) -> None:
    root = written(tmp_path, "firebox.yml", ROOT)
    assert load(root)[0].config["path"] == "data/store.db"
    written(tmp_path, "firebox.patch.yml", "- id: store\n  config: {path: beside.db}\n")
    assert load(root)[0].config["path"] == "beside.db"
    overlay = written(tmp_path, "overlay.yml", "- id: store\n  config: {path: overlay.db}\n")
    last = written(tmp_path, "last.yml", "- id: store\n  config: {cache: {ttl: 1}}\n")
    assert load(root, overlay, last)[0].config == {"path": "overlay.db", "cache": {"size": 10, "ttl": 1}, "tags": ["a", "b"]}
    with pytest.raises(FileNotFoundError):
        load(root, tmp_path / "nowhere.yml")


def test_config_4_a_name_is_a_plugin_by_its_module_or_by_an_entry_point() -> None:
    assert resolve("kernel_plugins:StorePlugin") is StorePlugin and StorePlugin.Config is StoreConfig
    # The settings of a plugin are the ones that its class is written with, also through a base of several plugins.
    assert Kind.Config is StoreConfig and Wide.Config is WideConfig and Wide().config.width == 1

    class Plain(Kind):
        """A plugin of that base which names no settings has the base's."""

    assert Plain.Config is StoreConfig and Plain().config.path == "store.db"
    # A short name is an entry point of the group ``firebox.plugins``: firebox's own is ``group``.
    assert resolve("group") is GroupOf
    # ``module:name`` names any member of a module: a plugin's settings name a function so.
    assert member("kernel_plugins:a_function")() == "called"
    for name, said in (("kernel_plugins", "is not of the form module:name"), ("kernel_plugins:", "is not of the form"), ("kernel_plugins:nothing", "there is no 'kernel_plugins:nothing'")):
        with pytest.raises(BadEntry, match=said):
            member(name)
    for name, said in (
        ("kernel_plugins:Nothing", "there is no plugin 'kernel_plugins:Nothing'"),
        ("no_such_module:Thing", "there is no plugin 'no_such_module:Thing'"),
        ("kernel_plugins:NotAPlugin", "'kernel_plugins:NotAPlugin' is not a plugin"),
        ("kernel_plugins:Store", "is not a plugin"),
        # Other packages add their plugins to the group: which there are is not this project's to say, but `group` is its own.
        ("nothing-of-that-name", r"there is no plugin 'nothing-of-that-name': the entry points of 'firebox.plugins' are .*\bgroup\b"),
    ):
        with pytest.raises(BadEntry, match=said):
            resolve(name)


async def test_config_5_each_entry_is_a_plugin_with_its_settings_and_a_disabled_one_is_not_mounted(tmp_path: Path) -> None:
    made = plugins(read(written(tmp_path, "firebox.yml", ROOT)))
    assert list(made) == ["store", "desk"] and isinstance(made["store"], StorePlugin) and isinstance(made["desk"], DeskPlugin)
    assert made["store"].config == StoreConfig(path="data/store.db", cache={"size": 10, "ttl": 60}, tags=["a", "b"])
    # A path in the settings is taken from the root of the kernel.
    EVENTS.clear()
    async with Kernel(made, root=tmp_path) as kernel:
        assert kernel.get(Store).path == str(tmp_path / "data/store.db")
    assert EVENTS == ["store mounted", "desk mounted", "desk unmounted", "store unmounted"]
    # Settings that the plugin does not have, an entry that names no plugin, and one that is disabled.
    for patch, said in (
        ([Entry(id="store", config={"colour": "red"})], "the settings of 'store' .* do not fit"),
        ([Entry(id="store", config={"cache": {"size": "big"}})], "the settings of 'store'"),
        ([Entry(id="bell")], "the entry 'bell' names no plugin"),
    ):
        with pytest.raises(BadEntry, match=said):
            plugins(patched(read(tmp_path / "firebox.yml"), patch))
    without = plugins(patched(read(tmp_path / "firebox.yml"), [Entry(id="store", disabled=True)]))
    assert list(without) == ["desk"]
    with pytest.raises(Unmet, match="'desk' needs Store"):
        Kernel(without).order()


def test_config_6_the_commands_plan_and_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Listed with the one that needs the other first.
    root = written(tmp_path, "firebox.yml", "- id: desk\n  name: kernel_plugins:DeskPlugin\n- id: store\n  name: kernel_plugins:StorePlugin\n")
    assert main(["plan", str(root)]) == 0
    # Each plugin's settings are printed under it, as its settings class validated them.  A plugin without settings has none.
    assert capsys.readouterr().out.splitlines() == [
        "store: StorePlugin, needs nothing, provides Store",
        "    path: store.db",
        "    cache: {}",
        "    tags: []",
        "desk: DeskPlugin, needs Store, provides Desk",
    ]
    # So ``plan`` shows what a patch changed.
    moved = written(tmp_path, "moved.yml", "- id: store\n  config: {path: moved.db, tags: [a, b]}\n")
    assert main(["plan", str(root), "--patch", str(moved)]) == 0
    assert capsys.readouterr().out.splitlines()[1:6] == ["    path: moved.db", "    cache: {}", "    tags:", "    - a", "    - b"]
    patch = written(tmp_path, "off.yml", "- id: store\n  disabled: true\n")
    # A plugin that would wait is listed all the same, and what it waits for is said.  With --strict that is an error,
    # for ``plan`` and for ``run``: the run ends, and says which plugin is not active and why.
    assert main(["plan", str(root), "--patch", str(patch)]) == 0
    planned = capsys.readouterr()
    assert planned.out.splitlines() == ["desk: DeskPlugin, needs Store, provides Desk"] and planned.err.splitlines() == ["would wait: 'desk' needs Store, and no plugin provides it"]
    assert main(["plan", str(root), "--patch", str(patch), "--strict"]) == 1
    capsys.readouterr()
    assert main(["run", str(root), "--patch", str(patch), "--strict"]) == 1
    assert "NotActive: not every plugin is active: 'desk' waits for Store" in capsys.readouterr().err
    # A run lasts until it is ended.  Here a plugin ends it when its work is done: everything is unmounted, and the status is 0.
    EVENTS.clear()
    three = written(tmp_path, "three.yml", "- id: desk\n  name: kernel_plugins:DeskPlugin\n- id: store\n  name: kernel_plugins:StorePlugin\n- id: brief\n  name: kernel_plugins:BriefPlugin\n")
    assert main(["run", str(three)]) == 0
    assert EVENTS == ["store mounted", "desk mounted", "desk unmounted", "store unmounted"]
    capsys.readouterr()
    assert main(["plan", str(tmp_path / "nowhere.yml")]) == 1 and "FileNotFoundError" in capsys.readouterr().err


async def test_config_7_a_path_in_the_settings_is_taken_from_the_directory_of_the_root_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "deployment").mkdir()
    (tmp_path / "elsewhere").mkdir()
    root = written(tmp_path / "deployment", "firebox.yml", "- id: store\n  name: kernel_plugins:StorePlugin\n  config: {path: data/store.db}\n")
    # Wherever the command is run from.
    monkeypatch.chdir(tmp_path / "elsewhere")
    kernel = kernel_of("../deployment/firebox.yml", [])
    assert kernel.root == root.parent.resolve()
    async with kernel:
        assert kernel.get(Store).path == str(root.parent.resolve() / "data/store.db")
    # The grace of the command is the kernel's; with none given it is ten seconds.
    assert kernel.grace == GRACE == 10.0 and kernel_of("../deployment/firebox.yml", [], 2.5).grace == 2.5
    assert main(["plan", "../deployment/firebox.yml", "--grace", "2.5"]) == 0


def test_config_8_run_ends_the_process_when_a_task_ignores_cancellation(tmp_path: Path) -> None:
    here = Path(__file__).parent
    environment = os.environ | {"PYTHONPATH": os.pathsep.join([str(here.parent / "src"), str(here)])}

    def run(text: str, *more: str) -> subprocess.CompletedProcess[str]:
        root = written(tmp_path, "firebox.yml", text)
        # Without the exit the process would wait for the stubborn task for ever: the time limit makes that a failure.
        return subprocess.run([sys.executable, "-m", "firebox", "run", str(root), "--grace", "0.1", *more], env=environment, capture_output=True, text=True, timeout=30)

    ended = run("- id: stubborn\n  name: kernel_plugins:StubbornPlugin\n- id: brief\n  name: kernel_plugins:BriefPlugin\n")
    assert ended.returncode == 1
    # Everything was unmounted first, and the command says why it ends the process.
    assert ended.stdout.splitlines() == ["brief unmounted", "stubborn unmounted"]
    assert "the task of 'stubborn' did not end when it was cancelled" in ended.stderr
    assert ended.stderr.splitlines()[-1] == "python -m firebox: ending the process, because these tasks did not end when they were cancelled: stubborn"
    # An error that stopped the kernel is still reported, before that line.  A task's error stops a strict run.
    failed = run("- id: stubborn\n  name: kernel_plugins:StubbornPlugin\n- id: failing\n  name: kernel_plugins:FailingPlugin\n", "--strict")
    assert failed.returncode == 1 and failed.stderr.splitlines()[-2:] == [
        "ValueError: broken",
        "python -m firebox: ending the process, because these tasks did not end when they were cancelled: stubborn",
    ]


def test_config_9_run_applies_the_deployment_file_again_on_a_hangup(tmp_path: Path) -> None:
    if not hasattr(signal, "SIGHUP"):
        pytest.skip("this platform has no SIGHUP")
    here = Path(__file__).parent
    environment = os.environ | {"PYTHONPATH": os.pathsep.join([str(here.parent / "src"), str(here)])}
    trace = tmp_path / "trace.txt"
    trace.write_text("")

    def says(id: str, word: str) -> str:
        return f"- id: {id}\n  name: kernel_plugins:SaysPlugin\n  config: {{word: {word}, file: {trace}}}\n"

    def lines() -> list[str]:
        return trace.read_text().splitlines()

    def until(expected: list[str]) -> None:
        # The limit makes a deployment that does not react a failure, and not a hang.
        deadline = time.monotonic() + 20
        while lines() != expected:
            assert time.monotonic() < deadline, lines()
            time.sleep(0.02)

    root = written(tmp_path, "firebox.yml", says("a", "one"))
    log = tmp_path / "log.txt"

    def logged(text: str) -> None:
        deadline = time.monotonic() + 20
        while text not in log.read_text():
            assert time.monotonic() < deadline, log.read_text()
            time.sleep(0.02)

    with log.open("w") as errors:
        process = subprocess.Popen([sys.executable, "-m", "firebox", "run", str(root)], env=environment, stdout=subprocess.DEVNULL, stderr=errors)
    try:
        until(["a says one"])
        # Other settings for one plugin, and a new plugin: the first is replaced and the second is added.
        root.write_text(says("a", "two") + says("b", "hi"))
        process.send_signal(signal.SIGHUP)
        until(["a says one", "a unmounted", "a says two", "b says hi"])
        logged("the deployment file was applied: added b; replaced a")
        # A file that is wrong changes nothing.
        root.write_text("- id: a\n  name: kernel_plugins:NoSuchPlugin\n")
        process.send_signal(signal.SIGHUP)
        logged("the deployment file was not applied: BadEntry")
        # The next file takes one plugin away.
        root.write_text(says("a", "two"))
        process.send_signal(signal.SIGHUP)
        until(["a says one", "a unmounted", "a says two", "b says hi", "b unmounted"])
        logged("the deployment file was applied: removed b")
        process.send_signal(signal.SIGINT)
        process.wait(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert process.returncode == 0 and lines()[-1] == "a unmounted"


def test_config_11_an_entry_carries_metadata_for_its_use_of_a_service(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = written(
        tmp_path,
        "firebox.yml",
        "- id: store\n  name: kernel_plugins:StorePlugin\n"
        "- id: desk\n  name: kernel_plugins:DeskPlugin\n  intercept:\n    kernel_plugins:Store: {readonly: true, limit: 1}\n",
    )
    # The service is named by its type, as a plugin is: the plugin of the entry carries the metadata under that type.
    made = plugins(load(root))
    assert made["desk"].intercept == {Store: {"readonly": True, "limit": 1}} and made["store"].intercept == {}
    # A patch lays its metadata over the entry's, member by member.
    patch = written(tmp_path, "more.yml", "- id: desk\n  intercept:\n    kernel_plugins:Store: {limit: 5}\n")
    assert plugins(load(root, patch))["desk"].intercept == {Store: {"readonly": True, "limit": 5}}
    # ``plan`` prints it under the plugin.
    assert main(["plan", str(root)]) == 0
    assert "    intercept kernel_plugins:Store: {'readonly': True, 'limit': 1}" in capsys.readouterr().out.splitlines()
    # What is named must be a type that is there.
    for name, said in (("kernel_plugins:Nowhere", "there is no 'kernel_plugins:Nowhere'"), ("kernel_plugins:EVENTS", "is not a type"), ("Store", "is not of the form module:name")):
        wrong = written(tmp_path, "wrong.yml", f"- id: desk\n  name: kernel_plugins:DeskPlugin\n  intercept:\n    {name}: {{}}\n")
        with pytest.raises(BadEntry, match=said):
            plugins(load(wrong))


def test_config_12_run_writes_what_a_plugin_changed_of_its_own_entry_into_the_patch_beside_the_root(tmp_path: Path) -> None:
    # Written down by hand: new settings for a plugin, and for a plugin inside a group; a plugin that took itself out.
    root = tmp_path / "shop.yml"
    assert written_back(root, "store", StoreConfig(path="other.db")) == tmp_path / "shop.patch.yml"
    written_back(root, "acme/eu/store", StoreConfig(path="eu.db"))
    written_back(root, "desk", None)
    assert yaml.safe_load((tmp_path / "shop.patch.yml").read_text()) == [
        {"id": "store", "config": {"path": "other.db", "cache": {}, "tags": []}},
        {"id": "acme", "config": {"entries": [{"id": "eu", "config": {"entries": [{"id": "store", "config": {"path": "eu.db", "cache": {}, "tags": []}}]}}]}},
        {"id": "desk", "disabled": True},
    ]
    # A plugin inside a group is written under the group's entries, and a patch changes that one entry of the group:
    # the other entries of the group stay as the root file has them.
    grouped = written(
        tmp_path,
        "grouped.yml",
        "- id: acme\n  name: group\n  config:\n    entries:\n"
        "      - {id: store, name: \"kernel_plugins:StorePlugin\", config: {path: a.db}}\n"
        "      - {id: desk, name: \"kernel_plugins:DeskPlugin\"}\n",
    )
    written_back(grouped, "acme/store", StoreConfig(path="revised.db"))
    inner = plugins(load(grouped))["acme"].declared_group(tmp_path)
    assert inner is not None and sorted(inner[0]) == ["desk", "store"] and inner[0]["store"].config.model_dump()["path"] == "revised.db"
    # Settings that are written later take the place of the ones before, and a plugin that has settings again is not disabled.
    written_back(root, "desk", StoreConfig(path="desk.db"))
    assert yaml.safe_load((tmp_path / "shop.patch.yml").read_text())[2] == {"id": "desk", "config": {"path": "desk.db", "cache": {}, "tags": []}}

    # ``run`` does it for a plugin that revises its own entry while the deployment runs.
    here = Path(__file__).parent
    environment = os.environ | {"PYTHONPATH": os.pathsep.join([str(here.parent / "src"), str(here)])}
    trace = tmp_path / "trace.txt"
    trace.write_text("")

    def revises(id: str, word: str) -> str:
        return f"- id: {id}\n  name: kernel_plugins:RevisesPlugin\n  config: {{word: {word}, file: {trace}}}\n"

    deployment = written(tmp_path, "firebox.yml", revises("a", "one") + revises("b", "bye") + revises("c", "stay"))
    process = subprocess.Popen([sys.executable, "-m", "firebox", "run", str(deployment)], env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 20
        while sorted(trace.read_text().splitlines()) != ["a says one", "a says two", "b says bye", "c says stay"] or not (tmp_path / "firebox.patch.yml").is_file():
            assert time.monotonic() < deadline, trace.read_text()
            time.sleep(0.02)
        time.sleep(0.2)
        process.send_signal(signal.SIGINT)
        _, said = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 0, said
    kept = {entry["id"]: entry for entry in yaml.safe_load((tmp_path / "firebox.patch.yml").read_text())}
    assert kept == {"a": {"id": "a", "config": {"word": "two", "file": str(trace)}}, "b": {"id": "b", "disabled": True}}
    assert "'a' revised its settings: written to" in said and "'b' disabled itself: written to" in said
    # The next start reads the patch: the plugin has the settings that it gave itself, and the other is not mounted.
    again = plugins(load(deployment))
    assert sorted(again) == ["a", "c"] and again["a"].config.model_dump() == {"word": "two", "file": str(trace)}


def test_config_13_an_entry_names_the_realms_of_its_services(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = written(
        tmp_path,
        "firebox.yml",
        "- id: store\n  name: kernel_plugins:StorePlugin\n  isolate:\n    kernel_plugins:Store: eu\n"
        "- id: desk\n  name: kernel_plugins:DeskPlugin\n  isolate:\n    kernel_plugins:Store: eu\n    kernel_plugins:Desk: true\n"
        "- id: acme\n  name: group\n  isolate: true\n  config:\n    entries:\n      - {id: store, name: \"kernel_plugins:StorePlugin\"}\n",
    )
    made = plugins(load(root))
    # A service is named by its type; ``true`` is a realm of the entry's own, and a string the realm of that name.
    assert made["store"].isolate == {Store: "eu"} and made["desk"].isolate == {Store: "eu", Desk: True}
    # On a group, ``true`` in place of the mapping isolates every service that the group provides.
    assert made["acme"].isolate is True
    # The two stores do not clash: one is in the realm ``eu`` and the other in the group's own.
    kernel = Kernel(made, root=tmp_path)
    kernel.check()
    # ``plan`` prints the realms under the plugin.
    assert main(["plan", str(root)]) == 0
    printed = capsys.readouterr().out.splitlines()
    assert "    isolate kernel_plugins:Store: eu" in printed and "    isolate kernel_plugins:Desk: a realm of its own" in printed
    assert "    isolate: every service that its group provides" in printed
    # A patch lays its realms over the entry's, and ``true`` for the whole entry takes the place of a mapping.
    patch = written(tmp_path, "more.yml", "- id: desk\n  isolate:\n    kernel_plugins:Store: us\n- id: store\n  isolate: true\n")
    patched_plugins = plugins(load(root, patch))
    assert patched_plugins["desk"].isolate == {Store: "us", Desk: True} and patched_plugins["store"].isolate is True
    # Without the realms, the group's store and the top's are two providers of one service.
    plain = written(tmp_path, "plain.yml", "- id: store\n  name: kernel_plugins:StorePlugin\n- id: acme\n  name: group\n  config:\n    entries:\n      - {id: store, name: \"kernel_plugins:StorePlugin\"}\n")
    assert main(["plan", str(plain)]) == 1 and "Clash: 'store' and 'acme/store' both provide Store" in capsys.readouterr().err
    with pytest.raises(BadEntry, match="under 'isolate' of the entry 'desk', is not a type"):
        plugins(load(written(tmp_path, "wrong.yml", "- id: desk\n  name: kernel_plugins:DeskPlugin\n  isolate:\n    kernel_plugins:EVENTS: true\n")))


def test_config_14_run_unmounts_everything_on_a_signal_to_stop(tmp_path: Path) -> None:
    here = Path(__file__).parent
    environment = os.environ | {"PYTHONPATH": os.pathsep.join([str(here.parent / "src"), str(here)])}
    for number, sent in enumerate((signal.SIGTERM, signal.SIGINT)):
        trace = tmp_path / f"trace{number}.txt"
        trace.write_text("")
        root = written(tmp_path, f"firebox{number}.yml", f"- id: a\n  name: kernel_plugins:SaysPlugin\n  config: {{word: one, file: {trace}}}\n")
        process = subprocess.Popen([sys.executable, "-m", "firebox", "run", str(root)], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            # The limit makes a deployment that does not start a failure, and not a hang.
            deadline = time.monotonic() + 20
            while trace.read_text().splitlines() != ["a says one"]:
                assert time.monotonic() < deadline, trace.read_text()
                time.sleep(0.02)
            # A process manager stops a process with SIGTERM, and a person with Ctrl-C.  Both end the run: the task
            # is asked to end, the plugin is unmounted, and the status is 0.
            process.send_signal(sent)
            assert process.wait(timeout=20) == 0
            assert trace.read_text().splitlines() == ["a says one", "a unmounted"]
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=20)
