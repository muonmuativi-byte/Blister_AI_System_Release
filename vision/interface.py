from abc import ABC, abstractmethod
from core.models import Inspection

class VisionInterface(ABC):
    @abstractmethod
    def inspect(self, product_id: str) -> Inspection:
        """Preserve the supplied ID; return normalized result/source/time, never write the database."""
        raise NotImplementedError
