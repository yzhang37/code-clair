# Clarity: repository-independent code review

This is the upstream source repository for Clarity. Its root contains `engine/`, `initial/`, and this project's own `current/`, without an enclosing `.clarity/` directory. Installation in another project creates a regular `.clarity/` directory inside the chosen host directory.

| Location | Responsibility | During installation or update |
| --- | --- | --- |
| [engine/](engine/) | Review model, the single Principles source, workflow, role prompts, programs, and release metadata | Deployed from the selected upstream Git commit |
| [initial/](initial/) | Factory recovery materials, including rule and case templates | Deployed unchanged from the selected upstream Git commit, alongside `engine/` |
| [current/](current/) | Rules and fixed cases: the project's Registry | Copied from the selected release on first installation; existing host content is preserved |
| [setup.py](setup.py) | Software installation, updates, source records, and Make integration | Deployed so the host can update itself later |
| [Makefile](Makefile) | Upstream offline test entry | Not copied to the host; the installer generates the host's review entries |

The upstream and host layouts relate as follows:

```text
code-clair/                  host-project/
├── .git/                    ├── .git/
├── setup.py                 ├── Makefile
├── README.md                └── .clarity/
├── Makefile                     ├── setup.py
├── engine/                      ├── README.md
├── initial/                     ├── Makefile
└── current/                     ├── engine/
                                ├── initial/
                                └── current/
```

The host can track `.clarity/` in Git; it is not a nested Git repository or submodule. The default **no** tracking choice leaves the index unchanged. Choosing **yes** stages the sidecar and generated Make integration without committing. For installations first made at a Git root, the upstream download cache, installation records, and review runtime state live under `clarity/` in the Git common directory, usually `.git/clarity/`; other installation locations use the local state directory described below.

## Installation and updates

Enter the directory where you want to install Clarity and run:

```sh
curl -fsSL https://raw.githubusercontent.com/yzhang37/code-clair/main/install.sh | sh
```

The installation target is always `.clarity/` in the current directory. That directory can have no Git repository, belong to a mature Git project with business code, history, build files, and uncommitted changes, or be a subdirectory of an existing Git repository. The installer does not move the target to a parent Git root or initialize Git for you. The machine needs working Git, curl, and Python 3.10+. Git downloads the release; its use does not require the target directory to be a Git repository.

A new installation without `--ref` selects the highest stable release from its chosen source, using numeric version comparison. The bootstrap obtains its manager from a fixed formal-release commit. Prereleases and untagged development commits are available through an explicit `--ref`; they are not silently substituted when the source has no stable release. Later updates retain the selected source and selection mode. Existing installations with an older recorded ref, including `HEAD`, keep that ref's meaning rather than being silently switched to stable-release tracking.

The entry follows this sequence:

1. Check whether the current directory already contains a `.clarity` directory, including an installation with missing program files.
2. If present, ask whether to update, the default, or reinstall while keeping existing data.
3. If update is selected, upgrade directly, retain the existing Git tracking choice, and do not ask about tracking again.
4. For a fresh installation outside Git, install the files without managing Git.
5. For a fresh installation inside Git, ask whether to add `.clarity` to Git tracking; the default is **no**.

Installation and reinstallation use the selected committed release for both `engine/` and `initial/`, without generating or rewriting their contents. The source of the host's `current/` depends on what exists before installation:

| Host state | Treatment of `current/` |
| --- | --- |
| No `.clarity/` directory | Copy the selected release's `current/`, including its existing rules and cases |
| `.clarity/current/` already exists | Preserve every existing file and the directory's contents, including an empty or incomplete directory |
| `.clarity/` exists but the entire `current/` directory is missing | Copy the same release's `initial/` verbatim into `current/`; this also applies to updates |

Reinstallation restores missing factory programs and `initial/` while keeping existing `current/`; it asks about Git tracking again. If you manually delete everything in `.clarity/` except `current/`, run the installation command above again to restore the software. If you manually delete the whole `.clarity/` directory, that command performs a first installation with the selected release's `current/`. Missing individual user files are not filled into an existing `current/`, and its content is not merged or repaired automatically.

Recovery copies `initial/` as it is. Its contents may still be templates requiring owner input before review; successful software restoration does not mean that those materials are ready for code review.

