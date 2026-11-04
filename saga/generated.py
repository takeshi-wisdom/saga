"""Generated-file detection: the files GitHub collapses in a pull request's diff.

GitHub decides with Linguist. A ``linguist-generated`` attribute in the repo's
``.gitattributes`` decides outright — set (or any value but ``false``) means
generated; unset (``-linguist-generated``) or ``false`` means not. Only when it
is unspecified do Linguist's built-in rules run (``linguist_generated``): some
look at the path alone, the rest at the file's first 128 KiB.

``linguist_generated`` is a port of ``lib/linguist/generated.rb`` at
github-linguist/linguist@767853446a77. Keep it a port — one function per
Linguist method, under its name — so it can be re-synced by reading upstream's
diff. Where Ruby would index past the end of ``lines`` (``nil``), ``_Blob.line``
returns ``""``, which no rule matches.
"""

from __future__ import annotations

import os
import posixpath
import re
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from .model import SagaError

# LazyBlob::MAX_SIZE — Linguist reads at most this much of a blob.
_MAX_SIZE = 128 * 1024

# Reads files at the head commit: path → at most *limit* bytes of its contents
# (all of them for None), or None when the path is not a file there (deleted,
# absent, binary on GitHub).
ReadHead = Callable[[list[str], int | None], dict[str, bytes | None]]


class _Blob:
    """Linguist's view of a file: its path, extension, data and lines."""

    def __init__(self, name: str, data: bytes | None) -> None:
        self.name = name
        self.extname = posixpath.splitext(posixpath.basename(name))[1]
        self.data = (
            data[:_MAX_SIZE].decode("utf-8", errors="replace")
            if data is not None
            else None
        )
        # Ruby's data.split("\n", -1): trailing empties kept, but "" → [].
        self.lines = self.data.split("\n") if self.data else []

    def line(self, i: int) -> str:
        return self.lines[i] if -len(self.lines) <= i < len(self.lines) else ""


# --- path-only rules ---------------------------------------------------------
# Each is Linguist's ``!!name.match(/…/)``: an unanchored search of the path.

_PATH_RULES = [
    re.compile(p, flags)
    for p, flags in [
        (r"(?:^|/)\.idea/", 0),  # intellij_file?
        (r"(^Pods|/Pods)/", 0),  # cocoapods?
        (r"(^|/)Carthage/Build/", 0),  # carthage_build?
        (r"__generated__/", 0),  # generated_graphql_relay?
        (r"\.designer\.(cs|vb)$", re.I),  # generated_net_designer_file?
        (r"\.feature\.cs$", re.I),  # generated_net_specflow_feature_file?
        (r"composer\.lock", 0),  # composer_lock?
        (r"Cargo\.lock", 0),  # cargo_lock?
        (r"Cargo\.toml\.orig", 0),  # cargo_orig?
        (r"deno\.lock", 0),  # deno_lock?
        (r"(^|/)flake\.lock$", 0),  # flake_lock?
        (r"(^|/)MODULE\.bazel\.lock$", 0),  # bazel_lock?
        (r"node_modules/", 0),  # node_modules?
        (  # go_vendor?
            r"vendor/((?!-)[-0-9A-Za-z]+(?<!-)\.)+(com|edu|gov|in|me|net|org|fm|io)",
            0,
        ),
        (r"(Gopkg|glide)\.lock", 0),  # go_lock?
        (r"Package\.resolved", 0),  # package_resolved?
        (r"poetry\.lock", 0),  # poetry_lock?
        (r"pdm\.lock", 0),  # pdm_lock?
        (r"uv\.lock", 0),  # uv_lock?
        (r"pixi\.lock", 0),  # pixi_lock?
        (r"(^|/)(\w+\.)?esy.lock$", 0),  # esy_lock?
        (r"npm-shrinkwrap\.json|package-lock\.json", 0),  # npm_shrinkwrap_or_…
        (r"pnpm-lock\.yaml", 0),  # pnpm_lock?
        (r"(?:^|/)bun\.lockb?$", 0),  # bun_lock?
        (r"(?:^|/)\.terraform\.lock\.hcl$", 0),  # terraform_lock?
        (r"(^|/)\.pnp\..*$", 0),  # generated_yarn_plugnplay?
        (r"Godeps/", 0),  # godeps?
        (r".\.zep\.(?:c|h|php)$", 0),  # generated_by_zephir?
        (r"(?:^|/)htmlcov/", 0),  # htmlcov?
        (r"Pipfile\.lock", 0),  # pipenv_lock?
        (r"(?:^|/)gradlew(?:\.bat)?$", re.I),  # gradle_wrapper?
        (r"(?:^|/)mvnw(?:\.cmd)?$", re.I),  # maven_wrapper?
        (r"(?:^|/)mise(?:\.[^/]+)?\.lock$", 0),  # mise_lock?
        (r"(?:^|/)\.secrets\.baseline$", 0),  # secrets_baseline?
        (r"(?:^|/)(Julia)?Manifest(-v\d+\.\d+)?\.toml$", 0),  # julia_manifest?
        (r"_tlb\.pas$", re.I),  # generated_pascal_tlb?
        (r"(?:^|/)\.sqlx/query-[a-f\d]{64}\.json$", 0),  # generated_sqlx_query?
    ]
]


