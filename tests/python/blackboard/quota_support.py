"""Private tests that need model services without running a catalog reading."""
from hey_my_buddy.blackboard.catalog.catalog_store import default_concurrency_group
from hey_my_buddy.blackboard.store.db import local_node_id


def seed_model_service(db, harness, provider, model, *, node_id=None, limit=None):
    if node_id is None:
        node_id = local_node_id(db)
    now = '2026-01-01T00:00:00.000Z'
    group_id = default_concurrency_group(db, node_id, harness, provider, model, now)
    db.execute(
        'INSERT INTO model_services(node_id,harness,provider,model,concurrency_group_id) VALUES(?,?,?,?,?)'
        ' ON CONFLICT(node_id,harness,provider,model) DO NOTHING',
        (node_id, harness, provider, model, group_id),
    )
    if limit is not None:
        db.execute(
            'UPDATE concurrency_groups SET concurrency_limit=? WHERE group_id=('
            ' SELECT concurrency_group_id FROM model_services WHERE (node_id,harness,provider,model)=(?,?,?,?))',
            (limit, node_id, harness, provider, model),
        )
    return db.execute(
        'SELECT concurrency_group_id FROM model_services WHERE (node_id,harness,provider,model)=(?,?,?,?)',
        (node_id, harness, provider, model),
    ).fetchone()[0]


def provider_state(db, harness, provider):
    from hey_my_buddy.blackboard.routing.cooling import providers

    return next((row for row in providers(db, harness) if row['provider'] == provider), None)
