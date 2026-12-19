# Install

## Prerequisites

- Linux with **Docker**. Every run is a container.
- **Python 3.11+**. The harness uses the standard library only.
- The **Claude Code** CLI logged in on the host, or an API key.
- Disk: task images are heavy, see [Docker and disk](../guide/docker.md).

## Get the tool

```bash
git clone https://github.com/plugin-bench/harness-plugins-benchmark.git
cd harness-plugins-benchmark
docker build -f Dockerfile.base -t benchmark-base:latest .   # shared base image, once
```

## Authenticate

=== "Subscription (OAuth)"

    Run `claude login` on the host. The harness mounts `~/.claude/.credentials.json` into the containers.

=== "API key"

    ```bash
    export ANTHROPIC_API_KEY=sk-ant-...
    # or ANTHROPIC_AUTH_TOKEN + ANTHROPIC_BASE_URL
    ```

## Optional: a dedicated Docker daemon

Strongly advised for anything bigger than a handful of tasks. It keeps the benchmark images off `/var/lib/docker`:

```bash
sudo ./bench docker up
```

See [Docker and disk](../guide/docker.md).
