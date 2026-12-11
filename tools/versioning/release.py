
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode


ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "dist"

VALID_TYPES = {"patch", "minor", "major"}
TYPE_PRIORITY = {"patch": 1, "minor": 2, "major": 3}


def git(*args, check=True):
    result = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        text=True,
        capture_output=True
    )

    if check and result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "Git command failed")

    return result.stdout.strip()


def output(name, value):
    path = os.environ.get("GITHUB_OUTPUT")

    if path:
        with open(path, "a", encoding="utf-8") as file:
            file.write(f"{name}={value}\n")

    print(f"{name}={value}")


def latest_version():
    tags = git("tag", "--list", "v[0-9]*", "--sort=-version:refname").splitlines()

    for tag in tags:
        match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", tag)

        if match:
            return tuple(map(int, match.groups())), tag

    raise RuntimeError("No valid version tag found. Expected v1.0.0.")


def calculate_version(current, change_type):
    major, minor, patch = current

    if change_type == "major":
        return major + 1, 0, 0

    if change_type == "minor":
        return major, minor + 1, 0

    return major, minor, patch + 1


def get_release_info():
    current, tag = latest_version()

    target = os.environ.get("GITHUB_SHA") or git("rev-parse", "HEAD")

    commits = git(
        "rev-list",
        "--reverse",
        f"{tag}..{target}"
    ).splitlines()

    if not commits:
        return None, ".".join(map(str, current))

    highest_type = None

    for commit in commits:
        note = git(
            "notes",
            "--ref=release-type",
            "show",
            commit,
            check=False
        ).strip()

        if note not in VALID_TYPES:
            raise RuntimeError(
                f"Commit {commit} has missing or invalid release metadata: {note!r}"
            )

        if (
            highest_type is None
            or TYPE_PRIORITY[note] > TYPE_PRIORITY[highest_type]
        ):
            highest_type = note

    version = calculate_version(current, highest_type)

    return highest_type, ".".join(map(str, version))


def versioned_url(value, version):
    value = value.strip()

    if (
        not value
        or value.startswith(("#", "data:", "blob:", "javascript:", "mailto:", "tel:"))
    ):
        return value

    parsed = urlsplit(value)

    if parsed.scheme or parsed.netloc:
        return value

    if not parsed.path:
        return value

    query = [
        (key, val)
        for key, val in parse_qsl(parsed.query, keep_blank_values=True)
        if key != "v"
    ]

    query.append(("v", version))

    return urlunsplit((
        parsed.scheme,
        parsed.netloc,
        parsed.path,
        urlencode(query),
        parsed.fragment
    ))


ATTR_PATTERN = re.compile(
    r'(?P<name>src|href|poster|srcset)\s*=\s*(?P<quote>["\'])(?P<value>.*?)(?P=quote)',
    re.IGNORECASE | re.DOTALL
)


def rewrite_srcset(value, version):
    parts = []

    for item in value.split(","):
        item = item.strip()

        if not item:
            continue

        pieces = item.split()

        pieces[0] = versioned_url(pieces[0], version)
        parts.append(" ".join(pieces))

    return ", ".join(parts)


def rewrite_tag(match, version):
    tag = match.group(0)

    tag_name_match = re.match(r"<\s*([a-zA-Z0-9]+)", tag)

    if not tag_name_match:
        return tag

    tag_name = tag_name_match.group(1).lower()

    def replace_attr(attr_match):
        name = attr_match.group("name").lower()
        value = attr_match.group("value")
        quote = attr_match.group("quote")

        if name == "srcset":
            value = rewrite_srcset(value, version)

        elif name == "src":
            if tag_name not in {
                "script", "img", "source", "video",
                "audio", "iframe", "embed", "track", "input"
            }:
                return attr_match.group(0)

            value = versioned_url(value, version)

        elif name == "poster":
            if tag_name != "video":
                return attr_match.group(0)

            value = versioned_url(value, version)

        elif name == "href":
            if tag_name != "link":
                return attr_match.group(0)

            rel = re.search(
                r'\brel\s*=\s*["\']([^"\']+)["\']',
                tag,
                re.IGNORECASE
            )

            if not rel:
                return attr_match.group(0)

            allowed = {
                "stylesheet", "icon", "preload",
                "modulepreload", "manifest"
            }

            if not allowed.intersection(rel.group(1).lower().split()):
                return attr_match.group(0)

            value = versioned_url(value, version)

        return (
            f'{name}={quote}{value}{quote}'
        )

    return ATTR_PATTERN.sub(replace_attr, tag)