def xcode_file(b: _Blob) -> bool:
    return b.extname in (".nib", ".xcworkspacedata", ".xcuserstate")


# --- content rules -------------------------------------------------------------


def _maybe_minified(b: _Blob) -> bool:
    return b.extname.lower() in (".js", ".css")


def minified_files(b: _Blob) -> bool:
    if _maybe_minified(b) and b.lines:
        return sum(len(line) for line in b.lines) // len(b.lines) > 110
    return False


def has_source_map(b: _Blob) -> bool:
    if not _maybe_minified(b):
        return False
    return any(
        re.search(r"^/[*/][#@] source(?:Mapping)?URL|sourceURL=", line)
        for line in b.lines[-2:]
    )


def source_map(b: _Blob) -> bool:
    if b.extname.lower() != ".map":
        return False
    return bool(
        re.search(r"(\.css|\.js)\.map$", b.name, re.I)
        or re.search(r'^\{"version":\d+,', b.line(0))
        or re.search(r"^/\*\* Begin line maps\. \*\*/\{", b.line(0))
    )


def compiled_coffeescript(b: _Blob) -> bool:
    if b.extname != ".js":
        return False
    if re.search(r"^// Generated by ", b.line(0)):
        return True
    if (
        b.line(0) == "(function() {"
        and b.line(-2) == "}).call(this);"
        and b.line(-1) == ""
    ):
        score = 0
        for line in b.lines:
            if "var " in line:
                score += len(re.findall(r"(_fn|_i|_len|_ref|_results)", line))
                score += 3 * len(
                    re.findall(r"(__bind|__extends|__hasProp|__indexOf|__slice)", line)
                )
        return score >= 3
    return False


def generated_net_docfile(b: _Blob) -> bool:
    if b.extname.lower() != ".xml" or not len(b.lines) > 3:
        return False
    return "<doc>" in b.line(1) and "<assembly>" in b.line(2) and "</doc>" in b.line(-2)


def generated_parser(b: _Blob) -> bool:
    if b.extname != ".js":
        return False
    return bool(
        re.search(
            r"^(?:[^/]|/[^*])*/\*(?:[^*]|\*[^/])*Generated by PEG.js",
            "".join(b.lines[0:5]),
        )
    )


def generated_postscript(b: _Blob) -> bool:
    if b.extname not in (".ps", ".eps", ".pfa"):
        return False
    if b.data and re.search(
        r"^\s*(?:currentfile eexec\s+|/sfnts\s+\[\s<)", b.data, re.M
    ):
        return True
    creator = next((ln for ln in b.lines[0:10] if ln.startswith("%%Creator: ")), None)
    if creator is None:
        return False
    if re.search(r"[0-9]|draw|mpage|ImageMagick|inkscape|MATLAB", creator) or re.search(
        r"PCBNEW|pnmtops|\(Unknown\)|Serif Affinity|Filterimage -tops", creator
    ):
        return True
    return "EAGLE" in creator and any(
        ln.startswith("%%Title: EAGLE Drawing ") for ln in b.lines[0:5]
    )


def generated_go(b: _Blob) -> bool:
    if b.extname != ".go" or not len(b.lines) > 1:
        return False
    return any(ln.startswith("// Code generated ") for ln in b.lines[:40])


def generated_protocol_buffer_from_go(b: _Blob) -> bool:
    if b.extname != ".proto" or not len(b.lines) > 1:
        return False
    return any(
        "This file was autogenerated by go-to-protobuf" in ln for ln in b.lines[:20]
    )


