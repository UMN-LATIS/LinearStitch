"""FocusStack failures must not silently produce incomplete cores."""

import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image

from linearstitch.config import Settings
from linearstitch.core import stacking


@pytest.fixture
def stack_job(tmp_path):
    core = tmp_path / "core with spaces"
    column = core / "col_0001"
    column.mkdir(parents=True)
    Image.new("RGB", (8, 8)).save(column / "001.JPG")
    settings = Settings(config_path=tmp_path / "config.ini")
    return core, settings


@pytest.mark.parametrize("failure", ["exit", "missing", "empty", "corrupt", "truncated"])
def test_failed_column_is_retried_and_logged(stack_job, monkeypatch, failure):
    core, settings = stack_job
    (core / "col_0001.jpg").write_bytes(b"previous run")
    messages = []
    outputs = []

    def run(command, *, stdout, stderr, shell):
        assert stderr == subprocess.STDOUT
        assert shell is False
        output = Path(next(arg[9:] for arg in command if arg.startswith("--output=")))
        outputs.append(output)
        stdout.write(b"stacker diagnostic\n")
        code = 0
        if len(outputs) == 1:
            if failure == "exit":
                code = 137
            elif failure == "empty":
                output.touch()
            elif failure == "corrupt":
                output.write_bytes(b"not a JPEG")
            elif failure == "truncated":
                Image.new("RGB", (8, 8)).save(output)
                output.write_bytes(output.read_bytes()[:-20])
        else:
            Image.new("RGB", (8, 8)).save(output)
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(stacking.subprocess, "run", run)
    stacking.stack_focus_stack(str(core), settings, echo=messages.append)

    assert len(outputs) == 2
    with Image.open(core / "col_0001.jpg") as image:
        image.load()
    assert any("Retrying" in message and "col_0001" in message for message in messages)
    log = (core / "_focus-stack.log").read_text()
    assert "stacker diagnostic" in log
    assert "attempt 1/2" in log and "attempt 2/2" in log
    assert f"Exit code: {137 if failure == 'exit' else 0}" in log
    assert all(not output.exists() for output in outputs)


@pytest.mark.parametrize("exit_code", [0, 137])
def test_exhausted_retries_reject_stale_output(stack_job, monkeypatch, exit_code):
    core, settings = stack_job
    existing = core / "col_0001.jpg"
    existing.write_bytes(b"previous run")
    run = Mock(return_value=subprocess.CompletedProcess("focus-stack", exit_code))
    monkeypatch.setattr(stacking.subprocess, "run", run)

    with pytest.raises(RuntimeError, match="col_0001"):
        stacking.stack_focus_stack(str(core), settings)

    assert run.call_count == 2
    assert existing.read_bytes() == b"previous run"
    assert "attempt 2/2" in (core / "_focus-stack.log").read_text()


@pytest.mark.parametrize("prune", [False, True])
def test_stacking_without_jpegs_is_an_explicit_failure(stack_job, prune):
    core, settings = stack_job
    (core / "col_0001" / "001.JPG").unlink()
    settings.values["PruneBeforeStacking"] = prune
    with pytest.raises(RuntimeError, match="No JPG inputs.*col_0001"):
        stacking.stack_focus_stack(str(core), settings)


@pytest.mark.parametrize("prune", [False, True])
@pytest.mark.parametrize("input_template", ["{{folderPath}}", '"{{folderPath}}"', '"{{folderPath}}/"*'])
def test_focus_stack_passes_explicit_jpegs(stack_job, monkeypatch, prune, input_template):
    core, settings = stack_job
    column = core / "col_0001"
    (column / "001.JPG").unlink()
    names = ["001 space.jpg", "002 & $literal.JPG", "003 mixed.JpG"]
    for size, name in enumerate(names, start=1):
        (column / name).write_bytes(b"x" * size)
    (column / "notes.txt").touch()
    (column / "directory.jpg").mkdir()
    settings.values["PruneBeforeStacking"] = prune
    settings.values["FocusStackInstall"] = r"C:\Program Files\FocusStack\focus-stack.exe"
    settings.values["FocusStackLaunchPath"] = (
        f'"{{{{Install}}}}" --output="{{{{outputPath}}}}" {input_template}'
    )
    commands = []

    def run(command, *, stdout, stderr, shell):
        assert shell is False
        assert isinstance(command, list)
        assert command[0] == settings.values["FocusStackInstall"]
        expected = names[1:] if prune else names
        assert command[2:] == [str(column / name) for name in expected]
        Image.new("RGB", (8, 8)).save(command[1][9:])
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(stacking.subprocess, "run", run)
    stacking.stack_focus_stack(str(core), settings)
    assert len(commands) == 1


