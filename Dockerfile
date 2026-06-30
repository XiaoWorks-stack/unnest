FROM python:3.12-slim

# Extraction tools:
#   7zip      : modern 7z (23.x) with built-in RAR/RAR5, zip, tar, gz, bz2, xz codecs
#   unrar-free: fallback RAR extractor (free software, covers most RAR files)
#   tar/gzip/bzip2/xz-utils: base tar-family tools
# Note: the old p7zip-full / p7zip-rar are transitional packages on recent
# Debian, so we install 7zip directly.
RUN apt-get update && apt-get install -y --no-install-recommends \
        7zip \
        unrar-free \
        tar \
        gzip \
        bzip2 \
        xz-utils \
    && rm -rf /var/lib/apt/lists/* \
    # The new package ships the command as 7zz; symlink 7z for compatibility.
    && ( command -v 7z >/dev/null 2>&1 || ln -s "$(command -v 7zz)" /usr/local/bin/7z )

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY templates ./templates

ENV DATA_ROOT=/data
ENV CONFIG_DIR=/config
EXPOSE 8000

# /config persists the password book
VOLUME ["/config"]

CMD ["python", "app.py"]
