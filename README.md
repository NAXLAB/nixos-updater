# NixOS Updater

GTK4 / libadwaita front end for **flake update → build → switch**.

## Run
    nix run .                 # build and run
    nix develop               # then: python -m nixos_updater   (runs from source)
    python -m nixos_updater --check    # open and check immediately

NixOS module (installs the app, plus an optional background timer):

    inputs.nixos-updater.url = "path:/home/you/nixos-updater";   # or git
    # in your configuration:
    imports = [ inputs.nixos-updater.nixosModules.default ];
    programs.nixos-updater = {
      enable = true;
      # optional; anything you set here is fixed and greyed out in the window:
      # autoUpdate = true;  autoBuild = true;  checkFrequency = "daily";  checkTime = "03:00";  # whole hours only (HH:00)  directory = "/home/you/nixos-config";
    };

## Where things live
| File | What it is |
|---|---|
| `nixos_updater/config.py` | Settings (JSON in `~/.config/nixos-updater/`), schedules |
| `helper/nixos-updater-helper` | The only code that runs as root: started by `pkexec`, does `activate` only |
| `data/dev.local.NixosUpdater.policy` | The polkit action that names the helper |
| `nixos_updater/engine.py` | No GTK. Reads flake.lock/generation/kernel, runs the pipeline on a worker thread, and writes `status.json` live |
| `nixos_updater/runner.py` | One job from start to finish (`--run JOB` from the window, `--scheduled` from the timer): the same code for both. Brings the next step to you when nobody is watching |
| `nixos_updater/status.py` | The files everything shares: `status.json`, `run.log`, `run.lock`, `window.lock` |
| `nixos_updater/remote.py` | The window's side: starts and cancels runners, reads `status.json` |
| `nixos_updater/viewmodel.py` | No GTK. What the window shows, which buttons are on, which dialog to offer |
| `nixos_updater/window.py` | All UI. It draws what `viewmodel` says |
| `nixos_updater/background.py` | Notifications and detached processes |
| `nixos_updater/__main__.py` | CLI flags (`--check`, `--scheduled`, `--prompt`) |
| `nix/package.nix`, `nix/module.nix`, `flake.nix` | Packaging, NixOS module, dev shell |
| `tests/` | `python -m unittest discover tests` (needs only Python), one file per feature |

