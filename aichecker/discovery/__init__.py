"""Same-machine discovery.

Three independent lanes, all read-only:

1. **Port scan** on localhost (candidate list by default, optionally full
   1–65535) followed by HTTP fingerprint probes that identify new-api /
   one-api / sub2api and their versions.
2. **Local file scan**: locate panel SQLite databases, ``.env`` files
   (``SQL_DSN``, ``SESSION_SECRET``), ``docker-compose.yml`` and Docker
   labels/volumes, so channels and credentials can be read directly from
   the panel's own data when the HTTP API is not reachable.
3. **Docker / process inspection**: ``docker ps`` + ``docker inspect`` for
   container→port→volume mappings; process command lines for panel
   binaries.

Nothing here writes to the panels or their databases (SQLite is opened
read-only via URI mode).
"""
