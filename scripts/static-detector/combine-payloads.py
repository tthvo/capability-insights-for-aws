#!/usr/bin/env python3
"""Merge the per-component payloads from a scan-all.sh run into one rollup.

detect.py writes one `capabilities-payload-<runid>.json` per repo. For an
OpenShift-wide question -- "does region X support everything OpenShift needs?"
-- what you want is the union across components, with provenance kept so you can
tell WHICH components need a given operation.

Every detection record already carries `application`, `customer`, `scanId`,
`axis`, `service` and `name`, so provenance survives the merge untouched and no
schema change is needed. The combined file is additive: `detections` holds every
record verbatim, and `rollup` is the deduplicated view to diff against a new
region's service/API availability.

Output is sorted throughout, so two runs over the same inputs differ only in
`generated` and the per-run scan ids.

    ./combine-payloads.py <scan-output-dir> [--index scan-index.tsv] [-o FILE]
"""

import argparse
import datetime
import glob
import json
import os
import sys

SCHEMA_VERSION = "2"
SCOPE = "openshift-on-aws"


def load_index(path):
    """application -> repo path, from the TSV scan-all.sh writes. Optional: the
    payloads alone do not record where each component was scanned from."""
    index = {}
    if not path or not os.path.isfile(path):
        return index
    with open(path, encoding="utf-8") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 2 and parts[0]:
                index[parts[0]] = parts[1]
    return index


def _wire_name(axis, identifier, service):
    """The `name` a payload record carries, derived from a report detection.

    Mirrors detect.py's _wire_name so a report detection can be matched to the
    payload record built from the same Detection. Kept in step with it: api ->
    bare operation, service -> canonical service, cfn -> the type verbatim.
    """
    if axis == "api" and "+" in identifier:
        return identifier.split("+", 1)[1]
    if axis == "service":
        return service or identifier
    return identifier


