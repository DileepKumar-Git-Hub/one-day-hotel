import json
import os
import re
import sys
import time
from collections import deque
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API_BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
POLL_SECONDS = 0.5
REQUEST_INTERVAL = 0.22

ROOM_RANK = {"single": 1, "double": 2, "family": 3}
TOPIC_PATTERNS = {
    "room_problem": r"\b(broken|not working|doesn't work|does not work|leak|"
    r"no hot water|no heat|no air|air conditioning|ac|dirty room)\b",
    "noise": r"\b(noise|noisy|loud|neighbours?|neighbors?|can't sleep|"
    r"cannot sleep|music)\b",
    "late_arrival": r"\b(late|delayed|delay|arrive after|flight)\b",
    "early_checkin": r"\b(early check.?in|check in early|arrive early)\b",
    "refund": r"\b(refund|money back|reimburse|compensation)\b",
    "lost_property": r"\b(lost|missing|left behind|forgot)\b",
    "safety": r"\b(unsafe|danger|hurt|injur(?:y|ed)|fire|smoke|gas|electric shock|"
    r"sparking|threat|emergency|stuck in|could get hurt)\b",
}
REPAIR_PATTERN = re.compile(
    r"\b(broken|not working|doesn't work|does not work|leak|no hot water|"
    r"no heat|no air|air conditioning|ac|sparking)\b",
    re.IGNORECASE,
)
ACCESSIBILITY_REQUEST_PATTERN = re.compile(
    r"\b(wheelchairs?|step[- ]?free|accessib(?:le|ility)|mobility|"
    r"cannot use stairs|can't use stairs|unable to use stairs)\b",
    re.IGNORECASE,
)


