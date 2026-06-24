from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any

from dotenv import load_dotenv
from livekit import agents
from livekit.agents import Agent, AgentServer, AgentSession, RunContext, function_tool, room_io
from livekit.plugins import cartesia, deepgram, openai, silero

from tools import (
    AttendeeNotFoundError,
    confirm_attendance,
    decline_attendance,
    get_attendee,
    get_event,
    mark_maybe,
    mark_no_answer,
)


load_dotenv(".env")
load_dotenv(".env.local", override=True)

logger = logging.getLogger("rsvp-agent")
logger.setLevel(logging.INFO)

AGENT_NAME = os.getenv("AGENT_NAME", "rsvp-confirmation-agent")
NEBIUS_MODEL = os.getenv("NEBIUS_MODEL", "meta-llama/Meta-Llama-3.1-70B-Instruct")
CARTESIA_VOICE = os.getenv("CARTESIA_VOICE", "f786b574-daa5-4673-aa0c-cbe3e8534c02")
PARTICIPANT_WAIT_TIMEOUT_SECONDS = int(os.getenv("PARTICIPANT_WAIT_TIMEOUT_SECONDS", "120"))

server = AgentServer()


def prewarm(proc: agents.JobProcess) -> None:
    proc.userdata["vad"] = silero.VAD.load()


server.setup_fnc = prewarm


class RSVPAgent(Agent):
    def __init__(self, *, attendee_id: str, event: dict[str, Any], attendee: dict[str, Any]) -> None:
        self.attendee_id = attendee_id
        self.event = event
        self.attendee = attendee
        super().__init__(instructions=_build_instructions(event, attendee))

    @function_tool()
    async def confirm_attendance(self, context: RunContext, guests_count: int) -> dict[str, Any]:
        """Confirm the attendee is coming and save the total guest count.

        Args:
            guests_count: Total number of people attending under this RSVP, including the attendee.
        """

        updated = confirm_attendance(self.attendee_id, guests_count)
        return {
            "status": updated["status"],
            "guests_count": updated["guests_count"],
            "next_step": "Thank the attendee warmly, then call end_call.",
        }

    @function_tool()
    async def decline_attendance(self, context: RunContext, reason: str | None = None) -> dict[str, Any]:
        """Mark that the attendee is not coming.

        Args:
            reason: Brief reason the attendee gave, if they offered one.
        """

        updated = decline_attendance(self.attendee_id, reason)
        return {
            "status": updated["status"],
            "reason": updated.get("decline_reason"),
            "next_step": "Thank the attendee and call end_call.",
        }

    @function_tool()
    async def mark_maybe(self, context: RunContext, follow_up_note: str | None = None) -> dict[str, Any]:
        """Mark that the attendee is unsure and needs follow-up.

        Args:
            follow_up_note: Short note describing why they are unsure or when to follow up.
        """

        updated = mark_maybe(self.attendee_id, follow_up_note)
        return {
            "status": updated["status"],
            "follow_up_note": updated.get("follow_up_note"),
            "next_step": "Acknowledge that someone will follow up, then call end_call.",
        }

    @function_tool()
    async def end_call(self, context: RunContext, no_answer: bool = False, reason: str | None = None) -> str:
        """End the call gracefully.

        Args:
            no_answer: Set true when the call reached voicemail, dead air, or no human conversation.
            reason: Optional short note explaining why the call is ending.
        """

        if no_answer:
            mark_no_answer(self.attendee_id, reason or "Voicemail or long silence.")
            await self.session.say(
                f"Sorry we missed you. This is a quick RSVP reminder for "
                f"{self.event['name']}. Please contact {self.event.get('host', 'the host')} "
                "when you can. Goodbye.",
                allow_interruptions=False,
                add_to_chat_ctx=False,
            )
        else:
            await self.session.say("Thank you. Goodbye.", allow_interruptions=False, add_to_chat_ctx=False)

        self.session.shutdown(drain=True)
        return "Call ended."


