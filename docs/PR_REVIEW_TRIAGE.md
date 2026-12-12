# Pull Request Review Triage

<!-- pr-review-surfaces: review-threads,submitted-reviews,ordinary-pr-comments,check-rollup -->
<!-- pr-review-dispositions: accepted,partially-accepted,rejected,duplicate,follow-up,noise -->
<!-- pr-review-apps: keep=coderabbit,sonarqube-cloud,codacy,sourcery,codefactor,cubic,codescene;absent=qodo,deepsource;required-master=sonarqube-cloud,codacy,codescene,codefactor,gitguardian,socket-security;exact-head-required -->

Automated review is evidence, not authority. A green check does not prove the
change works, and a bot-authored patch does not become correct because another
bot approved it.

This procedure applies to every non-trivial pull request. Release, security,
workflow, protocol, and cross-repository changes require every available
configured reviewer surface to be read. Quota-skipped/unavailable Apps are
recorded as no review signal, never as approval. If an App's context is required
by live branch rules, GitHub blocks merge while that context is missing, pending
or failed. GitHub accepts the `neutral` and `skipped` conclusions as passing, so
a required App check that was skipped does not block merge by itself; the rule
above still holds, and a skipped review is not a review. For a change to a
transport, to `exec`, to authentication or to other security-relevant code, a
CodeRabbit review of the head that will be merged is asked for with
`@coderabbitai review` and waited for.

## Current reviewer roles

