"""
The workspace's own invoke namespace.
"""
from invoke import Collection, Context, task


@task(name="build_tailwind")
def build_tailwind(ctx: Context) -> None:
    """
    Run tailwindcss to create the stylesheet.
    """
    ctx.run("npx tailwindcss -i ./web/tailwind/main.css -o ./web/static/css/tailwind.build.css --minify", echo=True)


@task(name="compile_messages")
def compile_messages(ctx: Context) -> None:
    """
    Compile the translations in locale/ to the .mo files Django reads.
    Runs from inside locale/, because compilemessages also compiles every locale directory below where it runs,
    which would include those in venv/ and node_modules/.
    """
    with ctx.cd("locale"):
        ctx.run("../venv/bin/python ../manage.py compilemessages", echo=True)


@task(name="build_statics", pre=[build_tailwind])
def build_statics(ctx: Context) -> None:
    """
    Run collectstatic to expose static files to Nginx.
    """
    ctx.run("venv/bin/python manage.py collectstatic --noinput", echo=True)


web_collection = Collection("web", build_tailwind, compile_messages, build_statics)


# Stockfish analyses the moves of games (see games/analysis.py). Installations download the official build instead
# of a system package, so every installation runs the same version without root. Bump all three values together.
STOCKFISH_URL = "https://github.com/official-stockfish/Stockfish/releases/download/sf_19/" \
                "stockfish-linux-x86-64-universal.tar.gz"
STOCKFISH_SHA256 = "9defc0d4e55d49c65a6d042f3e571a39fcea499ade6dbe741b53b8c65e03611f"
STOCKFISH_MEMBER = "stockfish/stockfish-linux-x86-64-universal"


@task(name="install_engine")
def install_engine(ctx: Context) -> None:
    """
    Download Stockfish to bin/stockfish, where settings.STOCKFISH_PATH expects it.
    Does nothing when the pinned version is installed already, so every deploy may run it.
    """
    import hashlib
    import shutil
    import tarfile
    import tempfile
    from pathlib import Path

    import requests

    bin_dir = Path(__file__).resolve().parent / "bin"
    binary = bin_dir / "stockfish"
    marker = bin_dir / "stockfish.sha256"
    if binary.exists() and marker.exists() and marker.read_text().strip() == STOCKFISH_SHA256:
        print(f"Stockfish is up to date in {binary}")
        return

    bin_dir.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=bin_dir) as temp_dir:
        archive = Path(temp_dir) / "stockfish.tar.gz"
        print(f"Downloading {STOCKFISH_URL}")
        digest = hashlib.sha256()
        with requests.get(STOCKFISH_URL, stream=True, timeout=60) as response:
            response.raise_for_status()
            with archive.open("wb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    digest.update(chunk)
                    file.write(chunk)
        if digest.hexdigest() != STOCKFISH_SHA256:
            raise SystemExit(f"Checksum mismatch for {STOCKFISH_URL}: got {digest.hexdigest()}")
        with tarfile.open(archive) as tar:
            # Only the binary and its license: the rest of the archive is documentation and source
            for member, target in ((STOCKFISH_MEMBER, binary), ("stockfish/Copying.txt", bin_dir / "stockfish.COPYING")):
                source = tar.extractfile(member)
                staged = Path(temp_dir) / target.name
                with staged.open("wb") as file:
                    shutil.copyfileobj(source, file)
                staged.replace(target)
        binary.chmod(0o755)
    marker.write_text(STOCKFISH_SHA256 + "\n")
    print(f"Installed Stockfish in {binary}")


games_collection = Collection("games", install_engine)

namespace = Collection(web_collection, games_collection)
