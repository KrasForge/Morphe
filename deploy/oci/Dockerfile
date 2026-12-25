# Morphe with everything a project needs, for hosts without a network: KiCad with its symbol,
# footprint and 3D model libraries, build123d, Gmsh, CalculiX, ngspice, bubblewrap and morphe-mcp.
#
# Every input is pinned: images and archives by digest, Debian by the day of its snapshot, Python
# packages by uv.lock.
FROM ghcr.io/astral-sh/uv:0.11.30@sha256:93b61e21202b1dab861092748e46bbd6e0e41dd84f59b9174efd2353186e1b47 AS uv

FROM docker.io/kicad/kicad:10.0.9-amd64-full@sha256:84c0217c45469c2b4498aae97e927d784b0325c1b31c3f17a59a0a20417c5372 AS base
ARG SNAPSHOT=20261215T000000Z
USER 0
# Debian 13 has no CalculiX. That of Debian 12 runs with the libraries of 13, but asks for them by
# their old package names, so it is unpacked without apt.
ADD --checksum=sha256:a448239f3caf5a324f9589a636e595e3e676153489f75843e509decb6809f346 \
    https://snapshot.debian.org/archive/debian/${SNAPSHOT}/pool/main/c/calculix-ccx/calculix-ccx_2.20-1_amd64.deb /debs/ccx.deb
ADD --checksum=sha256:51faa6a5aad9aba20beadffba5d4d9e28fa7a5ef426a1d4fa16c825fd80034a0 \
    https://snapshot.debian.org/archive/debian/${SNAPSHOT}/pool/main/s/spooles/libspooles2.2_2.2-14_amd64.deb /debs/spooles.deb
RUN set -e; \
    for s in trixie:debian trixie-updates:debian trixie-security:debian-security; do \
      echo "deb [check-valid-until=no signed-by=/usr/share/keyrings/debian-archive-keyring.pgp] https://snapshot.debian.org/archive/${s#*:}/$SNAPSHOT ${s%:*} main"; \
    done > /tmp/sources.list; \
    apt="-o Dir::Etc::sourcelist=/tmp/sources.list -o Dir::Etc::sourceparts=- -o Acquire::Retries=5"; \
    apt-get $apt update -q; \
    apt-get $apt install -qy --no-install-recommends bubblewrap ca-certificates gmsh libarpack2t64 libgfortran5 liblapack3 libopenmpi40 ngspice; \
    for d in /debs/*.deb; do dpkg-deb -x "$d" /; done; \
    ldconfig; ! ldd /usr/bin/ccx | grep 'not found'; ccx -v | grep Version; gmsh --version; bwrap --version; ngspice --version; \
    rm -rf /debs /tmp/* /var/lib/apt/lists/* /var/cache/apt /var/cache/ldconfig/* /var/log/*.log /var/log/apt

FROM base AS python
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_LINK_MODE=copy UV_PYTHON=/usr/bin/python3 UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/morphe
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync -q --locked --no-cache --no-install-project --extra geometry --extra server
COPY src src
RUN uv sync -q --locked --no-cache --no-editable --extra geometry --extra server

FROM base
COPY --from=python /opt/morphe /opt/morphe
COPY examples/reference-node /opt/morphe-examples/reference-node
ENV PATH=/opt/morphe/bin:/usr/local/bin:/usr/bin:/bin HOME=/tmp PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /
USER 1000:1000
CMD ["morphe", "--help"]
