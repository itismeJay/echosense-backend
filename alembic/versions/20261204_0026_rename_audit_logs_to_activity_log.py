"""Rename the audit log table and columns to plain names.

Revision ID: 20261204_0026
Revises: 20261202_0025

Pure rename: audit_logs -> activity_log, columns get names a non-programmer can read
(actor_email -> done_by_email, action -> action_done, ...). Rows, the primary key, the
sequence, indexes, constraints and grants are kept (ALTER ... RENAME keeps object
identity, so privileges carry over). The append-only protection function and its two
triggers are recreated under the new names; the function body refers to the renamed
done_by_user_id column. Downgrade restores every old name.
"""

from alembic import op


revision = "20261204_0026"
down_revision = "20261202_0025"
branch_labels = None
depends_on = None

OLD_TABLE = "audit_logs"
NEW_TABLE = "activity_log"

# old column -> new column
COLUMNS = {
    "occurred_at": "done_at",
    "actor_user_id": "done_by_user_id",
    "actor_email": "done_by_email",
    "actor_role": "done_by_role",
    "action": "action_done",
    "resource": "affected_item_type",
    "resource_id": "affected_item_id",
    "target": "affected_item_name",
    "status": "result",
    "description": "details",
    "user_agent": "browser_or_app",
    "metadata": "extra_details",
    "created_at": "saved_at",
}

# old index -> new index (IF EXISTS: older databases may lack some of them)
INDEXES = {
    "audit_logs_pkey": "activity_log_pkey",
    "ix_audit_logs_log_id": "ix_activity_log_log_id",
    "ix_audit_logs_occurred_at": "ix_activity_log_done_at",
    "ix_audit_logs_actor_user_id": "ix_activity_log_done_by_user_id",
    "ix_audit_logs_actor_email": "ix_activity_log_done_by_email",
    "ix_audit_logs_action": "ix_activity_log_action_done",
    "ix_audit_logs_resource": "ix_activity_log_affected_item_type",
    "ix_audit_logs_status": "ix_activity_log_result",
    "ix_audit_logs_school_id": "ix_activity_log_school_id",
}

# old constraint -> new constraint (non-index constraints)
CONSTRAINTS = {
    "ck_audit_logs_status": "ck_activity_log_result",
    "fk_audit_logs_actor_user_id_users": "fk_activity_log_done_by_user_id_users",
    "fk_audit_logs_school_id_schools": "fk_activity_log_school_id_schools",
}

OLD_SEQUENCE = "audit_logs_log_id_seq"
NEW_SEQUENCE = "activity_log_log_id_seq"

OLD_FUNCTION = "echosense_protect_audit_logs"
NEW_FUNCTION = "echosense_protect_activity_log"
OLD_MUTATION_TRIGGER = "trg_audit_logs_prevent_mutation"
NEW_MUTATION_TRIGGER = "trg_activity_log_prevent_mutation"
OLD_TRUNCATE_TRIGGER = "trg_audit_logs_prevent_truncate"
NEW_TRUNCATE_TRIGGER = "trg_activity_log_prevent_truncate"


def _protection_function(name: str, user_column: str) -> str:
    # Same logic as 20260727_0003: rows are immutable, except the ON DELETE SET NULL
    # cascade from users may clear the user id and nothing else.
    return f"""
        CREATE FUNCTION {name}()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'UPDATE'
               AND pg_trigger_depth() > 1
               AND OLD.{user_column} IS NOT NULL
               AND NEW.{user_column} IS NULL
               AND (to_jsonb(NEW) - '{user_column}')
                   IS NOT DISTINCT FROM (to_jsonb(OLD) - '{user_column}')
            THEN
                RETURN NEW;
            END IF;

            RAISE EXCEPTION 'audit logs are append-only'
                USING ERRCODE = '55000';
        END;
        $$
        """


def _install_protection(table: str, function: str, mutation: str, truncate: str) -> None:
    op.execute(
        f"CREATE TRIGGER {mutation} BEFORE UPDATE OR DELETE ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {function}()"
    )
    op.execute(
        f"CREATE TRIGGER {truncate} BEFORE TRUNCATE ON {table} "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {function}()"
    )


def _drop_protection(table: str, function: str, mutation: str, truncate: str) -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {truncate} ON {table}")
    op.execute(f"DROP TRIGGER IF EXISTS {mutation} ON {table}")
    op.execute(f"DROP FUNCTION IF EXISTS {function}()")


def _rename_constraint(table: str, old: str, new: str) -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{old}' AND conrelid = '{table}'::regclass
                  AND contype NOT IN ('p', 'u')
            ) THEN
                ALTER TABLE {table} RENAME CONSTRAINT {old} TO {new};
            END IF;
        END
        $$
        """
    )


def _rename(
    old_table: str,
    new_table: str,
    columns: dict[str, str],
    indexes: dict[str, str],
    constraints: dict[str, str],
    old_sequence: str,
    new_sequence: str,
) -> None:
    op.execute(f"ALTER TABLE {old_table} RENAME TO {new_table}")
    for old, new in columns.items():
        op.execute(f'ALTER TABLE {new_table} RENAME COLUMN "{old}" TO "{new}"')
    for old, new in indexes.items():
        op.execute(f"ALTER INDEX IF EXISTS {old} RENAME TO {new}")
    for old, new in constraints.items():
        _rename_constraint(new_table, old, new)
    op.execute(f"ALTER SEQUENCE IF EXISTS {old_sequence} RENAME TO {new_sequence}")


def upgrade() -> None:
    _drop_protection(OLD_TABLE, OLD_FUNCTION, OLD_MUTATION_TRIGGER, OLD_TRUNCATE_TRIGGER)
    _rename(OLD_TABLE, NEW_TABLE, COLUMNS, INDEXES, CONSTRAINTS, OLD_SEQUENCE, NEW_SEQUENCE)
    op.execute(_protection_function(NEW_FUNCTION, "done_by_user_id"))
    _install_protection(NEW_TABLE, NEW_FUNCTION, NEW_MUTATION_TRIGGER, NEW_TRUNCATE_TRIGGER)


def downgrade() -> None:
    _drop_protection(NEW_TABLE, NEW_FUNCTION, NEW_MUTATION_TRIGGER, NEW_TRUNCATE_TRIGGER)
    _rename(
        NEW_TABLE,
        OLD_TABLE,
        {new: old for old, new in COLUMNS.items()},
        {new: old for old, new in INDEXES.items()},
        {new: old for old, new in CONSTRAINTS.items()},
        NEW_SEQUENCE,
        OLD_SEQUENCE,
    )
    op.execute(_protection_function(OLD_FUNCTION, "actor_user_id"))
    _install_protection(OLD_TABLE, OLD_FUNCTION, OLD_MUTATION_TRIGGER, OLD_TRUNCATE_TRIGGER)
