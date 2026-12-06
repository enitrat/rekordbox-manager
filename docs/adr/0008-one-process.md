# Talk to Rekordbox and providers in-process

pyrekordbox (with sqlcipher3 wheels), yt-dlp, and spotDL are ordinary dependencies of rbx, imported only by the commands that need them. The first release provisioned a separate virtual environment and exchanged JSON with worker scripts, which required `setup --install`, a Homebrew fallback for SQLCipher, and a journal to recover from lost worker responses. One process lets Rekordbox reads and writes share a session: rbx plans the change, touches nothing when nothing differs, and needs Rekordbox closed only when it writes.
