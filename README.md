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
      # autoUpdate = true;  autoBuild = true;  checkFrequency = "daily";  checkTime = "03:00";  directory = "/home/you/nixos-config";
    };

## Where things live
| File | What it is |
|---|---|
| `nixos_updater/config.py` | Settings (JSON in `~/.config/nixos-updater/`), schedules |
| `helper/nixos-updater-helper` | The only code that runs as root: started by `pkexec`, does `activate` only |
| `data/dev.local.NixosUpdater.policy` | The polkit action that names the helper |
| `nixos_updater/engine.py` | No GTK. Reads flake.lock/generation/kernel, runs the pipeline on a worker thread |
| `nixos_updater/runner.py` | The detached job runner (`--run`, started by the window). Runs the engine, publishes its state, and brings the next step to you if the window is closed |
| `nixos_updater/remote.py` | The window's view of the engine: starts/cancels the runner and polls its state |
| `nixos_updater/runstate.py` | The files runner and window share (`run.json`, `run.log`, `window.lock`) |
| `nixos_updater/window.py` | All UI. One `_build_*` method per section, one `render()` that copies engine state to widgets. It only watches the runner |
| `nixos_updater/background.py` | The unattended run (`--scheduled`): no window, sends the notification |
| `nixos_updater/__main__.py` | CLI flags (`--check`, `--scheduled`, `--prompt`) |
| `nix/package.nix`, `nix/module.nix`, `flake.nix` | Packaging, NixOS module, dev shell |
| `tests/test_engine.py` | `python -m unittest discover tests` (needs only Python) |