Installation and updates generate the host Make entries regardless of the tracking choice. Choosing **no** excludes an untracked sidecar through the local Git `info/exclude`, leaves the index unchanged, and does not change the shared `.gitignore`. Choosing **yes** stages the programs, templates, current materials, and generated Make entries without committing. Existing staging of business files is preserved. Only the added integration is staged for the host Makefile, without including its other working-tree changes. Answering no does not automatically remove already tracked files from Git.

After installation, update directly:

```sh
./.clarity/update
```

Updates replace the factory programs, `initial/`, and any existing runtime snapshot. While `current/` exists, updates and reinstallation retain its contents, model and timeout preferences, and adopted review basis. When the whole `current/` directory has to be restored, old adopted text is retired so it cannot override the restored materials; the next explicit review prepares their basis. Updates do not ask about Git tracking again. Directories without Git can also update.

The first installation defaults to HTTPS from `https://github.com/yzhang37/code-clair.git`. Later updates reuse the selected source and version selection. To synchronize from a local repository, run in the installation directory:

```sh
./.clarity/update --source ../code-clair
```

To switch back to GitHub:

```sh
./.clarity/update --source https://github.com/yzhang37/code-clair.git
```

Maintainers can also run the upstream management program directly from the target directory:

```sh
python3 ../code-clair/setup.py install --source ../code-clair
```

To select an unpublished local commit deliberately, add `--ref HEAD`. Local synchronization reads committed source; it does not distribute the maintainer's uncommitted working-tree changes.

The underlying `setup.py install` and `setup.py update` commands remain available with `--repo`, `--source`, and `--ref`. An explicit `--repo` installs only in that directory, without resolving it to a parent worktree root. Noninteractive installation can use `--track yes` or `--track no` to specify the tracking choice; otherwise it uses the prompt's default. An explicit `--ref` preserves the selected Git tag, branch, or commit; stable tracking retains the intent to follow stable releases rather than pinning the tag chosen by the last installation. The actual full commit is recorded for either selection mode.

## Versions and update checks

New Clarity releases use four numeric components: `MAJOR.MINOR.PATCH.REVISION`. This series starts at `1.1.5.1000`; each subsequent release increments the last component, for example `1.1.5.1001`, while the first three remain `1.1.5`. This is Clarity's version format, rather than standard three-component SemVer.

Every component is a nonnegative decimal integer with no leading zero; `0` is valid, while `00` and `02` are invalid. Components compare numerically: `1.1.5.1000 < 1.1.5.1001` and `4.2.0.1000 < 4.10.0.1000`. A version is not a floating-point number or a lexically sorted string. Existing three-component releases remain readable and comparable with an omitted revision treated as zero; their recorded spelling, tags, and commits remain unchanged. Thus `1.1.5 < 1.1.5.1000`, and `1.1.5` has the same precedence as `1.1.5.0`.

| Release change | Version change |
| --- | --- |
| Release in the current series | `1.1.5.1000` to `1.1.5.1001` |

Compatibility covers supported commands, parameters, exit codes, configuration, and installation/update behavior; a version increment does not authorize replacing a host's `current/`. Prerelease and build suffixes remain supported: `1.1.5.1000-rc.1` precedes `1.1.5.1000`, numeric prerelease components reject leading zeros, and build metadata after `+` never changes version precedence.

The single maintained declaration is [engine/release.json](engine/release.json), deployed unchanged as `.clarity/engine/release.json`. It carries `product_version` and the UTC `built_at` timestamp. The installer obtains the actual full commit from Git; it is not handwritten into a file within that same commit. Installation time is recorded separately as `installed_at`. Both local-source and HTTPS installations of the same release retain the same build timestamp; installing or rebuilding old code later does not make its product version newer.

A formal release requires the matching `v<product_version>` Git tag to point to its exact commit and agree with its metadata. Published tags and release content are immutable. An untagged commit is identified as a development build even if its version declaration still contains the preceding release's number. A package without release metadata is unversioned; a known commit remains useful evidence, but the installer does not invent `0.0.0`, guess a historical release number, or use installation time as build time. The first numbered formal release is `1.0.0`.

Run from an installed host:

```sh
./.clarity/update --version
./.clarity/update --check
./.clarity/update
```

`--version` reads the local installation identity offline, without requiring a Git executable, an Agent, or the ACP Python environment. It reports the release or development/unversioned state, actual commit when recorded, build and installation times, source and selection, and changed or missing factory files. Host `current/` changes are not factory-program modifications.

