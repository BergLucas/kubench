#!/usr/bin/env python3
"""kubench - A generic Kubernetes benchmark runner."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Sequence
from pathlib import Path
from threading import Thread
from typing import Annotated, Any

import typer
import yaml
from dotenv import load_dotenv
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)
from rich.console import Console

DEFAULT_SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=15"]
DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")

BENCH_NAMESPACE = "BENCH_NAMESPACE"
BENCH_SSH_DESTINATION = "BENCH_SSH_DESTINATION"
BENCH_VOLUME_PATH = "BENCH_VOLUME_PATH"
BENCH_CLAIM = "BENCH_CLAIM"


class CliError(Exception):
    """Fatal user-facing error: printed as a message, no traceback."""


class BuildSection(BaseModel):
    """A class that represents the build section in the config."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    name: str
    compose_file: str = Field(default="docker-compose.yml", alias="compose-file")
    docker_context: Path = Field(default=Path("docker"), alias="docker-context")
    helm_context: Path = Field(default=Path("chart"), alias="helm-context")
    state_path: Path = Field(default=Path(".kubench"), alias="state-path")
    values_file: str = Field(default="values.yaml", alias="values-file")
    jobs_file: str = Field(default="jobs.yaml", alias="jobs-file")
    ssh_options: list[str] = Field(default=DEFAULT_SSH_OPTIONS, alias="ssh-options")
    template_secrets: list[str] = Field(default_factory=list)

    @property
    def compose_path(self) -> Path:
        return Path(self.docker_context) / self.compose_file

    @property
    def chart_path(self) -> Path:
        return Path(self.helm_context)

    @property
    def values_path(self) -> Path:
        return self.state_path / self.values_file

    @property
    def jobs_path(self) -> Path:
        return self.state_path / self.jobs_file

    @field_validator("name")
    @classmethod
    def _benchmark_dns_label(cls, value: str) -> str:
        if DNS_LABEL.match(value) is None or len(value) > 64:
            raise ValueError("must be a DNS label: a-z, 0-9, '-', max 63 chars")

        return value


class SyncSection(BaseModel):
    """A class that represents a sync section in the config."""

    model_config = ConfigDict(extra="forbid")

    local_path: Path = Field(alias="local-path")
    remote_path: Path = Field(alias="remote-path")

    @field_validator("local_path")
    @classmethod
    def _local_path_relative(cls, value: Path) -> Path:
        if value.is_absolute():
            raise ValueError("local path should be a relative path")

        return value

    @field_validator("remote_path")
    @classmethod
    def _remote_path_relative(cls, value: Path) -> Path:
        if value.is_absolute():
            raise ValueError("remote path should be a relative path")

        return value

    def quoted_full_remote_path(self) -> str:
        return shlex.quote(os.path.join(env(BENCH_VOLUME_PATH), self.remote_path))


class TestSection(BaseModel):
    """A class that represents a test section in the config."""

    model_config = ConfigDict(extra="forbid")

    docker_options: list[str] = Field(default_factory=list, alias="docker-options")


class BenchmarkConfigurationEntry(BaseModel):
    """A class that represents a benchmark configuration entry in the config."""

    model_config = ConfigDict(extra="forbid")

    image: str = Field(min_length=1)
    runs: int = Field(default=1)
    args: list[str] = Field(default_factory=list)
    test: TestSection = Field(default_factory=TestSection)


class Config(BaseModel):
    """A class that represents the config."""

    build: BuildSection
    config: dict[str, BenchmarkConfigurationEntry] = Field(default_factory=dict)
    data: SyncSection = Field(
        default_factory=lambda: SyncSection.model_construct(
            local_path=Path("data"),
            remote_path=Path("data"),
        )
    )
    results: SyncSection = Field(
        default_factory=lambda: SyncSection.model_construct(
            local_path=Path("results"),
            remote_path=Path("results"),
        )
    )
    test: TestSection = Field(default_factory=TestSection)

    @classmethod
    def load(cls) -> Config:
        """Load and validate the config.

        Raises:
            CliError: if the config cannot be loaded.

        Returns:
            The config as a class.
        """
        config_path = Path(os.getenv("KUBENCH_CONFIG", "config.toml"))

        if not config_path.is_file():
            raise CliError("no config.toml in this directory")

        try:
            raw = tomllib.loads(config_path.read_text())
        except tomllib.TOMLDecodeError as error:
            raise CliError(f"config.toml: {error}") from error

        try:
            bench = Config.model_validate(raw)
        except ValidationError as error:
            details = "; ".join(
                f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
                for err in error.errors(include_url=False)
            )
            raise CliError(f"config.toml: {details}") from error

        return bench


