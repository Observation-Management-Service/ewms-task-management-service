<!--- Top of README Badges (automated) --->
[![GitHub release (latest by date including pre-releases)](https://img.shields.io/github/v/release/Observation-Management-Service/ewms-task-management-service?include_prereleases)](https://github.com/Observation-Management-Service/ewms-task-management-service) [![GitHub issues](https://img.shields.io/github/issues/Observation-Management-Service/ewms-task-management-service)](https://github.com/Observation-Management-Service/ewms-task-management-service/issues?q=is%3Aissue+sort%3Aupdated-desc+is%3Aopen) [![GitHub pull requests](https://img.shields.io/github/issues-pr/Observation-Management-Service/ewms-task-management-service)](https://github.com/Observation-Management-Service/ewms-task-management-service/pulls?q=is%3Apr+sort%3Aupdated-desc+is%3Aopen)
<!--- End of README Badges (automated) --->

# Task Management Service

EWMS's Task Management Service (TMS): The HTCondor Interface
<!--- Top of README Metadata Section (automated) --->

<!--- note: this information is pulled from the pyproject.toml --->

<dl>
    <dt><sub>Keywords</sub></dt>
    <dd><sub>WIPAC&nbsp;&nbsp;·&nbsp;&nbsp;IceCube&nbsp;&nbsp;·&nbsp;&nbsp;Observation Management Service&nbsp;&nbsp;·&nbsp;&nbsp;Event Workflow Management System&nbsp;&nbsp;·&nbsp;&nbsp;EWMS&nbsp;&nbsp;·&nbsp;&nbsp;task&nbsp;&nbsp;·&nbsp;&nbsp;Task Management Service</sub></dd>
    <dt><sub>URLs</sub></dt>
    <dd><sub><a href='https://observation-management-service.github.io/ewms-docs/internal/tms.html'>Documentation</a>&nbsp;&nbsp;·&nbsp;&nbsp;<a href='https://github.com/Observation-Management-Service/ewms-task-management-service'>Homepage</a>&nbsp;&nbsp;·&nbsp;&nbsp;<a href='https://github.com/Observation-Management-Service/ewms-task-management-service'>Source</a>&nbsp;&nbsp;·&nbsp;&nbsp;<a href='https://github.com/Observation-Management-Service/ewms-task-management-service/issues'>Tracker</a></sub></dd>
</dl>

<br>
<!--- End of README Metadata Section (automated) --->

The TMS is the central component responsible for communication between the [WMS](https://observation-management-service.github.io/ewms-docs/services/wms.html) and an [HTCondor](https://htcondor.org/) pool. It runs on an HTCondor Access Point (AP). This service:

- **Starts** HTCondor clusters for new taskforces (1:1), see [taskforce](#taskforce).
- **Stops** HTCondor clusters (`condor_rm`) when necessary.
- **Watches** HTCondor clusters, snapshots taskforce-level stats, and relays information to the WMS.

## Overview

In short, the TMS receives its instructions from the Workflow Management Service ([WMS](https://observation-management-service.github.io/ewms-docs/services/wms.html)).

### Starting and Stopping Taskforces/Clusters

Internally, the service makes routine calls to the WMS to determine whether to start or stop clusters for specific taskforces.

### Watching the Job Event Logs

Concurrently, the service sends updates to the WMS for each taskforce in a job event log. Taskforces share a job event log if they start on the same day. A new file is created as needed, and files are deleted after a period of inactivity.

For statelessness, when the TMS restarts, snapshot'd taskforce updates will be re-sent to the WMS, which handles these appropriately.

## How to Build

The `image-publish.yml` GitHub Actions workflow publishes this package as an Apptainer image in CVMFS when a new release is made.

## How to Run

**In production, a TMS instance runs on an HTCondor Access Point (AP) using systemd.** Files for this are in [tms-prod/](./resources/systemd/tms-prod) and [tms-dev/](./resources/systemd/tms-dev), as well as additional helper scripts in [resources/systemd/](./resources/systemd/).

Whichever systemd variant you choose, a `envfile` is required. The file for `tms-prod` looks something like (minus the redactions):

```bash
EWMS_ADDRESS="https://ewms-prod.icecube.aq"
EWMS_CLIENT_ID="ewms-tms-prod"
EWMS_CLIENT_SECRET="XXXX"
EWMS_TOKEN_URL="https://keycloak.icecube.wisc.edu/auth/realms/IceCube"

JOB_EVENT_LOG_DIR="/.../tms-prod/jobs"

TMS_ENV_VARS_AND_VALS_ADD_TO_PILOT="_EWMS_PILOT_APPTAINER_BUILD_WORKDIR=/srv/var_tmp/"
TMS_WATCHER_INTERVAL="15"

TMS_INPUT_DOWNLOAD_HOSTS="data.example.com files.example.com"
```

### Downloading Input Files from Firewalled Hosts

By default, each HTCondor worker fetches a taskforce's `http(s)://` input files itself. This fails if workers can't reach the host. For hosts listed in `TMS_INPUT_DOWNLOAD_HOSTS`, the TMS instead downloads each file once per taskforce, to `ewms-taskforce-<uuid>/inputs/` in `JOB_EVENT_LOG_DIR`, and HTCondor transfers it to the workers as a local file. Workers still fetch URLs on all other hosts.

| Environment variable           | Default           | Meaning                                                                            |
|--------------------------------|-------------------|------------------------------------------------------------------------------------|
| `TMS_INPUT_DOWNLOAD_HOSTS`     | _(none)_          | Space-separated hostnames, matched exactly. Redirects must also stay on this list. |
| `TMS_INPUT_DOWNLOAD_TIMEOUT`   | `600` (10 min)    | Seconds allowed per file, including retries.                                       |
| `TMS_INPUT_DOWNLOAD_MAX_BYTES` | `1073741824` (1 GiB) | Maximum size per file.                                                          |

If a file can't be downloaded, the TMS reports to the WMS that the taskforce failed to start. This includes when two input files have the same name, because all input files share one directory on the worker.

Things to consider:

- **Access:** anyone who can submit a workflow can have the TMS fetch any URL on a listed host and send the file to workers outside the firewall. List only hosts where this is acceptable.
- **Pre-signed URLs:** these work, but must still be valid when the TMS starts the taskforce. Query strings are removed from the download logs and errors, because they contain the signature.
- **AP load:** the AP sends every downloaded file to every worker, and HTCondor's `MAX_TRANSFER_INPUT_MB` applies.
- **Delays:** taskforces are started and stopped one at a time, so a slow download delays the others.
- **Disk:** downloads are kept, then archived and deleted, along with the rest of the taskforce's directory.

### Using Input Files in Containers

The TMS sets `EWMS_PILOT_INPUT_FILES`, a JSON list of the names of the taskforce's input files, for example `["startup.json"]`. The pilot uses it to put those files in the data hub, where the init and task containers can read them at `{{DATA_HUB}}/<name>`. This requires a pilot version that supports `EWMS_PILOT_INPUT_FILES`.

- For a URL, the name is the last segment of its path, without the query string.
- Users can't set this variable; the TMS overrides any value they give.
- Input directories given with a trailing `/` are transferred but not listed, because HTCondor transfers only their contents.

## How to Update in Production

Use the helper script, [update_tms_image_symlink.sh](resources/systemd/update_tms_image_symlink.sh), to roll out a new TMS version on an HTCondor Access Point (AP) using systemd:

```bash
ewms@sub-2 ~/resources/systemd/tms-dev $ ./update_tms_image_symlink.sh v1.2.3
```

## EWMS Glossary Applied to the TMS

### Workflow

_Is not relevant to the TMS._ _[Compare to WMS.](https://observation-management-service.github.io/ewms-docs/services/wms.html#workflow)_

### Task

A **task** is not a first-order object in the TMS. However, each taskforce holds references to a container, arguments, environment variables, etc. In other words, the WMS supplies the TMS with only the task's relevant information. _[Compare to WMS.](https://observation-management-service.github.io/ewms-docs/services/wms.html#task)_

### Task Directive

_Is not relevant to the TMS._ _[Compare to WMS.](https://observation-management-service.github.io/ewms-docs/services/wms.html#task-directive)_

### Taskforce

The **taskforce** is the primary object within the TMS. It is associated with one HTCondor cluster. See Taskforce's [`cluster_id`](https://observation-management-service.github.io/ewms-docs/apis/_generated/wms-objects.html#taskforceobject).  
_[Compare to WMS.](https://observation-management-service.github.io/ewms-docs/services/wms.html#taskforce)_

#### Cluster

The **cluster** is the realization of a **taskforce** within an HTCondor pool. The two are mapped 1:1 and are nearly synonymous at a high level.

However, the term "cluster" is used exclusively within the context of an HTCondor pool, the job event log, and debugging. Unlike the taskforce, the cluster is not relevant in the broader EWMS context.

Bump semver release test 1