`--check` retrieves the selected source's candidate and compares it without deployment. It may refresh the download cache; it does not rewrite installed programs, `current/`, model configuration, hooks, the Git index, or the installation record. A failed network operation or insufficient identity evidence is reported as unable to confirm, not as up to date.

Comparison distinguishes a newer candidate, the same release and commit, an older candidate, conflicting identity, development history, and unknown or diverged history. The same formal version number pointing to different commits is an identity conflict. Dates and the alphabetic value of commit hashes do not resolve it. Factory modifications remain visible and retain the existing overwrite protection.

Default update does not silently downgrade to an older candidate. An explicit version selection, for example `./.clarity/update --ref v1.0.0`, requests that exact version, including a deliberate downgrade; it does not reset user materials or preferences. Deploying an old release retains its old identity. Withdrawing a faulty implementation in the current series uses a new revision number, never a later timestamp on an old version. There is no separate system-snapshot or factory-reset subsystem.

Version equality does not skip repair: an update at the same version can still restore missing factory programs or restore an entirely missing `current/` from that release's unchanged `initial/`, under the rules above. Existing modified factory files remain protected. The installation record's existing `version: 1` identifies its record format, not the Clarity product release.

Older installations keep their recorded source, ref, user materials, and preferences. Updaters through `1.1.5` only understand three-component releases, so rerun the current installation entry once to install the four-component-aware manager; it detects the existing sidecar and defaults to updating while preserving `current/`. Subsequent updates use the installed `./.clarity/update` entry. Rerunning the installer also makes newer query flags available without deleting the sidecar. If an old updater copied new release metadata but did not record tag verification, the product number is shown with an `unverified` release type until a verified update by the new manager records that identity. A known lower product number is still treated as older in this state. Version reporting does not retroactively assign a formal release to an old unversioned package.

## Installation records and protection boundaries

At an existing Git root, Clarity uses `clarity/` in the Git common directory to preserve existing review configuration and records. Outside Git, or when installed in a repository subdirectory, local state lives in `.clarity/.local/`. If the user later creates a Git repository at that directory, its existing local state remains in use, including review configuration and records. The generated `.clarity/.gitignore` excludes local state and Python caches. Download caches are isolated by source, and a failed source switch leaves the selected source unchanged.

Records include the current and previous sources, actual commits, release identity, version-selection intent, deployed-file hashes and permissions, Git tracking choice, and Make entry. Missing factory files can be restored, while locally modified factory files and new paths occupied by local files remain protected against overwrite. When a tracked sidecar is cloned without its local records, updating first matches its remaining factory files against upstream history, checking at most the latest 200 ancestors. The Makefile and ignore file generated by that version are checked too; recognizing an existing directory does not grant ownership of arbitrary local files. Retained local installation records do not require manual cleanup merely because factory files or the whole sidecar were deleted.

Installation and updates provide targets in `.clarity/Makefile` and an include entry in the effective host Makefile, creating a host Makefile when needed. This also applies when tracking is declined or the directory has no Git repository. Existing Makefile content and the default build target are preserved. Conflicting targets owned by others and locally modified managed blocks are not overwritten.

The complete release is prepared before deployment, and a write failure restores the original files. When tracking is chosen, the Git index is also read back and restored within the same transaction. Installation, existing code review, and combined maintenance use the corresponding exclusive locks. Locks and backups left by forced termination or failed rollback require inspection and are not deleted based on age. Cross-file atomic switching during power loss is not guaranteed.

Software installation does not automatically enable commit review or initialize Git. Manual code review can read a plain project directory; Git repositories also retain review of committed and staged snapshots. A new review configuration saves the host's local rules separately from the code under review, as described below; this does not add `.clarity/current/` to Git. Clarity's own activated hook does not keep blocking commits after the whole sidecar has been removed; hooks owned by other tools are left untouched.

## UI language

Interface messages support `en`, `zh-Hans`, `zh-Hant`, `es`, `fr`, `de`, `it`, and `ja`. Selection is automatic from the operating system's preferred UI languages, with English as the fallback. Set `CLARITY_LANG` to override that choice, for example:

```sh
CLARITY_LANG=fr ./.clarity/update
```