def run(
    command: Sequence[str],
    cwd: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a command.

    Args:
        command: the sequence of args.
        cwd: the current working directory.
        check: if it should raise an exception if the process has failed.

    Raises:
        CliError: if the process has failed.

    Returns:
        The completed process.
    """
    try:
        process = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=check,
        )
    except subprocess.CalledProcessError as error:
        raise CliError(
            f"command '{shlex.join(command)}' failed with exit code {error.returncode}:"
            f"{error.stderr}"
        ) from error

    return process


def background_run(
    command: Sequence[str],
    cwd: str | None = None,
) -> subprocess.Popen[str]:
    """Run a command in background.

    Args:
        args: the sequence of args.
        cwd: the current working directory.

    Returns:
        The process.
    """
    return subprocess.Popen(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )


def print_output(
    process: subprocess.Popen[str],
    console: Console,
    prefix: str = "",
) -> None:
    """Print the output of the process inside the console.

    Args:
        process: the process.
        console: the console.
        prefix: the line prefix.

    Raises:
        CliError: if the process has failed.
    """
    assert process.stdout, "process should have a stdout"

    for line in process.stdout:
        console.print(f"{prefix}{line}", end="", markup=False)

    exit_code = process.wait()

    if exit_code != 0:
        raise CliError(
            f"command '{shlex.join(process.args)}' failed with exit code {exit_code}"  # type: ignore
        )


def run_ssh(
    destination: str,
    command: Sequence[str],
    options: Sequence[str] = DEFAULT_SSH_OPTIONS,
) -> subprocess.CompletedProcess[str]:
    """Run a command via ssh.

    Args:
        destination: the destination.
        command: the sequence of args.
        options: the ssh options.

    Raises:
        CliError: if the process has failed.

    Returns:
        The completed process.
    """
    return run(["ssh", *options, destination, *command])


def env(key: str) -> str:
    """Get the value of the environment variable.

    Args:
        key: the key of the environment variable.

    Returns:
        The value of the environment variable.
    """
    value = os.getenv(key)

    if value is None:
        raise CliError(f"'{key}' is not set in environment variables")

    return value


def parse_indexes(
    config: Config,
    arguments: Sequence[str],
) -> dict[str, set[int]]:
    """Parse the arguments into indexes per configuration.

    Args:
        config: the config.
        values: the raw values of the option.

    Raises:
        CliError: if an argument is malformed or does not refer to a valid index.

    Returns:
        The selected indexes, only for the configurations that were given.
    """
    selected: dict[str, set[int]] = {}

    for argument in arguments:
        configuration, separator, raw_index = argument.partition("=")

        if separator == "":
            raise CliError(
                f"'{argument}' should be in the form CONFIGURATION=JOB_COMPLETION_INDEX"
            )

        configuration_entry = config.config.get(configuration)

        if configuration_entry is None:
            raise CliError(f"'{argument}' refers to an unknown configuration")

        try:
            index = int(raw_index)
        except ValueError as error:
            raise CliError(f"'{argument}' has a non-numeric index") from error

        if not 0 <= index < configuration_entry.runs:
            raise CliError(
                f"'{argument}' is out of range of its configuration"
                f"(0-{configuration_entry.runs - 1})"
            )

        selected.setdefault(configuration, set()).add(index)

    return selected


app = typer.Typer(
    context_settings={"help_option_names": ["-h", "--help"]},
    add_completion=False,
    help="A generic Kubernetes benchmark runner",
)

Services = Annotated[list[str], typer.Argument(metavar="SERVICE")]
Skip = typer.Option(False, "--yes", "-y", help="Skip confirmation prompts")
Dry = typer.Option(False, help="Do a dry run")
Delete = typer.Option(False, help="Pass --delete to rsync")


@app.command()
def build(services: Services = []) -> None:
    """Build the docker images using docker compose."""
    console = Console()

    with console.status("Building images"):
        config = Config.load()

        print_output(
            background_run(
                (
                    "docker",
                    "compose",
                    "-f",
                    config.build.compose_file,
                    "build",
                    *services,
                ),
                cwd=str(config.build.docker_context),
            ),
            console,
        )


@app.command()
def test(
    configurations: Annotated[list[str], typer.Argument(metavar="CONFIGURATION")] = [],
    indexes: Annotated[
        list[str],
        typer.Option(
            "--index",
            "-i",
            metavar="CONFIGURATION=JOB_COMPLETION_INDEX",
            help="Only run the given job index of a configuration, repeatable. "
            "Defaults to all the indexes of the configurations.",
        ),
    ] = [],
) -> None:
    """Test the config using local docker containers.

    Each container receive the JOB_COMPLETION_INDEX environment variable.
    """
    console = Console()

    with console.status("Testing the benchmark") as status:
        config = Config.load()

        selected_indexes = parse_indexes(config, indexes)

        for configuration in selected_indexes:
            if configurations and configuration not in configurations:
                raise CliError(
                    f"configuration '{configuration}' has an index but is not one of "
                    "the selected configurations"
                )

        config.results.local_path.mkdir(parents=True, exist_ok=True)

        for configuration, configuration_entry in config.config.items():
            if configurations and configuration not in configurations:
                continue

            indexes_to_run = selected_indexes.get(
                configuration, set(range(configuration_entry.runs))
            )

            for index in sorted(indexes_to_run):
                status.update(f"Testing '{configuration}' pod {index}\n")

                pod_name = f"{config.build.name}-{configuration}-{index}"

                run(("docker", "rm", pod_name, "-f"), check=False)

                print_output(
                    background_run(
                        (
                            "docker",
                            "run",
                            "--rm",
                            "--name",
                            pod_name,
                            "--user",
                            f"{os.getuid()}:{os.getgid()}",
                            "-e",
                            f"JOB_COMPLETION_INDEX={index}",
                            *config.test.docker_options,
                            *configuration_entry.test.docker_options,
                            configuration_entry.image,
                            *configuration_entry.args,
                        )
                    ),
                    console,
                    f"[{pod_name}] ",
                )


@app.command()
def push(services: Services = [], skip: bool = Skip) -> None:
    """Push the docker images using docker compose.

    Login is done with manually with "docker login".
    """
    console = Console()

    with Console().status("Pushing images") as status:
        config = Config.load()

        if not skip:
            status.stop()

            compose_path = config.build.compose_path

            if console.input(f"Push the images in '{compose_path}' ? (y/N) ") != "y":
                return

            status.start()

        print_output(
            background_run(
                (
                    "docker",
                    "compose",
                    "-f",
                    str(config.build.compose_file),
                    "push",
                    *services,
                ),
                cwd=str(config.build.docker_context),
            ),
            console,
        )


@app.command()
def data_sync(skip: bool = Skip, delete: bool = Delete) -> None:
    """Sync the data to the destination host.

    Login is done with manually with a SSH key.
    """
    console = Console()

    with console.status("Syncing data") as status:
        config = Config.load()

        destination = env(BENCH_SSH_DESTINATION)

        if config.data is None:
            raise CliError("[data] section missing in config")

        local_path = config.data.local_path
        remote_path = config.data.quoted_full_remote_path()

        if not skip:
            status.stop()

            message = f"Sync data from '{local_path}' to '{remote_path}' ? (y/N) "
            if console.input(message) != "y":
                return

            status.start()

        options = []
        if delete:
            options.append("--delete")

        run_ssh(destination, ("mkdir", "-p", remote_path))
        print_output(
            background_run(
                [
                    "rsync",
                    "-avz",
                    "--human-readable",
                    *options,
                    f"{local_path}/",
                    f"{destination}:{remote_path}/",
                ]
            ),
            console,
        )


@app.command()
def render(
    templates: Annotated[list[Path], typer.Argument(metavar="TEMPLATE")] = [],
) -> None:
    """Render the templates using helm.

    Login is done with manually with a SSH key.
    """
    with Console().status("Rendering the templates"):
        config = Config.load()

        destination = env(BENCH_SSH_DESTINATION)

        build = config.build

        uid, gid = run_ssh(destination, ("echo", "$(id -u)", "$(id -g)")).stdout.split()

        template_config: dict[str, Any] = {
            "name": config.build.name,
            "namespace": env(BENCH_NAMESPACE),
            "claimName": env(BENCH_CLAIM),
            "runAsUser": uid,
            "runAsGroup": gid,
            "entries": [
                {
                    "configuration": configuration,
                    "image": configuration_entry.image,
                    "runs": configuration_entry.runs,
                    "args": configuration_entry.args,
                }
                for configuration, configuration_entry in config.config.items()
            ],
            "secrets": {
                secret: env(secret) for secret in config.build.template_secrets
            },
        }

        build.state_path.mkdir(parents=True, exist_ok=True)

        build.values_path.write_text(
            "# generated by kubench - do not edit\n" + yaml.dump(template_config)
        )

        command = [
            "helm",
            "template",
            build.name,
            str(build.chart_path),
            "-f",
            str(build.values_path),
        ]
        for template in templates:
            command += ["--show-only", str(template)]

        config.build.jobs_path.write_text(run(command).stdout)


@app.command()
def submit(
    skip: bool = Skip,
    dry: bool = Dry,
) -> None:
    """Submit the jobs using kubectl.

    Login is done with manually with a kubeconfig.
    """
    console = Console()

    with console.status("Submitting the jobs") as status:
        config = Config.load()

        namespace = env(BENCH_NAMESPACE)

        jobs_path = config.build.jobs_path

        if not jobs_path.exists():
            raise CliError(
                f"'{jobs_path}' does not exist. Run the 'render' command first!"
            )

        if not skip:
            status.stop()

            if console.input(f"Submitting the jobs in '{jobs_path}' ? (y/N) ") != "y":
                return

            status.start()

        options = []
        if dry:
            options.append("--dry-run=server")

        print_output(
            background_run(
                (
                    "kubectl",
                    "-n",
                    namespace,
                    "apply",
                    *options,
                    "--validate=true",
                    "-f",
                    str(jobs_path),
                )
            ),
            console,
        )


@app.command()
def watch(
    logs: bool = typer.Option(True, help="Stream the logs"),
    delay: int = 5,
    max_log_requests: Annotated[
        int,
        typer.Option(help="Maximum concurrent log requests of kubectl"),
    ] = 16,
) -> None:
    """Watch the jobs, stream the logs and exit when everything is done.

    Login is done with manually with a kubeconfig.
    """
    console = Console()

    with console.status("Watching the jobs") as status:
        config = Config.load()

        namespace = env(BENCH_NAMESPACE)

        label = f"app.kubernetes.io/name={config.build.name}"

        if logs:
            process = background_run(
                (
                    "kubectl",
                    "-n",
                    namespace,
                    "logs",
                    "-f",
                    "--prefix",
                    "--all-containers",
                    f"--max-log-requests={max_log_requests}",
                    "-l",
                    str(label),
                )
            )

            def target() -> None:
                with contextlib.suppress(CliError):
                    print_output(process, console)

            Thread(target=target, daemon=True).start()
        else:
            process = None

        try:
            while True:
                jobs = json.loads(
                    run(
                        (
                            "kubectl",
                            "-n",
                            namespace,
                            "get",
                            "jobs",
                            "-l",
                            str(label),
                            "-o",
                            "json",
                        )
                    ).stdout
                )

                succeeded = 0
                completions = 0
                for job in jobs["items"]:
                    spec = job["spec"]
                    job_status = job.get("status", {})

                    succeeded += job_status.get("succeeded", 0)
                    completions += spec.get("completions", 1)

                    failed = job_status.get("failed", 0)

                    if failed > 0:
                        name = job["metadata"]["name"]
                        console.print(f"job '{name}' has failed!")
                        raise typer.Exit(1)

                pods = json.loads(
                    run(
                        (
                            "kubectl",
                            "-n",
                            namespace,
                            "get",
                            "pods",
                            "-l",
                            str(label),
                            "-o",
                            "json",
                        )
                    ).stdout
                )
                running = sum(
                    1
                    for pod in pods["items"]
                    if pod.get("status", {}).get("phase") == "Running"
                )

                status.update(
                    f"Watching the jobs ({succeeded}/{completions} finished, {running} running pods)"
                )

                if succeeded == completions:
                    break

                time.sleep(delay)
        finally:
            if process is not None:
                process.terminate()

        console.print("All job succedeed!")


@app.command()
def results_sync(skip: bool = Skip, delete: bool = Delete) -> None:
    """Sync the results from the destination host.

    Login is done with manually with a SSH key.
    """
    console = Console()

    with console.status("Collecting results") as status:
        config = Config.load()

        destination = env(BENCH_SSH_DESTINATION)

        if config.results is None:
            raise CliError("[results] section missing in config")

        local_path = config.results.local_path
        remote_path = config.results.quoted_full_remote_path()

        if not skip:
            status.stop()

            message = f"Sync results from '{remote_path}' to '{local_path}' ? (y/N) "
            if console.input(message) != "y":
                return

            status.start()

        options = []
        if delete:
            options.append("--delete")

        local_path.mkdir(parents=True, exist_ok=True)
        print_output(
            background_run(
                [
                    "rsync",
                    "-avz",
                    "--human-readable",
                    *options,
                    f"{destination}:{remote_path}/",
                    f"{local_path}/",
                ]
            ),
            console,
        )


@app.command()
def save(
    images: Annotated[list[str], typer.Argument(metavar="IMAGE")] = [],
    output: Annotated[
        Path, typer.Option("-o", "--output", help="directory for the image tars")
    ] = Path("images"),
) -> None:
    """Save the docker images used in the config using docker."""
    with Console().status("Saving images") as status:
        config = Config.load()

        output.mkdir(parents=True, exist_ok=True)

        for configuration_entry in config.config.values():
            image = configuration_entry.image

            if images and image not in images:
                continue

            image_name = image.replace("/", "_").replace(":", "_")

            image_path = output / f"{image_name}.tar"

            status.update(f"Saving image '{image}' to '{image_path}'")
            run(
                (
                    "docker",
                    "save",
                    "-o",
                    str(image_path),
                    image,
                )
            )


@app.command()
def clean(
    test_jobs: Annotated[
        bool,
        typer.Option(help="Clean the test jobs"),
    ] = True,
    jobs: Annotated[
        bool,
        typer.Option(help="Clean the jobs"),
    ] = False,
    local_data: Annotated[
        bool,
        typer.Option(help="Clean the local data"),
    ] = False,
    remote_data: Annotated[
        bool,
        typer.Option(help="Clean the remote data"),
    ] = False,
    local_results: Annotated[
        bool,
        typer.Option(help="Clean the local results"),
    ] = False,
    remote_results: Annotated[
        bool,
        typer.Option(help="Clean the remote results"),
    ] = False,
    images: Annotated[
        bool,
        typer.Option(help="Clean the local images"),
    ] = False,
    skip: bool = Skip,
    dry: bool = Dry,
) -> None:
    """Clean the jobs, results, data and images.

    Login is done with manually with a SSH key and a kubeconfig.
    """
    console = Console()

    if not skip and console.input("Are you sure you want to clean ? (y/N) ") != "y":
        return

    with console.status("Cleaning"):
        config = Config.load()

        if jobs:
            console.print(f"Cleaning jobs in '{config.build.jobs_path}'")
            if not dry:
                run(
                    (
                        "kubectl",
                        "-n",
                        env(BENCH_NAMESPACE),
                        "delete",
                        "-f",
                        str(config.build.jobs_path),
                        "--ignore-not-found",
                    )
                )

        if test_jobs:
            for configuration, configuration_entry in config.config.items():
                for index in range(configuration_entry.runs):
                    pod_name = f"{config.build.name}-{configuration}-{index}"

                    console.print(f"Cleaning test job '{pod_name}'")
                    if not dry:
                        run(("docker", "rm", pod_name, "-f"), check=False)

        if local_data:
            console.print(f"Cleaning local data '{config.data.local_path}'")
            if not dry:
                shutil.rmtree(config.data.local_path, ignore_errors=True)

        if remote_data:
            console.print(
                f"Cleaning remote data '{config.data.quoted_full_remote_path()}'"
            )
            if not dry:
                run_ssh(
                    env(BENCH_SSH_DESTINATION),
                    ("rm", "-rf", config.data.quoted_full_remote_path()),
                )

        if local_results:
            console.print(f"Cleaning local results '{config.data.local_path}'")
            if not dry:
                shutil.rmtree(config.results.local_path, ignore_errors=True)

        if remote_results:
            console.print(
                f"Cleaning remote results '{config.results.quoted_full_remote_path()}'"
            )
            if not dry:
                run_ssh(
                    env(BENCH_SSH_DESTINATION),
                    ("rm", "-rf", config.results.quoted_full_remote_path()),
                )

        if images:
            for configuration_entry in config.config.values():
                console.print(f"Cleaning image '{configuration_entry.image}'")
                if not dry:
                    run(("docker", "rmi", configuration_entry.image), check=False)


def main() -> None:
    """kubench entry point."""
    load_dotenv(".env")

    try:
        app()
    except CliError as error:
        typer.echo(f"[kubench] ERROR: {error}", err=True)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
