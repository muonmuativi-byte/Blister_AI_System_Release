from gateway.database.connection import get_connection
from datetime import datetime



from core.alarms import check_alarm


def save_alarm(alarm):


    conn = get_connection()

    cursor = conn.cursor()



    cursor.execute(
        """
        INSERT INTO alarm_history
        (
        timestamp,
        alarm_code,
        description,
        severity
        )

        VALUES
        (
        %s,
        %s,
        %s,
        %s
        )

        """,

        (
        datetime.now(),
        alarm["alarm_code"],
        alarm["description"],
        alarm["severity"]
        )

    )



    conn.commit()


    cursor.close()

    conn.close()



    print("Alarm saved:", alarm)
