-- Derived on the private schema-51 upgrade of floor board.sql (833bc0b2f8e08ed4543f60cc5678c3e4075a7522b9d4184649e4a8c43913cfab).
-- The floor already supplies an answered Worker request with a single-action
-- list and system boundaries. Derive an open request with a multi-action list
-- and a request with a string action from a floor-written Worker row.
UPDATE workflow_requests SET
    payload_json=json_set(payload_json,
        '$.neededWork[#]','Ask Host to select scope',
        '$.expectedArtifacts[#]','Review the fixture task'),
    state='open',decided_at=NULL,resolution_json=NULL,response_kind=NULL,response_id=NULL
WHERE request_id=(
    SELECT request_id FROM workflow_requests WHERE summary IS NOT NULL ORDER BY rowid LIMIT 1
);
INSERT INTO workflow_requests(request_id,run_id,summary,payload_json,state,created_at,updated_at)
SELECT 'fixture-schema-51-string-needed',run_id,summary,
       json_set(payload_json,'$.neededWork',json_extract(payload_json,'$.neededWork[0]'),
                '$.trigger',json('{"kind":"retained-fact"}')),
       'open',created_at,updated_at
FROM workflow_requests WHERE summary IS NOT NULL ORDER BY rowid LIMIT 1;
