#!/usr/bin/env python3
"""
Findings derived from the reference graph and the inventory.

Everything here is exact: it is computed from resolved edges and content
hashes, never inferred. This module holds the six deterministic checks
(`ALL_CHECKS`): broken links, dangling anchors, orphans, exact duplicates,
near duplicates, and translation lag.
"""

from __future__ import annotations

import collections
import difflib
import math
import posixpath
import re
from datetime import datetime
from urllib.parse import unquote

import fixes
from dynref import dynamically_referenced
import textcache
from store import make_finding

# Kinds strong enough to call a broken link. A `path_literal` is a plausible
# path spotted in prose; treating one as broken produces false positives, so
# those are collected as evidence elsewhere but never reported as broken.
LINK_KINDS = {'md_link', 'md_image', 'md_refdef', 'html', 'import'}


def _known_directories(inventory: dict) -> frozenset[str]:
    """Every directory that contains at least one inventoried file.

    The inventory lists files, so a link to a directory can never resolve to
    an entry — but such a link is perfectly valid and renders on GitHub.
    Without this, every directory link is reported as a high-severity broken
    link, which would fail CI on a healthy repository.
    """
    dirs: set[str] = set()
    for entry in inventory['files']:
        parts = entry['path'].split('/')[:-1]
        for i in range(1, len(parts) + 1):
            dirs.add('/'.join(parts[:i]))
    return frozenset(dirs)


def _target_is_directory(src: str, raw: str, known_dirs: frozenset[str]) -> bool:
    """True when a link target names a directory that exists in the repo."""
    target = raw.partition('#')[0].rstrip('/')
    if not target:
        return False
    if target.startswith('/'):
        candidate = target.lstrip('/')
    else:
        candidate = posixpath.normpath(posixpath.join(posixpath.dirname(src), target))
    if candidate.startswith('..'):
        return False
    return candidate in known_dirs


# The top of a path on somebody's machine rather than in a repository:
# `/home/<user>/...`, `/Users/<user>/...`, `~/...`. GitHub resolves a
# leading `/` against the repository root, so these are broken for every
# reader but the author - and a document that cites one usually cites
# dozens.
_LOCAL_ROOTS = frozenset({'home', 'Users', 'tmp', 'var', 'opt', 'etc', 'mnt',
                          'usr', 'root', 'private', 'Volumes', 'srv', 'media'})


def _is_local_path(raw: str, known_dirs: frozenset[str]) -> bool:
    """True when a link names an absolute path on one machine, not in the repository."""
    target = raw.partition('#')[0]
    if target.startswith('~/'):
        return True
    if not target.startswith('/') or target.startswith('//'):
        return False
    top = target.lstrip('/').split('/', 1)[0]
    return top in _LOCAL_ROOTS and top not in known_dirs


# Files whose root-absolute `href`, `src` and import specifiers are URLs the
# app serves, not paths in the repository.
_SERVED_EXTENSIONS = ('.html', '.htm', '.mjs', '.js', '.cjs')
_FIXTURE_DIRS = frozenset({'tests', 'test', '__tests__', 'fixtures'})
_HTML_EXTENSIONS = ('.html', '.htm')


def _is_served_url(edge: dict) -> bool:
    """A root-absolute link in a web file: a URL on the site, not a repo path."""
    return (edge['src'].lower().endswith(_SERVED_EXTENSIONS)
            and edge['kind'] in ('html', 'import')
            and edge['raw'].startswith('/'))


def _is_html_fixture(src: str) -> bool:
    """An HTML file under a test fixture folder: a captured page, whose links
    are the site's URLs, not repository paths."""
    return (src.lower().endswith(_HTML_EXTENSIONS)
            and bool(_FIXTURE_DIRS.intersection(src.split('/')[:-1])))


