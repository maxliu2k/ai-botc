from pathlib import Path
import requests
import re

# Blood on the Clocktower Wiki
WIKI = "https://wiki.bloodontheclocktower.com"

# Put the script in your project root:
# ai-botc/
#   download_botc_icons.py
#   assets/
#
# It will create:
#   assets/empath_g.webp
#   assets/scarletwoman_e.webp
#   etc.

ASSETS_DIR = Path(__file__).resolve().parent / "assets"
ASSETS_DIR.mkdir(parents=True, exist_ok=True)

# Your current Trouble Brewing roster.
ROLES = {
    "empath": "g",
    "librarian": "g",
    "washerwoman": "g",
    "chef": "g",
    "fortuneteller": "g",
    "investigator": "g",
    "monk": "g",
    "undertaker": "g",
    "virgin": "g",
    "slayer": "g",
    "mayor": "g",
    "ravenkeeper": "g",
    "soldier": "g",
    "butler": "g",
    "drunk": "g",
    "recluse": "g",

    "scarletwoman": "e",
    "poisoner": "e",
    "imp": "e",
    "baron": "e",
    "spy": "e",

    "saint": "g",
}

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/151.0 Safari/537.36"
    )
})


def wiki_image_url(role: str) -> str:
    """
    Resolve a wiki File page into the actual uploaded image URL.

    Example:
        https://wiki.bloodontheclocktower.com/File:Icon_imp.png
    """
    page_url = f"{WIKI}/File:Icon_{role}.png"

    r = SESSION.get(page_url, timeout=20)
    r.raise_for_status()

    # MediaWiki's actual image is normally inside:
    # <a class="internal"... href=".../images/.../Icon_imp.png">
    #
    # We extract the first href pointing at Icon_<role>.png.
    pattern = re.compile(
        rf'href="([^"]*/Icon_{re.escape(role)}\.png)"',
        re.IGNORECASE,
    )

    match = pattern.search(r.text)

    if not match:
        raise RuntimeError(
            f"Could not find the image URL on the wiki page: {page_url}"
        )

    url = match.group(1)

    # HTML may contain an absolute or relative URL.
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = WIKI + url
    elif not url.startswith("http://") and not url.startswith("https://"):
        url = WIKI + "/" + url.lstrip("/")

    return url


def download_role(role: str, alignment: str):
    output = ASSETS_DIR / f"{role}_{alignment}.webp"

    if output.exists() and output.stat().st_size > 0:
        print(f"[SKIP] {output.name}")
        return

    print(f"[INFO] Resolving {role}...")

    image_url = wiki_image_url(role)

    print(f"       {image_url}")

    r = SESSION.get(image_url, timeout=30)
    r.raise_for_status()

    content_type = r.headers.get("content-type", "").lower()

    if "image" not in content_type:
        raise RuntimeError(
            f"Wiki returned non-image data for {role}: {content_type}"
        )

    # The wiki images are PNGs, while your existing HTML expects WEBP.
    #
    # Pillow converts them automatically.
    try:
        from PIL import Image
        from io import BytesIO

        image = Image.open(BytesIO(r.content))
        image.load()

        image.save(
            output,
            format="WEBP",
            lossless=True,
            method=6,
        )

    except ImportError:
        raise RuntimeError(
            "Pillow is required for PNG -> WEBP conversion.\n"
            "Install it with:\n"
            "    py -3.13 -m pip install pillow"
        )

    print(f"[ OK ] {output.name}")


def main():
    print("Blood on the Clocktower Wiki icon downloader")
    print("=" * 50)

    failed = []

    for role, alignment in ROLES.items():
        try:
            download_role(role, alignment)
        except Exception as e:
            failed.append((role, str(e)))
            print(f"[FAIL] {role}: {e}")

    print()
    print("=" * 50)

    if failed:
        print("Failed downloads:")
        for role, error in failed:
            print(f"  {role}: {error}")
        return 1

    print("All BOTC icons downloaded successfully.")
    print(f"Saved to: {ASSETS_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())