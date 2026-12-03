# AMSYOS Node, protocol 1 (node 2.1.9)

How the node program (`node/`, Rust) and the Gateway talk (spec v2 §26). The kernel's side is
`kernel/nodes.py` (models, table, join codes), `gateway/node.py` (routes) and
`drivers/node.py` (placing jobs). JSON everywhere; every message is one WebSocket text frame
of at most 64 KiB. Nothing ever dials into the node. Node 2.1 adds the folders its person
allowed, read in place (§6, spec v3 §8.3); a 2.0 node says none, and gets no such job. Node
2.1.2 puts the Python job module on every job's PYTHONPATH and keeps a server warm (§4).
Node 2.1.4 plans with the memory its cgroup allows and says when a job ran out of it (§4).
Node 2.1.5 removes a deployment from afar (`undeploy`, §5), frees the builds no deployment uses
and says what each deployment holds of the disk (`disk`, §2 and §4). Node 2.1.6 sends the log
it kept of a job when the kernel asks (`log`, §5); 2.1.7 keeps job logs 7 days (§5 `log`). 2.1.9: profiles (§4), Windows builds (§4), node.exec beside the slots (§5), self-update (§7). 2.1.14: the person sets
the slots at the machine (`amsyos-node slots <n>|auto`), and a running node takes them at once.
Node 2.1.8 rides out a restart of AMSYOS: its jobs go on and are recorded as they ended (§2
"When the connection drops", §3). A node that runs this program is of type `own` (spec v3 §17); a rented node, a machine
AMSYOS rents for the organisation, does not run it.

## 1. Joining

A manager of the organisation calls the service `node.join_code` (through `amsyos.run`) and
gets a code like `K7QD-M2XP-9HFA`: used once, expires within the hour. The person at the
machine runs `amsyos-node join <code> --gateway https://<host> [--server] [--name <name>]`.

The node makes an Ed25519 key pair on the machine, keeps the secret key in its own folder
(never sent anywhere) and sends:

```
POST {gateway}/node/join
{"code": "K7QD-M2XP-9HFA", "key": "<base64url, no padding, of the 32-byte public key>",
 "kind": "workstation" | "server", "name": "<at most 60 characters>", "machine": Machine}
```

`200 {"node": "n_…", "org": "t_…", "kind": "workstation", "ws": "wss://{host}/node/ws"}`,
or `4xx {"error": CODE, "hint": "what to do"}`. A code is used up only by a join that
succeeds.

