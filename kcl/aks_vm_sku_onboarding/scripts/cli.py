import argparse
import json
import os
from pathlib import Path

from board import BoardsError, discover, inspect_item, inspect_query, manual_input, manual_preview, unique_object
from report import from_dict, prepare_comment


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    discover_parser = sub.add_parser("discover")
    discover_parser.add_argument("--query-id", required=True)
    discover_parser.add_argument("--reviewer-id", required=True)

    query_parser = sub.add_parser("inspect-query")
    query_parser.add_argument("--query-id", required=True)
    query_parser.add_argument("--reviewer-id", required=True)

    manual = sub.add_parser("manual-preview")
    manual.add_argument("--query-id", required=True)
    manual.add_argument("--reviewer-id", required=True)
    manual.add_argument("--item-id", required=True, type=int)

    live = sub.add_parser("run-query")
    live.add_argument("--query-id", required=True)
    live.add_argument("--reviewer-id", required=True)

    inspect_parser = sub.add_parser("inspect")
    inspect_parser.add_argument("--item-id", required=True, type=int)
    inspect_parser.add_argument("--reviewer-id", required=True)

    execute_parser = sub.add_parser("execute")
    execute_parser.add_argument("--entry", required=True)
    execute_parser.add_argument("--dry-run", action="store_true")

    report_parser = sub.add_parser("prepare-comment")
    report_parser.add_argument("--report", required=True, help="path to a JSON result, not a work item")

    args = parser.parse_args()
    if args.command == "manual-preview":
        try:
            result = manual_preview(args.query_id, args.reviewer_id, args.item_id)
        except ValueError as exc:
            parser.exit(1, f"Manual preview stopped: {exc}\n")
        print(json.dumps(result, separators=(",", ":")))
    elif args.command == "discover":
        result = discover(args.query_id, args.reviewer_id)
        print(json.dumps(result))
    elif args.command == "run-query":
        import campaign
        try:
            campaign.run(args.query_id, args.reviewer_id)
        except campaign.ConfigurationError as exc:
            parser.exit(1, f"Live campaign configuration: {exc}\n")
        except BoardsError as exc:
            parser.exit(1, f"{exc}\n")
        except campaign.ERRORS as exc:
            parser.exit(1, f"Live campaign stopped: {type(exc).__name__}\n")
    elif args.command == "inspect-query":
        if os.environ.get("SKU_MANUAL_REQUEST"):
            data = manual_input(os.environ["SKU_MANUAL_REQUEST"], args.query_id, args.reviewer_id)
            print(json.dumps(dict(source="manual-unverified", item=data["item"], revision=data["revision"],
                                  families=data["request"]["skuFamilies"], regions=data["request"]["regions"])))
            return
        result = inspect_query(args.query_id, args.reviewer_id)
        print(json.dumps(result))
        if any(item["status"] in ("blocked", "reconcile") for item in result["items"]):
            raise SystemExit(1)
    elif args.command == "inspect":
        result = inspect_item(args.item_id, args.reviewer_id)
        print(json.dumps(result))
    elif args.command == "prepare-comment":
        data = json.loads(Path(args.report).read_text(encoding="utf-8"), object_pairs_hook=unique_object)
        print(prepare_comment(from_dict(data)))
    else:
        parser.error("execution and SKU planning are disabled pending implementation of safety gates")


if __name__ == "__main__":
    try:
        main()
    except BoardsError as exc:
        raise SystemExit(str(exc)) from None