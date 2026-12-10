from backend.database import get_connection



def save_vision_result(data):

    required = ("product_id", "result", "defect_type", "confidence", "camera_id",
                "inspection_time", "image_path", "model_version")
    if any(key not in data for key in required):
        raise ValueError("Incomplete vision result")
    product_id = data["product_id"]
    if not isinstance(product_id, str) or not product_id.strip() or len(product_id) > 50:
        raise ValueError("Invalid product_id")
    if data["result"] not in ("OK", "NG"):
        raise ValueError("Invalid inspection result")

    conn = get_connection()

    cursor = conn.cursor()


    cursor.execute(
        """
        INSERT INTO vision_result
        (
            timestamp,
            product_id,
            result,
            defect_type,
            confidence,
            camera_id,
            inspection_time,
            image_path,
            model_version
        )

        VALUES
        (
            NOW(),
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s,
            %s
        )

        """,

        (
            data["product_id"],
            data["result"],
            data["defect_type"],
            data["confidence"],
            data["camera_id"],
            data["inspection_time"],
            data["image_path"],
            data["model_version"]
        )

    )


    conn.commit()


    cursor.close()

    conn.close()


    print("Vision result saved!")
