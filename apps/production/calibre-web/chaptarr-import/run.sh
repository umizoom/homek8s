#!/usr/bin/with-contenv bash
# LinuxServer custom service: keeps the importer running next to Calibre-Web.
exec s6-setuidgid abc /lsiopy/bin/python3 -u /opt/chaptarr-import/chaptarr_import.py
