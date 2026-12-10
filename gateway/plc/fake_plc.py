"""Repeatable machine scenarios; product events are explicit, not every poll."""
from datetime import datetime, timezone
from gateway.plc.interface import AdapterHealth, MachineSnapshot, PLCInterface, ProductEvent


class FakePLC(PLCInterface):
    def __init__(self):
        self.tick = 0
        self.counter = 0
        self._pending_product_event: ProductEvent | None = None
        self._health = AdapterHealth('CONNECTED')

    def read_data(self) -> MachineSnapshot:
        phase = self.tick % 24
        running = phase not in (0, 1, 20, 21)
        connected = phase not in (18, 19)
        has_product_event = connected and running and self.tick % 2 == 0
        self._pending_product_event = ProductEvent() if has_product_event else None
        if has_product_event:
            self.counter += 1
        speed = 0 if not running else 1500 if phase in (8, 9, 10) else 200 if phase in (14, 15) else 1000
        last_success = datetime.now(timezone.utc) if connected else self._health.last_success_at
        self._health = AdapterHealth('CONNECTED' if connected else 'DISCONNECTED', last_success)
        data: MachineSnapshot = {
            'position_x': float(self.tick % 100) if connected else None,
            'speed': speed if connected else None,
            'counter': self.counter if connected else None,
            'alarm': int(phase in (10, 11, 12, 18)) if connected else None,
            'running': running if connected else None,
            'servo_ready': phase not in (10, 11, 12) if connected else None,
            'connected': connected,
        }
        self.tick += 1
        return data

    def read_product_event(self) -> ProductEvent | None:
        event = self._pending_product_event
        self._pending_product_event = None
        return event

    def get_health(self) -> AdapterHealth:
        return self._health