## How it behaves
- **Check for Updates** = update command, then build if flake.lock changed, then the switch dialog.
  **Rebuild** = build only. **Rebuild & Switch** = build, then the switch dialog. Whenever a build finishes
  while the window is open, the switch dialog opens. Dialog buttons: *Switch now* / *On next boot* (installs it as
  the next boot's system without activating it now) / *Not now*. *Not now* is the one Enter presses.
- **Roll back flake** copies back the flake.lock that was saved just before the last update changed it (the app does
  it itself, atomically; it only restores `flake.lock`, it doesn't touch your system, and the new file is owned by
  you). It discards the waiting build.
- **"Updated" inputs** = flake.lock differs from a per-directory copy in `~/.local/state/nixos-updater/snapshots/`,
  taken after every successful switch (the first run assumes your current lock is what you're running).
- **One status file.** `~/.local/state/nixos-updater/status.json` holds the latest job (what is running, its steps,
  progress, error, where its log is) and the build waiting to be switched to. Every job, whether you started it in the
  window or the timer did, takes the run lock first and then writes that file live. The window keeps no job state of
  its own: it reads the file, so it shows a scheduled run live, and Cancel works on it. Starting a job clears the
  previous job's error, log and messages at once. A job that can't get the lock changes nothing.
- **The waiting build** (in `status.json` plus `./result`) survives closing the window. It is kept when an update
  finds nothing new, and when a password prompt is dismissed or a switch fails. It is discarded when flake.lock
  changes, when a new build starts, when a switch succeeds and when you roll back the flake.
- **Checking the folder.** The build is only "the one you reviewed" while the flake directory is unchanged since it
  was made. The window hashes the folder once, when it first sees the waiting build (also when it opens), in a
  thread, and shows "Rebuild Needed" if it changed. Switch hashes it again right before asking for authentication and
  discards the build if it changed. Before and after a build the same fingerprint is compared too, so a build during
  which files changed is rejected. It covers files and symlinks (not `.git`, `result*`, editor swap files).
- **Privileges (polkit):** your update and build commands run as *you* and need no root. The only thing that
  needs root, activating the built system, goes through `nixos-updater-helper`, started with
  `pkexec`. polkit shows your desktop's own authentication dialog; this app never sees or stores a password.
  The helper (`helper/nixos-updater-helper`, standard library only, short enough to read in one sitting; the package installs it unmodified, not wrapped) accepts exactly one request:
  `activate switch|boot /nix/store/<hash>-nixos-system-…`. It refuses anything else, checks the path
  is a canonical, root-owned, non-writable `nixos-system` directory in the store, sets the system profile, and runs
  that system's `switch-to-configuration` (as its own transient systemd service, like `nixos-rebuild`).
  The policy (`dev.local.NixosUpdater.run`) is `auth_admin` in all three contexts: an administrator must authenticate
  every time, nothing is remembered. You need a polkit authentication agent in your session (GNOME, KDE and
  DankMaterialShell have one). Without one, the switch step fails with a message saying so.
- **Commands:** there are no built-in commands; you enter one for each step under *Update Pipeline* (an empty step
  fails with a message saying so). Example update `nix flake update`, build `nixos-rebuild build --flake .#host`.
  The build must leave `./result` pointing at the built system (`nixos-rebuild build` does). There is no switch
  command: switching activates exactly that store path, which is the one you reviewed, without evaluating or building
  again. Pipelines fail when any stage fails (`pipefail`), so `build |& nom` is safe. `sudo` inside these commands prints a
  message instead of asking for a password (a convenience, not a security boundary: they run as you anyway).
- **Scheduled runs** (`--scheduled`, started by the module's user timer every hour): exit at once unless a check is due
  per Update Frequency and Update Time (once per period, at the first wake-up at or after that hour; the time is a
  whole hour, `HH:00`). A due check is a normal `check` job: update, then build if *Build After Updating* is on. Then a
  notification (silent if nothing changed): "Ready to switch", "Flake updated" or "Update failed". **A scheduled run never
  opens the window by itself**: the window opens on the confirm dialog when you click the notification. It never
  switches by itself, needs no root, and does nothing until an Update command is set. If another job holds the run lock it
  skips quietly and doesn't use up its period. If your flake.lock is root-owned from earlier `sudo nix flake update`
  runs, fix it once: `sudo chown $USER flake.lock`.
- **Notifications.** Clicking one while the window is already open brings it forward and shows the pending confirm
  dialog (never a second dialog on top of one that is open). Clickable notifications have no time limit: the job exits
  right away and hands the wait to a small detached process that keeps the notification until you click or dismiss it.
  A newer notification replaces an older one still waiting. Needs `notify-send` (libnotify >= 0.8 for clickable
  notifications); the package puts it on PATH.
- **Jobs run detached.** A job started from the window runs in its own process (`nixos-updater --run`), so closing the
  window does not stop it. When it finishes and no window is open, a build or update opens the window on the confirm
  dialog, a finished switch is a notification (with a restart note if the kernel changed), and a failure is a
  notification whose click opens the window.
- Needs libadwaita >= 1.5 (AlertDialog) and GTK >= 4.12.

## Safety notes
- **Cancel** is hidden while switching: killing `switch-to-configuration` half-way can leave
  the system half-activated. (Dismissing the polkit dialog cancels cleanly: the build stays waiting.) A step that
  already succeeded is never reported as cancelled.
- The window and runner start in their own systemd scope (when available), so a switch that restarts this app's
  unit can't kill them.
- Progress: `[n/m built]` (nom) or plain Nix's "these N derivations will be built" + "building '…'" lines.
- Config is saved atomically, writing only the settings that process changed, so the window and the scheduled run
  don't overwrite each other.
- The "updated inputs" baseline (`snapshots/`, refreshed on every switch) and the Roll back flake copy (`backups/`,
  saved before each update that changes flake.lock, kept across switches) are per flake directory, in the state dir.
- **Trust model.** The helper checks that what it activates is a real, root-owned `nixos-system` in the Nix store;
  the gate is polkit authentication, the same as `sudo nixos-rebuild`. "Switch exactly what you reviewed" (the
  fingerprint and store path in `status.json`, `./result`) is bookkeeping in files you own: it protects against
  mistakes and stale builds, not against code already running as your user. The "Generation N → M" text comes from
  the same record.
- **polkit:** the window runs in a systemd scope, which polkit may not count as part of your login session, so
  `allow_any` and `allow_inactive` are `auth_admin` as well (not `no`, which would deny the switch). An
  administrator's authentication is always required.
- **Boot files:** "Restart" is shown when the kernel, initrd or kernel modules of the running system differ from
  the booted one. "Generation N" for a new build is the highest existing generation + 1.
- A switch that activates but reports failed units (exit status 4) counts as done, with a note in the log.
- The log keeps the last 5000 lines in the window; `run.log` in the state directory has all of the latest job's.
- The scheduled service runs at idle CPU/IO priority and only on AC power; its PATH includes your user profile.
- The app id `dev.local.NixosUpdater` is a placeholder (not a domain you own); change it in the desktop file,
  policy, icon names and `window.py` together if you publish this.
- A check you run by hand *before* today's check hour doesn't use up today's scheduled check; one after it does.

## License
MIT, copyright NAXLAB. See `LICENSE`.
