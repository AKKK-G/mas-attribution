"""Run three-role tasks or audit frozen MAS failures."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from epistemic_mas.llm_client import DEFAULT_MAX_CALLS
from epistemic_mas.prompts import ROLES, load_prompts
from epistemic_mas.tool_contracts import current_schemas
from scripts.score_benchmark import DATASET, SCOPES, SCOPE_HELP
from .auditors import METHODS, PROFILES
from .datasets import dataset_views
from .storage import OUTPUTS


def parser():
    cli = argparse.ArgumentParser(prog="./mas", description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    criterion = commands.add_parser("criterion", help="Show the earliest critical error criterion")
    criterion.add_argument("--lang", choices=("zh", "en"), default="zh")
    prompts = commands.add_parser("prompts", help="Print execution role prompts")
    prompts.add_argument("--role", choices=ROLES)
    prompts.add_argument("--with-tools", action="store_true")

    verify = commands.add_parser("verify", help="Validate public files, versioned inputs and artifacts offline")
    audit = commands.add_parser("audit", help="Predict using public evidence only")
    for cmd in (verify, audit):
        cmd.add_argument("--dataset", default=DATASET, help=f"Dataset name (default: {DATASET})")
        cmd.add_argument("--trace", action="append", help="Select one trace ID. Repeat to select a subset.")
    audit.add_argument("--methods", nargs="+", choices=METHODS, default=["last_agent"],
                       help="Default last_agent is offline. two_stage_step_by_step also produces "
                            "early-stop predictions from the same run.")
    audit.add_argument("--profile", choices=PROFILES, default="full")
    audit.add_argument("--concise-prompt", action="store_true",
                       help="Use concise V16 guidance for all_at_once, two_stage and both two_stage_step_by_step methods.")
    audit.add_argument("--model")
    audit.add_argument("--save", action="store_true", help="Keep predictions and request logs locally")

    score = commands.add_parser("score", help="Compare saved predictions with separate reference labels offline")
    score.add_argument("evaluation", type=Path, help="Evaluation directory printed by audit --save")
    score.add_argument("--scope", choices=SCOPES, help=SCOPE_HELP)

    run = commands.add_parser("run", help="Start a new ungraded task from the initial public inputs")
    run.add_argument("--dataset", default=DATASET, help=f"Dataset name (default: {DATASET})")
    run.add_argument("--trace", required=True, help="Source trace ID")
    run.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS)
    run.add_argument("--dry-run", action="store_true", help="Check inputs without making API requests")
    run.add_argument("--model")
    run.add_argument("--save", action="store_true", help="Save the new run and its exported audit view")
    return cli


def verify(views):
    from epistemic_mas.export import verified_material, workspace_versions
    from epistemic_mas.tool_log import _artifact
    from .artifacts import _index

    versions = materials = artifacts = 0
    for view in views.values():
        workspaces = workspace_versions(view)
        versions += len(workspaces)
        for items in workspaces.values():
            for item in items:
                verified_material(view, item)
                materials += 1
        for path, item in _index(view).items():
            if _artifact(view.resolve(), path) != item:
                raise ValueError(f"Artifact differs from its recorded version at {path}")
            artifacts += 1
    print(f"Verified {len(views)} traces, {versions} workspace versions, "
          f"{materials} input references and {artifacts} distinct indexed artifacts.")


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    if args.command == "criterion":
        from .critical import PROMPT_EN, PROMPT_ZH
        print(PROMPT_ZH if args.lang == "zh" else PROMPT_EN)
        return 0
    if args.command == "prompts":
        roles = load_prompts().contracts
        for name in ROLES:
            if not args.role or name == args.role:
                print(roles[name]["system_prompt"])
                if args.with_tools:
                    print(json.dumps(current_schemas()[name], ensure_ascii=False, indent=2))
        return 0
    if args.command == "score":
        from scripts.score_snapshot import score
        results = score(args.evaluation, root=OUTPUTS, scope=args.scope)
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    if args.command == "run":
        from epistemic_mas.snapshot_run import run
        if args.max_calls < 1:
            cli.error("--max-calls must be positive")
        with dataset_views(OUTPUTS, args.dataset, [args.trace]) as (views, _):
            return run(views[args.trace], dry_run=args.dry_run, save=args.save,
                       model=args.model, max_calls=args.max_calls)

    with dataset_views(OUTPUTS, args.dataset, args.trace) as (views, dataset):
        if args.command == "verify":
            verify(views)
            return 0
        from .evaluation import run_audits
        from .providers import audit_deepseek, connection
        _, errors = run_audits(OUTPUTS, list(views), args.methods,
                               model=args.model or connection().model, make_client=audit_deepseek,
                               persist=args.save, profile=args.profile, views=views, dataset=dataset, concise=args.concise_prompt)
        return 2 if errors else 0


def entrypoint():
    try:
        sys.exit(main())
    except FileNotFoundError as exc:
        sys.exit(f"MAS: {exc}. Check the extracted release files listed in README.md.")
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        sys.exit(f"MAS: {exc}")
