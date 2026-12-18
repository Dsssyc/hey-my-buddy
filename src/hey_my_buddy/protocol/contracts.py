"""Named C-Two contracts for the hey-my-buddy blackboard.

Every operation is a named method with a validated request schema — there is no
public ``dispatch(method, JSON)`` facade and no Python-to-Node engine relay. Complex
payloads travel as bounded JSON strings over C-Two. This DTO is a
**same-user Python API only**: it is not claimed to be cross-language portable,
no FastDB DTO is used here, and a non-Python client must define its own contract.


``BuddyControl`` owns mutations, reads and the ``board_changed`` change-signal
topic. Blocking waits run on the client over one multiplexed ``BuddyControl``
connection, so waiting clients occupy no server callback threads.
"""
import c_two as cc

# Patch releases share the software's major/minor contract (major.minor.0).
CONTRACT_VERSION = "0.84.0"
CONTROL_NAME = "hey-my-buddy-control"


@cc.crm(namespace="hey.my.buddy", version=CONTRACT_VERSION)
class BuddyControl:
    """Authoritative board operations. Each returns a bounded JSON response string."""

    # -- service ------------------------------------------------------------
    def ping(self, request_json: str) -> str:
        ...

    def health(self, request_json: str) -> str:
        ...

    def capabilities(self, request_json: str) -> str:
        ...

    def accounts(self, request_json: str) -> str:
        ...


    def harness_set(self, request_json: str) -> str:
        ...

    def harness_prepare(self, request_json: str) -> str:
        ...

    def cooling_clear(self, request_json: str) -> str:
        ...

    def concurrency_group_create(self, request_json: str) -> str:
        ...

    def concurrency_group_update(self, request_json: str) -> str:
        ...

    def concurrency_group_assign(self, request_json: str) -> str:
        ...

    def concurrency_group_delete(self, request_json: str) -> str:
        ...

    def cooling_group_create(self, request_json: str) -> str:
        ...

    def cooling_group_update(self, request_json: str) -> str:
        ...

    def cooling_group_assign(self, request_json: str) -> str:
        ...

    def cooling_group_delete(self, request_json: str) -> str:
        ...

    def node_network(self, request_json: str) -> str:
        ...

    def node_pair(self, request_json: str) -> str:
        ...

    def node_revoke(self, request_json: str) -> str:
        ...

    def node_list(self, request_json: str) -> str:
        ...

    def node_rename(self, request_json: str) -> str:
        ...

    def node_account_scope(self, request_json: str) -> str:
        ...

    def mesh_configure(self, request_json: str) -> str:
        ...

    def mesh_link(self, request_json: str) -> str:
        ...

    def mesh_join(self, request_json: str) -> str:
        ...

    def mesh_invite(self, request_json: str) -> str:
        ...

    def mesh_pair(self, request_json: str) -> str:
        ...

    def mesh_complete(self, request_json: str) -> str:
        ...

    def mesh_requests(self, request_json: str) -> str:
        ...

    def mesh_approve(self, request_json: str) -> str:
        ...

    def mesh_reject(self, request_json: str) -> str:
        ...

    def mesh_discover(self, request_json: str) -> str:
        ...

    def inbound_list(self, request_json: str) -> str:
        ...

    def inbound_stop(self, request_json: str) -> str:
        ...

    def inbound_revoke(self, request_json: str) -> str:
        ...

    def service_control(self, request_json: str) -> str:
        ...

    def console(self, request_json: str) -> str:
        ...


    def reminder_settings_set(self, request_json: str) -> str:
        ...

    def maintenance_start(self, request_json: str) -> str:
        ...

    def profile_start(self, request_json: str) -> str:
        ...

    def maintenance_pending(self, request_json: str) -> str:
        ...

    def domain_rename(self, request_json: str) -> str:
        ...

    def domain_merge(self, request_json: str) -> str:
        ...

    def storage_plan(self, request_json: str) -> str:
        ...

    def storage_apply(self, request_json: str) -> str:
        ...

    def project_relocate(self, request_json: str) -> str:
        ...

    def worker_sessions(self, request_json: str) -> str:
        ...

    def runtime_info(self, request_json: str) -> str:
        ...

    # -- tasks --------------------------------------------------------------
    def task_get(self, request_json: str) -> str:
        ...

    def task_list(self, request_json: str) -> str:
        ...

    def task_result(self, request_json: str) -> str:
        ...

    def task_cancel(self, request_json: str) -> str:
        ...

    def task_observe(self, request_json: str) -> str:
        ...




    # -- executions ---------------------------------------------------------
    def execution_profile(self, request_json: str) -> str:
        ...

    def execution_maintenance(self, request_json: str) -> str:
        ...

    # -- messages and artifacts --------------------------------------------
    def message_get(self, request_json: str) -> str:
        ...

    def message_list(self, request_json: str) -> str:
        ...

    def inquiry_observe(self, request_json: str) -> str:
        ...

    def artifact_list(self, request_json: str) -> str:
        ...

    # -- events -------------------------------------------------------------
    def events_read(self, request_json: str) -> str:
        ...

    # -- user policy --------------------------------------------------------
    def user_policy_publish(self, request_json: str) -> str:
        """Publish authenticated user field patches."""
        raise NotImplementedError

    # -- bounded decisions --------------------------------------------------

    def selection_get(self, request_json: str) -> str:
        ...

    def selection_list(self, request_json: str) -> str:
        ...

    def model_catalog_refresh(self, request_json: str) -> str:
        ...

    def buddy_list(self, request_json: str) -> str:
        ...

    def buddy_remove(self, request_json: str) -> str:
        ...

    # -- micro-task workflow --------------------------------------------------
    def workflow_create(self, request_json: str) -> str:
        ...

    def workflow_amend(self, request_json: str) -> str:
        ...

    def workflow_submit(self, request_json: str) -> str:
        ...

    def workflow_get(self, request_json: str) -> str:
        ...


    def workflow_continue(self, request_json: str) -> str:
        ...


    def workflow_cancel(self, request_json: str) -> str:
        ...

    def workflow_accept(self, request_json: str) -> str:
        ...

    def workflow_conclude(self, request_json: str) -> str:
        ...





    def workflow_suggest(self, request_json: str) -> str:
        ...

    # -- work macro tasks (reads and console-only lifecycle/deletion) -------------
    def macro_task_list(self, request_json: str) -> str:
        ...

    def macro_task_timeline(self, request_json: str) -> str:
        ...

    def macro_task_goal_history(self, request_json: str) -> str:
        ...

    def macro_task_pause(self, request_json: str) -> str:
        ...

    def macro_task_resume(self, request_json: str) -> str:
        ...

    def macro_task_end(self, request_json: str) -> str:
        ...

    def macro_task_deletion_preview(self, request_json: str) -> str:
        ...

    def macro_task_delete(self, request_json: str) -> str:
        ...

    # -- topics -------------------------------------------------------------
    @cc.topic
    def board_changed(self) -> int:
        ...


@cc.crm(namespace="hey.my.buddy", version=CONTRACT_VERSION)
class ExecutionLive:
    """One execution's authenticated control, inquiry and liveness surface."""

    def send(self, request_json: str) -> str:
        ...

    def observe(self, request_json: str) -> str:
        ...

    def capabilities(self, request_json: str) -> str:
        ...

    def close(self, request_json: str) -> str:
        ...

    def stop(self, request_json: str) -> str:
        ...
