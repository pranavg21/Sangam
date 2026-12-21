"""Fail closed on missing scope. Composite keys pin every local relationship to its site."""

from django.db import migrations

TABLES = (
    "payer",
    "run",
    "claim",
    "line",
    "credit",
    "allocation",
    "coverage",
    "rule",
    "issue",
    "approval",
    "close",
    "audit",
    "receipt",
)


def protect(apps, schema_editor):
    for name in TABLES:
        model = apps.get_model("desk", name)
        table = model._meta.db_table
        schema_editor.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        schema_editor.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        scope = "site_id = nullif(current_setting('sangam.site',true),'')::uuid"
        schema_editor.execute(
            f"CREATE POLICY scope_per_site ON {table} USING ({scope}) WITH CHECK ({scope})"
        )
        for field in model._meta.fields:
            if field.is_relation and field.name != "site":
                related = field.remote_field.model
                if related._meta.model_name not in (*TABLES, "membership"):
                    raise RuntimeError("Unexpected business relationship")
                schema_editor.execute(f"""
                    ALTER TABLE {table} ADD CONSTRAINT {table}_{field.name}_scope_fk
                    FOREIGN KEY (site_id, {field.column})
                    REFERENCES {related._meta.db_table} (site_id,id)
                    DEFERRABLE INITIALLY IMMEDIATE
                """)
    # Bind the business key as well as the site. Updating a target cannot change its payer.
    for table in ("desk_run", "desk_claim", "desk_credit", "desk_rule"):
        schema_editor.execute(f"""
            CREATE FUNCTION {table}_keep_payer() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
              IF NEW.payer_id <> OLD.payer_id OR NEW.site_id <> OLD.site_id THEN
                RAISE EXCEPTION 'Cannot change financial scope' USING ERRCODE='23514';
              END IF;
              RETURN NEW;
            END $$;
            CREATE TRIGGER keep_scope BEFORE UPDATE ON {table} FOR EACH ROW
            EXECUTE FUNCTION {table}_keep_payer();
        """)
    schema_editor.execute("""
      CREATE FUNCTION sangam_check_line() RETURNS trigger LANGUAGE plpgsql AS $$
      DECLARE payer uuid;
      BEGIN
        SELECT payer_id INTO STRICT payer FROM desk_run WHERE id=NEW.run_id AND site_id=NEW.site_id;
        IF NOT EXISTS(SELECT 1 FROM desk_claim WHERE id=NEW.claim_id AND payer_id=payer)
          OR (NEW.prior_id IS NOT NULL AND NOT EXISTS(
             SELECT 1 FROM desk_line l JOIN desk_run r ON l.run_id=r.id
             WHERE l.id=NEW.prior_id AND r.payer_id=payer AND r.status <> 'void'))
        THEN RAISE EXCEPTION 'Different payer' USING ERRCODE='23514'; END IF;
        RETURN NEW;
      END $$;
      CREATE TRIGGER line_identity BEFORE INSERT ON desk_line
        FOR EACH ROW EXECUTE FUNCTION sangam_check_line();

      CREATE FUNCTION sangam_check_allocation() RETURNS trigger LANGUAGE plpgsql AS $$
      DECLARE bank record; item record;
              cash_after numeric; line_after numeric;
      BEGIN
        SELECT * INTO STRICT bank FROM desk_credit
          WHERE id=NEW.credit_id AND site_id=NEW.site_id FOR UPDATE;
        SELECT * INTO STRICT item FROM desk_line
          WHERE id=NEW.line_id AND site_id=NEW.site_id;
        PERFORM 1 FROM desk_run WHERE id=item.run_id FOR UPDATE;
        IF bank.voided OR NOT EXISTS (
              SELECT 1 FROM desk_run WHERE id=item.run_id AND payer_id=bank.payer_id AND status <> 'void')
        THEN RAISE EXCEPTION 'Invalid match scope' USING ERRCODE='23514'; END IF;
        IF NEW.reverses_id IS NOT NULL THEN
          IF NOT EXISTS(SELECT 1 FROM desk_allocation WHERE id=NEW.reverses_id
              AND line_id=NEW.line_id AND credit_id=NEW.credit_id AND amount=-NEW.amount AND reverses_id IS NULL)
          THEN RAISE EXCEPTION 'Invalid reversal' USING ERRCODE='23514'; END IF;
        ELSIF sign(NEW.amount) <> sign(bank.amount) OR sign(NEW.amount) <> sign(item.net)
          THEN RAISE EXCEPTION 'Invalid direction' USING ERRCODE='23514';
        END IF;
        SELECT coalesce(sum(amount),0) + NEW.amount INTO cash_after FROM desk_allocation WHERE credit_id=bank.id;
        SELECT coalesce(sum(amount),0) + NEW.amount INTO line_after FROM desk_allocation WHERE line_id=item.id;
        IF cash_after NOT BETWEEN least(0,bank.amount) AND greatest(0,bank.amount)
          OR line_after NOT BETWEEN least(0,item.net) AND greatest(0,item.net)
          THEN RAISE EXCEPTION 'Allocation exceeds balance' USING ERRCODE='23514';
        END IF;
        RETURN NEW;
      END $$;
      CREATE TRIGGER enforce_allocations BEFORE INSERT ON desk_allocation
        FOR EACH ROW EXECUTE FUNCTION sangam_check_allocation();
    """)


class Migration(migrations.Migration):
    dependencies = [("desk", "0001_initial")]
    operations = [migrations.RunPython(protect)]
