"""Checkout classes shared by the blackboard and execution processes."""

LOCAL_CHECKOUTS = ("existing", "worktree", "none")
REMOTE_CHECKOUTS = ("worktree", "scratch", "macro")
GIT_CHECKOUTS = ("existing", "worktree")
REMOTE_MANAGED_CHECKOUTS = ("scratch", "macro")
NON_CHECKOUTS = ("none", *REMOTE_MANAGED_CHECKOUTS)


def uses_git_checkout(checkout: str) -> bool:
    return checkout in GIT_CHECKOUTS


def uses_remote_managed_directory(checkout: str | None) -> bool:
    return checkout in REMOTE_MANAGED_CHECKOUTS


def is_non_checkout(checkout: str) -> bool:
    return checkout in NON_CHECKOUTS
