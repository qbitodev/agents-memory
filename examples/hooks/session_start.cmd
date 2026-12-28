@echo off
rem agent-memory SessionStart hook (Windows): build and inject the session-start bundle.
rem
rem The payload is read from stdin, so nothing has to be quoted for cmd.exe.
memory hook session-start
