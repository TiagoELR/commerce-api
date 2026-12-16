# PostgreSQL + pgBackRest (MIT). Used by the self-hosted/local stack so the
# archive_command and backup jobs share the same binaries.
FROM postgres:16-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends pgbackrest \
    && rm -rf /var/lib/apt/lists/*

USER postgres
