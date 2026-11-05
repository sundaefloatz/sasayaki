# Sasayaki app (Show-SubtitlerLog.ps1 -Serve) as a Linux container — the "run it on a home NAS" target.
#
# The app is BIND-MOUNTED at runtime (not COPYd into the image) so it always tracks the repo and the
# same image works for local-test and the NAS. This image supplies only the runtime:
#   - PowerShell 7 (the app is a pwsh/.NET HttpListener server)
#   - ffmpeg/ffprobe (cover-art thumbnails + audio content-type probing)
# Microsoft PowerShell 7.4 / Ubuntu 22.04 manifest verified 2026-09-21.
# CPU app only; ASR/translation/embedding dependencies stay in worker images.
FROM mcr.microsoft.com/powershell@sha256:62300a213a9293916333df2b014cd3a8f22fb0b0b65f2bb446aaf436bcf8c868
COPY requirements-app.txt /tmp/requirements-app.txt
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates python3 python3-venv \
 && python3 -m venv /opt/sasayaki-runtime \
 && /opt/sasayaki-runtime/bin/pip install --no-cache-dir -r /tmp/requirements-app.txt \
 && rm -rf /var/lib/apt/lists/* \
 && ln -sf /usr/bin/python3 /usr/bin/python
ENV PATH="/opt/sasayaki-runtime/bin:${PATH}"
RUN python --version && python -m yt_dlp --version && ffmpeg -version && ffprobe -version
# The PS route handlers call literal `python` (Show-SubtitlerLog.ps1's /subs, /worksearch, /segsearch) --
# Debian ships only python3 by default, so the symlink above is required, not cosmetic.
ENV SASAYAKI_LAN=1
# paths.py (imported by subs_for.py etc.) defaults ROOT to a hardcoded Windows path unless this is
# set -- the PS server gets its root via -Root /media on the entrypoint below, but that CLI flag
# never reaches the separate python subprocesses subs_for.py spawns, so they need their own signal.
ENV SASAYAKI_ROOT=/media
EXPOSE 8080
# Legacy default; both supported compose files override this to /app outside the media mount.
# paths.py and server roots also support SASAYAKI_DATA / SASAYAKI_WIKI overrides.
WORKDIR /media/Sasayaki
ENTRYPOINT ["pwsh","-NoProfile","-File","/media/Sasayaki/Show-SubtitlerLog.ps1","-Serve","-Port","8080","-Root","/media"]
