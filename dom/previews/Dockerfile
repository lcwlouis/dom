# What draws the pages of a document for the dashboard's Files page (dom/previews). Dom builds it on this machine; it
# is never published. BASE is dom.plugins.container_runner's pinned Python image, passed in by the build.
ARG BASE
FROM ${BASE}
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       libreoffice-writer-nogui libreoffice-calc-nogui libreoffice-impress-nogui poppler-utils \
       fonts-liberation2 fonts-crosextra-carlito fonts-crosextra-caladea fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*
