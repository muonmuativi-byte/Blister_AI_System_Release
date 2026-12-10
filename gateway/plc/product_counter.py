class ProductCounter:


    def __init__(self):

        self.count = 0



    def next_product_id(self):

        self.count += 1

        return f"BL{self.count:06d}"