def load_confidence(out_dir, run_id):
    """{(axis, service, name): confidence} for one component's scan.

    Confidence is deliberately absent from the payload, whose shape is fixed by
    the payload schema. It lives in the report JSON that detect.py writes beside
    the payload under the same run id, which is a local artifact we are free to
    read. Returns {} when the report is missing (a --no-report run), so the
    rollup degrades to carrying no confidence rather than failing.
    """
    path = os.path.join(out_dir, f"capabilities-report-{run_id}.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except ValueError:
        return {}
    out = {}
    for det in doc.get("detections", []):
        conf = det.get("confidence")
        if not conf:
            continue
        axis = det.get("axis", "")
        service = det.get("service", "")
        name = _wire_name(axis, det.get("identifier", ""), service)
        out[(axis, service, name)] = conf
    return out


def load_out_of_scope(out_dir, run_id, application):
    """One component's out-of-scope detections, tagged with its application.

    detect.py keeps these out of the payload (OUT_OF_SCOPE_SERVICES there), so
    the report JSON beside it is the only place they survive. Returns [] when
    the report is missing (a --no-report run) or predates the key, which just
    leaves the bucket empty rather than failing the merge.
    """
    path = os.path.join(out_dir, f"capabilities-report-{run_id}.json")
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except ValueError:
        return []
    out = []
    for rec in doc.get("outOfScope", []):
        rec = dict(rec)
        rec["application"] = application
        out.append(rec)
    return out


def load_payloads(out_dir):
    """Every payload in the directory, as (filename, records). Raises on a file
    that is not readable JSON -- a silently dropped component would understate
    the inventory, which is the one failure mode that matters here."""
    prefix, suffix = "capabilities-payload-", ".json"
    payloads = []
    for path in sorted(glob.glob(os.path.join(out_dir, prefix + "*" + suffix))):
        with open(path, encoding="utf-8") as f:
            try:
                doc = json.load(f)
            except ValueError as exc:
                raise SystemExit(f"Error: {path} is not valid JSON: {exc}")
        records = doc.get("detections", [])
        if not isinstance(records, list):
            raise SystemExit(f"Error: {path} has no 'detections' list")
        name = os.path.basename(path)
        payloads.append((name, name[len(prefix):-len(suffix)], records))
    return payloads


CONF_RANK = {"high": 3, "medium": 2, "low": 1}

# Detection kinds that prove only a dependency, not use. `sdk-manifest` reads
# go.mod/package.json, which lists what the module graph pulls in. `sdk-go` is
# deliberately NOT here: that one means the source actually imports the service
# package, which is direct use.
MANIFEST_ONLY_KINDS = frozenset(("sdk-manifest",))


def build_rollup(detections, confidence=None, out_of_scope=()):
    """Deduplicate detections onto (axis, service, name), tracking which
    applications contributed each one and the strongest confidence any of them
    reported.

    Confidence matters here: an ambiguous Go call site (a file importing two
    services that both own the operation name) emits the operation for every
    owner at "low", and one side of such a pair is wrong. An entry that is
    "low" everywhere is a candidate for review; one that is "high" somewhere
    was attributed outright in at least one component.
    """
    confidence = confidence or {}

    # Evidence per service across EVERY axis. A service-axis detection is often
    # just the go.mod line even for a service the code calls constantly, with
    # the real proof sitting in that service's api-axis detections -- so
    # "directly used?" has to be asked of the service as a whole, not of its
    # service-axis bucket alone.
    service_kinds = {}
    for rec in detections:
        svc = rec.get("service", "")
        kind = (rec.get("attributes") or {}).get("detectionKind")
        if svc and kind:
            service_kinds.setdefault(svc, set()).add(kind)

    buckets = {}
    for rec in detections:
        key = (rec.get("axis", ""), rec.get("service", ""), rec.get("name", ""))
        entry = buckets.get(key)
        if entry is None:
            entry = buckets[key] = {
                "service": rec.get("service", ""),
                "name": rec.get("name", ""),
                "applications": set(),
                "confidence": confidence.get(key, ""),
                "_kinds": set(),
            }
            prefix = (rec.get("attributes") or {}).get("serviceEndpointPrefix")
            if prefix:
                entry["serviceEndpointPrefix"] = prefix
        app = rec.get("application")
        if app:
            entry["applications"].add(app)
        kind = (rec.get("attributes") or {}).get("detectionKind")
        if kind:
            entry["_kinds"].add(kind)

    rollup = {"services": [], "apis": [], "cfn": [], "indirect": [],
              "outOfScope": []}
    axis_to_key = {"service": "services", "api": "apis", "cfn": "cfn"}
    for (axis, _service, _name), entry in buckets.items():
        bucket = axis_to_key.get(axis)
        if bucket is None:
            continue
        item = dict(entry)
        kinds = item.pop("_kinds", set())
        item["applications"] = sorted(item["applications"])
        if not item.get("confidence"):
            # Payload written by a detect.py that predates the confidence field.
            item.pop("confidence", None)
        if axis == "api":
            # Combined form for readability; `service` and `name` stay separate
            # so a consumer can join without splitting the string.
            item["identifier"] = "%s+%s" % (
                item["service"].replace(" ", ""), item["name"])
        elif axis == "service":
            # On the service axis `name` is just the service again.
            item.pop("name", None)
            kinds = service_kinds.get(item["service"], kinds)
            if kinds and kinds <= MANIFEST_ONLY_KINDS:
                # Declared in go.mod but never called: the AWS SDK pulls its
                # whole credential-provider chain into every module graph, so
                # SSO, SSO OIDC and Signin show up in components that only ever
                # authenticate. Listing them as needed would make a region look
                # unusable over services nothing calls.
                #
                # The test is the evidence, not the service: STS is equally an
                # auth service and is genuinely required -- it has real call
                # sites, so it stays in `services` on its own merits.
                item["evidence"] = sorted(kinds)
                rollup["indirect"].append(item)
                continue
        rollup[bucket].append(item)

    # Out of scope: detect.py keeps these out of the payload entirely (see
    # OUT_OF_SCOPE_SERVICES there), so they arrive from the per-component
    # report JSONs instead. Deduplicated onto the same key as everything else
    # so the bucket reads like the others, and carried here rather than
    # dropped so a new call site in a component with no business touching the
    # service still surfaces for review.
    oos = {}
    for rec in out_of_scope or ():
        axis = rec.get("axis", "")
        service = rec.get("service", "")
        name = _wire_name(axis, rec.get("identifier", ""), service)
        entry = oos.get((axis, service, name))
        if entry is None:
            entry = oos[(axis, service, name)] = {
                "service": service,
                "name": name,
                "applications": set(),
                "confidence": rec.get("confidence", ""),
                "axis": axis,
                "reason": rec.get("reason", ""),
            }
            if rec.get("serviceEndpointPrefix"):
                entry["serviceEndpointPrefix"] = rec["serviceEndpointPrefix"]
            if axis == "api":
                entry["identifier"] = rec.get("identifier", "")
        if rec.get("application"):
            entry["applications"].add(rec["application"])
        if CONF_RANK.get(rec.get("confidence", ""), 0) > \
                CONF_RANK.get(entry["confidence"], 0):
            entry["confidence"] = rec["confidence"]
    for entry in oos.values():
        entry["applications"] = sorted(entry["applications"])
        if not entry["confidence"]:
            entry.pop("confidence")
        if axis_to_key.get(entry["axis"]) == "services":
            entry.pop("name", None)
        rollup["outOfScope"].append(entry)

    # A service can reach the api axis without ever getting a service-axis
    # detection: detect.py derives service rows from CFN types but not from IAM
    # actions, so a service known only from `"Action": ["shield:CreateProtection"]`
    # has operations and no service row. The question this rollup answers is
    # "which services must the region have", so derive the missing rows from the
    # operations rather than let them fall out of the list.
    listed = {s["service"] for s in rollup["services"]} | \
             {s["service"] for s in rollup["indirect"]} | \
             {s["service"] for s in rollup["outOfScope"]}
    derived = {}
    for axis_key in ("apis", "cfn"):
        for item in rollup[axis_key]:
            svc = item["service"]
            if not svc or svc in listed:
                continue
            row = derived.setdefault(svc, {
                "service": svc,
                "applications": set(),
                "derivedFrom": axis_key,
            })
            row["applications"].update(item["applications"])
            if item.get("serviceEndpointPrefix"):
                row["serviceEndpointPrefix"] = item["serviceEndpointPrefix"]
    for row in derived.values():
        row["applications"] = sorted(row["applications"])
        rollup["services"].append(row)

    for bucket in rollup.values():
        # `axis` is in the key for outOfScope, which is the one bucket holding
        # more than one axis; everywhere else it is constant and changes nothing.
        bucket.sort(key=lambda i: (i["service"], i.get("axis", ""),
                                   i.get("name", "")))
    return rollup


# The payload is handed to AWS, so the merged file has to be a payload too --
# same top-level shape, same record shape -- not a superset with our own keys
# bolted on. These are detect.py's build_detections fields; `region` appears
# only for a --regions run and `service` only when the service is known.
REQUIRED_RECORD_KEYS = frozenset((
    "schemaVersion", "detectionSource", "detectionId", "scanId", "timestamp",
    "customer", "application", "runType", "axis", "name", "attributes",
))
OPTIONAL_RECORD_KEYS = frozenset(("region", "service"))


def validate_records(detections):
    """Fail loudly if a merged record is not shaped like a detect.py payload
    record. Merging must not invent or drop fields: this file goes to AWS, and
    a silently malformed record would be rejected there rather than here."""
    problems = []
    for i, rec in enumerate(detections):
        keys = set(rec)
        missing = REQUIRED_RECORD_KEYS - keys
        unknown = keys - REQUIRED_RECORD_KEYS - OPTIONAL_RECORD_KEYS
        if missing:
            problems.append(f"record {i}: missing {sorted(missing)}")
        if unknown:
            problems.append(f"record {i}: unexpected {sorted(unknown)}")
        if not isinstance(rec.get("attributes"), dict):
            problems.append(f"record {i}: attributes is not an object")
        if len(problems) >= 5:
            break
    if problems:
        raise SystemExit("Error: merged records do not match the payload "
                         "schema:\n  " + "\n  ".join(problems))


def build_components(payloads, index, out_dir="."):
    """One entry per scanned component, with its per-axis counts.

    A component can legitimately detect nothing -- machine-api-operator is
    wiring with no AWS SDK code, and that zero is a result worth recording.
    Its payload then has no records to take the application name from, so fall
    back to the report JSON, which names the scanned path even when it found
    nothing, and map that back through the manifest index.
    """
    by_path = {path: app for app, path in index.items()}
    components = []
    for filename, run_id, records in payloads:
        apps = {r.get("application", "") for r in records}
        scans = {r.get("scanId", "") for r in records}
        counts = {"service": 0, "api": 0, "cfn": 0}
        for rec in records:
            axis = rec.get("axis", "")
            if axis in counts:
                counts[axis] += 1
        app = sorted(apps)[0] if apps else ""
        scan_id = sorted(scans)[0] if scans else run_id
        if not app:
            report = os.path.join(out_dir, f"capabilities-report-{run_id}.json")
            try:
                with open(report, encoding="utf-8") as f:
                    target = json.load(f).get("target", "")
                app = by_path.get(target, "")
            except (OSError, ValueError):
                app = ""
        components.append({
            "application": app,
            "scanId": scan_id,
            "path": index.get(app, ""),
            "payloadFile": filename,
            "counts": counts,
        })
    components.sort(key=lambda c: c["application"])
    return components


def main(argv):
    parser = argparse.ArgumentParser(
        description="Merge scan-all.sh payloads into one OpenShift-wide rollup.")
    parser.add_argument("out_dir", help="directory holding capabilities-payload-*.json")
    parser.add_argument("--index", default=None,
                        help="scan-index.tsv from scan-all.sh, for repo paths")
    parser.add_argument("-o", "--output", default=None,
                        help="output path (default: "
                             "<out_dir>/capabilities-combined-<runid>.json)")
    parser.add_argument("--customer", default=None,
                        help="override the customer recorded in the combined file")
    args = parser.parse_args(argv)

    if not os.path.isdir(args.out_dir):
        raise SystemExit(f"Error: {args.out_dir} is not a directory")

    payloads = load_payloads(args.out_dir)
    if not payloads:
        raise SystemExit(
            f"Error: no capabilities-payload-*.json found in {args.out_dir}")

    detections = [rec for _name, _rid, records in payloads for rec in records]
    index = load_index(args.index or os.path.join(args.out_dir, "scan-index.tsv"))
    components = build_components(payloads, index, args.out_dir)

    # Strongest confidence each capability reached in any component, read from
    # the per-component report JSONs rather than the payloads (see
    # load_confidence). Absent reports simply leave the rollup confidence-free.
    conf_map = {}
    for _name, run_id, _records in payloads:
        for key, conf in load_confidence(args.out_dir, run_id).items():
            if CONF_RANK.get(conf, 0) > CONF_RANK.get(conf_map.get(key, ""), 0):
                conf_map[key] = conf

    # Out of scope comes from the reports, not the payloads: detect.py already
    # kept these out of the payload, which is the point of the exercise.
    oos_records = []
    for _name, run_id_, records in payloads:
        apps = sorted({r.get("application", "") for r in records
                       if r.get("application")})
        oos_records.extend(
            load_out_of_scope(args.out_dir, run_id_, apps[0] if apps else ""))

    rollup = build_rollup(detections, conf_map, oos_records)

    customers = {r.get("customer", "") for r in detections if r.get("customer")}
    customer = args.customer or (sorted(customers)[0] if customers else "")
    if len(customers) > 1:
        print(f"Warning: payloads carry more than one customer "
              f"({', '.join(sorted(customers))}); recording {customer!r}",
              file=sys.stderr)

    run_id = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    # Two files, deliberately separate.
    #
    # The combined payload is what goes to AWS, so it is a payload and nothing
    # else: the same `{"detections": [...]}` document detect.py writes, holding
    # every component's records. Each record already carries its own
    # application, customer and scanId, so provenance survives the merge and
    # whatever accepts a single-repo payload accepts it.
    #
    # Our own view -- components, the deduplicated rollup, confidence -- is a
    # local analysis artifact and would be unexpected keys in an AWS document,
    # so it is written beside the payload instead of inside it.
    validate_records(detections)
    combined = {"detections": detections}

    out_path = args.output or os.path.join(
        args.out_dir, f"capabilities-combined-{run_id}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(combined, f, indent=2, sort_keys=False)
        f.write("\n")

    rollup_doc = {
        "schemaVersion": SCHEMA_VERSION,
        "customer": customer,
        "scope": SCOPE,
        "generated": datetime.datetime.now().astimezone().isoformat(),
        "payloadFile": os.path.basename(out_path),
        "components": components,
        "rollup": rollup,
    }
    rollup_path = os.path.join(
        args.out_dir, f"capabilities-rollup-{run_id}.json")
    with open(rollup_path, "w", encoding="utf-8") as f:
        json.dump(rollup_doc, f, indent=2, sort_keys=False)
        f.write("\n")

    low = [a for a in rollup["apis"] if a.get("confidence") == "low"]

    print(f"Combined {len(payloads)} component payload(s), "
          f"{len(detections)} detections")
    print(f"  unique services: {len(rollup['services'])} directly used")
    print(f"  unique APIs:     {len(rollup['apis'])}")
    print(f"  unique CFN types:{len(rollup['cfn'])}")
    if rollup["indirect"]:
        names = ", ".join(i["service"] for i in rollup["indirect"])
        print(f"  dependency only: {len(rollup['indirect'])} services are in the "
              f"module graph but never called, so they are listed under "
              f"rollup.indirect and not counted above ({names})")
    if rollup["outOfScope"]:
        names = ", ".join(sorted({i["service"] for i in rollup["outOfScope"]}))
        print(f"  out of scope:    {len(rollup['outOfScope'])} capabilities "
              f"come from upstream code paths OpenShift does not ship or "
              f"enable ({names}); detect.py kept them out of the payloads, "
              f"and they are listed with their reason and evidence under "
              f"rollup.outOfScope")
    if low:
        print(f"  low confidence:  {len(low)} API operations were never "
              f"attributed better than a guess between co-imported services; "
              f"review these before treating them as required")
    print(f"\n  for AWS:   {out_path}")
    print(f"             (a payload document, same shape detect.py writes)")
    print(f"  for us:    {rollup_path}")
    print(f"             (components, rollup, confidence -- not sent)")
    print(f"  per-component payloads and reports are kept in {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
