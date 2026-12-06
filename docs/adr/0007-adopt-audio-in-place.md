# Adopt existing audio in place

A library track records one audio file: the file Rekordbox plays. Downloads and imports live in content-addressed managed storage; tracks adopted from Rekordbox stay where Rekordbox has them, recorded by hash and absolute path. This avoids a second copy of every adopted file and removes the need to track two locations per track. A deleted original is then lost locally; backups still copy it, restore relocates it into the library, and `rbx prune` removes managed copies made by the first release.