[i18n.py](engine/runner/i18n.py) uses the Strategy pattern for OS language detection and a gettext Chain of Responsibility for regional language, base language, then English fallback. Catalogs load on demand. Adding a language requires a JSON catalog in `engine/runner/locales/` and any necessary alias or fallback data, without a class per language. The 10,000-catalog test checks scalability with synthetic data; it does not represent 10,000 translated languages.

Localization applies only to interface labels, help, errors, and progress. Rule text, `initial/`, `current/`, engine documents and prompts remain in their original language. Model inputs, evidence quotations, and original model reasoning in reports are not translated; values inserted into UI messages retain their original text.

## Running reviews in a host

Review requires Python 3.10+ with `venv` and `pip` and an installed, authenticated local Agent. The project directory does not need a Git repository or tracked files. Pi and Codex use the same ACP Python client through their existing ACP adapters. First installation includes the selected release's existing rules and cases. Check that `.clarity/current/rules.md` expresses the standards you want to use, then run from the host directory:

```sh
make review
```

For a new review configuration, Clarity prefers an installed Pi, then Codex. Use `CLARITY_AGENT=pi make review` or `CLARITY_AGENT=codex make review` to choose explicitly on that first review. The choice is saved; later reviews and software updates retain it. Existing `codex_bin` configurations keep their Codex executable preference and now connect through ACP.

The first review that has text to examine prepares the pinned Python dependencies, including ACP 1.0.0 and MCP 1.30.0, in a private user cache. It does not install packages into the host project or global Python. An ACP adapter already on `PATH` is used directly; otherwise Clarity uses `npx` to run its pinned adapter package, so Node/npm must be available for that fallback. Pi or Codex itself must already be installed and authenticated. Model and account availability are determined by that Agent; Clarity does not copy credentials into review reports.

For Codex, the selected ACP adapter manages its companion Codex program by default. Clarity overrides that choice only when `codex_bin` is explicitly configured. The saved `agent_bin` records local executable discovery; the adapter determines the companion executable it launches.

The saved `model` remains optional. Without an explicit model, Pi uses the user's local Pi provider and model settings; Clarity does not maintain a provider catalog. An explicit model is selected through the Agent's advertised ACP model options. Other ACP agents can be selected with `CLARITY_AGENT_COMMAND`, a JSON argument array saved as `agent_command` when preparing a new configuration. The review workflow and result checks are shared; Clarity does not parse each Agent's native CLI output.

The installer copies release materials and prepares Make entries. It does not rewrite the rules for the host or certify their quality. Preparing a new review requires readable, nonblank rules to establish its formal basis, with a message to fill the rules and run again when they are missing. Rules are not rejected merely because they match `initial/`; writing quality is checked through the explicit material-quality entries. Software installation and recovery impose no review-readiness requirement on `initial/`. Code review does not require cases or a passing material-maintenance result, and does not invent a fixture-validation result for a check it did not run.

On the first `make review` or `make review-staged`, missing configuration and the runtime engine snapshot are prepared automatically, without installing a Git hook. Complete existing configuration is retained while `current/` is preserved. A new configuration, or one rebuilt after restoring the whole `current/`, saves the active local rules as its adopted basis, including when HEAD contains older rules. Later local edits are candidates; running review again or passing material checks does not adopt them automatically. Local-basis code review uses the saved formal text without reading current unadopted material; its input record identifies the rules actually used. The saved rules are bound to the project directory and hashed; the task fixes their identity, configuration, and code version before starting, with source and rule quotations checked against that saved evidence. Existing case metadata may remain in older configuration without making cases required inputs to code review. Complete existing Git-based configurations retain their Git basis semantics. Restoring an entirely missing `current/` retires the prior adoption, as described above.

The existing host entries serve three tasks:

| Task | Entries | Scope |
| --- | --- | --- |
| Maintain cases | `make review-fixtures-quality` | Check complete fcases against the single Principles source |
| Maintain rules | `make review-rules-quality`, then `make review-rules` | Check the same rules version against Principles and fixed cases plus GOLD; the author revises rules and repeats both checks |
| Review actual code | `make review`, `make review-staged` | Apply the adopted formal rules directly, with independent first reviews, counterevidence checks, and a summary |

The first two tasks are not prerequisites for ordinary code review. Their checks do not automatically revise materials or retry until they pass. The existing `make review-engine` entry explicitly combines case quality, rule quality, and fixed regression in that order; it is a convenience for material maintenance, not a fourth task or a code-review gate.

