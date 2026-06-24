from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
from uuid import uuid4

from dotenv import load_dotenv
from livekit import api

from tools import (
    AttendeeNotFoundError,
    get_attendee,
    get_event,
    list_pending_attendees,
    record_dial_attempt,
    record_dial_failure,
    summarize_statuses,
)


load_dotenv(".env")
load_dotenv(".env.local", override=True)

logger = logging.getLogger("rsvp-dispatch")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

AGENT_NAME = os.getenv("AGENT_NAME", "rsvp-confirmation-agent")
MAX_ATTEMPTS = int(os.getenv("MAX_ATTEMPTS", "3"))


async def main() -> None:
    args = parse_args()
    max_attempts = args.max_attempts
    event = get_event()
    attendees = select_attendees(args.attendee_id, max_attempts=max_attempts)

    if not attendees:
        logger.info("No pending attendees to dial. Current status summary: %s", summarize_statuses())
        return

    if args.dry_run:
        for attendee in attendees:
            logger.info(
                "Would dial %s %s at %s",
                attendee["first_name"],
                attendee["last_name"],
                attendee["phone"],
            )
        return

    require_env("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "SIP_OUTBOUND_TRUNK_ID")

    livekit_api = api.LiveKitAPI()
    try:
        for attendee in attendees:
            await dispatch_attendee(
                livekit_api,
                attendee=attendee,
                event_id=event.get("id", "event"),
                max_attempts=max_attempts,
                room_prefix=args.room_prefix,
            )
            if args.delay_seconds:
                await asyncio.sleep(args.delay_seconds)
    finally:
        await livekit_api.aclose()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Dial pending RSVPs with the LiveKit RSVP agent.")
    parser.add_argument("--id", dest="attendee_id", help="Dial a single attendee ID for testing.")
    parser.add_argument("--dry-run", action="store_true", help="Print who would be called without dialing.")
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=MAX_ATTEMPTS,
        help=f"Maximum failed dial attempts before no_answer. Default: {MAX_ATTEMPTS}.",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=1.0,
        help="Delay between calls when dialing a batch.",
    )
    parser.add_argument(
        "--room-prefix",
        default="rsvp",
        help="Prefix for generated LiveKit room names.",
    )
    return parser.parse_args()


def select_attendees(attendee_id: str | None, *, max_attempts: int) -> list[dict]:
    if attendee_id:
        try:
            attendee = get_attendee(attendee_id)
        except AttendeeNotFoundError:
            logger.error("No attendee found with id %s.", attendee_id)
            return []
        if attendee.get("status") != "pending":
            logger.info(
                "Skipping %s because status is %s, not pending.",
                attendee_id,
                attendee.get("status"),
            )
            return []
        if int(attendee.get("attempts", 0)) >= max_attempts:
            logger.info("Skipping %s because it already reached max attempts.", attendee_id)
            return []
        return [attendee]
    return list_pending_attendees(max_attempts=max_attempts)


async def dispatch_attendee(
    livekit_api: api.LiveKitAPI,
    *,
    attendee: dict,
    event_id: str,
    max_attempts: int,
    room_prefix: str,
) -> None:
    attendee_id = attendee["id"]
    room_name = build_room_name(room_prefix, event_id, attendee_id)
    participant_identity = f"sip-{attendee_id}-{uuid4().hex[:6]}"
    metadata = {
        "attendee_id": attendee_id,
        "participant_identity": participant_identity,
        "event_id": event_id,
    }

    logger.info("Dispatching %s into room %s.", attendee_id, room_name)
    await livekit_api.agent_dispatch.create_dispatch(
        api.CreateAgentDispatchRequest(
            agent_name=AGENT_NAME,
            room=room_name,
            metadata=json.dumps(metadata),
        )
    )

    updated = record_dial_attempt(attendee_id)

    try:
        await livekit_api.sip.create_sip_participant(
            api.CreateSIPParticipantRequest(
                sip_trunk_id=os.environ["SIP_OUTBOUND_TRUNK_ID"],
                sip_call_to=attendee["phone"],
                room_name=room_name,
                participant_identity=participant_identity,
                participant_name=f"{attendee.get('first_name', '')} {attendee.get('last_name', '')}".strip(),
                krisp_enabled=True,
                wait_until_answered=True,
            )
        )
        logger.info("Call answered or connected for attendee %s.", attendee_id)
    except api.TwirpError as exc:
        sip_code = exc.metadata.get("sip_status_code")
        sip_status = exc.metadata.get("sip_status")
        message = f"{exc.message} (SIP {sip_code or 'unknown'} {sip_status or ''})".strip()
        final = int(updated.get("attempts", 0)) >= max_attempts
        record_dial_failure(attendee_id, message, final=final)
        logger.warning(
            "Call failed for attendee %s: %s%s",
            attendee_id,
            message,
            " Marked no_answer." if final else "",
        )


def build_room_name(prefix: str, event_id: str, attendee_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9-]+", "-", f"{prefix}-{event_id}-{attendee_id}").strip("-")
    return f"{slug[:48]}-{uuid4().hex[:8]}".lower()


def require_env(*names: str) -> None:
    missing = [name for name in names if not os.getenv(name)]
    if missing:
        raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")


if __name__ == "__main__":
    asyncio.run(main())