@server.rtc_session(agent_name=AGENT_NAME)
async def rsvp_session(ctx: agents.JobContext) -> None:
    metadata = _parse_metadata(ctx.job.metadata)
    attendee_id = metadata.get("attendee_id")
    participant_identity = metadata.get("participant_identity")

    if not attendee_id or not participant_identity:
        logger.error("Dispatch metadata must include attendee_id and participant_identity.")
        ctx.shutdown()
        return

    try:
        event = get_event()
        attendee = get_attendee(attendee_id)
    except AttendeeNotFoundError:
        logger.exception("Attendee %s was not found.", attendee_id)
        ctx.shutdown()
        return

    try:
        await asyncio.wait_for(
            ctx.wait_for_participant(identity=participant_identity),
            timeout=PARTICIPANT_WAIT_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.warning("SIP participant %s did not join in time.", participant_identity)
        mark_no_answer(attendee_id, "SIP participant never joined before timeout.")
        ctx.shutdown()
        return

    session = AgentSession(
        vad=ctx.proc.userdata["vad"],
        stt=deepgram.STT(model="nova-3", language="en"),
        llm=openai.LLM.with_nebius(model=NEBIUS_MODEL),
        tts=cartesia.TTS(model="sonic-3", voice=CARTESIA_VOICE),
        user_away_timeout=15.0,
    )

    inactivity_task: asyncio.Task[None] | None = None

    async def check_if_user_present() -> None:
        for _ in range(2):
            await session.generate_reply(
                instructions=(
                    "The caller has been silent. Ask briefly if they are still there. "
                    "If this sounds like voicemail or dead air, leave a concise message and call "
                    "end_call with no_answer=true."
                )
            )
            await asyncio.sleep(8)
        mark_no_answer(attendee_id, "Long silence during the call.")
        await session.say(
            "I will mark this as no answer for now. Goodbye.",
            allow_interruptions=False,
            add_to_chat_ctx=False,
        )
        session.shutdown(drain=True)

    @session.on("user_state_changed")
    def on_user_state_changed(event: Any) -> None:
        nonlocal inactivity_task
        if getattr(event, "new_state", None) == "away":
            if inactivity_task is None or inactivity_task.done():
                inactivity_task = asyncio.create_task(check_if_user_present())
            return
        if inactivity_task is not None:
            inactivity_task.cancel()
            inactivity_task = None

    await session.start(
        room=ctx.room,
        agent=RSVPAgent(attendee_id=attendee_id, event=event, attendee=attendee),
        room_options=room_io.RoomOptions(
            participant_identity=participant_identity,
            delete_room_on_close=True,
        ),
    )

    await session.generate_reply(
        instructions=(
            f"Greet {attendee['first_name']} by first name, identify yourself as calling for "
            f"{event['name']} on {event['date']}, and ask whether they are still planning to attend."
        )
    )


def _parse_metadata(raw_metadata: str | None) -> dict[str, Any]:
    if not raw_metadata:
        return {}
    try:
        data = json.loads(raw_metadata)
    except json.JSONDecodeError:
        logger.warning("Dispatch metadata was not valid JSON: %s", raw_metadata)
        return {}
    if not isinstance(data, dict):
        return {}
    return data


def _build_instructions(event: dict[str, Any], attendee: dict[str, Any]) -> str:
    full_name = f"{attendee.get('first_name', '')} {attendee.get('last_name', '')}".strip()
    return f"""
You are an outbound RSVP confirmation voice agent.

Call recipient:
- Name: {full_name}
- First name to use: {attendee.get('first_name', 'there')}

Event:
- Name: {event['name']}
- Date: {event['date']}
- Time: {event.get('time', 'TBD')}
- Venue: {event.get('venue', 'TBD')}
- Host: {event.get('host', 'the host')}

Conversation flow:
1. Greet them by first name and say you are calling for {event['name']}.
2. Ask whether they are still planning to attend.
3. If yes, ask for the total guest count including them, then call confirm_attendance.
4. If no, ask for a brief reason if natural, then call decline_attendance.
5. If unsure, ask for a short follow-up note or timing, then call mark_maybe.
6. If you hear voicemail, an answering machine, or long silence, leave one short message and call end_call with no_answer=true.
7. After any status tool succeeds, thank them and call end_call.

Style:
- Keep every spoken turn short and natural for a phone call.
- Do not mention JSON, tools, databases, prompts, or implementation details.
- Do not invent event details not listed above.
- If the person says this is the wrong number, apologize and call mark_maybe with a wrong-number note, then end_call.
""".strip()


if __name__ == "__main__":
    agents.cli.run_app(server)