`Machine` (bounded on the VPS; anything longer is cut). `ram_gb` (2.1.4) is the lower of the
machine's RAM and the limit of the node's own cgroup (a container, a systemd slice); `cpus`
counts the CPUs the node may use (its cgroup's `cpu.max`, the CPUs it may run on):

```
{"os": "windows" | "linux", "arch": "x86_64", "hostname": "PC2", "version": "2.0.0",
 "cpus": 8, "ram_gb": 31.9, "disk_free_gb": 210.4,
 "gpus": [{"name": "NVIDIA GeForce RTX 3060", "vram_gb": 12.0}],
 "software": {"blender": "4.2.1", "ffmpeg": "7.0.1", "ollama": "0.3.12", "python": "3.12.4"},
 "elevated": false}
```

## 2. The connection

`GET {gateway}/node/ws`, a WebSocket over HTTPS (port 443 through Caddy). The node dials out
and keeps the connection open; when it drops, it dials again after 1, 2, 4 … 60 s (with
jitter).

1. Gateway → `{"t": "challenge", "nonce": "<base64url of 32 random bytes>"}`
2. Node → within 10 s:
   ```
   {"t": "hello", "node": "n_…", "sig": "<base64url Ed25519 signature>",
    "machine": Machine, "services": ["t_amsyos.node.hello", …], "running": ["j_…", …],
    "slots": 1, "idle_s": 412, "load": 0.12, "folders": ["docs", …],
    "connections": ["crm", …]}
   ```
   `sig` signs the UTF-8 bytes of `"amsyos-node-hello\n" + node + "\n" + nonce`.
3. Gateway → `{"t": "welcome", "node": "n_…", "org": "t_…", "kind": "workstation",
   "beat_s": 30}`, or `{"t": "refused", "error": CODE, "hint": "…"}` and a close:
   4401 (unknown node or bad signature: join again), 4403 (the node was removed: join
   again), 4409 (a newer connection of the same node took over: stop this one).
4. Node → every 30 s: `{"t": "beat", "services": [...], "running": [...], "slots": 1,
   "idle_s": 412, "load": 0.12, "connections": [...]}` (`connections`, 2.1.13: §8). A node
   unheard for 90 s is offline. A connection stuck
   open with nothing going (a customer, 2026-11-26: 2 h 45 min, the TCP kept alive by a proxy)
   is ended from both sides: the Gateway closes a connection whose node has not beaten for
   120 s; the node (2.1.12) gives every send 30 s, reconnects when it has heard nothing for
   three beats, and, when its connection loop itself has not turned for 150 s, exits with
   code 75 so that what started it (the Windows task: RestartCount 999, every minute; a
   container's restart policy) starts it again.
   - `services`: the service ids switched on at the machine (§4). The kernel places a job of
     a service only on a node that lists it.
   - `slots`: how many jobs it runs at once (a workstation 1, a server about half its CPUs;
     the person sets it at the machine with `amsyos-node slots <n>|auto`, never from afar;
     from 2.1.14 a running node takes it at its next job and says it within 2 s). AMSYOS believes 1 to 16 (2 when a node says none) and sends a node
     no more jobs than that at once; those jobs take none of the organisation's other slots.
   - `idle_s`: seconds since the person last used keyboard or mouse; `null` on a server or
     where it cannot be read. A workstation takes a job that needs or may use a GPU only
     when `idle_s` ≥ 300.
   - `load`: the machine's CPU use, 0 to 1.
   - `folders` (2.1): the names of the folders its person allowed (§6), at most 32, each
     `^[a-z][a-z0-9_-]{0,39}$`; never a path. Anything else in the list is left out.
5. Node → (2.1.5) after it starts and whenever it changed, measured at most every 10 minutes
   (and a minute after a deploy or an undeploy; a walk of a big folder costs):
   ```
   {"t": "disk", "builds_gb": 2.3,
    "deployed": {"t_org.image.thumb": {"gb": 1.4, "image": "thumb@1.2.0",
                                       "since": "2026-11-25T10:00:00Z"}}}
   ```
   - `deployed`: each service a deploy put here (§5): `gb`, what removing it frees (its
     folder, and the build's image it runs from; an image several services share is counted
     for each, as `image` says; a file with another hard link frees nothing and is not
     counted); `image`, the image folder's name (empty for a deployment with none); `since`,
     when it was deployed.
   - `builds_gb`: the image folders and environments no deployment uses (§4 "Builds"): what
     the next cleaning removes once they are an hour old.
   The Gateway keeps both in the node's `machine` (`deployed` only for the node's own
   organisation's services, at most 200; sizes bounded), across hellos, and shows them; it
   believes none of it for anything else.

### Jobs

Gateway → node:

```
{"t": "job", "job": "j_…", "service": "t_amsyos.node.hello", "version": "1.0.0",
 "params": {...},
 "inputs": {"<name>": {"url": "https://…/node/in/<token>", "file": "in/<name>.<ext>"}},
 "folders": {"<name>": {"name": "docs", "path": "reports/2026"}},
 "outputs": ["<name>", …],
 "put": "https://…/upload/node/<token>/",
 "limits": {"cpu": 1, "ram_gb": 1.0, "gpu": "none" | "optional" | "required",
            "vram_gb": null, "max_runtime_s": 3600, "max_output_mb": 200}}
```

Spec v3 §20 (2.1.13, §8): a job of a service that declares keys also carries `"secrets":
["CRM_TOKEN", …]` (names, at most 20; never a value), and a tool of the organisation's
connection carries `"connection": {"name": "crm", "tool": "find_customer"}` in place of a
service the node switched on.

A job of a service (not `node.exec`) also carries `"serve_key": "<64 hex>"` (2.1.2): who may
share a warm server with it (§4), a digest of the service, its version, the workspace and who
pays (the organisation itself, or an order's buyer). The node compares it and never learns
what it is made of; a job without it gets a server of its own.

The node checks everything itself: the service is on its own list (else it answers
`refused`), `file` matches `^in/[a-z][a-z0-9_]{0,63}(\.[a-z0-9]{1,11})?$`, output names
match `^[a-z][a-z0-9_]{0,63}$`. `folders` (2.1, only for an input of `type: folder`): each
name must be allowed at the machine (else `refused`) and each path is checked as §6 says.

Node → Gateway, for a job it was sent:

| Message | When |
|---|---|
| `{"t": "state", "job": "j_…", "status": "running"}` | at once: the job is taken |
| `{"t": "state", "job": "j_…", "status": "running", "progress": 40}` | the `progress` file changed (at most every 2 s) |
| `{"t": "state", "job": "j_…", "status": "refused", "hint": "…"}` | not started: the service is not switched on, no free slot, or a GPU job while the person uses the machine. Nothing ran; the kernel places it again |
| `{"t": "state", "job": "j_…", "status": "succeeded", "outputs": {"<name>": "<name>.<ext>"}, "took_s": 1.4, "said": "…"}` | after every output file was put (below). `said`: the node's notes on out/ (files left out), and (2.1.3) when a job of a service left an output unmade, then the end of its stderr (stdout when stderr is empty); at most 2000 characters. The kernel fails a job that left a required output unmade, and keeps `said` and the files put as its `partial` |
| `{"t": "state", "job": "j_…", "status": "failed", "error": "INVALID_PARAMS" \| "SERVICE_ERROR" \| "TIMEOUT", "hint": "…", "said": "<the end of stderr, at most 2000 characters>"}` | the run failed. Without `error.json`, the hint names the exit code and the line of stderr that says why (the last one naming an error, else the last one; stdout when stderr is empty). 2.1.4: a job killed (exit 137) while the kernel's OOM killer killed (the node's cgroup's `memory.events` `oom_kill`, or the machine's `/proc/vmstat`, read by the node before and after) has the hint, and the first line of `said`, "out of memory: … the machine's limit is N GB, the job's own M GB (limits.ram_gb); K idle warm server(s) held X GB then". The kernel keeps `said` on the job (`amsyos.status` shows it), and any output put before, as `partial` |
| `{"t": "state", "job": "j_…", "status": "cancelled"}` | after a cancel |

Gateway → node: `{"t": "cancel", "job": "j_…"}`. The node stops the job's whole process
tree and answers `cancelled` (or nothing, if it never had the job).

`took_s` is the node's own measure and prices nothing: the kernel trusts no number a node
sends. Sizes and counts are bounded on the VPS.

### When the connection drops (a restart of AMSYOS)

AMSYOS restarts its Gateway and its dispatcher together (some 10-20 s): the connection drops
and the node dials again (above).

- The node keeps its jobs running while it is away, and keeps what it would have sent; after
  the next `welcome` it sends that, in order. Its `hello` names the jobs it still runs
  (`running`): the Gateway lets each go on when it is still placed on that node, for the
  node's own organisation, and not ended or cancelled; it answers `cancel` for any other.
- 2.1.8: after each `welcome` the node also says again the end (`succeeded`, `failed`,
  `cancelled`) of each job that ended in the last 10 minutes, at most 64: one sent as the
  Gateway went may be lost. The Gateway takes a job's end once and leaves the rest unanswered.
- The kernel takes up the jobs the stopped dispatcher left on nodes and waits for their ends
  (drivers/node.py `reattach`). A node away 10 minutes while it runs a job has the job failed
  (`PROVIDER_ERROR`, not charged). A node that dials in again without naming a job it had
  taken (it was restarted), and says no end of it within 60 s, has it failed the same way.
- A node before 2.1.8 does the first point too, but a file it could not put while the
  Gateway was away (§3) fails its job.

## 3. Files (2.0: through the Asset Store)

- **In:** `GET` each input's `url` (a short-lived signed link, about 15 minutes) and write
  the body to `file` in the job's folder.
- **Out:** for each `out/<name>.<ext>` whose `<name>` is one of `outputs`, `PUT
  {put}<name>.<ext>` with the file as the body (`Content-Length` set). `200 {"ok": true}`;
  each name once; at most `max_output_mb` each. Then the `succeeded` message names them. A
  file whose name is no output is left out (and said in `said`).
- 2.1.8: a `GET` or `PUT` that finds the Gateway away (no connection, a broken body, or
  `502`/`503`/`504` from the proxy in front of it) is tried again after 2, 4, 8, 16, then
  every 30 s, for up to 10 minutes; a `PUT` tried again that is answered `409` was put by an
  earlier try. The job stays in `running` meanwhile.

The links are signed by the kernel for this job and this node only, and expire.

## 4. On the machine

- **Switching a service on** is done only by the person at the machine:
  `amsyos-node enable <service id> --dir <folder> --command "<command line>" [--serve "<command
  line>"] [--as-job]` (`--command`, `--serve` or both),
  `amsyos-node disable <service id>`, `amsyos-node services` (what is on, and what the machine
  could serve: the software found). The list lives on the machine. The kernel sends params
  and file links only: never code, never a command to install anything.
- **A job** is contract 1 (`sdk/CONTRACT.md` §3): its folder holds `job.json`
  (`{"job", "service": {"id", "version"}, "version", "params", "inputs": {"<name>":
  "in/<file>"}, "limits": {"cpus", "gpu_mem_gb"}}`; a node before 2026-11-23 wrote `service`
  as the id alone, one before 2.1.8 no `limits`), `in/`,
  `out/`, optional `progress` and `error.json`; `$AMSYOS_JOB` names the folder; the command
  runs in the service's folder. The node program is also `amsyos-job`
  (`amsyos-node job <params|param|input|service|service-version|output|progress|fail|next|done> …`,
  and a copy named `amsyos-job` on the job's `PATH`).
- **What a job is told (2.1.8).** Every job (a command, a server kept warm, `node.exec`) gets
  `PYTHONUTF8=1` and `PYTHONIOENCODING=utf-8`, and `AMSYOS_CPUS` with `OMP_NUM_THREADS`,
  `MKL_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `NUMEXPR_NUM_THREADS` and `NUMEXPR_MAX_THREADS`:
  the fewest of `limits.cpu` (rounded up) and the node's CPUs (the node's own account: the
  node's CPUs). A job that may use a GPU also gets `AMSYOS_GPU_MEM_GB`: `limits.vram_gb`, at
  most the first GPU's, else the whole first GPU's. The same go into `job.json` `limits`
  (`sdk/CONTRACT.md` §3). On Linux `amsyos-job launch` sets them for a job as `amsyos-job`
  (`--cpus`, `--gpu-gb`; an older copy of the program ignores both: run `setup` again). On
  Windows cmd sets them with the contract's variables; a command line over Windows' 1,024
  characters keeps the UTF-8 ones only, then none. On Windows the node reads each line of a
  job's output as UTF-8, or in the machine's OEM code page when it is not UTF-8.
- **The Python job module (2.1.2).** `from amsyos import job, serve` (`sdk/amsyos`, built into
  the program; `job.params`, `job.input(name)`, `job.service` and `job.service_version`, by
  which services that share one folder or image tell their jobs apart, and `job.folder`, the
  job's folder) works in every job, whatever account it runs as: `setup` writes it into
  `bin/python` (Windows `%ProgramData%\AMSYOS\Node\bin\python`, Linux
  `/usr/local/lib/amsyos-node/python`), which is on every job's `PYTHONPATH`. A PYTHONPATH the
  service's command sets wins; a job run as the node's own account has the node's own
  PYTHONPATH first. `run` writes the module when it can and otherwise says to run `setup`
  again, as it does when `amsyos-job` is not this program's copy.
- **A service `amsyos deploy` built here** (the card's `where: node`) runs its command through
  `_node/run.sh` in its image's folder, the environment's `bin/` first on `PATH`, its `lib/`
  first on `LD_LIBRARY_PATH` (before what was there) and `CONDA_PREFIX` the environment, in a
  job and in `setup` (a customer, 2026-11-26: a program found no library of the card's
  `system`). A system program a job calls then loads the environment's copy of a
  library both have (git, bash, tar and python3 run as before; curl warns "no version
  information available" and runs). Start one that must keep the system's libraries with
  `LD_LIBRARY_PATH` unset.
- **Builds (2.1.5).** `amsyos deploy` builds as the node's own account (`node.exec`) under
  `AMSYOS_BUILD_HOME`, by default `~/amsyos-build`: `images/<image>@<version>/` (its
  `_node/where.env` names its environment, `ENV_DIR=…/envs/<key>`), `envs/<key>/`, and `hf/`,
  `fetched/`, `mamba/`, `tools/`. Each deployment's command and serve are `sh _node/run.sh
  <image folder> '<command>'`. After an undeploy, after a deploy and when it starts, the node
  (with `AMSYOS_BUILD_HOME` or `HOME` as its own environment says them) removes:
  - each folder of `images/` that holds `_node/where.env` and that no service of
    `services.json` (on or off) nor a job running now names in its command or serve;
  - then each folder of `envs/` (one with `conda-meta/` or `.ready`) that no image folder left
    names (nor one a command names elsewhere).

  Never one changed less than an hour ago (by its newest of modified and changed time: a build
  not deployed yet), and never while a `node.exec` runs (a build may be under way; a
  `node.exec` that comes during a cleaning waits for it, a few seconds). `hf/`, `fetched/`,
  `mamba/` (the package cache, which environments hard-link from) and `tools/` stay. Only real
  folders, never a link, removed without following any link inside; nothing at all when the
  home, `images/` or `envs/` is not the node's account's or another account may write there
  (group write only for that account's own primary group, never `amsyos-job`'s). A
  deploy whose command names an image folder that is no longer there is refused: deploy again
  with a build (`amsyos deploy --force`). Windows (2.1.9): the build is `_node\build.ps1` with
  uv, the home by default `%ProgramData%\AMSYOS\Node\builds\<org>` (its config.json's
  organisation; also `python\`, `cache\` and `tmp\` stay), whose ACL lets only SYSTEM,
  Administrators and the node's user write (owner and entries checked) and `amsyos-job` read
  and run; a line is `call _node\run.cmd "<image folder>" && <command>`, split as cmd does.
- **A server kept warm (2.1.2; contract 1 §3).** A service switched on with `enable … --serve
  "<command line>"`, or deployed with `serve` (§5), beside or instead of its command:
  - the node starts the server, in the service's folder, for a job, and keeps it for the next
    ones. It gives each job as one line on its stdin, `{"job": "j_…", "folder": "<the job's
    folder>"}`, and the server answers `{"done": "j_…"}` on its stdout, each at most 4,096
    bytes; anything else it writes is the job's log. Python `serve(handle)`, or in any
    language a loop on `amsyos-job next` … `amsyos-job done`, which reach the server's stdin
    and stdout through `$AMSYOS_SERVE_PID` (Linux, from any child) or their own, and keep the
    job now in `$AMSYOS_SERVE_STATE`. The server's own folder (its HOME and `tmp`) lies in
    the jobs folder; it has no `$AMSYOS_JOB`. Without `$AMSYOS_SERVE_STATE` (a job started
    as a command), `serve()` fails the job at once (2.1.4: `SERVICE_ERROR`, "serve() runs only
    in a server kept warm …") instead of ending with no output;
  - **who shares one** (TODO(review): isolation): one process serves one service version, one
    account (`amsyos-job`, or the node's own for a direct job as §5 says) and one
    `serve_key`, with the same folder, server command and `limits`. A job of an order never
    shares a process with the organisation's own jobs, nor one buyer's with another's;
  - **limits**: a cold job's (`amsyos-job launch`: RLIMIT_DATA, its CPU share; the Job Object
    on Windows), with no CPU-time limit adding up over jobs: the node holds each job to its
    `max_runtime_s`. At most `slots` servers (2 at least), their declared memory within the
    node's (`ram_gb` above); the idle one unused longest is stopped first, and with no room a
    job gets a server of its own that ends with it. 2.1.4: none stays idle while the memory
    the node may still use (the machine's available memory, or what its cgroup's limit leaves)
    is under a fifth of its memory (1 to 4 GB), measured, not declared: when a server is given
    back after a job, at the reaper's sweep (every 15 s) and before a new server starts (which
    also needs its declared memory free), idle ones stop, unused longest first;
  - **its end**: 10 idle minutes (the rented node's default), 100 jobs or an hour, its service
    switched off or deployed again, or the node stopping (its stdin closed, then killed after
    5 s). A job that fails (`error.json`, an exception in the handler) ends the job, not the
    server. A job out of time or cancelled stops its server. A server that ends before it read
    its job's line (it failed while loading, or while it waited) is no failure of the job: a
    fresh server takes it, or the service's command when it has one. A server that ends while
    it does a job fails that job (`SERVICE_ERROR`, the end of what it wrote): the node never
    runs a job twice by itself (spec §2, principle 9).
- **The folders above a job.** A program that walks its own path (Node.js resolving its
  script, PowerShell setting its start location) reads the attributes of every folder above
  it. On Windows `setup` lets the job account pass through, and read the attributes of, the
  node's folders above a job or a deployed service (`%ProgramData%\AMSYOS\Node`, the jobs
  folder, the managed services folder): `(S,X,RA)` on each folder itself only, never listing
  it, reading what is in it or writing. Run `setup` again after installing a new version of
  the program. A folder switched on with `enable --dir` needs the same of the folders above
  it; on Linux execute (`x`) on them is enough.
- **Isolation.** The node never runs as SYSTEM or root (it refuses to start so). Each job
  runs as the low-privilege account `amsyos-job` (made once by `amsyos-node setup`, as an
  administrator), sees only its own job folder, and is held to its `limits`: a Job Object on
  Windows (memory, CPU rate, killed with the node), cgroups or rlimits on Linux (without a
  systemd user scope: the memory a process writes, RLIMIT_DATA, never its address space, which
  Chromium, V8, Go and Java reserve far beyond use; node 2.1.1). What the
  node keeps of a job (process id, exit code, log) is in the node's own folder, out of the
  job's reach. A workstation runs jobs at low priority.
- **Where things are.** Windows: the node's folder `%LOCALAPPDATA%\AMSYOS\Node` (key,
  `config.json`, `services.json`, logs), jobs under `%ProgramData%\AMSYOS\Node\jobs` (no
  access for other users), `amsyos-job.exe` under `%ProgramData%\AMSYOS\Node\bin`. Linux:
  `~/.local/share/amsyos-node`, jobs under `/var/lib/amsyos-node/jobs`. The jobs and managed
  services folders `setup --jobs`/`--services` chose are in `config.json`; `setup` keeps them
  when run again without those options (node 2.1.9).
- **Profiles: one computer, several organisations (node 2.1.9).** A node row stays one
  organisation's; a computer serves another organisation through a second node beside the
  first, a *profile*: `amsyos-node --profile <name> <command> …` (or `AMSYOS_NODE_PROFILE`;
  the name `[a-z0-9_-]`, at most 32, starting with a letter or a digit). Each profile has its
  own node folder (`%LOCALAPPDATA%\AMSYOS\Node-<name>`, `~/.local/share/amsyos-node-<name>`)
  with its own key, `config.json`, `services.json` and logs, and by default its own jobs and
  managed services folders (`%ProgramData%\AMSYOS\Node\jobs-<name>` and `…\services-<name>`,
  `/var/lib/amsyos-node/jobs-<name>` and `…/services-<name>`); `setup` refuses a folder that is,
  holds or lies in another profile's node, jobs or services folder, and `enable` and `allow`
  refuse one that holds (or lies in) another profile's. Without a profile every path is what
  it was. `join --profile <name>` joins a second node (a new key); `amsyos-node profiles`
  lists the profiles here (node, organisation, joined or not, folders, scheduled task). On
  Windows each profile's node runs from its own scheduled task, "AMSYOS Node <name>" (the
  default's: "AMSYOS Node"), `amsyos-node.exe --profile <name> run --allow-elevated`, whose
  line `setup` and `join` print. The profiles share the program, `bin` and the job account:
  `setup` writes the job account's new password (DPAPI) into every node folder of the user
  it runs as, so renewing it never stops another profile's jobs. On Linux a profile's node
  also keeps its builds apart: `AMSYOS_BUILD_HOME` is `~/amsyos-build-<name>` unless the
  account sets it. `amsyos-node profile adopt <name> <folder>` turns a node folder made by
  hand (a node run with another `LOCALAPPDATA` or `HOME`) into the profile: the folder is
  moved (a rename, the same drive) with its key, and the jobs and services folders its
  `config.json` names are kept. What profiles do not separate: the jobs of every profile run
  as the same `amsyos-job`, and every node as the same account, so at `full` (§5) one
  organisation's admins reach the other nodes' keys and files; `join` and `access full` warn
  when that is so. Profiles fit organisations that trust each other (one owner's).

## 5. Access levels (spec v2 §26; additions to protocol 1)

A node has one level: `services` (the default), `managed` or `full`. It lives on the machine
(`config.json`). **Only the person at the machine raises it:** `amsyos-node access
managed|full`; `full` needs an administrator there (Windows: an elevated window; Linux:
`sudo`). Lowering is allowed at the machine and from afar. The node says its level in every
`hello` and `beat` (`"access": "services"`); the kernel believes it only to refuse more, never
to allow more than the node says.

| Level | From afar, besides calling switched-on services | Jobs run as |
|---|---|---|
| `services` | nothing | `amsyos-job` |
| `managed` | `deploy`, `undeploy` (2.1.5), `switch` a service (managers) | `amsyos-job` |
| `full` | also `node.exec` and services deployed `as_node` (admins) | `node.exec` and `as_node` services: the node's own account; the rest `amsyos-job` |

### The default `as_node` (node 2.0.2)

At `full` the person at the machine may also make the node's own account the default
(`config.json`: `"as_node_default": true`). Like the level, it is set only there, by an
administrator: `amsyos-node access full --as-node-default`, or `amsyos-node access
as-node-default on` at a node already at `full`. `amsyos-node access as-node-default off`
needs nothing. Any level below `full`, set at the machine or from afar (`lower`), turns it off;
raising `full` again leaves it off. It is never set from afar. The node says it in every
`hello` and `beat` (`"as_node_default": true`; always `false` below `full`), and the kernel
shows it in `node.list` and `describe`.

While it is on:

- a service switched on at the machine runs `as_node` unless it was switched on with
  `amsyos-node enable … --as-job` (`services.json`: `"as_job": true`). This follows the
  default as it is at each job: turning it off makes those services run as `amsyos-job` again;
- a `deploy` by an admin of the organisation (or an agent of one) that does not say `as_node`
  is `as_node: true`. The kernel decides it, since only it knows who is an admin, and sends
  `as_node` explicitly; the node stores what was sent. A deploy that says `as_node: false`, and
  any deploy by a manager who is not an admin, runs as `amsyos-job`. A deployed service keeps
  what its deploy said until it is deployed again;
- `node.exec` is unchanged;
- what never changes: only a direct job of the owning organisation runs as the node's own
  account. A job of an order (another organisation's buyer) always runs as `amsyos-job`; so
  does a step of a recipe or a mission, unless an admin of the organisation (or an agent of
  one acting as a manager) asked for the whole of it, a rule's mission being its approver's
  call: the kernel then sends that step as direct (below);
- `amsyos-node try` runs a service as a direct job would.

Each job run `as_node` is logged: its first `running` state carries `"as_node": true`, and the
kernel keeps it in the node's log of actions (`node.list`: `what: as_node`, by whom, the
service and the job); the node writes it to `node.log` with `by` (a direct job's `job` message
carries `"by": "u_…"`). A change of the default at the machine is logged as `what: access`
with `as_node_default`.

### Actions (Gateway → node)

```
{"t": "action", "id": "x_…", "what": "deploy", "by": "u_…",
 "service": "t_org.name.sub", "command": "<command line>", "serve": "<command line>",
 "as_node": false,
 "package": {"url": "https://…/node/in/<token>", "sha256": "<hex>", "size": 1234}}
{"t": "action", "id": "x_…", "what": "undeploy", "by": "u_…", "service": "t_org.name.sub"}
{"t": "action", "id": "x_…", "what": "switch", "by": "u_…", "service": "…", "on": true}
{"t": "action", "id": "x_…", "what": "lower", "by": "u_…", "access": "services" | "managed"}
{"t": "action", "id": "x_…", "what": "log", "by": "u_…", "job": "j_…",
 "put": "https://…/upload/nodelog/<token>"}
```

- **deploy** (level `managed` or `full`; `as_node` only at `full`):
  - 2.1.5: the service must be of the organisation the node joined (`t_<org>.…`), and an
    image folder its command names (`_node/run.sh <folder>`) must still be there (§4
    "Builds"); otherwise it refuses;
  - `command`, `serve` (2.1.2: a server kept warm, §4) or both; the kernel sends `serve` only to
    a node that says 2.1.2 or later, and leaves it out when not given;
  - the node fetches the package (a zip, at most 200 MB, from the Gateway's own origin) and
    checks its SHA-256;
  - it unpacks it into a new folder under its managed services root. No entry may leave the
    folder, and links and absolute paths are refused;
  - that folder gets the same protected ACL as `enable` gives (the job account RX, never
    write), and the guard check runs on it;
  - it puts the service in `services.json` as switched on (`managed: true`, `by`, the
    package's hash), replacing an earlier deploy of the same service, and then removes the
    earlier folder;
  - then it cleans the builds no deployment uses (§4 "Builds");
  - the kernel, once the node says `done`: when a version of the service is defined
    (`compute: node`, with an example), that version now runs the new code, so its check
    runs again (`node.deploy` answers with it; `describe` shows how it ended).
- **undeploy** (2.1.5; level `managed` or `full`, a service of the node's own organisation):
  only what a deploy put here. It stops the service's idle warm servers (a busy one ends
  after its job), removes its entry from `services.json` and its folder (only inside the
  managed services root), then cleans the builds no deployment uses (§4 "Builds"). A service
  the person switched on at the machine (`managed` false) is refused: only they disable it.
  One not here: done, nothing removed. Its `done` adds `"removed": true | false` and
  `"freed_gb"`, what the node freed (the folder and the builds). The kernel (`node.undeploy`,
  and `service.remove` for each own node that has the service) sends it only at `managed` or
  `full`; to a node that is offline it is kept (`node.list`: state `pending`) and sent after
  the node's next hello, again at each connection until the node answers; a node before 2.1.5
  is sent `switch` `on: false` instead.
- **log** (2.1.6; any level): the log the node kept of a job (`logs/<job>.log` in its own folder,
  §4: what its processes printed, at most 1 MB; the last 50 jobs, and from 2.1.7 also every
  job of the last 7 days while all the logs stay within 500 MB and 10,000 files, the oldest
  removed first, after each job and when the node starts). The node reads only that file,
  named by the job id (never a path from the message), a plain file opened without following a
  link, and `PUT`s at most its last 5 MB (cut at a whole line after a note of the bytes left
  out) to `put`, a link of the Gateway's own origin under `/upload/nodelog/`, `Content-Type:
  text/plain; charset=utf-8`. Its `done` adds `"size"` (the file's bytes), `"sent"` and
  `"cut"`. A job running there now, or one it no longer keeps, is refused with a hint. The
  kernel (`node.job_log {job}`, `amsyos logs j_… --full`) asks only for a job of the node's
  own organisation that ran on that node (never a job of an order, nor a step under one), of
  a caller who may see the job, while the node is online: an offline node is not asked later.
  The link is signed for that job, that node and that action, lives 2 minutes and takes one
  log; the Gateway takes it only for an open `log` action of that node about that job,
  bounds it to 5 MB, keeps it as UTF-8 text without control characters (tab and newline
  kept, a carriage return made a newline), and the kernel keeps it 7 days as a file of the
  job's workspace and answers its URL, never the log.
- **switch**: turns a service in `services.json` on or off (any service there).
- **lower**: sets the level to the one named only if it is lower; otherwise it refuses.

Node → Gateway, for each action: `{"t": "done", "id": "x_…", "ok": true, "hint": "…",
"access": "<the level now>"}`, sent at once after the action (and the next beat carries the
new `services` and `access`). Every action is written to `node.log` with `by`, `what` and the
service or level.

### `node.exec` (level `full`, the owning organisation's admins)

It comes as a `job` message with `"service": "node.exec"` and an `exec` part:

```
{"t": "job", "job": "j_…", "service": "node.exec", "version": "1.0.0", "params": {...},
 "exec": {"command": "<command line>", "cwd": "<folder>" | null, "by": "u_…"},
 "inputs": {...}, "outputs": ["log", "<name>", …], "put": "…", "limits": {..., "max_runtime_s": <timeout>}}
```

- **Refused** (`refused`) unless the node is at `full`.
- **No slot (2.1.9):** it runs beside the jobs: it takes none of `slots`, a job is not refused
  while it runs, and at most 2 run at once (a third is refused; the kernel sends no third). An
  older node counts it against `slots`, and the kernel does too.
- **How it runs:** as the node's own account, `cmd.exe /d /s /c` on Windows, `sh -c` on Linux.
  It runs in `cwd`, or in the job's folder when `cwd` is null. `$AMSYOS_JOB` names the job's
  folder, and the inputs are in `in/` as for any job. It is killed at `max_runtime_s` with its
  whole process tree.
- **Its files:** stdout and stderr together go to `out/log.txt` (at most 1 MB) and are put as
  the output `log`. Any other output is put only if the command wrote it as `out/<name>.<ext>`;
  a missing one is not an error.
- **Its answer:** exit code 0 is `succeeded`. Anything else is `failed` with `SERVICE_ERROR`, a
  hint naming the exit code, and `said`, the end of the output. On both, `exit_code` is in the
  `state` message.
- **Logged:** each `node.exec` is written to `node.log` with `by` and the command.

### A job of an order, or a step

The kernel adds `"direct": true` to a `job` message only for a call the organisation made
itself: never a job of an order, and a step of a recipe or a mission only when every job above
it is the organisation's own, asked by one principal who is, when the step is sent, an admin of
it (or an agent of one acting as a manager); a mission a rule started is the call of the rule's
approver (2026-11-25). The node runs an `as_node` service
(deployed `as_node`, or switched on at the machine while the default `as_node` is on) as its
own account only for a direct job at `full`; every other job of it runs as `amsyos-job`. A
`node.exec` that is not direct is refused.

## 6. Folders read in place (node 2.1; spec v3 §8.3)

**At the machine only.** The person at the machine names folders there; nothing from afar
adds, changes or removes one:

```
amsyos-node allow <name> <folder>     the folder, by its real path; <name>: ^[a-z][a-z0-9_-]{0,39}$
amsyos-node disallow <name>
amsyos-node allowed                   names and paths, on this machine only
```

They are kept in `config.json` (`"folders": {"<name>": "<real path>"}`). Refused: a whole
drive or `/`, and a folder that holds or lies in the node's own folder (its key), the jobs
folder, `bin` or the managed services folder. At most 32. The node says the names in every
`hello` and `beat` (§2) and a beat at once when they change; the Gateway never learns a path.
Like the level, `allow` under `sudo` changes the SUDO_USER's own `config.json`.

**A service's input.** A service of `compute: node` (and only such a service: the kernel
refuses a manifest that gives any other an input of `type: folder`) declares
`{"type": "folder"}`; a call gives `folder:<name>/<path>`. `<path>` is relative, `/` between
its parts (empty, or ending in `/`, for a folder); no part is `..`, `.` or empty, holds
`\ : * ? " < > |` or a control character, starts or ends with a space or ends with a dot (a
Windows device name is refused on Windows); at most 32 parts and 1000 characters. Such a job
is never cached (what lies there may change).

**The kernel's checks** (drivers/node.py, `Nodes.may_read`), all of them, before anything is
sent; otherwise the job ends `FORBIDDEN` with a hint, nothing sent:
1. the job is the organisation's own: never a job of an order, nor a step under one;
2. the job's session's grant lists every folder name in `folders` (spec v3 §4.3; the session
   still live); a job without a session: its caller is a manager of the workspace;
3. some node of the organisation allowed each name; the job is then placed only on an online
   node whose last `hello`/`beat` named every one of them (and that serves the service).

**On the node.** It refuses (`refused`) a name not allowed at the machine, checks each path
again as above, and before the job starts, as its own account (the person's, who can read the
folder):
- resolves `<folder>/<path>`: the folder must still be at the real path `allow` found (not
  moved, no link put there since); no step of the path may be a link (a symbolic link or a
  junction); a file must be a plain file whose real path, read from the handle opened, is the
  one walked to;
- copies it into the job's own folder: a file to `in/<input>.<ext>` (`in/<input>` without an
  extension), a folder to `in/<input>/` with what it holds. Each file is opened as above
  (Linux: `O_NOFOLLOW`, then `/proc/self/fd`; Windows: `GetFinalPathNameByHandleW`); a link
  inside the folder, or anything that is neither a file nor a folder, is left out and said in
  the job's `said`. At most 20,000 files, 8 GB and 32 folders deep, or the job fails;
- makes the copy read-only for the job account (Linux: files `0640`, folders `2750`, group
  `amsyos-job`; Windows: its ACL cut from the job folder's to SYSTEM, Administrators and the
  node's user `F`, `amsyos-job` `RX`). On Linux a file's copy lies in `in/` as any input
  does, so the job may remove it from there (never write it); either way it never reaches
  the person's file;
- `job.json`'s `inputs` names it as any input (`"<input>": "in/<input>.<ext>"`).

A path that is not there, a link, or a folder disallowed since: `failed` with
`INVALID_PARAMS` and a hint that names the input and `folder:<name>/<path>`, never a path of
the machine.

**Why a copy, not a read-only bind or a link.** A bind mount needs root or `CAP_SYS_ADMIN` on
Linux (the node never runs as root) and Windows has none for one process. A symbolic link or a
junction in the job's folder would make the job account open the person's folder itself: that
folder would need a mode or an ACL for `amsyos-job`, changed on the person's own files, the job
could follow a link inside it out of it, and what it read could change while it runs. A copy
made by the node needs no privilege and changes no permission of the person's files; the job
sees a snapshot under its own folder and nothing above it. Its cost is the disk and the time
of the copy, bounded above. Nothing of the folder goes through AMSYOS; only the job's outputs
are put, as for any job.

`amsyos-node try <service> --folder <input>=<name>/<path>` reads one the same way.

## 7. Self-update (node 2.1.9)

**The release.** AMSYOS's operator builds the program (`node/build.sh`) and runs
`scripts/node_release.py <version>`; the Gateway then serves, with no token:

```
GET {gateway}/node/release/latest.json
{"version": "2.1.9", "files": {
  "windows-x86_64": {"file": "amsyos-node-2.1.9.exe", "sha256": "<hex>", "size": N, "sig": "<base64url>"},
  "linux-x86_64": {"file": "amsyos-node-2.1.9-linux-x86_64", "sha256": "<hex>", "size": N, "sig": "<base64url>"}}}
GET|HEAD {gateway}/node/release/<file>     the program, by exactly that name
```

`sig` is an Ed25519 signature of the UTF-8 bytes `amsyos-node <version> <platform> <sha256 hex>`
by AMSYOS's release key. Its public half is built into the program (`RELEASE_KEY`,
`node/src/update.rs`); the private half never leaves the operator. The node trusts no Gateway
for what it runs. It takes a release only when all of these hold:
- it comes from the Gateway the node joined (the address is made from `config.json`'s
  `gateway`; no redirect is followed);
- its version is `x.y.z` and newer than the program's: never the same, never older;
- the file has exactly the name above, at most 100 MB, and its size and SHA-256 are the signed
  ones;
- the signature checks out against the built-in key;
- the downloaded program, run once with `version`, answers `amsyos-node <version> …`.

**At the machine.**

```
amsyos-node auto-update [on|off]   an administrator (an elevated window; sudo), never from afar
amsyos-node update [--check]       the newest release now
amsyos-node rollback               back to the program before the last update
```

`join` turns auto-update on when `config.json` does not say it (`"auto_update"`), so it is on
for a node joined since 2.1.9 and off for one joined before. A `full` node's admin may run
these through `node.exec`, as any command. With auto-update on, the running node asks for
`latest.json` 30 to 150 s after it starts and then every 6 hours (±30 minutes). It downloads a
newer release into its own folder (`update/`), checks it as above, and applies it only while it
runs no job. A `node.exec` counts as a job, and so does any job a warm server does. A version
rolled back from is held back (`update.json`'s `held`) until a newer one comes;
`amsyos-node update` takes it all the same. Every step goes to `node.log`. `hello` and `beat`
also say `"version"` and `"auto_update"` (the kernel ignores both for now).

**What is replaced.**
- **Windows:** the program `%ProgramFiles%\AMSYOS\Node\amsyos-node.exe` and the job wrapper
  `%ProgramData%\AMSYOS\Node\bin\amsyos-job.exe`. `setup` gave the node's user both folders. A
  running program cannot be overwritten but can be renamed, so each is replaced in four steps:
  the new copy is written beside it, its SHA-256 checked again, the old one renamed `…prev.exe`
  (kept for `rollback`) and the copy renamed in its place. Profiles share the program, so it
  is replaced once for the machine, under `%ProgramData%\AMSYOS\Node\update.lock`. What was
  applied and what is held back are kept beside it in `update.json`.
- **Linux:** when the node's account may write the installed program (and its folder), it is
  replaced the same way (`amsyos-node.prev`); the job wrapper too, if the account may write it.
  Otherwise (the usual case: root's `/usr/local/bin/amsyos-node`, as in a container with no
  systemd), the verified copy stays in the node's own folder (`update/`, with `staged.json`).
  `run` checks it again at every start: the signature, this machine's platform, a plain file
  (not a link) of the node's account writable by it alone, the size and the SHA-256. When it is
  newer than the installed program, `run` execs into it (the same PID). The installed
  `amsyos-job` then keeps its version until `sudo amsyos-node setup` of the new program; `run`
  warns of it, as it does after any new program.

**The restart.** Every node process on the machine (each profile) watches the files that decide
what it runs: the installed program, and on Linux `staged.json`. When they change (its own
update, another profile's, `amsyos-node update` or `rollback`), it restarts itself once it runs
no job. It never ends another process's job. While it closes, a job sent to it is `refused`, and
the kernel places that job again.
- **Windows:** a one-shot scheduled task "AMSYOS Node (restart <pid>)" of the node's user
  (elevated only when the node is) runs a PowerShell script written in the node's own folder. It
  finds the running task whose process is this node (or the .cmd that started it) by the process
  id, ends that task and starts it again, then deletes itself. The task runs outside the node's
  own job object, which would otherwise end with the node. A node that no scheduled task runs
  starts the new program itself with its own arguments and exits.
- **Linux:** the node execs the installed program again with its own arguments (the same PID).
  That program's start takes the copy an update kept.

`amsyos-node update` run through `node.exec` is a child of the node it updates: it only puts the
files in place and returns. The exec then ends, and the node, idle once its exec is done,
restarts itself.

- **Drain (2.1.11).** A new program that has waited 30 minutes for a moment with no job makes the
  node refuse new jobs (`node.exec` still runs; the kernel places a refused job again) until the
  running ones end; then it restarts into it. A node whose jobs run back to back is so never left
  on an old program.

## 8. Keys on the node (2.1.13; spec v3 §20)

AMSYOS keeps no value of an organisation's key (the owner, 2026-12-01). The person at the machine
keeps them in the node folder's `.env` (`%LOCALAPPDATA%\AMSYOS\Node\.env`,
`~/.local/share/amsyos-node/.env`; a profile's in its own folder), which only the node's account
reads; the kernel sends names only.

```
amsyos-node secret set <NAME>          typed (not shown) or piped in; written to the .env
amsyos-node secret rm <NAME>
amsyos-node secrets                    the names there, never a value
amsyos-node connection add <name> <url> --secret <NAME>
amsyos-node connection rm <name>
amsyos-node connections                each one, and whether its key is in the .env
amsyos-node try <id> --secret <NAME>…  a try given those keys
```

- **A service's keys.** A service of `compute: node` may declare `secrets: [NAME, …]` (its card's
  `secrets:`; kernel/manifest.py). Its job carries the names; the node takes their values from
  its `.env` and fails the job at once, `SERVICE_ERROR` with a hint that begins
  `SECRET_MISSING: NAME not in this node's .env`, when one is not there. A job as `amsyos-job`
  gets them through `.amsyos-secrets`, a file of its own folder (a warm server's: of the
  server's folder) that the wrapper reads, deletes, and puts into the command's environment
  before it starts: `amsyos-job launch --secrets <file>` on Linux, `amsyos-job secrets-run
  <file>` on Windows (which also takes cmd's command line from the file, so no value is ever on
  a command line nor escaped for cmd). A job as the node's own account gets them in its
  environment. A `node.exec` gets none. Every value of 6 characters or more is replaced with
  `[secret NAME]` in whatever the node sends back (`hint`, `said`) and in its log of the job.
- **A connection's tools.** The person switches a connection on here with the server's address
  and the name of its key; the node's `hello` and `beat` name the connections whose key is in
  the `.env` (`connections`). The kernel lets a tool of the organisation's connection in only
  when one of its nodes online names it, and sends it only to such a node, as `connection:
  {name, tool}` with the tool's arguments as `params`. The node calls the server itself (MCP
  over Streamable HTTP, `initialize` and a session, `Authorization: Bearer` with the key), to
  the address of its own `connections.json` (never one the message names), and puts what the
  tool said, its text blocks (a line for any other block, or its structured content when it has
  no text), as the output `text`. A tool that answers `isError` fails the job with its text.
  Missions, rules and orders reach a connection's tools this way, with no client.
- An older node ignores `secrets` (its job runs without them) and refuses a `connection` job (the
  service is not switched on there).