| Integration | Role | Merge status |
|---|---|---|
| CodeRabbit | Semantic review: one automatic review when the pull request opens or leaves draft, later pushes on request (`.coderabbit.yaml`). Benchmark strength was exact DNS-rebinding analysis. | Not required since 6 December 2026 (see below). "Review rate limited" and "Review skipped" are not a review of that head. Never merge autofixes without re-deriving and testing the invariant. |
| cubic | Semantic review of correctness, isolation and evidence contracts: one automatic review when the pull request leaves draft, more on request (`cubic.yaml`). | Removed from required contexts by explicit operator approval after monthly quota exhaustion; previous findings remain actionable and absent review is not approval. |
| CodeScene | Structural code-health and maintainability analysis of the PR delta. | Required by current master rules; meet the gate or obtain a separately approved rule change, never silently suppress it. |
| Qodo | Was an independent semantic/cross-file review. | Gone: the trial ended and the App left (#258, closed 9 September 2026). No check, status, review or comment on the eleven pull requests merged 6–8 December 2026. |
| SonarQube Cloud | Whole-tree and PR-delta static analysis with low content permission. | Required by current master rules. Validate findings and satisfy the required Quality Gate without bypass. |
| Codacy | Multi-analyzer static analysis and independent quota. | Required by current master rules; manually validate findings and collapse duplicate annotations by root location before counting. |
| Sourcery | Automatic review of every push, at most five re-reviews of a pull request, within 10,000 reviewed lines a month; project instructions in `SOURCERY.md`, the other settings in its dashboard. | Informational; a skipped check ("Auto re-review limit reached", a diff over the size limit, the monthly lines used up) is no signal for that head. On 8 December 2026 the month's lines were used up ("Reviews resume on 15 December 2026", PR #789). |
| DeepSource | Historical signal exists. | Absent: no check, status, review or comment on the eleven pull requests merged 6–8 December 2026. |
| CodeFactor | Fast independent static quota; benchmark recall was low with one control false positive and high App permission cost. | Required by current master rules. The historical 10-real-PR probation is not authorization to remove or bypass this requirement. |

Functional overlap is allowed because independent quotas improve availability.
Every App must still justify its false-positive, permission, cost, and failure-mode
budget. The measured baseline and decisions are in
[`reviewer-benchmark-67.md`](audits/reviewer-benchmark-67.md).

## Read every GitHub review surface

For the exact current head SHA, inspect all of the following:

1. **Review threads** — inline findings and their `isResolved` state.
2. **Submitted reviews** — the top-level review body; Sourcery often places its
   only substantive feedback here without creating a thread.
3. **Ordinary PR comments** — review guides, generated-fix reports, and bot
   follow-up messages are issue comments, not reviews.
4. **Check rollup** — verify the App check belongs to the exact head SHA and
   distinguish `success`, `failure`, and `skipped`.

Reading only unresolved threads is insufficient. That method found
CodeRabbit's four inline findings on PR #20 but initially missed Sourcery's
high-level review.

## Classify each finding

Record one disposition for every substantive finding:

- **accepted** — the finding is valid and fixed in the owned branch;
- **partially accepted** — the risk is valid, but the suggested implementation
  would weaken another invariant or uses unsupported semantics;
- **rejected** — concrete repository evidence disproves the finding;
- **duplicate** — another finding already covers the same root cause;
- **follow-up** — valid but out of the linked Issue's scope; open a narrow Issue
  before merge;
- **noise** — style, marketing, or generated prose with no engineering action.

A rejected suggestion still needs a short technical reason. Examples from the
measured sample:

- Relaxing exact CI job-set assertions was rejected because those assertions
  deliberately make ungoverned jobs visible.
- Sharing executable constants between the release packer and verifier was not
  accepted because a verifier that imports producer policy can repeat the same
  defect. A declarative shared specification is only acceptable if independent
  sabotage still detects producer/checker disagreement.

## Validate before resolving

For accepted findings:

1. Reproduce the defect or demonstrate the missing contract.
2. Implement the root-cause fix on the Issue branch.
3. Add focused regression and bilateral sabotage coverage.
4. Run focused checks, full preflight, and applicable security checks.
5. Push and verify all checks against the exact new head SHA.
6. Reply with the commit and evidence.
7. Resolve the thread only after the evidence exists.

Top-level review feedback has no resolvable thread. Add a PR comment recording
its disposition so it is not silently ignored.

## Generated autofix branches

Generated patches are untrusted review data:

- inspect every changed file and every omitted file;
- verify that proposed CLI flags and API fields exist in the pinned/current
  official interface;
- do not merge a stacked bot PR into the owned branch;
- reimplement the validated invariant on the linked Issue branch;
- close the generated PR as superseded once equivalent or stronger evidence is
  present.

PR #21 is the reference case: CodeRabbit correctly identified release defects,
but its generated branch could not update the workflow and required a stronger
exact-SHA candidate-manifest implementation. Sourcery's review of that branch
was still useful independent evidence.

## Merge record

Before merge, record:

- linked Issue and current head SHA;
- accepted/rejected/follow-up dispositions;
- unresolved-thread count;
- required checks for that exact head;
- live evidence when the change affects a real external boundary.

Live branch rules are authoritative for required contexts, including AI and
vendor checks. Reviewer role descriptions never override those requirements.
Re-read the rules for the target branch before each merge: the current master
rules require SonarCloud, Codacy, CodeScene, CodeFactor, GitGuardian and Socket
Security, alongside deterministic and security gates. Missing, neutral or quota-limited
review output must not be described as semantic approval or used to bypass a
required context. Rule changes require separate explicit operator approval.

### Operator-authorized cubic quota decision

The operator explicitly chose to proceed without a new cubic review after its
monthly free quota was exhausted. Only `cubic · AI code reviewer` was removed
from master ruleset `20321570` (36 → 35 required contexts). Every other required
context, strict mode, PR/thread-resolution rules, and bypass actors were verified
unchanged. No paid usage was authorized and previous findings were not dismissed.
[Public before/after audit](https://github.com/IvanSkainet/arena-agent/pull/495#issuecomment-7066662384).

### Operator-authorized CodeRabbit decision

On 6 December 2026 the operator chose to stop requiring the `CodeRabbit`
context. Only that context was removed from master ruleset `20321570`
(35 → 34 required contexts); the other rules, the conditions, strict mode and
the enforcement were compared before and after and are unchanged. The reason
was time: on PR #755 the CodeRabbit review arrived 40 minutes after the first
job started, `CI required` after 15, and CodeRabbit starts one review an hour
here (measured again on 7–8 December: seven reviews, never less than 61
minutes apart, across pull requests).
[Record of the change](https://github.com/IvanSkainet/arena-agent/issues/508#issuecomment-7451601192).

What did not change: CodeRabbit still reviews, a thread it opens still has to
be answered before the merge (`required_review_thread_resolution`), and for
security-relevant changes its review of the merged head is still waited for.

### Operator decisions of 12 December 2026: Codacy and three more contexts

Codacy went red on every pull request with a test: the organization's coding
standard had almost every pattern on (Pylint 344 of 344, Opengrep 2552 of 2553).
The operator changed the standard, not the gate: nine patterns off and two
parameters of `C0103` widened; the rules that are right for `arena/` stay on,
and Pylint does not read `tests/` (`.codacy.yml`). The list, with the reason
for each, is in
[#814](https://github.com/IvanSkainet/arena-agent/issues/814).

The same day the operator added three contexts to master ruleset `20321570`
(34 → 37 required contexts): `GitGuardian Security Checks`,
`Socket Security: Pull Request Alerts` and `Socket Security: Project Report`.
`SonarCloud Code Analysis` and `CodeFactor` accepted a status from any source
and are now bound to their Apps, so every required context names the App that
may report it. The name, the target, the conditions, the enforcement, the bypass
actors (none) and the other rules were compared before and after and are
unchanged. The reason for these three: their settings live outside the
repository, so a pull request cannot rewrite them, while the job lists of
`CI required` and `Security required` are workflow files a pull request can edit.

Not required, and why: `code/snyk` ("Code test limit reached" on every pull
request), `security/snyk` and `qlty check` (red on open pull requests, not yet
triaged), `codecov/patch` and `semgrep-cloud-platform/scan` (they do not report
on every pull request, and a required context that never arrives blocks the
merge), `DeepScan` (a commit status posted in the operator's name, which cannot
be bound to an App), CodSpeed (a timing measurement).

### What reported on the eleven pull requests merged 6–8 December 2026

Read on 8 December 2026 from the check runs, commit statuses, reviews and
comments of the merged head of each, in the order they were merged:
pull requests #746, #752, #755, #761, #762, #763, #769, #770, #781, #779, #778.

| Integration | On how many of the eleven | Result on the merged head |
|---|---|---|
| CodeRabbit | 11 | "Finished" on 5, "Review rate limited" on 6 |
| Sourcery | 11 | check success on 10, skipped on 1 ("Auto re-review limit reached", #778) |
| cubic | 11 | a review on every one; the head it reviewed was the merged head on 2 |
| Graphify | 3 | check success on #781, #779 and #778, the three merged last |
| Codacy, SonarCloud, CodeScene, CodeFactor | 11 | success |
| Codecov, CodSpeed, CodeQL, zizmor, GitGuardian, Socket, DeepScan, `qlty check`, `qlty fmt` | 11 | success |
| Mergify | 11 | neutral: it reports the queue and protections and does not review |
| Snyk | 11 | `security/snyk` success; `code/snyk` error on 1 ("Code test limit reached", #778) |
| Corgea | 11 | skipped on all eleven ("You've exceeded your plan limit"): no signal |
| Aikido | 1 | skipped ("Check skipped", #752) |
| Qodo, DeepSource | 0 | nothing |
