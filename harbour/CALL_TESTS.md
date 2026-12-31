# Video-call survey research and implementation guide

Research checked 13 October 2026; implementation released in Harbour **0.1.30**.
These tests run from the **on-site Harbour installation**; nothing is installed
on, or changed in, the OpenWrt router. This file collates the findings, source
references, implementation decisions and deployment procedure.

## Findings and decisions

- **Increase the target limit to 12.** The extra destinations help compare the
  local router, remote test endpoint and independent Internet paths. The limit
  is a configurable ceiling, not a requirement to populate every slot. Probing
  and storage grow with the number of enabled targets; use the smallest useful
  set and check overhead on the actual router. The implementation shares one
  SSH connection for router pings and expands the incident evidence row limit.
- **Use a remote endpoint for bounded two-way UDP tests.** This provides a
  repeatable load while the recorder observes changes. A Docker endpoint is
  included, with separate listeners so upload and download rates can differ.
- **Provide distinct application presets, with their evidence visible.** Teams
  and Zoom publish different bandwidth guidance for individual and group calls.
  FaceTime has a provisional, editable preset. None is a captured or complete
  reproduction of that application's traffic.
- **Follow the layered approach demonstrated by the professional tools below.**
  Combine path and radio evidence, controlled transport tests, and actual media
  experience. Harbour implements the controlled transport layer and correlates
  router evidence. Testing a wired Harbour host cannot establish the quality of
  a phone's Wi-Fi connection or certify an application call.

These are Harbour's engineering decisions based on the cited documentation,
not an industry certification standard or an exhaustive market survey.

## What professional tools actually test

| Layer | Documented practice | Implication for Harbour |
| --- | --- | --- |
| Wi-Fi and access path | NetAlly combines UDP throughput, upload/download loss and jitter with the connected BSSID, signal, SNR and retries. | Test from the affected Wi-Fi client as well as from a wired reference. A wired server cannot validate the phone's radio path. |
| Controlled transport | NetAlly supports an iperf endpoint; its performance peers separate directions, whereas reflectors report round trips. | Keep upload/download receiver measurements separate. Retain ICMP RTT as its own measurement. |
| Synthetic media | ThousandEyes RTP tests select codec, DSCP and jitter-buffer settings and report loss, discards, latency, packet-delay variation and an estimated voice MOS. | A bitrate preset is useful but is not a codec model. Do not invent video MOS from ping or UDP jitter. |
| Actual application experience | Teams provides per-call quality statistics and CQD alongside synthetic network assessment. WebRTC statistics include media-specific counters such as frozen frames, concealment and jitter-buffer delay. | Correlate synthetic results with real calls. A controlled WebRTC test could add a client-side media check later. |

