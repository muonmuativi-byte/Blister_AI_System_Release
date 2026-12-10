from uuid import uuid4


class ProductManager:


    def __init__(self):

        self.counter = 0



    def generate_product_id(self):

        self.counter += 1

        # Fits the existing VARCHAR(50); does not restart IDs with each process.
        return f"BL{uuid4().hex}"



product_manager = ProductManager()
