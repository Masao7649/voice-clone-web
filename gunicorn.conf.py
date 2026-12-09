# Gunicorn loads this file automatically from the working directory.
# (Railway keeps its own stored start command, so the flags in the
# Procfile alone do not take effect there — this file is what
# actually applies on Railway.)
#
# Why these values: a voice file uploaded from a phone on a slow
# connection can take over 30s just to arrive, and the default 30s
# worker timeout killed the request while Werkzeug was still reading
# the multipart body (Dec 2026). 300s gives slow uploads room.
# Threads (not extra workers) give concurrency: the cloned-voice
# sessions live in this process's memory, so there must be exactly
# ONE worker process — a second worker would not see the session
# created by the first, and "Đọc văn bản" would fail.

timeout = 300
workers = 1
threads = 4
