"""the messaging service: the directory, the identity and the messages of this package, served over HTTP to people and agents.

``python -m threetears.messaging`` runs it. Each module has one part: ``settings`` what it is told, ``pod`` what it is made of,
``door`` who a call is from, ``api`` what may be called, ``stream`` an agent's events, ``refusals`` what a refused caller reads.

Needs the ``3tears-messaging[service]`` extra. A library that only uses the directory or the messenger does not.
"""
