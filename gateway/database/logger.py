from gateway.database.connection import get_connection


def save_machine_data(data):

    conn = get_connection()

    cursor = conn.cursor()


    cursor.execute(
        """
        INSERT INTO machine_data
        (
        timestamp,
        product_id,
        position_x,
        speed,
        counter,
        alarm
        )

        VALUES
        (
        NOW(),
        %s,
        %s,
        %s,
        %s,
        %s
        )
        """,

        (
        data["product_id"],
        data["position_x"],
        data["speed"],
        data["counter"],
        data["alarm"]
        )

    )


    conn.commit()

    cursor.close()

    conn.close()


    print("PostgreSQL saved!")