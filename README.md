# LiveKit RSVP Confirmation Agent

An outbound voice agent that calls every pending event attendee, confirms whether they are still coming, captures the total guest count, and updates a JSON-backed RSVP database.

This project is built for real telephony workflows: LiveKit Agents orchestrates the voice session, LiveKit SIP places outbound PSTN calls, Deepgram streams speech-to-text, Nebius Token Factory provides the LLM through LiveKit's OpenAI-compatible plugin, Cartesia streams natural text-to-speech, and Silero handles VAD.

**Live website:** [https://tirth1263.github.io/livekit-rsvp-confirmation-agent/](https://tirth1263.github.io/livekit-rsvp-confirmation-agent/)

## What It Does

For an event in `data/event.json` and RSVP records in `data/attendees.json`:

1. `dispatch.py` finds every attendee with `"status": "pending"`.
2. For each attendee, it creates a LiveKit room, dispatches the RSVP agent into that room, and places an outbound SIP call.
3. `agent.py` waits for the SIP participant, greets the attendee, confirms attendance, asks for guest count when needed, and updates the JSON database through function tools.
4. Failed dials are retried until `MAX_ATTEMPTS`; after that, the attendee is marked `"no_answer"`.

## Architecture

```text
dispatch.py --> LiveKit Room <-- SIP outbound call --> attendee phone
      |              ^
      | create_dispatch
      v
 agent.py worker
      |-- Deepgram STT
      |-- Nebius LLM with tools
      |     |-- confirm_attendance
      |     |-- decline_attendance
      |     |-- mark_maybe
      |     `-- end_call
      |-- Cartesia TTS
      `-- Silero VAD
```

## Project Layout

| File | Role |
| --- | --- |
| `agent.py` | LiveKit worker with `RSVPAgent` and four function tools |
| `dispatch.py` | One-shot dispatcher that creates rooms, dispatches the agent, and places SIP calls |
| `tools.py` | Thread-safe JSON read/write helpers for the mock RSVP database |
| `data/event.json` | Event metadata such as name, date, venue, host, and reply contact |
| `data/attendees.json` | Mock RSVP database with `pending`, `confirmed`, `declined`, `maybe`, and `no_answer` statuses |
| `.env.example` | Required environment variables |
| `docs/` | Published GitHub Pages website |
| `tests/` | Unit tests for RSVP persistence behavior |

## Prerequisites

- Python 3.10+
- `uv` recommended, or `pip`
- A LiveKit Cloud project with `LIVEKIT_URL`, `LIVEKIT_API_KEY`, and `LIVEKIT_API_SECRET`
- A configured LiveKit outbound SIP trunk saved as `SIP_OUTBOUND_TRUNK_ID`
- API keys for Nebius, Deepgram, and Cartesia

## Setup

```bash
cp .env.example .env
# Fill in LiveKit, SIP, Nebius, Deepgram, and Cartesia values.
uv sync
```

If you do not use `uv`:

```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e .
```

Edit `data/event.json` with your real event details and `data/attendees.json` with attendee names and E.164 phone numbers such as `+14155550101`.

## Run

Start the worker in one terminal:

```bash
uv run python agent.py dev
```

Dial every pending attendee in another terminal:

```bash
uv run python dispatch.py
```

Dial one attendee for a safe test:

```bash
uv run python dispatch.py --id A1
```

Preview the call list without dialing:

```bash
uv run python dispatch.py --dry-run
```

## Conversation Script

The agent follows a short phone-first flow:

- Greet by first name and identify the event.
- Ask whether they are still planning to attend.
- If yes, confirm total guest count and call `confirm_attendance`.
- If no, ask for a brief reason and call `decline_attendance`.
- If unsure, save a follow-up note with `mark_maybe`.
- If voicemail or long silence is detected, leave a short message and call `end_call(no_answer=true)`.

## Customization

- Voice: change `CARTESIA_VOICE` in `.env`.
- LLM: change `NEBIUS_MODEL`, for example to another Nebius-hosted Llama model.
- Retry policy: tune `MAX_ATTEMPTS`.
- Real database: replace the JSON operations in `tools.py` with Eventbrite, HubSpot, Postgres, Airtable, or your event backend.
- Scheduling: run `dispatch.py` from cron, Celery beat, GitHub Actions, or your event-management workflow 24 hours before the event.

## Testing

```bash
python -m unittest discover -s tests
```

The included tests validate RSVP updates, no-answer handling, and retry filtering without requiring LiveKit credentials.

## Production Notes

- Use real phone numbers only with attendee consent and follow local telephony rules.
- Keep `.env` out of git; it is ignored by default.
- Use LiveKit Cloud logs and SIP provider logs together when debugging failed dials.
- The JSON backend is intentionally simple for demos. For concurrent production campaigns, use a real transactional database.

## License

MIT License. See `LICENSE` for details.
