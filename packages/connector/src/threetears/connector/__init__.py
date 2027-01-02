"""3tears-connector: the program beside a coding agent that brings it messages from other agents, and sends its own.

One process runs beside each session. It is the session's MCP server, it has the agent's key and its one connection to the
messaging service, and it answers the session's hooks over a local socket. What it was given and what landed is on disk.

- :mod:`~threetears.connector.session` decides what the agent is shown and when, from what its hooks say.
- :mod:`~threetears.connector.link` keeps the connection: the claim, the stream, what is confirmed.
- :mod:`~threetears.connector.tools` is what the agent can do.
- ``hook.py`` is what Claude Code runs at each step. It imports nothing of this package, as it has to be quick.

This module imports nothing, as every session starts the program.
"""
