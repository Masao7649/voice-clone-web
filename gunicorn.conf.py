# Gunicorn loads this file automatically from the working directory.
# (Railway keeps its own stored start command, so the flags in the
# Procfile alone do not take effect there — this file is what
# actually applies on Railway.)
#
# Why these values: a voice file uploaded from a phone on a slow
# connection can take over 30s just to arrive, and the default 30s
# worker timeout killed the request while Werkzeug was still reading
# the multipart body (Dec 2026). 300s gives slow uploads room.
# 2 workers x 4 threads keep the page responsive while a clone runs.

timeout = 300
workers = 2
threads = 4
