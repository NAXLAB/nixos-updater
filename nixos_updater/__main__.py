import argparse
import os
import sys
import time

from .config import Config
from .engine import JOBS


def main():
    p = argparse.ArgumentParser(prog="nixos-updater", description="flake update → build → switch, with a GUI")
    p.add_argument("--check", action="store_true", help="open the window and check for updates immediately")
    p.add_argument("--scheduled", action="store_true",
                   help="unattended: if a check is due, run it and send a notification, never opening the window "
                        "(used by the systemd timer)")
    p.add_argument("--prompt", action="store_true",
                   help="open the window on the pending confirm-switch / confirm-build dialog "
                        "(used when a notification is clicked)")
    p.add_argument("--run", metavar="JOB", choices=JOBS, help=argparse.SUPPRESS)   # internal: the detached job runner
    p.add_argument("--job-id", help=argparse.SUPPRESS)
    p.add_argument("--notify-wait", action="store_true", help=argparse.SUPPRESS)   # internal: the notification waiter
    p.add_argument("--title", help=argparse.SUPPRESS)
    p.add_argument("--body", help=argparse.SUPPRESS)
    args = p.parse_args()

    if args.notify_wait:
        from .background import wait_for_click   # no GTK needed
        return wait_for_click(args.title or "NixOS Updater", args.body or "")
    cfg = Config.load()
    if args.run:
        from .runner import main as run_job   # no GTK needed
        return run_job(cfg, args.run, args.job_id or "manual")
    if args.scheduled:
        if not cfg.check_due() or not cfg.command("update").strip():   # nothing due, or nothing set up yet: stay quiet
            return 0
        from .runner import main as run_job   # no GTK needed
        return run_job(cfg, "check", f"scheduled-{time.time()}", scheduled=True)
    # Avoids "Gdk-WARNING: vkAcquireNextImageKHR(): ... VK_SUBOPTIMAL_KHR" from GTK's Vulkan renderer.
    # Harmless either way; override with GSK_RENDERER=vulkan if you want it back.
    os.environ.setdefault("GSK_RENDERER", "ngl")
    from .window import App  # imported late so --scheduled's early exit doesn't need GTK
    flags = [f for f, on in (("--check", args.check), ("--prompt", args.prompt)) if on]
    return App(cfg).run([sys.argv[0], *flags])


if __name__ == "__main__":
    sys.exit(main())
