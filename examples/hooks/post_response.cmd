@echo off
rem agent-memory PostResponse hook (Windows): fires after each agent response.
rem
rem The payload is read from stdin, so nothing has to be quoted for cmd.exe.
memory hook post-response
