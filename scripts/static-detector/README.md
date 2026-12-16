# capabilities-detector

Scans a codebase and tells you which AWS it uses: the services, the
CloudFormation resource types, and the API operations. It reads the code
statically, so there's no guessing and no runtime needed.

Static and offline. No AWS credentials, no network calls, nothing deployed. It
reads files and writes a report. One Python file plus one data file, nothing to
install.

Tuned for OpenShift. The detection engine is generic, but the scope judgments
are not: `detect.py` excludes AWS surface that OpenShift's component forks
carry but never use (see "What it leaves out as not OpenShift's"), and the
scripts around it know the OpenShift component list. Point it at a non-OpenShift
repo and the detection still works — just read those exclusions first.

## Setup

Two files in a folder, that's the whole install:

```
capabilities-detector/
├── detect.py
└── aws-api-universe.json.gz     # keep this next to detect.py
```

Needs Python 3.8+ and nothing else. No `pip install`, no credentials, no network.

```bash
python3 detect.py /path/to/thing-to-scan
```

## Usage

Same command every time, you just change the target.

Scan a code repo (app code + CloudFormation/SAM/CDK/Terraform):
```bash
python3 detect.py /path/to/a/repo
```

Scan CloudTrail logs (what actually ran). `-` means logs only, no repo:
```bash
python3 detect.py - --cloudtrail /path/to/cloudtrail-log.json
```

Scan both at once (code + runtime in one report):
```bash
python3 detect.py /path/to/a/repo --cloudtrail /path/to/cloudtrail-log.json
```

### Flags

```bash
python3 detect.py /repo --customer "Acme" --application "svc"  # tag the results
python3 detect.py /repo --quiet          # hide the table
python3 detect.py /repo --no-report      # don't write report files
python3 detect.py /repo --no-payload     # skip the shareable results payload
python3 detect.py /repo --out-dir /tmp/run
```

## What it detects

Three axes. Each detection carries its canonical service (`SdkServiceId` and the
CloudTrail-style `serviceEndpointPrefix`), where it came from (`file:line`), and
how it was found (`detectionMethod`).

| Axis | What | Where it comes from |
|---|---|---|
| service | Services in use (S3, DynamoDB, Lambda) | SDK manifests, CDK imports, SDK calls, IaC |
| cfn | CloudFormation resource types (`AWS::Lambda::Function`) | CFN/SAM, CDK synth, CDK constructs, Terraform |
| api | API operations (`S3+PutObject`) | SDK call sites (TS/Py/Java/Go) + IAM policy actions |

### Sources it reads

- CloudFormation / SAM templates (YAML and JSON). Format-agnostic.
- CDK synth output (`cdk.out/*.template.json`, including `cdk.out.*` variants and under `build/`). Highest fidelity, everything is resolved to literals.
- CDK construct source. L1 (`new ec2.CfnInstance(...)`) resolves to the exact CFN type; L2 imports (`aws-cdk-lib/aws-<svc>`) give the service and its primary type. It pulls config out of both, so you don't have to synth first.
- Terraform (`aws_*` resource and data blocks).
- SDK dependency manifests: `package.json`, `requirements.txt`/`pyproject`, `pom.xml`/`build.gradle`, `go.mod`.
- SDK call sites: TS v3 Command classes, boto3, Java `model.*Request`, Go SDK methods (both `aws-sdk-go` v1 and `aws-sdk-go-v2`).
- IAM policy actions: `"Action": ["dynamodb:Query", "s3:GetObject"]` becomes API operations, in TypeScript, Python and Go alike. That's a statement of intent, not proof the call runs.
- IaC under a documentation or example directory (`DOC_IAC_DIRS` in `detect.py`: `docs/`, `examples/`, `demo/` and singular variants) is **not** read as infrastructure. Those templates illustrate something rather than declaring what the component deploys, often in an account that isn't the customer's — the upstream Cluster API Provider AWS book ships a terraform file that builds the SIG's public AMI index under a Heptio profile, and counting it added CloudFront, CloudWatch and Lambda to a component that calls none of them. The exclusion covers the CFN and Terraform axes only: source files in those directories are still scanned for SDK call sites and IAM actions, the same as test and tooling code.
- Vendored Go code (`vendor/`) is skipped, with one exception: the module paths listed in `VENDOR_ALLOW_PATHS` in `detect.py`. Add an entry only when the vendored module *is* the component's own AWS implementation rather than a dependency it happens to ship — the OpenShift image registry is the motivating case, as its entire S3 driver lives under `vendor/`. Keep entries narrow. The full AWS SDK is vendored too, and a prefix broad enough to reach it reports every service and operation AWS has.