For Pi and Codex, `make review` fixes the current working code as a private Git review version, including unstaged and eligible untracked files. It leaves the host's branch, HEAD, index, and working files in place. `make review-staged` fixes the actual index instead, including an initial staged version before the first commit. A project without a Git repository uses a private object store in Clarity's review state. If the Git executable itself is unavailable, Clarity freezes ordinary directory files directly instead; neither path initializes the project as a Git repository. The no-Git fallback supports file/directory selection and ignores, while Git history comparisons and pathspec magic require Git. Later working-tree edits do not alter an existing task or invalidate its saved conclusions about that fixed version.

The default required scope is the selected version. Callers can narrow it directly through the existing Python entry or Make's `REVIEW_ARGS`:

```sh
make review REVIEW_ARGS='--scope changes'
make review REVIEW_ARGS='--scope changes --baseline main'
make review REVIEW_ARGS='--include src/ --exclude src/generated/'
make review REVIEW_ARGS='--line-range src/api.py:40:40 --no-follow-context'
make review REVIEW_ARGS='--merge-target main --scope changes'
```

`--target` accepts `working`, `index`, or a Git revision. `--baseline` fixes the old version; by default it is HEAD for a working/index review, or the selected commit's parent for a commit review. `--scope changes` selects changed paths between the two fixed versions. Repeated `--include` and `--exclude` values use Git pathspec and further filter that selection; explicitly included ignored paths can be captured from a working directory. `--line-range path:start:end` selects inclusive current lines and can be repeated. `--merge-target` constructs the proposed merge in private Git objects and reports conflicts without rebasing, merging, or editing the host checkout. It does not fetch branches automatically.

Associated-source investigation is on by default. Reviewers choose their own starting points, searches, and evidence reads. A related file outside the required paths, or an issue outside selected lines, may be reported as an advisory but does not block this review. `--no-follow-context` restricts current source reads and searches to the selected paths or fragments; the same selected paths' changed baseline text remains available as comparison evidence. The required target list never grows merely because a reviewer follows a dependency.

A task persists its fixed version, formal rules, progress, raw model records, and results. Two independent first reviewers, counterevidence review, and synthesis record a valid conclusion and reason for each required file or fragment. They can return useful subsets of target assessments and continue from saved target conclusions and investigation records. Every stage need not retrieve every character of every source file; listing or reading a path alone is also insufficient to establish a semantic conclusion. Evidence quotations and finding identities still pass the existing validators.

D01's [cumulative finding ledger](https://bluorion.atlassian.net/wiki/spaces/Engineerin/pages/1187840575) is included in Clarity **1.1.5.1006**. Its 38 deterministic checks passed with the English interface, and the full offline test run passed 795 review-runner tests and 103 installation/release tests, 898 total. Later workflow and prompt revisions were separately checked through actual prompt assembly. These checks use deterministic fixtures and do not establish real-model semantic reliability. These implementation checks did not run real model reviews or replace fixed task engines. An installation update supplies the new engine for later tasks; existing tasks keep their bound engine.

Daily code tasks accumulate finding dispositions separately from target assessments. Each reply supplies only this batch's `findings`, `resolved`, target conclusions, and investigation updates; omitted old records retain their saved state and validated evidence. The reply is still a complete JSON object under the supplied schema, without repeating the complete history. The optional `finding_decisions` list contains `{id,status,reason}` records with `confirmed`, `dismissed`, or `pending` status. Unfinished investigation uses explicit `pending` and does not count as completion. A new confirmed or pending ID needs validated finding evidence in that batch; an old ID may reuse its saved evidence, and a dismissal needs a reason. Once accepted, an ID keeps its source path and line and its rule path and line; a finding at a different location needs a distinct ID while the original record remains. Legacy finding plus `unresolved_ids` can still mean a retained confirmed issue awaiting explanation. A finding remains subject to the required review chain, and target coverage cannot substitute for finding disposition. Legacy synchronous helpers and material tasks retain their own strict handoff contracts.

