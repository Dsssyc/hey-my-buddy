"""Private daemon with scheduler work disabled for a manually admitted input fixture."""
from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler
from hey_my_buddy.cli.daemon import main


def no_scheduling(_self):
    pass


ExecutionScheduler._admit_available = no_scheduling
ExecutionScheduler._reconcile = no_scheduling


if __name__ == "__main__":
    raise SystemExit(main())
