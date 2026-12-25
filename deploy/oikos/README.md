# Oikos Wave 11 (`OIKOS-018`): Air-Gapped Morphe Deployment

Kubernetes + Cilium manifests for deploying `morphe serve` (`:8250`) inside Oikos Wave 11 with:

- **Zero network egress (`MORPHE-INV-04`)**: `cilium-policy.yaml` enables default-deny ingress and
  egress with `egress: []`. Only `techne-worker` (MCP) and `praxis` (`POST /v1/validate`) may
  connect to TCP `:8250` over mutual TLS.
- **Least-privilege tokens**: `morphe-clients` grants `techne` only `morphe:read` + `morphe:build`
  (never `morphe:fabricate`) and `praxis` only `morphe:validate`.
- **Verification-only key material**: only the Ed25519 receipt *public* key (`receipt.pub`) is
  mounted into the pod. Private signing keys never enter the cluster workload.
- **Restricted Pod Security**: non-root UID/GID `1000`, `readOnlyRootFilesystem: true`,
  `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `RuntimeDefault` seccomp.