_PROTOBUF_EXTENSIONS = (".py", ".java", ".h", ".cc", ".cpp", ".m", ".rb", ".php")


def generated_protocol_buffer(b: _Blob) -> bool:
    if b.extname not in _PROTOBUF_EXTENSIONS or not len(b.lines) > 1:
        return False
    return any(
        "Generated by the protocol buffer compiler.  DO NOT EDIT!" in ln
        for ln in b.lines[:3]
    )


def generated_javascript_protocol_buffer(b: _Blob) -> bool:
    if b.extname != ".js" or not len(b.lines) > 6:
        return False
    return "GENERATED CODE -- DO NOT EDIT!" in b.line(5)


def generated_typescript_protocol_buffer(b: _Blob) -> bool:
    if b.extname != ".ts" or not len(b.lines) > 4:
        return False
    return "Code generated by protoc-gen-ts_proto. DO NOT EDIT." in b.line(0)


def generated_twirp_ruby(b: _Blob) -> bool:
    if b.extname != ".rb" or not len(b.lines) > 1:
        return False
    return any(
        "Code generated by protoc-gen-twirp_ruby" in ln and "DO NOT EDIT." in ln
        for ln in b.lines[:3]
    )


_APACHE_THRIFT_EXTENSIONS = (
    *(".rb", ".py", ".go", ".js", ".m"),
    *(".java", ".h", ".cc", ".cpp", ".php"),
)


def generated_apache_thrift(b: _Blob) -> bool:
    if b.extname not in _APACHE_THRIFT_EXTENSIONS:
        return False
    return any("Autogenerated by Thrift Compiler" in ln for ln in b.lines[:6])


def generated_jni_header(b: _Blob) -> bool:
    if b.extname != ".h" or not len(b.lines) > 2:
        return False
    return "/* DO NOT EDIT THIS FILE - it is machine generated */" in b.line(
        0
    ) and "#include <jni.h>" in b.line(1)


def vcr_cassette(b: _Blob) -> bool:
    if b.extname != ".yml" or not len(b.lines) > 2:
        return False
    return "recorded_with: VCR" in b.line(-2)


def generated_antlr(b: _Blob) -> bool:
    if b.extname != ".g" or not len(b.lines) > 2:
        return False
    return "generated by Xtest" in b.line(1)


def compiled_cython_file(b: _Blob) -> bool:
    if b.extname not in (".c", ".cpp") or not len(b.lines) > 1:
        return False
    return "Generated by Cython" in b.line(0)


def generated_module(b: _Blob) -> bool:
    if b.extname != ".mod" or not len(b.lines) > 1:
        return False
    return "PCBNEW-LibModule-V" in b.line(0) or "GFORTRAN module version '" in b.line(0)


def generated_unity3d_meta(b: _Blob) -> bool:
    if b.extname != ".meta" or not len(b.lines) > 1:
        return False
    return "fileFormatVersion: " in b.line(0)


def generated_racc(b: _Blob) -> bool:
    if b.extname != ".rb" or not len(b.lines) > 2:
        return False
    return b.line(2).startswith("# This file is automatically generated by Racc")


def generated_jflex(b: _Blob) -> bool:
    if b.extname != ".java" or not len(b.lines) > 1:
        return False
    return b.line(0).startswith("/* The following code was generated by JFlex ")


def generated_grammarkit(b: _Blob) -> bool:
    if b.extname != ".java" or not len(b.lines) > 1:
        return False
    return b.line(0).startswith(
        "// This is a generated file. Not intended for manual editing."
    )


def generated_roxygen2(b: _Blob) -> bool:
    if b.extname != ".Rd" or not len(b.lines) > 1:
        return False
    return "% Generated by roxygen2: do not edit by hand" in b.line(0)


def generated_jison(b: _Blob) -> bool:
    if b.extname != ".js" or not len(b.lines) > 1:
        return False
    return b.line(0).startswith(
        ("/* parser generated by jison ", "/* generated by jison-lex ")
    )


def generated_grpc_cpp(b: _Blob) -> bool:
    if b.extname not in (".cpp", ".hpp", ".h", ".cc") or not len(b.lines) > 1:
        return False
    return b.line(0).startswith("// Generated by the gRPC")


def generated_dart(b: _Blob) -> bool:
    if b.extname != ".dart" or not len(b.lines) > 1:
        return False
    return any(
        re.search(r"generated code\W{2,3}do not modify", ln.lower())
        for ln in b.lines[:3]
    )


