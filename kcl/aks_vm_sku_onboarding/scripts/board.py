"""Read-only, fail-closed Azure Boards intake."""

import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

ORG = "https://dev.azure.com/msazure"
WIT = ORG + "/CloudNativeCompute/_apis/wit"
AUDIENCE = "499b84ac-1321-427f-aa17-267ca6975798"
MARKER = "AKS-SKU-TEST"
ONBOARDING_SUBSCRIPTION = "c0d4b923-b5ea-4f8f-9b56-5390a9bf2248"


def guid(value):
    if not isinstance(value, str):
        raise ValueError("identity must be a UUID")
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise ValueError("invalid UUID") from exc
    if not parsed.int or str(parsed) != value.lower():
        raise ValueError("UUID must use canonical form")
    return str(parsed)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class BoardsError(ValueError):
    """Safe CLI diagnostic without request URLs, response bodies or credentials."""


def _boards_get(command, env, operation):
    deadline = time.monotonic() + 90
    for delay in (5, 10, 20, None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BoardsError(f"Boards {operation} timed out")
        try:
            return subprocess.run(command, capture_output=True, text=True, timeout=remaining,
                                  check=True, env=env)
        except subprocess.CalledProcessError as exc:
            error = exc.stderr or ""
            # CLI stderr may include HTML, timestamps and unrelated numeric IDs.
            if not re.search(r"^(?:ERROR:\s*)?(?:\(?429\b|Too\s*Many\s*Requests\b)"
                             r"|\b(?:HTTP(?:/\d(?:\.\d)?)?|status(?: code)?)[:= ]+\s*429\b"
                             r"|\b429\s+Too Many Requests\b", error.strip(), re.I | re.M):
                raise
            if delay is None:
                raise BoardsError(f"Boards {operation} throttled (429) after 4 attempts") from None
            hint = re.search(r"""Retry-After["']?\s*[:=]\s*["']?(\d{1,9})\b""", error, re.I)
            if hint:
                delay = max(delay, int(hint[1]))
            if time.monotonic() + delay >= deadline:
                raise BoardsError(f"Boards {operation} throttled (429): retry exceeds read deadline") from None
            print(f"Boards {operation} throttled (429); retrying in {delay}s", file=sys.stderr, flush=True)
            time.sleep(delay)


def az_rest(url):
    cli = ["az"]
    if os.name == "nt":
        # Avoid cmd.exe splitting the comments URL at '&'.
        launcher = shutil.which("az.cmd")
        if not launcher or not (runtime := Path(launcher).parents[1] / "python.exe").is_file():
            raise BoardsError("Windows Azure CLI runtime unavailable")
        cli = [str(runtime), "-IBm", "azure.cli"]
    command = [
        *cli, "rest", "--method", "get", "--resource", AUDIENCE,
        "--url", url, "--only-show-errors", "-o", "json",
    ]
    env = dict(os.environ, AZURE_EXTENSION_USE_DYNAMIC_INSTALL="no")
    operation = ("identity (msazure connectionData)" if "/connectionData?" in url else
                 "saved query (use Shared Queries)" if "/wiql/" in url else "work item or comments")
    try:
        result = _boards_get(command, env, operation)
    except BoardsError:
        raise
    except subprocess.TimeoutExpired:
        raise BoardsError(f"Boards {operation} timed out") from None
    except subprocess.CalledProcessError as exc:
        codes = re.findall(r"\b(?:AADSTS\d+|TF\d+|VS\d+|401|403|404|Forbidden|Unauthorized)\b",
                           exc.stderr or "", re.I)
        reason = " ".join(dict.fromkeys(c.upper() for c in codes[:3])) or f"az rest exit {exc.returncode}"
        raise BoardsError(f"Boards {operation} failed: {reason}. Check service connection access.") from None
    try:
        return json.loads(result.stdout, object_pairs_hook=unique_object)
    except ValueError:
        raise BoardsError(f"Boards {operation} returned invalid JSON") from None


def parse_test_block(description, now=None):
    if not isinstance(description, str):
        raise ValueError("missing description")
    text = html.unescape(re.sub(r"<[^>]*>", " ", description)).replace("\xa0", " ")
    if text.count(MARKER) != 1:
        raise ValueError("expected exactly one AKS-SKU-TEST block")
    before, _, body = text.partition(MARKER)
    if re.search(r"[{}]", before):
        raise ValueError("ambiguous request")
    body = body.lstrip()
    try:
        data, end = json.JSONDecoder(object_pairs_hook=unique_object).raw_decode(body)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid request JSON") from exc
    if re.search(r"[{}]", body[end:]) or not isinstance(data, dict):
        raise ValueError("ambiguous request JSON")
    required = {"subscription", "dependencyDueDate", "skuFamilies", "maxAvailableQuota"}
    allowed = required | {"region", "regions", "scheduledWindow"}
    if not required <= data.keys() or data.keys() - allowed:
        raise ValueError("invalid request fields")
    if ("region" in data) == ("regions" in data):
        raise ValueError("provide exactly one of region or regions")
    data["subscription"] = guid(data["subscription"])
    regions = [data.pop("region")] if "region" in data else data["regions"]
    if (not isinstance(regions, list) or not regions
            or any(not isinstance(r, str) or not re.fullmatch(r"[a-z][a-z0-9]*", r) for r in regions)
            or len(regions) != len(set(regions))):
        raise ValueError("invalid regions")
    data["regions"] = regions
    families = data["skuFamilies"]
    if (not isinstance(families, list) or not families
            or any(not isinstance(f, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", f) for f in families)
            or len({f.lower() for f in families}) != len(families)):
        raise ValueError("invalid SKU families")
    if type(data["maxAvailableQuota"]) is not int or data["maxAvailableQuota"] <= 0:
        raise ValueError("invalid quota ceiling")
    try:
        due = data["dependencyDueDate"]
        if not isinstance(due, str) or date.fromisoformat(due).isoformat() != due:
            raise ValueError("invalid date")
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid due date") from exc
    status = "candidate"
    if "scheduledWindow" in data:
        window = data["scheduledWindow"]
        if not isinstance(window, dict) or set(window) != {"start", "end"}:
            raise ValueError("invalid scheduled window")
        def instant(value):
            if not isinstance(value, str):
                raise ValueError("window requires offset-aware timestamps")
            try:
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("invalid window timestamp") from exc
            if dt.tzinfo is None or dt.utcoffset() is None:
                raise ValueError("window requires offset-aware timestamps")
            return dt
        start, end = instant(window["start"]), instant(window["end"])
        if start >= end:
            raise ValueError("invalid window order")
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("current time must be offset-aware")
        status = "defer" if current < start else "expired" if current >= end else status
    return data, status


def saved_query(query_id):
    response = az_rest(f"{WIT}/wiql/{guid(query_id)}?api-version=7.1")
    if not isinstance(response, dict):
        raise ValueError("invalid query response")
    rows = response.get("workItems")
    if response.get("queryType") != "flat" or not isinstance(rows, list):
        raise ValueError("incomplete or non-flat query response")
    if response.get("continuationToken") or response.get("@odata.nextLink") or len(rows) >= 20000:
        raise ValueError("query results may be incomplete")
    ids = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0:
            raise ValueError("invalid work item ID")
        ids.append(row["id"])
    return sorted(set(ids))


def verify_reviewer(reviewer_id):
    reviewer_id = guid(reviewer_id)
    response = az_rest(f"{ORG}/_apis/connectionData?api-version=7.1-preview.1")
    if not isinstance(response, dict):
        raise ValueError("invalid identity response")
    actual = response.get("authenticatedUser")
    configured = os.environ.get("AKS_VM_BOARDS_READER_ID", "").strip()
    if configured == "$(AKS_VM_BOARDS_READER_ID)":
        configured = ""
    try:
        expected = guid(configured) if configured else reviewer_id
        reader = guid(actual.get("id") if isinstance(actual, dict) else None)
    except ValueError:
        raise BoardsError("Invalid Boards reader identity or AKS_VM_BOARDS_READER_ID") from None
    if reader != expected:
        raise BoardsError("Boards identity mismatch: configure AKS_VM_BOARDS_READER_ID "
                          "with the service connection's msazure Boards identity ID")
    return reviewer_id


def item_snapshot(item_id):
    if type(item_id) is not int or item_id <= 0:
        raise ValueError("invalid work item ID")
    base = f"{WIT}/workitems/{item_id}"
    item = az_rest(base + "?api-version=7.1")
    if not isinstance(item, dict) or item.get("id") != item_id or type(item.get("rev")) is not int:
        raise ValueError("invalid work item response")
    url = base + "/comments?api-version=7.1-preview.4&$expand=all&order=asc"
    comments, ids, tokens = [], set(), set()
    total = None
    while True:
        page = az_rest(url)
        if not isinstance(page, dict):
            raise ValueError("invalid comment response")
        rows = page.get("comments")
        if not isinstance(rows, list) or type(page.get("totalCount")) is not int:
            raise ValueError("incomplete comment history")
        if total is None:
            total = page["totalCount"]
        if total != page["totalCount"] or total < 0:
            raise ValueError("unstable comment history")
        for row in rows:
            if (not isinstance(row, dict) or row.get("workItemId") != item_id
                    or type(row.get("id")) is not int or row["id"] <= 0
                    or row["id"] in ids or row.get("isDeleted", False)):
                raise ValueError("ambiguous comment history")
            ids.add(row["id"])
            comments.append(row)
        token = page.get("continuationToken")
        if not token:
            break
        if not isinstance(token, str) or token in tokens:
            raise ValueError("invalid comment continuation")
        tokens.add(token)
        url = base + "/comments?api-version=7.1-preview.4&$expand=all&order=asc&continuationToken=" + quote(token, safe="")
    if len(comments) != total:
        raise ValueError("incomplete comment history")
    latest = az_rest(base + "?api-version=7.1")
    if not isinstance(latest, dict) or latest.get("id") != item_id or latest.get("rev") != item["rev"]:
        raise ValueError("work item changed during intake")
    return item, comments


def classify(item, comments, reviewer_id, now=None, *, manual_test=False):
    reviewer_id = guid(reviewer_id)
    if not isinstance(item, dict) or not isinstance(comments, list):
        raise ValueError("invalid intake snapshot")
    item_id = item.get("id")
    fields = item.get("fields")
    if type(item_id) is not int or item_id <= 0 or not isinstance(fields, dict):
        raise ValueError("invalid work item")
    tags = fields.get("System.Tags")
    state = fields.get("System.State")
    if not isinstance(tags, str) or not isinstance(state, str):
        raise ValueError("missing item state or tags")
    required_tag = "aks-vm-sku-test" if manual_test else "aksvmonboarding"
    if (fields.get("System.TeamProject") != "CloudNativeCompute"
            or fields.get("System.WorkItemType") != "Feature"
            or required_tag not in {tag.strip().casefold() for tag in tags.split(";")}):
        return {"item": item_id, "status": "skip"}
    if state.strip().casefold() in {"closed", "removed", "canceled", "cancelled", "done", "resolved"}:
        return {"item": item_id, "status": "skip"}
    if any("canary" in str(fields.get(key, "")).lower()
           for key in ("System.Title", "System.Tags", "System.Description")):
        return {"item": item_id, "status": "skip"}
    assigned, creator = fields.get("System.AssignedTo"), fields.get("System.CreatedBy")
    if not isinstance(assigned, dict) or guid(assigned.get("id")) != reviewer_id:
        raise ValueError("item is not assigned to the authenticated reviewer")
    if not isinstance(creator, dict):
        raise ValueError("missing creator")
    guid(creator.get("id"))
    # Daily results permit re-intake only when the author and marker are scoped.
    for comment in comments:
        if not isinstance(comment, dict):
            raise ValueError("invalid comment")
        text = comment.get("text")
        if not isinstance(text, str):
            raise ValueError("missing comment text")
        text = html.unescape(re.sub(r"<[^>]*>", " ", text)).casefold()
        if "aks-sku-" not in text:
            continue
        marker = re.search(r"aks-sku-[a-z0-9:-]+", text)
        author = comment.get("createdBy")
        editor = comment.get("modifiedBy")
        if (text.count("aks-sku-") != 1 or marker is None
                or not re.fullmatch(rf"aks-sku-daily:{item_id}:run:[1-9][0-9]*", marker.group())
                or not isinstance(author, dict)
                or not isinstance(author.get("id"), str)
                or author["id"].lower() != reviewer_id
                or (editor is not None and
                    (not isinstance(editor, dict) or not isinstance(editor.get("id"), str)
                     or editor["id"].lower() != reviewer_id))):
            return {"item": item_id, "status": "reconcile"}
    request, status = parse_test_block(fields.get("System.Description"), now)
    if request["subscription"] != ONBOARDING_SUBSCRIPTION:
        return {"item": item_id, "status": "blocked", "reason": "SubscriptionMismatch"}
    return {"item": item_id, "status": status, "due": request["dependencyDueDate"]}


def manual_preview(query_id, reviewer_id, item_id):
    reviewer_id = guid(reviewer_id)
    if os.environ.get("AKS_VM_BOARDS_READER_ID", "").strip() not in ("", reviewer_id):
        raise BoardsError("Manual preview requires the reviewer's own Azure CLI login")
    verify_reviewer(reviewer_id)
    if item_id not in saved_query(query_id):
        raise BoardsError("Selected item is not in the saved query")
    item, comments = item_snapshot(item_id)
    result = classify(item, comments, reviewer_id, manual_test=True)
    if result["status"] != "candidate":
        raise BoardsError(f"Manual item {item_id} is not eligible: {result['status']}")
    request, status = parse_test_block(item["fields"]["System.Description"])
    if status != "candidate":
        raise BoardsError("Manual item is outside the test window")
    return dict(item=item_id, revision=item["rev"], request=request,
                query=guid(query_id), reviewer=reviewer_id, exported=int(time.time()))


def manual_input(raw, query, reviewer):
    if os.environ.get("SKU_RUN_REASON") != "Manual" or len(raw) > 4096:
        raise BoardsError("Manual input requires a manually queued run and a small snapshot")
    try:
        data = json.loads(raw, object_pairs_hook=unique_object)
        if (not isinstance(data, dict)
                or set(data) != {"item", "revision", "request", "query", "reviewer", "exported"}
                or any(type(data[k]) is not int or data[k] <= 0 for k in ("item", "revision", "exported"))
                or data["query"] != guid(query) or data["reviewer"] != guid(reviewer)
                or not 0 <= time.time() - data["exported"] <= 1800):
            raise ValueError("invalid snapshot")
        request, status = parse_test_block(MARKER + " " + json.dumps(data["request"]))
        if (status != "candidate" or request != data["request"]
                or request["subscription"] != ONBOARDING_SUBSCRIPTION
                or len(request["skuFamilies"]) != 1):
            raise ValueError("invalid scope")
    except (ValueError, RecursionError) as exc:
        raise BoardsError("Invalid manual snapshot: use a fresh single-family export and matching IDs") from exc
    return data


def discover(query_id, reviewer_id):
    verify_reviewer(reviewer_id)
    return {"items": saved_query(query_id), "liveExecution": "disabled"}


def inspect_item(item_id, reviewer_id):
    reviewer_id = verify_reviewer(reviewer_id)
    item, comments = item_snapshot(item_id)
    return classify(item, comments, reviewer_id)


def inspect_query(query_id, reviewer_id):
    """Inspect every discovered item without exposing its contents in the output."""
    reviewer_id = verify_reviewer(reviewer_id)
    results = []
    for item_id in saved_query(query_id):
        try:
            item, comments = item_snapshot(item_id)
            results.append(classify(item, comments, reviewer_id))
        except BoardsError as exc:
            results.append({"item": item_id, "status": "blocked", "reason": str(exc)})
        except (ValueError, subprocess.SubprocessError) as exc:
            # Do not log request content or subprocess output.
            results.append({"item": item_id, "status": "blocked", "reason": type(exc).__name__})
    results.sort(key=lambda result: (
        result["status"] != "candidate", result.get("due", ""), result["item"]
    ))
    return {"items": results, "liveExecution": "disabled"}
