"""Focus-stacking integrations (Zerene Stacker and FocusStack)."""

from __future__ import annotations

import os
import shlex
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
    command: str | list[str],
    log_path: str,
    label: str,
    emit: MessageCallback,
    *,
    shell: bool = False,
) -> None:
    """Keep process output on disk, including diagnostics from unsuccessful exits."""
    display_command = (
        subprocess.list2cmdline(command) if isinstance(command, list) else command
    )
    emit(f"{label}; log: {log_path}\n{display_command}")
    with open(log_path, "a+b") as log:
        log.write(f"\n[{datetime.now().astimezone().isoformat()}] {label}\n{display_command}\n".encode())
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
        column_path = join(folder, stack_folder)
        input_paths = sorted(
            join(column_path, name)
            for name in os.listdir(column_path)
            if name.lower().endswith(".jpg") and isfile(join(column_path, name))
        )
        if not input_paths:
            raise RuntimeError(f"No JPG inputs for FocusStack column: {column_path}")
        if settings.values["PruneBeforeStacking"]:
            file_sizes = [os.path.getsize(path) for path in input_paths]
            median = statistics.median(file_sizes)
            input_paths = [
                path for path, size in zip(input_paths, file_sizes, strict=True) if size >= median
            ]

        # A fresh temporary output prevents an earlier run from hiding a failed stack.
        with TemporaryDirectory(prefix=".focus-stack-", dir=folder) as temporary:
            output_path = join(temporary, stack_folder + ".jpg")
            # Parse before substitution so paths cannot become shell syntax.
            tokens = shlex.shlex(settings.values["FocusStackLaunchPath"], posix=True)
            tokens.whitespace_split = True
            tokens.commenters = ""
            if os.name == "nt":
                tokens.escape = ""
            command_line = []
            for token in tokens:
                if token in ("{{folderPath}}", "{{folderPath}}/*", "{{folderPath}}\\*"):
                    command_line.extend(input_paths)
                elif "{{folderPath}}" in token:
                    raise ValueError(
                        "FocusStack LaunchPath must use {{folderPath}} as a separate argument"
                    )
                else:
                    command_line.append(
                        token.replace("{{Install}}", focus_stack_install)
                        .replace("{{outputPath}}", output_path)
                    )
            for attempt in range(1, 3):
                if isfile(output_path):
                    os.remove(output_path)
                label = f"FocusStack {join(folder, stack_folder)}, attempt {attempt}/2"
                try:
                    _run_stacker(command_line, log_path, label, emit)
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
