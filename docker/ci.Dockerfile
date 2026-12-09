ARG PYTHON_VERSION=3.12
FROM python:${PYTHON_VERSION}-slim AS test

ENV DEBIAN_FRONTEND=noninteractive PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONUTF8=1

RUN apt-get update \
    && apt-get install --no-install-recommends -y git \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory /workspace \
    && useradd --create-home --shell /bin/bash ci

USER ci
WORKDIR /workspace

FROM test AS lint

USER root
COPY requirements-lint.txt /tmp/requirements-lint.txt
RUN python3 -m pip install --no-cache-dir --only-binary=:all: "$(grep '^ruff==' /tmp/requirements-lint.txt)" \
    && python3 -c 'import hashlib, io, platform, tarfile, urllib.request; from pathlib import Path; arch = platform.machine(); assets = {"x86_64": [("https://github.com/koalaman/shellcheck/releases/download/v0.11.0/shellcheck-v0.11.0.linux.x86_64.tar.xz", "8c3be12b05d5c177a04c29e3c78ce89ac86f1595681cab149b65b97c4e227198", "shellcheck-v0.11.0/shellcheck", "shellcheck"), ("https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_amd64.tar.gz", "8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8", "actionlint", "actionlint")], "aarch64": [("https://github.com/koalaman/shellcheck/releases/download/v0.11.0/shellcheck-v0.11.0.linux.aarch64.tar.xz", "12b331c1d2db6b9eb13cfca64306b1b157a86eb69db83023e261eaa7e7c14588", "shellcheck-v0.11.0/shellcheck", "shellcheck"), ("https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_arm64.tar.gz", "325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6", "actionlint", "actionlint")]}; arch not in assets and (_ for _ in ()).throw(SystemExit("Unsupported architecture: " + arch)); [(lambda data, digest, member, name: (hashlib.sha256(data).hexdigest() == digest or (_ for _ in ()).throw(SystemExit("SHA-256 mismatch: " + name)), (lambda extracted: (Path("/usr/local/bin", name).write_bytes(extracted), Path("/usr/local/bin", name).chmod(0o755)))(tarfile.open(fileobj=io.BytesIO(data), mode="r:*").extractfile(member).read())))(urllib.request.urlopen(url, timeout=30).read(), digest, member, name) for url, digest, member, name in assets[arch]]' \
    && rm /tmp/requirements-lint.txt

USER ci
WORKDIR /workspace
