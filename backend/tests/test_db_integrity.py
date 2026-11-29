"""Tests for guarantees that belong to the application's own engine.

Every other test in this suite runs against an engine a fixture built. That is
usually right, but it is also how a missing SQLite pragma went unnoticed: the
fixture enabled foreign key enforcement and the application did not, so the
cascade test passed while deleting an endpoint in the running application left
its entire history behind as orphaned rows.

So these tests do two things differently. They assert the pragma on
`app.db.engine`, the engine the application actually runs on, and where they
need a throwaway database they configure it by calling the application's own
`configure_sqlite` rather than registering an equivalent listener themselves.
A test that set up its own pragma would keep passing even if the application
stopped setting one, which is the mistake being guarded against.
"""

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.db import Base, configure_sqlite, engine, foreign_keys_enforced
from app.models import Endpoint, HealthStatus, MonitoringResult


def build_file_database(path):
    """A file-backed database configured the way the application configures its own."""
    file_engine = configure_sqlite(
        create_engine(
            f"sqlite:///{path}",
            connect_args={"check_same_thread": False},
        )
    )
    Base.metadata.create_all(file_engine)
    return sessionmaker(bind=file_engine, autoflush=False, expire_on_commit=False)


def test_application_engine_enforces_foreign_keys():
    """The pragma must hold on the engine the application uses.

    SQLite disables foreign keys by default and the setting is per connection,
    so this has to be true of a connection the application's own engine hands
    out, not one a test configured.
    """
    with engine.connect() as connection:
        assert foreign_keys_enforced(connection) is True


def test_every_pooled_connection_gets_the_pragma():
    """A connection taken later must be configured too.

    The pragma is applied by a connect listener. Setting it once at startup
    would leave every subsequent connection in the pool unprotected, and the
    scheduler opens connections throughout the application's life.
    """
    for _ in range(3):
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1


def test_cascade_clause_is_declared_on_the_results_table():
    """The schema must carry ON DELETE CASCADE for the pragma to act on.

    The pragma only makes the database honour constraints that exist, and the
    constraint only takes effect when the pragma is on. Each half is useless
    alone, so both are asserted.
    """
    foreign_keys = list(MonitoringResult.__table__.foreign_keys)
    assert len(foreign_keys) == 1
    assert foreign_keys[0].ondelete == "CASCADE"


def test_deleting_an_endpoint_cascades_to_its_results(tmp_path):
    """The end-to-end guarantee, on a database configured by application code."""
    factory = build_file_database(tmp_path / "cascade.db")

    with factory() as session:
        endpoint = Endpoint(name="Example", url="https://api.example.com")
        session.add(endpoint)
        session.commit()

        session.add(
            MonitoringResult(
                endpoint_id=endpoint.id,
                status_code=200,
                response_time_ms=100.0,
                result=HealthStatus.OPERATIONAL,
            )
        )
        session.commit()
        assert session.query(MonitoringResult).count() == 1

        session.delete(session.get(Endpoint, endpoint.id))
        session.commit()

        assert session.query(MonitoringResult).count() == 0


def test_no_orphaned_results_remain_after_deletions(tmp_path):
    """State the invariant as the query that found the defect.

    The bug was discovered by joining results to endpoints in the live
    database and counting rows whose parent was missing. That query is the
    clearest statement of what must never be true, so it is kept as a test
    rather than paraphrased into an ORM assertion.
    """
    factory = build_file_database(tmp_path / "orphans.db")

    with factory() as session:
        for index in range(3):
            endpoint = Endpoint(name=f"E{index}", url=f"https://e{index}.example")
            session.add(endpoint)
            session.commit()
            session.add(
                MonitoringResult(
                    endpoint_id=endpoint.id,
                    status_code=200,
                    response_time_ms=100.0,
                    result=HealthStatus.OPERATIONAL,
                )
            )
            session.commit()

        assert session.query(MonitoringResult).count() == 3

        for endpoint in session.query(Endpoint).all():
            session.delete(endpoint)
        session.commit()

        orphans = session.execute(
            text(
                """
                SELECT COUNT(*) FROM monitoring_results r
                LEFT JOIN endpoints e ON e.id = r.endpoint_id
                WHERE e.id IS NULL
                """
            )
        ).scalar()

        assert orphans == 0
