import pytest
from alembic import command

pytestmark = pytest.mark.postgres


def test_migrations_match_models(engine, alembic_config):
    # Fails if a model change is missing its migration.
    command.check(alembic_config)


def test_migrations_downgrade_and_reapply(engine, alembic_config):
    try:
        command.downgrade(alembic_config, "base")
    finally:
        command.upgrade(alembic_config, "head")
