#!/usr/bin/env bash
# smoke.sh IMAGE: without any network the image builds the reference node, signs its receipt, checks
# a stress case with the real solvers, and starts the server. Signing is a run of its own, because
# the modules of a project are code and must never see the key.
set -euo pipefail
image=$1 engine=${ENGINE:-docker}
root=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d)
mkdir -p "$work"/{src,out,key,state}
cp -r "$root/examples/reference-node" "$root/tests/fixtures/fea" "$work/src/"
openssl genpkey -algorithm ed25519 -out "$work/key/receipt.pem"
openssl pkey -in "$work/key/receipt.pem" -pubout -out "$work/receipt.pub"
# Readable for the user of the image, whichever number the engine gives it on this machine.
chmod -R a+rX "$work"; chmod 777 "$work"/{out,state}
own=(); [[ $engine == podman ]] && own=(--userns=keep-id:uid=1000,gid=1000 --security-opt=label=disable)
run() { "$engine" run --rm --network=none --read-only --tmpfs /tmp:size=1g --cap-drop=ALL --security-opt=no-new-privileges "${own[@]}" "$@"; }

# What the container wrote belongs to its user, so on some machines only that user can remove it.
clean() { run -v "$work:/work" "$image" sh -c 'rm -rf /work/out/* /work/state/*' || true; rm -rf "$work"; }
trap clean EXIT

run "$image" sh -ec '
  ! getent hosts pypi.org
  kicad-cli version; gmsh --version; bwrap --version; ngspice --version; test -n "$(ls /usr/share/kicad/3dmodels)" -a -n "$(ls /usr/share/kicad/footprints)"
  test -f /opt/morphe-examples/reference-node/morphe.toml; test ! -w /opt/morphe'

fabricate() {
  run -v "$work/src:/src:ro" -v "$work/out:/out" "$image" \
    morphe export-fab /src/reference-node --output /out/node
  run -v "$work/out:/out" -v "$work/key:/key:ro" "$image" sh -ec '
    cp /key/receipt.pem /tmp/; chmod 600 /tmp/receipt.pem
    morphe sign-receipt /out/node --key /tmp/receipt.pem'
  run -v "$work/out:/out:ro" -v "$work/receipt.pub:/receipt.pub:ro" "$image" \
    morphe verify-receipt /out/node --public-key /receipt.pub
}
# This bracket is too weak on purpose, and only the real solvers can say by how much.
stress() {
  run -v "$work/src:/src:ro" -v "$work/out:/out" "$image" morphe verify /src/fea --output /out/fea || true
}
hello='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}'
server() {
  run -i -v "$work/src:/src:ro" -v "$work/state:/state" "$image" \
    morphe-mcp --stdio --projects /src --state /state <<<"$hello"
}

(set -e; fabricate) > "$work/node.txt" 2>&1 & node=$!
stress > "$work/fea.txt" 2>&1 & fea=$!
failed=0
report() { # label, file, whether it went well
  if (($3)); then echo "ok   $1"; else echo "FAIL $1"; cat "$2"; failed=1; fi
}
wait $node && good=1 || good=0
report "builds and signs the reference node without a network" "$work/node.txt" "$good"
wait $fea; grep -q 'Safety factor 1\.1' "$work/fea.txt" && good=1 || good=0
report "solves a stress case" "$work/fea.txt" "$good"
server > "$work/mcp.txt" 2>&1 || true
grep -q '"serverInfo"' "$work/mcp.txt" && good=1 || good=0
report "the server answers" "$work/mcp.txt" "$good"
exit $failed
