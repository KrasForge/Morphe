# The OCI image

`deploy/oci/Dockerfile` has everything a project needs: KiCad with its symbols, footprints and 3D
models, build123d, Gmsh, CalculiX, `morphe` and `morphe-mcp`. At run time it needs no network.

```sh
docker build -f deploy/oci/Dockerfile -t morphe .
deploy/oci/smoke.sh morphe          # ENGINE=podman for Podman
```

The test runs every step with `--network=none`, a read-only root and no capabilities: it exports
the reference node, signs and verifies its receipt, solves a stress case and starts the server.

```sh
docker run --rm --network=none -v "$PWD:/src:ro" -v "$PWD/out:/out" morphe \
  morphe export-fab /src --output /out/fab-a
```

The container runs as user 1000, who has to be able to write to `/out`. Sign in a run of its own
that gets the key but no project: the CAD modules of a project are code and must never see it.

**Reproducible** means that the inputs are pinned: images and archives by digest, Debian by the day
of its snapshot, Python packages by `uv.lock`. Two builds have the same programs and libraries, but
not the same image digest, because files carry the time of the build. To update, change the pins.

**Size.** About 7 GB, of which the 3D models of KiCad are 3.2 GB.

## Praxis

With `--receipt-public-key`, `morphe-mcp` also answers `POST /v1/validate` for callers with the
scope `morphe:validate`. Praxis (`[[validators]]`) sends the files of a snapshot and publishes them
only if they are the output of `export-fab` with a receipt signed by that key:

```json
{"check_id": "fab", "validator": "morphe", "parameters": {"output": "build/export"}}
```

Nothing of what was sent is run. `fail` names the reason. A request that is not usable gets an HTTP
error and never a verdict.
