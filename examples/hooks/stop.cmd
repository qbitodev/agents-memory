@echo off
rem agent-memory Stop hook (Windows): fires at session end and schedules consolidation.
rem
rem The payload ({"session_id": ...}) is read from stdin, so nothing has to be
rem quoted for cmd.exe. If your agent passes the payload as an argument instead,
rem call the CLI directly: memory hook stop --payload-json "<json>"
rem
rem Same capabilities on every OS; examples/hooks/stop.sh is the POSIX twin.
memory hook stop
