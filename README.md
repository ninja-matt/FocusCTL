# FocusCTL

FocusCTL is a macOS command-line client and local stdio MCP server for OmniFocus 4.
It uses Omni Automation through `osascript` and Python 3.13's standard library.
The executable is `ofctl`; MCP tool IDs start with `ofctl_`.

**Read-only by default.** Live reads and previews have been exercised on OmniFocus
4.10.3. Mutation paths have been tested with fixtures, not against a live database.
Keep writes disabled. A preview hash identifies a plan, not the person approving it.

## Install

Use macOS with OmniFocus 4.10.3 in `/Applications` and Python 3.13 at
`/opt/homebrew/bin/python3.13` (or set `OFCTL_PYTHON` to its absolute path).
Open OmniFocus first. The installer checks this exact app version and requires
writes to be disabled. macOS may ask for Automation access.

```sh
git clone https://github.com/ninja-matt/FocusCTL.git
cd FocusCTL
bash scripts/install.sh
~/bin/ofctl doctor
~/bin/ofctl stats
```

Check for `ok: true`, `probe.appVersion: "4.10.3"` and `writesEnabled: false`
in the doctor response. The installer stages a versioned release under
`~/Library/Application Support/OFCTL/` and installs `~/bin/ofctl`.

## Use the CLI

```sh
~/bin/ofctl inbox
~/bin/ofctl forecast --days 7
~/bin/ofctl forecast --days 7 --limit 20 --offset 0
~/bin/ofctl search "groceries"
~/bin/ofctl get-task TASK_ID
~/bin/ofctl preview-create --name "Buy groceries"
~/bin/ofctl --help
```

Commands return JSON. Task output and previews can contain private notes, so
review them before sharing. Custom perspectives can be listed, but their
contents are not evaluated.

Forecast pages run through upcoming, overdue, then deferred tasks. `counts`
covers all matches. `stats.tasks.overdue` uses effective deadlines, including
inherited dates; `nativeOverdue` and `dueSoon` reflect OmniFocus statuses.
Active lists exclude tasks with completed status even if their own flag is false.
For MCP forecast and search, follow `nextOffset` until null: the byte budget
can shorten a page. Large default forecasts return `compact: true` with IDs,
names and effective dates. Specify `limit` for full records or fetch by ID.

The MCP server reuses project, tag, folder and perspective lists for up to
five seconds. An attempted mutation clears that server's cache. Edits made
elsewhere can take up to five seconds to appear in lists. Point lookups,
previews, write checks and reconciliation always use live data.

## Connect an MCP client

Add a **stdio** server named `FocusCTL`. Use an absolute path rather than `~`.
For MacRemote, choose **Tools → Add MCP Server → Command**, enter the absolute
path to `ofctl` followed by `mcp`, and set `OFCTL_WRITES_DISABLED=true`.
For clients using JSON, replace `YOUR_USERNAME` below:

```json
{
  "mcpServers": {
    "FocusCTL": {
      "command": "/Users/YOUR_USERNAME/bin/ofctl",
      "args": ["mcp"],
      "env": {"OFCTL_WRITES_DISABLED": "true"}
    }
  }
}
```

Start with `ofctl_doctor` and `ofctl_stats`. Grant access only to the tools
you need. The write block does not prevent clients from reading private data.
FocusCTL is an independent integration, not a built-in MacRemote provider.

## Safety and recovery

The shared policy file is `~/.config/ofctl/config.json`. Missing write
authorization blocks mutations. To explicitly block them, keep
`"writes_disabled": true` in that JSON object. Keep the client environment
block as well. If a write ever returns exit code 75, its outcome is uncertain:
do not retry blindly. Inspect `ofctl reconcile --help` and verify the target.

`bash scripts/uninstall.sh --rollback` restores a release previously marked
stable with `bash scripts/install.sh --mark-stable RELEASE_ID`. Without a
stable release it refuses to switch. To uninstall, remove the server from
your MCP client first, then run `bash scripts/uninstall.sh`. This preserves
the local journal, audit log and write policy.

## Development

Run on macOS with Python 3.13. Tests use simulated automation and isolated
installer state; they do not require live task changes.

```sh
python3.13 -B -m unittest discover -s tests
```

[MIT License](LICENSE)
