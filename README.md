# kubench

A generic Kubernetes benchmark runner.

One `config.toml` describes your benchmark and `kubench` hands its content to
`docker`, `ssh`, `rsync`, `helm` and `kubectl`. `kubench` interprets no values
and knows nothing about your workload: your compose file, your chart and
your pods decide what everything means.

## Requirements

The tool requires:

- [Python](https://www.python.org/) ~= 3.11
- [docker](https://www.docker.com/) (with the compose plugin)
- [helm](https://helm.sh/)
- [kubectl](https://kubernetes.io/docs/reference/kubectl/)
- [ssh](https://www.openssh.com/)
- [rsync](https://rsync.samba.org/)
- a Kubernetes cluster connected to a network storage reachable over ssh

## Download & Installation

There are three ways to install the tool:

### Using Git

You can install the tool using Git by running the following command:

```bash
pip install git+https://github.com/BergLucas/kubench.git
```

### Using uv

You can install the tool using [uv](https://docs.astral.sh/uv/) by running
the following command:

```bash
uv tool install git+https://github.com/BergLucas/kubench.git
```

### Using a vendored copy

`kubench` is in the public domain (see [LICENSE.md](LICENSE.md)), so you can just
vendor a copy of [`kubench.py`](kubench.py) and [`pyproject.toml`](pyproject.toml)
and modify them to your needs.

## Usage

`kubench` supports multiple commands:

| Command                                                                                                                                                                                                                            | Description                                                                                                            |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| `kubench build [SERVICE]...`                                                                                                                                                                                                       | Build the docker images using docker compose                                                                           |
| `kubench push [SERVICE]...`                                                                                                                                                                                                        | Push the docker images using docker compose (login manually with `docker login`)                                       |
| `kubench test [CONFIGURATION]... [--index CONFIGURATION=JOB_COMPLETION_INDEX]...`                                                                                                                                                  | Test the config using local docker containers (each container receive the `JOB_COMPLETION_INDEX` environment variable) |
| `kubench data-sync [--delete/--no-delete]`                                                                                                                                                                                         | Sync the data to the destination host (login manually with a SSH key)                                                  |
| `kubench render [TEMPLATE]...`                                                                                                                                                                                                     | Render the templates using helm                                                                                        |
| `kubench submit [--dry/--no-dry]`                                                                                                                                                                                                  | Submit the jobs using kubectl (login manually with a kubeconfig)                                                       |
| `kubench watch [--logs/--no-logs] [--delay N] [--max-log-requests N]`                                                                                                                                                              | Watch the jobs, stream the logs and exit when everything is done                                                       |
| `kubench results-sync [--delete/--no-delete]`                                                                                                                                                                                      | Sync the results from the destination host (login manually with a SSH key)                                             |
| `kubench save [IMAGE]... [-o DIR]`                                                                                                                                                                                                 | Save the docker images used in the config using docker (tars go to `images/` by default)                               |
| `kubench clean [--jobs/--no-jobs] [--test-jobs/--no-test-jobs] [--local-data/--no-local-data] [--remote-data/--no-remote-data] [--local-results/--no-local-results] [--remote-results/--no-remote-results] [--images/--no-images]` | Clean the jobs, results, data and images (login manually with a SSH key and a kubeconfig)                              |

## Writing a benchmark

You can write a benchmark by following this structure:

```
my-bench/
├── config.toml               # the benchmark config (see below)
├── .env                      # host + secret variables, never committed
├── docker/                   # [build].docker-context
│   ├── docker-compose.yml    # [build].compose-file, built and pushed by kubench
│   ├── Dockerfile
│   └── bench.py              # your code, baked into the image
├── chart/                    # [build].helm-context, rendered by kubench
│   ├── Chart.yaml
│   ├── values.yaml
│   └── templates/            # your Kubernetes template
└── data/                     # [data].local-path
    └── targets.json          # synced to the destination host before jobs start
```

### A minimal `config.toml`

```toml
[build]
name = "my-bench"                      # required. job prefix and pod label
compose-file = "docker-compose.yml"    # optional (default).
docker-context = "docker"              # optional (default).
helm-context = "chart"                 # optional (default).
state-path = ".kubench"                # optional (default).
values-file = "values.yaml"            # optional (default). read from <state-path>/values.yaml
jobs-file = "jobs.yaml"                # optional (default). written to <state-path>/jobs.yaml
ssh-options = ["-o", "BatchMode=yes"]  # optional (default).
template_secrets = []                  # optional (default). names read from .env and templated as secret values

[config.default]            # one table under [config.*] = one job
image = "my-bench:default"  # required. the image to use
runs = 1                    # optional (default).
args = []                   # optional (default). list of args passed to pods

[config.default.test]       # optional (default). options only passed to docker when testing this configuration
docker-options = []         # optional (default). list of options passed to docker, in addition to [test].docker-options

[config.new]
image = "my-bench:new"
runs = 1
args = []

[data]
local-path = "data"      # optional (default). should be relative
remote-path = "data"     # optional (default). should be relative

[results]
local-path = "results"   # optional (default). should be relative
remote-path = "results"  # optional (default). should be relative

[test]
docker-options = []      # optional (default). list of options passed to docker, can be extended per config with [config.*.test]
```

### A minimal `.env` file

```dotenv
# The docker registry to use (optional)
BENCH_REGISTRY=docker.io

# The host that exports the volume claim
BENCH_SSH_DESTINATION=user@my-cluster

# The host path that backs the volume claim
BENCH_VOLUME_PATH=/home/user/my-pvc
BENCH_CLAIM=my-pvc

# The namespace to use in Kubernetes
BENCH_NAMESPACE=my-ns
```

## Examples

Here is some examples:

- [BergLucas/kubench-example](https://github.com/BergLucas/kubench-example) : A minimal benchmark comparing two JSON parsers

## License

All code is released into the public domain (see [LICENSE.md](LICENSE.md)).