### What it leaves out as not OpenShift's

Several components are forks of upstream projects that carry AWS surface
OpenShift never takes. Those detections are real — the code is there — but
counting them would gate a region on a service no OpenShift cluster ever calls,
which is the opposite of the question this tool answers. `detect.py` keeps them
out of the counts, out of the report tables and **out of the results payload**,
and lists them instead under `outOfScope` in the report JSON with their full
evidence and the reason they were excluded. Nothing is silently dropped: a new
call site in a component that has no business touching the service still shows
up there for review, and `combine-payloads.py` surfaces the same set in
`rollup.outOfScope`.

The list is `OUT_OF_SCOPE_SERVICES` in `detect.py`, keyed by the service's
endpoint prefix. Today it holds one entry:

| Service | Why | Scale |
|---|---|---|
| EKS | `cluster-api-provider-aws` is a fork of the upstream SIG project, which also provisions EKS clusters (`AWSManagedControlPlane`, the `EKS` feature gate, `clusterawsadm`'s EKS IAM policies). OpenShift ships the fork for machine management only and never takes that path — `cluster-capi-operator` rejects the EKS-specific spec fields outright in its `unsupported-aws-spec-fields` admission policy. The other hits are EKS Pod Identity calls in `aws-efs-csi-driver`'s `test/e2e/cluster_tag_test.go` (the upstream e2e suite rather than the driver), and the `installer`'s `cluster-api/providers/aws/go.mod`, which is the same fork arriving as a dependency. | 44 capabilities across 3 components (49 raw detections) |

Keep the bar high when adding one. An entry belongs here only when the surface
comes from a code path OpenShift demonstrably does not ship or enable, and the
reason has to name that path, so the next rebase can be re-checked against it
rather than taken on trust. "We probably don't use it" is not enough — that is
what `confidence` and `evidenceLocations` are for.

### Config it pulls out

It doesn't just tell you a resource exists, it tells you how it's configured.
Shows up in the report's Config column and the JSON `attributes` field.

| Resource | Properties |
|---|---|
| Lambda | runtime, memory, timeout, architecture |
| EC2 instance | instanceType, ami |
| RDS (instance/cluster) | engine, engineVersion, instanceClass, allocatedStorage |
| ElastiCache | engine, engineVersion, nodeType |
| EMR | releaseLabel |
| EKS / OpenSearch | version / engineVersion |
| DynamoDB / ECS / Glue | billingMode / cpu, memory / glueVersion, workerType |

Works from CloudFormation/SAM, Terraform, and CDK source (L1 and L2 constructs).

How it figures out a value, in order:

1. Literal (`instance_type = "m5.large"`, `Runtime: java17`, `runtime: 'nodejs20.x'`). Taken as-is.
2. Reference to a same-scope default (a Terraform `variable`/`locals` default, or a CFN `Parameters` `Default:`). Resolved.
3. Reference to a repo-wide constant in a `*.tfvars` file. Resolved, and if the repo declares more than one value it reports all of them.
4. A CDK enum or builder expression (`ec2.InstanceType.of(ec2.InstanceClass.T3, ec2.InstanceSize.MICRO)`, `Runtime.JAVA_17`). Kept verbatim so the tokens survive (`T3` + `MICRO`), and something downstream turns that into `t3.micro`. The tool deliberately doesn't map enums to strings itself, so it never goes stale when AWS ships new types.
5. Anything else (a cross-file variable, a deploy-time input). Reported as `<unresolved>`. It never makes up a value the repo doesn't contain.

Want the cleanest values? Run your IaC's own resolver first and point the tool at
the output. It reads that automatically and unions it with what it found in
source, so you get both the resolved literal and the source form.

- CDK: `cdk synth`, then scan as usual (it finds `cdk.out/`, including `build/cdk.out`). Every property comes out resolved (`t3.micro` instead of the enum). A repo can have more than one CDK app, so synth each one to catch all the stacks.
- Terraform: `terraform plan -out=plan.tfplan && terraform show -json plan.tfplan > plan.json`, then scan the plan JSON.

### Grounding

Every service and API operation is checked against the bundled
`aws-api-universe.json.gz` (the real set of AWS services and operations,
generated from `botocore`). That canonicalizes names (`events` becomes
`EventBridge`) and drops false positives, like a pandas `.read_csv()` misread as
`S3+ReadCsv` or an IAM wildcard `s3:*`. If the data file isn't there, detection
still runs but skips grounding, so keep it next to `detect.py`.

Detection is deterministic: same input, byte-identical output.

## Output

Goes to the current directory unless you pass `--out-dir`:

```
capabilities-report-<runid>.html    # styled, self-contained, open in a browser
capabilities-report-<runid>.md      # markdown
capabilities-report-<runid>.json    # machine-readable detections (+ outOfScope)
capabilities-payload-<runid>.json   # structured results to share
```

`<runid>` is a UTC timestamp plus a short random suffix, so runs don't collide.

### Sharing results

The tool doesn't upload anything. After a scan it writes
`capabilities-payload-<runid>.json` (the detected inventory, tagged with the
customer/application you gave it) and prints a note telling you to send that one
file to your AWS contact. Review it before you send it. It contains only the
detected capability inventory, no source code and no file contents. Skip it with
`--no-payload`.

## Scanning OpenShift across many repos

`detect.py` scans one repo. OpenShift's AWS surface is spread over ~21
components, and the question we actually ask of it — *does this AWS region
support everything OpenShift needs?* — is about the union across all of them.
`scan-all.sh` covers that:

```
./scan-all.sh                       # scan $HOME/workspace into ./openshift-scan-<runid>
./scan-all.sh -r ~/src -o /tmp/out  # explicit checkout root and output directory
```

It reads `openshift-components.txt` (a two-column `application<TAB>directory`
manifest), runs `detect.py` per component, and merges the payloads with
`combine-payloads.py`. A component that isn't cloned is reported and skipped, so
a partial checkout still gives a usable rollup; the summary prints the
`git clone` lines for whatever was missing. No component needs per-row
arguments.

A run leaves two kinds of file in the output directory:

| File | For | Contents |
|---|---|---|
| `capabilities-payload-<runid>.json` (one per component) | AWS | Unchanged, exactly as a single-repo scan writes it. |
| `capabilities-combined-<runid>.json` | AWS | Every component's records in one `{"detections": [...]}` document. |
| `capabilities-report-<runid>.{json,md,html}` (one per component) | us | Per-component detail, including `confidence` and every `evidenceLocations` path. |
| `capabilities-rollup-<runid>.json` | us | The deduplicated cross-component view, including `outOfScope`. |

The combined file is **a payload and nothing else** — same top-level shape, same
record shape, same `schemaVersion`/`detectionSource`/`runType` as a single-repo
payload, so whatever accepts a single-repo payload accepts it. Each record
already carries its own
`application`, `customer` and `scanId`, so provenance survives the merge without
any schema change. `combine-payloads.py` validates every merged record against
that shape and refuses to write a file that drifts from it.

Everything that is ours — the component list, the deduplicated rollup and
`confidence` — is written to the separate rollup file rather than added to the
payload, because unexpected keys in an AWS-bound document are exactly what we
don't want. The rollup deduplicates onto `(axis, service, name)`, lists the
contributing `applications`, and carries the strongest confidence any component
reached for that capability. That rollup is the thing to diff against a new
region's service and API availability; send the payload alongside the
per-component files if AWS wants the detail.

`rollup.outOfScope` carries whatever `OUT_OF_SCOPE_SERVICES` excluded, read
back from the per-component report JSONs (the payloads no longer contain it),
deduplicated the same way and with the reason attached — see "What it leaves
out as not OpenShift's" above.

The rollup answers "what does this actually use", so two more things are tidied
that the raw detections leave rough:

- **Dependency-only services are separated out.** A service whose every
  detection is `sdk-manifest` is in the module graph and never called. The AWS
  SDK drags its whole credential-provider chain into every Go build, so SSO,
  SSO OIDC and Signin otherwise appear across most components and would make a
  region look unusable over services nothing calls. They move to
  `rollup.indirect` with their evidence attached, rather than being dropped.
  The test is the evidence, not the service: STS is just as much an auth
  service and stays in `rollup.services`, because it has real call sites.
- **Services known only from their operations are added back.** `detect.py`
  derives a service row from a CFN type but not from an IAM action, so a
  service seen only in `"Action": ["shield:CreateProtection"]` has operations
  and no service row. Those rows are derived from the operations and marked
  `derivedFrom`.

Confidence is worth reading before treating an operation as required: the run
prints how many operations never got past `low`, which is the review queue
described under "Notes and limits".

Everything is sorted, so two runs over the same checkouts differ only in
timestamps and scan ids.

You can also run the merge by itself over a directory of payloads:

```
./combine-payloads.py <dir-of-payloads>
```

**One gate this does not cover:** RHCOS AMI availability. In the standard AWS
partition the installer copies an AMI from `us-east-1` into the target region on
its own, so a new commercial region needs nothing here. **Other partitions must
not rely on that** — GovCloud, China and isolated partitions cannot copy across
the partition boundary, so the image has to be published in the partition
before an install will work. Check that separately from the API inventory.

## Files

| File | Purpose |
|---|---|
| `detect.py` | The whole tool. |
| `aws-api-universe.json.gz` | AWS service/operation data for grounding. Keep it next to `detect.py`. |
| `openshift-components.txt` | Which OpenShift repos to scan, for `scan-all.sh`. |
| `scan-all.sh` | Scan every component in the manifest, then merge. |
| `combine-payloads.py` | Merge per-component payloads into one payload for AWS, plus a rollup for us. |

## Notes and limits

- Feature-level detection (like "Lambda SnapStart") is out of scope. That needs semantic reasoning about config.
- Test code is scanned and is not distinguished from production code. This is deliberate, but it means a component can look like it uses an API that only its test harness touches — the OpenShift ingress operator's EC2 operations all come from `test/e2e/`, not from the operator. Check the `evidenceLocations` paths before concluding a component really needs an operation.
- IAM actions are read wherever they appear, including inside comments. A commented-out policy document still reports its actions, which is usually what you want (it documents required permissions) but is not evidence of a call site.
- A Go call whose receiver can't be bound to a client is attributed by operation name, so when a file imports two services that both own that name, the operation is reported for **both** at low confidence. It happens where the services are near-identical in shape — ELB/ELBv2, ECR/ECR PUBLIC, EFS/S3Files — and across the 21 OpenShift components it affects 17 call sites, leaving 11 of 523 operations that no component ever attributed better than a guess. One side of such a pair is wrong; the `evidenceLocations` path in that component's report JSON tells you which. The rollup carries the strongest confidence per capability, so filtering it to `low` gives you exactly that review queue.
- CDK source works without `cdk synth`: L1 constructs resolve to exact CFN types and config gets pulled out, with enum/builder expressions kept verbatim. Synth is optional and just gives you cleaner resolved values (`t3.micro` instead of the enum). When both source and synth are present, the tool unions them.
- It reads code statically, so it reports what the code can use, not a trace of what actually ran. For that, feed it CloudTrail logs.