Sources: [NetAlly UDP survey application note](https://www.netally.com/wp-content/uploads/2021/04/AirCheckG2-iPerf-App-Note-2021.pdf),
[NetAlly peers and reflectors](https://www.netally.com/knowledgebase/performance-testing/),
[ThousandEyes voice tests](https://docs.thousandeyes.com/product-documentation/tests/voice-tests),
[Teams quality review](https://learn.microsoft.com/en-us/microsoftteams/quality-of-experience-review-guide),
[WebRTC statistics](https://www.w3.org/TR/webrtc-stats/).

Even a professional instrument's displayed one-way latency may be an estimate:
[NetAlly documents RTT divided by two](https://www.netally.com/user-guides/etherscopenxg/Content/B_Testing-Applications/Performance/Running-Performance-Test.htm).
Harbour therefore keeps RTT labelled as RTT. Unsynchronised clocks cannot establish
accurate absolute one-way delay, and asymmetric paths need not split RTT equally.

## Implemented profiles

The numbers below are **load presets**, not measured traffic signatures or a
promise that a real application uses this rate. Directions are from the on-site
host's perspective. Rates may be edited and the actual test settings are saved.

| Profile | Upload | Download | Basis |
| --- | ---: | ---: | --- |
| FaceTime, provisional video | 2 Mbps | 2 Mbps | Harbour starting approximation; not an Apple recommendation |
| Teams, one-to-one video | 1.5 Mbps | 1.5 Mbps | Microsoft recommended video bandwidth |
| Teams, video meeting | 2.5 Mbps | 4 Mbps | Microsoft recommended meeting video bandwidth |
| Zoom, one-to-one 720p | 1.2 Mbps | 1.2 Mbps | Zoom recommended 720p bandwidth |
| Zoom, group 720p | 2.6 Mbps | 1.8 Mbps | Zoom recommended group 720p bandwidth |

[Microsoft's table](https://learn.microsoft.com/en-us/microsoftteams/prepare-network#bandwidth-requirements)
distinguishes minimum, recommended and best-performance bandwidth and notes that
actual media adapts. [Zoom's table](https://support.zoom.com/hc/en/article?id=zm_kb&sysparm_article=KB0060748)
distinguishes resolutions, group calls and gallery views. Their capacity guidance
does not prescribe fixed UDP payload rates: using it as a synthetic load is our
engineering approximation, with IP/UDP/link overhead additional.

The current Apple material reviewed describes [FaceTime's encrypted SRTP and
ICE/STUN peer-to-peer establishment](https://support.apple.com/guide/security/facetime-security-seca331c55cd/web)
and [firewall requirements](https://support.apple.com/en-us/102036), but did not
provide a comparable current bitrate table. Calibrate the provisional preset
against observed traffic during representative calls on the affected devices.
A test to our endpoint also follows a different destination path from Apple,
Microsoft or Zoom services and cannot validate their signalling or media relays.

All presets currently use a common, editable **1200-byte UDP payload**, fixed-rate
pacing and default best-effort QoS. This is not an app-specific packet size.
Separate audio, frame bursts, variable encoding, adaptive congestion control,
media retransmission/FEC, DSCP policies and jitter buffers are not reproduced.

## First test procedure

1. Keep the normal recorder probes running. Include the router LAN reference,
   remote test endpoint and useful independent destinations among the 12 targets.
2. In **Call tests → Remote call flow test**, choose a profile and
   deploy an endpoint if needed, then check the profile rates and data volume.
3. Default timing is 60 seconds idle, 180 seconds under load and 60 seconds
   recovery. Compare RTT, receiver loss/jitter and router CPU, queues and retries
   across these periods. A load-start marker links the surrounding router evidence.
4. Repeat under similar conditions and compare with a real call. A successful
   wired test plus a bad Wi-Fi call narrows the investigation but does not prove
   the WAN or application innocent.

Results are receiver-reported throughput, packet loss and jitter per direction.
The final jitter value is iperf3's receiver estimator, not a claim about all-packet
peak jitter or rendered video. Per-second receiver intervals are in the export;
upload intervals require the remote server's JSON output. Missing measurements
stay unavailable. No universal pass/fail or MOS score is assigned. Published
application diagnostic thresholds are not interchangeable acceptance criteria.

Tests are explicit, one at a time across this Harbour installation, bounded to
64–8000 kbps per direction and 10–3600 seconds (up to 60 minutes) of load. Full results use the age and byte limits in Reports → Processing & retention.
Cleanup runs after a durable independent conclusion has been saved. Exports preserve profile version/source, modified settings,
iperf3 output and direction-specific timing. Interval times are relative to that iperf3 test. Managed endpoints add
independent remote records and bounded clock/timing correlation, described below.

Closing the browser does not stop a test. Stop test, pausing monitoring or network
recording, changing/removing the router connection, and graceful Harbour shutdown
cancel it. A restarted Harbour marks unfinished tests interrupted; it never resumes
those unfinished runs. Explicit schedules continue at a future interval, without
replaying missed starts. A forced process/host failure can prevent result
recovery; iperf3 duration limits still bound an orphaned client process. A failed
or cancelled run is not reported as a clean test. The independent passive recorder
continues when only the web service restarts.

The incident window is two minutes before to five minutes after its marker,
bounded to 60,000 rows. Long recovery periods can extend beyond it. Use **Download evidence (.gz)** for the full test window, including hour-long
calls. Its router analysis uses consecutive seven-minute windows throughout
the call; it is not confined to the load-start incident marker. At 12 targets and 250 ms,
normal recorder/router/reference/health rows total roughly 28,000 per seven-minute
window; late replies and logs add more. Retention size caps may fill sooner with
more targets. Router pings now share one SSH connection, but still run one bounded
ping per selected target approximately every second: validate CPU overhead on the
actual router before adopting the fastest settings permanently.

## Remote Docker endpoint

Use **Call tests → Remote call flow test** (Harbour 0.1.36+):

1. With no ready endpoint, the same overlay opens the deployment form. Enter
   the remote Linux IP, SSH username and one-shot SSH password. No monitored
   server entry or saved SSH credential is required. Docker Engine, Compose
   and Python 3.9+ must already be available to this account.
2. Set the Harbour callback address that the remote container can reach. The
   browser's current origin is the starting value; replace it if that address
   is not reachable remotely. Advanced fields cover SSH port, an independently
   verified host fingerprint, consecutive traffic ports, a random HTTP log port
   (20000–59999 initially), and retention days.
3. Press **Deploy**. The installer runs directly as the SSH account with its
   existing Docker access. **No sudo prompt or privilege escalation is used.**
   A Docker permission failure stops deployment with an actionable message.
   Normal Docker uses the SSH account's UID/GID in the container (10001 for a
   root SSH account); rootless Docker maps container UID 0 to the SSH user.
4. Harbour sends the SSH password only to SSH authentication on that target.
   It is never written to the database, logs, export, installer archive, remote
   configuration or Docker build context. Browser fields and operation-held
   credentials are cleared after use/failure/cancellation. This is an application
   lifetime guarantee, not a claim to physically erase Python/browser/OS memory.
   Without a supplied fingerprint, discovery pins the first-seen host key for
   that connection; it is not independent identity verification.
5. After both traffic listeners are bound, the container posts a deployment-specific
   bearer challenge back to Harbour. Harbour verifies that callback and separately
   checks the authenticated HTTP service's endpoint/boot identity. Deployment
   output stays open; press **Continue to call test** when ready to choose a
   profile. The callback retries for three minutes;
   **Check connection** retries confirmation without an SSH password. If the
   callback address was wrong, redeploy with the correct address.
6. Choose FaceTime, Teams or Zoom and start a test, or save an explicit recurring
   schedule. **Remote logs** retrieves dated files over HTTP without SSH.

The persistent log token is generated separately and encrypted in Harbour's
DB. Callback challenges are stored there as hashes, expire after 20 minutes,
and accept only the first boot identity (same-boot retries are idempotent).
Neither token is the one-shot SSH password. Startup confirmation does not claim
that the UDP path is healthy; the traffic test establishes that evidence.
Closing the deployment overlay stops its SSH connection; completed remote steps
remain. It does not erase logs or install host packages or firewall rules.
While a stopped deployment's Docker command is still finishing on the host, a new
deployment or removal there is refused with a request to retry shortly (0.1.60+).

### Install artifacts (0.1.37+)

**Download output** is available during and after setup. The deployment overlay
does not close or switch to the call form automatically. Scrolling up stops the
output from following new lines. For long output, the browser shows the latest
150,000 characters; the download contains the complete saved transcript.

Every accepted setup attempt creates an **Install** artifact on the Harbour
server, including resource/login collector pushes, installations and endpoint removals. Open
**Saved installs** from Call tests, the installer, or the main Menu to view and
download previous attempts. This is administrator-only and works without SSH
or a reachable remote endpoint. Older artifacts remain available through the
list's **Older** button.

Harbour commits each sanitized output chunk to its local `HARBOUR_DATA/harbour.db`
before sending it to the browser. The `install_artifacts` and `install_output`
tables have no automatic expiry or cleanup and no dependency on the lifetime
of a server, endpoint, or administrator account. They persist across container
recreation through Harbour's existing data volume; include that database in
normal backups. These are local audit records, not a tamper-proof external ledger.

Artifacts include the initiating account, remote address and SSH account, pinned
host fingerprint, Harbour version, bundle SHA-256, start/finish times, output and
outcome. The transcript includes the installer invocation and its Docker
commands, without configuration contents. Outcomes distinguish success, failure,
stopping/disconnection and an interrupted Harbour process. At startup, unfinished
attempts are marked interrupted with remote state explicitly unconfirmed. Output
already committed remains available even if the browser disconnects or Harbour
restarts. A snapshot downloaded during installation is labelled `running`.

SSH/sudo passwords and endpoint/callback tokens are excluded. Known secrets are
redacted before output is stored or streamed, including across output chunks;
the temporary in-memory redaction state is cleared when the one-shot operation
ends. Request bodies, authentication headers and submitted password responses
are never copied into artifacts. Raw setup errors that might contain secrets
retain the existing safe-message handling. If Harbour cannot create an artifact,
it refuses to begin deployment; an output-storage failure stops setup and reports
the storage problem. Previously committed output survives, subject to local
storage availability. The existing 1 MB setup-stream limit still stops excessive
output and records that limit, rather than silently treating a partial log as a
successful install. This feature records new attempts after upgrading; previous
versions' discarded output cannot be reconstructed.

### Remove an endpoint (0.1.60+)

Open **Call tests → Endpoints** and press **Remove** beside the endpoint. The list
shows every endpoint, installed or awaiting confirmation. Harbour fills in the
SSH account, port and host fingerprint from the last install; enter the one-shot
SSH password. It is handled exactly as for deployment and no sudo is used.
A running call test must be stopped first.

| Place | What happens |
|---|---|
| Remote host | The container, its network and its built image are removed, then `~/harbour-c-remote` and upload files left in the home folder by earlier setups |
| Remote logs | Deleted, unless you tick **Keep a copy of the remote logs on the host**, which moves them to `~/harbour-c-remote-logs-DATE-TIME` |
| Harbour | The endpoint is removed. Recurring tests that used it are paused; **Edit** them to choose another endpoint |
| Kept | Test results, collected evidence, reports and **Saved installs**, including this removal's transcript |

Collect missing evidence from **Analysis** before removing: for a test whose
collection was incomplete, the remote logs hold the only copy.

Ownership is checked before anything changes. Removal is refused if the folder
belongs to another Harbour entry or another account, the container was installed
by another SSH account, or a setup is still running on the host. No file is
deleted until the container is gone and the endpoint has stopped answering, and
Harbour then checks the address itself before removing its own entry.

If a removal is interrupted, the endpoint stays listed as **Awaiting
confirmation**. Press **Remove** again to finish. If the host had already
finished, that reports that no endpoint was found: use **Remove from Harbour
only**. If the endpoint is in fact still running, use **Check connection**. A
deployment is never blocked by an unfinished removal.

Files Harbour did not create, including anything you added to `logs/`, are never
deleted. They are listed in the output and left in
`~/harbour-c-remote-removed-ID-DATE-TIME`. Old uploads are recognised by
their contents, so your own backups with similar names are left alone; uploads
newer than 20 minutes stay, in case they belong to a setup in progress. Docker's shared build cache and
your firewall rules are not changed.

**Remove from Harbour only** removes the entry and pauses its recurring tests
without contacting the host. Use it when the host is gone, no longer accepts SSH
passwords, or the endpoint was already removed. If the host still runs the
endpoint, it keeps running with its ports open. To clean up by hand, sign in with
the account that installed it. Compose must not run from a folder with an unrelated
`.env` file, hence the first line:

```sh
cd /
docker compose --project-name harbour-c-remote down --rmi local
rm -rf ~/harbour-c-remote
ls -d ~/harbour-c-remote-*    # Earlier uploads; delete the ones you do not need.
```

### Remote files

The deployment always lives in the SSH user's **`~/harbour-c-remote`**:

```text
harbour-c-remote/
  compose.yaml, Dockerfile, build-iperf.sh, call_endpoint_service.py
  endpoint.json, .env       # protected configuration; token is in endpoint.json
  previous/                # one protected previous deployment configuration
  logs/
    26-10-13/
      upload-HHMMSS-id.jsonl
      download-HHMMSS-id.jsonl
      run-TESTID-upload.jsonl
      run-TESTID-download.jsonl
    26-10-14/
      ...
```

Dates use **UTC**, always `YY-MM-DD`. JSONL records have UTC timestamps and
contain listener lifecycle events plus chunks of iperf's JSON output. The
original iperf result can span consecutive output records; these are endpoint
logs. Independently indexed run files retain complete remote JSON documents,
run IDs, direction, boot ID and observation time, and survive container restart. Files rotate at
3 MiB and date boundaries when output arrives. The next output after midnight
is written into the new date folder. Completed files expire after the chosen
retention or when the 1 GiB total cap is reached. Cleanup runs every 30 seconds;
current writer files and data between cleanup passes can temporarily exceed the
cap. Existing logs survive container recreation and repeat deployments.

Harbour encrypts the HTTP token in its database and never sends it back in
settings, test exports or setup progress. The remote configuration and logs use
owner-only permissions. The generated token remains in the protected remote
configuration for administrative HTTP clients. Read-only Harbour users may download logs; only administrators
can configure/deploy endpoints. The remote API provides `GET /logs`,
`GET /logs/YY-MM-DD`, `GET /logs/YY-MM-DD/name.jsonl`, `GET /status` and
`GET /runs/TESTID`, all token protected. Per-run documents are bounded to 16 MiB
and a paired response to 32 MiB; client output is bounded to 24 MiB per direction.
It has no execution or upload endpoints, rejects symlinks/traversal and bounds
file size, socket wait time and concurrent connections. Tokens stay in headers,
never URLs. Plain HTTP requires a trusted LAN or VPN: it does not encrypt the
bearer token. A random port is not access control.

The bundle starts one unprivileged container containing two iperf3 listeners
and the HTTP service. It uses a read-only root filesystem, limited memory/PIDs,
no Linux capabilities and separate persistent log/config mounts. The chosen
traffic ports must allow **both TCP control and UDP data**; the log port needs
TCP. Restrict all three published ports to the intended Harbour site using the
host/cloud firewall. The installer does not change firewall rules. The HTTP
token protects logs only; iperf itself remains source-restricted. Each listener
has a 10 Mbps abort limit and rejects tests longer than 3630 seconds, following
[ESnet's documented server options](https://software.es.net/iperf/invoking.html).
The remote host needs spare CPU/bandwidth, and one endpoint pair serves one site
at a time. Multiple sites need separate hosts/deployments.

The files in `deploy/call-test-endpoint` are installer templates. The WebUI
bundle adds the standalone service and installer; copying that template folder
alone is no longer a complete deployment. A failed update keeps a protected
`previous/` copy of managed configuration for administrator recovery; it does
not automatically roll back or erase logs.

Harbour launches separate upload and reverse-download clients, allowing the
asymmetric app presets. A single `--bidir` test would apply the same configured
rate to its streams. The endpoint uses `-J` and Harbour requests its results, so
the upload receiver's intervals are available after completion. No Docker API
access or privileged container is needed. [iperf3 options](https://software.es.net/iperf/invoking.html).

Harbour's container includes iperf3 after rebuilding. For native Harbour installs,
install iperf3 through the host package manager and ensure it is on the service's
PATH. The UI reports whether it is available. No automatic host package install
is performed by the app. Docker NAT/container networking remains part of the
tested path; record the actual deployment and routes when comparing results.

For an existing Harbour deployment, run in its repository directory:

```sh
git pull --ff-only
python3 scripts/start.py
```

This rebuilds and restarts Harbour, including its iperf3 client. The remote
endpoint is deployed separately. Start a test from the Call tests tab only after
that endpoint is reachable. Deploying an endpoint alone does not start traffic;
starting a test or explicitly enabling a schedule does.

## Useful subsequent extensions

- **Video frame bursts:** iperf2 has an isochronous mode that varies frame sizes at
  a chosen frame rate, making it closer to video-shaped load. It is a separate,
  incompatible protocol and would need its own endpoint and parser. It still
  does not emulate FaceTime, Teams or Zoom adaptation. [iperf2 manual](https://iperf2.sourceforge.io/iperf2-user-manual.html).
- **Real media on the affected client:** a self-hosted WebRTC test page and peer
  can exercise the phone/laptop's Wi-Fi, encoder/decoder, adaptive media and jitter
  buffer using synthetic audio/video. Collect supported freeze, concealment,
  loss, jitter and candidate-path statistics; record whether traffic was relayed.
  This remains a test of our WebRTC session, not certification of another app.
- **Application-specific confirmation:** repeat FaceTime calls on the affected
  Apple device and use Teams/Zoom's real-call diagnostics where available. Keep
  these observations separate from synthetic results.

Docker gives us room to add those services later. The controlled UDP test is the
first implementation; no WebRTC, RTP codec model or vendor-call emulator is
included in this version.

## Recurring tests and longer calls

**Call tests → Add recurring test** uses the same profile/rate/duration controls. Loads can
run for any integer duration from 10 seconds to 3600 seconds, with 30/60-minute
suggestions. Choose a start-to-start interval in minutes (up to seven days).
The interval must include both quiet periods, the load, and at least 30 seconds
for result collection. For example, a 60-minute load with 60-second quiet periods
fits a 120-minute interval. The displayed payload estimate is per run.

Create multiple named schedules, each with its own profile, endpoint, duration,
quiet periods and interval. The first run occurs one interval after saving unless
you choose a first-run time. **Edit** changes the selected schedule; changing its
profile preserves the next due time and previous results. Changing the interval
or resuming a paused schedule schedules the next run one interval ahead unless
you specify a next-run time. An active run keeps its original profile and settings.

**Start now** runs a saved profile once without changing its recurring timing or
enabling a paused schedule. **Pause / Resume** controls future starts; **Remove**
removes only that schedule and retains its test results. **Stop test** ends the
active run. **Results** filters the history for that schedule, including run time,
profile used, completion state, directional receiver statistics, analysis and the
combined compressed evidence download. **All tests** includes removed schedules.
Existing single schedules and their retained run history migrate automatically.

One test runs at a time across Harbour. When another test is active, due schedules
wait in due-time order. Each runs once when the slot becomes free, then advances
to its next future interval; missed intervals are not replayed as a backlog.
Unavailable recording or endpoint attempts are skipped and reported. Scheduling
pauses while Harbour is stopped and advances overdue slots on restart. A saved
schedule requires a confirmed managed endpoint and stores no SSH credential.
No Codex/chat automation is involved.

Runs and collected evidence use the scheduled age and byte retention policy
for both scheduled and one-off tests. The combined view displays up to 50 recent runs;
select a schedule to see its retained history. Active
runs protect their raw recorder window from cleanup until collection finishes.
The aggregate capture is bounded to 300,000 rows / 128 MiB of serialized recorder
samples (enough for the normal 12-target, 250 ms, hour-long collection pattern);
exceptionally chatty logs or large router payloads can hit the cap, which is
reported as partial evidence. Protection can temporarily exceed raw-retention
size limits. Receiver parsing retains up to 7202 intervals per direction.

## Live call results

While the Call tests tab is visible, Harbour requests live readings every five
seconds. It updates values and changed rows in place, preserving the section,
controls, scroll position, keyboard focus and open editing dialogs. It continues
even when the router's dashboard readings have not changed. Requests do not
overlap if the remote endpoint is slow.

The live card shows phase, elapsed time, throughput, receiver packet loss and
jitter for upload and download. Values describe the latest one-second interval,
not the cumulative call, and remain provisional until final collection. Baseline
and recovery phases remain visible. Missing or stale receiver readings are
shown as unavailable, never as zero loss.

The pinned iperf3 3.22 client and endpoint emit JSON interval events while retaining
the original complete JSON result using `--json-stream --json-stream-full-output`.
These output modes are documented in the
[ESnet iperf3 manual](https://github.com/esnet/iperf/blob/3.22/src/iperf3.1).
Download receiver measurements come from Harbour's client; upload receiver
measurements are fetched through the endpoint's token-authenticated `/live`
route. The endpoint ID and session cookie must match the active client session.
The endpoint reports sample age using its own monotonic clock, and Harbour adds
HTTP retrieval time; an interval older than ten seconds is marked stale. A new
session clears the endpoint's previous live readings. Sender throughput can be
shown separately while waiting, but sender-side values cannot supply receiver
loss or jitter.

**Redeploy existing remote endpoints from the WebUI for live upload receiver
readings.** Older endpoints still provide final evidence and local download
readings; the live card identifies the missing capability. Redeployment preserves
dated remote logs. Final analysis and exports continue to use the complete
results and identity-checked remote logs, independently of browser polling.

## Correlation, analysis and aggregate export

Each direction carries `harbour:TESTID:upload` or `:download` in iperf3's
`--extra-data`. Harbour independently fetches the remote indexed logs using the
HTTP token, then requires the run ID, direction **and matching iperf cookie** on
both sides. Timestamp proximity alone never assigns an unrelated test's log.
These fields are transmitted and emitted by the pinned implementation:
[ESnet iperf3 3.22 source](https://github.com/esnet/iperf/blob/3.22/src/iperf_api.c).

Three authenticated clock probes before and after the load bracket each remote
clock observation with local send/receive times; the shortest exchange provides
the offset estimate and half-round-trip uncertainty. Clock steps or changed boot
IDs disable remote interval alignment while preserving identity matching.
Connection timestamps precede packet flow: start bounds therefore span the
connection timestamp through result-observation time minus measured duration.
Those bounds retain handshake/output delay and timestamp precision. Remote
bounds also include offset uncertainty/drift; they do not measure one-way latency.
Unobserved clock changes between probes remain a limitation.

**Analysis** displays directional receiver loss/jitter, remote match status,
baseline/load/recovery probe comparisons, receiver intervals, clock/evidence
limits and router findings across the complete call. Packet loss, summary or
interval jitter above 30 ms, and a ≥20 ms rise in p95 RTT are review signals,
not vendor pass/fail certification or MOS. Coincident UDP loss and probe issues
are reported as overlap within stated timing uncertainty; fault location and
root cause remain unestablished. Analysis runs locally without external AI calls.

**Download all evidence (.json.gz)** contains a manifest, profile/version/source,
actual rates and times, original client JSON, independently fetched remote JSON
and dated log paths, clock measurements, recorder samples/settings/run metadata,
and deterministic analysis. No SSH password, HTTP token or callback challenge is
included. Collected evidence is compressed and saved in Harbour, so remote log
retention or later endpoint loss does not erase an existing export. **Collect /
retry evidence** retries HTTP retrieval and merges retained local samples without
discarding earlier evidence. Missing/failed/cancelled directions stay explicit.

Older endpoints must be redeployed from the WebUI to gain startup confirmation,
indexed correlation and the 60-minute server limit. Existing daily logs survive.

## Validation for the initial implementation

Local validation passed 465 Python tests, the OpenWrt desktop/mobile browser
fixture, syntax checks and Docker image/Compose checks. The runner also completed
a ten-second simultaneous 128/256 kbps test using Linux iperf3 3.18 in a disposable
container with external networking disabled, returning receiver intervals in
both directions. Native iperf3 3.21 result formats were checked on loopback.
No remote endpoint, monitored router, real call, Wi-Fi client or WAN path was
tested or deployed. Actual-router CPU overhead and real-call correlation remain
field-validation work.

The subsequent 0.1.32 dependency upgrade pins iperf3 3.22 in both Docker images;
see [stack versions and compatibility notes](DEPENDENCIES.md). The WebUI installer includes the shared `build-iperf.sh` in each deployment bundle.

## Validation for the remote installer and layout update (0.1.34)

- Full suite on the pinned Linux Python 3.15 runtime: **480 passed, 1 skipped**
  (the platform-specific macOS launcher). After the final installer changes,
  all **37 endpoint, collector setup and call-test tests passed**, including
  the additional complete SSH bootstrap protocol fixture for this endpoint.
- OpenWrt browser checks passed at 390, 700, 900, 1200, 1440 and 2600 px:
  separate views, responsive probe cards, bounded sidebar, undimmed mobile
  drawer, WebUI deployment form, log date selection and download links.
  Existing refresh/resource and collector-install browser suites also passed.
- Both Docker images built. The endpoint was tested as an unprivileged user
  with a read-only filesystem and external networking disabled. Simultaneous
  ten-second UDP loads at 128/256 kbps returned receiver measurements in both
  directions and remote upload intervals. Local dated logs and authenticated
  HTTP downloads worked; bad tokens and unsafe paths were rejected. This caught
  and resolved a Docker file-permission issue before publication.
- Real HTTP tests cover token authentication and Harbour's log proxy; filesystem
  tests cover UTC rollover, file rotation, retention and symlinks. Installer
  tests preserve existing logs/configuration and exercise the separate setup
  connection, sudo secrecy, cancellation and OpenWrt installation refusal.
- Production Harbour container smoke checks passed for authentication, encrypted
  credentials, permissions, persistence and non-root/read-only operation.

The remote installer is ready to run from the WebUI. No user-owned remote host,
router, firewall or real-call path was changed or tested during this update.

## Validation for one-shot deployment, correlation and schedules (0.1.36)

- Full pinned Linux Python 3.15 suite: **492 passed, 1 skipped**. Follow-up tests
  cover the final jitter-spike and active-window retention changes; the affected
  local suite passed **67 tests**, followed by **90 passing targeted tests** on
  the pinned Linux runtime (including the no-sudo/rootless installer check). Existing deprecation/SSH fixture warnings do
  not represent live endpoint observations.
- Browser fixtures cover deployment with only an OpenWrt server in Harbour,
  automatic transition to profiles, absence of a sudo prompt, long-duration
  recurring scheduling, analysis, downloads and responsive layout. The existing
  collector progress/cancellation/password workflow also passes independently.
- Both production images build. A real isolated endpoint completed simultaneous
  10-second UDP streams, sent its HTTP startup callback, and returned independent
  remote records with cookies matching the client results. An actual 3600-second
  request was accepted and deliberately stopped after three seconds: this checks
  the server duration limit, **not** an hour of sustained WAN performance.
- Production Harbour smoke tests passed authentication, key generation, 2FA,
  permissions, durable restart and non-root/read-only operation. Password
  lifetime, callback authentication, migration, export, clock-step rejection,
  schedule restart/overlap and hour-long interval parsing have focused tests.

No user-owned endpoint or router was deployed or changed. Real WAN behavior,
remote routing/firewall reachability and sustained-hour performance remain to be
checked on the user's deployment.

## Validation for retained Install artifacts (0.1.37)

- Pinned Linux Python 3.15 regression suite: **502 passed, 1 skipped**; one
  existing Starlette/httpx deprecation warning. Focused local installer and
  artifact tests: **39 passed**.
- Both collector and OpenWrt browser suites pass. They verify downloads during
  and after streaming, preservation of output beyond the browser's visible tail,
  an explicit Continue button after deployment, saved artifact browsing, failed
  transcripts, safe text rendering, credential exclusion and mobile layout.
- Persistence checks cover failed/cancelled attempts, a disconnect before response
  headers, a real HTTP client disconnect, restart recovery, deleted hosts,
  pagination, administrator-only retrieval, split-secret redaction, output limits
  and storage failures. No user-owned remote host was deployed or changed.

## Validation for editable schedules and live results (0.1.38)

- Pinned Linux Python 3.15 regression suite: **510 passed, 1 skipped**. The final
  focused call-test, endpoint, evidence and scheduling suite passed **37 tests**;
  the existing Starlette/httpx deprecation warning remains.
- Browser checks pass for multiple schedules, changing profiles and quiet periods,
  pausing, starting a paused schedule once, filtering results, removing one
  schedule, and desktop/mobile layout. Live updates preserve DOM elements, focus,
  scroll position and unsaved form edits even with an unchanged dashboard.
  The separate installer/output-artifact browser suite also passes.
- A real isolated iperf3 client returned live download receiver readings before
  completion and retained its complete final results. The updated endpoint
  returned authenticated live upload receiver readings during simultaneous UDP
  flows, then retained independently indexed final logs with matching cookies.
- Backend checks cover migration and run attribution, independent result
  retention, administrator/CSRF restrictions, sequential due schedules,
  restart behavior, active-run configuration snapshots, mismatched cookies,
  stale readings and an unavailable remote log service.

No user-owned router or endpoint was deployed. Live WAN behavior and a complete
hour-long test remain field validation, not claims made by these isolated checks.

## Reference index

All links below are primary vendor, project or standards sources reviewed for
this work. The review date is above; it is not a claim that the sources were
published or updated on that date. Inline links connect individual findings to
their sources; this index keeps the research together for later review.

| Source | Finding used and limits |
| --- | --- |
| [NetAlly: AirCheck G2 iPerf application note](https://www.netally.com/wp-content/uploads/2021/04/AirCheckG2-iPerf-App-Note-2021.pdf) | UDP testing alongside Wi-Fi connection and radio measurements; supports comparing transport results with the affected client's radio path. |
| [NetAlly: performance testing](https://www.netally.com/knowledgebase/performance-testing/) | Peer and reflector test approaches; directional evidence differs from round-trip evidence. |
| [NetAlly: running a performance test](https://www.netally.com/user-guides/etherscopenxg/Content/B_Testing-Applications/Performance/Running-Performance-Test.htm) | Its documented one-way latency estimate uses RTT divided by two; this does not establish equal delay in each direction. |
| [ThousandEyes: voice tests](https://docs.thousandeyes.com/product-documentation/tests/voice-tests) | RTP tests with codec, DSCP and jitter-buffer settings, including voice MOS. This is evidence for a richer media model, not a basis for assigning video MOS to iperf3 results. |
| [Microsoft: prepare your organization's network for Teams](https://learn.microsoft.com/en-us/microsoftteams/prepare-network#bandwidth-requirements) | Recommended video rates for one-to-one and meeting profiles, distinct from minimum and best-performance rates. Capacity guidance is not a fixed packet signature. |
| [Microsoft: quality of experience review guide](https://learn.microsoft.com/en-us/microsoftteams/quality-of-experience-review-guide) | Real-call quality investigation and network evidence; supports correlating synthetic tests with actual application experience. |
| [Microsoft: Teams Network Assessment Tool](https://www.microsoft.com/en-us/download/details.aspx?id=103017) | Vendor-specific synthetic network assessment against Teams infrastructure. Harbour's private endpoint does not exercise those service paths. |
| [Zoom: desktop system requirements](https://support.zoom.com/hc/en/article?id=zm_kb&sysparm_article=KB0060748) | Different recommended bandwidth for 720p one-to-one and group video; other resolutions and layouts differ. |
| [Apple: FaceTime security](https://support.apple.com/guide/security/facetime-security-seca331c55cd/web) | SRTP and connection establishment; no comparable fixed video bitrate table in this source. |
| [Apple: use FaceTime and iMessage behind a firewall](https://support.apple.com/en-us/102036) | Connectivity requirements; does not substantiate Harbour's provisional 2/2 Mbps choice. |
| [ESnet: invoking iperf3](https://software.es.net/iperf/invoking.html) | UDP, reverse and bidirectional modes, rate and length settings, JSON output and server limits used by the implementation. |
| [ESnet: iperf3 3.22 manual](https://github.com/esnet/iperf/blob/3.22/src/iperf3.1) | Streaming interval JSON together with complete JSON output; live transport statistics remain distinct from final receiver evidence and application quality. |
| [iperf2 user manual](https://iperf2.sourceforge.io/iperf2-user-manual.html) | Isochronous frame-oriented traffic as a possible future extension; requires a different endpoint and parser. |
| [W3C: WebRTC statistics API](https://www.w3.org/TR/webrtc-stats/) | Media statistics for a possible browser-based test, including freezes, concealment and jitter-buffer delay; actual browser support needs checking. |
| [IETF RFC 8836: congestion control requirements for interactive real-time media](https://www.rfc-editor.org/rfc/rfc8836.html) | Interactive media adapts to network conditions; fixed-rate UDP alone does not reproduce that behaviour. |