The prompt's `finding_progress` gives exact pending and frozen conflict IDs and counts, separately from target coverage; result JSON groups these counts by stage rather than adding the independent reviewers together. `remaining_targets` lists targets still available for automatic investigation. A frozen target is withheld from automatic investigation and its cached clear/issues assessment is removed from effective coverage; the original deliveries and other accepted finding conclusions remain saved. Same-result resubmissions retain useful additions without counting completion again; feedback identifies handled IDs and the actual remaining work. Within one fixed-version, stage, and reviewer execution unit, opposite valid conclusions for the same stable ID preserve both deliveries and freeze that finding's automatic reinvestigation. Bad structure or quotations do not create a valid conflict or overwrite an accepted conclusion. Third submissions, new sessions, recovery, and later stages cannot silently unfreeze it. The two independent first reviewers remain separate; an unfrozen finding's first cross-stage counterevidence conclusion can still reverse the first review's judgment.

An in-scope pending finding cannot produce `clear`. Once other actionable work is finished, an in-scope frozen conflict stops normally as `needs_attention`, preserving the incomplete reason and targets still lacking valid conclusions. This is an unresolved review result, rather than a confirmed bug or an `interrupted` execution failure. Pending or conflicting findings outside the selected scope remain unverified advisories and do not block the review or expand the required scope. Stage checkpoints keep `finding_ledger`; the result JSON's `finding_ledgers` provides the complete retained messages, evidence, reasons, sources, and order for external inspection. `attention_gaps` identifies in-scope frozen gaps, and `review_complete` remains false. The final ACP answer retains its exact text; only a verified delivery identity allows reuse of an accepted message, while a separate answer with identical JSON remains a separate retained delivery. Prompts receive work and state projections rather than the entire raw history on every call.

An unfinished investigation can save its focus, established facts, evidence references, open questions, and next steps before any complete file conclusion exists. Later calls receive that record along with the completed-target ledger. Codex keeps a separate private native session for each reviewer and stage and loads it again when supported; if the session cannot be loaded, the new session reconstructs the investigation from its saved record. Pi receives the same investigation record; native Pi session loading is not provided by this release. Users do not manage session tokens.

Returning partial work without a new whole-file conclusion does not itself interrupt a task. Repeated partial replies that add no saved investigation, target conclusions, findings, or resolutions stop with an explicit stalled-work reason. Each reviewer's execution state and stopping reason remain visible while the other continues. A pause request does not erase a genuine failure, and resuming a still-active worker neither launches a duplicate nor cancels a pending pause.

The foreground waits 30 seconds by default. `--wait` changes only that wait; `--wait 0` returns after starting the worker. Reaching it reports **Review still running** while the same worker continues, rather than killing the review or treating elapsed waiting time as a code finding. The Pi/Codex job path does not inherit the former 600-second model-call deadline. Real authentication, protocol, or process failures remain visible as interrupted tasks with their saved progress.

```sh
make review-status
make review-resume
make review-pause
```

These commands select this working directory's latest task without requiring an Agent session token. `review-resume` resumes the same fixed version and saved stages when work is resumable; `needs_attention` is a normal terminal result and does not restart the same task or unfreeze findings. Pause is a request to stop at the next saved stage checkpoint after the current model call; it does not promise immediate cancellation. Python `status`, `resume`, and `pause` also accept `--task PATH` and `--json`; `--wait` and `--json` can be passed through `REVIEW_ARGS`. Tasks are stored under `tasks/` in the existing review state directory. An operating-system service, automatic restart after reboot, and automatic replacement by a later working version are not provided.

Pi and Codex share one persistent read-only source view per task: `current/`, changed or deleted `baseline/`, and a metadata-only `context.json`. Pi exposes `clarity_list_files`, `clarity_read_file`, and `clarity_search` through its explicit extension; Codex exposes MCP `list_files`, `read_file`, and `search`. The tools provide source on demand without copying the whole repository for every model call. Inventory pages contain at most 100 paths; a null line count has not yet been computed. Source reads return at most 200 lines and 16,000 Unicode characters, with exact continuation cursors and original line labels. Those display labels are not part of the source quotation. Clarity MCP entries are tools, so an empty MCP resource list does not establish missing source access.

The context tools cannot write files, execute the project, browse, or read the live checkout. Codex shell and unified execution remain disabled, and host filesystem and terminal callbacks remain denied. These boundaries are not a claim of universal operating-system confinement. Custom ACP Agents do not receive the new Pi/Codex frozen-context tool interface.

