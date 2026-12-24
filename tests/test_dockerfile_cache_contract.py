import ipaddress
import re
from pathlib import Path


def test_buildkit_cache_and_optional_uv_secret():
    dockerfile = (Path(__file__).resolve().parents[1] / "docker/Dockerfile").read_text()
    assert dockerfile.startswith("# syntax=docker/dockerfile:1@sha256:")
    instructions = dockerfile.replace("\\\n", " ").splitlines()
    apt = next(line for line in instructions if line.startswith("RUN ") and "apt-get update" in line)
    assert "--mount=type=cache,target=/var/cache/apt,sharing=locked" in apt
    assert "--mount=type=cache,target=/var/lib/apt/lists,sharing=locked" in apt
    assert "rm -f /etc/apt/apt.conf.d/docker-clean &&" in apt
    assert "rm -rf /var/lib/apt/lists" not in dockerfile
    uv = next(line for line in instructions if line.startswith("RUN ") and "uv sync" in line)
    assert "--mount=type=cache,target=/root/.cache/uv" in uv
    assert "--mount=type=secret,id=uv_config,required=false" in uv
    assert re.search(
        r"if \[ -f /run/secrets/uv_config \]; then\s+"
        r"UV_CONFIG_FILE=/run/secrets/uv_config uv sync --frozen --no-dev;\s+"
        r"else\s+uv sync --frozen --no-dev;\s+fi", uv
    )
    assert not re.search(r"(?im)^\s*ENV\s+.*\bUV_CONFIG_FILE\b", dockerfile)
    content = "\n".join(line for line in instructions if not line.lstrip().startswith("#"))
    for address in re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", content):
        if all(int(part) <= 255 for part in address.split(".")):
            ip = ipaddress.ip_address(address)
            assert not ip.is_private or ip.is_loopback