def rewrite_html(content, version):
    return re.sub(
        r"<[^>]+>",
        lambda match: rewrite_tag(match, version),
        content
    )


CSS_URL_PATTERN = re.compile(
    r'url\(\s*(["\']?)(.*?)\1\s*\)',
    re.IGNORECASE
)

CSS_IMPORT_PATTERN = re.compile(
    r'(@import\s+)(["\'])(.*?)\2',
    re.IGNORECASE
)


def rewrite_css(content, version):
    def replace_url(match):
        quote = match.group(1)
        url = match.group(2).strip()

        return f"url({quote}{versioned_url(url, version)}{quote})"

    content = CSS_URL_PATTERN.sub(replace_url, content)

    def replace_import(match):
        return (
            match.group(1)
            + match.group(2)
            + versioned_url(match.group(3), version)
            + match.group(2)
        )

    return CSS_IMPORT_PATTERN.sub(replace_import, content)


def build(version):
    if DIST.exists():
        shutil.rmtree(DIST)

    DIST.mkdir(parents=True)

    tracked = git("ls-files", "-z").split("\0")

    for name in tracked:
        if not name:
            continue

        source = ROOT / name

        if not source.is_file():
            continue

        relative = Path(name)

        if relative.parts[0] in {".github", "tools", ".git"}:
            continue

        if relative.name.lower() in {
            "readme.md", ".gitignore", ".gitattributes"
        }:
            continue

        destination = DIST / relative
        destination.parent.mkdir(parents=True, exist_ok=True)

        shutil.copy2(source, destination)

    for path in DIST.rglob("*"):
        if not path.is_file():
            continue

        suffix = path.suffix.lower()

        if suffix not in {".html", ".htm", ".css"}:
            continue

        content = path.read_text(encoding="utf-8")

        if suffix in {".html", ".htm"}:
            content = rewrite_html(content, version)
        else:
            content = rewrite_css(content, version)

        path.write_text(content, encoding="utf-8")

    (DIST / "version.json").write_text(
        f'{{"version":"{version}"}}',
        encoding="utf-8"
    )


def create_tag(version):
    tag = f"v{version}"
    target = os.environ.get("GITHUB_SHA") or git("rev-parse", "HEAD")

    existing = git(
        "rev-parse",
        "--verify",
        f"refs/tags/{tag}^{{}}",
        check=False
    )

    if existing:
        if existing != target:
            raise RuntimeError(
                f"Tag {tag} already exists on another commit."
            )

        print(f"Tag {tag} already exists.")
        return

    git("tag", "-a", tag, target, "-m", f"Release {tag}")
    git("push", "origin", tag)

    print(f"Created and pushed {tag}")


def main():
    if len(sys.argv) != 2:
        raise RuntimeError("Expected build or tag argument.")

    action = sys.argv[1]

    if action == "build":
        change_type, version = get_release_info()

        if change_type is None:
            output("release", "false")
            output("version", version)
            print("No unreleased commits.")
            return

        build(version)

        output("release", "true")
        output("version", version)

        print(f"Release type: {change_type}")
        print(f"Version: {version}")

    elif action == "tag":
        version = os.environ.get("RELEASE_VERSION")

        if not version:
            raise RuntimeError("RELEASE_VERSION is missing.")

        create_tag(version)

    else:
        raise RuntimeError(f"Unknown action: {action}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