Source identity is checked against its Git blob when requested. Strict UTF-8 and explicitly BOM-marked UTF-16/32 remain supported. Binary resources, links, submodules, and undecodable content have explicit per-item limitations; they do not crash discovery or stop other text from being reviewed. A `not_reviewable` assessment retains the limitation and cannot be used to skip ordinary readable source. If every selected item is unsupported content, the result is `not_run` without calling a model, rather than code approval. A completed report does not claim the unsupported content received a text review. Required formal rules must remain readable and valid.

The new Pi/Codex snapshot and tool path has no old 1,500,000-byte whole-source packet limit, including for plain directories. Codex still checks the fully assembled single request against its known 1,048,576-character input limit; this is distinct from a model token window and does not apply to Pi. Material checks retain their own closed inputs, capacities, and configured call deadlines. The legacy inline helpers and their original limits are retained for compatibility, rather than becoming the new context path.

CLI success when starting, pausing, or observing a task is not review approval: read `CLARITY_STATUS` or the JSON `status`. Only `clear` identifies a completed selected-scope review without blocking findings or unresolved gaps. `issues` identifies completed blocking findings; `needs_attention` identifies a normal stop with unresolved review gaps. Both return exit code 1. Actual execution failures remain `interrupted` with exit code 2; `running`, `paused`, and `not_run` also do not establish a pass. Partial findings remain visible while later work continues. The optional hook reviews the actual staged changes (`index` with `scope changes`) and follows related context by default. It checks the actual status instead of treating a successful background launch as approval; its 600-second foreground wait does not terminate the background review.

To also enable review during Git or SourceTree commits, explicitly run the optional hook activation:

```sh
make review-install
```

It prepares missing review configuration, installs Clarity's commit hook, and preserves existing configuration and adopted basis. It does not run a semantic review and is not a software update command. Use `./.clarity/update` to update the programs.

The two quality checks share one checker and the single Principles source, checking the writing quality of complete rules and complete fixtures respectively. `review-rules` hides GOLD while independently classifying samples, compares fixed expectations, and then checks rationales and scope. A failure to extract or parse a regression sample leaves that regression incomplete; it is not itself a Principles-based writing-quality verdict on the complete fcase. `review-engine` combines case quality, rule quality, and fixed regression, producing only working-tree material-maintenance results. It does not establish a passing code review, rewrite formal materials, or update their adoption records.

The Reviewer reports review results; an activated Git hook decides whether to permit a commit. After hook activation, normal staging, commit-message entry, and committing in SourceTree trigger the review. To commit despite a review that did not pass, add `Review-Bypass: your one-sentence explanation` on a separate line in the commit message. The hook records all known findings and the actual review status in that commit message before allowing the commit. The explanation needs no AI approval, and bypassing does not change unresolved or incomplete status.

Use `make review-respond RESPONSE='your verbatim response'` for code-review responses and `make review-engine-respond RESPONSE='your verbatim response'` for material-maintenance responses. Responses are saved only in their respective records; they do not automatically change rules or fixed expectations, or generate learn candidates.

## Material and review boundaries

Objects, responsibilities, and terminology are maintained in the [Engine model](engine/README.md). Writing quality for rules and complete fcases uses the same [Principles and teaching comparisons](engine/principles.md). Read them before writing or revising materials, and follow the [workflow](engine/workflow.md) to check material quality and rule compatibility.

`current/rules.md` is a standalone standard for writing and reviewing code. `current/cases/` tests rules using fixed positive and negative expectations, premises, rationales, and scope; it adds no code criteria. One Markdown file manages one case, with additions concerning the same judgment kept in that file. Template headings and unfilled fields are not formal review basis materials; empty templates do not make code pass automatically.

Ordinary review freezes the selected code and its formal rules, then organizes independent code review, counterevidence checks, and a summary. It does not run material quality or fixed-case regression first, or use their previous results as permission to start. Tracked cases can remain ordinary files in the code snapshot; they add no code criteria and do not trigger those separate material tasks. Full capabilities, exit codes, record locations, and limitations are documented in the [runner guide](engine/runner/README.md). Call failures or quotation and coverage gaps cannot be marked as passes. Passing fixed cases does not prove that unknown code has no false positives or missed findings. Automatic knowledge organization is not integrated.

## Upstream verification

Run `make test` in this repository. Offline tests use temporary upstream and host Git repositories, plain project directories, and deterministic ACP agent fixtures to check the review flow, Make integration, installation, and updates. They do not run target business programs or real model reviews. The upstream Makefile does not provide host `review` targets.
