from vision.vision_simulator import generate_vision_result

from vision.vision_logger import save_vision_result



def inspect_product(product_id):


    result = generate_vision_result(product_id)




    save_vision_result(result)


    return result