def generated_perl_ppport_header(b: _Blob) -> bool:
    if not re.search(r"ppport\.h$", b.name) or not len(b.lines) > 10:
        return False
    return "Automatically created by Devel::PPPort" in b.line(8)


def generated_gamemakerstudio(b: _Blob) -> bool:
    if b.extname not in (".yy", ".yyp") or not len(b.lines) > 3:
        return False
    return bool(
        re.match(r"\s*[{\[]", "".join(b.lines[:3]))
        or re.search(r"^\d\.\d\.\d.+\|\{", b.line(0))
    )


def generated_gimp(b: _Blob) -> bool:
    if b.extname not in (".c", ".h") or not len(b.lines) > 0:
        return False
    return bool(
        re.search(
            r"^/\* GIMP [a-zA-Z0-9\- ]+ C\-Source image dump \(.+?\.c\) \*/",
            b.line(0),
        )
        or re.search(
            r"^/\*  GIMP header image file format \([a-zA-Z0-9\- ]+\): .+?\.h  \*/",
            b.line(0),
        )
    )


def generated_visualstudio6(b: _Blob) -> bool:
    if b.extname.lower() != ".dsp":
        return False
    return any(
        "# Microsoft Developer Studio Generated Build File" in ln for ln in b.lines[:3]
    )


_HAXE_EXTENSIONS = (".js", ".py", ".lua", ".cpp", ".h", ".java", ".cs", ".php")


def generated_haxe(b: _Blob) -> bool:
    if b.extname not in _HAXE_EXTENSIONS:
        return False
    return any("Generated by Haxe" in ln for ln in b.lines[:3])


_HTML_GENERATOR = re.compile(
    r"^(org\s+mode|j?latex2html|groff|makeinfo|texi2html|ronn)\b", re.I
)


def _extract_html_meta(match: str) -> dict[str, str]:
    attrs = re.sub(r"/\Z", "", match).strip()
    pairs = re.findall(
        r"(?:^|(?<=\s))(name|content|value)\s*=\s*(\"[^\"]+\"|'[^']+'|[^\s\"']+)",
        attrs,
        re.I,
    )
    return {key.lower(): re.sub(r"\A[\"']|[\"']\Z", "", val) for key, val in pairs}


def generated_html(b: _Blob) -> bool:
    if b.extname.lower() not in (".html", ".htm", ".xhtml") or not len(b.lines) > 1:
        return False
    if any(
        "<!-- Generated by pkgdown: do not edit by hand -->" in ln for ln in b.lines[:2]
    ):
        return True
    if len(b.lines) > 2 and b.line(2).startswith(
        "<!-- This is an automatically generated file."
    ):
        return True
    if any(
        re.search(r"<!--\s+Generated by Doxygen\s+[.0-9]+\s*-->", ln, re.I)
        for ln in b.lines[0:31]
    ):
        return True
    matches = re.findall(r"<meta(\s+[^>]++)>", " ".join(b.lines[0:31]), re.I)
    return any(
        attr.get("name", "").lower() == "generator"
        and any(
            cv is not None and _HTML_GENERATOR.search(cv)
            for cv in (attr.get("content"), attr.get("value"))
        )
        for attr in map(_extract_html_meta, matches)
    )


def generated_jooq(b: _Blob) -> bool:
    if b.extname.lower() != ".java":
        return False
    return any("This file is generated by jOOQ." in ln for ln in b.lines[:2])


def generated_sorbet_rbi(b: _Blob) -> bool:
    if b.extname.lower() != ".rbi" or not len(b.lines) >= 5:
        return False
    return bool(
        b.line(0).startswith("# typed:")
        and "DO NOT EDIT MANUALLY" in b.line(2)
        and re.search(
            r"^# Please (run|instead update this file by running) `bin/tapioca",
            b.line(4),
        )
    )


def generated_mysql_view_definition_format(b: _Blob) -> bool:
    if b.extname.lower() != ".frm":
        return False
    return "TYPE=VIEW" in b.line(0)