def broken_links(inventory: dict, graph: dict) -> list[dict]:
    """Links whose target does not exist in the repository.

    Links from one file to absolute paths on a machine are one finding with
    a count, not one per link: that is one cause, and reporting it a hundred
    times buries the broken links that each need their own fix.
    """
    known_dirs = _known_directories(inventory)

    grouped: dict[tuple[str, str], list[dict]] = {}
    local: dict[str, list[dict]] = {}
    for edge in graph['edges']:
        if edge['kind'] not in LINK_KINDS or edge['dst'] is not None:
            continue
        if _is_html_fixture(edge['src']) or _is_served_url(edge):
            continue
        if _target_is_directory(edge['src'], edge['raw'], known_dirs):
            continue
        if _is_local_path(edge['raw'], known_dirs):
            local.setdefault(edge['src'], []).append(edge)
            continue
        grouped.setdefault((edge['src'], edge['raw']), []).append(edge)

    findings = []
    for (src, raw), edges in sorted(grouped.items()):
        evidence = [
            {'file': src, 'line': e['line'], 'quote': f'link target: {raw}'}
            for e in sorted(edges, key=lambda e: e['line'])
        ]
        findings.append(make_finding(
            source='graph',
            category='broken_link',
            problem=f'{src} links to {raw}, which does not exist.',
            evidence=evidence,
            suggestion=f'Update or remove the link to {raw}.',
            severity='high',
            claim=f'{src} -> {raw}',
            fix=_relink(inventory, src, raw, edges),
        ))
    for src, edges in sorted(local.items()):
        edges = sorted(edges, key=lambda e: (e['line'], e['raw']))
        targets = sorted({e['raw'] for e in edges})
        if len(targets) == 1:
            problem = (f'{src} links to {targets[0]}, an absolute path on one '
                       'machine. No reader but its author can open it.')
        else:
            problem = (f'{src} links to {len(targets)} absolute paths on one '
                       f'machine, such as {targets[0]}. No reader but their '
                       'author can open them.')
        findings.append(make_finding(
            source='graph',
            category='broken_link',
            problem=problem,
            evidence=[{'file': src, 'line': e['line'], 'quote': f"link target: {e['raw']}"}
                      for e in edges],
            suggestion='Link to the file by its path in the repository, or to its URL, '
                       'or drop the links.',
            severity='high',
            claim=f'{src} -> absolute local paths',
        ))
    return findings


# Link kinds whose target is a plain path, so it can be rewritten as one. An
# import specifier is not: it may leave out the extension or name a folder.
_RELINKABLE = frozenset({'md_link', 'md_image', 'md_refdef', 'html'})


def _relink(inventory: dict, src: str, raw: str, edges: list[dict]) -> dict:
    """The fix for a broken link: point it at the one file with the same name."""
    if any(e['kind'] not in _RELINKABLE for e in edges):
        return fixes.no_fix()
    moved = fixes.moved_target(src, raw, inventory.get('all_paths')
                               or [f['path'] for f in inventory['files']])
    if moved is None or any(char.isspace() for char in moved):
        return fixes.no_fix()
    return fixes.edit_fix(inventory['repo_root'], src,
                          {e['line']: (raw, moved) for e in edges})


# GitHub line anchors, `#L10`, `#L10-L20` and the column form `#L10C2-L12C5`.
_LINE_ANCHOR = re.compile(r'L\d+(?:C\d+)?(?:-L\d+(?:C\d+)?)?')


def _anchor_exists(anchor: str, available: list[str]) -> bool:
    """Whether a link's fragment lands on something in the target document.

    The fragment is percent-decoded first: `#caf%C3%A9` is how a link to a
    `Café` heading is often written, and it works on GitHub. `#top` is the
    top of any page, by the HTML standard, and line anchors work on every
    file GitHub shows as source.
    """
    decoded = unquote(anchor)
    return (anchor in available or decoded in available
            or decoded.lower() == 'top' or bool(_LINE_ANCHOR.fullmatch(decoded)))