def test_windows_launch_template_preserves_hardcoded_backslashes(stack_job, monkeypatch):
    core, settings = stack_job
    executable = r"\\server\Program Files\FocusStack\focus-stack.exe"
    settings.values["FocusStackLaunchPath"] = (
        f'"{executable}" --output="{{{{outputPath}}}}" {{{{folderPath}}}}'
    )
    windows_os = Mock(wraps=stacking.os)
    windows_os.name = "nt"
    monkeypatch.setattr(stacking, "os", windows_os)

    def run(command, *, stdout, stderr, shell):
        assert shell is False
        assert command[0] == executable
        assert command[2:] == [str(core / "col_0001" / "001.JPG")]
        Image.new("RGB", (8, 8)).save(command[1][9:])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(stacking.subprocess, "run", run)
    stacking.stack_focus_stack(str(core), settings)


def test_embedded_input_placeholder_is_rejected(stack_job, monkeypatch):
    core, settings = stack_job
    settings.values["FocusStackLaunchPath"] = '"{{Install}}" --inputs={{folderPath}}'
    run = Mock()
    monkeypatch.setattr(stacking.subprocess, "run", run)
    with pytest.raises(ValueError, match="separate argument"):
        stacking.stack_focus_stack(str(core), settings)
    run.assert_not_called()


@pytest.mark.parametrize("prune", [False, True])
def test_real_process_diagnostics_and_recovery(stack_job, tmp_path, prune):
    core, settings = stack_job
    (core / "col_0001" / "001.JPG").rename(core / "col_0001" / "001 & $literal.JPG")
    script = tmp_path / "fake stacker.py"
    script.write_text(
        "import pathlib, sys\n"
        "from PIL import Image\n"
        "output = pathlib.Path(sys.argv[1])\n"
        "marker = output.parent / 'attempted'\n"
        "print('stdout diagnostic', flush=True)\n"
        "print('stderr diagnostic', file=sys.stderr, flush=True)\n"
        "if not marker.exists():\n"
        "    marker.touch()\n"
        "    sys.exit(9)\n"
        "assert pathlib.Path(sys.argv[2]).name == '001 & $literal.JPG'\n"
        "Image.new('RGB', (8, 8)).save(output)\n"
    )
    settings.values["FocusStackInstall"] = sys.executable
    settings.values["FocusStackLaunchPath"] = (
        f'"{{{{Install}}}}" "{script}" "{{{{outputPath}}}}" {{{{folderPath}}}}'
    )
    settings.values["PruneBeforeStacking"] = prune

    stacking.stack_focus_stack(str(core), settings)

    with Image.open(core / "col_0001.jpg") as image:
        image.load()
    log = (core / "_focus-stack.log").read_text()
    assert "stdout diagnostic" in log and "stderr diagnostic" in log
    assert "Exit code: 9" in log and "Exit code: 0" in log
    assert sorted(path.name for path in core.iterdir()) == [
        "_focus-stack.log", "col_0001", "col_0001.jpg"
    ]


def test_zerene_nonzero_exit_is_logged_and_raised(tmp_path, monkeypatch):
    settings = Settings(config_path=tmp_path / "config.ini")
    template = tmp_path / "template.xml"
    template.write_text("<batch>$sourceFiles</batch>")
    settings.values["ZereneTemplateFile"] = str(template)
    monkeypatch.setenv("APPDATA", str(tmp_path))

    def run(command, *, stdout, **kwargs):
        stdout.write(b"Zerene diagnostic\n")
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(stacking.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="Zerene.*Exit code: 1"):
        stacking.stack_zerene(str(tmp_path), settings)
    assert "Zerene diagnostic" in (tmp_path / "_zerene.log").read_text()