## How it behaves
- **Check for Updates** = update command → if flake.lock changed, build → offer switch dialog.
  **Rebuild** = build only (with the window closed it still opens the switch dialog when done). **Rebuild & Switch** = build → offer switch dialog.
  Switch dialog: *Switch now* / *On next boot* (installs it as the next boot's system without activating it now) / *Not now*.
- **"Updated" inputs** = flake.lock differs from a per-directory copy in `~/.local/state/nixos-updater/snapshots/`,
  taken after every successful switch (the first run assumes your current lock is what you're running).
  **Roll Back** copies the flake.lock that was saved just before the last update changed it back (the app does it itself, atomically; it only restores `flake.lock`, it doesn't touch your system, and the new file is owned by you).
- **Privileges (polkit):** your update and build commands run as *you* and need no root. The only thing that
  needs root, activating the built system, goes through `nixos-updater-helper`, started with
  `pkexec`. polkit shows your desktop's own authentication dialog; this app never sees or stores a password.
  The helper (`helper/nixos-updater-helper`, standard library only, short enough to read in one sitting; the package installs it unmodified, not wrapped) accepts exactly one request:
  `activate switch|boot /nix/store/<hash>-nixos-system-…`. It refuses anything else, checks the path
  is a canonical, root-owned, non-writable `nixos-system` directory in the store, sets the system profile, and runs
  that system's `switch-to-configuration` (as its own transient systemd service, like `nixos-rebuild`).
  The policy (`dev.local.NixosUpdater.run`) always requires an administrator; the answer is remembered for a few minutes.
  You need a polkit authentication agent in your session (GNOME, KDE and DankMaterialShell have one). Without one,
  the switch step fails with a message saying so.
- **Commands:** there are no built-in commands; you enter one for each step under *Update Pipeline* (an empty step
  fails with a message saying so). Example update `nix flake update`, build `nixos-rebuild build --flake .#host`.
  The build must leave `./result` pointing at the built system (`nixos-rebuild build` does). There is no switch
  command: switching activates exactly that store path, which is the one you reviewed, without evaluating or building
  again. Pipelines fail when any stage fails (`pipefail`), so `build |& nom` is safe. `sudo` inside these commands prints a
  message instead of asking for a password (a convenience, not a security boundary: they run as you anyway).
- **Background checks** (`--scheduled`, run by the module's user timer every hour): the app exits at once unless a
  check is due per Update Frequency and Update Time (it runs once per period, at the first timer wake-up at or after
  that time). If it is, it runs with **no window**: update, then build if *Build After Updating*
  is on. Then it sends a notification (silent if nothing changed): "Ready to switch", "Flake updated", or
  "Update failed". Clicking it opens the window on the confirm-switch dialog, or on "Rebuild & Switch?" if only the update ran (`--prompt`). With *Build After Updating* off, the background run only updates `flake.lock` (no password needed); the build and switch happen in the window.
  It never switches by itself.
- Background runs have nothing that needs root, and never ask for authentication. If your flake.lock is root-owned
  from earlier `sudo nix flake update` runs, fix it once: `sudo chown $USER flake.lock`.
- A finished build is remembered (`~/.local/state/nixos-updater/pending.json` + `./result`), so opening the window
  later, or after a notification, shows "Ready to Switch" with the confirm dialog. It is discarded if anything in the flake directory changes.
- The window and the background run can't work at the same time (a lock file); the background run just skips.
- **Build After Updating** (on by default): Check for Updates = update, then build if anything changed, then confirm
  the switch. Off: Check stops at "Updates Available"; Rebuild / Rebuild & Switch build on request. Every finished
  build from a check or Rebuild & Switch ends in the confirm-switch dialog.
- **Jobs run detached.** A job from the window (check, rebuild, switch, roll back) runs in its own process
  (`nixos-updater --run`), so closing the window does not stop it; the window only watches `run.json`/`run.log`
  in `~/.local/state/nixos-updater/`, and Cancel signals the runner.
- **When the window is closed, the runner brings the next step to you.** Build finished or update found: it opens
  the window on the Rebuild & Switch / Switch dialog. Switch finished: a notification only (with a restart note if
  the kernel changed). Failure: a notification; clicking it opens the window. If the window is open, it shows the
  dialog itself.
- Needs `notify-send` (libnotify >= 0.8 for clickable notifications); the package puts it on PATH.
- Needs libadwaita >= 1.5 (AlertDialog, AboutDialog) and GTK >= 4.12.

## Safety notes
- **Cancel** is hidden while switching: killing `switch-to-configuration` half-way can leave
  the system half-activated. (Dismissing the polkit dialog cancels cleanly: the build stays waiting.) A step that already succeeded is never reported as cancelled.
- The fingerprint of the flake directory is taken *before* the build and compared after it; a build during which
  files changed is rejected. It covers files and symlinks (not `.git`, `result*`, editor swap files). The store path
  `./result` pointed at is recorded with it, and Switch refuses if `./result` has been repointed since.
- The window and runner start in their own systemd scope (when available), so a switch that restarts this app's
  unit can't kill them.
- The background run does nothing until an Update command is set, and a run that finds the window busy doesn't use
  up its period.
- Progress: `[n/m built]` (nom) or plain Nix's "these N derivations will be built" + "building '…'" lines.
- A build is "ready to switch" only while the whole flake directory (not just `flake.lock`) is unchanged since the
  build. Edit anything afterwards and Switch refuses until you rebuild.
- Config is saved atomically, writing only the settings that process changed, so the window and the background
  check don't overwrite each other.
- The "updated inputs" baseline (`snapshots/`, refreshed on every switch) and the Roll Back copy (`backups/`, saved before each update that changes flake.lock, kept across switches) are per flake directory, in the state dir.
- **Trust model.** The helper checks that what it activates is a real, root-owned `nixos-system` in the Nix store;
  the gate is polkit authentication, the same as `sudo nixos-rebuild`. "Switch exactly what you reviewed" (the
  fingerprint, `pending.json`, `./result`) is bookkeeping in files you own: it protects against mistakes and
  stale builds, not against code already running as your user. The "Generation N → M" text comes from the same files.
- **polkit defaults** are `auth_admin_keep` for all three contexts on purpose: the window runs in a systemd
  scope, which polkit may not count as part of your login session, and `no` there would deny the switch. An
  administrator's authentication is always required.
- **Boot files:** "Restart" is shown when the kernel, initrd or kernel modules of the running system differ from
  the booted one. "Generation N" for a new build is the highest existing generation + 1.
- A switch that activates but reports failed units (exit status 4) counts as done, with a note in the log.
- The log keeps the last 5000 lines in the window; `run.log` in the state directory has all of it.
- The background service runs at idle CPU/IO priority and only on AC power; its PATH includes your user profile.
- The app id `dev.local.NixosUpdater` is a placeholder (not a domain you own); change it in the desktop file,
  policy, icon names and `window.py` together if you publish this.
- A check you run by hand *before* today's check time doesn't use up today's scheduled check; one after it does.