def dangling_anchors(inventory: dict, graph: dict) -> list[dict]:
    """Links to an anchor that the target document does not define.

    `graph['headings']` holds every anchor a markdown file defines: the ids
    GitHub gives its headings, and `id` and `name` attributes in its HTML.
    """
    grouped: dict[tuple[str, str, str], list[dict]] = {}
    for edge in graph['edges']:
        if edge['kind'] not in LINK_KINDS:
            continue
        dst, anchor = edge['dst'], edge['anchor']
        if dst is None or not anchor:
            continue
        if dst not in graph['headings']:
            continue  # not a markdown file - no anchors to check against
        if _anchor_exists(anchor, graph['headings'][dst]):
            continue
        grouped.setdefault((edge['src'], dst, anchor), []).append(edge)

    findings = []
    for (src, dst, anchor), edges in sorted(grouped.items()):
        available = graph['headings'][dst]
        shown = ', '.join(available[:5]) if available else '(none)'
        evidence = [
            {'file': src, 'line': e['line'], 'quote': f'anchor: #{anchor}'}
            for e in sorted(edges, key=lambda e: e['line'])
        ]
        fix = fixes.no_fix()
        meant = fixes.one_close_match(unquote(anchor).lower(), available)
        if meant is not None:
            fix = fixes.edit_fix(inventory['repo_root'], src, {
                e['line']: (e['raw'], e['raw'][:-len(anchor)] + meant) for e in edges})
        findings.append(make_finding(
            source='graph',
            category='dangling_anchor',
            problem=f'{src} links to #{anchor} in {dst}, which has no such heading.',
            evidence=evidence,
            suggestion=f'Anchors available in {dst}: {shown}',
            severity='medium',
            claim=f'{src} -> {dst}#{anchor}',
            fix=fix,
        ))
    return findings


# Files that are legitimately unreferenced: entry points, legal and meta
# documents, dotfiles, and CI configuration. Flagging these as orphans is the
# fastest way to make an orphan check useless.
ENTRY_POINT_NAMES = {
    'readme', 'license', 'licence', 'changelog', 'contributing',
    'security', 'code_of_conduct', 'notice', 'authors', 'codeowners',
}
# Nothing imports a test — the runner discovers them — so a test file with no
# inbound references is normal, not an orphan. This is deliberately narrow:
# `spec/` and `specs/` commonly hold specification *documents*, not tests, so
# they are not exempted here — only basename patterns like `.spec.ts` are.
TEST_DIR_NAMES = frozenset({'test', 'tests', '__tests__'})
# `.spec`/`.test`/`test_` name a test only in source files; a .spec.md is a
# specification document and must stay orphan-detectable.
TEST_FILE_EXTS = frozenset({
    '.py', '.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs', '.cjs',
    '.go', '.rb', '.rs', '.java', '.kt', '.swift', '.c', '.h', '.cpp', '.m',
    '.sh', '.php', '.cs', '.scala', '.ex', '.exs',
})
NEAR_DUPLICATE_MIN_BYTES = 200

# Word-shingle width for the near-duplicate prefilter, and the Jaccard floor a
# pair must clear before difflib is run on it. The floor is well below the
# similarity actually being tested for: it exists to discard hopeless pairs
# cheaply, not to decide anything.
SHINGLE_SIZE = 5
SHINGLE_JACCARD_FLOOR = 0.30

# difflib.ratio() is quadratic in content length, so a handful of very large
# documents that survive the prefilters can still dominate a whole scan. The
# similarity for a pair is therefore computed over at most this many characters.
# Truncation only ever affects files larger than the cap, and a document pair
# that is 95% identical across its first 40k characters is a near-duplicate by
# any useful definition. Bounding this is what keeps one pair of large files
# from dominating a scan.
MAX_COMPARE_CHARS = 40_000

# Filename-shaped tokens, for the orphan check's liveness evidence. Bounded
# extensions so a sentence ending in a full stop does not read as a filename.
#
# The lookbehind excludes word characters and dots but deliberately NOT '/'.
# Excluding it was a real bug: a site referencing "/icons/icon-shield.webp"
# names that file, and refusing to match after a slash meant every asset
# referenced by an absolute web path read as an orphan. Found by disagreeing
# with the prior tool, which had it right.
_FILENAME_TOKEN = re.compile(r'(?<![\w.-])([\w-]+\.[A-Za-z0-9]{1,8})(?![\w])')
LOCALE_DIR = re.compile(r'^docs/([a-z]{2}(?:-[A-Za-z]{2,4})?)/(.+)$')
BASE_LOCALE = 'en'

