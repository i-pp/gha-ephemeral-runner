"""One read-only queue poll producing local reservations, not launch authority."""

from github_queue import discover, snapshot


def poll_tick(admission, get, *, not_before, clock):
    """Project discovered runs and check missing reservations before one atomic update.

    get and clock are supplied by the caller. No authentication, write API,
    start loop, claim, or VM operation is performed here. A later claimant
    still needs a fresh exact run snapshot.
    """
    profile = admission.profile
    run_ids = discover(get, profile=profile, not_before=not_before, clock=clock)
    missing = admission.reserved_run_ids().difference(run_ids)
    snapshots = [snapshot(get, run_id, profile=profile, not_before=not_before, clock=clock)
                 for run_id in run_ids]
    for run_id in sorted(missing):
        try:
            terminal = snapshot(get, run_id, profile=profile, not_before=not_before,
                                clock=clock, terminal_only=True)
        except (ValueError, OSError):
            # A missing, unverifiable, or out-of-window run gives no release evidence.
            continue
        snapshots.append(terminal)
    return tuple(admission.accept_batch(snapshots, int(clock())))
