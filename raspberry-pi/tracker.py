import threading
import numpy as np
from collections import deque
from state import state
from database import db


class PeopleCounter:
    def __init__(self, init_counts: tuple[int, int, int], max_disappeared: int = 20, max_distance: int = 220):
        self.trackable_objects = {}
        self.next_object_id = 0
        self.max_disappeared = max_disappeared
        self.max_distance = max_distance
        self.total_in, self.total_out, self.in_room = init_counts
        self.lock = threading.Lock()

    @staticmethod
    def _get_zone(cx: int, line_x: int, swap_direction: bool) -> str:
        if not swap_direction:
            return "INSIDE" if cx < line_x else "OUTSIDE"
        return "OUTSIDE" if cx < line_x else "INSIDE"

    def get_counts(self) -> tuple[int, int, int]:
        with self.lock:
            return self.total_in, self.total_out, self.in_room

    def clear_tracks(self) -> None:
        with self.lock:
            self.trackable_objects.clear()

    def reset_counts(self, actor: str = "SYSTEM", reason: str = "Reset bộ đếm về 0") -> None:
        with self.lock:
            self.total_in = 0
            self.total_out = 0
            self.in_room = 0
            self.trackable_objects.clear()
        state.persist((0, 0, 0))
        db.log_audit(actor, reason)

    def adjust_manual(self, target: str, delta: int) -> None:
        changed = False
        with self.lock:
            old_in, old_out = self.total_in, self.total_out
            if target == "in":
                self.total_in = max(self.total_out, self.total_in + delta)
                self.in_room = max(0, self.total_in - self.total_out)
            elif target == "out":
                self.total_out = min(max(0, self.total_out + delta), self.total_in)
                self.in_room = max(0, self.total_in - self.total_out)
            c_in, c_out, c_room = self.total_in, self.total_out, self.in_room
            changed = (c_in != old_in or c_out != old_out)

        if changed:
            state.persist((c_in, c_out, c_room))
            sign = "+" if delta > 0 else ""
            label = "VÀO (IN)" if target == "in" else "RA (OUT)"
            db.log_traffic("MANUAL_ADJUST", f"Admin chỉnh tay {label}: {sign}{delta}", c_in, c_out, c_room)
            db.log_audit("ADMIN", f"Chỉnh tay số người {label}: {sign}{delta} (Hiện tại: {c_in}/{c_out}/{c_room})")

    def update(self, objects: list[dict], line_x: int, swap_direction: bool):
        current_centroids = []
        for obj in objects:
            x, y, w, h = obj["x"], obj["y"], obj["w"], obj["h"]
            cx = int(x + w / 2.0)
            cy = int(y + h / 2.0)
            current_centroids.append((cx, cy, x, y, w, h))

        traffic_events = []
        with self.lock:
            matches = []
            for i, (cx, cy, *_) in enumerate(current_centroids):
                for obj_id, (old_cx, old_cy, dx, dy, zone_hist, disappeared) in self.trackable_objects.items():
                    pred_cx = old_cx + dx * (disappeared + 1)
                    pred_cy = old_cy + dy * (disappeared + 1)
                    dist = np.hypot(cx - pred_cx, cy - pred_cy)
                    matches.append((dist, i, obj_id))

            matches.sort(key=lambda item: item[0])

            used_centroids, used_ids = set(), set()
            updated = {}
            active_boxes = []

            for dist, i, obj_id in matches:
                if dist > self.max_distance or i in used_centroids or obj_id in used_ids:
                    continue

                cx, cy, x, y, w, h = current_centroids[i]
                old_cx, old_cy, _, _, zone_hist, _ = self.trackable_objects[obj_id]
                dx, dy = cx - old_cx, cy - old_cy

                zone = self._get_zone(cx, line_x, swap_direction)
                if not zone_hist or zone_hist[-1] != zone:
                    zone_hist.append(zone)

                updated[obj_id] = (cx, cy, dx, dy, zone_hist, 0)
                active_boxes.append((obj_id, x, y, w, h, cx, cy))
                used_centroids.add(i)
                used_ids.add(obj_id)

            for i, (cx, cy, x, y, w, h) in enumerate(current_centroids):
                if i not in used_centroids:
                    zone = self._get_zone(cx, line_x, swap_direction)
                    obj_id = self.next_object_id
                    self.next_object_id += 1
                    updated[obj_id] = (cx, cy, 0, 0, deque([zone], maxlen=10), 0)
                    active_boxes.append((obj_id, x, y, w, h, cx, cy))
                    used_ids.add(obj_id)

            for obj_id, (cx, cy, dx, dy, zone_hist, disappeared) in list(updated.items()):
                if disappeared == 0:
                    comp = []
                    for z in zone_hist:
                        if not comp or comp[-1] != z:
                            comp.append(z)

                    if "OUTSIDE" in comp and "INSIDE" in comp:
                        idx_out = comp.index("OUTSIDE")
                        idx_in = comp.index("INSIDE")

                        if idx_out < idx_in:
                            self.total_in += 1
                            self.in_room = max(0, self.in_room + 1)
                            updated[obj_id] = (cx, cy, dx, dy, deque(["INSIDE"], maxlen=10), 0)
                            traffic_events.append((
                                "PERSON_IN", f"Người vào phòng (Track #{obj_id})",
                                self.total_in, self.total_out, self.in_room
                            ))
                        elif idx_in < idx_out and self.in_room > 0:
                            self.total_out += 1
                            self.in_room = max(0, self.in_room - 1)
                            updated[obj_id] = (cx, cy, dx, dy, deque(["OUTSIDE"], maxlen=10), 0)
                            traffic_events.append((
                                "PERSON_OUT", f"Người rời phòng (Track #{obj_id})",
                                self.total_in, self.total_out, self.in_room
                            ))

            for obj_id, (old_cx, old_cy, dx, dy, zone_hist, disappeared) in self.trackable_objects.items():
                if obj_id not in used_ids:
                    disappeared += 1
                    if disappeared <= self.max_disappeared:
                        updated[obj_id] = (old_cx, old_cy, dx, dy, zone_hist, disappeared)

            self.trackable_objects = updated
            counts = (self.total_in, self.total_out, self.in_room)

        if traffic_events:
            state.persist(counts)
            for ev_type, detail, ci, co, cr in traffic_events:
                db.log_traffic(ev_type, detail, ci, co, cr)

        return active_boxes, *counts


counter = PeopleCounter(init_counts=state.init_counts)