# ISO 639-1 language codes. The flat layout, where `docs/ja/setup.md`
# translates `docs/setup.md`, is only read for these: a two-letter directory
# such as `docs/ui/` or `docs/db/` is far more often a section than a language.
ISO_639_1 = frozenset('''
    aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce ch
    co cr cs cu cv cy da de dv dz ee el en eo es et eu fa ff fi fj fo fr fy ga
    gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is it iu ja
    jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv
    mg mh mi mk ml mn mr ms mt my na nb nd ne ng nl nn no nr nv ny oc oj om or
    os pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg si sk sl sm sn so sq sr
    ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw ty ug uk ur uz ve vi
    vo wa wo xh yi yo za zh zu
'''.split())


def _is_entry_point(path: str) -> bool:
    """True for files that are legitimately referenced by nothing."""
    parts = path.split('/')
    if any(part.startswith('.') for part in parts):
        return True  # dotfiles and .github/, .dovetail/, etc.
    if any(part in TEST_DIR_NAMES for part in parts[:-1]):
        return True
    basename = parts[-1]
    stem, ext = posixpath.splitext(basename)
    # `.spec` / `.test` name a test only in source files. A specification
    # *document* like docs/auth.spec.md is prose, and exempting it would hide
    # a genuine orphan — the same mistake as treating a specs/ directory as
    # a test directory.
    if ext.lower() in TEST_FILE_EXTS:
        if basename.startswith('test_') or basename.startswith('test.'):
            return True
        if stem.endswith('_test') or stem.endswith('.test') or stem.endswith('.spec'):
            return True
    if len(parts) == 1:
        stem = posixpath.splitext(parts[0])[0].lower()
        if stem in ENTRY_POINT_NAMES:
            return True
    return False


def _mentioned_basenames(inventory: dict) -> frozenset[str]:
    """Basenames named as a word anywhere in the repository's text.

    Used *only* to suppress orphan findings, never to assert a reference.

    The graph requires a slash to call something a path, which is right for
    reporting a broken link - a bare word in prose is not a link target. But it
    is wrong for orphan detection: a docs table listing `citation_manager.py`
    by name is conclusive proof the file is known and used, and treating it as
    an orphan is a false positive.

    The prior tool does the opposite and matches basenames everywhere, which is
    why its orphan check silently hides real orphans - `config.py` counts as
    referenced by any document containing the word "config". Splitting the two
    bars gets both right: a slash-bearing path is a reference, a bare basename
    is only ever evidence of life.
    """
    basenames = {posixpath.basename(e['path']) for e in inventory['files']}
    # Only basenames that look like filenames; a word like "README" without an
    # extension would match ordinary prose.
    candidates = {b for b in basenames if '.' in b and len(b) > 4}
    if not candidates:
        return frozenset()

    # One tokenising pass per file, then set intersection - not a regex per
    # candidate per file. The naive form is O(files x candidates) over full file
    # contents, which took a 448-file repository from 4.8s to 55s.
    mentioned: set[str] = set()
    for entry in inventory['files']:
        if entry['modality'] != 'text':
            continue
        text = textcache.read(inventory, entry['path'], strict=False)
        if text is None:
            continue
        own = posixpath.basename(entry['path'])
        tokens = set(_FILENAME_TOKEN.findall(text))
        tokens.discard(own)  # a file naming itself proves nothing
        mentioned |= tokens & candidates
    return frozenset(mentioned)


def orphans(inventory: dict, graph: dict) -> list[dict]:
    """Files with no inbound references that are not legitimate entry points."""
    inbound = graph['inbound']
    mentioned = _mentioned_basenames(inventory)
    # Files the repository's own code loads by constructed path. Inferring
    # these is what lets a repo keep its documents written for readers instead
    # of adding cross-links to satisfy this check.
    dynamic = dynamically_referenced(inventory)
    loose: list[dict] = []
    for entry in inventory['files']:
        path = entry['path']
        if _is_entry_point(path) or inbound.get(path):
            continue
        if posixpath.basename(path) in mentioned:
            continue  # named by another file; known and used, just not linked
        if path in dynamic:
            continue  # loaded at runtime by a constructed path
        loose.append(entry)

    return _group_orphans(inventory, loose)


