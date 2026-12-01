"""FocusStack failures must not silently produce incomplete cores."""

import shlex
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
        assert shell is True
        output = Path(next(arg[9:] for arg in shlex.split(command) if arg.startswith("--output=")))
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


def test_pruning_without_jpegs_is_an_explicit_failure(stack_job):
    core, settings = stack_job
    (core / "col_0001" / "001.JPG").unlink()
    settings.values["PruneBeforeStacking"] = True
    with pytest.raises(RuntimeError, match="No JPG inputs.*col_0001"):
        stacking.stack_focus_stack(str(core), settings)


@pytest.mark.parametrize("prune", [False, True])
def test_real_process_diagnostics_and_recovery(stack_job, tmp_path, prune):
    core, settings = stack_job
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
        "assert pathlib.Path(sys.argv[2]).name == '001.JPG'\n"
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
