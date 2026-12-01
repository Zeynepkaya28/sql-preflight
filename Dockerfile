# SQL PreFlight container image: the CLI plus the Docker client for the shadow database.
#
#   docker run --rm -v "$PWD:/work" ghcr.io/zeynepkaya28/sql-preflight check migration.sql --snapshot snapshot.json
#
# Shadow database (--shadow): the image starts sibling containers through a Docker daemon, e.g.
#   -v /var/run/docker.sock:/var/run/docker.sock --group-add "$(stat -c %g /var/run/docker.sock)"
# or DOCKER_HOST=tcp://docker:2375 (GitLab docker:dind).
#
# Base images are pinned by digest (multi-arch indexes); Dependabot keeps them current.

FROM docker:29-cli@sha256:4e60c31615e83523afbb59773b25d055c0da9edcd5f80a4c6a6eebad49de1a25 AS docker-cli

FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

LABEL org.opencontainers.image.title="SQL PreFlight" \
      org.opencontainers.image.description="Simulate the production impact of PostgreSQL 18 queries and migrations without touching production data." \
      org.opencontainers.image.source="https://github.com/Zeynepkaya28/sql-preflight" \
      org.opencontainers.image.licenses="MIT"

COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /src
# Dependencies and build backend only from hashed lock files (requirements/*.txt).
COPY requirements/ requirements/
RUN pip install --require-hashes --only-binary :all: -r requirements/build.txt \
 && pip install --require-hashes --only-binary :all: -r requirements/action.txt
COPY pyproject.toml README.md LICENSE ./
COPY preflight/ preflight/
RUN pip install --no-deps --no-build-isolation . && rm -rf /src

RUN useradd --create-home --uid 10001 preflight
USER 10001
WORKDIR /work
ENTRYPOINT ["preflight"]
CMD ["--help"]