# A directory where most files are unreferenced is one fact, not N facts. Below
# this share, the loose files are individually interesting; at or above it, the
# directory itself is the finding.
DIRECTORY_ORPHAN_SHARE = 0.6
DIRECTORY_ORPHAN_MIN = 3


def _group_orphans(inventory: dict, loose: list[dict]) -> list[dict]:
    """Report a wholly-unreferenced directory once, not once per file.

    Head-to-head against the prior tool on a 474-file repository: dovetail
    reported 123 orphans across 49 directories, the prior tool reported 5.
    Dovetail's list contained every one of theirs, so the detection was not
    worse - the *reporting* was. Thirteen separate findings for thirteen
    unreferenced insurance PDFs is thirteen things nobody reads; 'this
    directory of 13 files is unreferenced' is one thing somebody acts on.

    Recall is unchanged - every file is still named in the evidence.
    """
    by_directory: dict[str, list[dict]] = {}
    for entry in loose:
        by_directory.setdefault(posixpath.dirname(entry['path']), []).append(entry)

    total_in_directory: dict[str, int] = {}
    for entry in inventory['files']:
        directory = posixpath.dirname(entry['path'])
        total_in_directory[directory] = total_in_directory.get(directory, 0) + 1

    findings: list[dict] = []
    individual: list[dict] = []
    for directory, entries in sorted(by_directory.items()):
        total = total_in_directory.get(directory, len(entries))
        share = len(entries) / total if total else 1.0
        if (directory and len(entries) >= DIRECTORY_ORPHAN_MIN
                and share >= DIRECTORY_ORPHAN_SHARE):
            evidence = [{'file': e['path'], 'line': 1,
                         'quote': 'no inbound references'} for e in entries]
            findings.append(make_finding(
                source='graph',
                category='orphan',
                problem=(f'Nothing references {len(entries)} of the {total} '
                         f'files in {directory}/.'),
                evidence=evidence,
                suggestion=('Link the directory from somewhere, or remove it if '
                            'it is no longer needed. Listed individually below.'),
                severity='low',
                claim=f'orphan-dir:{directory}',
            ))
        else:
            individual.extend(entries)

    for entry in individual:
        path = entry['path']
        findings.append(make_finding(
            source='graph',
            category='orphan',
            problem=f'{path} is not referenced by any file.',
            evidence=[{'file': path, 'line': 1, 'quote': 'no inbound references'}],
            suggestion='Confirm this file is still needed, or link it from somewhere.',
            severity='low',
            claim=f'orphan:{path}',
        ))
    return findings


def exact_duplicates(inventory: dict, graph: dict) -> list[dict]:
    """Groups of files with byte-identical content."""
    by_hash: dict[str, list[str]] = {}
    for entry in inventory['files']:
        if entry['size_bytes'] == 0:
            continue
        by_hash.setdefault(entry['sha256'], []).append(entry['path'])

    findings = []
    for digest, paths in sorted(by_hash.items()):
        if len(paths) < 2:
            continue
        paths = sorted(paths)
        findings.append(make_finding(
            source='graph',
            category='duplicate',
            problem=f'{len(paths)} files have identical content: {", ".join(paths)}.',
            evidence=[{'file': p, 'line': 1, 'quote': f'sha256 {digest[:12]}'}
                      for p in paths],
            suggestion='Keep one copy and reference it from the others.',
            severity='medium',
            claim='duplicate:' + ','.join(paths),
        ))
    return findings


