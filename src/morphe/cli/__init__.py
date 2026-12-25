"""The `morphe` command: project gates, single checks and the two-phase release."""

import argparse
import json
import sys
from pathlib import Path

from jsonschema.exceptions import ValidationError as SchemaError
from pydantic import ValidationError
from yaml import YAMLError

from morphe.agents.critical_nets import NetReview
from morphe.bom import check_bom
from morphe.bom.adafruit import Adafruit
from morphe.bom.importer import import_bom
from morphe.bom.jlcsearch import JLCSearch
from morphe.bom.policy import BOMPolicy, audit_bom
from morphe.bom.rollup import Bom
from morphe.bom.stock import book_stock, check_stock, client
from morphe.card import make_card
from morphe.config import load_yaml, validate_document
from morphe.datasheets.registry import Registry, SourcedLimit
from morphe.engineering.power import PowerTree
from morphe.gates import (
    build_project,
    export_fab,
    init_project,
    interference_project,
    verify_project,
)
from morphe.kicad.verification import verify_design
from morphe.models import CheckResult, CheckStatus, VerificationReport
from morphe.models.engineering import Review
from morphe.models.provenance import InputIdentity
from morphe.project import MANIFEST
from morphe.receipt import sign
from morphe.receipt import verify as verify_receipt
from morphe.release import GateConfig, evaluate
from morphe.release.attestations import Attestation, TrustedSigner
from morphe.release.coordinator import ReleaseProject, finalize_release, identify, release
from morphe.signoff import make_signoff_card, verify_signoff
from morphe.simulation.corners import AudioFilterSweep, PowerSweep
from morphe.simulation.workflow import SimulationJob, run_job
from morphe.verification.environment import diagnose
from morphe.verifier.__main__ import check as bounded_check
from morphe.verifier.catalog import CHECKS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="morphe")
    sub = parser.add_subparsers(dest="command", required=True)
    checking = sub.add_parser(
        "check", help="Run an implemented pure-data check in a bounded worker"
    )
    checking.add_argument("tool", choices=sorted(CHECKS))
    checking.add_argument("document", type=Path)
    limits = sub.add_parser("check-datasheet-limits")
    limits.add_argument("document", type=Path)
    limits.add_argument("--registry", type=Path, required=True)
    limits.add_argument("--root", type=Path, required=True)
    initialize = sub.add_parser("init", help="Start a project")
    initialize.add_argument("project", type=Path)
    initialize.add_argument("--name")
    project_build = sub.add_parser(
        "build", help="Build parametric CAD parts of a project's morphe.toml"
    )
    project_build.add_argument("project", type=Path, nargs="?", default=Path("."))
    project_build.add_argument("--output", type=Path, help="New directory, default build/cad")
    project_interference = sub.add_parser(
        "interference", help="Run 3D mechanical-PCB interference checks"
    )
    project_interference.add_argument("project", type=Path, nargs="?", default=Path("."))
    project_interference.add_argument(
        "--cad", type=Path, help="Directory with pre-built part STEP files"
    )
    project_interference.add_argument(
        "--output", type=Path, help="New directory, default build/interference"
    )
    project_interference.add_argument(
        "--drawings", action="store_true", help="Also generate HLR SVG views and glTF colliders"
    )
    project_verify = sub.add_parser("verify", help="Run every gate of a project's morphe.toml")
    project_verify.add_argument("project", type=Path, nargs="?", default=Path("."))
    project_verify.add_argument("--output", type=Path, help="New directory, default build/verify")
    fab = sub.add_parser("export-fab", help="Fabrication files, if every gate passes")
    fab.add_argument("project", type=Path, nargs="?", default=Path("."))
    fab.add_argument("--output", type=Path, help="New directory, default build/export")
    serve = sub.add_parser("serve", add_help=False, help="Run the morphe-mcp server")
    serve.add_argument("server_args", nargs=argparse.REMAINDER)
    signing = sub.add_parser("sign-receipt", help="Sign the receipt of an export with your key")
    signing.add_argument("output", type=Path, help="Directory written by export-fab")
    signing.add_argument("--key", type=Path, required=True, help="Ed25519 private key, PEM")
    checking_receipt = sub.add_parser("verify-receipt", help="Check receipt, files and signature")
    checking_receipt.add_argument("output", type=Path)
    key_group = checking_receipt.add_mutually_exclusive_group(required=True)
    key_group.add_argument("--public-key", type=Path, help="Ed25519 public key PEM or key ring")
    key_group.add_argument("--trusted-keys", type=Path, help="Multi-key trusted_keys.json ring")
    card = sub.add_parser("release-card", help="Ask for approval in Modulo's Reviewer Inbox")
    card.add_argument("output", type=Path, help="Directory written by export-fab")
    card.add_argument("--workspace", type=Path, required=True, help="Workspace of the Praxis task")
    card.add_argument("--key", required=True, help="Name of the proposal")
    card.add_argument("--previous", type=Path, help="Export to compare with")
    card.add_argument("--public-key", type=Path, help="Refuse a receipt this key did not sign")
    ask = sub.add_parser("signoff-card", help="Print the card that asks Modulo's inbox to release")
    ask.add_argument("output", type=Path, help="Directory written by export-fab")
    signoff = sub.add_parser(
        "verify-signoff", help="Check a signed approval of exactly these files"
    )
    signoff.add_argument("output", type=Path, help="Directory written by export-fab")
    signoff.add_argument(
        "--receipts", type=Path, required=True, help="Receipts fetched from Modulo"
    )
    signoff.add_argument("--trusted-key", required=True, help="SHA-256 of Modulo's signing key")
    environment = sub.add_parser("doctor", help="Look for the external tools")
    environment.add_argument("--probe-mcp", action="store_true")
    validate = sub.add_parser("validate")
    validate.add_argument("document", type=Path)
    validate.add_argument("--schema", type=Path, default=Path("schemas/design-spec.schema.json"))
    verify = sub.add_parser("evaluate-gates", help="Apply a gate policy to a report")
    verify.add_argument("--report", type=Path)
    verify.add_argument("--gates", type=Path, default=Path("config/release-gates.yaml"))
    verify.add_argument("--identity", type=Path)
    verify.add_argument("--root", type=Path, default=Path.cwd())
    verify.add_argument("--attestations", type=Path)
    verify.add_argument("--trusted-signers", type=Path)
    kicad = sub.add_parser("check-kicad")
    kicad.add_argument("--schematic", type=Path)
    kicad.add_argument("--board", type=Path)
    kicad.add_argument("--output", type=Path, required=True)
    kicad.add_argument("--parity", action="store_true")
    corners = sub.add_parser("simulate-corners")
    corners.add_argument("kind", choices=("audio-filter", "power-source"))
    corners.add_argument("document", type=Path)
    corners.add_argument("--output", type=Path, required=True)
    simulate = sub.add_parser("simulate")
    simulate.add_argument("job", type=Path)
    simulate.add_argument("--output", type=Path, required=True)
    bom = sub.add_parser("check-bom")
    bom.add_argument("document", type=Path)
    bom.add_argument("--policy", type=Path)
    for name in ("check-stock", "book-stock"):  # the second takes the parts out
        stock = sub.add_parser(name)
        stock.add_argument("document", type=Path, help="bom.json of audit_bom (morphe.bom-v1)")
        stock.add_argument("--boards", type=int, default=1)
    stock.add_argument("--id", required=True, help="name of the booking; the same one counts once")
    power = sub.add_parser("check-power")
    power.add_argument("document", type=Path)
    sourcing = sub.add_parser("source-part")
    sourcing.add_argument("part_number")
    sourcing.add_argument("--provider", choices=("jlcsearch", "adafruit"), default="jlcsearch")
    sourcing.add_argument("--expected-mpn")
    releasing = sub.add_parser("release")
    releasing.add_argument("--project", type=Path)
    releasing.add_argument("--root", type=Path, default=Path.cwd())
    releasing.add_argument("--gates", type=Path, default=Path("config/release-gates.yaml"))
    releasing.add_argument("--output", type=Path)
    releasing.add_argument("--reviews", type=Path)
    releasing.add_argument("--critical-net-reviews", type=Path)
    releasing.add_argument("--attestations", type=Path)
    releasing.add_argument("--trusted-signers", type=Path)
    releasing.add_argument("--identity-only", action="store_true")
    releasing.add_argument("--finalize", action="store_true")
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv[:1] == ["serve"]:
        try:
            from morphe.server import main as serve_main
        except ImportError as exc:
            msg = f"Server dependencies unavailable: {exc}"
            print(json.dumps({"status": "ERROR", "message": msg}))
            return 1
        return serve_main(raw_argv[1:])
    args = parser.parse_args(raw_argv)
    try:
        if args.command == "check":
            report = VerificationReport.model_validate(
                bounded_check(args.tool, load_yaml(args.document))["structuredContent"]
            )
        elif args.command == "check-datasheet-limits":
            registry = Registry.load(args.root, args.registry)
            observations = load_yaml(args.document)
            if not isinstance(observations, list):
                raise ValueError("Expected a list of limit/value/unit observations")
            report = VerificationReport(
                results=tuple(
                    SourcedLimit.model_validate(item["limit"]).check(
                        float(item["value"]), item["unit"], registry
                    )
                    for item in observations
                )
            )
        elif args.command == "simulate-corners":
            model = AudioFilterSweep if args.kind == "audio-filter" else PowerSweep
            report = model.model_validate(load_yaml(args.document)).run(args.output)
        elif args.command == "simulate":
            report = run_job(
                SimulationJob.model_validate(load_yaml(args.job)), args.job.parent, args.output
            )
        elif args.command == "check-bom":
            items = import_bom(args.document)
            report = (
                audit_bom(items, BOMPolicy.model_validate(load_yaml(args.policy)))
                if args.policy
                else VerificationReport(results=check_bom(items))
            )
        elif args.command in {"check-stock", "book-stock"}:
            bom_ = Bom.model_validate_json(args.document.read_text(encoding="utf-8"))
            if args.command == "check-stock":
                check, _ = check_stock(bom_, args.boards, client())
            else:
                check = book_stock(bom_, args.boards, args.id, client())
            report = VerificationReport(results=(check,))
        elif args.command == "check-power":
            report = PowerTree.model_validate(load_yaml(args.document)).audit()
        elif args.command == "source-part":
            provider = Adafruit() if args.provider == "adafruit" else JLCSearch()
            _, check = provider.lookup(args.part_number, expected_mpn=args.expected_mpn)
            report = VerificationReport(results=(check,))
        elif args.command == "doctor":
            report = diagnose(probe_mcp=args.probe_mcp)
        elif args.command == "validate":
            validate_document(args.document, args.schema)
            report = VerificationReport(
                results=(
                    CheckResult(
                        check_id="spec.schema",
                        name="Schema validation",
                        status=CheckStatus.PASS,
                        message=(
                            "Structure and declared semantics valid; "
                            "engineering completeness not established"
                        ),
                    ),
                )
            )
        elif args.command == "check-kicad":
            report = verify_design(
                schematic=args.schematic, board=args.board, output=args.output, parity=args.parity
            )
        elif args.command == "init":
            init_project(args.project, args.name or args.project.resolve().name)
            print(json.dumps({"status": "PASS", "message": f"Created {args.project / MANIFEST}"}))
            return 0
        elif args.command == "build":
            report = build_project(args.project, args.output or args.project / "build" / "cad")
        elif args.command == "interference":
            report = interference_project(
                args.project,
                args.output or args.project / "build" / "interference",
                cad=args.cad,
                drawings=args.drawings,
            )
        elif args.command == "verify":
            report = verify_project(args.project, args.output or args.project / "build" / "verify")
        elif args.command == "export-fab":
            report = export_fab(args.project, args.output or args.project / "build" / "export")
        elif args.command in {"sign-receipt", "verify-receipt"}:
            if args.command == "sign-receipt":
                receipt = sign(args.output, args.key)
            else:
                receipt = verify_receipt(args.output, args.trusted_keys or args.public_key)
            print(json.dumps({"status": "PASS", "key_id": receipt.signature.key_id}))
            return 0
        elif args.command == "signoff-card":
            print(json.dumps(make_signoff_card(args.output), indent=2))
            return 0
        elif args.command == "verify-signoff":
            signed = verify_signoff(
                args.output, json.loads(args.receipts.read_text()), args.trusted_key
            )
            print(json.dumps({"status": "PASS", **signed}))
            return 0
        elif args.command == "release-card":
            proposal = make_card(
                args.output,
                args.workspace,
                args.key,
                previous=args.previous,
                public_key=args.public_key,
            )
            print(json.dumps({"status": "PASS", "proposal": str(proposal)}))
            return 0
        elif args.command == "evaluate-gates":
            inputs = (
                VerificationReport.model_validate_json(args.report.read_text())
                if (args.report)
                else VerificationReport(results=())
            )
            identity = (
                InputIdentity.model_validate_json(args.identity.read_text())
                if (args.identity)
                else None
            )
            if identity:
                identity.verify(args.root)
            attestations = tuple(
                Attestation.model_validate(x)
                for x in (json.loads(args.attestations.read_text()) if args.attestations else [])
            )
            trusted = {
                k: TrustedSigner.model_validate(v)
                for k, v in (
                    json.loads(args.trusted_signers.read_text()) if args.trusted_signers else {}
                ).items()
            }
            report = evaluate(
                GateConfig.model_validate(load_yaml(args.gates)),
                inputs,
                expected_digest=identity.digest if identity else None,
                attestations=attestations,
                trusted=trusted,
            )
        else:
            if args.finalize and not args.output:
                raise ValueError("Finalization requires an existing candidate output directory")
            trusted = {
                k: TrustedSigner.model_validate(v)
                for k, v in (
                    json.loads(args.trusted_signers.read_text()) if args.trusted_signers else {}
                ).items()
            }
            attestations = tuple(
                Attestation.model_validate(a)
                for a in (json.loads(args.attestations.read_text()) if args.attestations else [])
            )
            if args.finalize:
                report = finalize_release(args.root, args.output, attestations, trusted)
            else:
                if not args.project:
                    raise ValueError("Release requires --project; no design is implicitly released")
                project = ReleaseProject.load(args.project, root=args.root)
                identity = identify(args.root, project, args.project, args.gates)
                if args.identity_only:
                    print(identity.model_dump_json(indent=2))
                    return 0
                if not args.output:
                    raise ValueError("Release preparation requires a fresh --output directory")
                reviews = tuple(
                    Review.model_validate(r)
                    for r in (json.loads(args.reviews.read_text()) if args.reviews else [])
                )
                report = release(
                    args.root,
                    project,
                    identity,
                    GateConfig.model_validate(load_yaml(args.gates)),
                    reviews,
                    attestations,
                    trusted,
                    args.output,
                    net_reviews=tuple(
                        NetReview.model_validate(r)
                        for r in (
                            load_yaml(args.critical_net_reviews)
                            if args.critical_net_reviews
                            else []
                        )
                    ),
                )
        print(report.model_dump_json(indent=2))
        return report.exit_code
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        ValidationError,
        SchemaError,
        YAMLError,
    ) as exc:
        print(json.dumps({"status": "ERROR", "message": str(exc)}))
        return 1
