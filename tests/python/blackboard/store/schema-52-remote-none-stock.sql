-- Derived on the private schema-52 upgrade of floor board.sql (833bc0b2f8e08ed4543f60cc5678c3e4075a7522b9d4184649e4a8c43913cfab).
-- Copy a floor-written cancelled task's adapter, brief and time. Give its
-- derived row the remote none folder, project binding and frozen v5 context
-- that schema 52 accepted. The path belongs to a synthetic Windows node.
INSERT INTO execution_nodes(node_id,node_name,platform,arch,created_at,updated_at)
VALUES('00000000-0000-4000-8000-000000000053','Historical fixture','win32','AMD64','2026-01-01T00:00:00.000Z','2026-01-01T00:00:00.000Z');
INSERT INTO projects(project_id,kind,path)
VALUES('fixture-retired-remote-project','folder','Z:/retired-remote-fixture');
INSERT INTO tasks(task_id,request_id,spec_json,input_fingerprint,fingerprint_version,adapter,cwd,state,
                  revision,selected_attempt_id,created_at,updated_at)
SELECT 'fixture-retired-remote-run','fixture-retired-remote-request',
       json_set(spec_json,'$.cwd','Z:/retired-remote-fixture'),input_fingerprint,fingerprint_version,
       adapter,'Z:/retired-remote-fixture','cancelled',revision,'fixture-retired-remote-attempt',created_at,updated_at
FROM tasks WHERE state='cancelled' AND adapter!='decision' ORDER BY rowid LIMIT 1;
INSERT INTO workflow_runs(target_node_id,run_id,standalone_project_id,project_kind,checkout,title,
                          execution_workspace_json,state,current_turn_id,current_attempt_id,created_at,updated_at)
SELECT '00000000-0000-4000-8000-000000000053',task_id,'fixture-retired-remote-project','folder','none',
       'Historical remote folder',
       json_object('kind','none','cwd',cwd,'projectId','fixture-retired-remote-project',
                   'access','read','integrator',json_object('role','host')),
       'cancelled','fixture-retired-remote-turn','fixture-retired-remote-attempt',created_at,updated_at
FROM tasks WHERE task_id='fixture-retired-remote-run';
INSERT INTO workflow_scope_versions(run_id,scope_version,actor_role,write_scope_json,stopped_evidence_json,created_at)
SELECT task_id,1,'host','[]',json_object('kind','initial'),created_at
FROM tasks WHERE task_id='fixture-retired-remote-run';
INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,adapter,
                     result_json,result_form,shutdown_confirmed,created_at,updated_at)
SELECT '00000000-0000-4000-8000-000000000053',selected_attempt_id,task_id,1,'fixture','finished',adapter,
       json_object('status','failed','terminationReason','harness-error','error',cwd,'result',json_object('diagnostic',cwd)),
       'archived-report-v1',1,created_at,updated_at
FROM tasks WHERE task_id='fixture-retired-remote-run';
INSERT INTO workflow_turns(turn_id,run_id,attempt_id,generation,turn_index,resume_mode,input_json,access,
                           expected_seconds,state,created_at,updated_at)
SELECT 'fixture-retired-remote-turn',task_id,selected_attempt_id,1,1,'initial',
       json_object('version',5,'taskId',task_id,'attemptId',selected_attempt_id,'generation',1,
                   'turnId','fixture-retired-remote-turn','resumeMode','initial','previousSessionId',NULL,
                   'context',json_object('buddy',NULL),
                   'executionWorkspace',json_object('kind','none','path',cwd,'projectId','fixture-retired-remote-project',
                                                    'projectKind','folder','access','read','integrator',json_object('role','host'))),
       'read',json_extract(spec_json,'$.expectedSeconds'),'failed',created_at,updated_at
FROM tasks WHERE task_id='fixture-retired-remote-run';
INSERT INTO events(kind,task_id,attempt_id,payload_json,created_at)
SELECT 'task.submitted',task_id,selected_attempt_id,json_object('cwd',cwd),created_at
FROM tasks WHERE task_id='fixture-retired-remote-run';
