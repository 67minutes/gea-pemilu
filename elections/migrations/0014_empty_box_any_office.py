from django.db import migrations

# Dzaki withdrew from the BPH race, so either office may now offer the empty box as choice 2.

ANY_OFFICE = """
    CREATE OR REPLACE FUNCTION gea_empty_box_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      PERFORM id FROM elections_election WHERE id=1 FOR UPDATE;
      IF NEW.is_blank AND (NEW.number <> 2 OR NEW.nim <> '') THEN
        RAISE EXCEPTION 'Empty box is only allowed as choice 2, without a NIM';
      END IF;
      RETURN NEW;
    END $$;
    DROP TRIGGER gea_empty_box_office_guard ON elections_office;
"""

SENATOR_ONLY = """
    CREATE OR REPLACE FUNCTION gea_empty_box_guard() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      PERFORM id FROM elections_election WHERE id=1 FOR UPDATE;
      IF TG_TABLE_NAME = 'elections_candidate' THEN
        IF NEW.is_blank AND (NEW.number <> 2 OR NEW.nim <> '' OR NOT EXISTS (
            SELECT 1 FROM elections_office WHERE id=NEW.office_id AND slug='senator'
        )) THEN RAISE EXCEPTION 'Empty box is only allowed as senator choice 2, without a NIM'; END IF;
      ELSE
        IF NEW.slug <> 'senator' AND EXISTS (
            SELECT 1 FROM elections_candidate WHERE office_id=NEW.id AND is_blank
        ) THEN RAISE EXCEPTION 'Empty box is only allowed for senator'; END IF;
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER gea_empty_box_office_guard BEFORE UPDATE ON elections_office
      FOR EACH ROW EXECUTE FUNCTION gea_empty_box_guard();
"""


def forward(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(ANY_OFFICE, params=None)


def backward(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute(SENATOR_ONLY, params=None)


class Migration(migrations.Migration):
    dependencies = [("elections", "0013_optional_candidate_profiles")]
    operations = [migrations.RunPython(forward, backward)]
