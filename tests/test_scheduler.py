import datetime
from app.models import Schedule, Server

def test_create_schedule_and_default_destination(session):
    # Setup: Create a server first because of foreign key relationship
    server = Server(
        name="Test Server",
        db_type="postgres",
        host="localhost",
        port=5432,
        username="postgres",
        environment="DEV"
    )
    server.set_password("test-password")
    session.add(server)
    session.commit()

    # Create schedule without destination_path to verify default value
    schedule = Schedule(
        name="Nightly Backup",
        server_id=server.id,
        database_names="projeto",
        frequency="daily",
        execute_time=datetime.time(2, 0)
    )
    session.add(schedule)
    session.commit()

    assert schedule.id is not None
    assert schedule.destination_path == 'schedules'
    assert schedule.retention_days == 30 # check default retention if applicable
