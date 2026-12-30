# waypost-mashov

Standalone custom action plugin for [`waypost`](https://github.com/ronshapiro/waypost) built on [`pymashov`](https://github.com/t0mer/pymashov) for the Israeli **Mashov (משו״ב)** school portal.

## Actions Included

### 1. `mashov_sync` — Hourly Incremental Poller & Ishur Approval Handler

Polls Mashov on a configurable interval window (default: every 60 minutes, `08:00-21:00`, Sun–Fri), deduplicates against SQLite, and sends WhatsApp updates only for newly added or updated items:

- **Lesson summaries (*מה נלמד בשיעור*):** Polls hourly for newly entered lesson topics/summaries so you know what each child learned throughout the day.
- **Homework + Google Calendar:** Sends newly assigned homework to WhatsApp and automatically creates Google Calendar events via `gog`.
- **Ishurim (*אישורים* — permission forms & absence justifications):** Sends a WhatsApp prompt with details, a Mashov deep link, and a short tag (`[#abcdef]`). React with **👍** to approve directly in Mashov; the action reacts **✅** on success (or **❌** with error details).
- **Grades, Behavior/Attendance, and Mashov Mail:** Toggleable per rule via `feeds:`.

### 2. `mashov_morning_briefing` — Daily Morning Briefing

Runs once every school morning (default `07:00`, Sun–Fri) and sends today's timetable (with bell start/end times) and any homework due today for all configured children.

## Credentials (Cross-Platform)

Credentials can be provided via **environment variables** (Linux, macOS, Windows) or **macOS Keychain**:

1. **Environment variables** (checked first):
   ```bash
   export MASHOV_USERNAME="123456789"
   export MASHOV_PASSWORD="your-password"
   ```
2. **macOS Keychain** (automatic fallback on macOS):
   ```bash
   security add-generic-password -a "123456789" -s "mashov-credentials" -w "your-password"
   ```

## Discovering Student IDs & Probing Endpoints

```bash
# Print children's student_id GUIDs from Mashov login
waypost action-command mashov_sync discover --semel 123456

# Inspect raw JSON from any Mashov API endpoint
waypost action-command mashov_sync probe --semel 123456 /api/students/<STUDENT_ID>/homework
```

## Configuration in Waypost (`config.yaml`)

```yaml
plugins:
  - source: "git+https://github.com/ronshapiro/waypost-mashov.git"
    actions:
      - mashov_sync
      - mashov_morning_briefing

rules:
  - group_jid: "120363000000000000@g.us"
    actions:
      - mashov_sync:
          credentials:
            semel: "123456"
            username: "123456789"          # or omit and set MASHOV_USERNAME
            password_env: "MASHOV_PASSWORD"
            keychain_service: "mashov-credentials"
          students:
            - student_id: "00000000-0000-0000-0000-000000000001"
              name: "נועה"
          poll_window: "08:00-21:00"
          poll_interval_minutes: 60
          poll_days: ["sun", "mon", "tue", "wed", "thu", "fri"]
          seed_on_first_run: true
          feeds:
            homework: true
            lesson_summaries: true
            ishurim: true
            grades: true
            behavior: true
            messages: true
          homework_calendar:
            enabled: true
            default_start_time: "17:00"
            duration_minutes: 60
            reminder_minutes: 15
          ishur:
            enabled: true
            permission_forms: true
            absence_justifications: true
            allowed_approvers:
              - "+972501234567"

      - mashov_morning_briefing:
          credentials:
            semel: "123456"
            username: "123456789"
          students:
            - student_id: "00000000-0000-0000-0000-000000000001"
              name: "נועה"
          schedule_time: "07:00"
          days: ["sun", "mon", "tue", "wed", "thu", "fri"]
```

## Development

```bash
uv run ruff check
uv run ruff format --check
uv run pyright
uv run pytest
```
