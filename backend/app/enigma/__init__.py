"""EnIGMA: a CTF-solving agent loop (SWE-agent v0.7 CTF mode prompts) with a Docker sandbox.

The engine in `agent.py` is deliberately dependency-free (standard library only): the same file is executed inside the
panel's worker container for the local host and copied to a Strix runner host over SSH when that runner is provisioned.
It speaks plain OpenAI-compatible chat completions and streams newline-delimited JSON events on stdout.
"""