class HotelAPI:
    def __init__(self, api_key, base_url=API_BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.last_request_at = 0.0

    def request(self, method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"

        http_request = Request(
            self.base_url + path,
            data=data,
            headers=headers,
            method=method,
        )

        attempt = 0
        while True:
            elapsed = time.monotonic() - self.last_request_at
            if elapsed < REQUEST_INTERVAL:
                time.sleep(REQUEST_INTERVAL - elapsed)
            self.last_request_at = time.monotonic()
            try:
                with urlopen(http_request, timeout=15) as response:
                    body = response.read()
                return json.loads(body) if body else {}
            except HTTPError as error:
                if method != "GET" or error.code not in (429, 502, 503, 504):
                    raise
                error.close()
                delay = min(0.5 * (2 ** min(attempt, 3)), 3.0)
                print(
                    f"Temporary HTTP {error.code} for {path}; retrying in {delay:g}s",
                    file=sys.stderr,
                )
                time.sleep(delay)
                attempt += 1
            except URLError as error:
                if method != "GET":
                    raise
                delay = min(0.5 * (2 ** min(attempt, 3)), 3.0)
                print(
                    f"Temporary connection error for {path}; retrying in {delay:g}s",
                    file=sys.stderr,
                )
                time.sleep(delay)
                attempt += 1

    def get_status(self):
        return self.request("GET", "/status")

    def get_rooms(self):
        return records(self.request("GET", "/rooms"), "rooms")

    def get_bookings(self):
        return records(self.request("GET", "/bookings"), "bookings")

    def get_events(self, after):
        return self.request("GET", "/events?" + urlencode({"after": after}))

    def assign(self, booking_id, room):
        return self.request(
            "POST", "/assign", {"booking_id": booking_id, "room": room}
        )

    def clean(self, room):
        return self.request("POST", "/clean", {"room": room})

    def repair(self, room):
        return self.request("POST", "/repair", {"room": room})

    def reply(self, message_id, text, topics, escalate):
        payload = {
            "message_id": message_id,
            "text": text,
            "topics": topics,
            "escalate": escalate,
        }
        attempt = 0
        while True:
            try:
                self.request("POST", "/reply", payload)
                return True
            except HTTPError as error:
                if error.code == 409:
                    details = error.read().decode("utf-8", errors="replace")
                    if "already has a reply" in details:
                        return False
                    raise RuntimeError(
                        f"Hotel API returned HTTP 409: {details}"
                    ) from error
                if error.code not in (429, 502, 503, 504):
                    raise
                error.close()
                delay = min(0.5 * (2 ** min(attempt, 3)), 3.0)
                print(
                    f"Temporary HTTP {error.code} for /reply; retrying in {delay:g}s",
                    file=sys.stderr,
                )
                time.sleep(delay)
                attempt += 1


def records(payload, key):
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        raise ValueError(f"Expected a JSON object or list for {key}")
    values = payload.get(key)
    if values is None and isinstance(payload.get("data"), dict):
        values = payload["data"].get(key)
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError(f"Expected {key} to be a JSON list")
    return values


def room_number(room):
    value = room.get("room")
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def hotel_minute(value):
    matches = re.findall(r"\b(\d{1,2}):(\d{2})\b", str(value or ""))
    if not matches:
        return None
    hour, minute = (int(part) for part in matches[-1])
    if hour > 23 or minute > 59:
        return None
    return hour * 60 + minute


def inspection_hold_until(text):
    time_match = re.search(r"\b(\d{1,2}):(\d{2})\b", text)
    deadline = hotel_minute(time_match.group(0)) if time_match else None
    if deadline is None:
        return None

    if "today" in text.lower():
        return 22 * 60 + 5

    duration_match = re.search(
        r"\bfor\s+(half an hour|an? hour|"
        r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
        r"(?:hours?|minutes?))\b",
        text.lower(),
    )
    duration = 0
    if duration_match:
        value = duration_match.group(1)
        if value == "half an hour":
            duration = 30
        elif value in ("a hour", "an hour"):
            duration = 60
        else:
            parts = value.split()
            quantity = parts[0]
            unit = parts[1]
            number_words = {
                "one": 1,
                "two": 2,
                "three": 3,
                "four": 4,
                "five": 5,
                "six": 6,
                "seven": 7,
                "eight": 8,
                "nine": 9,
                "ten": 10,
            }
            amount = number_words.get(quantity, int(quantity) if quantity.isdigit() else 1)
            duration = amount * (60 if unit.startswith("hour") else 1)

    return deadline + duration + 5


def requested_room_type(booking):
    value = str(booking.get("room_type") or "").lower()
    aliases = (
        (("family", "suite"), ROOM_RANK["family"]),
        (("double", "deluxe", "queen", "king"), ROOM_RANK["double"]),
        (("single", "standard", "twin"), ROOM_RANK["single"]),
    )
    for names, rank in aliases:
        if any(name in value for name in names):
            required = rank
            break
    else:
        required = ROOM_RANK["family"]

    comment = str(booking.get("comment") or "").lower()
    if re.search(
        r"\b(bigger|larger|more space|extra bed|joining me|joining us|"
        r"another guest|additional guest)\b",
        comment,
    ):
        required = min(ROOM_RANK["family"], required + 1)

    try:
        children = max(0, int(booking.get("children") or 0))
    except (TypeError, ValueError):
        children = 0
    if children:
        required = max(required, min(ROOM_RANK["family"], children + 1))
    return required


def room_type_rank(room):
    number = room_number(room)
    if number is not None:
        ending = number % 10
        if ending in (1, 2):
            return ROOM_RANK["single"]
        if ending in (3, 4):
            return ROOM_RANK["double"]
        if ending == 5:
            return ROOM_RANK["family"]

    value = str(room.get("type", "")).lower()
    for name, rank in ROOM_RANK.items():
        if name in value:
            return rank
    return 0


def comment_preferences(booking):
    comment = str(booking.get("comment") or "").lower()
    exact_rooms = {
        int(number)
        for number in re.findall(r"\b(?:room\s*)?(\d{3})\b", comment)
    }
    floor_match = re.search(
        r"\bfloor[\s-]*(1|2|3|4)\b|"
        r"\b(ground|first|second|third|fourth|1st|2nd|3rd|4th)\s+floor\b|"
        r"\b(top|upper|high)\s+floor\b|\b(low|lower|ground)\s+floor\b",
        comment,
    )
    floor_names = {
        "ground": 1,
        "first": 1,
        "second": 2,
        "third": 3,
        "fourth": 4,
        "1st": 1,
        "2nd": 2,
        "3rd": 3,
        "4th": 4,
        "top": 4,
        "upper": 4,
        "high": 4,
        "low": 1,
        "lower": 1,
    }
    requested_floor = None
    minimum_floor = None
    maximum_floor = None
    minimum_match = re.search(
        r"\bfloor[\s-]*(1|2|3|4)\s*(?:or\s+higher|or\s+above|and\s+above|and\s+up)\b|"
        r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+floor\s+"
        r"(?:or\s+)?(?:higher|above)\b",
        comment,
    )
    maximum_match = re.search(
        r"\b(?:nothing|no|not)\s+(?:above|higher than)\s+(?:the\s+)?"
        r"(first|second|third|fourth|1st|2nd|3rd|4th|[1-4])\s+floor\b|"
        r"\bfloor[\s-]*(1|2|3|4)\s*(?:or\s+)?(?:below|lower)\b",
        comment,
    )
    if minimum_match:
        minimum_floor = (
            int(minimum_match.group(1))
            if minimum_match.group(1)
            else floor_names[minimum_match.group(2)]
        )
    if maximum_match:
        maximum_value = maximum_match.group(1) or maximum_match.group(2)
        maximum_floor = (
            int(maximum_value)
            if maximum_value.isdigit()
            else floor_names[maximum_value]
        )
    if re.search(r"\b(?:the\s+)?two\s+lowest\s+(?:floors|levels)\b", comment):
        maximum_floor = min(maximum_floor or 4, 2)
    if floor_match:
        if floor_match.group(1):
            requested_floor = int(floor_match.group(1))
        elif floor_match.group(2):
            requested_floor = floor_names[floor_match.group(2)]
        elif floor_match.group(3):
            requested_floor = floor_names[floor_match.group(3)]
        else:
            requested_floor = floor_names[floor_match.group(4)]
    if minimum_floor is not None or maximum_floor is not None:
        requested_floor = None
    quiet = any(word in comment for word in ("quiet", "away from noise", "peaceful"))
    quiet = quiet or any(
        phrase in comment
        for phrase in ("noise keeps me awake", "street noise", "traffic noise", "keeps me awake")
    )
    step_free = bool(booking.get("step_free")) or bool(
        ACCESSIBILITY_REQUEST_PATTERN.search(comment)
    )
    return (
        exact_rooms,
        requested_floor,
        minimum_floor,
        maximum_floor,
        quiet,
        step_free,
    )


def room_floor(room):
    try:
        return int(room.get("floor"))
    except (TypeError, ValueError):
        number = room_number(room)
        return number // 100 if number is not None else None


def comment_preference_penalty(booking, room):
    (
        exact_rooms,
        requested_floor,
        minimum_floor,
        maximum_floor,
        quiet,
        _,
    ) = comment_preferences(booking)
    number = room_number(room)
    floor = room_floor(room)
    penalty = 0
    if exact_rooms and number not in exact_rooms:
        penalty += 1
    if requested_floor is not None and floor != requested_floor:
        penalty += 1
    if minimum_floor is not None and (floor is None or floor < minimum_floor):
        penalty += 1
    if maximum_floor is not None and (floor is None or floor > maximum_floor):
        penalty += 1
    if quiet:
        penalty += 4 - floor if floor is not None else 4
    return penalty


def comment_location_satisfied(booking, room):
    (
        exact_rooms,
        requested_floor,
        minimum_floor,
        maximum_floor,
        _,
        _,
    ) = comment_preferences(booking)
    number = room_number(room)
    floor = room_floor(room)
    return (
        (not exact_rooms or number in exact_rooms)
        and (requested_floor is None or floor == requested_floor)
        and (minimum_floor is None or (floor is not None and floor >= minimum_floor))
        and (maximum_floor is None or (floor is not None and floor <= maximum_floor))
    )


def suitable_rooms(
    booking, rooms, exclude_room=None, allow_smaller=False, prefer_larger=False
):
    (
        _,
        requested_floor,
        minimum_floor,
        maximum_floor,
        _,
        step_free,
    ) = comment_preferences(booking)
    required_rank = requested_room_type(booking)
    suitable = []

    for room in rooms:
        number = room_number(room)
        if number is None or number == exclude_room:
            continue
        if room.get("occupied_by") not in (None, "", False):
            continue
        if room.get("clean") is not True or room.get("cleaner_inside"):
            continue

        rank = room_type_rank(room)
        if rank < required_rank and not allow_smaller:
            continue
        floor = room_floor(room)
        if step_free and floor != 1:
            continue

        preference_penalty = comment_preference_penalty(booking, room)
        minimum_floor = comment_preferences(booking)[2]
        maximum_floor = comment_preferences(booking)[3]
        if (
            "step_free" not in booking
            and requested_floor is None
            and minimum_floor is None
            and maximum_floor is None
            and floor != 1
        ):
            preference_penalty += 2

        suitable.append(
            (
                preference_penalty,
                -rank if prefer_larger else rank - required_rank,
                number,
            )
        )

    return [number for _, _, number in sorted(suitable)]


def message_topics(text):
    lowered = text.lower()
    topics = [
        topic
        for topic, pattern in TOPIC_PATTERNS.items()
        if re.search(pattern, lowered)
    ]
    if "?" in text or not topics:
        topics.append("question")
    return topics


def message_reply(topics):
    if "safety" in topics:
        return (
            "I’m sorry this is happening. Please move away from any immediate "
            "danger and contact the front desk or emergency services now. "
            "I’ve escalated this so the manager can help urgently."
        )

    parts = ["I’m sorry for the inconvenience."]
    if "room_problem" in topics:
        parts.append("I’ve alerted our maintenance team to address the room issue.")
    if "noise" in topics:
        parts.append("We’ll look into the noise and do what we can to help you rest.")
    if "late_arrival" in topics:
        parts.append("We’ve noted your late arrival.")
    if "early_checkin" in topics:
        parts.append("We’ll check whether an early check-in is possible.")
    if "lost_property" in topics:
        parts.append("We’ll check with the team for your missing item.")
    if "refund" in topics:
        parts.append(
            "I’ve escalated your refund request to the manager for review; "
            "I can’t promise a refund."
        )
    if len(parts) == 1:
        parts.append("How can we help?")
    return " ".join(parts)


def event_data(event):
    data = event.get("data") or {}
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError:
            return {"text": data} if event.get("type") == "notice" else {}
    if not isinstance(data, dict):
        return {}
    return data


def is_temporary_api_error(error):
    return error.code in (429, 502, 503, 504)


def report_action_retry(action, error):
    details = error.read().decode("utf-8", errors="replace")
    print(
        f"Temporary HTTP {error.code} for {action}; will retry"
        + (f": {details}" if details else ""),
        file=sys.stderr,
    )


def normalize_booking(booking):
    normalized = dict(booking)
    for key in ("data", "payload", "details", "reservation", "booking"):
        nested = normalized.get(key)
        if isinstance(nested, dict):
            normalized = {**normalized, **nested}

    if normalized.get("booking_id") is None:
        booking_id = normalized.get("reservation_id") or normalized.get("id")
        if booking_id is not None:
            normalized["booking_id"] = booking_id
    if not normalized.get("guest"):
        guest = normalized.get("guest_name") or normalized.get("name")
        if guest is not None:
            normalized["guest"] = guest
    guest_data = normalized.get("guest")
    if isinstance(guest_data, dict):
        if guest_data.get("name"):
            normalized["guest"] = guest_data["name"]
        else:
            normalized.pop("guest", None)
        for field in ("room_type", "children", "step_free", "comment"):
            if field not in normalized and field in guest_data:
                normalized[field] = guest_data[field]
    if not normalized.get("room_type"):
        room_type = (
            normalized.get("requested_room_type")
            or normalized.get("booking_type")
            or normalized.get("requested_type")
        )
        room_type_value = normalized.get("type")
        if not room_type and isinstance(room_type_value, str):
            room_type = room_type_value.lower() if room_type_value.lower() in ROOM_RANK else None
        if room_type is not None:
            normalized["room_type"] = room_type
    if normalized.get("comment") is None:
        comment = (
            normalized.get("special_requests")
            or normalized.get("notes")
        )
        if comment is not None:
            normalized["comment"] = comment
    return normalized


class HotelController:
    def __init__(self, api):
        self.api = api
        self.bookings = {}
        self.pending_arrivals = {}
        self.arrival_wait_logged = set()
        self.current_hotel_minute = None
        self.cleaning_started = set()
        self.repair_queue = deque()
        self.repair_requested = set()
        self.repair_active = None
        self.seen_event_ids = set()
        self.replied_message_ids = set()
        self.last_bookings_refresh = 0.0
        self.fallback_assignments = set()
        self.local_assignments = {}
        self.closed_bookings = {}
        self.room_hold_until = {}

    def refresh_bookings(self, force=False):
        if (
            not force
            and time.monotonic() - self.last_bookings_refresh < 3.0
        ):
            return
        for booking in self.api.get_bookings():
            booking = normalize_booking(booking)
            booking_id = booking.get("booking_id")
            if booking_id is not None:
                key = str(booking_id)
                previous_comment = self.bookings.get(key, {}).get("comment")
                fresh_fields = {
                    field: value for field, value in booking.items() if value is not None
                }
                if key in self.closed_bookings:
                    fresh_fields["status"] = self.closed_bookings[key]
                if key in self.local_assignments:
                    fresh_fields["room"] = self.local_assignments[key]
                self.bookings[key] = {
                    **self.bookings.get(key, {}),
                    **fresh_fields,
                }
                self.log_booking_comment(
                    key, previous_comment, self.bookings[key].get("comment")
                )
                self.reconcile_booking_assignment(key)
        self.last_bookings_refresh = time.monotonic()

    def get_booking(self, booking_id):
        booking = self.bookings.get(str(booking_id))
        if booking is None or not booking.get("room_type"):
            self.refresh_bookings()
            booking = self.bookings.get(str(booking_id))
        return booking

    def merge_booking(self, data):
        data = normalize_booking(data)
        booking_id = data.get("booking_id")
        if booking_id is not None:
            key = str(booking_id)
            previous_comment = self.bookings.get(key, {}).get("comment")
            fresh_fields = {
                field: value for field, value in data.items() if value is not None
            }
            if key in self.closed_bookings:
                fresh_fields["status"] = self.closed_bookings[key]
            if key in self.local_assignments and "room" in fresh_fields:
                self.local_assignments[key] = fresh_fields["room"]
            self.bookings[key] = {**self.bookings.get(key, {}), **fresh_fields}
            self.log_booking_comment(
                key, previous_comment, self.bookings[key].get("comment")
            )
            self.reconcile_booking_assignment(key)

    def log_booking_comment(self, booking_id, previous_comment, comment):
        if comment and comment != previous_comment:
            print(f"Booking {booking_id} request: {comment}")

    def reconcile_booking_assignment(self, key):
        booking = self.bookings.get(key)
        if not booking or booking.get("room") is None:
            return
        if str(booking.get("status", "")).lower() in ("cancelled", "checked_out"):
            self.fallback_assignments.discard(key)
            return
        try:
            room = int(booking["room"])
        except (TypeError, ValueError):
            return
        _, _, _, _, _, step_free = comment_preferences(booking)
        unsuitable = (
            (
                bool(booking.get("room_type"))
                and room_type_rank({"room": room}) < requested_room_type(booking)
            )
            or (step_free and room // 100 != 1)
        )
        preference_mismatch = (
            comment_preference_penalty(
                booking, {"room": room, "floor": room // 100}
            )
            > 0
        )
        if unsuitable or preference_mismatch:
            pending = self.pending_arrivals.get(key)
            if pending is None:
                self.pending_arrivals[key] = {
                    "booking_id": booking["booking_id"],
                    "force_move": True,
                    "exclude_room": room,
                    "preference_only": not unsuitable,
                }
            else:
                pending["force_move"] = True
                pending["exclude_room"] = room
                pending["preference_only"] = not unsuitable
        else:
            self.fallback_assignments.discard(key)

    def update_hotel_time(self, value):
        minute = hotel_minute(value)
        if minute is not None:
            self.current_hotel_minute = minute

    def handle_event(self, event):
        event_type = event.get("type")
        data = event_data(event)
        event_id = event.get("event_id")
        if event_id is not None:
            message_data = data.get("message")
            if isinstance(message_data, dict):
                data = {**data, **message_data}
            target_id = (
                normalize_booking(data).get("booking_id")
                if event_type in ("booking.created", "booking.changed", "guest.arrived")
                else data.get("message_id") or data.get("booking_id") or data.get("room")
            )
            identity = (
                str(event_id),
                event_type,
                str(target_id or ""),
            )
            if identity in self.seen_event_ids:
                return
            self.seen_event_ids.add(identity)

        if event_type in ("booking.created", "booking.changed"):
            self.merge_booking(data)
            booking = normalize_booking(data)
            if booking.get("booking_id") is not None:
                print(
                    f"Booking {booking['booking_id']} created/changed fields: "
                    f"{sorted(booking.keys())}"
                )
        elif event_type == "booking.cancelled":
            booking_id = data.get("booking_id")
            if booking_id is not None:
                self.pending_arrivals.pop(str(booking_id), None)
                self.arrival_wait_logged.discard(str(booking_id))
                self.local_assignments.pop(str(booking_id), None)
                self.fallback_assignments.discard(str(booking_id))
                self.closed_bookings[str(booking_id)] = "cancelled"
                booking = self.bookings.get(str(booking_id), {})
                booking["status"] = "cancelled"
        elif event_type == "guest.arrived":
            self.merge_booking(data)
            booking_id = data.get("booking_id")
            if booking_id is not None:
                arrived_at = hotel_minute(
                    event.get("occurred_at") or data.get("arrival_time")
                )
                if arrived_at is None:
                    arrived_at = self.current_hotel_minute
                key = str(booking_id)
                pending = self.pending_arrivals.get(key, {})
                pending["booking_id"] = booking_id
                pending.setdefault("force_move", False)
                pending["deadline"] = (
                    arrived_at + 30 if arrived_at is not None else None
                )
                self.pending_arrivals[key] = pending
        elif event_type == "guest.checked_out":
            booking_id = data.get("booking_id")
            if booking_id is not None:
                key = str(booking_id)
                self.pending_arrivals.pop(key, None)
                self.fallback_assignments.discard(key)
                self.local_assignments.pop(key, None)
                self.closed_bookings[key] = "checked_out"
                booking = self.bookings.get(key)
                if booking is not None:
                    booking["status"] = "checked_out"
        elif event_type == "message.received":
            self.handle_message(data)
        elif event_type == "repair.finished":
            room = data.get("room")
            active_room = self.repair_active
            self.repair_active = None
            if room is not None:
                room = int(room)
                self.repair_requested.discard(room)
                self.repair_queue = deque(
                    queued_room
                    for queued_room in self.repair_queue
                    if queued_room != room
                )
            if (
                active_room is not None
                and active_room != room
                and active_room in self.repair_requested
                and active_room not in self.repair_queue
            ):
                self.repair_queue.appendleft(active_room)
        elif event_type == "notice":
            self.handle_notice(data)

    def handle_message(self, data):
        message = data.get("message")
        if isinstance(message, dict):
            data = {**data, **message}

        message_id = data.get("message_id")
        if message_id is not None and str(message_id) in self.replied_message_ids:
            return
        text = str(data.get("text") or "")
        booking_id = data.get("booking_id")
        accessibility_request = bool(ACCESSIBILITY_REQUEST_PATTERN.search(text))
        if accessibility_request and booking_id is not None:
            self.apply_accessibility_request(booking_id, text, data)
        topics = message_topics(text)
        escalate = "refund" in topics or "safety" in topics
        reply_text = (
            "Thanks for letting us know. We’re checking the room assignment "
            "for an accessible room on the ground floor."
            if accessibility_request
            else message_reply(topics)
        )

        reply_sent = self.api.reply(
            message_id,
            reply_text,
            topics,
            escalate,
        )
        if message_id is not None:
            self.replied_message_ids.add(str(message_id))
        if reply_sent is False:
            print(f"Message {message_id} was already answered.")
        else:
            print(
                f"Replied to message {message_id}; "
                f"topics={topics}; escalate={escalate}"
            )

        if "room_problem" in topics and REPAIR_PATTERN.search(text):
            room = self.room_for_message(data, booking_id)
            if room is not None:
                self.queue_repair(room)
                if "safety" in topics:
                    self.queue_relocation(booking_id, room)
            else:
                print(f"Could not identify the room needing repair for message {message_id}")

    def apply_accessibility_request(self, booking_id, text, data):
        key = str(booking_id)
        booking = self.get_booking(booking_id)
        if booking is None:
            booking = {"booking_id": booking_id}
            self.bookings[key] = booking
        booking["step_free"] = True
        existing_comment = str(booking.get("comment") or "").strip()
        if text and text not in existing_comment:
            booking["comment"] = f"{existing_comment} {text}".strip()
        if data.get("guest") and not booking.get("guest"):
            booking["guest"] = data["guest"]
        if data.get("room") is not None and booking.get("room") is None:
            booking["room"] = data["room"]
        if booking.get("room") is None:
            room = self.room_for_message(data, booking_id)
            if room is not None:
                booking["room"] = room
        self.reconcile_booking_assignment(key)

    def room_for_message(self, data, booking_id):
        if data.get("room") is not None:
            return int(data["room"])
        booking = self.get_booking(booking_id) if booking_id is not None else None
        if booking and booking.get("room") is not None:
            return int(booking["room"])
        guest = booking.get("guest") if booking else None
        rooms = self.api.get_rooms()
        for room in rooms:
            if guest and room.get("occupied_by") == guest:
                return room_number(room)
        return None

    def queue_repair(self, room):
        if room not in self.repair_requested:
            self.repair_requested.add(room)
            self.repair_queue.append(room)

    def queue_relocation(self, booking_id, unsafe_room):
        if booking_id is None:
            return
        booking = self.get_booking(booking_id)
        if booking is None:
            return
        booking_room = booking.get("room")
        if booking_room is None or int(booking_room) != unsafe_room:
            guest = booking.get("guest")
            rooms = self.api.get_rooms()
            if not any(
                room_number(room) == unsafe_room
                and room.get("occupied_by") == guest
                for room in rooms
            ):
                return
        self.pending_arrivals[str(booking_id)] = {
            "booking_id": booking_id,
            "force_move": True,
            "exclude_room": unsafe_room,
        }

    def handle_notice(self, data):
        text = str(data.get("text") or "")
        print(f"NOTICE: {text}")
        rooms = {
            int(number)
            for number in re.findall(r"\b(?:room\s*)?(\d{3})\b", text, re.IGNORECASE)
        }
        if not rooms:
            return

        lowered = text.lower()
        if "every floor" in lowered:
            room_columns = {room % 100 for room in rooms}
            rooms.update(
                floor * 100 + column
                for floor in range(1, 5)
                for column in room_columns
            )
        needs_repair = REPAIR_PATTERN.search(text) or any(
            word in lowered for word in ("repair", "broken", "leak", "unsafe", "danger")
        )
        should_move = any(
            word in lowered
            for word in ("unsafe", "danger", "evacuate", "move", "must be empty")
        )
        hold_until = inspection_hold_until(text) if should_move else None

        for room in rooms:
            if hold_until is not None:
                self.room_hold_until[room] = max(
                    hold_until, self.room_hold_until.get(room, 0)
                )
            if needs_repair:
                self.queue_repair(room)
            if should_move:
                booking_id = self.booking_for_room(room)
                self.queue_relocation(booking_id, room)

    def room_is_held(self, room):
        hold_until = self.room_hold_until.get(room)
        return hold_until is not None and (
            self.current_hotel_minute is None
            or self.current_hotel_minute <= hold_until
        )

    def room_reserved_by_other_booking(self, room, booking_key):
        for key, assigned_room in self.local_assignments.items():
            if key != booking_key and int(assigned_room) == room:
                return True
        for key, pending in self.pending_arrivals.items():
            if key != booking_key and pending.get("uncertain_room") == room:
                return True

        for key, booking in self.bookings.items():
            if key == booking_key:
                continue
            status = str(
                self.closed_bookings.get(key, booking.get("status", ""))
            ).lower().replace("-", "_")
            if status in ("cancelled", "checked_out", "left", "departed", "no_show"):
                continue
            try:
                reserved_room = int(booking.get("room"))
            except (TypeError, ValueError):
                continue
            if reserved_room == room:
                return True
        return False

    def assignable_rooms(self, rooms, booking_key):
        return [
            room
            for room in rooms
            if room_number(room) not in self.repair_requested
            and not self.room_is_held(room_number(room))
            and not self.room_reserved_by_other_booking(
                room_number(room), booking_key
            )
        ]

    def booking_for_room(self, room):
        self.refresh_bookings(force=True)
        for booking in self.bookings.values():
            if booking.get("room") is not None and int(booking["room"]) == room:
                return booking.get("booking_id")
        rooms = self.api.get_rooms()
        occupied_by = next(
            (
                item.get("occupied_by")
                for item in rooms
                if room_number(item) == room
            ),
            None,
        )
        for booking in self.bookings.values():
            if booking.get("guest") == occupied_by:
                return booking.get("booking_id")
        return None

    def try_assign_arrivals(self, rooms):
        for key, pending in list(self.pending_arrivals.items()):
            deadline = pending.get("deadline")
            if (
                deadline is not None
                and self.current_hotel_minute is not None
                and self.current_hotel_minute >= deadline
            ):
                self.pending_arrivals.pop(key, None)
                self.arrival_wait_logged.discard(key)
                print(f"Arrival window expired for booking {pending['booking_id']}")
                continue

            booking = self.get_booking(pending["booking_id"])
            if booking is None:
                if key not in self.arrival_wait_logged:
                    fields = sorted(booking) if booking else []
                    print(
                        f"Booking {pending['booking_id']} is unavailable "
                        f"(available fields: {fields})"
                    )
                    self.arrival_wait_logged.add(key)
                continue

            missing_room_type = not booking.get("room_type")
            selection_booking = (
                {**booking, "room_type": "family"}
                if missing_room_type
                else booking
            )
            if missing_room_type and key not in self.arrival_wait_logged:
                print(
                    f"Booking {pending['booking_id']} has no room type yet; "
                    "using the largest available room"
                )
                self.arrival_wait_logged.add(key)
            guest_name = booking.get("guest")
            guest = guest_name or f"booking {pending['booking_id']}"
            uncertain_room = pending.get("uncertain_room")
            if uncertain_room is not None:
                uncertain = next(
                    (room for room in rooms if room_number(room) == uncertain_room),
                    None,
                )
                try:
                    assigned_room = int(booking.get("room"))
                except (TypeError, ValueError):
                    assigned_room = None
                if assigned_room == uncertain_room or (
                    uncertain
                    and uncertain.get("occupied_by") not in (None, "", False)
                    and (
                        uncertain.get("occupied_by") == guest_name
                        or guest_name is None
                    )
                ):
                    self.pending_arrivals.pop(key, None)
                    continue
                if uncertain is None or uncertain.get("occupied_by") not in (
                    None,
                    "",
                    False,
                ):
                    pending.pop("uncertain_room", None)
            existing_room = booking.get("room")
            if existing_room is not None and not pending["force_move"]:
                existing = next(
                    (room for room in rooms if room_number(room) == int(existing_room)),
                    None,
                )
                if (
                    existing
                    and int(existing_room) not in self.repair_requested
                    and not self.room_is_held(int(existing_room))
                    and suitable_room_for_booking(selection_booking, existing, guest)
                ):
                    if comment_preference_penalty(selection_booking, existing) == 0:
                        self.pending_arrivals.pop(key, None)
                        continue
                    pending["force_move"] = True
                    pending["exclude_room"] = int(existing_room)
                    pending["preference_only"] = True

            if not pending["force_move"]:
                already_occupying = next(
                    (
                        room
                        for room in rooms
                        if guest and room.get("occupied_by") == guest
                        and not self.room_is_held(room_number(room))
                    ),
                    None,
                )
                if already_occupying and suitable_room_for_booking(
                    selection_booking, already_occupying, guest
                ):
                    if comment_preference_penalty(
                        selection_booking, already_occupying
                    ) == 0:
                        self.pending_arrivals.pop(key, None)
                        continue
                    pending["force_move"] = True
                    pending["exclude_room"] = room_number(already_occupying)
                    pending["preference_only"] = True

            choices = suitable_rooms(
                selection_booking,
                self.assignable_rooms(rooms, key),
                exclude_room=pending.get("exclude_room"),
            )
            if not choices and missing_room_type:
                choices = suitable_rooms(
                    selection_booking,
                    self.assignable_rooms(rooms, key),
                    exclude_room=pending.get("exclude_room"),
                    allow_smaller=True,
                    prefer_larger=True,
                )
            if pending.get("preference_only"):
                current_room = pending.get("exclude_room")
                current_details = next(
                    (
                        room
                        for room in rooms
                        if room_number(room) == current_room
                    ),
                    None,
                )
                if current_details is None:
                    try:
                        current_room = int(current_room)
                    except (TypeError, ValueError):
                        self.pending_arrivals.pop(key, None)
                        continue
                    current_details = {
                        "room": current_room,
                        "floor": current_room // 100,
                    }
                current_penalty = comment_preference_penalty(
                    selection_booking, current_details
                )
                available_by_number = {
                    room_number(room): room for room in rooms
                }
                choices = [
                    number
                    for number in choices
                    if number in available_by_number
                    and comment_location_satisfied(
                        selection_booking, available_by_number[number]
                    )
                    and comment_preference_penalty(
                        selection_booking, available_by_number[number]
                    )
                    < current_penalty
                ]
                if not choices:
                    self.pending_arrivals.pop(key, None)
                    continue
            if uncertain_room in choices:
                choices.remove(uncertain_room)
                choices.insert(0, uncertain_room)
            if not choices:
                if key not in self.arrival_wait_logged:
                    print(f"No suitable clean room is currently available for {guest}")
                    self.arrival_wait_logged.add(key)
                continue

            chosen = choices[0]
            try:
                self.api.assign(pending["booking_id"], chosen)
            except HTTPError as error:
                if not is_temporary_api_error(error):
                    raise
                pending["uncertain_room"] = chosen
                report_action_retry(f"assignment of booking {pending['booking_id']}", error)
                continue
            booking["room"] = chosen
            self.local_assignments[key] = chosen
            pending.pop("uncertain_room", None)
            if missing_room_type:
                self.fallback_assignments.add(key)
            else:
                self.fallback_assignments.discard(key)
            for room in rooms:
                if room_number(room) == chosen:
                    room["occupied_by"] = guest or pending["booking_id"]
                    break
            self.pending_arrivals.pop(key, None)
            self.arrival_wait_logged.discard(key)
            print(f"Assigned {guest} to room {chosen}")

    def start_cleaning(self, rooms):
        for room in rooms:
            if room.get("clean") is True:
                self.cleaning_started.discard(room_number(room))

        busy_rooms = {
            room_number(room)
            for room in rooms
            if room.get("cleaner_inside") and room_number(room) is not None
        }
        busy_rooms.update(self.cleaning_started)
        busy = len(busy_rooms)
        candidates = []
        for room in rooms:
            number = room_number(room)
            if (
                number is not None
                and room.get("clean") is False
                and room.get("occupied_by") in (None, "", False)
                and not room.get("cleaner_inside")
                and number not in self.cleaning_started
                and number not in self.repair_requested
            ):
                candidates.append(number)
        candidates.sort()
        for room in candidates:
            if busy >= 2:
                break
            try:
                self.api.clean(room)
            except HTTPError as error:
                if not is_temporary_api_error(error):
                    raise
                report_action_retry(f"cleaning room {room}", error)
                continue
            self.cleaning_started.add(room)
            busy += 1
            print(f"Sent a cleaner to room {room}")

    def start_repair(self, rooms):
        if self.repair_active is None and self.repair_queue:
            for _ in range(len(self.repair_queue)):
                room = self.repair_queue.popleft()
                if any(
                    room_number(item) == room and item.get("cleaner_inside")
                    for item in rooms
                ):
                    self.repair_queue.append(room)
                    continue
                try:
                    self.api.repair(room)
                except HTTPError as error:
                    if is_temporary_api_error(error):
                        report_action_retry(f"repairing room {room}", error)
                        self.repair_queue.appendleft(room)
                        break
                    if error.code == 409:
                        details = error.read().decode("utf-8", errors="replace")
                        if "busy" in details.lower():
                            print("Repair person is busy; waiting for the current job.")
                            self.repair_active = room
                            break
                        raise RuntimeError(
                            f"Hotel API returned HTTP 409: {details}"
                        ) from error
                    raise
                self.repair_active = room
                print(f"Sent the repair person to room {room}")
                break

    def tick(self):
        rooms = self.api.get_rooms()
        self.try_assign_arrivals(rooms)
        self.start_cleaning(rooms)
        self.start_repair(rooms)


def suitable_room_for_booking(booking, room, guest=None):
    number = room_number(room)
    if number is None or room.get("clean") is not True:
        return False
    occupied_by = room.get("occupied_by")
    if occupied_by not in (None, "", False) and occupied_by != guest:
        return False
    if room.get("cleaner_inside"):
        return False
    if room_type_rank(room) < requested_room_type(booking):
        return False
    _, _, _, _, _, step_free = comment_preferences(booking)
    floor = room_floor(room)
    return not step_free or floor == 1


def is_finished(status):
    if not isinstance(status, dict):
        return False
    return (
        status.get("finished") is True
        or status.get("done") is True
        or str(status.get("status", "")).lower()
        in ("finished", "complete", "completed")
    )


def run_day(api):
    controller = HotelController(api)
    controller.refresh_bookings(force=True)
    cursor = int(os.environ.get("HOTEL_EVENTS_AFTER", "0"))
    for room in os.environ.get("HOTEL_HOLD_ROOMS", "").split(","):
        if room.strip():
            controller.room_hold_until[int(room)] = 22 * 60 + 5
    print("Hotel controller running. Press Ctrl+C to stop.")

    try:
        while True:
            status = api.get_status()
            controller.update_hotel_time(status.get("hotel_time"))
            response = api.get_events(cursor)
            if isinstance(response, dict):
                controller.update_hotel_time(response.get("hotel_time"))
            events = records(response, "events")

            for event in events:
                controller.handle_event(event)

            if isinstance(response, dict):
                next_cursor = response.get("next", response.get("next_after"))
                if next_cursor is not None:
                    cursor = next_cursor
                elif events:
                    cursor += len(events)

            if is_finished(status):
                print("Hotel day finished.")
                return
            if len(events) == 50:
                continue
            controller.refresh_bookings()
            controller.tick()
            time.sleep(POLL_SECONDS)
    except HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        if error.code == 410 and "hotel day is over" in details.lower():
            print("Hotel day finished.")
            return
        raise


def self_test():
    booking = {
        "room_type": "double",
        "step_free": True,
        "comment": "Please keep us on floor 1",
    }
    rooms = [
        {"room": 103, "floor": 1, "clean": True, "occupied_by": None},
        {"room": 101, "floor": 1, "clean": False, "occupied_by": None},
        {"room": 201, "floor": 2, "clean": False, "occupied_by": None},
        {"room": 203, "floor": 2, "clean": True, "occupied_by": None},
        {"room": 104, "floor": 1, "clean": True, "occupied_by": "Guest"},
        {"room": 105, "floor": 1, "clean": True, "occupied_by": None},
    ]
    assert suitable_rooms(booking, rooms) == [103, 105]
    topics = message_topics("The heater is broken and I want a refund!")
    assert "room_problem" in topics
    assert "refund" in topics
    assert "safety" not in topics
    assert is_finished({"status": "completed"})
    assert requested_room_type(
        {
            "room_type": "single",
            "comment": "My sister is joining me; we need a bigger bed.",
        }
    ) == ROOM_RANK["double"]

    class FakeAPI:
        def __init__(self):
            self.bookings = [
                {
                    "booking_id": "B1",
                    "guest": "Ari",
                    "room_type": "double",
                    "step_free": True,
                    "comment": "Please keep us on floor 1",
                },
                {
                    "booking_id": "B2",
                    "guest": "Bea",
                    "room_type": "single",
                    "step_free": True,
                    "comment": "Please keep us on floor 1",
                },
                {"booking_id": "B3", "guest": "Cleo", "room_type": "single", "room": 104},
                {"booking_id": "B4", "guest": "Drew", "room_type": "single", "room": 405},
            ]
            self.rooms = [
                {"room": 103, "floor": 1, "clean": True, "occupied_by": None},
                {"room": 105, "floor": 1, "clean": True, "occupied_by": None},
                {"room": 101, "floor": 1, "clean": False, "occupied_by": None},
                {"room": 201, "floor": 2, "clean": False, "occupied_by": None},
                {"room": 104, "floor": 1, "clean": True, "occupied_by": "Cleo"},
                {"room": 405, "floor": 4, "clean": True, "occupied_by": "Drew"},
            ]
            self.assignments = []
            self.cleaning = []
            self.repairs = []
            self.replies = []

        def get_bookings(self):
            return self.bookings

        def get_rooms(self):
            return self.rooms

        def assign(self, booking_id, room):
            self.assignments.append((booking_id, room))

        def clean(self, room):
            self.cleaning.append(room)

        def repair(self, room):
            self.repairs.append(room)

        def reply(self, message_id, text, topics, escalate):
            self.replies.append((message_id, text, topics, escalate))

    fake_api = FakeAPI()
    controller = HotelController(fake_api)
    controller.refresh_bookings()
    controller.update_hotel_time("07:00")
    controller.handle_event(
        {
            "type": "guest.arrived",
            "occurred_at": "07:00",
            "data": {"booking_id": "B2"},
        }
    )
    controller.handle_event(
        {
            "type": "guest.arrived",
            "occurred_at": "07:00",
            "data": {"booking_id": "B1"},
        }
    )
    assert controller.bookings["B1"]["room_type"] == "double"
    assert controller.bookings["B1"]["comment"] == "Please keep us on floor 1"
    controller.tick()
    controller.handle_event(
        {
            "type": "message.received",
            "data": {
                "message_id": "M1",
                "booking_id": "B1",
                "text": "The heater is broken and I want a refund?",
            },
        }
    )
    controller.tick()
    assert fake_api.assignments == [("B2", 103), ("B1", 105)]
    assert fake_api.cleaning == [101, 201]
    assert fake_api.repairs == [105]
    assert fake_api.replies[0][2] == ["room_problem", "refund", "question"]
    assert fake_api.replies[0][3] is True
    controller.handle_notice(
        {
            "text": "Rooms 104 and 405 must be empty and clean. Guests need to be moved."
        }
    )
    assert set(controller.pending_arrivals) == {"B3", "B4"}

    inspection_api = FakeAPI()
    inspection_api.bookings = [
        {"booking_id": "B8", "guest": "Kai", "room_type": "family"}
    ]
    inspection_api.rooms = [
        {"room": 304, "floor": 3, "clean": True, "occupied_by": None},
        {"room": 405, "floor": 4, "clean": True, "occupied_by": None},
    ]
    inspection_controller = HotelController(inspection_api)
    inspection_controller.update_hotel_time("15:00")
    inspection_controller.refresh_bookings()
    inspection_controller.handle_notice(
        {
            "text": "Rooms 304 and 403 must be empty and clean at 16:47 and "
            "stay that way for one hour. Guests in those rooms need to be moved."
        }
    )
    assert inspection_controller.room_hold_until == {304: 1072, 403: 1072}
    inspection_controller.update_hotel_time("16:47")
    assert inspection_controller.room_is_held(304)
    inspection_controller.handle_event(
        {"type": "guest.arrived", "data": {"booking_id": "B8"}}
    )
    inspection_controller.tick()
    assert inspection_api.assignments == [("B8", 405)]
    inspection_controller.update_hotel_time("17:52")
    assert inspection_controller.room_is_held(304)
    inspection_controller.update_hotel_time("17:53")
    assert not inspection_controller.room_is_held(304)

    water_incident = HotelController(FakeAPI())
    water_incident.handle_notice(
        {
            "text": "Water is coming through the ceiling of room 202. The rooms "
            "above and below are unsafe on every floor. They must be empty by "
            "16:40 and stay empty today."
        }
    )
    assert water_incident.room_hold_until == {
        102: 1325,
        202: 1325,
        302: 1325,
        402: 1325,
    }

    lowest_floors = {
        "comment": (
            "If it can't be one of the two lowest levels my mum won't sleep, "
            "she panics when she looks down."
        )
    }
    assert comment_preferences(lowest_floors)[3] == 2
    assert comment_location_satisfied(
        lowest_floors, {"room": 204, "floor": 2}
    )
    assert not comment_location_satisfied(
        lowest_floors, {"room": 305, "floor": 3}
    )

    accessibility_api = FakeAPI()
    accessibility_api.bookings = [
        {
            "booking_id": "B9",
            "guest": "Chen",
            "step_free": False,
            "room": 203,
        }
    ]
    accessibility_api.rooms = [
        {"room": 203, "floor": 2, "clean": True, "occupied_by": "Chen"},
        {"room": 104, "floor": 1, "clean": True, "occupied_by": None},
    ]
    accessibility_controller = HotelController(accessibility_api)
    accessibility_controller.refresh_bookings()
    accessibility_controller.handle_event(
        {
            "type": "message.received",
            "data": {
                "message_id": "M2",
                "booking_id": "B9",
                "text": "My father uses a wheelchair.",
            },
        }
    )
    accessibility_controller.tick()
    assert accessibility_api.assignments == [("B9", 104)]
    assert accessibility_controller.bookings["B9"]["step_free"] is True
    assert accessibility_api.replies[0][3] is False

    high_floor_api = FakeAPI()
    high_floor_api.bookings = [
        {
            "booking_id": "B14",
            "guest": "Maria",
            "room_type": "family",
            "step_free": False,
            "room": 105,
            "comment": "Street noise keeps me awake, so please put us on floor 3 or higher.",
        }
    ]
    high_floor_api.rooms = [
        {"room": 105, "floor": 1, "clean": True, "occupied_by": "Maria"},
        {"room": 305, "floor": 3, "clean": True, "occupied_by": None},
        {"room": 405, "floor": 4, "clean": True, "occupied_by": None},
    ]
    high_floor_controller = HotelController(high_floor_api)
    high_floor_controller.refresh_bookings()
    high_floor_controller.handle_event(
        {"type": "guest.arrived", "data": {"booking_id": "B14"}}
    )
    high_floor_controller.tick()
    assert high_floor_api.assignments == [("B14", 405)]

    low_floor_api = FakeAPI()
    low_floor_api.bookings = [
        {
            "booking_id": "B15",
            "guest": "Umar",
            "room_type": "single",
            "step_free": False,
            "room": 404,
            "comment": "I am scared of heights, nothing above the second floor please.",
        }
    ]
    low_floor_api.rooms = [
        {"room": 404, "floor": 4, "clean": True, "occupied_by": "Umar"},
        {"room": 201, "floor": 2, "clean": True, "occupied_by": None},
        {"room": 401, "floor": 4, "clean": True, "occupied_by": None},
    ]
    low_floor_controller = HotelController(low_floor_api)
    low_floor_controller.refresh_bookings()
    low_floor_controller.handle_event(
        {"type": "guest.arrived", "data": {"booking_id": "B15"}}
    )
    low_floor_controller.tick()
    assert low_floor_api.assignments == [("B15", 201)]

    too_small_api = FakeAPI()
    too_small_api.bookings = [
        {
            "booking_id": "B5",
            "guest": "Noah",
            "room_type": "double",
            "room": 101,
        }
    ]
    too_small_api.rooms = [
        {"room": 101, "floor": 1, "clean": True, "occupied_by": "Noah"},
        {"room": 103, "floor": 1, "clean": True, "occupied_by": None},
    ]
    too_small_controller = HotelController(too_small_api)
    too_small_controller.refresh_bookings()
    too_small_controller.handle_event(
        {"type": "guest.arrived", "data": {"booking_id": "B5"}}
    )
    too_small_controller.tick()
    assert too_small_api.assignments == [("B5", 103)]

    unknown_api = FakeAPI()
    unknown_api.bookings = [{"booking_id": "B6", "step_free": False}]
    unknown_api.rooms = [
        {"room": 104, "floor": 1, "clean": True, "occupied_by": None},
        {"room": 205, "floor": 2, "clean": True, "occupied_by": None},
    ]
    unknown_controller = HotelController(unknown_api)
    unknown_controller.refresh_bookings()
    unknown_controller.handle_event(
        {"type": "guest.arrived", "data": {"booking_id": "B6"}}
    )
    unknown_controller.tick()
    assert unknown_api.assignments == [("B6", 205)]
    unknown_api.bookings = [
        {
            "booking_id": "B6",
            "guest": "Eva",
            "room_type": "single",
            "step_free": True,
            "room": 205,
        }
    ]
    unknown_controller.refresh_bookings(force=True)
    unknown_controller.tick()
    assert unknown_api.assignments == [("B6", 205), ("B6", 104)]

    no_family_api = FakeAPI()
    no_family_api.bookings = [{"booking_id": "B7"}]
    no_family_api.rooms = [
        {"room": 101, "floor": 1, "clean": True, "occupied_by": None},
        {"room": 104, "floor": 1, "clean": True, "occupied_by": None},
    ]
    no_family_controller = HotelController(no_family_api)
    no_family_controller.refresh_bookings()
    no_family_controller.handle_event(
        {"type": "guest.arrived", "data": {"booking_id": "B7"}}
    )
    no_family_controller.tick()
    assert no_family_api.assignments == [("B7", 104)]

    no_step_flag_api = FakeAPI()
    no_step_flag_api.bookings = [{"booking_id": "B12"}]
    no_step_flag_api.rooms = [
        {"room": 104, "floor": 1, "clean": True, "occupied_by": None},
        {"room": 205, "floor": 2, "clean": True, "occupied_by": None},
    ]
    no_step_flag_controller = HotelController(no_step_flag_api)
    no_step_flag_controller.refresh_bookings()
    no_step_flag_controller.handle_event(
        {"type": "guest.arrived", "data": {"booking_id": "B12"}}
    )
    no_step_flag_controller.tick()
    assert no_step_flag_api.assignments == [("B12", 205)]

    upstairs_fallback_api = FakeAPI()
    upstairs_fallback_api.bookings = [{"booking_id": "B13"}]
    upstairs_fallback_api.rooms = [
        {"room": 105, "floor": 1, "clean": True, "occupied_by": None},
        {"room": 205, "floor": 2, "clean": True, "occupied_by": None},
    ]
    upstairs_fallback_controller = HotelController(upstairs_fallback_api)
    upstairs_fallback_controller.refresh_bookings()
    upstairs_fallback_controller.handle_event(
        {"type": "guest.arrived", "data": {"booking_id": "B13"}}
    )
    upstairs_fallback_controller.tick()
    assert upstairs_fallback_api.assignments == [("B13", 105)]

    collision_api = FakeAPI()
    collision_api.bookings = [
        {"booking_id": "B10", "step_free": False},
        {"booking_id": "B11", "step_free": False},
    ]
    collision_api.rooms = [
        {"room": 105, "floor": 1, "clean": True, "occupied_by": None},
        {"room": 205, "floor": 2, "clean": True, "occupied_by": None},
    ]
    collision_controller = HotelController(collision_api)
    collision_controller.refresh_bookings()
    collision_controller.handle_event(
        {"type": "guest.arrived", "data": {"booking_id": "B10"}}
    )
    collision_controller.tick()
    collision_controller.handle_event(
        {"type": "guest.arrived", "data": {"booking_id": "B11"}}
    )
    collision_controller.tick()
    assert collision_api.assignments == [("B10", 105), ("B11", 205)]
    print("Practice checks passed.")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
        sys.exit(0)

    api_key = os.environ.get("HOTEL_API_KEY")
    if not api_key:
        sys.exit("Set the HOTEL_API_KEY environment variable before running.")

    try:
        run_day(HotelAPI(api_key))
    except HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        sys.exit(f"Hotel API returned HTTP {error.code}: {details}")
    except URLError as error:
        sys.exit(f"Could not reach the hotel API: {error.reason}")
    except RuntimeError as error:
        sys.exit(str(error))
