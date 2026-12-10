from datetime import datetime, timezone
from core.models import Inspection
from vision.interface import VisionInterface

CANONICAL_DEFECTS = ('MISSING', 'BROKEN', 'WRONG_MODEL')

class SimulatedVision(VisionInterface):
    def __init__(self, results=None):
        self.count = 0
        self.ng_count = 0
        self.results = tuple(results) if results is not None else None
        if self.results is not None and (not self.results or any(r not in ('OK','NG','ERROR','TIMEOUT') for r in self.results)):
            raise ValueError('Simulation results must be a nonempty normalized sequence')

    def inspect(self, product_id):
        self.count += 1
        status = 'TIMEOUT' if self.count % 11 == 0 else 'ERROR' if self.count % 13 == 0 else 'NG' if self.count % 4 == 0 else 'OK'
        if self.results is not None:
            status = self.results[(self.count - 1) % len(self.results)]
        defect_type = None
        if status == 'NG':
            defect_type = CANONICAL_DEFECTS[self.ng_count % len(CANONICAL_DEFECTS)]
            self.ng_count += 1
        # Synthetic values and no image file: these are NOT measured performance/confidence.
        return Inspection(product_id=product_id, timestamp=datetime.now(timezone.utc), source='SIMULATION', result=status,
                          defect_type=defect_type, confidence=None, inspection_time=None, sorted_to='UNKNOWN',
                          camera_id='SIMULATED_CAMERA', model_version='simulation-v2')


def simulate_sorting(inspection, sorted_to=None):
    """Create an explicit simulation-only sort acknowledgement, separate from Vision."""
    if inspection.source != 'SIMULATION':
        raise ValueError('Simulated sorting requires SIMULATION source')
    target = sorted_to if sorted_to is not None else (inspection.result if inspection.result in ('OK','NG') else 'UNKNOWN')
    return Inspection.model_validate({**inspection.model_dump(), 'sorted_to': target})