def candidate_pairs(sets: dict[str, frozenset[int]], floor: float) -> set[tuple[str, str]]:
    """Every pair (left < right) whose Jaccard similarity can reach `floor`.

    Prefix filtering, which finds them without looking at every pair. Put
    each set in one global order, rarest element first. If two sets x and y
    have Jaccard >= t, they share at least t * |x| elements. So the first
    |x| - ceil(t * |x|) + 1 elements of x hold at least one shared element,
    and the rarest shared element sits in the prefix of both. Two sets whose
    prefixes share nothing cannot reach the floor.

    The result is exact, not an estimate: every pair at or above the floor is
    in it, whatever the order of ties. Pairs below the floor can be in it
    too, and the caller still checks each one. Rare elements make short
    posting lists, so the work follows the number of similar pairs rather
    than the square of the number of files.

    Only the elements two or more sets hold are counted and sorted. In a real
    repository most shingles belong to one file, and counting and sorting all
    of them was most of the cost of this check. The prefix is still the same
    one: see the comment in the loop.
    """
    # Set operations find the elements held more than once without counting
    # every element one at a time in Python.
    seen: set[int] = set()
    repeated: set[int] = set()
    for members in sets.values():
        repeated |= members & seen
        seen |= members

    frequency: collections.Counter = collections.Counter()
    held: dict[str, frozenset[int]] = {}
    for path, members in sets.items():
        held[path] = members & repeated
        frequency.update(held[path])

    # One order for every set: rarest first, ties broken by the element. A
    # stable sort by frequency over a list already sorted by element gives
    # exactly that order.
    order = sorted(repeated)
    order.sort(key=frequency.__getitem__)
    rank = {element: position for position, element in enumerate(order)}

    index: dict[int, list[str]] = {}
    pairs: set[tuple[str, str]] = set()
    for path in sorted(sets):
        size = len(sets[path])
        # The small margin keeps float error from rounding 0.3 * 10 up to 4,
        # which would shorten the prefix and could drop a real pair.
        shared = max(1, math.ceil(floor * size - 1e-9))
        # The prefix is the first `size - shared + 1` elements in the order,
        # less those no other set holds, which can pair this set with
        # nothing. Those all have frequency 1, the lowest, so they fill the
        # front of the order. What is left is the rarest
        # `len(held) - shared + 1` of the elements another set also holds.
        keep = max(0, len(held[path]) - shared + 1)
        prefix = sorted(held[path], key=rank.__getitem__)[:keep]
        for element in prefix:
            for other in index.get(element, ()):
                pairs.add((other, path))
        for element in prefix:
            index.setdefault(element, []).append(path)
    return pairs


def shingle_set(body: str) -> frozenset[int]:
    """The hashed word shingles of a normalised body, for the Jaccard prefilter.

    Each shingle is the tuple of its words, hashed. The words hold no
    whitespace, so two tuples are equal exactly when the same words joined
    with spaces are, and no string has to be built for each shingle.
    """
    words = body.split()
    if len(words) < SHINGLE_SIZE:
        return frozenset({hash(body)})
    return frozenset(map(hash, zip(*(words[i:] for i in range(SHINGLE_SIZE)))))


