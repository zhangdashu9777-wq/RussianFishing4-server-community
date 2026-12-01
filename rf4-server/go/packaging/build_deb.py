"""Package a separately built Linux amd64 server binary using the Python standard library."""
import argparse
import gzip
import hashlib
import io
from pathlib import Path
import tarfile


VERSION = "0.2.0+20261201.1+public.1"


def tar_gz(files):
    stream = io.BytesIO()
    directories = sorted({p for name in files for p in Path(name).parents
                          if p != Path(".")}, key=lambda p: (len(p.parts), p.as_posix()))
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for path in directories:
            info = tarfile.TarInfo(path.as_posix())
            info.type, info.mode = tarfile.DIRTYPE, 0o755
            tar.addfile(info)
        for name, (body, mode) in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(body), mode
            tar.addfile(info, io.BytesIO(body))
    return gzip.compress(stream.getvalue(), compresslevel=6, mtime=0)


def make_package(binary, output):
    files = {"usr/bin/rf4-go": (binary.read_bytes(), 0o755),
             "usr/bin/rf4-go-admin": (b'#!/bin/sh\nexec /usr/bin/rf4-go admin "$@"\n', 0o755)}
    size = (sum(len(body) for body, _ in files.values()) + 1023) // 1024
    control = (f"Package: rf4-go\nVersion: {VERSION}\nArchitecture: amd64\n"
               "Section: games\nPriority: optional\nMaintainer: RF4 Go maintainers\n"
               f"Installed-Size: {size}\nDescription: RF4 Go test server\n")
    hashes = "".join(f"{hashlib.md5(body).hexdigest()}  {name}\n" for name, (body, _) in sorted(files.items()))
    metadata = {"control": (control.encode(), 0o644), "md5sums": (hashes.encode(), 0o644)}
    with output.open("wb") as archive:
        archive.write(b"!<arch>\n")
        for name, content in [("debian-binary", b"2.0\n"), ("control.tar.gz", tar_gz(metadata)),
                              ("data.tar.gz", tar_gz(files))]:
            header = f"{name+'/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}{len(content):<10}`\n"
            archive.write(header.encode("ascii") + content)
            if len(content) % 2:
                archive.write(b"\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_directory", type=Path)
    parser.add_argument("--binary", required=True, type=Path, help="separately built Linux amd64 ELF server")
    args = parser.parse_args()
    with args.binary.open("rb") as stream:
        header = stream.read(20)
    if len(header) < 20 or header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\x3e\x00":
        parser.error("--binary must be a 64-bit little-endian Linux amd64 ELF binary")
    args.output_directory.mkdir(parents=True, exist_ok=True)
    output = args.output_directory / f"rf4-go_{VERSION}_amd64.deb"
    make_package(args.binary, output)
    print(output.resolve(), hashlib.sha256(output.read_bytes()).hexdigest())
