"""Focus-stacking integrations (Zerene Stacker and FocusStack)."""

from __future__ import annotations

import os
import statistics
import subprocess
from collections.abc import Callable
from datetime import datetime
from os.path import isdir, isfile, join
from string import Template
from tempfile import TemporaryDirectory
from time import monotonic

from PIL import Image

from ..config import Settings

MessageCallback = Callable[[str], None]


def _run_stacker(
    command: str,
    log_path: str,
    label: str,
    emit: MessageCallback,
    *,
    shell: bool = False,
) -> None:
    """Keep process output on disk, including diagnostics from unsuccessful exits."""
    emit(f"{label}; log: {log_path}\n{command}")
    with open(log_path, "a+b") as log:
        log.write(f"\n[{datetime.now().astimezone().isoformat()}] {label}\n{command}\n".encode())
        log.flush()
        output_start = log.tell()
        started = monotonic()
        try:
            result = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, shell=shell)
        except OSError as error:
            message = f"{label}: could not launch process: {error}; log: {log_path}"
            log.write(f"{message}\n".encode())
            raise RuntimeError(message) from error
        message = f"{label}: Exit code: {result.returncode} ({monotonic() - started:.1f}s)"
        log.write(f"\n{message}\n".encode())
        log.flush()
        emit(message)
        if result.returncode != 0:
            log.seek(max(output_start, log.tell() - 8192))
            diagnostics = log.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{message}; log: {log_path}\n{diagnostics}")


def stack_zerene(folder: str, settings: Settings, echo: MessageCallback | None = None) -> None:
    """Run Zerene Stacker over every child stack folder of ``folder``."""

    only_folders = [f for f in os.listdir(folder) if isdir(join(folder, f))]
    only_folders.sort()
    source_string = ""
    for stack_folder in only_folders:
        source_string += '<Source value="' + folder + "/" + stack_folder + '"/>\n'

    substitution_dict = {
        "batchLength": len(only_folders),
        "sourceFiles": source_string,
        "outputPath": folder + "/",
    }
    with open(settings.values["ZereneTemplateFile"]) as template:
        src = Template(template.read())
    populated_template = src.substitute(substitution_dict)

    xml_file = folder + "/stack.xml"
    with open(xml_file, "w") as output:
        output.write(populated_template)

    zerene_install = settings.values["ZereneInstall"]
    zerene_license = settings.values["ZereneLicense"]
    zerene_license = zerene_license.replace("{{APPDATA}}", os.getenv("APPDATA"))

    if not zerene_install.endswith("/"):
        zerene_install += "/"
    if not zerene_license.endswith("/"):
        zerene_license += "/"

    command_line = (
        settings.values["ZereneLaunchPath"]
        .replace("{{Install}}", zerene_install)
        .replace("{{License}}", zerene_license)
        .replace("{{script}}", xml_file)
    )

    _run_stacker(command_line, join(folder, "_zerene.log"), "Zerene", echo or print)


def stack_focus_stack(
    folder: str, settings: Settings, echo: MessageCallback | None = None
) -> None:
    """Run FocusStack, retrying each failed column once before rejecting the core."""

    emit = echo or print
    only_folders = [f for f in os.listdir(folder) if isdir(join(folder, f))]
    only_folders.sort()
    log_path = join(folder, "_focus-stack.log")
    for stack_folder in only_folders:
        focus_stack_install = settings.values["FocusStackInstall"]
        input_path = ""
        if settings.values["PruneBeforeStacking"]:
            files = [
                f
                for f in os.listdir(folder + "/" + stack_folder)
                if isfile(join(folder + "/" + stack_folder, f))
            ]
            files.sort()
            only_jpegs = [jpg for jpg in files if jpg.lower().endswith(".jpg")]
            if len(only_jpegs) < 1:
                raise RuntimeError(f"No JPG inputs for FocusStack column: {join(folder, stack_folder)}")
            file_sizes = [
                os.path.getsize(folder + "/" + stack_folder + "/" + file)
                for file in only_jpegs
            ]
            median = statistics.median(file_sizes)
            for file in only_jpegs:
                if os.path.getsize(folder + "/" + stack_folder + "/" + file) >= median:
                    input_path = input_path + ' "' + folder + "/" + stack_folder + "/" + file + '"'
        else:
            input_path = '"' + folder + "/" + stack_folder + "/" + '"' + "*[jJ][pP][gG]"

        # A fresh temporary output prevents an earlier run from hiding a failed stack.
        with TemporaryDirectory(prefix=".focus-stack-", dir=folder) as temporary:
            output_path = join(temporary, stack_folder + ".jpg")
            command_line = (
                settings.values["FocusStackLaunchPath"]
                .replace("{{Install}}", focus_stack_install)
                .replace("{{folderPath}}", input_path)
                .replace("{{outputPath}}", output_path)
            )
            for attempt in range(1, 3):
                if isfile(output_path):
                    os.remove(output_path)
                label = f"FocusStack {join(folder, stack_folder)}, attempt {attempt}/2"
                try:
                    _run_stacker(command_line, log_path, label, emit, shell=True)
                    with Image.open(output_path) as image:
                        image.load()
                except (RuntimeError, OSError, ValueError) as error:
                    message = f"{label} failed: {error}"
                    with open(log_path, "a", encoding="utf-8") as log:
                        log.write(f"{message}\n")
                    emit(f"{message}; log: {log_path}")
                    if attempt == 2:
                        raise RuntimeError(
                            f"FocusStack failed for {join(folder, stack_folder)} "
                            f"after 2 attempts; log: {log_path}: {error}"
                        ) from error
                    emit(f"Retrying FocusStack column: {join(folder, stack_folder)}")
                else:
                    os.replace(output_path, join(folder, stack_folder + ".jpg"))
                    emit(f"FocusStack completed: {join(folder, stack_folder + '.jpg')}")
                    break