def near_duplicates(inventory: dict, graph: dict, threshold: float = 0.95) -> list[dict]:
    """Text files that are nearly, but not exactly, identical."""
    candidates = [
        e for e in inventory['files']
        if e['modality'] == 'text' and e['size_bytes'] >= NEAR_DUPLICATE_MIN_BYTES
    ]

    bodies: dict[str, str] = {}
    for entry in candidates:
        text = textcache.read(inventory, entry['path'], strict=False)
        if text is not None:
            bodies[entry['path']] = ' '.join(text.split()).lower()

    seen_hashes = {e['path']: e['sha256'] for e in candidates}

    # Shingle sets for a cheap Jaccard prefilter. difflib.ratio() is quadratic
    # in the length of the *content*, so on a documentation repository with a
    # few thousand-line files it is the whole cost of a scan: profiling this
    # check against a 448-file repo had it still running after ten minutes,
    # while every other check finished in under a second.
    #
    # Jaccard over word-shingles is set arithmetic - linear, and it bounds the
    # real similarity from above closely enough to discard almost every pair
    # before difflib is constructed. The threshold below is deliberately far
    # looser than the similarity being tested for, because a prefilter that
    # discards a genuine near-duplicate is a silent false negative, which is
    # worse than the work it saves.
    shingles = {path: shingle_set(body) for path, body in bodies.items()}

    # `real_quick_ratio() >= threshold` is algebraically `r >= t/(2-t)` where
    # r is the length ratio. Checking it directly costs O(1) and avoids
    # building a matcher for hopeless pairs. Note t/(2-t), NOT t: requiring
    # r >= t is strictly tighter than difflib's own bound and silently
    # discards genuine near-duplicates.
    min_length_ratio = threshold / (2 - threshold)

    # Only pairs that can pass the Jaccard floor below are compared at all.
    # Looping over every pair made this check quadratic in the size of the
    # repository, however cheap each comparison was.
    rights: dict[str, list[str]] = {}
    for left, right in candidate_pairs(shingles, SHINGLE_JACCARD_FLOOR):
        rights.setdefault(left, []).append(right)

    findings = []
    matcher = difflib.SequenceMatcher(None)
    for left in sorted(rights):
        # set_seq2 is the cached side in difflib, so it belongs in the outer
        # loop: the index over `left` is built once and reused for every right.
        matcher.set_seq2(bodies[left][:MAX_COMPARE_CHARS])
        for right in sorted(rights[left]):
            if seen_hashes[left] == seen_hashes[right]:
                continue  # exact_duplicates owns this pair

            a, b = bodies[left], bodies[right]
            shorter, longer = sorted((len(a), len(b)))
            if longer == 0 or shorter / longer < min_length_ratio:
                continue

            sl, sr = shingles[left], shingles[right]
            union = len(sl | sr)
            if union and len(sl & sr) / union < SHINGLE_JACCARD_FLOOR:
                continue

            matcher.set_seq1(b[:MAX_COMPARE_CHARS])
            if matcher.quick_ratio() < threshold:
                continue
            ratio = matcher.ratio()
            if ratio < threshold:
                continue
            percent = round(ratio * 100)
            findings.append(make_finding(
                source='graph',
                category='near_duplicate',
                problem=f'{left} and {right} are {percent}% identical.',
                evidence=[{'file': left, 'line': 1, 'quote': f'{percent}% similar'},
                          {'file': right, 'line': 1, 'quote': f'{percent}% similar'}],
                suggestion='Merge them, or make the difference explicit.',
                severity='low',
                claim=f'near_duplicate:{left},{right}',
            ))
    return findings


def translation_lag(inventory: dict, graph: dict) -> list[dict]:
    """Translated documents whose last commit predates their base document.

    A translation lives at `docs/<locale>/<name>`. Its base is the first of
    these that exists:

    - `docs/en/<name>`, when the English docs have a locale directory too
    - the repository-root `README.md`, for `docs/<locale>/README.md`
    - `docs/<name>`, the flat layout, when `<locale>` is an ISO 639-1 code
    """
    times = {e['path']: e['last_commit_iso'] for e in inventory['files']}
    findings = []

    for path, when in sorted(times.items()):
        match = LOCALE_DIR.match(path)
        if not match:
            continue
        locale, name = match.group(1), match.group(2)
        if locale == BASE_LOCALE:
            continue

        base = f'docs/{BASE_LOCALE}/{name}'
        if base not in times and name == 'README.md':
            base = 'README.md'
        if base not in times and locale.split('-')[0] in ISO_639_1:
            base = f'docs/{name}'
        if base not in times:
            continue

        base_when = times[base]
        if when is None or base_when is None:
            continue

        # `last_commit_iso` carries the committer's local UTC offset (`%cI`),
        # and that offset varies per commit -- comparing the raw strings
        # lexicographically is wrong across offsets (e.g. "...+05:00" sorts
        # after "...+00:00" even when it names an earlier instant). Parse to
        # real instants before comparing; the raw strings still go in the
        # evidence below. A value that fails to parse skips the pair rather
        # than raising or falling back to the broken string comparison.
        try:
            when_instant = datetime.fromisoformat(when)
            base_instant = datetime.fromisoformat(base_when)
        except ValueError:
            continue
        if when_instant >= base_instant:
            continue

        findings.append(make_finding(
            source='graph',
            category='staleness',
            problem=f'{path} was last updated before {base}.',
            evidence=[{'file': base, 'line': 1, 'quote': f'last commit {base_when}'},
                      {'file': path, 'line': 1, 'quote': f'last commit {when}'}],
            suggestion=f'Check {path} against {base} and update it if it has drifted.',
            severity='medium',
            claim=f'translation_lag:{base},{path}',
        ))
    return findings


ALL_CHECKS = [
    broken_links,
    dangling_anchors,
    orphans,
    exact_duplicates,
    near_duplicates,
    translation_lag,
]