_RULES: list[Callable[[_Blob], bool]] = [
    xcode_file,
    minified_files,
    has_source_map,
    source_map,
    compiled_coffeescript,
    generated_parser,
    generated_net_docfile,
    generated_postscript,
    compiled_cython_file,
    generated_go,
    generated_protocol_buffer_from_go,
    generated_protocol_buffer,
    generated_javascript_protocol_buffer,
    generated_typescript_protocol_buffer,
    generated_twirp_ruby,
    generated_apache_thrift,
    generated_jni_header,
    vcr_cassette,
    generated_antlr,
    generated_module,
    generated_unity3d_meta,
    generated_racc,
    generated_jflex,
    generated_grammarkit,
    generated_roxygen2,
    generated_html,
    generated_jison,
    generated_grpc_cpp,
    generated_dart,
    generated_perl_ppport_header,
    generated_gamemakerstudio,
    generated_gimp,
    generated_visualstudio6,
    generated_haxe,
    generated_jooq,
    generated_sorbet_rbi,
    generated_mysql_view_definition_format,
]


def _path_generated(path: str) -> bool:
    return any(rule.search(path) for rule in _PATH_RULES)


def linguist_generated(path: str, data: bytes | None) -> bool:
    """Linguist's built-in verdict for *path* with contents *data* (``None``
    when there are none to read, which leaves only the path rules)."""
    if _path_generated(path):
        return True
    blob = _Blob(path, data)  # decoded and split once, shared by every rule
    return any(rule(blob) for rule in _RULES)


# --- .gitattributes ------------------------------------------------------------


def _attr_files(path: str) -> list[str]:
    """Every ``.gitattributes`` that can apply to *path*: the root's and each
    parent directory's."""
    dirs = path.split("/")[:-1]
    return ["/".join([*dirs[:i], ".gitattributes"]) for i in range(len(dirs) + 1)]


def _linguist_generated_attr(
    attr_files: dict[str, bytes], paths: list[str]
) -> dict[str, str]:
    """``git check-attr linguist-generated`` for *paths*, as GitHub sees them.

    Git's own engine evaluates the patterns, in a scratch repo holding exactly
    *attr_files* — the in-tree ``.gitattributes`` — with case-sensitive
    matching. Nothing local reaches it: no GIT_* environment, no global or
    system config (so nothing a setting such as ``init.templateDir`` would
    copy in), no template, and no global or system attributes file. Returns
    path → ``set``/``unset``/``unspecified``/the value.
    """
    if not attr_files:
        return {}
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
    }
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for rel, data in attr_files.items():
            if any(part in ("", ".", "..") for part in rel.split("/")):
                continue  # never write outside the scratch repo
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(data)
        try:
            subprocess.run(
                ["git", "init", "-q", "--template="],
                cwd=root,
                env=env,
                check=True,
                capture_output=True,
            )
            proc = subprocess.run(
                [
                    "git",
                    "-c",
                    f"core.attributesFile={os.devnull}",
                    "-c",
                    "core.ignoreCase=false",
                    "check-attr",
                    "-z",
                    "--stdin",
                    "linguist-generated",
                ],
                cwd=root,
                env=env,
                input=b"".join(p.encode() + b"\0" for p in paths),
                check=True,
                capture_output=True,
            )
        except (OSError, subprocess.CalledProcessError) as e:
            # PR mode reaches here without having needed git before.
            raise SagaError(f"could not evaluate .gitattributes with git: {e}") from e
    # -z output is path NUL attribute NUL info NUL, per path.
    fields = proc.stdout.split(b"\0")
    return {
        fields[i].decode(): fields[i + 2].decode() for i in range(0, len(fields) - 2, 3)
    }


def generated_paths(paths: list[str], read_head: ReadHead) -> set[str]:
    """The *paths* GitHub treats as generated, judged at the head commit.

    Decided in Linguist's order, reading only what each step needs: a
    ``linguist-generated`` attribute (every ``.gitattributes`` that could apply,
    read whole), then the path rules, and only for paths still undecided the
    content rules — on at most the 128 KiB Linguist reads, so a large asset or
    lockfile is never held in full.
    """
    if not paths:
        return set()
    attr_files = sorted({a for p in paths for a in _attr_files(p)})
    read = read_head(attr_files, None)
    attrs = _linguist_generated_attr(
        {a: data for a in attr_files if (data := read.get(a))}, paths
    )
    marked = {p for p in paths if attrs.get(p) not in (None, "unspecified")}
    by_attr = {p for p in marked if attrs[p] not in ("unset", "false")}
    by_path = {p for p in paths if p not in marked and _path_generated(p)}
    unread = [p for p in paths if p not in marked and p not in by_path]
    contents = read_head(unread, _MAX_SIZE) if unread else {}
    by_contents = {p for p in unread if linguist_generated(p, contents.get(p))}
    return by_attr | by_path | by_contents
