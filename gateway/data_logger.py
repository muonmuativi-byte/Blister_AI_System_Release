import csv
import os
from datetime import datetime


FILE_NAME = "machine_data.csv"


def save_data(data):

    file_exists = os.path.isfile(FILE_NAME)

    with open(FILE_NAME, mode="a", newline="") as file:

        writer = csv.DictWriter(
            file,
            fieldnames=[
                "time",
                "position_x",
                "speed",
                "counter",
                "alarm"
            ]
        )


        if not file_exists:
            writer.writeheader()


        data["time"] = datetime.now().strftime(
            "%Y-%m-%d %H:%M:%S"
        )


        writer.writerow(data)